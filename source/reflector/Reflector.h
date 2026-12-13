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

#pragma once

#include <unordered_map>
#include <chrono>
#include <condition_variable>
#include <mutex>
#include <vector>
#include <map>
#include <set>
#include <shared_mutex>

#include "Users.h"
#include "Clients.h"
#include "Peers.h"
#include "Protocols.h"
#include "PacketStream.h"
#include "CallingHome.h"

#ifndef NO_DHT
#include "dht-values.h"
#endif


////////////////////////////////////////////////////////////////////////////////////////
// define

// event defines
#define EVENT_NONE      0
#define EVENT_CLIENTS   1
#define EVENT_USERS     2

////////////////////////////////////////////////////////////////////////////////////////
// class

class CReflector
{
public:
	CReflector();
	// destructor
	~CReflector();

	// operation
	bool Start(void);
	void Stop(void);
	// a stream with this id open on any module (a loop), or closed lately (its
	// transcoder answers may still come): no id for a new one (CProtocol::NewStreamId)
	bool IsStreamIdOpen(uint16_t streamid);
	bool IsStreamIdRecent(uint16_t streamid);
	bool IsStreamIdInUse(uint16_t streamid) { return IsStreamIdOpen(streamid) || IsStreamIdRecent(streamid); }
	void ReloadConfig(const std::string &configPath);

	// clients
	CClients *GetClients(void)                      { m_Clients.Lock(); return &m_Clients; }
	void      ReleaseClients(void)                  { m_Clients.Unlock(); }

	// peers
	CPeers   *GetPeers(void)                        { m_Peers.Lock(); return &m_Peers; }
	void      ReleasePeers(void)                    { m_Peers.Unlock(); }

	// stream opening & closing
	std::shared_ptr<CPacketStream> OpenStream(std::unique_ptr<CDvHeaderPacket> &, std::shared_ptr<CClient>);
	// MY as D-Star radios get it: with the source as its suffix, where it has none
	static CCallsign DStarMy(const CCallsign &my, EProtocol src);
	void EndStream(std::shared_ptr<CPacketStream>);
	void CloseStream(std::shared_ptr<CPacketStream>);

	// get
	const CCallsign &GetCallsign(void) const        { return m_Callsign; }
	nlohmann::json GetModuleMappings(char module);	// the bridges of a module, for the WebSocket
	nlohmann::json GetModuleDescriptions() const;	// running display names, keyed by module letter
	std::time_t GetStartedAt(void) const             { return m_StartedAt; }
	CUsers  *GetUsers(void)                         { m_Users.Lock(); return &m_Users; }
	void    ReleaseUsers(void)                      { m_Users.Unlock(); }

	// check
	bool IsValidModule(char c) const                { return m_Modules.npos!=m_Modules.find(c); }
	// [Modules] Protocols<M>: whether a protocol may use the module (link, send,
	// receive); a module without that line is open to every protocol
	bool IsModuleOpenTo(char module, EProtocol p) const;
	// a link request: the module exists and is open to the protocol (a refusal is logged)
	bool MayLinkModule(char module, EProtocol p) const;
	// whether a station whose stream was not opened goes into last heard: not on a
	// module closed to its protocol (a busy module still shows it); ' ' is the client's module
	bool ShowsHeard(char module, const std::shared_ptr<CClient> &client) const
	{
		if (!client)
			return true;
		return IsModuleOpenTo(module == ' ' ? client->GetReflectorModule() : module, client->GetProtocol());
	}
	char GetEchoModule(void) const                  { return m_EchoModule; }
	// the stream id of the (last) echo playback
	bool IsEchoStream(uint16_t sid) const           { return (0 != sid) && (sid == m_EchoStreamId); }

	// protocol access (for admin socket)
	CProtocols &GetProtocols(void)                  { return m_Protocols; }
	const std::string &GetModules(void) const       { return m_Modules; }
	const std::string &GetTCModules(void) const     { return m_TCmodules; }	// configured; with Modules = auto all of them
	// transcoded now: a configured module, with Modules = auto only while tcd is connected for it
	bool IsTranscoded(char module) const;
	std::string GetTranscodedModules(void) const;
	const std::string &GetConfigPath(void) const    { return m_ConfigPath; }
	// the external addresses as known now: IPv4External / IPv6External, else what the
	// services of IPCheckUrl tell, followed while urfd runs (IPCheckInterval); empty
	// without one. For G3 and the plugins, which tell clients where to reach us
	std::string GetExternalIPv4(void) const;
	std::string GetExternalIPv6(void) const;
	void SetConfigPath(const std::string &p)        { m_ConfigPath = p; }

	// notifications

	// [DHT] Enable as urfd started (a change needs a restart); false in a build without it
	bool IsDhtOn(void) const                        { return m_DhtOn; }
#ifndef NO_DHT
	void GetDHTConfig(const std::string &cs);
#endif

	// stream access
	std::shared_ptr<CPacketStream> GetStream(char);

protected:
#ifndef NO_DHT
	// Publish DHT
	void PutDHTConfig();
	void GetDHTMrefdConfig(const std::string &cs);
#endif

	// threads
	void RouterThread(const char);
	void MaintenanceThread(void);
	char GetStreamModule(std::shared_ptr<CPacketStream>);

	// module_mappings for the WebSocket
	void NotifyMappings(void);

	// echo module
	void EchoThread(void);
	char m_EchoModule;
	std::mutex m_EchoMutex;
	std::vector<std::unique_ptr<CPacket>> m_EchoBuffer;
	CDvHeaderPacket m_EchoHeader;
	bool m_EchoHasHeader;
	std::chrono::steady_clock::time_point m_EchoLastFrame;
	std::future<void> m_EchoFuture;
	std::atomic<uint16_t> m_EchoStreamId { 0 };

	// identity
	CCallsign   m_Callsign;
	std::time_t m_StartedAt = 0;
	nlohmann::json m_SentMappings;	// last module_mappings sent, MaintenanceThread only
	std::string m_Modules, m_TCmodules;
	std::string m_ConfigPath;

	// [Modules] Protocols<M>, the modules that are not open to every protocol
	void LoadModuleProtocols(void);
	mutable std::shared_mutex m_ModuleProtocolsMutex;
	std::map<char, std::set<EProtocol>> m_ModuleProtocols;

	// objects
	CUsers     m_Users;            // sorted list of lastheard stations
	CCallingHome m_CallingHome;    // XLX directory registration, if switched on
	CClients   m_Clients;          // list of linked repeaters/nodes/peers's modules
	CPeers     m_Peers;            // list of linked peers
	CProtocols m_Protocols;        // list of supported protocol handlers

	// queues
	std::unordered_map<char, std::shared_ptr<CPacketStream>> m_Stream;

	// threads
	std::atomic<bool> keep_running;
	std::unordered_map<char, std::future<void>> m_RouterFuture;
	std::future<void> m_MaintenanceFuture;

	// the external addresses and the thread that follows them
	mutable std::mutex m_ExternalMutex;
	std::string m_ExternalIPv4, m_ExternalIPv6;
	std::condition_variable m_ExternalWake;
	std::future<void> m_ExternalFuture;
	void ExternalIpThread(void);
	std::mutex m_DhtMutex;	// PutDHTConfig: the maintenance thread and ExternalIpThread

	bool m_DhtOn = false;
#ifndef NO_DHT
	// Distributed Hash Table
	dht::DhtRunner node;
	dht::InfoHash refhash;
	dht::InfoHash m17hash;	// our M17-XXX designator, for mrefd interlinks
#endif

	// the ids of the streams closed lately, with when (IsStreamIdRecent): for as long
	// as tcd's report can still come for one (Users, 10 s)
	std::mutex m_RecentIdsMutex;
	std::unordered_map<uint16_t, std::chrono::steady_clock::time_point> m_RecentIds;
	size_t m_RecentIdsPruneAt = 256;
};
