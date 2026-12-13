/*
 * PafTestHarness.h -- the FIXED part of the PAFTP test skeleton.
 *
 * Written once by hand and never edited per finding. Every generated finding test
 * (see finding_template.cpp.tmpl) includes this file and only fills four slots:
 *
 *   REACH    -> ReachHandshake() / ReachEstablished()
 *   INJECT   -> one action from the action library below (the finding's event)
 *   PROBE    -> follow-up actions that make the effect visible (optional)
 *   CLASSIFY -> which listed behaviour the SDK showed, and whether it breaks the property
 *
 * Derived from TestWiFiPAFEarlyPacket.cpp (Finding B). Uses only the public
 * WiFiPAFLayer / WiFiPAFEndPoint API, so it needs no friend access.
 */
#pragma once

#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <utility>
#include <vector>

#include <pw_unit_test/framework.h>

#include <lib/core/CHIPError.h>
#include <lib/core/StringBuilderAdapters.h>
#include <lib/support/CHIPMem.h>
#include <lib/support/TypeTraits.h>
#include <lib/support/logging/CHIPLogging.h>
#include <platform/CHIPDeviceLayer.h>
#include <system/RAIIMockClock.h>
#include <system/SystemLayer.h>
#include <system/SystemPacketBuffer.h>

#include <wifipaf/WiFiPAFLayer.h>
#include <wifipaf/WiFiPAFLayerDelegate.h>
#include <wifipaf/WiFiPAFTP.h>

namespace chip {
namespace WiFiPAF {
namespace testgen {

// ---------------------------------------------------------------------------
// OBSERVE: everything a test can see after an action. Behaviours are written
// as conditions on this struct, never on SDK internals.
// ---------------------------------------------------------------------------
struct Observation
{
    uint8_t state = 0;                        // WiFiPAFEndPoint::mState (kState_* value)
    CHIP_ERROR injectResult = CHIP_NO_ERROR;  // what the injected call returned
    std::vector<uint8_t> delivered;           // first payload byte of each message passed up to the session
    size_t sentCount  = 0;                    // packets the endpoint handed to the transport
    size_t closeCount = 0;                    // times the layer asked the transport to close the session
    size_t probeErrors = 0;                   // PROBE steps whose SDK call returned an error
    // Snapshot taken right after INJECT (MarkInjected), before any PROBE step:
    uint8_t stateAtInject  = 0;
    size_t sentAtInject    = 0;
    size_t closedAtInject  = 0;

    bool Delivered(uint8_t firstByte) const
    {
        for (uint8_t b : delivered)
        {
            if (b == firstByte)
            {
                return true;
            }
        }
        return false;
    }
};

// One possible way the SDK can fill the gap (SpecLens "imagined behaviour").
// Written by a human for each finding; the LLM never edits these.
struct Behaviour
{
    const char * name;
    bool (*matches)(const Observation &);
    bool breaksProperty; // true = this behaviour violates the finding's security property
};

// PAFTP packet header flags, as used on the wire.
constexpr uint8_t kStart = to_underlying(WiFiPAFTP::HeaderFlags::kStartMessage);
constexpr uint8_t kCont  = to_underlying(WiFiPAFTP::HeaderFlags::kContinueMessage);
constexpr uint8_t kEnd   = to_underlying(WiFiPAFTP::HeaderFlags::kEndMessage);
constexpr uint8_t kAck   = to_underlying(WiFiPAFTP::HeaderFlags::kFragmentAck);

class PafFindingTest : public WiFiPAFLayer, private WiFiPAFLayerDelegate, public ::testing::Test
{
public:
    static void SetUpTestSuite()
    {
        ASSERT_EQ(chip::Platform::MemoryInit(), CHIP_NO_ERROR);
        ASSERT_EQ(DeviceLayer::SystemLayer().Init(), CHIP_NO_ERROR);
    }

    static void TearDownTestSuite()
    {
        DeviceLayer::SystemLayer().Shutdown();
        chip::Platform::MemoryShutdown();
    }

    void SetUp() override
    {
        ASSERT_EQ(Init(&DeviceLayer::SystemLayer()), CHIP_NO_ERROR);
        mWiFiPAFTransport = this;
    }

    void TearDown() override
    {
        if (mSessionAdded)
        {
            (void) RmPafSession(PafInfoAccess::kAccSessionId, mSession);
        }
        Shutdown(); // closes any endpoint still open
        mWiFiPAFTransport = nullptr;
    }

    // -----------------------------------------------------------------------
    // REACH: put the endpoint into the TLA+ phase named in the trace.
    // -----------------------------------------------------------------------

    // TLA+ phase "Handshake": endpoint exists, PAFTP handshake not done yet.
    void ReachHandshake()
    {
        ASSERT_EQ(NewEndPoint(&mEp, mSession, mSession.role), CHIP_NO_ERROR);
        ASSERT_NE(mEp, nullptr);
        ASSERT_EQ(AddPafSession(PafInfoAccess::kAccSessionId, mSession), CHIP_NO_ERROR);
        mSessionAdded = true;
        mEp->mState   = WiFiPAFEndPoint::kState_Ready;
    }

    // TLA+ phase "Established": handshake completed.
    void ReachEstablished()
    {
        ReachHandshake();
        ASSERT_EQ(ReceiveHandshakeRequest(), CHIP_NO_ERROR);
        ASSERT_EQ(mEp->mState, WiFiPAFEndPoint::kState_Connected);
        ResetRecorder(); // only record what happens after the phase is reached
    }

    // -----------------------------------------------------------------------
    // ACTION LIBRARY: one helper per TLA+ event (the adapter, as in AgentRFC).
    // Each returns what the SDK call returned, so INJECT can record it.
    // -----------------------------------------------------------------------

    // TLA+ ReceiveHandshakeResponse. The device under test is the Publisher, so the
    // SDK-side event is "receive the Commissioner's capabilities request, send our
    // response, transport confirms the write". CHECK: model and SDK roles match.
    CHIP_ERROR ReceiveHandshakeRequest()
    {
        ReturnErrorOnFailure(DeliverHandshakeRequest());
        return HandleWriteConfirmed(mSession, true);
    }

    // Only the arrival of the capabilities request, without the transport's write
    // confirmation. Use this as INJECT when the handshake message is the unexpected event.
    CHIP_ERROR DeliverHandshakeRequest()
    {
        static constexpr uint8_t kCapReq[] = { 0x65, 0x6c, 0x04, 0x00, 0x00, 0x00, 0x5e, 0x01, 0x06 };
        auto buf                            = System::PacketBufferHandle::NewWithData(kCapReq, sizeof(kCapReq));
        return OnWiFiPAFMessageReceived(mSession, std::move(buf)) ? CHIP_NO_ERROR : CHIP_ERROR_INTERNAL;
    }

    // TLA+ ReceivePacket: one complete (start+end) data packet with a 1-byte payload.
    CHIP_ERROR ReceivePacket(uint8_t sn, uint8_t payload)
    {
        const uint8_t pkt[] = { static_cast<uint8_t>(kStart | kEnd), sn, 0x01, 0x00, payload };
        return Inject(pkt, sizeof(pkt));
    }

    // Same, but also acknowledging our sequence number `ack`.
    CHIP_ERROR ReceivePacketWithAck(uint8_t ack, uint8_t sn, uint8_t payload)
    {
        const uint8_t pkt[] = { static_cast<uint8_t>(kStart | kEnd | kAck), ack, sn, 0x01, 0x00, payload };
        return Inject(pkt, sizeof(pkt));
    }

    // TLA+ ReceiveAck: stand-alone acknowledgement. CHECK: wire format against WiFiPAFTP.cpp.
    CHIP_ERROR ReceiveAck(uint8_t ack, uint8_t sn)
    {
        const uint8_t pkt[] = { kAck, ack, sn };
        return Inject(pkt, sizeof(pkt));
    }

    // TLA+ ReceiveBeginSegment / ReceiveMidSegment / ReceiveEndSegment:
    // a multi-packet SDU, one 1-byte piece at a time. totalLen is the full SDU length.
    CHIP_ERROR ReceiveBeginSegment(uint8_t sn, uint16_t totalLen, uint8_t payload)
    {
        const uint8_t pkt[] = { kStart, sn, static_cast<uint8_t>(totalLen & 0xFF), static_cast<uint8_t>(totalLen >> 8), payload };
        return Inject(pkt, sizeof(pkt));
    }
    CHIP_ERROR ReceiveMidSegment(uint8_t sn, uint8_t payload)
    {
        const uint8_t pkt[] = { kCont, sn, payload };
        return Inject(pkt, sizeof(pkt));
    }
    CHIP_ERROR ReceiveEndSegment(uint8_t sn, uint8_t payload)
    {
        const uint8_t pkt[] = { kEnd, sn, payload };
        return Inject(pkt, sizeof(pkt));
    }

    // TLA+ SendSDU / SendPacket: the application sends one message.
    CHIP_ERROR SendSDU(uint8_t payload)
    {
        const uint8_t data[] = { payload };
        return mEp->Send(System::PacketBufferHandle::NewWithData(data, sizeof(data)));
    }

    // TLA+ SDUComplete (tentative): the transport confirms our last write.
    CHIP_ERROR ConfirmWrite(bool ok = true) { return HandleWriteConfirmed(mSession, ok); }

    // TLA+ HandshakeTimeout / AckTimeout / SendAckTimeout: let `ms` pass and run expired timers.
    // Uses the mock clock, as TestWiFiPAFLayer does; only possible in sockets builds.
    void LetTimePass(uint32_t ms)
    {
#if CHIP_SYSTEM_CONFIG_USE_SOCKETS
        mClock.AdvanceMonotonic(System::Clock::Milliseconds64(ms));
        static_cast<System::LayerSelectLoop &>(DeviceLayer::SystemLayer()).PrepareEvents();
        static_cast<System::LayerSelectLoop &>(DeviceLayer::SystemLayer()).HandleEvents();
#else
        GTEST_SKIP() << "timer events need a sockets build";
#endif
    }

    // PROBE: wrap each follow-up step so its result is recorded, not discarded.
    void Probe(CHIP_ERROR result)
    {
        if (result != CHIP_NO_ERROR)
        {
            mProbeErrors++;
        }
    }

    // TLA+ AppCloseSession. The real path: when the publish is cancelled or terminated, the Linux
    // platform calls RmPafSession() (ConnectivityManagerImpl_WiFiPafWpaSupplicant.cpp,
    // OnNanPublishTerminated). It clears the session record; it does not close the endpoint.
    CHIP_ERROR AppCloseSession()
    {
        mSessionAdded = false;
        return RmPafSession(PafInfoAccess::kAccSessionId, mSession);
    }

    // Call right after INJECT: records what the SDK did in response to the event itself.
    void MarkInjected()
    {
        mStateAtInject  = (mEp != nullptr) ? static_cast<uint8_t>(mEp->mState) : 0xFF;
        mSentAtInject   = mSentCount;
        mClosedAtInject = mCloseCount;
    }

    // -----------------------------------------------------------------------
    // OBSERVE and CLASSIFY
    // -----------------------------------------------------------------------
    Observation Observe(CHIP_ERROR injectResult) const
    {
        Observation obs;
        obs.state        = (mEp != nullptr) ? static_cast<uint8_t>(mEp->mState) : 0xFF;
        obs.injectResult = injectResult;
        obs.delivered    = mDelivered;
        obs.sentCount    = mSentCount;
        obs.closeCount   = mCloseCount;
        obs.probeErrors  = mProbeErrors;
        obs.stateAtInject  = mStateAtInject;
        obs.sentAtInject   = mSentAtInject;
        obs.closedAtInject = mClosedAtInject;
        return obs;
    }

    // Reports which behaviour the SDK showed. The test FAILS only if no listed behaviour
    // matches (the SDK did something nobody predicted -> a human must look).
    // Whether the property is broken is reported, not asserted: that is the triage verdict.
    template <size_t N>
    void Classify(const char * findingId, const Observation & obs, const Behaviour (&behaviours)[N])
    {
        const Behaviour * hit = nullptr;
        for (const Behaviour & b : behaviours)
        {
            if (b.matches(obs))
            {
                hit = &b;
                break;
            }
        }
        if (hit == nullptr)
        {
            printf("[TRIAGE] finding=%s behaviour=UNKNOWN property=NEEDS_HUMAN state=%u delivered=%zu sent=%zu closed=%zu\n",
                   findingId, obs.state, obs.delivered.size(), obs.sentCount, obs.closeCount);
            ADD_FAILURE() << "No listed behaviour matched; review this finding by hand";
            return;
        }
        printf("[TRIAGE] finding=%s behaviour=\"%s\" property=%s\n", findingId, hit->name,
               hit->breaksProperty ? "VIOLATED" : "HOLDS");
        printf("[EVIDENCE] finding=%s inject=%s stateAtInject=%u sentAtInject=%zu | final: state=%u delivered=%zu "
               "sent=%zu closed=%zu probeErrors=%zu\n",
               findingId, obs.injectResult.Format(), obs.stateAtInject, obs.sentAtInject, obs.state, obs.delivered.size(),
               obs.sentCount, obs.closeCount, obs.probeErrors);
    }

protected:
    // Recorder: the transport side of the endpoint.
    CHIP_ERROR WiFiPAFMessageReceived(WiFiPAFSession & RxInfo, System::PacketBufferHandle && msg) override
    {
        mDelivered.push_back(msg->DataLength() > 0 ? msg->Start()[0] : 0x00);
        return CHIP_NO_ERROR;
    }
    CHIP_ERROR WiFiPAFMessageSend(WiFiPAFSession & TxInfo, System::PacketBufferHandle && msg) override
    {
        mSentCount++;
        return CHIP_NO_ERROR;
    }
    CHIP_ERROR WiFiPAFCloseSession(WiFiPAFSession & SessionInfo) override
    {
        mCloseCount++;
        return CHIP_NO_ERROR;
    }
    bool WiFiPAFResourceAvailable() override { return true; }

    CHIP_ERROR Inject(const uint8_t * bytes, size_t len)
    {
        auto buf = System::PacketBufferHandle::NewWithData(bytes, len);
        return mEp->Receive(std::move(buf));
    }

    void ResetRecorder()
    {
        mDelivered.clear();
        mSentCount  = 0;
        mCloseCount = 0;
        mProbeErrors = 0;
    }

    WiFiPAFSession mSession = {
        .role          = kWiFiPafRole_Publisher,
        .id            = 1,
        .peer_id       = 1,
        .peer_addr     = { 0xd0, 0x17, 0x69, 0xee, 0x7f, 0x3c },
        .nodeId        = 1,
        .discriminator = 0xF00,
    };
    WiFiPAFEndPoint * mEp = nullptr;
    bool mSessionAdded    = false;

    std::vector<uint8_t> mDelivered;
    size_t mSentCount  = 0;
    size_t mCloseCount = 0;
    size_t mProbeErrors = 0;
    uint8_t mStateAtInject  = 0;
    size_t mSentAtInject    = 0;
    size_t mClosedAtInject  = 0;

#if CHIP_SYSTEM_CONFIG_USE_SOCKETS
    // Lives for the whole test so every timer is scheduled against the mock clock.
    System::Clock::Internal::RAIIMockClock mClock;
#endif
};

} // namespace testgen
} // namespace WiFiPAF
} // namespace chip
