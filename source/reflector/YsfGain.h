#pragma once

// The level of the DN frames that go out to YSF, apart from DMR's
//
// DMR, YSF DN and NXDN get the same AMBE+2 frame from tcd, at the level of its
// OutputGainDMR. YSF radios take it louder than DMR radios do, so tcd has an
// OutputGainYSF of its own; what it differs from OutputGainDMR comes with tcd's
// pings (CTCServer::GetYsfGain) and moves the frames to YSF, in b2 as tcd does
// it (AmbeGain.h). 0 for a module without a tcd, or with one that sends no
// settings: the frame stays.

#include <cstring>
#include "AmbeGain.h"
#include "DVFramePacket.h"
#include "Global.h"

// frame: the protocol's own copy of a DN frame, each frame of a stream once and in
// order (the gain follows the stream); gain: the protocol's, one per protocol
inline void YsfDnGain(CAmbeGain &gain, CDvFramePacket &frame)
{
	// a frame that came in as AMBE+2 and that tcd passed on unchanged stays unchanged here too
	const int db = g_TCServer.GetYsfGain(frame.GetPacketModule(), ECodecType::dmr == frame.GetCodecIn());
	if (0 == db)
		return;
	uint8_t ambe[9];
	memcpy(ambe, frame.GetCodecData(ECodecType::dmr), sizeof(ambe));
	// at most 1.2 dB from frame to frame, as tcd's b2 part: no crackling on quiet frames
	gain.Process(ambe, (uint32_t(uint8_t(frame.GetPacketModule())) << 16) | frame.GetStreamId(), float(db), 1.2f);
	frame.SetDmrData(ambe);
}
