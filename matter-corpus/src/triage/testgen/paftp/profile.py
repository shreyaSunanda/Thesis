"""PAFTP harness profile: what the generator may put into the template's slots.

Everything here mirrors PafTestHarness.h and the TLA+ model
tla_models/core_4.20.3_session/PAFTPSessionNaive.tla. When a tool is added to
the harness, it is added here too; the generator refuses anything not listed.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
HARNESS = HERE / "PafTestHarness.h"
TEMPLATE = HERE / "finding_template.cpp.tmpl"
FINDINGS_DIR = HERE / "findings"
GENERATED_DIR = HERE / "generated"
TEST_PREFIX = "TestPafFinding_"
SDK_TEST_DIR = "src/wifipaf/tests"  # relative to the SDK root

# REACH: TLA+ phase -> harness tool. "Closed" has no findings (the model ignores events there).
PHASE_TO_REACH = {
    "Handshake": "ReachHandshake",
    "Established": "ReachEstablished",
}

# TLA+ event -> harness tools allowed for INJECT. An event with an empty list has no
# SDK-side tool yet; the generator refuses such findings instead of guessing.
EVENT_TO_ACTIONS = {
    "ReceiveHandshakeResponse": ["ReceiveHandshakeRequest", "DeliverHandshakeRequest"],
    "HandshakeTimeout": ["LetTimePass"],
    "SendPacket": [],  # no public SDK call sends a single PAFTP packet; open question
    "ReceiveAck": ["ReceiveAck"],
    "AckTimeout": ["LetTimePass"],
    "ReceivePacket": ["ReceivePacket", "ReceivePacketWithAck"],
    "SendAckTimeout": ["LetTimePass"],
    "SendSDU": ["SendSDU"],
    "SDUComplete": ["ConfirmWrite"],
    "ReceiveBeginSegment": ["ReceiveBeginSegment"],
    "ReceiveMidSegment": ["ReceiveMidSegment"],
    "ReceiveEndSegment": ["ReceiveEndSegment"],
    "AppCloseSession": ["AppCloseSession"],
}


@dataclass(frozen=True)
class Param:
    name: str
    kind: str  # "u8", "u16", "u32", "bool"
    hex: bool = False  # render as 0xNN (payload bytes)


@dataclass(frozen=True)
class Action:
    params: tuple[Param, ...] = ()
    returns_error: bool = True  # False: the harness function returns void


# Harness tools that INJECT and PROBE may call, with their parameters in call order.
ACTIONS = {
    "ReceiveHandshakeRequest": Action(),
    "DeliverHandshakeRequest": Action(),
    "ReceivePacket": Action((Param("sn", "u8"), Param("payload", "u8", hex=True))),
    "ReceivePacketWithAck": Action((Param("ack", "u8"), Param("sn", "u8"), Param("payload", "u8", hex=True))),
    "ReceiveAck": Action((Param("ack", "u8"), Param("sn", "u8"))),
    "ReceiveBeginSegment": Action((Param("sn", "u8"), Param("totalLen", "u16"), Param("payload", "u8", hex=True))),
    "ReceiveMidSegment": Action((Param("sn", "u8"), Param("payload", "u8", hex=True))),
    "ReceiveEndSegment": Action((Param("sn", "u8"), Param("payload", "u8", hex=True))),
    "SendSDU": Action((Param("payload", "u8", hex=True),)),
    "ConfirmWrite": Action((Param("ok", "bool"),)),
    "LetTimePass": Action((Param("ms", "u32"),), returns_error=False),
    "AppCloseSession": Action(),
}

# Argument names whose values must all differ within one form (o.Delivered(x) tells
# messages apart by their first payload byte).
DISTINCT_PARAMS = {"payload"}

KIND_MAX = {"u8": 0xFF, "u16": 0xFFFF, "u32": 0xFFFFFFFF}

# What a behaviour condition may refer to: the Observation struct in the harness.
OBS_FIELDS = {
    "state", "injectResult", "sentCount", "closeCount", "probeErrors",
    "stateAtInject", "sentAtInject", "closedAtInject",
}
OBS_METHODS = {"Delivered"}  # o.Delivered(<byte>)
CONSTANTS = {
    "kState_Ready": "WiFiPAFEndPoint::kState_Ready",
    "kState_Connecting": "WiFiPAFEndPoint::kState_Connecting",
    "kState_Aborting": "WiFiPAFEndPoint::kState_Aborting",
    "kState_Connected": "WiFiPAFEndPoint::kState_Connected",
    "kState_Closing": "WiFiPAFEndPoint::kState_Closing",
    "kState_Closed": "WiFiPAFEndPoint::kState_Closed",
    "CHIP_NO_ERROR": "CHIP_NO_ERROR",
}

# --------------------------------------------------------------------------- LLM step
# What the LLM is told about each tool and about PAFTP values (fill_values.py).
# Written by hand, like the harness; the LLM never edits these.
ACTION_DOCS = {
    "ReceiveHandshakeRequest": "the Commissioner's PAFTP handshake request arrives; the device answers and the session comes up",
    "DeliverHandshakeRequest": "only the arrival of a PAFTP handshake request (no write confirmation)",
    "ReceivePacket": "one complete PAFTP data packet arrives: sequence number sn, one payload byte",
    "ReceivePacketWithAck": "one complete PAFTP data packet that also acknowledges the device's packet number ack",
    "ReceiveAck": "a stand-alone acknowledgement of the device's packet number ack, itself numbered sn",
    "ReceiveBeginSegment": "first piece of a multi-packet message of totalLen bytes",
    "ReceiveMidSegment": "middle piece of a multi-packet message",
    "ReceiveEndSegment": "last piece of a multi-packet message",
    "SendSDU": "the device's application sends a one-byte message",
    "ConfirmWrite": "the transport confirms (ok=true) or fails (ok=false) the device's last write",
    "LetTimePass": "ms milliseconds pass and expired timers fire",
    "AppCloseSession": "the device's application closes the PAFTP session",
}

VALUE_NOTES = """\
- The device under test is the Commissionable Device (PAFTP Publisher). The other side is the Commissioner.
- Sequence numbers are 8-bit and count each sender's packets separately. After the handshake, the
  device's handshake response is its packet 0; the Commissioner's first data packet has sn=0 and
  acknowledges the device's packet 0 (ack=0); each further packet from the same sender adds 1.
- Payload bytes are markers: the test tells messages apart only by their first byte, so every
  payload in the test must be different.
- An injected event is most informative when it looks like traffic a real peer could send at that
  point (for example, a sequence number the real session is about to use), not when it is
  malformed and trivially rejected.
- Durations (ms) must be longer than the PAFTP timer the step is meant to expire.
"""
