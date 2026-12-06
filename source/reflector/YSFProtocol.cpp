//  Copyright © 2015 Jean-Luc Deltombe (LX3JL). All rights reserved.

// urfd -- The universal reflector
// Copyright © 2021 Thomas A. Early N7TAE
//
// This program is free software: you can redistribute it and/or modify
// it under the terms of the GNU General Public License as published by
// the Free Software Foundation, either version 3 of the License, or
// (at your option) any later version.
//
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
// GNU General Public License for more details.
//
// You should have received a copy of the GNU General Public License
// along with this program.  If not, see <https://www.gnu.org/licenses/>.


#include <string.h>
#include "CRC.h"
#include "YSFPayload.h"
#include "YSFClient.h"
#include "YSFUtils.h"
#include "YSFVW.h"
#include "YSFGps.h"
#include "YSFProtocol.h"
#include "Global.h"
#include "YsfGain.h"

#define REG_NAME_SIZE 16
#define REG_DESC_SIZE 14

////////////////////////////////////////////////////////////////////////////////////////
// constructor
CYsfProtocol::CYsfProtocol()
{
	m_seqNo = 0;
}

////////////////////////////////////////////////////////////////////////////////////////
// operation

bool CYsfProtocol::Initialize(const char *type, const EProtocol ptype, const uint16_t port, const bool has_ipv4, const bool has_ipv6)
{
	// config data
	m_AutolinkModule = g_Configure.GetAutolinkModule(g_Keys.ysf.autolinkmod);
	m_EnableDGID = g_Configure.GetBoolean(g_Keys.ysf.enabledgid);
	m_RegistrationId = g_Configure.GetUnsigned(g_Keys.ysf.ysfreflectordb.id);
	m_RegistrationName.assign(g_Configure.GetString(g_Keys.ysf.ysfreflectordb.name));
	m_RegistrationDesc.assign(g_Configure.GetString(g_Keys.ysf.ysfreflectordb.description));
	m_RegistrationName.resize(REG_NAME_SIZE, ' ');
	m_RegistrationDesc.resize(REG_DESC_SIZE, ' ');

	// base class
	if (! CProtocol::Initialize(type, ptype, port, has_ipv4, has_ipv6))
		return false;

	// init the wiresx cmd handler, whose replies wake the task
	m_WiresxCmdHandler.SetWake([this] { Wake(); });
	if (! m_WiresxCmdHandler.Init())
		return false;

	// update time
	m_LastKeepaliveTime.start();

	return true;
}

void CYsfProtocol::Close(void)
{
	// base class
	CProtocol::Close();

	// and close wiresx handler
	m_WiresxCmdHandler.Close();
}

////////////////////////////////////////////////////////////////////////////////////////
// task

void CYsfProtocol::Task(void)
{
	int        iWiresxCmd;
	int        iWiresxArg;
	CBuffer    Buffer;
	CIp        Ip;
	CCallsign  Callsign;
	CYSFFICH   Fich;
	CWiresxCmd WiresxCmd;

	std::unique_ptr<CDvHeaderPacket>               Header;
	std::array<std::unique_ptr<CDvFramePacket>, 5> Frames;
	std::unique_ptr<CDvFramePacket>                LastFrame;

	// handle outgoing packets
	{
		// any packet to go ?
		CWiresxPacketQueue *queue = m_WiresxCmdHandler.GetPacketQueue();
		while ( !queue->empty() )
		{
			CWiresxPacket packet = queue->front();
			queue->pop();
			Send(packet.GetBuffer(), packet.GetIp());
		}
		m_WiresxCmdHandler.ReleasePacketQueue();
	}

	// handle incoming packets
	if ( ReceiveDS(Buffer, Ip, WaitTime()) )
	{
		// crack the packet
		// WiresX commands must be checked before voice packets (both are YSFD/155 bytes)
		if ( IsValidwirexPacket(Buffer, &Fich, &Callsign, &iWiresxCmd, &iWiresxArg) )
		{
			WiresxCmd = CWiresxCmd(Ip, Callsign, iWiresxCmd, iWiresxArg);
			m_WiresxCmdHandler.GetCmdQueue()->push(WiresxCmd);
			m_WiresxCmdHandler.ReleaseCmdQueue();
		}
		else if ( IsValidDvPacket(Buffer, &Fich) )
		{
			if ( IsValidDvFramePacket(Ip, Fich, Buffer, Header, Frames) )
			{
				// 5 frames, 2 in the first VW frame
				for ( auto &frame : Frames )
					if ( frame )
						OnDvFramePacketIn(frame, &Ip);
			}
			else if ( IsValidDvHeaderPacket(Ip, Fich, Buffer, Header, Frames) )
			{
				// node linked and callsign muted?
				if ( g_GateKeeper.MayTransmit(Header->GetMyCallsign(), Ip, EProtocol::ysf, Header->GetRpt2Module())  )
				{
					// handle it
					OnDvHeaderPacketIn(Header, Ip, Fich.getSQ());
					//OnDvFramePacketIn(Frames[0], &Ip);
					//OnDvFramePacketIn(Frames[1], &Ip);
				}
			}
			else if ( IsValidDvLastFramePacket(Ip, Fich, Buffer, LastFrame) )
			{
				OnDvFramePacketIn(LastFrame, &Ip);
			}
		}
		else if ( IsValidConnectPacket(Buffer, &Callsign) )
		{
			//std::cout << "YSF keepalive/connect packet from " << Callsign << " at " << Ip << std::endl;

			// callsign authorized?
			if ( g_GateKeeper.MayLink(Callsign, Ip, EProtocol::ysf) )
			{
				// acknowledge the request
				EncodeConnectAckPacket(&Buffer);
				Send(Buffer, Ip);

				// add client if needed
				CClients *clients = g_Reflector.GetClients();
				std::shared_ptr<CClient>client = clients->FindClient(Callsign, Ip, EProtocol::ysf);
				// client already connected ?
				if ( client == nullptr )
				{
					std::cout << "YSF connect packet from " << Callsign << " at " << Ip << std::endl;

					// create the client
					auto newclient = std::make_shared<CYsfClient>(Callsign, Ip);

					// aautolink, if enabled
					if (' ' != m_AutolinkModule)
						newclient->SetReflectorModule(m_AutolinkModule);

					// and append
					clients->AddClient(newclient);
				}
				else
				{
					client->Alive();
				}
				// and done
				g_Reflector.ReleaseClients();
			}
		}
		else if ( IsValidDisconnectPacket(Buffer) )
		{
			std::cout << "YSF disconnect packet from " << Ip << std::endl;

			// find client
			CClients *clients = g_Reflector.GetClients();
			std::shared_ptr<CClient>client = clients->FindClient(Ip, EProtocol::ysf);
			if ( client != nullptr )
			{
				// remove it
				clients->RemoveClient(client);
				// and acknowledge the disconnect
				//EncodeDisconnectPacket(&Buffer);
				//Send(Buffer, Ip);
			}
			g_Reflector.ReleaseClients();
		}
		else if ( IsValidServerStatusPacket(Buffer) )
		{
			std::cout << "YSF server status enquiry from " << Ip << std::endl;
			// reply
			EncodeServerStatusPacket(&Buffer);
			Send(Buffer, Ip);
		}
		else if ( IsValidInfoPacket(Buffer) )
		{
			// Do nothing
		}
		else if ( IsValidAckPacket(Buffer) )
		{
			// Do nothing
		}
		else if ( IsValidOptionsPacket(Buffer) )
		{
			// Do nothing
		}
		else
		{
#ifdef DEBUG
			std::string title("Unknown YSF packet from ");
			title += Ip.GetAddress();
			Buffer.Dump(title);
#endif
		}
	}

	// handle end of streaming timeout
	CheckStreamsTimeout();

	// handle queue from reflector
	HandleQueue();

	// keep client alive
	if ( m_LastKeepaliveTime.time() > YSF_KEEPALIVE_PERIOD )
	{
		//
		HandleKeepalives();

		// update time
		m_LastKeepaliveTime.start();
	}
}

////////////////////////////////////////////////////////////////////////////////////////
// streams helpers

void CYsfProtocol::OnDvHeaderPacketIn(std::unique_ptr<CDvHeaderPacket> &Header, const CIp &Ip, uint8_t dgid)
{
	// find the stream
	auto stream = GetStream(Header->GetStreamId(), &Ip);
	// a repeated header of its own stream: nothing to do (it does not keep the
	// stream alive, the voice does)
	if ( !stream )
	{
		// no stream open yet, open a new one
		CCallsign my(Header->GetMyCallsign());
		CCallsign rpt1(Header->GetRpt1Callsign());
		CCallsign rpt2(Header->GetRpt2Callsign());

		// find this client
		std::shared_ptr<CClient>client = g_Reflector.GetClients()->FindClient(Ip, EProtocol::ysf);
		if ( client )
		{
			// get client callsign
			rpt1 = client->GetCallsign();

			// module selection by DGID
			if (m_EnableDGID && dgid >= 10 && dgid <= 35) {
				char newModule = 'A' + (dgid - 10);
				if (client->GetReflectorModule() != newModule) {
					std::cout << "YSF: DGID module switch for " << client->GetCallsign() << " from " << client->GetReflectorModule() << " to " << newModule << std::endl;
					client->SetReflectorModule(newModule);
				}
			}

			// get module it's linked to
			auto m = client->GetReflectorModule();
			Header->SetRpt2Module(m);
			rpt2.SetCSModule(m);

			// and try to open the stream
			if ( (stream = g_Reflector.OpenStream(Header, client)) != nullptr )
			{
				// keep the handle
				m_Streams[stream->GetStreamId()] = stream;
			}
		}
		// release
		g_Reflector.ReleaseClients();

		// update last heard
		if ( g_Reflector.IsValidModule(rpt2.GetCSModule()) && (stream || g_Reflector.ShowsHeard(rpt2.GetCSModule(), client)) )
		{
			g_Reflector.GetUsers()->Hearing(my, rpt1, rpt2, "YSF");
			g_Reflector.ReleaseUsers();
		}
	}
}

////////////////////////////////////////////////////////////////////////////////////////
// queue helper

void CYsfProtocol::HandleQueue(void)
{
	while (! m_Queue.IsEmpty())
	{
		// get the packet
		auto packet = m_Queue.Pop();

		// get our sender's id
		const auto mod = packet->GetPacketModule();
		auto &cache = m_StreamsCache[mod];

		// encode, the end of a stream can take two packets
		std::vector<CBuffer> buffers;

		// check if it's header
		if ( packet->IsDvHeader() )
		{
			// update local stream cache
			// this relies on queue feeder setting valid module id
			cache.m_dvHeader = CDvHeaderPacket((CDvHeaderPacket &)*packet.get());
			cache.m_uiPending = 0;
			cache.m_uiFrameId = 0;
			cache.m_vwImbe.clear();
			cache.m_uiVwFrames = 0;
			cache.m_uiVwCounter = 1;

			// an IMBE stream (VW, P25) on a module without transcoder goes out as VW, else DN
			cache.m_bVW = !g_Reflector.IsTranscoded(mod) && (packet->GetCodecIn() == ECodecType::p25);
			buffers.emplace_back();
			if ( cache.m_bVW )
				EncodeVWHeaderPacket(cache.m_dvHeader, YSF_FI_HEADER, 0, &buffers.back());
			else
				EncodeYSFHeaderPacket(cache.m_dvHeader, &buffers.back());
		}
		else
		{
			if ( cache.m_bVW )
				HandleVWFrame(cache, *packet, buffers);
			else
				HandleDNFrame(cache, *packet, buffers);
		}
		// send it
		if ( ! buffers.empty() )
		{
			// and push it to all our clients linked to the module and who are not streaming in
			CClients *clients = g_Reflector.GetClients();
			auto it = clients->begin();
			std::shared_ptr<CClient>client = nullptr;
			while ( (client = clients->FindNextClient(EProtocol::ysf, it)) != nullptr )
			{
				// is this client busy ?
				if ( !client->IsAMaster() && (client->GetReflectorModule() == packet->GetPacketModule()) )
				{
					// no, send the packets
					for ( const auto &buffer : buffers )
						Send(buffer, client->GetIp());
				}
			}
			g_Reflector.ReleaseClients();
		}
	}
}

void CYsfProtocol::HandleDNFrame(CYsfStreamCacheItem &cache, CPacket &packet, std::vector<CBuffer> &buffers) const
{
	// check if it's a last frame
	if ( packet.IsLastPacket() )
	{
		// a group of 5 that is not complete (sources that are not YSF) goes out filled
		// with silence, or the listeners lose its frames
		if ( cache.m_uiPending > 0 )
		{
			for ( uint8_t i = cache.m_uiPending; i < 5; i++ )
				cache.m_dvFrames[i] = CDvFramePacket(AMBE72_SILENCE, 0, 0, false);
			buffers.emplace_back();
			EncodeYSFPacket(cache.m_dvHeader, cache.m_dvFrames, &buffers.back());
			cache.m_uiFrameId = cache.m_dvFrames[0].GetYsfPacketFrameId();
			cache.m_uiPending = 0;
		}
		// encode it
		buffers.emplace_back();
		EncodeLastYSFPacket(cache.m_dvHeader, cache.m_uiFrameId, &buffers.back());
	}
	// otherwise, just a regular DV frame
	else
	{
		// update local stream cache or send triplet when needed
		uint8_t sid = packet.GetYsfPacketSubId();
		if (sid <= 4)
		{
			cache.m_dvFrames[sid] = CDvFramePacket((CDvFramePacket &)packet);
			YsfDnGain(m_DnGain, cache.m_dvFrames[sid]);
			cache.m_uiPending = sid + 1;
			if ( sid == 4 )
			{
				buffers.emplace_back();
				EncodeYSFPacket(cache.m_dvHeader, cache.m_dvFrames, &buffers.back());
				cache.m_uiFrameId = cache.m_dvFrames[0].GetYsfPacketFrameId();
				cache.m_uiPending = 0;
			}
		}
	}
}

void CYsfProtocol::HandleVWFrame(CYsfStreamCacheItem &cache, CPacket &packet, std::vector<CBuffer> &buffers) const
{
	// the last packet's IMBE frame is silence; it fills the last VW frame like the rest
	std::array<uint8_t, 11> f;
	const uint8_t *imbe = ((CDvFramePacket &)packet).GetCodecData(ECodecType::p25);
	memcpy(f.data(), imbe ? imbe : IMBE11_SILENCE, 11);
	cache.m_vwImbe.push_back(f);
	const bool last = packet.IsLastPacket();
	for (;;)
	{
		// as a Yaesu radio sends: FN 0 FT 1 (radio id + 2), FN 1 FT 1 (5), then FN 0 FT 0 (5 each)
		const uint8_t fn = (cache.m_uiVwFrames == 1U) ? 1U : 0U;
		const uint8_t ft = (cache.m_uiVwFrames < 2U) ? 1U : 0U;
		const unsigned *offs;
		const size_t need = CYsfVW::Offsets(fn, ft, &offs);
		if ( cache.m_vwImbe.empty() || (cache.m_vwImbe.size() < need && !last) )
			break;
		while ( cache.m_vwImbe.size() < need )
		{
			std::array<uint8_t, 11> s;
			memcpy(s.data(), IMBE11_SILENCE, 11);
			cache.m_vwImbe.push_back(s);
		}
		buffers.emplace_back();
		EncodeVWPacket(cache.m_dvHeader, fn, ft, cache.m_vwImbe.data(), cache.m_uiVwCounter++, &buffers.back());
		cache.m_vwImbe.erase(cache.m_vwImbe.begin(), cache.m_vwImbe.begin() + need);
		if ( cache.m_uiVwFrames < 2U )
			cache.m_uiVwFrames++;
	}
	if ( last )
	{
		buffers.emplace_back();
		EncodeVWHeaderPacket(cache.m_dvHeader, YSF_FI_TERMINATOR, cache.m_uiVwCounter, &buffers.back());
		cache.m_bVW = false;
		cache.m_vwImbe.clear();
	}
}

////////////////////////////////////////////////////////////////////////////////////////
// keepalive helpers

void CYsfProtocol::HandleKeepalives(void)
{
	// YSF protocol keepalive request is client tasks
	// here, just check that all clients are still alive
	// and disconnect them if not

	// iterate on clients
	CClients *clients = g_Reflector.GetClients();
	auto it = clients->begin();
	std::shared_ptr<CClient>client = nullptr;
	while ( (client = clients->FindNextClient(EProtocol::ysf, it)) != nullptr )
	{
		// is this client busy ?
		if ( client->IsAMaster() )
		{
			// yes, just tickle it
			client->Alive();
		}
		// check it's still with us
		else if ( !client->IsAlive() )
		{
			// no, remove it
			std::cout << "YSF client " << client->GetCallsign() << " keepalive timeout" << std::endl;
			clients->RemoveClient(client);
		}

	}
	g_Reflector.ReleaseClients();
}

////////////////////////////////////////////////////////////////////////////////////////
// DV packet decoding helpers

bool CYsfProtocol::IsValidConnectPacket(const CBuffer &Buffer, CCallsign *callsign)
{
	uint8_t tag[] = { 'Y','S','F','P' };

	bool valid = false;
	if ( (Buffer.size() == 14) && (Buffer.Compare(tag, sizeof(tag)) == 0) )
	{
		callsign->SetCallsign(Buffer.data()+4, 8);
		callsign->SetCSModule(YSF_MODULE_ID);
		valid = (callsign->IsValid());
	}
	return valid;
}

bool CYsfProtocol::IsValidDisconnectPacket(const CBuffer &Buffer)
{
	uint8_t tag[] = { 'Y','S','F','U' };

	if ( (Buffer.size() == 14) && (Buffer.Compare(tag, sizeof(tag)) == 0) )
	{
		return true;
	}
	return false;
}

bool CYsfProtocol::IsValidDvPacket(const CBuffer &Buffer, CYSFFICH *Fich)
{
	uint8_t tag[] = { 'Y','S','F','D' };

	bool valid = false;

	if ( (Buffer.size() == 155) && (Buffer.Compare(tag, sizeof(tag)) == 0) )
	{
		// decode YSH fich
		if ( Fich->decode(&(Buffer.data()[40])) )
		{
			// voice: DN (V/D mode 2), V/D mode 1 (DN with more data, the same AMBE+2) and VW
			// (voice FR mode, IMBE); data FR (Wires-X and the like) is not voice
			valid = (Fich->getDT() == YSF_DT_VD_MODE2) || (Fich->getDT() == YSF_DT_VD_MODE1) || (Fich->getDT() == YSF_DT_VOICE_FR_MODE);
		}
	}
	return valid;
}


bool CYsfProtocol::IsValidDvHeaderPacket(const CIp &Ip, const CYSFFICH &Fich, const CBuffer &Buffer, std::unique_ptr<CDvHeaderPacket> &header, std::array<std::unique_ptr<CDvFramePacket>, 5> &frames)
{
	CCallsign csMY;
	// DV header ?
	if ( Fich.getFI() == YSF_FI_HEADER )
	{
		// get stream id
		uint32_t uiStreamId = PeerStreamId(Ip);

		// get header data
		CYSFPayload ysfPayload;
		if ( ysfPayload.processHeaderData((unsigned char *)&(Buffer.data()[35])) )
		{
			// build DVHeader
			char sz[YSF_CALLSIGN_LENGTH+1];
			memcpy(sz, &(Buffer.data()[14]), YSF_CALLSIGN_LENGTH);
			sz[YSF_CALLSIGN_LENGTH] = 0;

			for(uint32_t i = 0; i < YSF_CALLSIGN_LENGTH; ++i){
				if( (sz[i] == '/') || (sz[i] == '\\') || (sz[i] == '-') || (sz[i] == ' ') ){
					sz[i] = 0;
				}
			}

			csMY = CCallsign((const char *)sz);
			memcpy(sz, &(Buffer.data()[4]), YSF_CALLSIGN_LENGTH);
			sz[YSF_CALLSIGN_LENGTH] = 0;
			CCallsign rpt1 = CCallsign((const char *)sz);
			rpt1.SetCSModule(YSF_MODULE_ID);
			CCallsign rpt2 = m_ReflectorCallsign;
			// as YSF protocol does not provide a module-tranlatable
			// destid, set module to none and rely on OnDvHeaderPacketIn()
			// to later fill it with proper value
			rpt2.SetCSModule(' ');

			// and packet
			header = std::unique_ptr<CDvHeaderPacket>(new CDvHeaderPacket(csMY, CCallsign("CQCQCQ"), rpt1, rpt2, uiStreamId, Fich.getFN()));
			// a new transmission: its position (GPS in the data channel) is read again
			m_Gps.Of(uiStreamId).Reset();
			if ( Fich.getDT() == YSF_DT_VOICE_FR_MODE )
				header->SetCodecIn(ECodecType::p25);	// VW: IMBE, the codec of P25
		}
		// and 2 DV Frames
		{
			uint8_t  uiAmbe[9];
			memset(uiAmbe, 0x00, sizeof(uiAmbe));
			frames[0] = std::unique_ptr<CDvFramePacket>(new CDvFramePacket(uiAmbe, uiStreamId, Fich.getFN(), 0, 0, csMY, false));
			frames[1] = std::unique_ptr<CDvFramePacket>(new CDvFramePacket(uiAmbe, uiStreamId, Fich.getFN(), 1, 0, csMY, false));
		}

		// check validity of packets
		if ( header && frames[0] && frames[1] && frames[0]->IsValid() && frames[1]->IsValid() )
			return true;

	}
	return false;
}

bool CYsfProtocol::IsValidDvFramePacket(const CIp &Ip, const CYSFFICH &Fich, const CBuffer &Buffer, std::unique_ptr<CDvHeaderPacket> &header, std::array<std::unique_ptr<CDvFramePacket>, 5> &frames)
{
	// is it DV frame ?
	if ( Fich.getFI() == YSF_FI_COMMUNICATIONS )
	{
		// get stream id: the peer's open stream, else a new one (late entry)
		uint32_t uiStreamId = PeerStreamId(Ip);
		auto stream = GetStream(uiStreamId, &Ip);
		if ( !stream )
		{
			// once per stream id and peer: a talker refused (module busy) tries again and again
			if (LogOnce(1, Ip, uint16_t(uiStreamId)))
				std::cerr << "Late entry YSF voice frame, creating YSF header on " << Ip << std::endl;
			CCallsign csMY;
			char sz[YSF_CALLSIGN_LENGTH+1];
			memcpy(sz, &(Buffer.data()[14]), YSF_CALLSIGN_LENGTH);
			sz[YSF_CALLSIGN_LENGTH] = 0;

			for(uint32_t i = 0; i < YSF_CALLSIGN_LENGTH; ++i){
				if( (sz[i] == '/') || (sz[i] == '\\') || (sz[i] == '-') || (sz[i] == ' ') ){
					sz[i] = 0;
				}
			}

			csMY = CCallsign((const char *)sz);
			memcpy(sz, &(Buffer.data()[4]), YSF_CALLSIGN_LENGTH);
			sz[YSF_CALLSIGN_LENGTH] = 0;
			CCallsign rpt1 = CCallsign((const char *)sz);
			rpt1.SetCSModule(YSF_MODULE_ID);
			CCallsign rpt2 = m_ReflectorCallsign;
			rpt2.SetCSModule(' ');
			header = std::unique_ptr<CDvHeaderPacket>(new CDvHeaderPacket(csMY, CCallsign("CQCQCQ"), rpt1, rpt2, uiStreamId, Fich.getFN()));
			// late entry is a new transmission too: its position is read again
			m_Gps.Of(uiStreamId).Reset();
			if ( Fich.getDT() == YSF_DT_VOICE_FR_MODE )
				header->SetCodecIn(ECodecType::p25);	// VW: IMBE, the codec of P25

			if ( g_GateKeeper.MayTransmit(header->GetMyCallsign(), Ip, EProtocol::ysf, header->GetRpt2Module())  )
			{
				OnDvHeaderPacketIn(header, Ip, Fich.getSQ());
			}
		}

		// VW: IMBE frames, to the transcoder as P25 (the same codec); the first frame after the
		// header has 2 of them and the radio id
		if ( Fich.getDT() == YSF_DT_VOICE_FR_MODE )
		{
			const uint8_t *payload = &(Buffer.data()[65]);
			if ( Fich.getFN() == 0U && Fich.getFT() == 1U )
			{
				std::array<uint8_t, 20> id;
				if ( CYsfVW::DecodeData(payload, id.data()) )
				{
					m_VwRadioId.Of(uint16_t(uiStreamId)) = id;
				}
			}
			const unsigned *offs;
			const unsigned n = CYsfVW::Offsets(Fich.getFN(), Fich.getFT(), &offs);
			for ( unsigned i = 0; i < 5; i++ )
			{
				frames[i].reset();
				if ( i < n )
				{
					uint8_t imbe[11];
					CYsfVW::DecodeImbe(payload + offs[i], imbe);
					frames[i] = std::unique_ptr<CDvFramePacket>(new CDvFramePacket(imbe, uiStreamId, false));
					if ( !frames[i]->IsValid() )
						return false;
				}
			}
			return true;
		}

		// get DV frames
		uint8_t   ambe0[9];
		uint8_t   ambe1[9];
		uint8_t   ambe2[9];
		uint8_t   ambe3[9];
		uint8_t   ambe4[9];
		uint8_t *ambes[5] = { ambe0, ambe1, ambe2, ambe3, ambe4 };
		if ( Fich.getDT() == YSF_DT_VD_MODE1 )
		{
			// V/D mode 1: each block of 18 bytes is 9 bytes of data and the AMBE+2 frame as DMR has
			// it (MMDVMHost's YSFPayload::processVDMode1Audio regenerates it with the DMR tables)
			for ( unsigned i = 0; i < 5; i++ )
				memcpy(ambes[i], &(Buffer.data()[65 + 18 * i + 9]), 9);
		}
		else
			CYsfUtils::DecodeVD2Vchs((unsigned char *)&(Buffer.data()[35]), ambes);

		char sz[YSF_CALLSIGN_LENGTH+1];
        ::memcpy(sz, &(Buffer.data()[14]), YSF_CALLSIGN_LENGTH);
        sz[YSF_CALLSIGN_LENGTH] = 0;

        for(uint32_t i = 0; i < YSF_CALLSIGN_LENGTH; ++i){
			if( (sz[i] == '/') || (sz[i] == '\\') || (sz[i] == '-') || (sz[i] == ' ') ){
				sz[i] = 0;
			}
		}

        CCallsign csMY = CCallsign((const char *)sz);

		// the position in the data channel (DT1/DT2 of DN, DT1.. of V/D mode 1) goes to the
		// last heard list, as D-Star's DPRS and M17's GNSS
		{
			CYSFPayload payload;
			uint8_t dt[20];
			double lat, lon;
			bool got = false;
			if ( Fich.getDT() == YSF_DT_VD_MODE1 )
				got = payload.readVDMode1Data(&(Buffer.data()[35]), dt) && m_Gps.Of(uiStreamId).AddVD1(Fich.getFN(), Fich.getFT(), dt, lat, lon);
			else
				got = payload.readVDMode2Data(&(Buffer.data()[35]), dt) && m_Gps.Of(uiStreamId).AddVD2(Fich.getFN(), Fich.getFT(), dt, lat, lon);
			if ( got )
			{
				g_Reflector.GetUsers()->Location(csMY, lat, lon);
				g_Reflector.ReleaseUsers();
			}
		}

		// get DV frames
		uint8_t fid = Buffer.data()[34];
		frames[0] = std::unique_ptr<CDvFramePacket>(new CDvFramePacket(ambe0, uiStreamId, Fich.getFN(), 0, fid, csMY, false));
		frames[1] = std::unique_ptr<CDvFramePacket>(new CDvFramePacket(ambe1, uiStreamId, Fich.getFN(), 1, fid, csMY, false));
		frames[2] = std::unique_ptr<CDvFramePacket>(new CDvFramePacket(ambe2, uiStreamId, Fich.getFN(), 2, fid, csMY, false));
		frames[3] = std::unique_ptr<CDvFramePacket>(new CDvFramePacket(ambe3, uiStreamId, Fich.getFN(), 3, fid, csMY, false));
		frames[4] = std::unique_ptr<CDvFramePacket>(new CDvFramePacket(ambe4, uiStreamId, Fich.getFN(), 4, fid, csMY, false));

		// check validity of packets
		if ( frames[0] && frames[0]->IsValid() && frames[1] && frames[1]->IsValid() && frames[2] && frames[2]->IsValid() && frames[3] && frames[3]->IsValid() && frames[4] && frames[4]->IsValid() )
			return true;
	}
	return false;
}

bool CYsfProtocol::IsValidDvLastFramePacket(const CIp &Ip, const CYSFFICH &Fich, const CBuffer &Buffer, std::unique_ptr<CDvFramePacket> &lastframe)
{
	// DV header ?
	if ( Fich.getFI() == YSF_FI_TERMINATOR )
	{
		// get stream id
		uint32_t uiStreamId = PeerStreamId(Ip);

		// get DV frame: the terminator carries no voice, the last packet is silence
		{
			char sz[YSF_CALLSIGN_LENGTH+1];
			::memcpy(sz, &(Buffer.data()[14]), YSF_CALLSIGN_LENGTH);
			sz[YSF_CALLSIGN_LENGTH] = 0;

			for(uint32_t i = 0; i < YSF_CALLSIGN_LENGTH; ++i){
				if( (sz[i] == '/') || (sz[i] == '\\') || (sz[i] == '-') || (sz[i] == ' ') ){
					sz[i] = 0;
				}
			}

			CCallsign csMY = CCallsign((const char *)sz);

			if ( Fich.getDT() == YSF_DT_VOICE_FR_MODE )
				lastframe = std::unique_ptr<CDvFramePacket>(new CDvFramePacket(IMBE11_SILENCE, uiStreamId, true));
			else
				lastframe = std::unique_ptr<CDvFramePacket>(new CDvFramePacket(AMBE72_SILENCE, uiStreamId, Fich.getFN(), 0, 0, csMY, true));
		}

		// check validity of packets
		if ( lastframe && lastframe->IsValid() )
			return true;
	}
	return false;
}

////////////////////////////////////////////////////////////////////////////////////////
// DV packet encoding helpers

void CYsfProtocol::EncodeConnectAckPacket(CBuffer *Buffer) const
{
	uint8_t tag[] = { 'Y','S','F','P','R','E','F','L','E','C','T','O','R',0x20 };

	Buffer->Set(tag, sizeof(tag));
}

bool CYsfProtocol::EncodeYSFHeaderPacket(const CDvHeaderPacket &Header, CBuffer *Buffer) const
{
	uint8_t tag[]  = { 'Y','S','F','D' };
	uint8_t dest[] = { 'A','L','L',' ',' ',' ',' ',' ',' ',' ' };
	char  sz[YSF_CALLSIGN_LENGTH];
	uint8_t fichd[YSF_FICH_LENGTH_BYTES];

	// tag
	Buffer->Set(tag, sizeof(tag));
	// rpt1
	memset(sz, ' ', sizeof(sz));
	Header.GetRpt1Callsign().GetCallsignString(sz);
	sz[::strlen(sz)] = ' ';
	Buffer->Append((uint8_t *)sz, YSF_CALLSIGN_LENGTH);
	// my
	memset(sz, ' ', sizeof(sz));
	Header.GetMyCallsign().GetCallsignString(sz);
	sz[::strlen(sz)] = ' ';
	Buffer->Append((uint8_t *)sz, YSF_CALLSIGN_LENGTH);
	// dest
	Buffer->Append(dest, 10);
	// net frame counter
	Buffer->Append((uint8_t)0x00);
	// FS
	Buffer->Append((uint8_t *)YSF_SYNC_BYTES, YSF_SYNC_LENGTH_BYTES);
	// FICH
	CYSFFICH fich;
	fich.setFI(YSF_FI_HEADER);
	fich.setCS(2U);
	//fich.setFN(Header.GetYsfPacketId());
	fich.setFN(0U);
	fich.setFT(7U);
	fich.setDev(0U);
	fich.setMR(YSF_MR_BUSY);
	fich.setDT(YSF_DT_VD_MODE2);
	fich.setSQL(0U);
	fich.setSQ(ModuleToDGID(Header.GetPacketModule()));
	fich.encode(fichd);
	Buffer->Append(fichd, YSF_FICH_LENGTH_BYTES);
	// payload
	unsigned char csd1[20U], csd2[20U];
	memset(csd1, '*', YSF_CALLSIGN_LENGTH);
	memset(csd1 + YSF_CALLSIGN_LENGTH, ' ', YSF_CALLSIGN_LENGTH);
	Header.GetMyCallsign().GetCallsignString(sz);
	memcpy(csd1 + YSF_CALLSIGN_LENGTH, sz, ::strlen(sz));
	memset(csd2, ' ', YSF_CALLSIGN_LENGTH + YSF_CALLSIGN_LENGTH);
	CYSFPayload payload;
	uint8_t temp[120];
	payload.writeHeader(temp, csd1, csd2);
	Buffer->Append(temp+30, 120-30);

	// done
	return true;
}

bool CYsfProtocol::EncodeYSFPacket(const CDvHeaderPacket &Header, const CDvFramePacket *DvFrames, CBuffer *Buffer) const
{
	uint8_t tag[]  = { 'Y','S','F','D' };
	uint8_t dest[] = { 'A','L','L',' ',' ',' ',' ',' ',' ',' ' };
	uint8_t gps[]  = { 0x52,0x22,0x61,0x5F,0x27,0x03,0x5E,0x20,0x20,0x20 };
	char  sz[YSF_CALLSIGN_LENGTH];
	uint8_t fichd[YSF_FICH_LENGTH_BYTES];

	// tag
	Buffer->Set(tag, sizeof(tag));
	// rpt1
	memset(sz, ' ', sizeof(sz));
	Header.GetRpt1Callsign().GetCallsignString(sz);
	sz[::strlen(sz)] = ' ';
	Buffer->Append((uint8_t *)sz, YSF_CALLSIGN_LENGTH);
	// my
	memset(sz, ' ', sizeof(sz));
	Header.GetMyCallsign().GetCallsignString(sz);
	sz[::strlen(sz)] = ' ';
	Buffer->Append((uint8_t *)sz, YSF_CALLSIGN_LENGTH);
	// dest
	Buffer->Append(dest, 10);
	// net frame counter
	Buffer->Append(DvFrames[0].GetYsfPacketFrameId());
	// FS
	Buffer->Append((uint8_t *)YSF_SYNC_BYTES, YSF_SYNC_LENGTH_BYTES);
	// FICH
	CYSFFICH fich;
	fich.setFI(YSF_FI_COMMUNICATIONS);
	fich.setCS(2U);
	fich.setFN(DvFrames[0].GetYsfPacketId());
	// FN runs 0..7 through the VD mode 2 DCH cycle (dest, src, down, up, rem1/2,
	// rem3/4, DT1, DT2), so the frame total is 7
	fich.setFT(7U);
	fich.setDev(0U);
	fich.setMR(YSF_MR_BUSY);
	fich.setDT(YSF_DT_VD_MODE2);
	fich.setSQL(0U);
	fich.setSQ(ModuleToDGID(Header.GetPacketModule()));
	fich.encode(fichd);
	Buffer->Append(fichd, YSF_FICH_LENGTH_BYTES);
	// payload
	CYSFPayload payload;
	uint8_t temp[120];
	memset(temp, 0x00, sizeof(temp));
	// DV
	for ( int i = 0; i < 5; i++ )
	{
		CYsfUtils::EncodeVD2Vch((unsigned char *)DvFrames[i].GetCodecData(ECodecType::dmr), temp+35+(18*i));
	}
	// data
	switch (DvFrames[0].GetYsfPacketId())
	{
	case 0:
		// Dest
		payload.writeVDMode2Data(temp, (const unsigned char*)"**********");
		break;
	case 1:
		// Src
		memset(sz, ' ', sizeof(sz));
		Header.GetMyCallsign().GetCallsignString(sz);
		sz[::strlen(sz)] = ' ';
		payload.writeVDMode2Data(temp, (const unsigned char*)sz);
		break;
	case 2:
		// Down
		memset(sz, ' ', sizeof(sz));
		Header.GetRpt1Callsign().GetCallsignString(sz);
		sz[::strlen(sz)] = ' ';
		payload.writeVDMode2Data(temp, (const unsigned char*)sz);
		break;
	case 5:
		// Rem3+4
		// we need to provide a fake radioid for radios
		// to display src callsign
		payload.writeVDMode2Data(temp, (const unsigned char*)"     G0gBJ");
		break;
	case 6:
		// DT1
		// we need to issue a fake gps string with proper terminator
		// and crc for radios to display src callsign
		payload.writeVDMode2Data(temp, gps);
		break;
	default:
		payload.writeVDMode2Data(temp, (const unsigned char*)"          ");
		break;

	}
	Buffer->Append(temp+30, 120-30);

	// done
	return true;
}

bool CYsfProtocol::EncodeLastYSFPacket(const CDvHeaderPacket &Header, uint8_t lastfid, CBuffer *Buffer) const
{
	uint8_t tag[]  = { 'Y','S','F','D' };
	uint8_t dest[] = { 'A','L','L',' ',' ',' ',' ',' ',' ',' ' };
	char  sz[YSF_CALLSIGN_LENGTH];
	uint8_t fichd[YSF_FICH_LENGTH_BYTES];

	// tag
	Buffer->Set(tag, sizeof(tag));
	// rpt1
	memset(sz, ' ', sizeof(sz));
	Header.GetRpt1Callsign().GetCallsignString(sz);
	sz[::strlen(sz)] = ' ';
	Buffer->Append((uint8_t *)sz, YSF_CALLSIGN_LENGTH);
	// my
	memset(sz, ' ', sizeof(sz));
	Header.GetMyCallsign().GetCallsignString(sz);
	sz[::strlen(sz)] = ' ';
	Buffer->Append((uint8_t *)sz, YSF_CALLSIGN_LENGTH);
	// dest
	Buffer->Append(dest, 10);
	// net frame counter, one on from the last voice packet, and bit 0 marks the end
	// of the transmission (YSFGateway and MMDVMHost look at it, not at the FICH)
	Buffer->Append((uint8_t)(((lastfid + 2U) & 0xFEU) | 0x01U));
	// FS
	Buffer->Append((uint8_t *)YSF_SYNC_BYTES, YSF_SYNC_LENGTH_BYTES);
	// FICH
	CYSFFICH fich;
	fich.setFI(YSF_FI_TERMINATOR);
	fich.setCS(2U);
	//fich.setFN(Header.GetYsfPacketId());
	fich.setFN(0U);
	fich.setFT(7U);
	fich.setDev(0U);
	fich.setMR(YSF_MR_BUSY);
	fich.setDT(YSF_DT_VD_MODE2);
	fich.setSQL(0U);
	fich.setSQ(ModuleToDGID(Header.GetPacketModule()));
	fich.encode(fichd);
	Buffer->Append(fichd, YSF_FICH_LENGTH_BYTES);
	// payload
	unsigned char csd1[20U], csd2[20U];
	memset(csd1, '*', YSF_CALLSIGN_LENGTH);
	memset(csd1 + YSF_CALLSIGN_LENGTH, ' ', YSF_CALLSIGN_LENGTH);
	Header.GetMyCallsign().GetCallsignString(sz);
	memcpy(csd1 + YSF_CALLSIGN_LENGTH, sz, ::strlen(sz));
	memset(csd2, ' ', YSF_CALLSIGN_LENGTH + YSF_CALLSIGN_LENGTH);
	CYSFPayload payload;
	uint8_t temp[120];
	payload.writeHeader(temp, csd1, csd2);
	Buffer->Append(temp+30, 120-30);

	// done
	return true;
}

void CYsfProtocol::StreamClosed(uint16_t streamid)
{
	m_Gps.Erase(streamid);	// the VW radio id stays a while (m_VwRadioId)
	CProtocol::StreamClosed(streamid);
}

void CYsfProtocol::VwRadioId(const CDvHeaderPacket &Header, uint8_t *id20) const
{
	const auto *id = m_VwRadioId.Find(Header.GetStreamId());
	if ( id )
		memcpy(id20, id->data(), 20);
	else
		memset(id20, ' ', 20);
}

// VW header (YSF_FI_HEADER) or terminator (YSF_FI_TERMINATOR): CSD1 = dest (***** + the radio id) +
// src, CSD2 = src twice, as a Yaesu radio sends them; the counter's bit 0 marks the end
void CYsfProtocol::EncodeVWHeaderPacket(const CDvHeaderPacket &Header, uint8_t fi, uint8_t counter, CBuffer *Buffer) const
{
	uint8_t tag[]  = { 'Y','S','F','D' };
	uint8_t dest[] = { 'A','L','L',' ',' ',' ',' ',' ',' ',' ' };
	char  sz[YSF_CALLSIGN_LENGTH];
	char  my[YSF_CALLSIGN_LENGTH];
	uint8_t fichd[YSF_FICH_LENGTH_BYTES];

	Buffer->Set(tag, sizeof(tag));
	memset(sz, ' ', sizeof(sz));
	Header.GetRpt1Callsign().GetCallsignString(sz);
	sz[::strlen(sz)] = ' ';
	Buffer->Append((uint8_t *)sz, YSF_CALLSIGN_LENGTH);
	memset(my, ' ', sizeof(my));
	Header.GetMyCallsign().GetCallsignString(my);
	my[::strlen(my)] = ' ';
	Buffer->Append((uint8_t *)my, YSF_CALLSIGN_LENGTH);
	Buffer->Append(dest, 10);
	Buffer->Append((uint8_t)(((counter << 1) & 0xFEU) | (fi == YSF_FI_TERMINATOR ? 0x01U : 0x00U)));
	Buffer->Append((uint8_t *)YSF_SYNC_BYTES, YSF_SYNC_LENGTH_BYTES);
	CYSFFICH fich;
	fich.setFI(fi);
	fich.setCS(2U);
	fich.setFN(0U);
	fich.setFT(0U);
	fich.setDev(0U);
	fich.setMR(YSF_MR_BUSY);
	fich.setDT(YSF_DT_VOICE_FR_MODE);
	fich.setSQL(0U);
	fich.setSQ(ModuleToDGID(Header.GetPacketModule()));
	fich.encode(fichd);
	Buffer->Append(fichd, YSF_FICH_LENGTH_BYTES);
	uint8_t id[20];
	VwRadioId(Header, id);
	unsigned char csd1[20U], csd2[20U];
	memset(csd1, '*', 5);
	memcpy(csd1 + 5, id + 15, 5);
	memcpy(csd1 + YSF_CALLSIGN_LENGTH, my, YSF_CALLSIGN_LENGTH);
	memcpy(csd2, my, YSF_CALLSIGN_LENGTH);
	memcpy(csd2 + YSF_CALLSIGN_LENGTH, my, YSF_CALLSIGN_LENGTH);
	CYSFPayload payload;
	uint8_t temp[120];
	payload.writeHeader(temp, csd1, csd2);
	Buffer->Append(temp+30, 120-30);
}

void CYsfProtocol::EncodeVWPacket(const CDvHeaderPacket &Header, uint8_t fn, uint8_t ft, const std::array<uint8_t, 11> *imbe, uint8_t counter, CBuffer *Buffer) const
{
	uint8_t tag[]  = { 'Y','S','F','D' };
	uint8_t dest[] = { 'A','L','L',' ',' ',' ',' ',' ',' ',' ' };
	char  sz[YSF_CALLSIGN_LENGTH];
	uint8_t fichd[YSF_FICH_LENGTH_BYTES];

	Buffer->Set(tag, sizeof(tag));
	memset(sz, ' ', sizeof(sz));
	Header.GetRpt1Callsign().GetCallsignString(sz);
	sz[::strlen(sz)] = ' ';
	Buffer->Append((uint8_t *)sz, YSF_CALLSIGN_LENGTH);
	memset(sz, ' ', sizeof(sz));
	Header.GetMyCallsign().GetCallsignString(sz);
	sz[::strlen(sz)] = ' ';
	Buffer->Append((uint8_t *)sz, YSF_CALLSIGN_LENGTH);
	Buffer->Append(dest, 10);
	Buffer->Append((uint8_t)((counter << 1) & 0xFEU));
	Buffer->Append((uint8_t *)YSF_SYNC_BYTES, YSF_SYNC_LENGTH_BYTES);
	CYSFFICH fich;
	fich.setFI(YSF_FI_COMMUNICATIONS);
	fich.setCS(2U);
	fich.setFN(fn);
	fich.setFT(ft);
	fich.setDev(0U);
	fich.setMR(YSF_MR_BUSY);
	fich.setDT(YSF_DT_VOICE_FR_MODE);
	fich.setSQL(0U);
	fich.setSQ(ModuleToDGID(Header.GetPacketModule()));
	fich.encode(fichd);
	Buffer->Append(fichd, YSF_FICH_LENGTH_BYTES);
	uint8_t payload[90];
	memset(payload, 0, sizeof(payload));
	if ( fn == 0U && ft == 1U )
	{
		uint8_t id[20];
		VwRadioId(Header, id);
		CYsfVW::EncodeData(id, payload);
	}
	const unsigned *offs;
	const unsigned n = CYsfVW::Offsets(fn, ft, &offs);
	for ( unsigned i = 0; i < n; i++ )
		CYsfVW::EncodeImbe(imbe[i].data(), payload + offs[i]);
	Buffer->Append(payload, sizeof(payload));
}

////////////////////////////////////////////////////////////////////////////////////////
// Wires-X packet decoding helpers

bool CYsfProtocol::IsValidwirexPacket(const CBuffer &Buffer, CYSFFICH *Fich, CCallsign *Callsign, int *Cmd, int *Arg)
{
	uint8_t tag[] = { 'Y','S','F','D' };
	uint8_t DX_REQ[]    = {0x5DU, 0x71U, 0x5FU};
	uint8_t CONN_REQ[]  = {0x5DU, 0x23U, 0x5FU};
	uint8_t DISC_REQ[]  = {0x5DU, 0x2AU, 0x5FU};
	uint8_t ALL_REQ[]   = {0x5DU, 0x66U, 0x5FU};
	uint8_t command[300];
	CYSFPayload payload;
	bool valid = false;

	if ( (Buffer.size() == 155) && (Buffer.Compare(tag, sizeof(tag)) == 0) )
	{
		// decode YSH fich
		if ( Fich->decode(&(Buffer.data()[40])) )
		{
#ifdef DEBUG
			std::cout <<"DT=" << (int)Fich->getDT() << " FI=" << (int)Fich->getFI() << " FN=" << (int)Fich->getFN() << " FT=" << (int)Fich->getFT() << std::endl;
#endif
			valid = (Fich->getDT() == YSF_DT_DATA_FR_MODE);
			valid &= (Fich->getFI() == YSF_FI_COMMUNICATIONS);
			if ( valid )
			{
				// get callsign
				Callsign->SetCallsign(&(Buffer.data()[4]), CALLSIGN_LEN, false);
				Callsign->SetCSModule(YSF_MODULE_ID);
				// decode payload
				if ( Fich->getFN() == 0U )
				{
					valid = false;
				}
				else if ( Fich->getFN() == 1U )
				{
					valid &= payload.readDataFRModeData2(&(Buffer.data()[35]), command + 0U);
				}
				else
				{
					valid &= payload.readDataFRModeData1(&(Buffer.data()[35]), command + (Fich->getFN() - 1U) * 20U + 0U);
					if ( valid )
					{
						valid &= payload.readDataFRModeData2(&(Buffer.data()[35]), command + (Fich->getFN() - 1U) * 20U + 20U);
					}
				}
				// check crc if end found
				if ( Fich->getFN() == Fich->getFT() )
				{
					valid = false;
					// Find the end marker
					for (unsigned int i = Fich->getFN() * 20U; i > 0U; i--)
					{
						if (command[i] == 0x03U)
						{
							unsigned char crc = CCRC::addCRC(command, i + 1U);
							if (crc == command[i + 1U])
							{
								valid = true;
#ifdef DEBUG
								if (! valid)
									std::cout << "WiresX command CRC failed:" << (int)crc << " != " << (int)command[i + 1U] << std::endl;
#endif
							}
							break;
						}
					}
				}
				// and crack the command
				if ( valid )
				{
					// get argument
					char buffer[4U];
					memcpy(buffer, command + 5U + 2U, 3U);
					buffer[3U] = 0x00U;
					*Arg = ::atoi(buffer);
					// and decode command
					if (memcmp(command + 1U, DX_REQ, 3U) == 0)
					{
						*Cmd = WIRESX_CMD_DX_REQ;
						*Arg = 0;
					}
					else if (memcmp(command + 1U, ALL_REQ, 3U) == 0)
					{
						// argument is start index of list
						if ( *Arg > 0 )
							(*Arg)--;
						// check if all or search
						if ( memcmp(command + 5U, "01", 2) == 0 )
						{
							*Cmd = WIRESX_CMD_ALL_REQ;
						}
						else if ( memcmp(command + 5U, "11", 2) == 0 )
						{
							*Cmd = WIRESX_CMD_SEARCH_REQ;
						}
					}
					else if (memcmp(command + 1U, CONN_REQ, 3U) == 0)
					{
						*Cmd = WIRESX_CMD_CONN_REQ;
						// Arg parsing: extract full 5-digit room ID from command
						char idbuf[6U];
						memcpy(idbuf, command + 5U, 5U);
						idbuf[5U] = 0x00U;
						int roomId = ::atoi(idbuf);
						// Room IDs 4001-4026 map to modules A-Z (from ALL_REQ response)
						if (roomId >= 4001 && roomId <= 4026)
							*Arg = roomId - 4000;
						// Also accept direct module index 1-26
						else if (*Arg >= 1 && *Arg <= 26)
							; // keep Arg as-is
						else
							*Arg = 0;
					}
					else if (memcmp(command + 1U, DISC_REQ, 3U) == 0)
					{
						*Cmd = WIRESX_CMD_DISC_REQ;
						*Arg = 0;
					}
					else
					{
#ifdef DEBUG
						Dump("Unknown Wires-X command:", command + 1U, 3);
#endif
						*Cmd = WIRESX_CMD_UNKNOWN;
						*Arg = 0;
						valid = false;
					}
				}
			}
		}
	}
	return valid;
}

// server status packet decoding helpers

bool CYsfProtocol::IsValidServerStatusPacket(const CBuffer &Buffer) const
{
	uint8_t tag[] = { 'Y','S','F','S' };

	return ( (Buffer.size() >= 4) && (Buffer.Compare(tag, sizeof(tag)) == 0) );
}

// Info packet sent by some clients -- currently ignored by YSFReflector

bool CYsfProtocol::IsValidInfoPacket(const CBuffer &Buffer) const
{
	uint8_t tag[] = { 'Y','S','F','I' };

	return ( (Buffer.size() >= 4) && (Buffer.Compare(tag, sizeof(tag)) == 0) );
}

// Valid packet sent by registry as an ACK response to a server status reply from reflector

bool CYsfProtocol::IsValidAckPacket(const CBuffer &Buffer) const
{
	uint8_t tag[] = { 'Y','S','F','V' };

	return ( (Buffer.size() >= 4) && (Buffer.Compare(tag, sizeof(tag)) == 0) );
}

bool CYsfProtocol::IsValidOptionsPacket(const CBuffer &Buffer) const
{
	uint8_t tag[] = { 'Y','S','F','O' };

	return ( (Buffer.size() >= 4) && (Buffer.Compare(tag, sizeof(tag)) == 0) );
}

// server status packet encoding helpers

bool CYsfProtocol::EncodeServerStatusPacket(CBuffer *Buffer) const
{
	uint8_t tag[] = { 'Y','S','F','S' };
	uint8_t description[REG_DESC_SIZE];
	uint8_t callsign[REG_NAME_SIZE];
	// tag
	Buffer->Set(tag, sizeof(tag));
	// hash
	memcpy(callsign, m_RegistrationName.c_str(), 16);
	char sz[16];
	::snprintf(sz, sizeof(sz), "%05u", CalcHash(callsign, REG_NAME_SIZE) % 100000U);
	Buffer->Append((uint8_t *)sz, 5);
	// name
	Buffer->Append(callsign, REG_NAME_SIZE);
	// description
	memcpy(description, m_RegistrationDesc.c_str(), REG_DESC_SIZE);
	Buffer->Append(description, REG_DESC_SIZE);
	// connected clients
	CClients *clients = g_Reflector.GetClients();
	int count = MIN(999, clients->GetSize());
	g_Reflector.ReleaseClients();
	::snprintf(sz, sizeof(sz), "%03u", count);
	Buffer->Append((uint8_t *)sz, 3);

	// done
	return true;
}

uint32_t CYsfProtocol::CalcHash(const uint8_t *buffer, int len) const
{
	uint32_t hash = m_RegistrationId;

	for ( int i = 0; i < len; i++)
	{
		hash += buffer[i];
		hash += (hash << 10);
		hash ^= (hash >> 6);
	}

	hash += (hash << 3);
	hash ^= (hash >> 11);
	hash += (hash << 15);

	return hash;
}


////////////////////////////////////////////////////////////////////////////////////////
// uiStreamId helpers


// DG-ID of a module, the inverse of the DG-ID routing in OnDvHeaderPacketIn: radios
// that select the module by DG-ID only open their squelch for that DG-ID
uint8_t CYsfProtocol::ModuleToDGID(char module) const
{
	if ( m_EnableDGID && (module >= 'A') && (module <= 'Z') )
		return 10U + (module - 'A');
	return 0U;
}


////////////////////////////////////////////////////////////////////////////////////////
// debug

#ifdef DEBUG_DUMPFILE
bool CYsfProtocol::DebugTestDecodePacket(const CBuffer &Buffer)
{
	uint8_t tag[] = { 'Y','S','F','D' };
	static uint8_t command[4098];
	static int len;
	CYSFFICH Fich;
	CYSFPayload payload;
	CBuffer dump;
	bool valid = false;

	if ( (Buffer.size() == 155) && (Buffer.Compare(tag, sizeof(tag)) == 0) )
	{
		// decode YSH fich
		if ( Fich.decode(&(Buffer.data()[40])) )
		{
			std::cout << (int)Fich.getDT() << ","
					  << (int)Fich.getFI() << ","
					  << (int)Fich.getBN() << ","
					  << (int)Fich.getBT() << ","
					  << (int)Fich.getFN() << ","
					  << (int)Fich.getFT() << " : ";

			switch ( Fich.getFI() )
			{
			case YSF_FI_HEADER:
				len = 0;
				memset(command, 0x00, sizeof(command));
				std::cout << "Header" << std::endl;
				break;
			case YSF_FI_TERMINATOR:
				std::cout << "Trailer" << std::endl;
				std::cout << "length of payload : " << len << std::endl;
				dump.Set(command, len);
				dump.DebugDump(g_Reflector.m_DebugFile);
				dump.DebugDumpAscii(g_Reflector.m_DebugFile);
				break;
			case YSF_FI_COMMUNICATIONS:
				if ( Fich.getDT() == YSF_DT_DATA_FR_MODE )
				{
					valid = payload.readDataFRModeData1(&(Buffer.data()[35]), command + len);
					len += 20;
					valid &= payload.readDataFRModeData2(&(Buffer.data()[35]), command + len);
					len += 20;
					std::cout << "decoded ok" << std::endl;
				}
				break;
			}
		}
		else
		{
			std::cout << "invalid fich in packet" << std::endl;
		}
	}
	else
	{
		std::cout << "invalid size packet" << std::endl;
	}
	return valid;
}
#endif


bool CYsfProtocol::DebugDumpHeaderPacket(const CBuffer &Buffer)
{
	bool ok;
	CYSFFICH fich;
	CYSFPayload payload;
	uint8_t data[200];

	:: memset(data, 0, sizeof(data));


	ok = IsValidDvPacket(Buffer, &fich);
	if ( ok && (fich.getFI() == YSF_FI_HEADER) )
	{
		ok &= payload.processHeaderData((unsigned char *)&(Buffer.data()[35]));
	}

	std::cout << "HD-" <<(ok ? "ok " : "xx ") << "src: " << payload.getSource() << "dest: " << payload.getDest() << std::endl;

	return ok;
}

bool CYsfProtocol::DebugDumpDvPacket(const CBuffer &Buffer)
{
	bool ok;
	CYSFFICH fich;
	CYSFPayload payload;
	uint8_t data[200];

	:: memset(data, 0, sizeof(data));

	ok = IsValidDvPacket(Buffer, &fich);
	if ( ok && (fich.getFI() == YSF_FI_COMMUNICATIONS) )
	{
		ok &= payload.readVDMode2Data(&(Buffer.data()[35]), data);
	}

	std::cout << "DV-" <<(ok ? "ok " : "xx ") << "FN:" << (int)fich.getFN() << "  payload: " << (char *)data << std::endl;

	return ok;
}

bool CYsfProtocol::DebugDumpLastDvPacket(const CBuffer &Buffer)
{
	bool ok;
	CYSFFICH fich;
	CYSFPayload payload;
	uint8_t data[200];

	:: memset(data, 0, sizeof(data));


	ok = IsValidDvPacket(Buffer, &fich);
	if ( ok && (fich.getFI() == YSF_FI_TERMINATOR) )
	{
		ok &= payload.processHeaderData((unsigned char *)&(Buffer.data()[35]));
	}

	std::cout << "TC-" <<(ok ? "ok " : "xx ") << "src: " << payload.getSource() << "dest: " << payload.getDest() << std::endl;

	return ok;
}
