//  Copyright © 2019 Marius Petrescu (YO2LOJ). All rights reserved.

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

#include <sstream>
#include <arpa/inet.h>
#include <netinet/ip.h>
#include <netinet/ip_icmp.h>
#include <string.h>
#include <sys/stat.h>

#include "Global.h"
#include "G3Client.h"
#include "G3Protocol.h"
#include "ThreadName.h"

// Linux's name; the BSDs and macOS call it ICMP_UNREACH (3 on all of them)
#ifndef ICMP_DEST_UNREACH
#define ICMP_DEST_UNREACH ICMP_UNREACH
#endif

////////////////////////////////////////////////////////////////////////////////////////
// operation

bool CG3Protocol::Initialize(const char */*type*/, const EProtocol ptype, const uint16_t /*port*/, const bool /*has_ipv4*/, const bool /*has_ipv6*/)
// everything is hard coded until ICOM gets their act together and start supporting IPv6
{
	// CProtocol::Initialize is not called here: without it G3 was EProtocol::none
	// for the admin's protocol list and blocks, the router and its thread's name
	m_ProtocolType = ptype;

	//config data
	const std::string ipv4address(g_Configure.GetString(g_Keys.ip.ipv4bind));

	m_Options.LoadFromFile(g_Configure.GetString(g_Keys.files.terminal));

	// init reflector apparent callsign
	m_ReflectorCallsign = g_Reflector.GetCallsign();

	// reset stop flag
	keep_running = true;

	// create our sockets
	CIp ip(AF_INET, G3_DV_PORT, ipv4address.c_str());
	if ( ip.IsSet() )
	{
		if (! m_Socket4.Open(ip))
			return false;
	}
	else
		return false;

	std::cout << "Listening on " << ip << std::endl;

	//create helper socket
	ip.SetPort(G3_PRESENCE_PORT);
	if (! m_PresenceSocket.Open(ip))
	{
		std::cerr << "Error opening socket on port UDP" << G3_PRESENCE_PORT << " on ip " << ip << std::endl;
		return false;
	}

	ip.SetPort(G3_CONFIG_PORT);
	if (! m_ConfigSocket.Open(ip))
	{
		std::cerr << "Error opening G3 config socket on port UDP" << G3_CONFIG_PORT << " on ip " << ip << std::endl;
		return false;
	}

	if (! m_IcmpRawSocket.Open(IPPROTO_ICMP))
	{
		std::cerr << "Error opening raw socket for ICMP" << std::endl;
		return false;
	}

	// start helper threads
	m_Future         = std::async(std::launch::async, &CG3Protocol::Thread, this);
	m_PresenceFuture = std::async(std::launch::async, &CG3Protocol::PresenceThread, this);
	m_ConfigFuture   = std::async(std::launch::async, &CG3Protocol::ConfigThread, this);
	m_IcmpFuture     = std::async(std::launch::async, &CG3Protocol::IcmpThread, this);

	// update time
	m_LastKeepaliveTime.start();

	std::cout << "Initialized G3 Protocol, all threads started" << std::endl;
	return true;
}

void CG3Protocol::Close(void)
{
	// the task first, then the threads below, which run while keep_running
	StopTask();

	if (m_PresenceFuture.valid())
	{
		m_PresenceFuture.get();
	}

	if (m_ConfigFuture.valid())
	{
		m_ConfigFuture.get();
	}

	if (m_IcmpFuture.valid())
	{
		m_IcmpFuture.get();
	}

	// base class
	CProtocol::Close();
}


////////////////////////////////////////////////////////////////////////////////////////
// private threads

void CG3Protocol::PresenceThread()
{
	SetThreadName("urfd-g3-pres");
	while (keep_running)
	{
		PresenceTask();
	}
}

void CG3Protocol::ConfigThread()
{
	SetThreadName("urfd-g3-config");
	while (keep_running)
	{
		ConfigTask();
	}
}

void CG3Protocol::IcmpThread()
{
	SetThreadName("urfd-g3-icmp");
	while (keep_running)
	{
		IcmpTask();
	}
}


////////////////////////////////////////////////////////////////////////////////////////
// presence task

void CG3Protocol::PresenceTask(void)
{
	CBuffer             Buffer;
	CIp                 ReqIp;
	CCallsign           Callsign;
	CCallsign           Owner;
	CCallsign           Terminal;

	// only answers requests: the wait matters for the end of the thread alone
	if ( m_PresenceSocket.Receive(Buffer, ReqIp, PROTOCOL_IDLE_WAIT) )
	{

		CIp Ip(ReqIp);
		Ip.SetPort(G3_DV_PORT);

		if (Buffer.size() == 32)
		{
			Callsign.SetCallsign(&Buffer.data()[8], 8);
			Owner.SetCallsign(&Buffer.data()[16], 8);
			Terminal.SetCallsign(&Buffer.data()[24], 8);

			std::cout << "Presence from owner " << Owner << " on " << Ip << " as " << Callsign << " on terminal " << Terminal << std::endl;

			// accept
			Buffer.data()[2] = 0x80; // response
			Buffer.data()[3] = 0x00; // ok

			Buffer.Append(GatewayAddress(Ip));

			CClients *clients = g_Reflector.GetClients();
			auto it = clients->begin();
			std::shared_ptr<CClient>extant = nullptr;
			while ( (extant = clients->FindNextClient(EProtocol::g3, it)) != nullptr )
			{
				CIp ClIp = extant->GetIp();
				if (ClIp.GetAddr() == Ip.GetAddr())
				{
					break;
				}
			}

			if (extant == nullptr)
			{
				it = clients->begin();

				// do we already have a client with the same call (IP changed)?
				while ( (extant = clients->FindNextClient(EProtocol::g3, it)) != nullptr )
				{
					if (extant->GetCallsign().HasSameCallsign(Terminal))
					{
						//delete old client
						clients->RemoveClient(extant);
						break;
					}
				}

				// create new client and append
				clients->AddClient(std::make_shared<CG3Client>(Terminal, Ip));
			}
			else
			{
				// client changed callsign
				if (!extant->GetCallsign().HasSameCallsign(Terminal))
				{
					//delete old client
					clients->RemoveClient(extant);

					// create new client and append
					clients->AddClient(std::make_shared<CG3Client>(Terminal, Ip));
				}
			}
			g_Reflector.ReleaseClients();

			m_PresenceSocket.Send(Buffer, ReqIp);
		}
	}
}


////////////////////////////////////////////////////////////////////////////////////////
// configuration task

void CG3Protocol::ConfigTask(void)
{
	CBuffer             Buffer;
	CIp                 Ip;
	CCallsign           Call;
	bool                isRepeaterCall;

	// only answers requests: the wait matters for the end of the thread alone
	if ( m_ConfigSocket.Receive(&Buffer, &Ip, PROTOCOL_IDLE_WAIT) != -1 )
	{
		if (Buffer.size() == 16)
		{
			if (memcmp(&Buffer.data()[8], "        ", 8) == 0)
			{
				Call = GetReflectorCallsign();
			}
			else
			{
				Call.SetCallsign(&Buffer.data()[8], 8);
			}

			isRepeaterCall = ((Buffer.data()[2] & 0x10) == 0x10);

			std::cout << "Config request from " << Ip << " for " << Call << " (" << (isRepeaterCall ? "repeater" : "routed") << ")" << std::endl;

			Buffer.data()[2] |= 0x80; // response

			if (isRepeaterCall)
			{
				if (MatchesReflectorOrAlias(Call) && (g_Reflector.MayLinkModule(Call.GetCSModule(), EProtocol::g3)))
				{
					Buffer.data()[3] = 0x00; // ok
				}
				else
				{
					std::cout << "Module " << Call << " invalid" << std::endl;
					Buffer.data()[3] = 0x01; // reject
				}
			}
			else
			{
				// reject routed calls for now
				Buffer.data()[3] = 0x01; // reject
			}

			char module = Call.GetCSModule();

			if (!m_Options.ModuleAllowed(module))
			{
				// restricted
				std::cout << "Module " << Call << " restricted by configuration" << std::endl;
				Buffer.data()[3] = 0x01; // reject
			}

			// UR
			Buffer.resize(8);
			Buffer.Append((uint8_t *)(const char *)Call, CALLSIGN_LEN - 1);
			Buffer.Append((uint8_t)module);

			// RPT1 (echo the requested callsign so device uses it in stream headers)
			Buffer.Append((uint8_t *)(const char *)Call, CALLSIGN_LEN - 1);
			Buffer.Append((uint8_t)'G');

			// RPT2
			Buffer.Append((uint8_t *)(const char *)Call, CALLSIGN_LEN - 1);

			if (isRepeaterCall)
			{
				Buffer.Append((uint8_t)Call.GetCSModule());
			}
			else
			{
				// routed - no module for now
				Buffer.Append((uint8_t)' ');
			}

			if (Buffer.data()[3] == 0x00)
			{
				uint32_t gwAddr = GatewayAddress(Ip);
				std::cout << "External G3 gateway address " << inet_ntoa(*(in_addr *)&gwAddr) << std::endl;
				Buffer.Append(gwAddr);

				// Bind the G3 client (identified by source IP) to the requested module so
				// inbound traffic flows before the terminal has transmitted for the first time.
				// Reached only when isRepeaterCall was accepted above.
				CClients *clients = g_Reflector.GetClients();
				auto it = clients->begin();
				std::shared_ptr<CClient>client = nullptr;
				while ( (client = clients->FindNextClient(EProtocol::g3, it)) != nullptr )
				{
					if (client->GetIp().GetAddr() == Ip.GetAddr())
					{
						if (!client->IsAMaster() && client->GetReflectorModule() != module)
						{
							client->SetReflectorModule(module);
							std::cout << "G3 client " << client->GetCallsign() << " bound to module " << module << std::endl;
						}
						break;
					}
				}
				g_Reflector.ReleaseClients();
			}
			else
			{
				Buffer.Append(0u);
			}

			m_ConfigSocket.Send(Buffer, Ip);
		}
	}
}

////////////////////////////////////////////////////////////////////////////////////////
// icmp task

void CG3Protocol::IcmpTask(void)
{
	uint8_t Buffer[RAW_BUFFER_LENMAX];
	CIp Ip;
	int iIcmpType;

	// the wait matters for the end of the thread alone
	if ((iIcmpType = m_IcmpRawSocket.IcmpReceive(Buffer, &Ip, PROTOCOL_IDLE_WAIT)) != -1)
	{
		if (iIcmpType == ICMP_DEST_UNREACH)
		{
			CClients *clients = g_Reflector.GetClients();
			auto it = clients->begin();
			std::shared_ptr<CClient>client = nullptr;
			while ( (client = clients->FindNextClient(EProtocol::g3, it)) != nullptr )
			{
				CIp ClientIp = client->GetIp();
				if (ClientIp.GetAddr() == Ip.GetAddr())
				{
					clients->RemoveClient(client);
				}
			}
			g_Reflector.ReleaseClients();
		}
	}
}


////////////////////////////////////////////////////////////////////////////////////////
// DV task

void CG3Protocol::Task(void)
{
	CBuffer   Buffer;
	CIp       Ip;
	CCallsign Callsign;
	std::unique_ptr<CDvHeaderPacket>    Header;
	std::unique_ptr<CDvFramePacket>     Frame;

	// any incoming packet ? (Receive4 wakes for the router's packets as well)
	if ( Receive4(Buffer, Ip, WaitTime()) )
	{
		CIp ClIp;
		CIp *BaseIp = nullptr;
		CClients *clients = g_Reflector.GetClients();
		auto it = clients->begin();
		std::shared_ptr<CClient>client = nullptr;
		while ( (client = clients->FindNextClient(EProtocol::g3, it)) != nullptr )
		{
			ClIp = client->GetIp();
			if (ClIp.GetAddr() == Ip.GetAddr())
			{
				BaseIp = &ClIp;
				client->Alive();
				// suppress host checks - no ping needed to trigger potential ICMPs
				// the regular data flow will do it
				m_LastKeepaliveTime.start();
				break;
			}
		}
		g_Reflector.ReleaseClients();

		if (BaseIp != nullptr)
		{
			// crack the packet
			if ( IsValidDvFramePacket(Buffer, Frame) )
			{
				OnDvFramePacketIn(Frame, BaseIp);
			}
			else if ( IsValidDvHeaderPacket(Buffer, Header) )
			{
				// callsign muted?
				if ( g_GateKeeper.MayTransmit(Header->GetMyCallsign(), Ip, EProtocol::g3, Header->GetRpt2Module()) )
				{
					// handle it
					OnDvHeaderPacketIn(Header, *BaseIp);
				}
			}
		}
	}

	// handle end of streaming timeout
	CheckStreamsTimeout();

	// handle queue from reflector
	HandleQueue();

	// keep alive during idle if needed
	if ( m_LastKeepaliveTime.time() > G3_KEEPALIVE_PERIOD )
	{
		// handle keep alives
		HandleKeepalives();

		// update time
		m_LastKeepaliveTime.start();

		// reload option if needed - called once every G3_KEEPALIVE_PERIOD
		NeedReload();
	}
}

////////////////////////////////////////////////////////////////////////////////////////
// queue helper

void CG3Protocol::HandleQueue(void)
{
	while (! m_Queue.IsEmpty())
	{
		// suppress host checks
		m_LastKeepaliveTime.start();

		// get the packet
		auto packet = m_Queue.Pop();

		// encode it
		CBuffer buffer;
		if ( EncodeDvPacket(*packet, buffer) )
		{
			// and push it to all our clients linked to the module and who are not streaming in
			CClients *clients = g_Reflector.GetClients();
			auto it = clients->begin();
			std::shared_ptr<CClient>client = nullptr;
			while ( (client = clients->FindNextClient(EProtocol::g3, it)) != nullptr )
			{
				// is this client busy ?
				if ( !client->IsAMaster() && (client->GetReflectorModule() == packet->GetPacketModule()) )
				{
					// not busy, send the packet
					int n = packet->IsDvHeader() ? 5 : 1;
					for ( int i = 0; i < n; i++ )
					{
						Send(buffer, client->GetIp());
					}
				}
			}
			g_Reflector.ReleaseClients();
		}
	}
}

////////////////////////////////////////////////////////////////////////////////////////
// keepalive helpers

void CG3Protocol::HandleKeepalives(void)
{
	// G3 Terminal mode does not support keepalive
	// We will send some short packed and expect
	// A ICMP unreachable on failure
	CBuffer keepalive((uint8_t *)"PING", 4);

	// iterate on clients
	CClients *clients = g_Reflector.GetClients();
	auto it = clients->begin();
	std::shared_ptr<CClient>client = nullptr;
	while ( (client = clients->FindNextClient(EProtocol::g3, it)) != nullptr )
	{
		if (!client->IsAlive())
		{
			clients->RemoveClient(client);
		}
		else
		{
			// send keepalive packet
			Send(keepalive, client->GetIp());
		}
	}
	g_Reflector.ReleaseClients();
}

////////////////////////////////////////////////////////////////////////////////////////
// streams helpers

void CG3Protocol::OnDvHeaderPacketIn(std::unique_ptr<CDvHeaderPacket> &Header, const CIp &Ip)
{
	// find the stream
	auto stream = GetStream(Header->GetStreamId(), &Ip);

	if ( stream )
	{
		// stream already open
		// skip packet, but tickle the stream
		stream->Tickle();
	}
	else
	{
		// no stream open yet, open a new one
		CCallsign my(Header->GetMyCallsign());
		CCallsign rpt1(Header->GetRpt1Callsign());
		CCallsign rpt2(Header->GetRpt2Callsign());

		// find this client
		CClients *clients = g_Reflector.GetClients();
		auto it = clients->begin();
		std::shared_ptr<CClient>client = nullptr;
		while ( (client = clients->FindNextClient(EProtocol::g3, it)) != nullptr )
		{
			CIp ClIp = client->GetIp();
			if (ClIp.GetAddr() == Ip.GetAddr())
			{
				break;
			}
		}

		if ( client )
		{

			// move it to the proper module
			if (MatchesReflectorOrAlias(rpt2))
			{
				if (client->GetReflectorModule() != rpt2.GetCSModule())
				{
					auto new_module = rpt2.GetCSModule();
					if (m_Options.ModuleAllowed(new_module))
					{
						client->SetReflectorModule(new_module);
					}
					else
					{
						g_Reflector.ReleaseClients();
						return;
					}
				}

				// get client callsign
				rpt1 = client->GetCallsign();

				// and try to open the stream
				if ( (stream = g_Reflector.OpenStream(Header, client)) != nullptr )
				{
					// keep the handle
					m_Streams[stream->GetStreamId()] = stream;
				}

				// update last heard
				if ( stream || g_Reflector.ShowsHeard(rpt2.GetCSModule(), client) )
				{
					g_Reflector.GetUsers()->Hearing(my, rpt1, rpt2, "G3");
					g_Reflector.ReleaseUsers();
				}
			}
		}
		// release
		g_Reflector.ReleaseClients();
	}
}


////////////////////////////////////////////////////////////////////////////////////////
// packet decoding helpers

bool CG3Protocol::IsValidDvHeaderPacket(const CBuffer &Buffer, std::unique_ptr<CDvHeaderPacket> &header)
{
	if ( 56==Buffer.size() && 0==Buffer.Compare((uint8_t *)"DSVT", 4) && 0x10U==Buffer.data()[4] && 0x20U==Buffer.data()[8] )
	{
		// create packet
		header = std::unique_ptr<CDvHeaderPacket>(new CDvHeaderPacket((struct dstar_header *)&(Buffer.data()[15]), *((uint16_t *)&(Buffer.data()[12])), 0x80));
		// check validity of packet
		if ( header && header->IsValid() )
			return true;
	}
	return false;
}

bool CG3Protocol::IsValidDvFramePacket(const CBuffer &Buffer, std::unique_ptr<CDvFramePacket> &dvframe)
{
	if ( 27==Buffer.size() && 0==Buffer.Compare((uint8_t *)"DSVT", 4) && 0x20U==Buffer.data()[4] && 0x20U==Buffer.data()[8] )
	{
		// create packet
		dvframe = std::unique_ptr<CDvFramePacket>(new CDvFramePacket((SDStarFrame *)&(Buffer.data()[15]), *((uint16_t *)&(Buffer.data()[12])), Buffer.data()[14]));
		// check validity of packet
		if ( dvframe && dvframe->IsValid() )
			return true;
	}
	return false;
}

////////////////////////////////////////////////////////////////////////////////////////
// packet encoding helpers

bool CG3Protocol::EncodeDvHeaderPacket(const CDvHeaderPacket &Packet, CBuffer &Buffer) const
{
	uint8_t tag[]	= { 'D','S','V','T',0x10,0x00,0x00,0x00,0x20,0x00,0x01,0x02 };
	struct dstar_header DstarHeader;

	Packet.ConvertToDstarStruct(&DstarHeader);

	Buffer.Set(tag, sizeof(tag));
	Buffer.Append(Packet.GetStreamId());
	Buffer.Append((uint8_t)0x80);
	Buffer.Append((uint8_t *)&DstarHeader, sizeof(struct dstar_header));

	return true;
}

bool CG3Protocol::EncodeDvFramePacket(const CDvFramePacket &Packet, CBuffer &Buffer) const
{
	uint8_t tag[] = { 'D','S','V','T',0x20,0x00,0x00,0x00,0x20,0x00,0x01,0x02 };

	Buffer.Set(tag, sizeof(tag));
	Buffer.Append(Packet.GetStreamId());
	if (Packet.IsLastPacket())
	{
		uint8_t tag2[] = { 0x55,0xC8,0x7A,0x00,0x00,0x00,0x00,0x00,0x00,0x25,0x1A,0xC6 };

		Buffer.Append((uint8_t)((Packet.GetPacketId() % 21) | 0x40));
		Buffer.Append(tag2, sizeof(tag2));
	}
	else
	{
		Buffer.Append((uint8_t)(Packet.GetPacketId() % 21));
		Buffer.Append((uint8_t *)Packet.GetCodecData(ECodecType::dstar), 9);
		Buffer.Append((uint8_t *)Packet.GetDvData(), 3);
	}

	return true;

}

////////////////////////////////////////////////////////////////////////////////////////
// option helpers

bool CG3Protocol::MatchesReflectorOrAlias(const CCallsign &cs) const
{
	return m_ReflectorCallsign.HasSameCallsign(cs) || m_Options.IsAlias(cs);
}

void CG3Protocol::NeedReload(void)
{
	if (m_Options.ReloadFromFile())	// only when the file changed
	{
		// we have new options - iterate on clients for potential removal
		CClients *clients = g_Reflector.GetClients();
		auto it = clients->begin();
		std::shared_ptr<CClient>client = nullptr;
		while ( (client = clients->FindNextClient(EProtocol::g3, it)) != nullptr )
		{
			if (!m_Options.ModuleAllowed(client->GetReflectorModule()))
				clients->RemoveClient(client);
		}
		g_Reflector.ReleaseClients();
	}
}

bool CG3Options::ModuleAllowed(char module) const
{
	std::lock_guard<std::mutex> lock(m_Mutex);
	return strchr(m_Modules.c_str(), '*') || (module && strchr(m_Modules.c_str(), module));
}

bool CG3Options::IsAlias(const CCallsign &cs) const
{
	std::lock_guard<std::mutex> lock(m_Mutex);
	for (const auto &alias : m_Aliases)
	{
		if (alias.HasSameCallsign(cs))
			return true;
	}
	return false;
}

uint32_t CG3Options::GwAddress(void) const
{
	std::lock_guard<std::mutex> lock(m_Mutex);
	return m_GwAddress;
}

// under m_FileMutex (ListFile.h)
bool CG3Options::Load(const std::string &filename)
{
	std::string line;
	int opts = 0;

	const SFileStamp stamp = SFileStamp::Of(filename);	// before it is read: a change meanwhile reads it again
	std::string content;
	if (! ReadWholeFile(filename, content))
	{
		// the options stay, read again when the file is there or changes
		const int err = errno;
		if (stamp.valid)
			std::cerr << "G3 handler cannot read " << filename << ": " << strerror(err) << std::endl;
		Missing(filename);
		return false;
	}
	std::istringstream file(content);

	// read into these, taken over at once at the end
	uint32_t gwAddress = 0u;
	std::string modules("*");
	std::vector<CCallsign> aliases;

	while (std::getline(file, line))	// lines of any length
	{
		Trim(line);
		char *szt = &line[0];
		char *szval;

		if ((::strlen(szt) > 0) && szt[0] != '#')
		{
			char *save = nullptr;
			if ((szt = ::strtok_r(szt, " ,\t", &save)) != nullptr)
			{
				if ((szval = ::strtok_r(nullptr, " ,\t", &save)) != nullptr)
				{
					if (::strncmp(szt, "address", 7) == 0)
					{
						in_addr addr = { .s_addr = inet_addr(szval) };
						if (addr.s_addr)
						{
							std::cout << "G3 handler address set to " << inet_ntoa(addr) << std::endl;
							gwAddress = addr.s_addr;
							opts++;
						}
					}
					else if (strncmp(szt, "modules", 7) == 0)
					{
						std::cout << "G3 handler module list set to " << szval << std::endl;
						modules = szval;
						opts++;
					}
					else if (strncmp(szt, "alias", 5) == 0)
					{
						CCallsign alias;
						alias.SetCallsign(std::string(szval), false);
						aliases.push_back(alias);
						std::cout << "G3 handler alias callsign added: " << alias << std::endl;
						opts++;
					}
					// unknown options are ignored
				}
			}
		}
	}
	std::cout << "G3 handler loaded " << opts << " options from file " << filename << std::endl;
	{
		std::lock_guard<std::mutex> lock(m_Mutex);
		m_GwAddress = gwAddress;
		m_Modules.swap(modules);
		m_Aliases.swap(aliases);
	}
	Loaded(filename, stamp);
	return true;
}

// a private address (RFC 1918, shared address space, loopback), in network order
static bool IsPrivateIPv4(uint32_t be)
{
	const uint32_t a = ntohl(be);
	return (a >> 24) == 10 || (a >> 20) == (172u << 4 | 1) || (a >> 16) == (192u << 8 | 168)
		|| (a >> 22) == (100u << 2 | 1) || (a >> 24) == 127;
}

// the address a terminal is told to reach us at: "address" of the terminal file;
// else the address its packet came in at, unless that is a private one and the
// terminal is on the internet (urfd behind NAT): then the external IPv4, which
// follows a change of the uplink
uint32_t CG3Protocol::GatewayAddress(const CIp &client)
{
	if (const uint32_t gw = m_Options.GwAddress())
		return gw;
	const uint32_t local = *(uint32_t *)m_ConfigSocket.GetLocalAddr();
	in_addr ext;
	if (AF_INET == client.GetFamily() && !IsPrivateIPv4(client.GetAddr()) && (INADDR_ANY == local || IsPrivateIPv4(local))
	    && 1 == inet_pton(AF_INET, g_Reflector.GetExternalIPv4().c_str(), &ext))
		return ext.s_addr;
	return local;
}
