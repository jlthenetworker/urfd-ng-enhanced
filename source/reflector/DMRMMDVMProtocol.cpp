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
#include <algorithm>
#include <cctype>
#include <chrono>
#include <fstream>
#include <sstream>

#include "ListFile.h"
#include "Global.h"
#include "YSFDefines.h"
#include "RejectLog.h"
#include "DMRMMDVMClient.h"
#include "DMRMMDVMProtocol.h"
#include "MMDVMClientProtocol.h"
#include "Notifier.h"
#include "BPTC19696.h"
#include "RS129.h"
#include "Golay2087.h"
#include "QR1676.h"
#include "SHA256.h"

////////////////////////////////////////////////////////////////////////////////////////
// define

#define CMD_NONE        0
#define CMD_LINK        1
#define CMD_UNLINK      2

////////////////////////////////////////////////////////////////////////////////////////
// constants

static uint8_t g_DmrSyncBSVoice[]    = { 0x07,0x55,0xFD,0x7D,0xF7,0x5F,0x70 };
static uint8_t g_DmrSyncBSData[]     = { 0x0D,0xFF,0x57,0xD7,0x5D,0xF5,0xD0 };
static uint8_t g_DmrSyncMSVoice[]    = { 0x07,0xF7,0xD5,0xDD,0x57,0xDF,0xD0 };
static uint8_t g_DmrSyncMSData[]     = { 0x0D,0x5D,0x7F,0x77,0xFD,0x75,0x70 };


////////////////////////////////////////////////////////////////////////////////////////
// operation

bool CDmrmmdvmProtocol::Initialize(const char *type, const EProtocol ptype, const uint16_t port, const bool has_ipv4, const bool has_ipv6)
{
	// optional, 0 or left out drops callers without a DMR ID
	m_DefaultId = g_Configure.Contains(g_Keys.mmdvm.fallbackdmrid) ? g_Configure.GetUnsigned(g_Keys.mmdvm.fallbackdmrid) : 0;
	m_AutoLinkModule = g_Configure.GetAutolinkModule(g_Keys.mmdvm.autolinkmod);
	// RequireAuth defaults to true; only disabled when explicitly set to false
	m_RequireAuth = !g_Configure.GetData().contains(g_Keys.mmdvm.requireauth) || g_Configure.GetBoolean(g_Keys.mmdvm.requireauth);
	LoadDynamicTimeout();
	// base class
	if (! CProtocol::Initialize(type, ptype, port, has_ipv4, has_ipv6))
		return false;

	// update time
	m_LastKeepaliveTime.start();

	// random number generator
	m_Rng.seed(std::random_device{}());

	// load user passwords from config
	{
		const auto &jdata = g_Configure.GetData();
		for (auto it = jdata.begin(); it != jdata.end(); ++it)
		{
			const std::string &key = it.key();
			if (key.substr(0, 9) == "mmdvmUsr_")
			{
				std::string idOrCs = key.substr(9);
				std::string password = it.value().get<std::string>();
				// check if it's numeric (DMR ID) or callsign
				bool isNumeric = !idOrCs.empty() && std::all_of(idOrCs.begin(), idOrCs.end(), ::isdigit);
				if (isNumeric)
				{
					uint32_t baseId = (uint32_t)std::stoul(idOrCs);
					m_Passwords[baseId] = password;
					std::cout << "MMDVM: loaded user DMR ID " << baseId << std::endl;
				}
				else
				{
					// resolve callsign to DMR ID
					// Build CCallsign outside lock — its constructor acquires g_LDid internally
					UCallsign csKey = CCallsign(idOrCs).GetKey();
					g_LDid.Lock();
					uint32_t dmrid = g_LDid.FindDmrid(csKey);
					g_LDid.Unlock();
					if (dmrid != 0)
					{
						m_Passwords[dmrid] = password;
						std::cout << "MMDVM: loaded user " << idOrCs << " (DMR ID " << dmrid << ")" << std::endl;
					}
					else
					{
						std::cerr << "MMDVM: WARNING - cannot resolve callsign '" << idOrCs << "' to DMR ID (not in database)" << std::endl;
					}
				}
			}
		}
		if (!m_RequireAuth)
			std::cout << "MMDVM: authentication disabled (RequireAuth = false)" << std::endl;
		else if (m_Passwords.empty() && !g_Credentials.Enabled())
			std::cout << "MMDVM: no users configured, all logins rejected" << std::endl;
		else
			std::cout << "MMDVM: " << m_Passwords.size() << " user(s) configured" << (g_Credentials.Enabled() ? ", more in the credential database" : "") << std::endl;
	}

	// BlockProtocols: urfd.ini had the key, but nothing read it before 4.20.0
	ParseBlockProtocols("mmdvmBlockProtocols", "MMDVM");
	SaveBlockDefaults();

	// load TG mappings
	m_TGMap.LoadFromConfig("mmdvm", "MMDVM");

	// done
	return true;
}



////////////////////////////////////////////////////////////////////////////////////////
// task

void CDmrmmdvmProtocol::Task(void)
{
	CBuffer   Buffer;
	CIp       Ip;
	CCallsign Callsign;
	int       iRssi;
	uint8_t     Cmd;
	uint8_t     CallType;
	uint8_t     Slot;
	uint32_t  rawDmrId = 0;
	std::unique_ptr<CDvHeaderPacket>  Header;
	std::unique_ptr<CDvFramePacket>   LastFrame;
	std::array<std::unique_ptr<CDvFramePacket>, 3> Frames;

	// handle incoming packets
	if ( ReceiveDS(Buffer, Ip, WaitTime()) )
	{
		//Buffer.DebugDump(g_Reflector.m_DebugFile);
		RefreshOwnCall(Buffer, Ip);
		// crack the packet
		if ( IsValidDvFramePacket(Ip, Buffer, Header, Frames) )
		{
			// none while the call waits for its first voice
			for ( int i = 0; i < 3; i++ )
			{
				if ( Frames.at(i) )
					OnDvFramePacketIn(Frames.at(i), &Ip);
			}
		}
		else if ( IsValidDvHeaderPacket(Buffer, Header, &Cmd, &CallType, &Slot) )
		{
			// callsign muted?
			if ( g_GateKeeper.MayTransmit(Header->GetMyCallsign(), Ip, EProtocol::dmrmmdvm) )
			{
				// extract source TG from DMRD packet
				uint32_t srcTG = MAKEDWORD(MAKEWORD(Buffer.data()[10],Buffer.data()[9]),MAKEWORD(Buffer.data()[8],0));
				OnDvHeaderPacketIn(Header, Ip, Cmd, CallType, Slot, srcTG);
			}
		}
		else if ( IsValidDvLastFramePacket(Buffer, LastFrame) )
		{
			if ( ! DropPendingCall(LastFrame->GetStreamId(), Ip, "ended") )
				OnDvFramePacketIn(LastFrame, &Ip);
		}
		else if ( IsValidConnectPacket(Buffer, &Callsign, Ip, &rawDmrId) )
		{
			std::cout << "MMDVM: connect from " << Callsign << " at " << Ip << std::endl;

			// callsign authorized?
			if ( g_GateKeeper.MayLink(Callsign, Ip, EProtocol::dmrmmdvm) )
			{
				// acknowledge the request with per-connection salt
				uint32_t salt = m_Rng();
				m_PendingAuth[PendingAuthKey(rawDmrId, Ip)] = { salt, std::chrono::steady_clock::now() };
				EncodeConnectAckPacket(&Buffer, Callsign, salt);
				Send(Buffer, Ip);
			}
			else
			{
				// deny the request
				EncodeNackPacket(&Buffer, Callsign);
				Send(Buffer, Ip);
			}

		}
		else if ( IsConnectPacket(Buffer) )
		{
			// a login with an id not in the DMR ID database: refuse it, or
			// MMDVMHost retries forever without telling why (the NAK is
			// shorter than the request, nothing to amplify)
			EncodeNackPacket(&Buffer, Callsign);
			Send(Buffer, Ip);
		}
		else if ( IsValidAuthenticationPacket(Buffer, &Callsign, Ip, &rawDmrId) )
		{
			std::cout << "MMDVM: auth from " << Callsign << " at " << Ip << std::endl;

			// verify authentication
			const bool authOk = VerifyAuthHash(rawDmrId, Ip, Buffer.data() + 8);

			if (authOk && g_GateKeeper.MayLink(Callsign, Ip, EProtocol::dmrmmdvm))
			{
				// acknowledge the request
				EncodeAckPacket(&Buffer, Callsign);
				Send(Buffer, Ip);

				// add client, replacing any stale entry with a different port
				CClients *clients = g_Reflector.GetClients();
				std::shared_ptr<CClient>client = clients->FindClient(Callsign, Ip, EProtocol::dmrmmdvm);
				if ( client == nullptr )
				{
					// find and remove stale client with same raw DMR ID but different port (NAT rebind)
					// preserve slot module links and TGs across reconnect
					std::shared_ptr<CClient> stale;
					for ( auto it = clients->begin(); it != clients->end(); it++ )
					{
						if ( (*it)->GetProtocol() == EProtocol::dmrmmdvm && static_cast<CDmrmmdvmClient*>((*it).get())->GetRawDmrId() == rawDmrId )
						{
							stale = *it;
							break;
						}
					}

					std::cout << "MMDVM: login " << Callsign << " at " << Ip << std::endl;
					auto newClient = std::make_shared<CDmrmmdvmClient>(Callsign, Ip);
					newClient->SetRawDmrId(rawDmrId);
					if ( stale )
					{
						std::cout << "MMDVM: replacing stale " << stale->GetCallsign() << " at " << stale->GetIp() << " with " << Ip << std::endl;
						newClient->CopySlots(*static_cast<CDmrmmdvmClient*>(stale.get()));
						clients->RemoveClient(stale);
					}
					else
					{
						const char mod = m_AutoLinkModule;
						if (mod != ' ' && g_Reflector.MayLinkModule(mod, EProtocol::dmrmmdvm))
						{
							// Incoming group calls also use outbound link bookings. Do not
							// choose a return TG that would send the reply to another module.
							const uint32_t candidates[] = {9, ModuleToDmrDestId(mod), uint32_t(mod - 'A' + 4001)};
							const auto tg = std::find_if(std::begin(candidates), std::end(candidates), [this, mod](uint32_t candidate) {
								const char target = CallTGToModule(candidate);
								return target == ' ' || target == mod;
							});
							if (tg != std::end(candidates))
								newClient->SetSlotDynamic(DMR_SLOT2, mod, *tg);
							else
								std::cout << "MMDVM: startup module " << mod << " has no unambiguous return talkgroup; starting unlinked" << std::endl;
						}
					}
					clients->AddClient(newClient);
				}
				else
				{
					client->Alive();
				}
				g_Reflector.ReleaseClients();
			}
			else
			{
				if (!authOk && RejectLog("MMDVM: failed logins", Ip.GetAddress()))
					std::cout << "MMDVM: auth FAILED for " << Callsign << " (DMR ID " << rawDmrId << ") at " << Ip << std::endl;
				// deny the request
				EncodeNackPacket(&Buffer, Callsign);
				Send(Buffer, Ip);
			}

		}
		else if ( IsValidDisconnectPacket(Buffer, &Callsign, &rawDmrId) )
		{
			std::cout << "MMDVM: disconnect from " << Callsign << " at " << Ip << std::endl;

			// find client & remove it, the one that logged in with this id
			CClients *clients = g_Reflector.GetClients();
			std::shared_ptr<CClient>client = clients->FindClient(Ip, EProtocol::dmrmmdvm);
			if ( (client != nullptr) && (static_cast<CDmrmmdvmClient *>(client.get())->GetRawDmrId() == rawDmrId) )
			{
				clients->RemoveClient(client);
			}
			g_Reflector.ReleaseClients();
		}
		else if ( IsValidConfigPacket(Buffer, &Callsign, Ip) )
		{
			// parse config before ACK (EncodeAckPacket overwrites the buffer);
			// only a logged in hotspot gets an answer
			if ( ParseConfigPacket(Buffer, Ip) )
			{
				EncodeAckPacket(&Buffer, Callsign);
				Send(Buffer, Ip);
			}
		}
		else if ( IsValidKeepAlivePacket(Buffer, &Callsign) )
		{
			//std::cout << "DMRmmdvm keepalive packet from " << Callsign << " at " << Ip << std::endl;

			// find all clients with that callsign & ip and keep them alive
			CClients *clients = g_Reflector.GetClients();
			auto it = clients->begin();
			std::shared_ptr<CClient>client = nullptr;
			while ( (client = clients->FindNextClient(Callsign, Ip, EProtocol::dmrmmdvm, it)) != nullptr )
			{
				// acknowledge
				EncodeKeepAlivePacket(&Buffer, client);
				Send(Buffer, Ip);

				// and mark as alive
				client->Alive();
			}
			g_Reflector.ReleaseClients();
		}
		else if ( IsValidRssiPacket(Buffer, &Callsign, &iRssi) )
		{
			// std::cout << "DMRmmdvm RSSI packet from " << Callsign << " at " << Ip << std::endl

			// ignore...
		}
		else if ( IsValidOptionPacket(Buffer, &Callsign, &rawDmrId) )
		{
			std::cout << "MMDVM: options from " << Callsign << " at " << Ip << std::endl;

			// static TGs (TS1=.. / TS2=..) of a logged in hotspot
			CClients *clients = g_Reflector.GetClients();
			std::shared_ptr<CClient>client = clients->FindClient(Ip, EProtocol::dmrmmdvm);
			if ( (client != nullptr) && (static_cast<CDmrmmdvmClient *>(client.get())->GetRawDmrId() == rawDmrId) )
				ApplyOptions(static_cast<CDmrmmdvmClient *>(client.get()), std::string((const char *)Buffer.data() + 8, Buffer.size() - 8));
			g_Reflector.ReleaseClients();

			// acknowledge the request
			EncodeAckPacket(&Buffer, Callsign);
			Send(Buffer, Ip);
		}
		else if ( Buffer.size() != 55 )
		{
			std::string title("Unknown DMRMMDVM packet from ");
			title += Ip.GetAddress();
		}
	}

	// handle end of streaming timeout
	CheckStreamsTimeout();
	CheckPendingCalls();
	// the TGs booked for the MMDVMClient links, every second
	if ( m_LinkTGsTime.time() >= 1.0 )
	{
		UpdateLinkTGs();
		m_LinkTGsTime.start();
	}
	// every second, every 100 ms while an expired module waits for the end of a
	// call going out (the pause before the next one may be short)
	if ( m_DynamicCheckTime.time() >= (m_DynamicWaiting ? 0.1 : 1.0) )
	{
		// the admin's dynamic TGs (their TTL) and the hotspots' dynamic modules
		m_TGMap.PurgeExpired();
		CheckDynamicTimeouts();
		m_DynamicCheckTime.start();
	}

	// handle queue from reflector
	HandleQueue();


	// keep client alive
	if ( m_LastKeepaliveTime.time() > DMRMMDVM_KEEPALIVE_PERIOD )
	{
		//
		HandleKeepalives();

		// update time
		m_LastKeepaliveTime.start();
	}

	// cleanup stale pending auth entries
	CleanupPendingAuth();

}

////////////////////////////////////////////////////////////////////////////////////////
// streams helpers

void CDmrmmdvmProtocol::OnDvHeaderPacketIn(std::unique_ptr<CDvHeaderPacket> &Header, const CIp &Ip, uint8_t cmd, uint8_t CallType, uint8_t slot, uint32_t sourceTG)
{
	bool lastheard = false;

	// find the stream
	auto stream = GetStream(Header->GetStreamId(), &Ip);	// a repeated header of its own stream
	auto pending = m_PendingCalls.find(Header->GetStreamId());
	if ( stream )
	{
		// stream already open: a repeated header, nothing to do (it does not keep
		// the stream alive, the voice does)
	}
	else if ( pending != m_PendingCalls.end() && pending->second.ip == Ip )
	{
		// header repeated while the call waits for its first voice
		pending->second.lastPacket.start();
	}
	else
	{
		CCallsign my(Header->GetMyCallsign());
		CCallsign rpt1(Header->GetRpt1Callsign());
		CCallsign rpt2(Header->GetRpt2Callsign());
		if (slot < DMR_SLOT1 || slot > DMR_SLOT2) slot = DMR_SLOT2;
		// the TG this slot answers on, TG9 for XLX style links
		const uint32_t slotTG = SlotTGForLink(sourceTG, CallType);
		// no stream open yet, open a new one
		// firstfind this client
		std::shared_ptr<CClient>client = g_Reflector.GetClients()->FindClient(Ip, EProtocol::dmrmmdvm);
		if ( client )
		{
			auto *mmdvm = static_cast<CDmrmmdvmClient*>(client.get());
			char targetMod = rpt2.GetCSModule();
			bool closedTarget = false;	// the dialled module is closed to MMDVM
			bool slotsChanged = false;	// a dynamic module linked or dropped
			const auto &cs = client->GetCallsign();

			if ( cmd == CMD_UNLINK )
			{
				// TG 4000 drops the slot's dynamic module, the static ones stay
				const char dyn = mmdvm->GetSlotDynamic(slot);
				if ( dyn != ' ' )
				{
					std::cout << "MMDVM: " << cs << " TS" << (int)slot << " unlinking from module " << dyn << std::endl;
					mmdvm->ClearSlotDynamic(slot);
					slotsChanged = true;
				}
				targetMod = ' ';
			}
			else if ( targetMod != ' ' && g_Reflector.IsValidModule(targetMod) && !g_Reflector.IsModuleOpenTo(targetMod, EProtocol::dmrmmdvm) )
			{
				// a module closed to MMDVM ([Modules] Protocols<M>) drops the call, it
				// does not go out on the slot's module instead
				closedTarget = true;
				g_Reflector.MayLinkModule(targetMod, EProtocol::dmrmmdvm);	// logs the refusal
			}
			else if ( targetMod != ' ' )
			{
				const uint8_t onSlot = mmdvm->SlotOfModule(targetMod);
				if ( onSlot == slot || (onSlot != 0 && mmdvm->GetSlotDynamic(onSlot) != targetMod) )
				{
					// linked already (a static module of the other slot stays there,
					// its calls come back on that slot); a call on another TG of the
					// module, or on TG9 after an XLX link, is answered on that TG
					if ( slotTG != 0 && onSlot == slot && slotTG != mmdvm->GetSlotTG(slot, targetMod) )
						mmdvm->SetSlotTG(slot, targetMod, slotTG);
				}
				else if ( g_Reflector.MayLinkModule(targetMod, EProtocol::dmrmmdvm) )
				{
					// the slot's dynamic module, taken from the other slot if it was there
					if ( onSlot != 0 )
						mmdvm->ClearSlotDynamic(onSlot);
					const char dyn = mmdvm->GetSlotDynamic(slot);
					std::cout << "MMDVM: " << cs << " TS" << (int)slot << ((dyn == ' ') ? " linking on module " : " switching to module ") << targetMod << " (TG" << sourceTG << ")" << std::endl;
					mmdvm->SetSlotDynamic(slot, targetMod, slotTG);
					slotsChanged = true;
				}
				else
				{
					std::cout << "MMDVM: " << rpt1 << " TS" << (int)slot << " link attempt on a non-existing module" << std::endl;
					targetMod = ' ';
				}
			}

			if ( !closedTarget )
			{
				// a TG that maps to no module goes to the module the slot is busy
				// with, else its dynamic one, else its first static one; it answers
				// on that TG from now on
				if ( targetMod == ' ' && cmd != CMD_UNLINK && CallType == DMR_GROUP_CALL )
				{
					targetMod = SlotActiveModule(mmdvm, slot);
					if ( targetMod != ' ' && slotTG != 0 && slotTG != mmdvm->GetSlotTG(slot, targetMod) )
						mmdvm->SetSlotTG(slot, targetMod, slotTG);
				}
				Header->SetRpt2Module(targetMod);
				rpt2.SetCSModule(targetMod);
			}
			if ( slotsChanged )
				NotifyNodeUpdated(*client);

			// and now, re-check module is valid && that it's not a private call
			if ( !closedTarget && g_Reflector.IsValidModule(rpt2.GetCSModule()) && (CallType == DMR_GROUP_CALL) )
			{
				// yes, the stream opens with the first voice (OpenPendingCall())
				const uint16_t sid = Header->GetStreamId();
				SPendingCall &call = m_PendingCalls[sid];
				call.header = std::move(Header);
				call.ip = Ip;
				call.sourceTG = sourceTG;
				call.my = my;
				call.rpt1 = rpt1;
				call.rpt2 = rpt2;
				call.slot = slot;
				call.zeroFrames = 0;
				call.lastPacket.start();
			}
		}
		else
		{
			lastheard = true;
		}

		// release
		g_Reflector.ReleaseClients();

		// update last heard
		if ( lastheard )
		{
			g_Reflector.GetUsers()->Hearing(my, rpt1, rpt2, "MMDVM");
			g_Reflector.ReleaseUsers();
		}
	}
}

// the first voice of a waiting call: its stream opens now
void CDmrmmdvmProtocol::OpenPendingCall(uint16_t streamId)
{
	auto it = m_PendingCalls.find(streamId);
	if ( it == m_PendingCalls.end() )
		return;
	SPendingCall call = std::move(it->second);
	m_PendingCalls.erase(it);

	bool lastheard = false;
	std::shared_ptr<CClient>client = g_Reflector.GetClients()->FindClient(call.ip, EProtocol::dmrmmdvm);
	if ( client )
	{
		auto stream = g_Reflector.OpenStream(call.header, client);
		if ( stream )
		{
			// the slot carries this call: nothing else goes out on it meanwhile
			auto *mmdvm = static_cast<CDmrmmdvmClient *>(client.get());
			mmdvm->SetSlotOwner(call.slot, call.rpt2.GetCSModule());
			// a call of the hotspot on its dynamic module keeps it: the time
			// counts again from the end of the call (CheckDynamicTimeouts)
			if ( call.rpt2.GetCSModule() == mmdvm->GetSlotDynamic(call.slot) )
			{
				mmdvm->TouchSlotDynamic(call.slot);
				// the dashboard leaves the time out while it talks
				if ( !mmdvm->SwapSlotDynamicTalking(call.slot, true) && CDmrmmdvmClient::s_DynamicTimeout != 0 )
					NotifyNodeUpdated(*client);
			}
			// keep the handle
			m_Streams[stream->GetStreamId()] = stream;
			if (call.sourceTG != 0)
				stream->SetSourceTG(call.sourceTG);
			lastheard = true;
		}
	}
	g_Reflector.ReleaseClients();

	if ( lastheard )
	{
		g_Reflector.GetUsers()->Hearing(call.my, call.rpt1, call.rpt2, "MMDVM");
		g_Reflector.ReleaseUsers();
	}
}

// a waiting call that ends or times out without voice: no stream, no last heard
bool CDmrmmdvmProtocol::DropPendingCall(uint16_t streamId, const CIp &Ip, const char *why)
{
	auto it = m_PendingCalls.find(streamId);
	if ( it == m_PendingCalls.end() || !(it->second.ip == Ip) )
		return false;
	std::cout << "MMDVM: call from " << it->second.my << " to TG" << it->second.sourceTG << " " << why << " without voice (" << it->second.zeroFrames << " zero frames), ignored" << std::endl;
	m_PendingCalls.erase(it);
	return true;
}

void CDmrmmdvmProtocol::CheckPendingCalls(void)
{
	for ( auto it = m_PendingCalls.begin(); it != m_PendingCalls.end(); )
	{
		auto next = std::next(it);
		if ( it->second.lastPacket.time() > STREAM_TIMEOUT )
			DropPendingCall(it->first, it->second.ip, "timed out");
		it = next;
	}
}

////////////////////////////////////////////////////////////////////////////////////////
// queue helper

void CDmrmmdvmProtocol::HandleQueue(void)
{
	while (! m_Queue.IsEmpty())
	{
		// get the packet
		auto packet = m_Queue.Pop();

		// get our sender's id
		const auto mod = packet->GetPacketModule();

		// determine outbound slot from TGMap
		uint8_t outSlot = m_TGMap.ModuleToTimeslot(mod);
		if (outSlot == 0) outSlot = DMR_SLOT2;  // default TS2
		SCacheKey cacheKey{mod, outSlot};

		// encode
		CBuffer buffer;

		// header and terminator are built per-client (LC payload contains DstId)
		// voice frames are built once and patched per-client (only DMRD header bytes)
		bool isHeader = packet->IsDvHeader();
		bool isTerminator = !isHeader && packet->IsLastPacket();

		if ( isHeader )
		{
			// a talker without a DMR ID (registered in no ID database) does not go out,
			// unless FallbackDmrId is set, as on the DMR networks (MMDVMClient) and NXDN
			auto &cache = m_StreamsCache[cacheKey];
			const auto &hdr = (const CDvHeaderPacket &)*packet.get();
			cache.m_bDropped = (0 == hdr.GetMyCallsign().GetDmrid()) && (0 == m_DefaultId);
			if ( cache.m_bDropped )
			{
				static std::set<char> warned;
				if (warned.insert(mod).second)
					std::cout << "MMDVM: dropping outbound stream from " << hdr.GetMyCallsign() << " on module " << mod << " - no DMR ID" << std::endl;
				continue;
			}
			// update local stream cache
			cache.m_dvHeader = CDvHeaderPacket(hdr);
			cache.m_uiSeqId = 0;
			// the talker alias, as BrandMeister sets it: callsign and first name
			cache.m_TalkerAlias = CDmrEmbeddedLC::TalkerAlias(TalkerAliasText(cache.m_dvHeader.GetMyCallsign()));
			cache.m_uiSuperframe = 0;
			cache.m_uiTAIndex = 0;
			cache.m_bEmbeddedReady = false;
			cache.m_SourceTA = CDmrTalkerAliasIn();
		}
		// a stream without a DMR ID: its frames and its end as well
		else if ( m_StreamsCache[cacheKey].m_bDropped )
		{
			continue;
		}
		else
		{
			// voice frame — update local stream cache or encode triplet; also
			// the last one, DMR+ sends voice with it (a DMR terminator has
			// none, sub id 0): its burst goes out before the terminator
			switch ( packet->GetDmrPacketSubid() )
			{
			case 1:
				m_StreamsCache[cacheKey].m_dvFrame0 = CDvFramePacket((const CDvFramePacket &)*packet.get());
				break;
			case 2:
				m_StreamsCache[cacheKey].m_dvFrame1 = CDvFramePacket((const CDvFramePacket &)*packet.get());
				break;
			case 3:
			{
				CBuffer out;
				EncodeMMDVMPacket(m_StreamsCache[cacheKey].m_dvHeader, m_StreamsCache[cacheKey].m_dvFrame0, m_StreamsCache[cacheKey].m_dvFrame1, (const CDvFramePacket &)*packet.get(), m_StreamsCache[cacheKey].m_uiSeqId, &out);
				TakeSourceTalkerAlias(m_StreamsCache[cacheKey]);
				AddTalkerAlias(m_StreamsCache[cacheKey], m_StreamsCache[cacheKey].m_dvFrame0.GetDmrPacketId(), out);
				m_StreamsCache[cacheKey].m_uiSeqId = (m_StreamsCache[cacheKey].m_uiSeqId + 1) & 0xFF;

				// send voice to all linked clients, patching DstId and rptrId per-client
				CClients *clients = g_Reflector.GetClients();
				auto it = clients->begin();
				std::shared_ptr<CClient>client = nullptr;
				while ( (client = clients->FindNextClient(EProtocol::dmrmmdvm, it)) != nullptr )
				{
					auto *mmdvm = static_cast<CDmrmmdvmClient*>(client.get());
					if ( const uint8_t clientSlot = TakeSlotFor(mmdvm, mod) )
					{
						uint32_t clientTG = GetClientTGForModule(mmdvm, mod, clientSlot);
						out.data()[15] = (out.data()[15] & 0x7F) | ((clientSlot == DMR_SLOT2) ? 0x80 : 0x00);
						out.data()[8]  = (uint8_t)(clientTG >> 16);
						out.data()[9]  = (uint8_t)(clientTG >> 8);
						out.data()[10] = (uint8_t)(clientTG);
						uint32_t rptrId = mmdvm->GetRawDmrId();
						out.data()[11] = (uint8_t)(rptrId >> 24);
						out.data()[12] = (uint8_t)(rptrId >> 16);
						out.data()[13] = (uint8_t)(rptrId >> 8);
						out.data()[14] = (uint8_t)(rptrId);
						Send(out, client->GetIp());
					}
				}
				g_Reflector.ReleaseClients();
				break;
			}
			default:
				break;
			}
		}

		// header and terminator: build per-client with correct DstId in LC payload
		if ( isHeader || isTerminator )
		{
			CClients *clients = g_Reflector.GetClients();
			auto it = clients->begin();
			std::shared_ptr<CClient>client = nullptr;
			while ( (client = clients->FindNextClient(EProtocol::dmrmmdvm, it)) != nullptr )
			{
				auto *mmdvm = static_cast<CDmrmmdvmClient*>(client.get());
				if ( const uint8_t clientSlot = TakeSlotFor(mmdvm, mod) )
				{
					uint32_t clientTG = GetClientTGForModule(mmdvm, mod, clientSlot);

					// temporarily patch the header's DstId for this client
					CDvHeaderPacket &hdr = isHeader
						? (CDvHeaderPacket &)*packet.get()
						: m_StreamsCache[cacheKey].m_dvHeader;

					// save and override Rpt2 module's DstId via TG map isn't enough —
					// we need to pass the actual TG to the encoder
					CBuffer out;
					if ( isHeader )
					{
						EncodeMMDVMHeaderPacket(hdr, m_StreamsCache[cacheKey].m_uiSeqId, &out, clientTG);
					}
					else
					{
						EncodeLastMMDVMPacket(hdr, m_StreamsCache[cacheKey].m_uiSeqId, &out, clientTG);
					}

					// patch timeslot and rptrId
					out.data()[15] = (out.data()[15] & 0x7F) | ((clientSlot == DMR_SLOT2) ? 0x80 : 0x00);
					uint32_t rptrId = mmdvm->GetRawDmrId();
					out.data()[11] = (uint8_t)(rptrId >> 24);
					out.data()[12] = (uint8_t)(rptrId >> 16);
					out.data()[13] = (uint8_t)(rptrId >> 8);
					out.data()[14] = (uint8_t)(rptrId);
					Send(out, client->GetIp());
				}
			}
			g_Reflector.ReleaseClients();

			if ( isHeader )
				m_StreamsCache[cacheKey].m_uiSeqId = 1;
			else
				m_StreamsCache[cacheKey].m_uiSeqId = (m_StreamsCache[cacheKey].m_uiSeqId + 1) & 0xFF;
		}
	}
}

////////////////////////////////////////////////////////////////////////////////////////
// keepalive helpers

void CDmrmmdvmProtocol::HandleKeepalives(void)
{
	// DMR MMDVM protocol keepalive request is client tasks
	// here, just check that all clients are still alive
	// and disconnect them if not

	// iterate on clients
	CClients *clients = g_Reflector.GetClients();
	auto it = clients->begin();
	std::shared_ptr<CClient>client = nullptr;
	while ( (client = clients->FindNextClient(EProtocol::dmrmmdvm, it)) != nullptr )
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
			// no, disconnect
			CBuffer disconnect;
			Send(disconnect, client->GetIp());

			// remove it
			std::cout << "MMDVM: " << client->GetCallsign() << " keepalive timeout" << std::endl;
			clients->RemoveClient(client);
		}

	}
	g_Reflector.ReleaseClients();
}

void CDmrmmdvmProtocol::CheckDynamicTimeouts(void)
{
	m_DynamicWaiting = false;
	if ( CDmrmmdvmClient::s_DynamicTimeout == 0 )
		return;
	CClients *clients = g_Reflector.GetClients();
	auto it = clients->begin();
	std::shared_ptr<CClient>client = nullptr;
	while ( (client = clients->FindNextClient(EProtocol::dmrmmdvm, it)) != nullptr )
	{
		auto *mmdvm = static_cast<CDmrmmdvmClient *>(client.get());
		bool changed = false;
		for ( uint8_t slot = DMR_SLOT1; slot <= DMR_SLOT2; slot++ )
		{
			const char dyn = mmdvm->GetSlotDynamic(slot);
			if ( dyn == ' ' )
				continue;
			// the hotspot talks on it: the time starts when its call ends
			if ( client->GetModuleMastered() == dyn )
			{
				mmdvm->TouchSlotDynamic(slot);
				mmdvm->SwapSlotDynamicTalking(slot, true);
				continue;
			}
			if ( mmdvm->SwapSlotDynamicTalking(slot, false) )
				changed = true;	// its call ended: the new expiry to the dashboard
			if ( !mmdvm->IsSlotDynamicExpired(slot) )
				continue;
			// a call from the module going out on the slot right now ends first
			// (its stream closes, a gap in it does not end it); calls coming in
			// do not keep the module, a pause between them drops it
			if ( mmdvm->GetSlotOwner(slot) == dyn )
			{
				auto stream = g_Reflector.GetStream(dyn);
				if ( stream && stream->IsOpen() )
				{
					m_DynamicWaiting = true;
					continue;
				}
			}
			// the hotspot keyed up on it and its call waits for the first voice
			if ( HasPendingCall(client->GetIp(), slot, dyn) )
				continue;
			std::cout << "MMDVM: " << client->GetCallsign() << " TS" << (int)slot << " dynamic module " << dyn << " expired after " << (CDmrmmdvmClient::s_DynamicTimeout / 60) << " min" << std::endl;
			mmdvm->ClearSlotDynamic(slot);
			changed = true;
		}
		if ( changed )
			NotifyNodeUpdated(*client);
	}
	g_Reflector.ReleaseClients();
}

void CDmrmmdvmProtocol::LoadDynamicTimeout(bool notify)
{
	// a slot's dynamic module goes after this many minutes without a call of the
	// hotspot on it, as on BrandMeister; 0 keeps it until TG 4000 or another one
	const unsigned timeout = 60 * (g_Configure.Contains(g_Keys.mmdvm.dynamictimeout) ? g_Configure.GetUnsigned(g_Keys.mmdvm.dynamictimeout) : DMRMMDVM_DYNAMIC_TIMEOUT);
	const unsigned old = CDmrmmdvmClient::s_DynamicTimeout.exchange(timeout);
	if ( !notify || old == timeout )
		return;
	// a reload with another time: the dashboards get the new expiry of every hotspot
	CClients *clients = g_Reflector.GetClients();
	auto it = clients->begin();
	std::shared_ptr<CClient>client = nullptr;
	while ( (client = clients->FindNextClient(EProtocol::dmrmmdvm, it)) != nullptr )
	{
		const auto *mmdvm = static_cast<const CDmrmmdvmClient *>(client.get());
		if ( mmdvm->GetSlotDynamic(1) != ' ' || mmdvm->GetSlotDynamic(2) != ' ' )
			NotifyNodeUpdated(*client);
	}
	g_Reflector.ReleaseClients();
}

bool CDmrmmdvmProtocol::HasPendingCall(const CIp &ip, uint8_t slot, char module) const
{
	for ( const auto &p : m_PendingCalls )
		if ( p.second.ip == ip && p.second.slot == slot && p.second.rpt2.GetCSModule() == module )
			return true;
	return false;
}

void CDmrmmdvmProtocol::NotifyNodeUpdated(const CClient &client)
{
	CNotifierManager::Instance().Dispatch("client_updated", [&]() -> nlohmann::json { return NodeJson(client); });
}

////////////////////////////////////////////////////////////////////////////////////////
// packet decoding helpers

bool CDmrmmdvmProtocol::IsValidKeepAlivePacket(const CBuffer &Buffer, CCallsign *callsign)
{
	uint8_t tag[] = { 'R','P','T','P','I','N','G' };

	bool valid = false;
	if ( (Buffer.size() == 11) && (Buffer.Compare(tag, sizeof(tag)) == 0) )
	{
		uint32_t uiRptrId = MAKEDWORD(MAKEWORD(Buffer.data()[10],Buffer.data()[9]),MAKEWORD(Buffer.data()[8],Buffer.data()[7]));
		callsign->SetDmrid(uiRptrId, true);

		valid = callsign->IsValid();
		if (!valid && uiRptrId > 9999999)
		{
			callsign->SetDmrid(uiRptrId / 100, true);
	
			valid = callsign->IsValid();
		}
	}
	return valid;
}

bool CDmrmmdvmProtocol::IsConnectPacket(const CBuffer &Buffer)
{
	uint8_t tag[] = { 'R','P','T','L' };

	return (Buffer.size() == 8) && (Buffer.Compare(tag, sizeof(tag)) == 0);
}

bool CDmrmmdvmProtocol::IsValidConnectPacket(const CBuffer &Buffer, CCallsign *callsign, const CIp &Ip, uint32_t *rawDmrId)
{
	bool valid = false;
	if ( IsConnectPacket(Buffer) )
	{
		uint32_t uiRptrId = MAKEDWORD(MAKEWORD(Buffer.data()[7],Buffer.data()[6]),MAKEWORD(Buffer.data()[5],Buffer.data()[4]));
		*rawDmrId = uiRptrId;
		callsign->SetDmrid(uiRptrId, true);

		valid = callsign->IsValid();
		// Extended DMR ID (9 digits) may not be in DB — try base ID
		if (!valid && uiRptrId > 9999999)
		{
			uint32_t baseId = uiRptrId / 100;
			callsign->SetDmrid(baseId, true);
	
			valid = callsign->IsValid();
		}
		if ( !valid)
		{
			if (RejectLog("MMDVM: invalid callsigns", Ip.GetAddress()))
				std::cout << "MMDVM: invalid callsign in RPTL from " << Ip << " CS:" << *callsign << " DMRID:" << callsign->GetDmrid() << std::endl;
		}
	}
	return valid;
}

bool CDmrmmdvmProtocol::IsValidAuthenticationPacket(const CBuffer &Buffer, CCallsign *callsign, const CIp &Ip, uint32_t *rawDmrId)
{
	uint8_t tag[] = { 'R','P','T','K' };

	bool valid = false;
	if ( (Buffer.size() == 40) && (Buffer.Compare(tag, sizeof(tag)) == 0) )
	{
		uint32_t uiRptrId = MAKEDWORD(MAKEWORD(Buffer.data()[7],Buffer.data()[6]),MAKEWORD(Buffer.data()[5],Buffer.data()[4]));
		*rawDmrId = uiRptrId;
		callsign->SetDmrid(uiRptrId, true);

		valid = callsign->IsValid();
		// Extended DMR ID (9 digits) may not be in DB — try base ID
		if (!valid && uiRptrId > 9999999)
		{
			uint32_t baseId = uiRptrId / 100;
			callsign->SetDmrid(baseId, true);
	
			valid = callsign->IsValid();
		}
		if ( !valid)
		{
			if (RejectLog("MMDVM: invalid callsigns", Ip.GetAddress()))
				std::cout << "MMDVM: invalid callsign in RPTK from " << Ip << " CS:" << *callsign << " DMRID:" << callsign->GetDmrid() << std::endl;
		}

	}
	return valid;
}

bool CDmrmmdvmProtocol::IsValidDisconnectPacket(const CBuffer &Buffer, CCallsign *callsign, uint32_t *rawDmrId)
{
	uint8_t tag[] = { 'R','P','T','C','L' };

	bool valid = false;
	// MMDVMHost and DMRGateway send the tag and the id, 9 bytes
	if ( (Buffer.size() >= 9) && (Buffer.size() <= 13) && (Buffer.Compare(tag, sizeof(tag)) == 0) )
	{
		uint32_t uiRptrId = MAKEDWORD(MAKEWORD(Buffer.data()[8],Buffer.data()[7]),MAKEWORD(Buffer.data()[6],Buffer.data()[5]));
		*rawDmrId = uiRptrId;
		callsign->SetDmrid(uiRptrId, true);

		valid = callsign->IsValid();
		if (!valid && uiRptrId > 9999999)
		{
			callsign->SetDmrid(uiRptrId / 100, true);
	
			valid = callsign->IsValid();
		}
	}
	return valid;
}

bool CDmrmmdvmProtocol::IsValidConfigPacket(const CBuffer &Buffer, CCallsign *callsign, const CIp &Ip)
{
	uint8_t tag[] = { 'R','P','T','C' };

	bool valid = false;
	if ( (Buffer.size() == 302) && (Buffer.Compare(tag, sizeof(tag)) == 0) )
	{
		uint32_t uiRptrId = MAKEDWORD(MAKEWORD(Buffer.data()[7],Buffer.data()[6]),MAKEWORD(Buffer.data()[5],Buffer.data()[4]));
		callsign->SetDmrid(uiRptrId, true);

		valid = callsign->IsValid();
		if (!valid && uiRptrId > 9999999)
		{
			callsign->SetDmrid(uiRptrId / 100, true);
	
			valid = callsign->IsValid();
		}
		if ( !valid)
		{
			if (RejectLog("MMDVM: invalid callsigns", Ip.GetAddress()))
				std::cout << "MMDVM: invalid callsign in RPTC from " << Ip << " CS:" << *callsign << " DMRID:" << callsign->GetDmrid() << std::endl;
		}

	}
	return valid;
}

bool CDmrmmdvmProtocol::IsValidOptionPacket(const CBuffer &Buffer, CCallsign *callsign, uint32_t *rawDmrId)
{
	uint8_t tag[] = { 'R','P','T','O' };

	bool valid = false;
	if ( (Buffer.size() >= 8) && (Buffer.Compare(tag, sizeof(tag)) == 0) )
	{
		uint32_t uiRptrId = MAKEDWORD(MAKEWORD(Buffer.data()[7],Buffer.data()[6]),MAKEWORD(Buffer.data()[5],Buffer.data()[4]));
		*rawDmrId = uiRptrId;
		callsign->SetDmrid(uiRptrId, true);

		valid = callsign->IsValid();
		if (!valid && uiRptrId > 9999999)
		{
			callsign->SetDmrid(uiRptrId / 100, true);
	
			valid = callsign->IsValid();
		}
	}
	return valid;
}

bool CDmrmmdvmProtocol::IsValidRssiPacket(const CBuffer &Buffer, CCallsign */*callsign*/, int */*rssi*/)
{
	uint8_t tag[] = { 'R','P','T','I','N','T','R' };

	bool valid = false;
	if ( (Buffer.size() == 17) && (Buffer.Compare(tag, sizeof(tag)) == 0) )
	{
		// ignore rest of it, as not used
		// dmrid is asci hex on 8 bytes
		// rssi is ascii :x-xx
		valid = true;
	}
	return valid;
}

bool CDmrmmdvmProtocol::IsValidDvHeaderPacket(const CBuffer &Buffer, std::unique_ptr<CDvHeaderPacket> &header, uint8_t *cmd, uint8_t *CallType, uint8_t *slot)
{
	uint8_t tag[] = { 'D','M','R','D' };

	*cmd = CMD_NONE;

	if ( (Buffer.size() == 55) && (Buffer.Compare(tag, sizeof(tag)) == 0) )
	{
		// frame details
		uint8_t uiFrameType = (Buffer.data()[15] & 0x30) >> 4;
		uint8_t uiSlot = (Buffer.data()[15] & 0x80) ? DMR_SLOT2 : DMR_SLOT1;
		uint8_t uiCallType = (Buffer.data()[15] & 0x40) ? DMR_PRIVATE_CALL : DMR_GROUP_CALL;
		uint8_t uiSlotType = Buffer.data()[15] & 0x0F;
		//std::cout << (int)uiSlot << std::endl;
		if ( (uiFrameType == DMRMMDVM_FRAMETYPE_DATASYNC) &&
				(uiSlotType == MMDVM_SLOTTYPE_HEADER) )
		{
			// extract sync
			uint8_t dmrsync[7];
			dmrsync[0] = Buffer.data()[33] & 0x0F;
			memcpy(&dmrsync[1], &Buffer.data()[34], 5);
			dmrsync[6] = Buffer.data()[39] & 0xF0;
			// and check
			if ( (memcmp(dmrsync, g_DmrSyncMSData, sizeof(dmrsync)) == 0) ||
					(memcmp(dmrsync, g_DmrSyncBSData, sizeof(dmrsync)) == 0))
			{
				// get payload
				//CBPTC19696 bptc;
				//uint8_t lcdata[12];
				//bptc.decode(&(Buffer.data()[20]), lcdata);

				// crack DMR header
				//uint8_t uiSeqId = Buffer.data()[4];
				uint32_t uiSrcId = MAKEDWORD(MAKEWORD(Buffer.data()[7],Buffer.data()[6]),MAKEWORD(Buffer.data()[5],0));
				uint32_t uiDstId = MAKEDWORD(MAKEWORD(Buffer.data()[10],Buffer.data()[9]),MAKEWORD(Buffer.data()[8],0));
				uint32_t uiRptrId = MAKEDWORD(MAKEWORD(Buffer.data()[14],Buffer.data()[13]),MAKEWORD(Buffer.data()[12],Buffer.data()[11]));
				//uint8_t uiVoiceSeq = (Buffer.data()[15] & 0x0F);
				uint16_t uiStreamId = DmrdStreamId(Buffer, uiSlot);

				// call type and slot
				*CallType = uiCallType;
				*slot = uiSlot;

				// the module of the TG (a group call: also the primary TG of a
				// MMDVMClient link, e.g. a TG booked dynamically on BrandMeister)
				const char dstModule = (uiCallType == DMR_GROUP_CALL) ? CallTGToModule(uiDstId) : DmrDstIdToModule(uiDstId);

				// link/unlink command ?
				if ( uiDstId == 4000 )
				{
					*cmd = CMD_UNLINK;
				}
				else if ( dstModule != ' ' )
				{
					*cmd = CMD_LINK;
				}
				else
				{
					*cmd = CMD_NONE;
				}

				// build DVHeader
				// resolve extended DMR IDs to base for callsign lookup
				uint32_t mySrcId = (uiSrcId > 9999999) ? uiSrcId / 100 : uiSrcId;
				uint32_t myRptrId = (uiRptrId > 9999999) ? uiRptrId / 100 : uiRptrId;
				CCallsign rpt1 = CCallsign("", myRptrId);
	
				CCallsign rpt2 = m_ReflectorCallsign;
				rpt2.SetCSModule(dstModule);

				// and packet
				header = std::unique_ptr<CDvHeaderPacket>(new CDvHeaderPacket(mySrcId, CCallsign("CQCQCQ"), rpt1, rpt2, uiStreamId, 0, 0));
				if ( header && header->IsValid() )
					return true;
			}
		}
	}
	return false;
}

bool CDmrmmdvmProtocol::IsValidDvFramePacket(const CIp &Ip, const CBuffer &Buffer, std::unique_ptr<CDvHeaderPacket> &header, std::array<std::unique_ptr<CDvFramePacket>, 3> &frames)
{
	uint8_t tag[] = { 'D','M','R','D' };

	if ( (Buffer.size() == 55) && (Buffer.Compare(tag, sizeof(tag)) == 0) )
	{
		// frame details
		uint8_t uiFrameType = (Buffer.data()[15] & 0x30) >> 4;
		uint8_t uiSlot = (Buffer.data()[15] & 0x80) ? DMR_SLOT2 : DMR_SLOT1;
		uint8_t uiCallType = (Buffer.data()[15] & 0x40) ? DMR_PRIVATE_CALL : DMR_GROUP_CALL;
		if ( ((uiFrameType == DMRMMDVM_FRAMETYPE_VOICE) || (uiFrameType == DMRMMDVM_FRAMETYPE_VOICESYNC)) &&
				(uiCallType == DMR_GROUP_CALL) )
		{
			// crack DMR header
			//uint8_t uiSeqId = Buffer.data()[4];
			uint32_t uiSrcId = MAKEDWORD(MAKEWORD(Buffer.data()[7],Buffer.data()[6]),MAKEWORD(Buffer.data()[5],0));
			uint32_t uiDstId = MAKEDWORD(MAKEWORD(Buffer.data()[10],Buffer.data()[9]),MAKEWORD(Buffer.data()[8],0));
			uint32_t uiRptrId = MAKEDWORD(MAKEWORD(Buffer.data()[14],Buffer.data()[13]),MAKEWORD(Buffer.data()[12],Buffer.data()[11]));
			uint8_t uiVoiceSeq = (Buffer.data()[15] & 0x0F);
			uint16_t uiStreamId = DmrdStreamId(Buffer, uiSlot);

			auto stream = GetStream(uiStreamId, &Ip);
			auto pending = m_PendingCalls.find(uiStreamId);
			if ( pending != m_PendingCalls.end() && !(pending->second.ip == Ip) )
				pending = m_PendingCalls.end();
			if ( !stream && pending == m_PendingCalls.end() )
			{
				// rate-limit: only log once per stream ID
				static uint16_t lastLateEntryId = 0;
				if (uiStreamId != lastLateEntryId)
				{
					lastLateEntryId = uiStreamId;
					std::cout << "MMDVM: late entry voice frame, stream " << std::hex << uiStreamId << std::dec << " on TS" << (int)uiSlot << " from " << Ip << std::endl;
				}
				uint8_t cmd;

				// the module of the TG, as for a header (a group call: only those come here)
				const char dstModule = CallTGToModule(uiDstId);

				// link/unlink command ?
				if ( uiDstId == 4000 )
				{
					cmd = CMD_UNLINK;
				}
				else if ( dstModule != ' ' )
				{
					cmd = CMD_LINK;
				}
				else
				{
					cmd = CMD_NONE;
				}

				// build DVHeader — resolve extended DMR IDs to base
				uint32_t mySrcId = (uiSrcId > 9999999) ? uiSrcId / 100 : uiSrcId;
				uint32_t myRptrId = (uiRptrId > 9999999) ? uiRptrId / 100 : uiRptrId;
				CCallsign rpt1 = CCallsign("", myRptrId);
	
				CCallsign rpt2 = m_ReflectorCallsign;
				rpt2.SetCSModule(dstModule);

				// and packet
				header = std::unique_ptr<CDvHeaderPacket>(new CDvHeaderPacket(mySrcId, CCallsign("CQCQCQ"), rpt1, rpt2, uiStreamId, 0, 0));

				if ( g_GateKeeper.MayTransmit(header->GetMyCallsign(), Ip, EProtocol::dmrmmdvm) )
				{
					// handle it
					OnDvHeaderPacketIn(header, Ip, cmd, uiCallType, uiSlot, uiDstId);
				}
			}

			// crack payload
			uint8_t dmrframe[33];
			uint8_t dmr3ambe[27];
			uint8_t dmrambe[9];
			uint8_t dmrsync[7];
			// get the 33 bytes ambe
			memcpy(dmrframe, &(Buffer.data()[20]), 33);
			// extract the 3 ambe frames
			memcpy(dmr3ambe, dmrframe, 14);
			dmr3ambe[13] &= 0xF0;
			dmr3ambe[13] |= (dmrframe[19] & 0x0F);
			memcpy(&dmr3ambe[14], &dmrframe[20], 13);
			// extract sync
			dmrsync[0] = dmrframe[13] & 0x0F;
			memcpy(&dmrsync[1], &dmrframe[14], 5);
			dmrsync[6] = dmrframe[19] & 0xF0;

			// debug
			//CBuffer dump;
			//dump.Set(dmrsync, 6);
			//dump.DebugDump(g_Reflector.m_DebugFile);

			// and create 3 dv frames
			// frame1
			memcpy(dmrambe, &dmr3ambe[0], 9);
			frames[0] = std::unique_ptr<CDvFramePacket>(new CDvFramePacket(dmrambe, dmrsync, uiStreamId, uiVoiceSeq, 1, false));

			// frame2
			memcpy(dmrambe, &dmr3ambe[9], 9);
			frames[1] = std::unique_ptr<CDvFramePacket>(new CDvFramePacket(dmrambe, dmrsync, uiStreamId, uiVoiceSeq, 2, false));

			// frame3
			memcpy(dmrambe, &dmr3ambe[18], 9);
			frames[2] = std::unique_ptr<CDvFramePacket>(new CDvFramePacket(dmrambe, dmrsync, uiStreamId, uiVoiceSeq, 3, false));

			// a call that waits for its first voice: three frames of zero bytes
			// are none, anything else opens its stream (the late entry above
			// may have just made it wait)
			pending = m_PendingCalls.find(uiStreamId);
			if ( !stream && pending != m_PendingCalls.end() && pending->second.ip == Ip )
			{
				bool zero = true;
				for ( auto b : dmr3ambe )
					zero = zero && (b == 0);
				if ( zero )
				{
					pending->second.zeroFrames += 3;
					pending->second.lastPacket.start();
					for ( auto &f : frames )
						f.reset();
					return true;
				}
				OpenPendingCall(uiStreamId);
			}

			// check
			if (frames[0] && frames[1] && frames[2])
				return true;
		}
	}
	return false;
}

bool CDmrmmdvmProtocol::IsValidDvLastFramePacket(const CBuffer &Buffer, std::unique_ptr<CDvFramePacket> &frame)
{
	uint8_t tag[] = { 'D','M','R','D' };

	if ( (Buffer.size() == 55) && (Buffer.Compare(tag, sizeof(tag)) == 0) )
	{
		// frame details
		uint8_t uiFrameType = (Buffer.data()[15] & 0x30) >> 4;
		uint8_t uiSlot = (Buffer.data()[15] & 0x80) ? DMR_SLOT2 : DMR_SLOT1;
		uint8_t uiCallType = (Buffer.data()[15] & 0x40) ? DMR_PRIVATE_CALL : DMR_GROUP_CALL;
		uint8_t uiSlotType = Buffer.data()[15] & 0x0F;
		// private calls (module link commands) never open a stream, so their terminator has none to close
		if ( (uiFrameType == DMRMMDVM_FRAMETYPE_DATASYNC) &&
				(uiSlotType == MMDVM_SLOTTYPE_TERMINATOR) &&
				(uiCallType == DMR_GROUP_CALL) )
		{
			// extract sync
			uint8_t dmrsync[7];
			dmrsync[0] = Buffer.data()[33] & 0x0F;
			memcpy(&dmrsync[1], &Buffer.data()[34], 5);
			dmrsync[6] = Buffer.data()[39] & 0xF0;
			// and check
			if ( (memcmp(dmrsync, g_DmrSyncMSData, sizeof(dmrsync)) == 0) ||
					(memcmp(dmrsync, g_DmrSyncBSData, sizeof(dmrsync)) == 0))
			{
				// get payload
				//CBPTC19696 bptc;
				//uint8_t lcdata[12];
				//bptc.decode(&(Buffer.data()[20]), lcdata);

				// crack DMR header
				//uint8_t uiSeqId = Buffer.data()[4];
				//uint32_t uiSrcId = MAKEDWORD(MAKEWORD(Buffer.data()[7],Buffer.data()[6]),MAKEWORD(Buffer.data()[5],0));
				//uint32_t uiDstId = MAKEDWORD(MAKEWORD(Buffer.data()[10],Buffer.data()[9]),MAKEWORD(Buffer.data()[8],0));
				//uint32_t uiRptrId = MAKEDWORD(MAKEWORD(Buffer.data()[14],Buffer.data()[13]),MAKEWORD(Buffer.data()[12],Buffer.data()[11]));
				//uint8_t uiVoiceSeq = (Buffer.data()[15] & 0x0F);
				uint16_t uiStreamId = DmrdStreamId(Buffer, uiSlot);

				// the last frame: AMBE+2 silence (72 zero bits would decode as voice)
				uint8_t ambe[9];
				memcpy(ambe, AMBE72_SILENCE, sizeof(ambe));


				// and packet
				frame = std::unique_ptr<CDvFramePacket>(new CDvFramePacket(ambe, dmrsync, uiStreamId, 0, 0, true));
				if (frame)
					return true;
			}
		}
	}
	return false;
}

// The DMRD stream id has 32 bits, urfd's have 16: fold it, with the slot, so
// the calls on the two slots of a dual slot hotspot get streams of their own
uint16_t CDmrmmdvmProtocol::DmrdStreamId(const CBuffer &Buffer, uint8_t slot)
{
	const uint8_t *sid = Buffer.data() + 16;
	uint16_t id = (uint16_t)(((sid[0] ^ sid[2]) << 8) | (sid[1] ^ sid[3]));
	if ( slot == DMR_SLOT2 )
		id ^= 0x8000;
	// OpenStream refuses a stream id of 0
	return (id != 0) ? id : 1;
}

////////////////////////////////////////////////////////////////////////////////////////
// packet encoding helpers

void CDmrmmdvmProtocol::EncodeKeepAlivePacket(CBuffer *Buffer, std::shared_ptr<CClient>Client)
{
	uint8_t tag[] = { 'M','S','T','P','O','N','G' };

	Buffer->Set(tag, sizeof(tag));
	// the id the hotspot logged in with, big endian as in all its packets
	const uint32_t uiRptrId = static_cast<CDmrmmdvmClient *>(Client.get())->GetRawDmrId();
	const uint8_t id[4] = { (uint8_t)(uiRptrId >> 24), (uint8_t)(uiRptrId >> 16), (uint8_t)(uiRptrId >> 8), (uint8_t)uiRptrId };
	Buffer->Append(id, 4);
}

void CDmrmmdvmProtocol::EncodeAckPacket(CBuffer *Buffer, const CCallsign &/*Callsign*/)
{
	uint8_t tag[] = { 'R','P','T','A','C','K' };

	Buffer->Set(tag, sizeof(tag));
}

void CDmrmmdvmProtocol::EncodeConnectAckPacket(CBuffer *Buffer, const CCallsign &/*Callsign*/, uint32_t AuthSeed)
{
	uint8_t tag[] = { 'R','P','T','A','C','K' };

	Buffer->Set(tag, sizeof(tag));
	Buffer->Append(AuthSeed);
}

void CDmrmmdvmProtocol::EncodeNackPacket(CBuffer *Buffer, const CCallsign &/*Callsign*/)
{
	uint8_t tag[] = { 'M','S','T','N','A','K' };

	Buffer->Set(tag, sizeof(tag));
}

void CDmrmmdvmProtocol::EncodeClosePacket(CBuffer *Buffer, std::shared_ptr<CClient>/*Client*/)
{
	uint8_t tag[] = { 'M','S','T','C','L' };

	Buffer->Set(tag, sizeof(tag));
}


bool CDmrmmdvmProtocol::EncodeMMDVMHeaderPacket(const CDvHeaderPacket &Packet, uint8_t seqid, CBuffer *Buffer, uint32_t overrideDstId) const
{
	uint8_t tag[] = { 'D','M','R','D' };

	Buffer->Set(tag, sizeof(tag));

	// DMR header
	// uiSeqId
	Buffer->Append((uint8_t)seqid);
	// uiSrcId
	uint32_t uiSrcId = Packet.GetMyCallsign().GetDmrid();
	if (uiSrcId == 0)
		uiSrcId = m_DefaultId;
	AppendDmrIdToBuffer(Buffer, uiSrcId);
	// uiDstId — use override if provided, else from TG map
	uint32_t uiDstId = (overrideDstId != 0) ? overrideDstId : ModuleToDmrDestId(Packet.GetRpt2Module());
	AppendDmrIdToBuffer(Buffer, uiDstId);
	// uiRptrId
	uint32_t uiRptrId = Packet.GetRpt1Callsign().GetDmrid();
	AppendDmrRptrIdToBuffer(Buffer, uiRptrId);
	// uiBitField
	uint8_t outSlot = m_TGMap.ModuleToTimeslot(Packet.GetRpt2Module());
	if (outSlot == 0) outSlot = DMR_SLOT2;  // default TS2
	uint8_t uiBitField =
		(DMRMMDVM_FRAMETYPE_DATASYNC << 4) |
		((outSlot == DMR_SLOT2) ? 0x80 : 0x00) |
		MMDVM_SLOTTYPE_HEADER;
	Buffer->Append((uint8_t)uiBitField);
	// uiStreamId
	uint32_t uiStreamId = Packet.GetStreamId();
	Buffer->Append((uint32_t)uiStreamId);

	// Payload
	AppendVoiceLCToBuffer(Buffer, uiSrcId, uiDstId);

	// BER
	Buffer->Append((uint8_t)0);

	// RSSI
	Buffer->Append((uint8_t)0);

	// done
	return true;
}

void CDmrmmdvmProtocol::EncodeMMDVMPacket(const CDvHeaderPacket &Header, const CDvFramePacket &DvFrame0, const CDvFramePacket &DvFrame1, const CDvFramePacket &DvFrame2, uint8_t seqid, CBuffer *Buffer) const
{
	uint8_t tag[] = { 'D','M','R','D' };
	Buffer->Set(tag, sizeof(tag));
	// DMR header
	// uiSeqId
	Buffer->Append((uint8_t)seqid);
	// uiSrcId
	uint32_t uiSrcId = Header.GetMyCallsign().GetDmrid();

    if(uiSrcId == 0){
		uiSrcId = DvFrame0.GetMyCallsign().GetDmrid();
	}
	if(uiSrcId == 0){
		uiSrcId = DvFrame1.GetMyCallsign().GetDmrid();
	}
	if(uiSrcId == 0){
		uiSrcId = DvFrame2.GetMyCallsign().GetDmrid();
	}
	if(uiSrcId == 0){
		uiSrcId = m_DefaultId;
	}

	AppendDmrIdToBuffer(Buffer, uiSrcId);
	// uiDstId from TG map
	uint32_t uiDstId = ModuleToDmrDestId(Header.GetRpt2Module());
	AppendDmrIdToBuffer(Buffer, uiDstId);
	// uiRptrId
	uint32_t uiRptrId = Header.GetRpt1Callsign().GetDmrid();
	AppendDmrRptrIdToBuffer(Buffer, uiRptrId);
	// uiBitField
	uint8_t outSlot = m_TGMap.ModuleToTimeslot(Header.GetRpt2Module());
	if (outSlot == 0) outSlot = DMR_SLOT2;  // default TS2
	uint8_t uiBitField =
		((outSlot == DMR_SLOT2) ? 0x80 : 0x00);
	if ( DvFrame0.GetDmrPacketId() == 0 )
	{
		uiBitField |= (DMRMMDVM_FRAMETYPE_VOICESYNC << 4);
	}
	else
	{
		uiBitField |= (DMRMMDVM_FRAMETYPE_VOICE << 4);
	}
	uiBitField |= (DvFrame0.GetDmrPacketId() & 0x0F);
	Buffer->Append((uint8_t)uiBitField);

	// uiStreamId
	uint32_t uiStreamId = Header.GetStreamId();
	Buffer->Append((uint32_t)uiStreamId);

	// Payload
	// frame0
	Buffer->ReplaceAt(20, DvFrame0.GetCodecData(ECodecType::dmr), 9);
	// 1/2 frame1
	Buffer->ReplaceAt(29, DvFrame1.GetCodecData(ECodecType::dmr), 5);
	Buffer->ReplaceAt(33, (uint8_t)(Buffer->at(33) & 0xF0));
	// 1/2 frame1
	Buffer->ReplaceAt(39, DvFrame1.GetCodecData(ECodecType::dmr)+4, 5);
	Buffer->ReplaceAt(39, (uint8_t)(Buffer->at(39) & 0x0F));
	// frame2
	Buffer->ReplaceAt(44, DvFrame2.GetCodecData(ECodecType::dmr), 9);

	// sync or embedded signaling
	ReplaceEMBInBuffer(Buffer, DvFrame0.GetDmrPacketId());

	// debug
	//CBuffer dump;
	//dump.Set(&(Buffer->data()[33]), 7);
	//dump.DebugDump(g_Reflector.m_DebugFile);

	// BER
	Buffer->Append((uint8_t)0);

	// RSSI
	Buffer->Append((uint8_t)0);
}


void CDmrmmdvmProtocol::EncodeLastMMDVMPacket(const CDvHeaderPacket &Packet, uint8_t seqid, CBuffer *Buffer, uint32_t overrideDstId) const
{
	uint8_t tag[] = { 'D','M','R','D' };

	Buffer->Set(tag, sizeof(tag));

	// DMR header
	// uiSeqId
	Buffer->Append((uint8_t)seqid);
	// uiSrcId
	uint32_t uiSrcId = Packet.GetMyCallsign().GetDmrid();
	if (uiSrcId == 0)
		uiSrcId = m_DefaultId;
	AppendDmrIdToBuffer(Buffer, uiSrcId);
	// uiDstId — use override if provided, else from TG map
	uint32_t uiDstId = (overrideDstId != 0) ? overrideDstId : ModuleToDmrDestId(Packet.GetRpt2Module());
	AppendDmrIdToBuffer(Buffer, uiDstId);
	// uiRptrId
	uint32_t uiRptrId = Packet.GetRpt1Callsign().GetDmrid();
	AppendDmrRptrIdToBuffer(Buffer, uiRptrId);
	// uiBitField
	uint8_t outSlot = m_TGMap.ModuleToTimeslot(Packet.GetRpt2Module());
	if (outSlot == 0) outSlot = DMR_SLOT2;  // default TS2
	uint8_t uiBitField =
		(DMRMMDVM_FRAMETYPE_DATASYNC << 4) |
		((outSlot == DMR_SLOT2) ? 0x80 : 0x00) |
		MMDVM_SLOTTYPE_TERMINATOR;
	Buffer->Append((uint8_t)uiBitField);
	// uiStreamId
	uint32_t uiStreamId = Packet.GetStreamId();
	Buffer->Append((uint32_t)uiStreamId);

	// Payload
	AppendTerminatorLCToBuffer(Buffer, uiSrcId, uiDstId);

	// BER
	Buffer->Append((uint8_t)0);

	// RSSI
	Buffer->Append((uint8_t)0);
}


////////////////////////////////////////////////////////////////////////////////////////
// DestId to Module helper

char CDmrmmdvmProtocol::DmrDstIdToModule(uint32_t tg) const
{
	// first check TG map (static + dynamic)
	char mod = m_TGMap.TGToModule(tg);
	if (mod != ' ')
		return mod;
	// fallback: legacy 4001-4026 module linking
	if (tg > 4000 && tg < 4027)
	{
		const char m = 'A' + (tg - 4001U);
		if (g_Reflector.IsValidModule(m))
			return m;
	}
	return ' ';
}

char CDmrmmdvmProtocol::CallTGToModule(uint32_t tg) const
{
	const char mod = DmrDstIdToModule(tg);
	if (mod != ' ')
		return mod;
	// a TG the server does not map: a TG booked for a link (UpdateLinkTGs)
	const auto it = m_LinkTGs.find(tg);
	return (it == m_LinkTGs.end()) ? ' ' : it->second;
}

void CDmrmmdvmProtocol::UpdateLinkTGs(void)
{
	// the TGs booked on the admin page for an MMDVMClient link (e.g. on
	// BrandMeister), as their primary TG on a module open to MMDVM: a hotspot
	// keying up on one links that module. Not a secondary TG (RX only, a call
	// there would go out to the network on another TG), not the links' TGs from
	// urfd.ini (TG9 of a link would pull an XLX style hotspot off its module).
	// Also while the link logs in again (after each booking). Built here, in the
	// protocol's thread, so a call takes no lock; when another thread holds the
	// protocols lock (start, admin) the previous list stays until the next try.
	// A TG two links booked on different modules is left out.
	std::unordered_map<uint32_t, char> tgs;
	std::set<uint32_t> ambiguous;
	auto &protocols = g_Reflector.GetProtocols();
	if (!protocols.TryLock())
		return;
	for (const auto &cli : protocols.MmdvmClients())
	{
		for (const auto &m : cli->GetTGMap().GetAllMappings())
		{
			if (m.is_static || !m.is_primary || m.tg == 4000 || !g_Reflector.IsValidModule(m.module) || !g_Reflector.IsModuleOpenTo(m.module, EProtocol::dmrmmdvm))
				continue;
			auto ins = tgs.emplace(m.tg, m.module);
			if (!ins.second && ins.first->second != m.module)
				ambiguous.insert(m.tg);
		}
	}
	protocols.Unlock();
	for (uint32_t tg : ambiguous)
	{
		tgs.erase(tg);
		if (m_LinkTGsAmbiguous.find(tg) == m_LinkTGsAmbiguous.end())
			std::cout << "MMDVM: TG" << tg << " is booked on different modules by two MMDVMClient links, hotspots keying up on it are not linked by it" << std::endl;
	}
	m_LinkTGsAmbiguous.swap(ambiguous);
	m_LinkTGs.swap(tgs);
}

uint32_t CDmrmmdvmProtocol::ModuleToDmrDestId(char m) const
{
	uint32_t tg = m_TGMap.ModuleToTG(m);
	if (tg != 0)
		return tg;
	// fallback: legacy
	return (uint32_t)(m - 'A') + 4001;
}

uint32_t CDmrmmdvmProtocol::GetClientTGForModule(const CDmrmmdvmClient *client, char mod, uint8_t slot) const
{
	const uint32_t tg = client->GetSlotTG(slot, mod);
	return (tg != 0) ? tg : ModuleToDmrDestId(mod);  // fallback to primary TG
}

uint8_t CDmrmmdvmProtocol::TakeSlotFor(CDmrmmdvmClient *client, char mod) const
{
	if ( client->GetModuleMastered() == mod )
		return 0;
	const uint8_t slot = client->SlotOfModule(mod);
	if ( slot == 0 )
		return 0;
	// one call per slot: another module's call holds it until it has been
	// quiet for the hang time, then the next packet takes it
	const char owner = client->GetSlotOwner(slot);
	if ( owner != mod && owner != ' ' && client->GetSlotOwnerTime(slot).time() < MMDVM_SLOT_HANGTIME )
		return 0;
	client->SetSlotOwner(slot, mod);
	return slot;
}

void CDmrmmdvmProtocol::RefreshOwnCall(const CBuffer &Buffer, const CIp &Ip)
{
	// a voice packet of the hotspot's own open call keeps its slot (the hang
	// time counts from its last packet)
	uint8_t tag[] = { 'D','M','R','D' };
	if ( Buffer.size() != 55 || Buffer.Compare(tag, sizeof(tag)) != 0 )
		return;
	const uint8_t slot = (Buffer.data()[15] & 0x80) ? DMR_SLOT2 : DMR_SLOT1;
	auto stream = GetStream(DmrdStreamId(Buffer, slot), &Ip);
	if ( !stream )
		return;
	const char mod = stream->GetModule();
	std::shared_ptr<CClient>client = g_Reflector.GetClients()->FindClient(Ip, EProtocol::dmrmmdvm);
	if ( client )
	{
		auto *mmdvm = static_cast<CDmrmmdvmClient *>(client.get());
		if ( mmdvm->GetSlotOwner(slot) == mod )
			mmdvm->SetSlotOwner(slot, mod);
	}
	g_Reflector.ReleaseClients();
}

char CDmrmmdvmProtocol::SlotActiveModule(const CDmrmmdvmClient *client, uint8_t slot) const
{
	const char owner = client->GetSlotOwner(slot);
	const auto &mods = client->GetSlotModules(slot);
	if ( owner != ' ' && client->GetSlotOwnerTime(slot).time() < MMDVM_SLOT_HANGTIME && mods.find(owner) != std::string::npos )
		return owner;
	if ( client->GetSlotDynamic(slot) != ' ' )
		return client->GetSlotDynamic(slot);
	return mods.empty() ? ' ' : mods[0];
}

void CDmrmmdvmProtocol::ApplyOptions(CDmrmmdvmClient *client, const std::string &options)
{
	// TS1=26363;TS2=262,2625 (also BrandMeister's TS1_1=..;TS1_2=..); other keys
	// (FreeDMR's DIAL, VOICE, ...) are not ours
	const auto isSpace = [](unsigned char c) { return std::isspace(c) != 0; };
	const auto isDigit = [](unsigned char c) { return std::isdigit(c) != 0; };
	std::vector<std::pair<char, uint32_t>> statics[2];
	std::string text = options.substr(0, options.find('\0'));
	std::stringstream items(text);
	std::string item;
	while ( std::getline(items, item, ';') )
	{
		const auto eq = item.find('=');
		if ( eq == std::string::npos )
			continue;
		std::string key = item.substr(0, eq);
		key.erase(std::remove_if(key.begin(), key.end(), isSpace), key.end());
		std::transform(key.begin(), key.end(), key.begin(), [](unsigned char c) { return (char)std::toupper(c); });
		uint8_t slot = 0;
		if ( key == "TS1" || key.rfind("TS1_", 0) == 0 )
			slot = 1;
		else if ( key == "TS2" || key.rfind("TS2_", 0) == 0 )
			slot = 2;
		else
			continue;
		std::stringstream tgs(item.substr(eq + 1));
		std::string word;
		while ( std::getline(tgs, word, ',') )
		{
			word.erase(std::remove_if(word.begin(), word.end(), isSpace), word.end());
			if ( word.empty() || word.size() > 8 || !std::all_of(word.begin(), word.end(), isDigit) )
			{
				if ( !word.empty() )
					std::cout << "MMDVM: " << client->GetCallsign() << " option TS" << (int)slot << "=" << word << " is no TG, ignored" << std::endl;
				continue;
			}
			const uint32_t tg = (uint32_t)std::stoul(word);
			if ( tg == 0 )
				continue;
			const char m = DmrDstIdToModule(tg);
			if ( m == ' ' )
			{
				std::cout << "MMDVM: " << client->GetCallsign() << " option TS" << (int)slot << " TG" << tg << " maps to no module, ignored" << std::endl;
				continue;
			}
			if ( !g_Reflector.IsValidModule(m) )
			{
				std::cout << "MMDVM: " << client->GetCallsign() << " option TS" << (int)slot << " TG" << tg << ": module " << m << " does not exist, ignored" << std::endl;
				continue;
			}
			if ( !g_Reflector.MayLinkModule(m, EProtocol::dmrmmdvm) )
				continue;	// logs the refusal
			bool taken = false;
			for ( const auto &list : statics )
				for ( const auto &e : list )
					taken = taken || (e.first == m);
			if ( taken )
			{
				std::cout << "MMDVM: " << client->GetCallsign() << " option TS" << (int)slot << " TG" << tg << ": module " << m << " is static already, ignored" << std::endl;
				continue;
			}
			statics[slot - 1].emplace_back(m, tg);
		}
	}

	bool changed = false;
	for ( uint8_t s = 1; s <= 2; s++ )
	{
		// unchanged: the same modules on the same TGs (a TG changed by a key-up
		// on an unmapped TG comes back)
		std::string mods;
		bool sameTGs = true;
		for ( const auto &e : statics[s - 1] )
		{
			mods += e.first;
			sameTGs = sameTGs && (client->GetSlotTG(s, e.first) == e.second);
		}
		if ( mods == client->GetSlotStatics(s) && sameTGs )
			continue;
		client->SetSlotStatics(s, statics[s - 1]);
		changed = true;
		std::cout << "MMDVM: " << client->GetCallsign() << " TS" << (int)s << " static";
		if ( statics[s - 1].empty() )
			std::cout << ": none";
		for ( const auto &e : statics[s - 1] )
			std::cout << " " << e.first << " (TG" << e.second << ")";
		std::cout << std::endl;
	}
	if ( changed )
		NotifyNodeUpdated(*client);
}

uint32_t CDmrmmdvmProtocol::SlotTGForLink(uint32_t tg, uint8_t callType) const
{
	// a module linked with a legacy XLX private call 4001-4026 is served on TG9,
	// as xlxd does; DMRGateway's XLX network takes nothing else. A group call
	// to 4001-4026 keeps its TG.
	if (callType == DMR_PRIVATE_CALL && tg > 4000 && tg < 4027 && m_TGMap.TGToModule(tg) == ' ')
		return 9;
	return tg;
}

////////////////////////////////////////////////////////////////////////////////////////
// Buffer & LC helpers

void CDmrmmdvmProtocol::AppendVoiceLCToBuffer(CBuffer *buffer, uint32_t uiSrcId, uint32_t uiDstId) const
{
	uint8_t payload[33];

	// fill payload
	CBPTC19696 bptc;
	memset(payload, 0, sizeof(payload));
	// LC data
	uint8_t lc[12];
	{
		// service options (lc[2]) stay 0 on purpose: a reflector does not pass
		// a single source's OVCM, emergency or privacy on to every linked client
		memset(lc, 0, sizeof(lc));
		// uiDstId
		lc[3] = (uint8_t)LOBYTE(HIWORD(uiDstId));
		lc[4] = (uint8_t)HIBYTE(LOWORD(uiDstId));
		lc[5] = (uint8_t)LOBYTE(LOWORD(uiDstId));
		// uiSrcId
		lc[6] = (uint8_t)LOBYTE(HIWORD(uiSrcId));
		lc[7] = (uint8_t)HIBYTE(LOWORD(uiSrcId));
		lc[8] = (uint8_t)LOBYTE(LOWORD(uiSrcId));
		// parity
		uint8_t parity[4];
		CRS129::encode(lc, 9, parity);
		lc[9]  = parity[2] ^ DMR_VOICE_LC_HEADER_CRC_MASK;
		lc[10] = parity[1] ^ DMR_VOICE_LC_HEADER_CRC_MASK;
		lc[11] = parity[0] ^ DMR_VOICE_LC_HEADER_CRC_MASK;
	}
	// sync
	memcpy(payload+13, g_DmrSyncBSData, sizeof(g_DmrSyncBSData));
	// slot type
	{
		// slot type
		uint8_t slottype[3];
		memset(slottype, 0, sizeof(slottype));
		slottype[0]  = (DMRMMDVM_REFLECTOR_COLOUR << 4) & 0xF0;
		slottype[0] |= (DMR_DT_VOICE_LC_HEADER  << 0) & 0x0FU;
		CGolay2087::encode(slottype);
		payload[12U] = (payload[12U] & 0xC0U) | ((slottype[0U] >> 2) & 0x3FU);
		payload[13U] = (payload[13U] & 0x0FU) | ((slottype[0U] << 6) & 0xC0U) | ((slottype[1U] >> 2) & 0x30U);
		payload[19U] = (payload[19U] & 0xF0U) | ((slottype[1U] >> 2) & 0x0FU);
		payload[20U] = (payload[20U] & 0x03U) | ((slottype[1U] << 6) & 0xC0U) | ((slottype[2U] >> 2) & 0x3CU);

	}
	// and encode
	bptc.encode(lc, payload);

	// and append
	buffer->Append(payload, sizeof(payload));
}

void CDmrmmdvmProtocol::AppendTerminatorLCToBuffer(CBuffer *buffer, uint32_t uiSrcId, uint32_t uiDstId) const
{
	uint8_t payload[33];

	// fill payload
	CBPTC19696 bptc;
	memset(payload, 0, sizeof(payload));
	// LC data
	uint8_t lc[12];
	{
		memset(lc, 0, sizeof(lc));
		// uiDstId
		lc[3] = (uint8_t)LOBYTE(HIWORD(uiDstId));
		lc[4] = (uint8_t)HIBYTE(LOWORD(uiDstId));
		lc[5] = (uint8_t)LOBYTE(LOWORD(uiDstId));
		// uiSrcId
		lc[6] = (uint8_t)LOBYTE(HIWORD(uiSrcId));
		lc[7] = (uint8_t)HIBYTE(LOWORD(uiSrcId));
		lc[8] = (uint8_t)LOBYTE(LOWORD(uiSrcId));
		// parity
		uint8_t parity[4];
		CRS129::encode(lc, 9, parity);
		lc[9]  = parity[2] ^ DMR_TERMINATOR_WITH_LC_CRC_MASK;
		lc[10] = parity[1] ^ DMR_TERMINATOR_WITH_LC_CRC_MASK;
		lc[11] = parity[0] ^ DMR_TERMINATOR_WITH_LC_CRC_MASK;
	}
	// sync
	memcpy(payload+13, g_DmrSyncBSData, sizeof(g_DmrSyncBSData));
	// slot type
	{
		// slot type
		uint8_t slottype[3];
		memset(slottype, 0, sizeof(slottype));
		slottype[0]  = (DMRMMDVM_REFLECTOR_COLOUR << 4) & 0xF0;
		slottype[0] |= (DMR_DT_TERMINATOR_WITH_LC  << 0) & 0x0FU;
		CGolay2087::encode(slottype);
		payload[12U] = (payload[12U] & 0xC0U) | ((slottype[0U] >> 2) & 0x3FU);
		payload[13U] = (payload[13U] & 0x0FU) | ((slottype[0U] << 6) & 0xC0U) | ((slottype[1U] >> 2) & 0x30U);
		payload[19U] = (payload[19U] & 0xF0U) | ((slottype[1U] >> 2) & 0x0FU);
		payload[20U] = (payload[20U] & 0x03U) | ((slottype[1U] << 6) & 0xC0U) | ((slottype[2U] >> 2) & 0x3CU);
	}
	// and encode
	bptc.encode(lc, payload);

	// and append
	buffer->Append(payload, sizeof(payload));
}

// The talker alias is the same for every client, so it goes into the voice
// frame built once for all of them: at burst A the next of its LCs is encoded,
// bursts B-E carry it, F carries nothing.
// Every other superframe stays empty: MMDVMHost puts its own voice LC (with
// this client's TG and its OVCM setting) into a superframe without valid
// embedded data, which a radio needs for late entry
void CDmrmmdvmProtocol::AddTalkerAlias(CDmrmmdvmStreamCacheItem &cache, uint8_t uiDmrPacketId, CBuffer &buffer) const
{
	if ( cache.m_TalkerAlias.empty() )
		return;
	if ( 0 == uiDmrPacketId )
	{
		const unsigned superframe = cache.m_uiSuperframe++;
		cache.m_bEmbeddedReady = (0 == (superframe % 2));
		if ( cache.m_bEmbeddedReady )
			cache.m_Embedded.Encode(cache.m_TalkerAlias[cache.m_uiTAIndex++ % cache.m_TalkerAlias.size()].data());
	}
	else if ( cache.m_bEmbeddedReady && (uiDmrPacketId <= 4) )
	{
		// the EMB clears the embedded bits, so it goes first; LCSS: B first, E last
		const uint8_t lcss = (1 == uiDmrPacketId) ? 1 : ((4 == uiDmrPacketId) ? 2 : 3);
		ReplaceEMBInBuffer(&buffer, uiDmrPacketId, lcss);
		cache.m_Embedded.Fragment(uiDmrPacketId, buffer.data() + 20);
	}
}

// A DMR source's own talker alias (from BrandMeister or the radio) is kept
// in the frames: collect its LCs, and once all of them arrived send its text
// instead of ours, in our format: it may be 7 bit, ISO 8 bit or UTF-8, and a
// Motorola radio shows only UTF-16
void CDmrmmdvmProtocol::TakeSourceTalkerAlias(CDmrmmdvmStreamCacheItem &cache) const
{
	const auto &frame = cache.m_dvFrame0;
	if ( ECodecType::dmr != frame.GetCodecIn() )
		return;

	std::string text;
	if ( !cache.m_SourceTA.Collect(frame.GetDmrPacketId(), frame.GetDvSync(), text) )
		return;
	auto alias = CDmrEmbeddedLC::TalkerAlias(text);
	if ( alias.empty() || alias == cache.m_TalkerAlias )
		return;
	// start over with the header, so no block of ours is taken for one of it
	cache.m_TalkerAlias = std::move(alias);
	cache.m_uiTAIndex = 0;
}

// "CALLSIGN Firstname" from the DMR ID database, or the callsign alone
std::string CDmrmmdvmProtocol::TalkerAliasText(const CCallsign &my)
{
	std::string text = my.GetBase();
	while ( !text.empty() && ' ' == text.back() )
		text.pop_back();
	// no alias for a source without a callsign: its ID says more
	if ( text.empty() || text == UNKNOWN_CALLSIGN )
		return {};

	g_LDid.Lock();
	// an ID only known from its talker alias is not in the database yet
	uint32_t dmrid = g_LDid.FindDmrid(my.GetKey());
	if ( 0 == dmrid )
		dmrid = my.GetDmrid();
	const std::string name = dmrid ? g_LDid.FindName(dmrid) : std::string();
	g_LDid.Unlock();
	const auto first = name.find_first_not_of(' ');
	if ( std::string::npos != first )
		text += " " + name.substr(first, name.find(' ', first) - first);
	return text;
}

void CDmrmmdvmProtocol::ReplaceEMBInBuffer(CBuffer *buffer, uint8_t uiDmrPacketId, uint8_t lcss) const
{
	// voice packet A ?
	if ( uiDmrPacketId == 0 )
	{
		// sync
		buffer->ReplaceAt(33, (uint8_t)(buffer->at(33) | (g_DmrSyncBSVoice[0] & 0x0F)));
		buffer->ReplaceAt(34, g_DmrSyncBSVoice+1, 5);
		buffer->ReplaceAt(39, (uint8_t)(buffer->at(39) | (g_DmrSyncBSVoice[6] & 0xF0)));
	}
	// voice packet B,C,D,E ?
	else if ( (uiDmrPacketId >= 1) && (uiDmrPacketId <= 4 ) )
	{
		// EMB LC
		uint8_t emb[2];
		emb[0]  = (DMRMMDVM_REFLECTOR_COLOUR << 4) & 0xF0;
		//emb[0] |= PI ? 0x08U : 0x00;
		emb[0] |= (lcss << 1) & 0x06;
		emb[1]  = 0x00;
		// encode
		CQR1676::encode(emb);
		// and append
		buffer->ReplaceAt(33, (uint8_t)((buffer->at(33) & 0xF0) | ((emb[0U] >> 4) & 0x0F)));
		buffer->ReplaceAt(34, (uint8_t)((emb[0U] << 4) & 0xF0));
		buffer->ReplaceAt(35, (uint8_t)0);
		buffer->ReplaceAt(36, (uint8_t)0);
		buffer->ReplaceAt(37, (uint8_t)0);
		buffer->ReplaceAt(38, (uint8_t)((emb[1U] >> 4) & 0x0F));
		buffer->ReplaceAt(39, (uint8_t)((buffer->at(39) & 0x0F) | ((emb[1U] << 4) & 0xF0)));
	}
	// voice packet F
	else
	{
		uint8_t emb[2];
		emb[0]  = (DMRMMDVM_REFLECTOR_COLOUR << 4) & 0xF0;
		//emb[0] |= PI ? 0x08U : 0x00;
		//emb[0] |= (LCSS << 1) & 0x06;
		emb[1]  = 0x00;
		// encode
		CQR1676::encode(emb);
		// and append
		buffer->ReplaceAt(33, (uint8_t)((buffer->at(33) & 0xF0) | ((emb[0U] >> 4) & 0x0F)));
		buffer->ReplaceAt(34, (uint8_t)((emb[0U] << 4) & 0xF0));
		buffer->ReplaceAt(35, (uint8_t)0);
		buffer->ReplaceAt(36, (uint8_t)0);
		buffer->ReplaceAt(37, (uint8_t)0);
		buffer->ReplaceAt(38, (uint8_t)((emb[1U] >> 4) & 0x0F));
		buffer->ReplaceAt(39, (uint8_t)((buffer->at(39) & 0x0F) | ((emb[1U] << 4) & 0xF0)));
	}
}

void CDmrmmdvmProtocol::AppendDmrIdToBuffer(CBuffer *buffer, uint32_t id) const
{
	buffer->Append((uint8_t)LOBYTE(HIWORD(id)));
	buffer->Append((uint8_t)HIBYTE(LOWORD(id)));
	buffer->Append((uint8_t)LOBYTE(LOWORD(id)));
}

void CDmrmmdvmProtocol::AppendDmrRptrIdToBuffer(CBuffer *buffer, uint32_t id) const
{
	buffer->Append((uint8_t)HIBYTE(HIWORD(id)));
	buffer->Append((uint8_t)LOBYTE(HIWORD(id)));
	buffer->Append((uint8_t)HIBYTE(LOWORD(id)));
	buffer->Append((uint8_t)LOBYTE(LOWORD(id)));
}

////////////////////////////////////////////////////////////////////////////////////////
// auth helpers

// a salt belongs to the DMR ID and the address that asked for it, so that
// nobody can replace the salt of someone else's login
std::string CDmrmmdvmProtocol::PendingAuthKey(uint32_t rawDmrId, const CIp &Ip)
{
	return std::to_string(rawDmrId) + "@" + Ip.GetAddress() + ":" + std::to_string(Ip.GetPort());
}

bool CDmrmmdvmProtocol::VerifyAuthHash(uint32_t rawDmrId, const CIp &Ip, const uint8_t *clientHash)
{
	// find the pending auth salt for this DMR ID and address
	auto it = m_PendingAuth.find(PendingAuthKey(rawDmrId, Ip));
	if (it == m_PendingAuth.end())
	{
		if (RejectLog("MMDVM: failed logins (no pending auth)", Ip.GetAddress()))
			std::cerr << "MMDVM: auth failed for DMR ID " << rawDmrId << " - no pending auth" << std::endl;
		return false;
	}
	uint32_t salt = it->second.salt;
	const bool expired = std::chrono::duration_cast<std::chrono::seconds>(
		std::chrono::steady_clock::now() - it->second.created).count() > MMDVM_AUTH_TIMEOUT;
	m_PendingAuth.erase(it);
	if (expired)
		return false;
	// Open hotspot access skips the password check, not the normal login exchange.
	if (!m_RequireAuth)
		return true;

	// resolve base ID and find password
	uint32_t baseId = ResolveBaseId(rawDmrId);
	std::string password;
	bool known;
	{
		std::lock_guard<std::mutex> lock(m_PasswordMutex);
		auto pit = m_Passwords.find(baseId);
		known = (pit != m_Passwords.end());
		if (known)
			password = pit->second;
	}
	if (!known)
	{
		// not in urfd.ini, maybe in the credential database
		SCredential cred;
		const auto r = g_Credentials.Lookup(ECredService::mmdvm, std::to_string(baseId), cred);
		if (CCredentialStore::EResult::found != r)
		{
			if (RejectLog("MMDVM: failed logins (no password)", Ip.GetAddress()))
				std::cerr << "MMDVM: auth failed for DMR ID " << rawDmrId << " (base " << baseId << ") - "
				          << (CCredentialStore::EResult::error == r ? "credential database unavailable" : "no password configured") << std::endl;
			return false;
		}
		password = cred.password;
	}

	// empty password = DMR ID is whitelisted, accept any hash
	if (password.empty())
		return true;

	// compute expected hash: SHA256(salt_bytes + password_bytes)
	// salt was sent via Buffer::Append(uint32_t) which uses native byte order (memcpy)
	// the client reads the 4 raw bytes and hashes them — so we must use the same byte order
	uint8_t saltBytes[4];
	memcpy(saltBytes, &salt, 4);  // native byte order, matches what was sent in RPTACK

	std::vector<uint8_t> input;
	input.insert(input.end(), saltBytes, saltBytes + 4);
	input.insert(input.end(), password.begin(), password.end());

	uint8_t expectedHash[32];
	CSHA256 sha256;
	sha256.buffer(input.data(), input.size(), expectedHash);

	// the client sends 32 bytes of hash at Buffer.data()[8..39]
	// constant-time comparison
	uint8_t diff = 0;
	for (int i = 0; i < 32; i++)
		diff |= clientHash[i] ^ expectedHash[i];

	return (diff == 0);
}

void CDmrmmdvmProtocol::CleanupPendingAuth()
{
	auto now = std::chrono::steady_clock::now();
	for (auto it = m_PendingAuth.begin(); it != m_PendingAuth.end(); )
	{
		if (std::chrono::duration_cast<std::chrono::seconds>(now - it->second.created).count() > MMDVM_AUTH_TIMEOUT)
			it = m_PendingAuth.erase(it);
		else
			++it;
	}
}

////////////////////////////////////////////////////////////////////////////////////////
// user management

// a user in urfd.ini stays there, a new one goes to the credential database if there is one
bool CDmrmmdvmProtocol::AddUser(uint32_t baseId, const std::string &password, bool *saved)
{
	bool inIni;
	{
		std::lock_guard<std::mutex> lock(m_PasswordMutex);
		inIni = (m_Passwords.count(baseId) > 0);
	}
	if (!inIni && g_Credentials.Enabled())
	{
		if (!g_Credentials.Store(ECredService::mmdvm, std::to_string(baseId), { password, "" }))
			return false;
		std::cout << "MMDVM: added user DMR ID " << baseId << " to the credential database" << std::endl;
		return true;
	}
	// in urfd.ini as well; one it does not take (read-only, changed meanwhile) holds until a restart
	const bool ini = IniAddUser(baseId, password);
	if (saved)
		*saved = ini;
	{
		std::lock_guard<std::mutex> lock(m_PasswordMutex);
		m_Passwords[baseId] = password;
	}
	std::cout << "MMDVM: added user DMR ID " << baseId << std::endl;
	return true;
}

bool CDmrmmdvmProtocol::AddUserByCallsign(const std::string &callsign, const std::string &password, bool *saved)
{
	// Build CCallsign outside lock — its constructor also acquires g_LDid
	UCallsign key = CCallsign(callsign).GetKey();
	g_LDid.Lock();
	uint32_t dmrid = g_LDid.FindDmrid(key);
	g_LDid.Unlock();
	if (dmrid == 0)
		return false;
	return AddUser(dmrid, password, saved);
}

// removes the user from urfd.ini and from the credential database
int CDmrmmdvmProtocol::RemoveUser(uint32_t baseId, bool *saved)
{
	bool inIni;
	{
		std::lock_guard<std::mutex> lock(m_PasswordMutex);
		inIni = m_Passwords.count(baseId) > 0;
	}
	if (inIni)
	{
		// from urfd.ini as well; one still in it (read-only, changed meanwhile) is back after a restart
		const bool ini = IniRemoveUser(baseId);
		if (saved)
			*saved = ini;
		{
			std::lock_guard<std::mutex> lock(m_PasswordMutex);
			m_Passwords.erase(baseId);
		}
		std::cout << "MMDVM: removed user DMR ID " << baseId << std::endl;
	}
	const int inDb = g_Credentials.Remove(ECredService::mmdvm, std::to_string(baseId));
	if (inDb > 0)
		std::cout << "MMDVM: removed user DMR ID " << baseId << " from the credential database" << std::endl;
	if (inDb < 0)
		return -1;	// it may still be in the database
	return (inIni || inDb > 0) ? 1 : 0;
}

int CDmrmmdvmProtocol::RemoveUserByCallsign(const std::string &callsign, bool *saved)
{
	UCallsign key = CCallsign(callsign).GetKey();
	g_LDid.Lock();
	uint32_t dmrid = g_LDid.FindDmrid(key);
	g_LDid.Unlock();
	if (dmrid == 0)
		return 0;
	return RemoveUser(dmrid, saved);
}

std::vector<CDmrmmdvmProtocol::SUserEntry> CDmrmmdvmProtocol::GetUsers() const
{
	std::vector<SUserEntry> users;
	{
		std::lock_guard<std::mutex> lock(m_PasswordMutex);
		for (const auto &[id, pw] : m_Passwords)
			users.push_back({ id, "", "ini" });
	}
	// then the database's, unless urfd.ini has them (it wins at the login)
	std::vector<std::pair<std::string, std::string>> dbUsers;
	g_Credentials.List(ECredService::mmdvm, dbUsers);
	for (const auto &u : dbUsers)
	{
		if (u.first.empty() || !std::all_of(u.first.begin(), u.first.end(), ::isdigit) || u.first.size() > 9)
			continue;
		const uint32_t id = (uint32_t)std::stoul(u.first);
		if (std::none_of(users.begin(), users.end(), [id](const SUserEntry &e) { return e.dmrid == id; }))
			users.push_back({ id, "", "db" });
	}
	for (auto &e : users)
	{
		// resolve callsign (try extended ID first, fall back to base ID)
		g_LDid.Lock();
		const UCallsign *ucs = g_LDid.FindCallsign(e.dmrid);
		if (!ucs && e.dmrid > 9999999)
			ucs = g_LDid.FindCallsign(e.dmrid / 100);
		g_LDid.Unlock();
		if (ucs)
			e.callsign = std::string(ucs->c, strnlen(ucs->c, CALLSIGN_LEN));
	}
	return users;
}

////////////////////////////////////////////////////////////////////////////////////////
// INI persistence

// a user may be in urfd.ini by callsign as well (resolved to its DMR ID when it is read)
static std::string IniCallsign(uint32_t baseId)
{
	std::string cs;
	g_LDid.Lock();
	if ( const UCallsign *u = g_LDid.FindCallsign(baseId) )
		cs.assign(u->c, sizeof(u->c));
	g_LDid.Unlock();
	cs.erase(cs.find_last_not_of(' ') + 1);
	return cs;
}

bool CDmrmmdvmProtocol::IniAddUser(uint32_t baseId, const std::string &password)
{
	return SetIniKey(g_Reflector.GetConfigPath(), "MMDVM", std::to_string(baseId), &password, IniCallsign(baseId));
}

bool CDmrmmdvmProtocol::IniRemoveUser(uint32_t baseId)
{
	return SetIniKey(g_Reflector.GetConfigPath(), "MMDVM", std::to_string(baseId), nullptr, IniCallsign(baseId));
}

////////////////////////////////////////////////////////////////////////////////////////
// RPTC config parsing

bool CDmrmmdvmProtocol::ParseConfigPacket(const CBuffer &Buffer, const CIp &Ip)
{
	if (Buffer.size() < 302) return false;

	SPeerInfo info;
	uint32_t uiRptrId = MAKEDWORD(MAKEWORD(Buffer.data()[7],Buffer.data()[6]),MAKEWORD(Buffer.data()[5],Buffer.data()[4]));
	info.dmrid = uiRptrId;

	auto extractField = [&](size_t offset, size_t len) -> std::string {
		std::string s((const char *)&Buffer.data()[offset], len);
		// trim trailing spaces and nulls
		while (!s.empty() && (s.back() == ' ' || s.back() == '\0')) s.pop_back();
		return s;
	};

	info.callsign = extractField(8, 8);
	info.rxFreq = extractField(16, 9);
	info.txFreq = extractField(25, 9);
	info.txPower = extractField(34, 2);
	info.colorCode = extractField(36, 2);
	info.latitude = extractField(38, 8);
	info.longitude = extractField(46, 9);
	info.height = extractField(55, 3);
	info.location = extractField(58, 20);
	info.description = extractField(78, 19);
	info.slots = extractField(97, 1);
	info.url = extractField(98, 124);
	info.softwareId = extractField(222, 40);
	info.packageId = extractField(262, 40);
	info.populated = true;

	// anyone can send an RPTC, keep it only for a logged in hotspot
	const bool loggedIn = (nullptr != g_Reflector.GetClients()->FindClient(Ip, EProtocol::dmrmmdvm));
	g_Reflector.ReleaseClients();
	if (!loggedIn)
		return false;

	{
		std::lock_guard<std::mutex> lock(m_PeerInfoMutex);
		m_PeerInfoMap[Ip.GetAddress()] = info;
	}

	std::cout << "MMDVM: config from " << info.callsign << ": " << info.softwareId
	          << " @ " << info.location << " (" << info.rxFreq << "/" << info.txFreq << " Hz)" << std::endl;
	return true;
}
