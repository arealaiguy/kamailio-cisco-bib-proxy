#!/usr/bin/env python3
"""Runs the proxy between an emulated CUCM and two emulated BIB recorders on loopback.

Needs kamailio and python3 in one container; every party and number is made up."""

import os
import socket
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PROXY = ("127.0.0.1", 5060)
CUCM = "127.0.0.10"
STRANGER = "127.0.0.66"
OFFER = "v=0\r\no=rec 1 1 IN IP4 127.0.0.1\r\ns=-\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n" \
        "m=audio 40000 RTP/AVP 0\r\na=recvonly\r\n"
ANSWER = "v=0\r\no=cucm 1 1 IN IP4 127.0.0.10\r\ns=-\r\nc=IN IP4 127.0.0.10\r\nt=0 0\r\n" \
         "m=audio 41000 RTP/AVP 0\r\na=sendonly\r\n"


class Message:
    def __init__(self, head, body):
        lines = head.split("\r\n")
        self.first, self.body = lines[0], body
        self.headers = [tuple(p.strip() for p in x.split(":", 1)) for x in lines[1:]]

    def all(self, name):
        return [v for n, v in self.headers if n.lower() == name.lower()]

    def get(self, name):
        return (self.all(name) or [""])[0]


class Wire:
    def __init__(self, sock):
        self.sock, self.buffer = sock, b""

    def read(self, timeout=15):
        self.sock.settimeout(timeout)
        while True:
            self.buffer = self.buffer.lstrip(b"\r\n")
            head, mark, rest = self.buffer.partition(b"\r\n\r\n")
            if mark:
                message = Message(head.decode(), "")
                size = int(message.get("Content-Length") or 0)
                if len(rest) >= size:
                    message.body = rest[:size].decode()
                    self.buffer = rest[size:]
                    return message
            data = self.sock.recv(65536)
            if not data:
                raise ConnectionError("closed")
            self.buffer += data

    def send(self, first, headers, body=""):
        lines = [first] + [f"{n}: {v}" for n, v in headers]
        lines.append(f"Content-Length: {len(body)}")
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n" + body).encode())


def answer(wire, request, status, extra=(), body=""):
    headers = [("Via", v) for v in request.all("Via")]
    headers += [("Record-Route", v) for v in request.all("Record-Route")]
    to = request.get("To")
    headers += [("From", request.get("From")),
                ("To", to if ";tag=" in to else to + ";tag=rec"),
                ("Call-ID", request.get("Call-ID")), ("CSeq", request.get("CSeq")), *extra]
    wire.send(f"SIP/2.0 {status}", headers, body)


class Recorder:
    def __init__(self, port):
        self.port, self.seen, self.wires = port, [], []
        self.offer = OFFER
        self.listener = socket.socket()
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", port))
        self.listener.listen()
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                sock, _ = self.listener.accept()
            except OSError:
                return
            wire = Wire(sock)
            self.wires.append(wire)
            threading.Thread(target=self.serve, args=(wire,), daemon=True).start()

    def serve(self, wire):
        try:
            while True:
                message = wire.read(3600)
                method = message.first.split()[0]
                if method == "OPTIONS":
                    answer(wire, message, "200 OK")
                    continue
                if method.startswith("SIP/"):
                    self.seen.append(message)
                    continue
                self.seen.append(message)
                if method == "INVITE":
                    contact = f"<sip:rec@127.0.0.1:{self.port};transport=tcp>"
                    answer(wire, message, "200 OK",
                           [("Contact", contact), ("Content-Type", "application/sdp")], self.offer)
                elif method == "BYE":
                    answer(wire, message, "200 OK")
        except OSError:
            return

    def wait(self, start, call_id, timeout=6):
        end = time.time() + timeout
        while time.time() < end:
            for message in list(self.seen):
                if message.first.startswith(start) and message.get("Call-ID") == call_id:
                    return message
            time.sleep(0.05)
        raise AssertionError(f"recorder {self.port} never saw {start}")

    def stop(self):
        self.listener.shutdown(socket.SHUT_RDWR)
        self.listener.close()
        for wire in self.wires:
            wire.sock.close()


def dial(source):
    sock = socket.socket()
    sock.bind((source, 0))
    sock.connect(PROXY)
    return Wire(sock)


class Leg:
    def __init__(self, end, number):
        self.wire = dial(CUCM)
        self.call_id = f"leg-{end}-{number}@cucm.test"
        self.from_ = (f"<sip:1001@cucm.test;x-{end}end;x-refci=26941661"
                      ";x-nearendaddr=1001;x-farendaddr=2002>;tag=" + end)
        self.port = self.wire.sock.getsockname()[1]
        self.to, self.routes, self.target = "<sip:7777@127.0.0.1>", [], "sip:7777@127.0.0.1:5060"

    def send(self, method, cseq, body=""):
        branch = f"z9hG4bK{method}{cseq}{self.port}"
        headers = [("Via", f"SIP/2.0/TCP {CUCM}:{self.port};branch={branch}"),
                   *[("Route", r) for r in self.routes],
                   ("From", self.from_), ("To", self.to), ("Call-ID", self.call_id),
                   ("CSeq", f"{cseq} {method}"), ("Max-Forwards", "70"),
                   ("Contact", f"<sip:1001@{CUCM}:5080;transport=tcp>"),
                   ("Call-Info", "<urn:x-cisco-remotecc:callinfo>;x-test=1"),
                   ("User-Agent", "Cisco-CUCM-emulator")]
        if body:
            headers.append(("Content-Type", "application/sdp"))
        self.wire.send(f"{method} {self.target} SIP/2.0", headers, body)

    def final(self):
        while True:
            message = self.wire.read()
            if not message.first.startswith("SIP/2.0 1"):
                return message

    def invite(self):
        self.send("INVITE", 1)
        reply = self.final()
        assert reply.first.startswith("SIP/2.0 200"), reply.first
        assert reply.body == OFFER, "the recorder's SDP changed"
        self.to = reply.get("To")
        self.routes = list(reversed(reply.all("Record-Route")))
        self.target = reply.get("Contact").strip("<>").split(">")[0]
        assert self.routes, "no Record-Route reached CUCM"
        self.send("ACK", 1, ANSWER)


def check_leg(leg, recorder):
    invite = recorder.wait("INVITE", leg.call_id)
    assert invite.first == f"INVITE sip:7777@127.0.0.1:{recorder.port} SIP/2.0", invite.first
    assert invite.get("From") == leg.from_, "From changed"
    assert invite.get("Call-Info") and invite.get("User-Agent") == "Cisco-CUCM-emulator"
    assert invite.body == "", "the delayed offer changed"
    assert recorder.wait("ACK", leg.call_id).body == ANSWER, "CUCM's SDP answer changed"


def options():
    wire = dial(CUCM)
    wire.send("OPTIONS sip:127.0.0.1:5060 SIP/2.0", [
        ("Via", f"SIP/2.0/TCP {CUCM}:{wire.sock.getsockname()[1]};branch=z9hG4bK{time.time_ns()}"),
        ("From", "<sip:cucm.test>;tag=o"), ("To", "<sip:127.0.0.1>"),
        ("Call-ID", f"o{time.time_ns()}"), ("CSeq", "1 OPTIONS"), ("Max-Forwards", "70")])
    return wire.read().first


def passed(name):
    print(f"PASS {name}", flush=True)


def main():
    first, second = Recorder(5071), Recorder(5072)
    env = dict(os.environ, BIB_PROXY_HOME=HERE,
               BIB_PROXY_ADVERTISE="127.0.0.1:5060",
               BIB_PROXY_LISTEN="127.0.0.1:5060",
               BIB_PROXY_CUCM_SOURCES=CUCM,
               BIB_PROXY_RECORDERS="127.0.0.1:5071,127.0.0.1:5072")
    proxy = subprocess.Popen(["sh", os.path.join(HERE, "start.sh")], env=env)
    try:
        for _ in range(50):
            try:
                socket.create_connection(PROXY, 1).close()
                break
            except OSError:
                time.sleep(0.2)

        legs = [Leg("near", 1), Leg("far", 1)]
        for leg in legs:
            leg.invite()
            check_leg(leg, first)
        passed("both legs reach one recorder with headers and SDP unchanged")

        legs[0].send("BYE", 2)
        assert legs[0].final().first.startswith("SIP/2.0 200")
        first.wait("BYE", legs[0].call_id)
        passed("BYE from CUCM")

        phone = socket.socket()
        phone.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        phone.bind((CUCM, 5080))
        phone.listen()
        phone.settimeout(6)
        invite = first.wait("INVITE", legs[1].call_id)
        back = Wire(socket.create_connection(PROXY))
        back.send(f"BYE {invite.get('Contact').strip('<>')} SIP/2.0", [
            ("Via", "SIP/2.0/TCP 127.0.0.1:5071;branch=z9hG4bKrec"),
            *[("Route", r) for r in invite.all("Record-Route")],
            ("From", legs[1].to), ("To", legs[1].from_), ("Call-ID", legs[1].call_id),
            ("CSeq", "1 BYE"), ("Max-Forwards", "70")])
        inbound = Wire(phone.accept()[0])
        answer(inbound, inbound.read(), "200 OK")
        assert back.read().first.startswith("SIP/2.0 200")
        passed("BYE from recorder")

        assert options().startswith("SIP/2.0 200")
        stranger = Leg("near", 2)
        stranger.wire = dial(STRANGER)
        stranger.send("INVITE", 1)
        assert stranger.final().first.startswith("SIP/2.0 403")
        passed("an unlisted source is refused")

        first.stop()
        legs = [Leg("near", 3), Leg("far", 3)]
        for leg in legs:
            leg.invite()
            check_leg(leg, second)
        passed("both legs fail over to the second recorder")

        second.stop()
        end = time.time() + 50
        while not options().startswith("SIP/2.0 503"):
            assert time.time() < end, "OPTIONS stayed 200 with every recorder down"
            time.sleep(2)
        passed("OPTIONS turns 503 with every recorder down")
    finally:
        proxy.terminate()
        proxy.wait(10)


if __name__ == "__main__":
    sys.exit(main())
