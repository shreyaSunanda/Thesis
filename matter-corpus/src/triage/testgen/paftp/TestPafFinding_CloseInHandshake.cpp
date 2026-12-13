/*
 * Written with the skeleton from findings/finding_CloseInHandshake.yaml.
 */
#include "PafTestHarness.h"

namespace chip {
namespace WiFiPAF {
namespace testgen {
namespace {

// Finding CloseInHandshake: TLA+ event AppCloseSession arrives in phase Handshake;
// the spec has no rule for it.
// Spec: Core 4.20.3 (PAFTP session establishment) -- CHECK exact subsection and pages.
// Security property: once the application has closed the session, no PAFTP session may be
// established on it afterwards.
TEST_F(PafFindingTest, Finding_CloseInHandshake)
{
    // REACH
    ReachHandshake();

    // INJECT: the application closes the session before the handshake has completed
    const CHIP_ERROR injected = AppCloseSession();
    MarkInjected();

    // PROBE: the Commissioner's handshake request arrives afterwards, then its first data packet
    Probe(ReceiveHandshakeRequest());
    Probe(ReceivePacketWithAck(/* ack */ 0, /* sn */ 0, /* payload */ 0xAA));

    // CLASSIFY: checked in order, first match wins
    static const Behaviour kBehaviours[] = {
        { "session still comes up after the close and passes data",
          [](const Observation & o) { return o.Delivered(0xAA); }, /* breaksProperty */ true },
        { "handshake still completes after the close (no data yet)",
          [](const Observation & o) { return o.state == WiFiPAFEndPoint::kState_Connected; }, true },
        { "endpoint is closed",
          [](const Observation & o) { return o.closeCount > 0 || o.state == WiFiPAFEndPoint::kState_Closed; }, false },
        { "handshake ignored, but the endpoint stays open (resource left behind; review)",
          [](const Observation & o) { return o.state == WiFiPAFEndPoint::kState_Ready; }, false },
    };
    Classify("CloseInHandshake", Observe(injected), kBehaviours);
}

} // namespace
} // namespace testgen
} // namespace WiFiPAF
} // namespace chip
