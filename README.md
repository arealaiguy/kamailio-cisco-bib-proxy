# kamailio-cisco-bib-proxy

A lightweight, pure-Kamailio SIP proxy for **Cisco CUCM Built-in Bridge (BIB)** call-recording trunks, with optional `rtpengine` media anchoring and live RTP forking. Built for staged migrations off an existing BIB recorder and for feeding live ASR, analytics, or shadow recording pipelines in parallel with an existing recorder.

No custom C modules. No B2BUA. One ~200-line `kamailio.cfg`, a POSIX shell entrypoint, and an optional zero-dependency Python 3 `fork_agent.py`.

---

## Why this exists

A Cisco phone's Built-in Bridge (BIB) can only fork **one** recording session to a single CUCM Recording Profile destination. When a call starts, CUCM establishes two separate one-way, delayed-offer SIP dialogs to the recorder — one for the agent's audio (`x-nearend`) and one for the caller's audio (`x-farend`), linked by `x-refci` in the `From` URI.

When you need to migrate to a new recorder or feed a second live consumer (real-time transcription, QA, compliance) without disturbing the existing production recorder, you cannot simply add a second Recording Profile to the phone. Putting a stateful Kamailio proxy in front of the existing recorder solves this in three clean phases:

### Phase 1 — Signaling proxy (default, zero media touch)

```
CUCM ──TCP SIP──▶ kamailio-cisco-bib-proxy ──TCP SIP──▶ Legacy BIB Recorder
                                                                        ▲
Cisco Phone / Jabber ─────────────── RTP (direct, unchanged) ───────────┘
```

- Sits in the SIP signaling path between CUCM and the legacy recorder.
- Preserves Cisco's `From`-URI parameters (`x-nearend`, `x-farend`, `x-nearendaddr`, `x-farendaddr`, `x-refci`), `Call-Info`, and delayed-offer SDP (`INVITE` with no SDP → `200 OK` with recorder's offer → `ACK` with phone's answer) byte-for-byte.
- Uses **priority-order dispatching** (`ds_select_dst("1", "8")`, never hash or round-robin) so both BIB legs of a call always land on the same recorder, with automatic failover to the next recorder on timeout or `5xx`.
- Relays CUCM `OPTIONS` pings to the backend recorder and returns `503 Service Unavailable` when all recorders are down so CUCM retires the trunk and fails over cleanly at the Route Group level.
- Logs `rr=1|0` on every `200 OK` so you can verify the legacy recorder echoes `Record-Route` (required for in-dialog `ACK` and `BYE` to stay on the proxy).

### Phase 2 — Media relay & live fork (`BIB_PROXY_RTPENGINE` + optional `BIB_PROXY_FORK_URL`)

```
CUCM ──TCP SIP──▶ kamailio-cisco-bib-proxy ──TCP SIP──▶ Legacy BIB Recorder
                         │  (NG UDP :2223)                      ▲
                         ▼                                      │ RTP (relayed, untouched)
                     rtpengine ◀────────── RTP ───────── Cisco Phone / Jabber
                         │
                         │ subscribe fork (loopback RTP)
                         ▼
                   fork_agent.py ──HTTP──▶ Tap Receiver / Live ASR / New Recorder
```

- Setting `BIB_PROXY_RTPENGINE` compiles in `rtpengine.so` (`-A WITH_RTPENGINE`).
- Handles BIB's **reversed offer/answer order**: the recorder's `200 OK` carries the SDP offer (`rtpengine_offer`) and CUCM's `ACK` carries the SDP answer (`rtpengine_answer`), while also handling normal re-INVITEs (hold/resume) via transaction flag 1.
- **Fail-open by design:** `rtpengine_tout_ms=300`, `rtpengine_retr=1`, `rtpengine_disable_tout=10`. If `rtpengine` is unreachable at call setup, Kamailio logs `media=direct` and passes the SDP unchanged so RTP flows straight to the legacy recorder.
- When `BIB_PROXY_FORK_URL` is also set, `fork_agent.py` polls `rtpengine`'s NG socket, pairs the `near` and `far` BIB legs by arrival order, opens one tap session with both labels, subscribes both legs, and unsubscribes/cleans up on `BYE`.

### Phase 3 — Cutover & retire

Point `BIB_PROXY_RECORDERS` at the new recorder (or point CUCM directly at the new recorder) and retire the proxy.

---

## Benefits by phase

| Phase | What changes | What you gain |
|---|---|---|
| **1. Signaling proxy** | The recording trunk points at Kamailio; RTP still goes straight to the recorder | A control point in front of the recorder with no change to media. Failover to a second recorder, trunk health that reflects the recorder's own state, and rollback by reordering a CUCM route group |
| **2. Relay and fork** | `rtpengine` relays the RTP and can copy it | The existing recorder keeps recording while a second system (live transcription, analytics, a candidate recorder) receives the same audio, so the two can be compared on real calls |
| **3. Cutover** | The new recorder becomes the destination | The switch is a configuration change made after the new system has been checked, and the old recorder can stay as the fallback |

Each phase is useful alone. You can stop at Phase 1.

## Status and limitations

Early release. It has been exercised with a small number of live test calls on one CUCM cluster with one recorder product (Oreka/OrkAudio), plus the self-tests below. It has not been load tested, and other recorders are untested.

- **Fork pairing is by arrival time.** `fork_agent.py` pairs two legs that appear within 3 seconds of each other; it does not read `x-refci`. When calls overlap in that window, legs of **different calls can be paired and their audio delivered as one call**. Use the fork for single-line trials until pairing uses `x-refci`. The relay to the main recorder is unaffected.
- **near/far labels are a best guess** based on the same arrival order.
- **G.729 legs are relayed but not forked** in our tests with transcoding on. A refused fork is retried every half second until the call ends.
- **Fail-open applies at call setup.** If `rtpengine` dies during a call, that call's recording loses its audio.

---

## Configuration

| Variable | Required | Default | Description |
|---|---|---|---|
| `BIB_PROXY_ADVERTISE` | Yes | — | `host:port` that CUCM and the recorder reach this proxy on |
| `BIB_PROXY_CUCM_SOURCES` | Yes | — | Comma-separated IPv4 addresses of **every** CUCM call-processing node (exact IPs only — see gotchas below) |
| `BIB_PROXY_RECORDERS` | Yes | — | Comma-separated `host:port` list of BIB recorders, preferred first |
| `BIB_PROXY_LISTEN` | No | `0.0.0.0:5060` | Local TCP bind `host:port` |
| `BIB_PROXY_RTPENGINE` | No | *(disabled)* | `host:port` of `rtpengine`'s NG UDP socket (e.g. `127.0.0.1:2223`); enables Phase 2 media anchoring |
| `BIB_PROXY_FORK_URL` | No | *(disabled)* | Base URL of a tap receiver HTTP API (e.g. `http://127.0.0.1:8092`); spawns `fork_agent.py` |
| `BIB_PROXY_FORK_TOKEN` | No | *(none)* | Optional `Bearer` token sent in `Authorization` header to `BIB_PROXY_FORK_URL` |
| `BIB_PROXY_FORK_TRANSCODE_PCMU` | No | *(off)* | Set to `1` to ask `rtpengine` to transcode forked copies to PCMU (`RTP/AVP 0`) |
| `BIB_PROXY_HOME` | No | `/opt/bib-proxy` | Directory containing `kamailio.cfg`, `start.sh`, and `fork_agent.py` |

---

## Quick start

### Phase 1 (Docker / Podman)

```bash
docker build -t kamailio-cisco-bib-proxy .

docker run --rm --network host \
  -e BIB_PROXY_ADVERTISE=192.0.2.10:5070 \
  -e BIB_PROXY_LISTEN=0.0.0.0:5070 \
  -e BIB_PROXY_CUCM_SOURCES=192.0.2.20,192.0.2.21 \
  -e BIB_PROXY_RECORDERS=192.0.2.10:5060,192.0.2.11:5060 \
  kamailio-cisco-bib-proxy
```

### Phase 2 (with `rtpengine` in the same network namespace)

Run `rtpengine` with `--delete-delay=0` so ended calls leave `list` immediately:

```bash
rtpengine --foreground --log-stderr \
  --interface=192.0.2.50 \
  --listen-ng=127.0.0.1:2223 \
  --port-min=30000 --port-max=30100 \
  --timeout=3600 --delete-delay=0
```

Then start the proxy pointing at `127.0.0.1:2223`:

```bash
docker run --rm --network host \
  -e BIB_PROXY_ADVERTISE=192.0.2.50:5070 \
  -e BIB_PROXY_LISTEN=0.0.0.0:5070 \
  -e BIB_PROXY_CUCM_SOURCES=192.0.2.20,192.0.2.21 \
  -e BIB_PROXY_RECORDERS=192.0.2.10:5060,192.0.2.11:5060 \
  -e BIB_PROXY_RTPENGINE=127.0.0.1:2223 \
  -e BIB_PROXY_FORK_URL=http://127.0.0.1:8092 \
  -e BIB_PROXY_FORK_TRANSCODE_PCMU=1 \
  kamailio-cisco-bib-proxy
```

---

## CUCM and Kamailio gotchas

Notes from setting this up against CUCM and OrkAudio:

1. **Exact CUCM node IPs in `BIB_PROXY_CUCM_SOURCES` (no CIDR subnets):**
   Kamailio 5.6's `permissions` module (`allow_source_address("1")`) returns `403` when an address is only covered by a subnet entry in `permissions.list`. `start.sh` enforces single IPv4 addresses at startup and exits non-zero if a subnet is given. List every CUCM call-processing subscriber IP explicitly.
2. **CUCM SIP Trunk `Recording Information`:**
   On the CUCM SIP Trunk pointing to the proxy, set **Recording Information** to *"This trunk connects to a recording-enabled gateway"* (`recordingInformation=1` in AXL) and match the legacy trunk's SIP Normalization Script and SIP Profile (`OPTIONS` Ping enabled).
3. **CUCM Route List `Run On All Active Unified CM Nodes`:**
   Ensure `runOnEveryNode=true` on the Route List so every CUCM subscriber activates the proxy trunk instead of falling through to the next Route Group member.
4. **CUCM Route Pattern leading `+`:**
   In CUCM/AXL, E.164 recording destinations like `+12025550100` are stored escaped as `\+12025550100`, and the Route Pattern must be in a partition the Recording Profile's CSS can reach, with `<destination><routeListName>…</routeListName></destination>`.
5. **Avoid co-locating `rtpengine` with a pcap-sniffing recorder (precaution, not tested):**
   A recorder that captures RTP via libpcap on a physical NIC would not see packets the kernel delivers locally on the same host. In Phase 2, run `rtpengine` on a separate host/node from the legacy recorder so relayed RTP arrives on the recorder's physical interface.
6. **Always pass `--delete-delay=0` to `rtpengine` when using `fork_agent.py`:**
   `rtpengine`'s default 30-second delete delay keeps ended calls in NG `list`, which causes the agent to see ghost calls. `fork_agent.py` also filters calls created before `FORK_START_EPOCH - 2s`.
7. **Codec note (G.711 PCMU vs G.729):**
   `fork_agent.py` forks G.711 PCMU (`RTP/AVP 0`) legs cleanly. On legs negotiated as G.729, `rtpengine` may refuse `subscribe answer` when transcoding; the call still relays and records normally to the legacy recorder, and `fork_agent.py` logs `fork failed` without affecting the call.

---

## Tap receiver HTTP contract (`fork_agent.py`)

When `BIB_PROXY_FORK_URL` is set, `fork_agent.py` speaks a minimal 3-endpoint HTTP/JSON contract (with optional `Authorization: Bearer <token>`):

1. `POST /v1/taps` — body `{"call_id": "<pair_id>", "labels": ["near", "far"]}` → returns `{"tap_id": "<id>"}`.
2. `POST /v1/taps/{tap_id}/offer` — body `{"sdp": "<combined two-m-line offer SDP>"}` → returns `{"sdp": "<two-m-line answer SDP>"}`.
3. `DELETE /v1/taps/{tap_id}` — called once both legs leave `rtpengine`'s `list`.

---

## Self-tests

Both tests run completely self-contained on loopback with fake parties and synthetic RTP:

- **`selftest.py`** (Phase 1): Emulated CUCM + two BIB recorders. Verifies dual-leg affinity to one recorder, `From` parameters and SDP pass-through, `BYE` in both directions, `403` to unlisted sources, failover to the secondary recorder, and `OPTIONS` returning `503` when all recorders are down.
- **`selftest_media.py`** (Phase 2): Same proxy paired with a live `rtpengine` (`127.0.0.1:2223`, ports `30000–30100`). Verifies byte-for-byte PCMU and G.729 RTP relay, hold/resume re-INVITEs, `fork_agent.py` pairing + subscribing + unsubscribing both PCMU legs against a mock tap receiver, and startup refusal of subnet allowlist entries.

---

## Privacy & logging

Kamailio and `fork_agent.py` never log phone numbers, SIP URIs, SDP bodies, IP addresses of callers, or raw `Call-ID`s. Every log line identifies a dialog solely by `sip_ref` — the first 12 hex characters of `SHA-256(Call-ID)`.

---

## License

MIT — see [`LICENSE`](LICENSE).
