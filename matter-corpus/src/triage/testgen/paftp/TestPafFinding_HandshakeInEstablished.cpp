/*
 * Written with the skeleton from findings/finding_HandshakeInEstablished.yaml.
 */
#include "PafTestHarness.h"

namespace chip {
namespace WiFiPAF {
namespace testgen {
namespace {

// Finding HandshakeInEstablished: TLA+ event ReceiveHandshakeResponse arrives in phase Established;
// the spec has no rule for it.
// Spec: Core 4.20.3 (PAFTP session establishment) -- CHECK exact subsection and pages.
// Security property: a handshake message injected into an established session must not restart
// or change that session.
TEST_F(PafFindingTest, Finding_HandshakeInEstablished)
{
    // REACH
    ReachEstablished();

    // INJECT: an attacker replays the Commissioner's capabilities request after the session is up
    const CHIP_ERROR injected = DeliverHandshakeRequest();
    MarkInjected();

    // PROBE: the real Commissioner carries on with its first data packet (sn=0, acks our 0)
    Probe(ReceivePacketWithAck(/* ack */ 0, /* sn */ 0, /* payload */ 0xAA));

    // CLASSIFY: checked in order, first match wins
    static const Behaviour kBehaviours[] = {
        { "answers with a new handshake response (session restarted)",
          [](const Observation & o) { return o.sentAtInject > 0; }, /* breaksProperty */ true },
        { "closes the connection (attacker can end the session; review)",
          [](const Observation & o) { return o.closedAtInject > 0 || o.closeCount > 0; }, false },
        { "session breaks: Commissioner's next packet is not delivered",
          [](const Observation & o) { return !o.Delivered(0xAA); }, true },
        { "rejects the message with an error; session continues",
          [](const Observation & o) { return o.injectResult != CHIP_NO_ERROR && o.Delivered(0xAA); }, false },
        { "ignores the message; session continues",
          [](const Observation & o) { return o.Delivered(0xAA); }, false },
    };
    Classify("HandshakeInEstablished", Observe(injected), kBehaviours);
}

} // namespace
} // namespace testgen
} // namespace WiFiPAF
} // namespace chip
