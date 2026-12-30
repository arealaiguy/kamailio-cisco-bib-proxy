#!/usr/bin/env python3
"""Forks each rtpengine-anchored BIB leg on this host to a tap receiver.

rtpengine (in the same network namespace) anchors one call per BIB leg. This agent
polls its NG socket, pairs legs by arrival order within PAIR_WINDOW_SECONDS (CUCM
sends the near-end leg first), and for each pair opens one tap with both labels,
combines the legs' subscribe SDPs into one offer, and answers each leg's
subscription with its half of the tap's SDP. A leg with no partner still forks on
its own. Subscriptions end when the leg leaves rtpengine's list.

Env: FORK_NG (default 127.0.0.1:2223), FORK_TAP_URL (required),
FORK_TAP_TOKEN (optional bearer token), FORK_TRANSCODE_PCMU=1 to transcode the copy.
Logs carry only a 12-char digest of each rtpengine call-id.

Forks cover PCMU legs. A leg negotiated as G.729 records as usual with the fork
refused at the subscribe answer, logged as fork failed; the call is never affected.
"""

import hashlib
import os
import socket
import sys
import time
import urllib.request
import json

NG = tuple(os.environ.get("FORK_NG", "127.0.0.1:2223").rsplit(":", 1))
NG_IP, NG_PORT = NG[0], int(NG[1])
TAP_URL = os.environ.get("FORK_TAP_URL", "").rstrip("/")
TOKEN = os.environ.get("FORK_TAP_TOKEN", "")
TRANSCODE = os.environ.get("FORK_TRANSCODE_PCMU") == "1"
POLL = 0.5
PAIR_WINDOW = 3.0
LABELS = ("near", "far")


def ref_of(call_id):
    return hashlib.sha256(call_id.encode()).hexdigest()[:12]


# --- NG (bencode UDP to rtpengine) -------------------------------------------------


def bencode(value):
    if isinstance(value, str):
        return f"{len(value)}:{value}".encode()
    if isinstance(value, list):
        return b"l" + b"".join(bencode(v) for v in value) + b"e"
    return b"d" + b"".join(bencode(k) + bencode(v) for k, v in sorted(value.items())) + b"e"


def _decode(data, at=0, depth=0):
    if depth > 32:
        raise ValueError("nested too deeply")
    lead = data[at : at + 1]
    if lead == b"i":
        end = data.index(b"e", at)
        return int(data[at + 1 : end]), end + 1
    if lead == b"l":
        items, at = [], at + 1
        while data[at : at + 1] != b"e":
            item, at = _decode(data, at, depth + 1)
            items.append(item)
        return items, at + 1
    if lead == b"d":
        result, at = {}, at + 1
        while data[at : at + 1] != b"e":
            key, at = _decode(data, at, depth + 1)
            if not isinstance(key, str):
                raise ValueError("non-string key")
            result[key], at = _decode(data, at, depth + 1)
        return result, at + 1
    if lead.isdigit():
        colon = data.index(b":", at)
        length = int(data[at:colon])
        start, end = colon + 1, colon + 1 + length
        if end > len(data):
            raise ValueError("truncated")
        raw = data[start:end]
        try:
            return raw.decode(), end
        except UnicodeDecodeError:
            return raw, end
    raise ValueError("not bencode")


def ng(message, timeout=2.0):
    cookie = str(time.time_ns())
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sock.sendto(f"{cookie} ".encode() + bencode(message), (NG_IP, NG_PORT))
        raw = sock.recv(65535)
    head, sep, body = raw.partition(b" ")
    if not sep or head.decode() != cookie:
        raise ValueError("bad NG reply cookie")
    answer = _decode(body)[0]
    if not isinstance(answer, dict):
        raise ValueError("NG reply is not a dict")
    return answer


def find_tags(value, found):
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "from-tag" and isinstance(item, str) and item and item not in found:
                found.append(item)
            find_tags(item, found)
    elif isinstance(value, list):
        for item in value:
            find_tags(item, found)


def call_tags(call_id):
    try:
        answer = ng({"command": "query", "call-id": call_id})
    except (OSError, ValueError):
        return []
    if answer.get("result") not in ("ok", "pong"):
        return []
    found = []
    tags = answer.get("tags")
    if isinstance(tags, dict):
        for entry in tags.values():
            if isinstance(entry, dict):
                for sub in entry.get("subscriptions") or []:
                    if isinstance(sub, dict) and isinstance(sub.get("tag"), str):
                        if sub["tag"] not in found:
                            found.append(sub["tag"])
        if not found:
            found = [key for key in tags if isinstance(key, str)]
    if not found:
        find_tags(answer, found)
    return found


def call_created(call_id):
    try:
        answer = ng({"command": "query", "call-id": call_id})
    except (OSError, ValueError):
        return None
    created = answer.get("created")
    return created if isinstance(created, (int, float)) else None


# --- SDP split and join --------------------------------------------------------------


def split_sdp(sdp):
    header, sections, current = [], [], None
    for line in sdp.replace("\r\n", "\n").split("\n"):
        if line.startswith("m="):
            current = [line]
            sections.append(current)
        elif current is None:
            if line:
                header.append(line)
        elif line:
            current.append(line)
    return header, sections


def join_sdp(header, sections):
    lines = list(header)
    for section in sections:
        lines.extend(section)
    return "\r\n".join(lines) + "\r\n"


# --- tap receiver HTTP ---------------------------------------------------------------


def tap(method, path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(TAP_URL + path, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    if TOKEN:
        request.add_header("Authorization", f"Bearer {TOKEN}")
    with urllib.request.urlopen(request, timeout=5) as reply:
        return json.loads(reply.read() or b"{}")


# --- one call pair ---------------------------------------------------------------------


class Leg:
    def __init__(self, call_id, label):
        self.call_id, self.label = call_id, label
        self.to_tag = f"fork-{label}-{ref_of(call_id)}"
        self.from_tags = []
        self.subscribed = False
        self.started = False


class Pair:
    def __init__(self, pair_id):
        self.pair_id = pair_id
        self.legs = {}
        self.first_seen = time.time()
        self.tap_id = None
        self.started = False

    def subscribe(self, leg):
        leg.from_tags = (call_tags(leg.call_id) or ["all"])[:1]
        message = {
            "command": "subscribe request",
            "call-id": leg.call_id,
            "from-tags": leg.from_tags,
            "to-tag": leg.to_tag,
            "transport-protocol": "RTP/AVP",
            "flags": ["SDES-off"],
        }
        if TRANSCODE:
            message["codec"] = {"transcode": ["PCMU"], "strip": ["all"]}
        asked = ng(message)
        if asked.get("result") != "ok" or not isinstance(asked.get("sdp"), str):
            raise ValueError(f"subscribe request refused: {asked.get('result')}")
        leg.subscribed = True
        return asked["sdp"]

    def start(self):
        try:
            created = tap("POST", "/v1/taps",
                          {"call_id": self.pair_id, "labels": list(LABELS)})
            self.tap_id = str(created["tap_id"])
            header, sections = None, []
            for label in LABELS:
                leg = self.legs.get(label)
                if leg is None:
                    continue
                leg_header, leg_sections = split_sdp(self.subscribe(leg))
                if header is None:
                    header = leg_header
                if leg_sections:
                    sections.append(leg_sections[0])
            if not sections:
                raise ValueError("no media sections in subscribe SDPs")
            if len(sections) == 1:
                sections.append(sections[0])
            answered = tap("POST", f"/v1/taps/{self.tap_id}/offer",
                           {"sdp": join_sdp(header, sections)})
            answer_header, answer_sections = split_sdp(str(answered["sdp"]))
            for index, label in enumerate(LABELS):
                leg = self.legs.get(label)
                if leg is None:
                    continue
                section = [line for line in answer_sections[index]
                           if not line.startswith("a=rtpmap:")]
                answer_sdp = join_sdp(answer_header, [section])
                done = ng({
                    "command": "subscribe answer",
                    "call-id": leg.call_id,
                    "from-tag": leg.from_tags[0],
                    "to-tag": leg.to_tag,
                    "sdp": answer_sdp,
                })
                if done.get("result") != "ok":
                    reason = str(done.get("error-reason", "")).strip()
                    raise ValueError(f"subscribe answer refused: {done.get('result')} {reason}".strip())
                leg.started = True
                print(f"fork started label={label} sip_ref={ref_of(leg.call_id)}", flush=True)
            self.started = True
        except Exception:
            self.abort()
            raise

    def abort(self):
        for leg in self.legs.values():
            if leg.subscribed and not leg.started:
                try:
                    ng({"command": "unsubscribe", "call-id": leg.call_id, "to-tag": leg.to_tag})
                except (OSError, ValueError):
                    pass
            leg.subscribed = False
            leg.started = False
        if self.tap_id:
            try:
                tap("DELETE", f"/v1/taps/{self.tap_id}")
            except Exception:
                pass
            self.tap_id = None
        self.started = False

    def stop_leg(self, label):
        leg = self.legs.pop(label, None)
        if leg is None:
            return
        if leg.started:
            try:
                ng({"command": "unsubscribe", "call-id": leg.call_id, "to-tag": leg.to_tag})
            except (OSError, ValueError):
                pass
            print(f"fork stopped sip_ref={ref_of(leg.call_id)}", flush=True)
        if self.started and not self.legs and self.tap_id:
            try:
                tap("DELETE", f"/v1/taps/{self.tap_id}")
            except Exception:
                pass
            self.tap_id = None


def main():
    if not TAP_URL:
        print("fork-agent: FORK_TAP_URL is not set", file=sys.stderr)
        return 1
    pairs = {}    # pair_id -> Pair (pending or started)
    pending = []  # Pairs with one leg, awaiting a partner, in arrival order
    # rtpengine keeps deleted calls for a grace period; calls created before this
    # agent was spawned are ghosts from an earlier run and are never forked. The
    # parent stamps FORK_START_EPOCH at spawn so legs anchored during interpreter
    # startup still count as new.
    ghosts = set()
    epoch_env = os.environ.get("FORK_START_EPOCH", "")
    started_at = float(epoch_env) if epoch_env else time.time()
    while True:
        try:
            listed = ng({"command": "list"})
            calls = listed.get("calls") if isinstance(listed.get("calls"), list) else []
        except (OSError, ValueError):
            calls = []
        now = time.time()
        ghosts.intersection_update(calls)
        live = set(calls)

        for pair in list(pairs.values()):
            for label in list(pair.legs):
                if pair.legs[label].call_id not in live:
                    pair.stop_leg(label)
            if not pair.legs:
                pairs.pop(pair.pair_id, None)
                if pair in pending:
                    pending.remove(pair)

        known = {leg.call_id for pair in pairs.values() for leg in pair.legs.values()}
        for call_id in calls:
            if call_id in known or call_id in ghosts:
                continue
            created = call_created(call_id)
            # rtpengine timestamps are whole seconds; allow a grace window so a leg
            # anchored in the same second the agent spawned is not taken for a ghost.
            if created is not None and created < started_at - 2:
                ghosts.add(call_id)
                continue
            if pending and now - pending[0].first_seen <= PAIR_WINDOW:
                pair = pending.pop(0)
                pair.legs["far"] = Leg(call_id, "far")
            else:
                pair = Pair(call_id.replace("@", "-"))
                pair.legs["near"] = Leg(call_id, "near")
                pending.append(pair)
            pairs[pair.pair_id] = pair
            known.add(call_id)

        for pair in list(pairs.values()):
            if pair.started:
                continue
            ready = len(pair.legs) == 2 or (
                pair.legs and now - pair.first_seen > PAIR_WINDOW)
            if not ready:
                continue
            try:
                pair.start()
                if pair in pending:
                    pending.remove(pair)
            except Exception as exc:
                for leg in pair.legs.values():
                    print(f"fork failed sip_ref={ref_of(leg.call_id)} "
                          f"{type(exc).__name__}: {exc}", flush=True)
        time.sleep(POLL)


if __name__ == "__main__":
    sys.exit(main())
