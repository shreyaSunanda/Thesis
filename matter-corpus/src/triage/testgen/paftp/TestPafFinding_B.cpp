/*
 * Finding B written with the skeleton: what the generator should produce from
 * findings/finding_B.yaml and finding_template.cpp.tmpl.
 *
 * Purpose: validate the skeleton. It must reproduce the result of the hand-written
 * TestWiFiPAFEarlyPacket.cpp (early packet queued, delivered after the handshake,
 * Commissioner's real packet sn=1 dropped).
 */
#include "PafTestHarness.h"

namespace chip {
namespace WiFiPAF {
namespace testgen {
namespace {

// Finding B: TLA+ event ReceivePacket arrives in phase Handshake; the spec has no rule for it.
// Spec: Core 4.20.3.3 (PAFTP session establishment); BLEEndPoint closes the connection in this case.
// Security property: no data received before the PAFTP handshake completes may reach the session.
TEST_F(PafFindingTest, Finding_B)
{
    // REACH
    ReachHandshake();

    // INJECT: an attacker's data packet, sn=1, payload 0xEE, before any handshake
    const CHIP_ERROR injected = ReceivePacket(/* sn */ 1, /* payload */ 0xEE);
    MarkInjected();

    // PROBE: the real Commissioner then does the handshake and sends sn=0 (0xAA) and sn=1 (0xBB)
    Probe(ReceiveHandshakeRequest());
    Probe(ReceivePacketWithAck(/* ack */ 0, /* sn */ 0, /* payload */ 0xAA));
    Probe(ReceivePacket(/* sn */ 1, /* payload */ 0xBB));

    // CLASSIFY: checked in order, first match wins
    static const Behaviour kBehaviours[] = {
        { "queues the early packet and delivers it as session data",
          [](const Observation & o) { return o.Delivered(0xEE); }, /* breaksProperty */ true },
        { "closes the connection",
          [](const Observation & o) { return o.closeCount > 0; }, false },
        { "drops the early packet; session continues normally",
          [](const Observation & o) { return o.Delivered(0xAA) && o.Delivered(0xBB); }, false },
    };
    Classify("B", Observe(injected), kBehaviours);
}

} // namespace
} // namespace testgen
} // namespace WiFiPAF
} // namespace chip
