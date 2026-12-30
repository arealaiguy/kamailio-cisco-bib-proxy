#!/usr/bin/env python3
"""Checks the proxy with a real rtpengine between an emulated phone and OrkAudio.

Needs rtpengine's ng socket on 127.0.0.1:2223 with ports 30000-30100, in the same network
namespace as selftest.py; every party and number is made up."""

import json
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from selftest import ANSWER, CUCM, HERE, OFFER, PROXY, Leg, Recorder, passed

NG = ("127.0.0.1", 2223)
PACKETS = 200
G729_OFFER = ("v=0\r\no=rec 1 1 IN IP4 127.0.0.1\r\ns=-\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
              "m=audio 40000 RTP/AVP 18\r\na=rtpmap:18 G729/8000\r\n"
              "a=fmtp:18 annexb=no\r\na=recvonly\r\n")
G729_ANSWER = ("v=0\r\no=cucm 1 1 IN IP4 127.0.0.10\r\ns=-\r\nc=IN IP4 127.0.0.10\r\nt=0 0\r\n"
               "m=audio 41000 RTP/AVP 18\r\na=rtpmap:18 G729/8000\r\n"
               "a=fmtp:18 annexb=no\r\na=sendonly\r\n")


def bencode(value):
    if isinstance(value, str):
        return f"{len(value)}:{value}".encode()
    if isinstance(value, list):
        return b"l" + b"".join(bencode(v) for v in value) + b"e"
    return b"d" + b"".join(bencode(k) + bencode(v) for k, v in sorted(value.items())) + b"e"


def ng(message):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(3)
        sock.sendto(b"%d " % time.time_ns() + bencode(message), NG)
        return sock.recv(65535)


def port_of(sdp):
    return int(re.search(r"m=audio (\d+)", sdp).group(1))


def udp(host, port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((host, port))
    sock.settimeout(0.5)
    return sock


def play(phone, relay, packets, *listeners):
    """Send at line pace; each listener reads meanwhile, since 200 packets fill a socket."""
    heard = [[] for _ in listeners]

    def listen(sock, seen):
        try:
            while True:
                seen.append(sock.recv(2048))
        except TimeoutError:
            pass

    threads = [threading.Thread(target=listen, args=pair) for pair in zip(listeners, heard)]
    for thread in threads:
        thread.start()
    for packet in packets:
        phone.sendto(packet, ("127.0.0.1", relay))
        time.sleep(0.005)
    for thread in threads:
        thread.join()
    return heard


def stream(ssrc):
    return [struct.pack("!BBHII", 0x80, 0, n, n * 160, ssrc) + bytes([n % 256]) * 160
            for n in range(PACKETS)]


def stream_g729(ssrc):
    return [struct.pack("!BBHII", 0x80, 18, n, n * 160, ssrc) + bytes([(n + ssrc) % 256]) * 40
            for n in range(PACKETS)]


def wait_count(recorder, start, call_id, count, timeout=6):
    end = time.time() + timeout
    while time.time() < end:
        hits = [m for m in recorder.seen
                if m.first.startswith(start) and m.get("Call-ID") == call_id]
        if len(hits) >= count:
            return hits[count - 1]
        time.sleep(0.05)
    raise AssertionError(f"recorder saw {len(hits)}x {start}")


class FakeTap:
    """Stand-in tap receiver: one UDP port per label, answers subscribe offers."""

    PORTS = {"near": 42000, "far": 42001}

    def __init__(self):
        self.taps, self.counter, self.offers = {}, 0, 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, payload, status=200):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                size = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(size) or b"{}")
                if self.path == "/v1/taps":
                    labels = body.get("labels", [])
                    if not (isinstance(labels, list) and len(labels) == 2):
                        self.reply({"detail": "labels must hold both legs"}, 422)
                        return
                    outer.counter += 1
                    tap_id = str(outer.counter)
                    outer.taps[tap_id] = {"labels": labels, "deleted": False}
                    self.reply({"tap_id": tap_id})
                elif self.path.startswith("/v1/taps/") and self.path.endswith("/offer"):
                    outer.offers += 1
                    tap_id = self.path.split("/")[3]
                    sdp = body["sdp"]
                    audio = [line for line in sdp.splitlines() if line.startswith("m=audio ")]
                    if len(audio) != 2 or not all(
                            "RTP/AVP" in line and line.endswith(" 0") for line in audio):
                        self.reply({"detail": "offer refused"}, 409)
                        return
                    out = ["v=0", "o=- 0 0 IN IP4 127.0.0.1", "s=tap",
                           "c=IN IP4 127.0.0.1", "t=0 0"]
                    for port in (42000, 42001):
                        out += [f"m=audio {port} RTP/AVP 0", "a=rtpmap:0 PCMU/8000",
                                "a=recvonly"]
                    self.reply({"sdp": "\r\n".join(out) + "\r\n"})
                else:
                    self.reply({})

            def do_DELETE(self):
                tap_id = self.path.split("/")[3]
                if tap_id in outer.taps:
                    outer.taps[tap_id]["deleted"] = True
                self.reply({})

        self.server = ThreadingHTTPServer(("127.0.0.1", 18099), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def wait_taps(self, count, timeout=10):
        end = time.time() + timeout
        while time.time() < end:
            if len(self.taps) >= count and self.offers >= count:
                return
            time.sleep(0.1)
        raise AssertionError(f"tap receiver saw {len(self.taps)} taps, want {count}")

    def wait_deleted(self, count, timeout=10):
        end = time.time() + timeout
        while time.time() < end:
            if sum(1 for t in self.taps.values() if t["deleted"]) >= count:
                return
            time.sleep(0.1)
        raise AssertionError("taps were not deleted after BYE")


class RelayedLeg(Leg):
    offer = OFFER
    answer_body = ANSWER
    codec_marker = "RTP/AVP 0"

    def invite(self):
        self.send("INVITE", 1)
        reply = self.final()
        assert reply.first.startswith("SIP/2.0 200"), reply.first
        assert self.codec_marker in reply.body, "the recorder's codec changed"
        self.relay = port_of(reply.body)
        assert 30000 <= self.relay <= 30100, "the phone was not pointed at rtpengine"
        assert re.sub(r"m=audio \d+", "", reply.body).count("a=recvonly") == 1
        self.to = reply.get("To")
        self.routes = list(reversed(reply.all("Record-Route")))
        self.target = reply.get("Contact").strip("<>").split(">")[0]
        self.send("ACK", 1, self.answer_body)

    def reinvite(self, cseq, body):
        self.send("INVITE", cseq, body)
        reply = self.final()
        assert reply.first.startswith("SIP/2.0 200"), reply.first
        self.to = reply.get("To")
        # The dialog route set survives re-INVITEs; a 200 without Record-Route keeps it.
        routes = list(reversed(reply.all("Record-Route")))
        if routes:
            self.routes = routes
        self.target = reply.get("Contact").strip("<>").split(">")[0]
        self.send("ACK", cseq)


class RelayedLegG729(RelayedLeg):
    offer = G729_OFFER
    answer_body = G729_ANSWER
    codec_marker = "G729/8000"


def start(**extra):
    env = dict(os.environ, BIB_PROXY_HOME=HERE,
               BIB_PROXY_ADVERTISE="127.0.0.1:5060",
               BIB_PROXY_LISTEN="127.0.0.1:5060",
               BIB_PROXY_RECORDERS="127.0.0.1:5071", **extra)
    proxy = subprocess.Popen(["sh", os.path.join(HERE, "start.sh")], env=env)
    for _ in range(50):
        try:
            socket.create_connection(PROXY, 1).close()
            break
        except OSError:
            time.sleep(0.2)
    return proxy


def media(recorder):
    ork, phone, fork = udp("127.0.0.1", 40000), udp(CUCM, 41000), udp("127.0.0.1", 42000)
    legs = [RelayedLeg("near", 11), RelayedLeg("far", 11)]
    for leg in legs:
        leg.invite()
        ack = recorder.wait("ACK", leg.call_id)
        assert 30000 <= port_of(ack.body) <= 30100, "OrkAudio was not pointed at rtpengine"
    passed("rtpengine is in the path of both legs")

    for ssrc, leg in enumerate(legs, 1):
        sent = stream(ssrc)
        (got,) = play(phone, leg.relay, sent, ork)
        assert got == sent, f"OrkAudio got {len(got)} of {len(sent)} packets, or changed ones"
    passed("OrkAudio gets every packet of both legs byte for byte")

    leg = legs[0]
    asked = ng({"command": "subscribe request", "call-id": leg.call_id, "from-tags": ["near"],
                "to-tag": "fork", "transport-protocol": "RTP/AVP"})
    assert b"6:result2:ok" in asked, asked
    answered = ng({"command": "subscribe answer", "call-id": leg.call_id, "to-tag": "fork",
                   "sdp": OFFER.replace("40000", "42000")})
    assert b"6:result2:ok" in answered, answered
    sent = stream(1)
    got, copied = play(phone, leg.relay, sent, ork, fork)
    assert got == sent, f"with a fork, OrkAudio got {len(got)} of {len(sent)}"
    assert [p[12:] for p in copied] == [p[12:] for p in sent], f"the fork got {len(copied)}"
    passed("a fork gets the same audio while OrkAudio still gets every packet")

    for leg in legs:
        leg.send("BYE", 2)
        assert leg.final().first.startswith("SIP/2.0 200")
    passed("BYE with rtpengine in the path")


def scenario_g729(recorder, start_agent=True):
    recorder.offer = G729_OFFER
    tap = FakeTap()
    rec, phone = udp("127.0.0.1", 40000), udp(CUCM, 41000)
    forks = {label: udp("127.0.0.1", port) for label, port in FakeTap.PORTS.items()}
    agent = None
    if start_agent:
        agent = subprocess.Popen(
            [sys.executable, os.path.join(HERE, "fork_agent.py")],
            env=dict(os.environ, FORK_NG="127.0.0.1:2223", FORK_TAP_URL="http://127.0.0.1:18099",
                     FORK_TRANSCODE_PCMU="1", FORK_START_EPOCH=str(time.time())))
    try:
        legs = [RelayedLegG729("near", 21), RelayedLegG729("far", 21)]
        for leg in legs:
            leg.invite()
            ack = recorder.wait("ACK", leg.call_id)
            assert 30000 <= port_of(ack.body) <= 30100, "recorder was not pointed at rtpengine"
        if start_agent:
            tap.wait_taps(1)
            time.sleep(1)  # let the agent's subscribe answers land in rtpengine
            passed("fork-agent subscribed both G.729 legs")

        legs[0].reinvite(3, G729_ANSWER.replace("a=sendonly", "a=inactive"))
        wait_count(recorder, "INVITE", legs[0].call_id, 2)
        legs[0].reinvite(4, G729_ANSWER)
        wait_count(recorder, "INVITE", legs[0].call_id, 3)
        passed("hold and resume re-INVITEs pass through rtpengine")

        for ssrc, (leg, label) in enumerate(zip(legs, ("near", "far")), 1):
            sent = stream_g729(ssrc)
            if start_agent:
                got, copied = play(phone, leg.relay, sent, rec, forks[label])
                assert got == sent, f"G.729 recorder got {len(got)} of {len(sent)} or changed"
                assert len(copied) == len(sent), f"fork got {len(copied)} of {len(sent)}"
                assert all(packet[1] == 0 for packet in copied), \
                    "fork copy was not transcoded to PCMU"
            else:
                (got,) = play(phone, leg.relay, sent, rec)
                assert got == sent, f"G.729 recorder got {len(got)} of {len(sent)} or changed"
        passed("G.729 relay byte-identical on both legs"
               + ("; fork transcoded to PCMU" if start_agent else ""))

        legs[0].send("BYE", 5)
        assert legs[0].final().first.startswith("SIP/2.0 200")
        legs[1].send("BYE", 2)
        assert legs[1].final().first.startswith("SIP/2.0 200")
        if start_agent:
            tap.wait_deleted(1)
            passed("fork-agent unsubscribes both legs after BYE")
    finally:
        recorder.offer = OFFER
        if agent is not None:
            agent.terminate()
            agent.wait(10)
        tap.close()


def scenario_pcmu_fork(recorder):
    tap = FakeTap()
    rec, phone = udp("127.0.0.1", 40000), udp(CUCM, 41000)
    forks = {label: udp("127.0.0.1", port) for label, port in FakeTap.PORTS.items()}
    agent = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "fork_agent.py")],
        env=dict(os.environ, FORK_NG="127.0.0.1:2223", FORK_TAP_URL="http://127.0.0.1:18099",
                 FORK_TRANSCODE_PCMU="1", FORK_START_EPOCH=str(time.time())))
    try:
        legs = [RelayedLeg("near", 31), RelayedLeg("far", 31)]
        for leg in legs:
            leg.invite()
            ack = recorder.wait("ACK", leg.call_id)
            assert 30000 <= port_of(ack.body) <= 30100, "recorder was not pointed at rtpengine"
        tap.wait_taps(1)
        time.sleep(1)  # let the agent's subscribe answers land in rtpengine
        passed("fork-agent subscribed both PCMU legs")

        for ssrc, (leg, label) in enumerate(zip(legs, ("near", "far")), 1):
            sent = stream(ssrc)
            got, copied = play(phone, leg.relay, sent, rec, forks[label])
            assert got == sent, f"recorder got {len(got)} of {len(sent)} or changed"
            assert [packet[12:] for packet in copied] == [packet[12:] for packet in sent], \
                f"fork got {len(copied)}"
        passed("PCMU fork is byte-identical on both legs")

        legs[0].send("BYE", 2)
        assert legs[0].final().first.startswith("SIP/2.0 200")
        legs[1].send("BYE", 2)
        assert legs[1].final().first.startswith("SIP/2.0 200")
        tap.wait_deleted(1)
        passed("fork-agent unsubscribes both legs after BYE")
    finally:
        if agent is not None:
            agent.terminate()
            agent.wait(10)
        tap.close()


def main():
    recorder = Recorder(5071)
    proxy = start(BIB_PROXY_CUCM_SOURCES=CUCM,
                  BIB_PROXY_RTPENGINE="%s:%d" % NG)
    try:
        media(recorder)
        scenario_g729(recorder, start_agent=False)
        scenario_pcmu_fork(recorder)
    finally:
        proxy.terminate()
        proxy.wait(10)

    proxy = start(BIB_PROXY_CUCM_SOURCES="127.0.0.0/27")
    assert proxy.wait(10) == 1, "a subnet source was accepted"
    passed("a subnet in the allowlist is refused at startup")


if __name__ == "__main__":
    sys.exit(main())
