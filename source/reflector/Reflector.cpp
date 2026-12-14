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
#include <cstdlib>
#include <ctime>

#include "Global.h"
#include "Utils.h"
#include "ExternalIp.h"
#include "DMRMMDVMProtocol.h"
#include "MMDVMClientProtocol.h"
#include "BMConfigManager.h"
#include "OpenBridgeProtocol.h"
#include "SvxReflectorProtocol.h"
#include "SvxProtocol.h"
#include "DCSClientProtocol.h"
#include "DExtraClientProtocol.h"
#include "DPlusClientProtocol.h"
#include "YSFClientProtocol.h"
#include "NXDNProtocol.h"
#include "Notifier.h"
#include "Plugins.h"
#include "ProtocolNames.h"
#include "ThreadName.h"
#include <cctype>

CReflector::CReflector()
{
	m_StartedAt = std::time(nullptr);
	m_EchoModule = ' ';
	m_EchoHasHeader = false;
}

CReflector::~CReflector()
{
	keep_running = false;
	if ( m_MaintenanceFuture.valid() )
	{
		m_MaintenanceFuture.get();
	}
	if ( m_EchoFuture.valid() )
	{
		m_EchoFuture.get();
	}

	for (auto it=m_Modules.cbegin(); it!=m_Modules.cend(); it++)
	{
		if (m_RouterFuture[*it].valid())
			m_RouterFuture[*it].get();
	}
	m_RouterFuture.clear();
	m_Stream.clear();
}


////////////////////////////////////////////////////////////////////////////////////////
// operation

nlohmann::json CReflector::GetModuleDescriptions() const
{
	const auto data = g_Configure.GetDataCopy();
	auto descriptions = nlohmann::json::object();
	for (const char m : m_Modules)
		descriptions[std::string(1, m)] = data.value(g_Keys.modules.descriptor[m - 'A'], std::string("Module ") + m);
	return descriptions;
}

bool CReflector::Start(void)
{
	// get config stuff
	const auto cs(g_Configure.GetString(g_Keys.names.callsign));
	m_Callsign.SetCallsign(cs, false);
	m_Modules.assign(g_Configure.GetString(g_Keys.modules.modules));
	LoadModuleProtocols();
	const auto port = g_Configure.GetUnsigned(g_Keys.tc.port);
	// the external addresses, before the protocols (G3, plugins) ask for them
	m_ExternalIPv4 = g_Configure.GetString(g_Keys.ip.ipv4address);
	m_ExternalIPv6 = g_Configure.GetString(g_Keys.ip.ipv6address);

#ifndef NO_DHT
	// start the dht instance, unless [DHT] Enable = false
	m_DhtOn = g_Configure.GetBoolean(g_Keys.dht.enable);
	if (m_DhtOn)	// off: Main.cpp says so
	{
		refhash = dht::InfoHash::get(cs);
		{
			dht::DhtRunner::Config config;
			config.dht_config.node_config.network = 59973;
			config.dht_config.id = dht::crypto::generateIdentity(cs);
			config.threaded = true;
			// on IPv6 the external address when it is fixed: the DHT socket is
			// OpenDHT's own, the answers from the called address (CUdpSocket) do
			// not reach it, and on :: its packets would leave from the kernel's
			// pick, often a SLAAC or privacy address the other nodes then keep
			const bool v6fixed = g_Configure.GetBoolean(g_Keys.ip.ipv6fixed) && !g_Configure.GetString(g_Keys.ip.ipv6bind).empty()
				&& !g_Configure.GetString(g_Keys.ip.ipv6address).empty();
			const std::string bind6 = v6fixed ? g_Configure.GetString(g_Keys.ip.ipv6address) : std::string("::");
			node.run("0.0.0.0", bind6.c_str(), "17171", config);
			if (v6fixed)
				std::cout << "DHT on IPv6 at [" << bind6 << "]:17171" << std::endl;
		}
		node.bootstrap(g_Configure.GetString(g_Keys.names.bootstrap), "17171");
	}
#endif

	// let's go!
	keep_running = true;

	// init transcoder comms
	if (port)
	{
		// a slot and (below) a codec stream for every module, so [Transcoder] Modules
		// can change with a reload; the filter takes the modules configured now
		g_TCServer.SetPassword(g_Configure.GetString(g_Keys.tc.password));
		g_TCServer.SetAcceptFilter([](char m) { return std::string::npos != g_Configure.GetString(g_Keys.tc.modules).find(m); });
		if (g_TCServer.Open(g_Configure.GetString(g_Keys.tc.bind), m_Modules, port))
			return true;
	}

	// init gate keeper. It can only return true!
	g_GateKeeper.Init();

	// init dmrid directory. No need to check the return value.
	g_LDid.LookupInit("urfd-dmrid");

	// init dmrid directory. No need to check the return value.
	g_LNid.LookupInit("urfd-nxdnid");

	// init wiresx node directory. Likewise with the return vale.
	g_LYtr.LookupInit("urfd-ysfnodes");

	// the logins from a database, before the protocols that look them up
	{
		SCredConfig cc;
		cc.backend = g_Configure.GetString(g_Keys.cred.backend);
		cc.path = g_Configure.GetString(g_Keys.cred.path);
		cc.host = g_Configure.GetString(g_Keys.cred.host);
		cc.port = g_Configure.GetUnsigned(g_Keys.cred.port);
		cc.database = g_Configure.GetString(g_Keys.cred.database);
		cc.user = g_Configure.GetString(g_Keys.cred.user);
		cc.password = g_Configure.GetString(g_Keys.cred.password);
		cc.table = g_Configure.GetString(g_Keys.cred.table);
		cc.timeout = g_Configure.GetUnsigned(g_Keys.cred.timeout);
		cc.cachettl = g_Configure.GetUnsigned(g_Keys.cred.cachettl);
		cc.negativettl = g_Configure.GetUnsigned(g_Keys.cred.negativettl);
		cc.cachesize = g_Configure.GetUnsigned(g_Keys.cred.cachesize);
		if (! g_Credentials.Open(cc))
			return true;
	}

	// echo module
	if (g_Configure.Contains(g_Keys.echo.module)
		&& (!g_Configure.Contains(g_Keys.echo.enable) || g_Configure.GetBoolean(g_Keys.echo.enable)))
	{
		m_EchoModule = g_Configure.GetString(g_Keys.echo.module)[0];
		std::cout << "Echo module: " << m_EchoModule << std::endl;
	}

	// the modules' streams before the protocols, whose threads look them up (an id
	// open, CProtocol::NewStreamId): m_Stream does not change after this
	for (auto c : m_Modules)
	{
		auto stream = std::make_shared<CPacketStream>(c);
		if (stream)
		{
			// every module gets a codec stream when there is a transcoder: whether a
			// stream uses it is decided when it opens (IsTranscoded), so a reload can
			// change [Transcoder] Modules
			if (port)
			{
				if (stream->InitCodecStream())
					return true;
			}
			m_Stream[c] = stream;
		}
		else
		{
			std::cerr << "Could not make a CPacketStream for module '" << c << "'" << std::endl;
			return true;
		}
	}

	// create protocols
	if (! m_Protocols.Init())
	{
		m_Protocols.Close();
		return true;
	}

	// start one thread per reflector module
	for (auto c : m_Modules)
	{
		try
		{
			m_RouterFuture[c] = std::async(std::launch::async, &CReflector::RouterThread, this, c);
		}
		catch(const std::exception& e)
		{
			std::cerr << "Cannot start module '" << c << "' thread: " << e.what() << '\n';
			keep_running = false;
			return true;
		}
	}

	// start the reporting thread
	try
	{
		m_MaintenanceFuture = std::async(std::launch::async, &CReflector::MaintenanceThread, this);
	}
	catch(const std::exception& e)
	{
		std::cerr << "Cannot start the dashboard data report thread: " << e.what() << '\n';
	}

	// register in the XLX directory, if switched on
	m_CallingHome.Start();

	// follow the external addresses; a reload takes them from here
	CConfigure::KnownExternalIp = [this](bool v6) { return v6 ? GetExternalIPv6() : GetExternalIPv4(); };
	if (g_Configure.GetUnsigned(g_Keys.ip.checkinterval))
		m_ExternalFuture = std::async(std::launch::async, &CReflector::ExternalIpThread, this);

	// start echo thread
	if (m_EchoModule != ' ')
	{
		try
		{
			m_EchoFuture = std::async(std::launch::async, &CReflector::EchoThread, this);
		}
		catch(const std::exception& e)
		{
			std::cerr << "Cannot start echo thread: " << e.what() << '\n';
		}
	}

	// start admin socket
	if (!g_AdminSocket.Start())
	{
		std::cerr << "Admin socket failed to start" << std::endl;
		// non-fatal, continue without admin interface
	}

	// WebSocket for the dashboard; non-fatal as well
	CNotifierManager::Instance().Start();

#ifndef NO_DHT
	PutDHTConfig();
#endif

	return false;
}

bool CReflector::IsTranscoded(char module) const
{
	if (!g_Configure.GetUnsigned(g_Keys.tc.port) || std::string::npos == g_Configure.GetString(g_Keys.tc.modules).find(module))
		return false;
	return !g_Configure.GetBoolean(g_Keys.tc.automatic) || g_TCServer.GetFD(module) >= 0;
}

std::string CReflector::GetTranscodedModules(void) const
{
	std::string mods;
	for (char m : g_Configure.GetString(g_Keys.tc.modules))
		if (IsTranscoded(m))
			mods += m;
	return mods;
}

void CReflector::ReloadConfig(const std::string &configPath)
{
    std::lock_guard<std::mutex> configLock(BMConfigMutex());

	std::cout << "Reloading configuration from " << configPath << std::endl;

	// Save current config in case reload fails
	const auto savedConfig = g_Configure.GetDataCopy();

	try
	{
		// Re-read the configuration file into a new object, so the threads reading
		// g_Configure never see it half read (ReadData clears it and looks up the
		// public addresses first), then hand it over at once
		CConfigure fresh;
		if (fresh.ReadData(configPath))
		{
			std::cerr << "Config reload: ReadData returned error, keeping the previous configuration" << std::endl;
			return;
		}
		
        
        const auto &candidate = fresh.GetData();
        if (BMListenerAutolinkRequiresRestart(candidate, savedConfig))
        {
            std::cerr << "Config reload refused: listener autolink changes require a full restart" << std::endl;
            return;
        }
        if (BMRequiresRestart(candidate, savedConfig))
        {
            std::cerr
                << "Config reload refused: unsupported "
                << "DMR client configuration changes"
                << std::endl;
            return;
        }

        std::vector<unsigned> removedClients;

        for (const auto &mmdvm : m_Protocols.MmdvmClients())
        {
            const unsigned n = mmdvm->GetInstance();
            const auto ck = MmdvmClientKeys(n);
            const auto key = MmdvmClientNameKey(n);

            if (n > 1 &&
                savedConfig.contains(key) &&
                !fresh.Contains(key) &&
                !fresh.Contains(ck.enable))
            {
                if (!mmdvm->GetTGMap().GetAllMappings().empty())
                {
                    std::cerr << mmdvm->GetName()
                              << ": deletion refused; mappings remain"
                              << std::endl;
                    return;
                }

                if (mmdvm->GetNetwork() == "brandmeister.network")
                {
                    std::vector<BMTalkgroup> subscriptions;

                    if (!mmdvm->GetBmApi().IsConfigured() ||
                        !mmdvm->GetBmApi().GetStaticTGs(subscriptions) ||
                        !subscriptions.empty())
                    {
                        std::cerr << mmdvm->GetName()
                                  << ": deletion refused; "
                                  << "subscriptions not verified empty"
                                  << std::endl;
                        return;
                    }
                }
                else if (mmdvm->GetNetwork() != "amcomm.network")
                {
                    std::cerr << "Unsupported network for live deletion"
                              << std::endl;
                    return;
                }

                removedClients.push_back(n);
                continue;
            }

            const auto name = fresh.Contains(key)
                ? fresh.GetString(key)
                : MmdvmClientDefaultName(n);

            if (name != mmdvm->GetName() ||
                !fresh.GetData().value(ck.enable, false))
            {
                std::cerr << mmdvm->GetName()
                          << ": unsupported lifecycle change"
                          << std::endl;
                return;
            }
        }

        // Identify new enabled MMDVMClient instances.
        std::vector<unsigned> newClients;

        for (unsigned n = 2;
             n <= MMDVMCLI_MAX_INSTANCES; ++n)
        {
            const auto ck = MmdvmClientKeys(n);

            if (!fresh.Contains(ck.enable) ||
                !fresh.GetBoolean(ck.enable))
                continue;

            if (!m_Protocols.FindMmdvmClient(n))
                newClients.push_back(n);
        }

        // Limit live creation to one client per transaction.
        if (newClients.size() + removedClients.size() > 1)
        {
            std::cerr << "Config reload: add one client at a time"
                      << std::endl;
            return;
        }

        // Lifecycle changes must be applied separately from
        // unrelated configuration changes.
        if (!newClients.empty() || !removedClients.empty())
        {
            const unsigned instance = !newClients.empty()
                ? newClients.front() : removedClients.front();

            const auto prefix = MmdvmClientPrefix(instance);

            auto withoutSlot = [&](nlohmann::json data)
            {
                for (auto it = data.begin(); it != data.end();)
                {
                    if (it.key().compare(0, prefix.size(), prefix) == 0)
                        it = data.erase(it);
                    else
                        ++it;
                }
                return data;
            };

            if (withoutSlot(savedConfig) !=
                withoutSlot(fresh.GetData()))
            {
                std::cerr
                    << "Lifecycle reload refused: apply unrelated "
                    << "configuration changes separately"
                    << std::endl;
                return;
            }
        }

        g_Configure.SetData(fresh.GetData());

        // Apply isolated client lifecycle transactions.
        if (!newClients.empty() || !removedClients.empty())
        {
        if (!newClients.empty())
        {
            const unsigned instance = newClients.front();

            if (!m_Protocols.StartMmdvmClient(instance))
            {
                g_Configure.SetData(savedConfig);

                std::cerr
                    << "Config reload: client initialization failed; "
                    << "previous running configuration restored"
                    << std::endl;

                return;
            }

            std::cout << "Config reload: MMDVMClient instance "
                      << instance
                      << " started without reflector restart"
                      << std::endl;
        }

        // Retire only after the other reload operations succeed.
        if (!removedClients.empty())
        {
            const unsigned instance = removedClients.front();

            if (!m_Protocols.RetireMmdvmClient(instance))
                throw std::runtime_error(
                    "Runtime client retirement failed");

            std::cout << "Config reload: MMDVMClient instance "
                      << instance
                      << " retired without reflector restart"
                      << std::endl;
        }


            std::cout << "Lifecycle configuration applied successfully"
                      << std::endl;
            return;
        }



        LoadModuleProtocols();

		// Reload TG mappings (preserve dynamic entries)
		for (const auto &mmdvm : m_Protocols.MmdvmClients())
		{
			
            // Do not reload or reconnect a client being retired.
            if (std::find(removedClients.begin(),
                          removedClients.end(),
                          mmdvm->GetInstance()) != removedClients.end())
                continue;

// Reconnect only when this client's static mappings change.
            const auto prefix =
                MmdvmClientPrefix(mmdvm->GetInstance());

            const auto tgPrefix = prefix + "TG";

            const bool disabled =
                fresh.GetData().value(
                    prefix + "AdminDisabled", false);

            if (mmdvm->IsAdminDisabled() != disabled)
                mmdvm->SetAdminDisabled(disabled);



            auto extractMappings = [&](const nlohmann::json &data)
            {
                nlohmann::json mappings =
                    nlohmann::json::object();

                for (auto it = data.begin();
                     it != data.end(); ++it)
                {
                    if (it.key().compare(
                            0, tgPrefix.size(), tgPrefix) == 0)
                        mappings[it.key()] = it.value();
                }

                return mappings;
            };

            const auto before = extractMappings(savedConfig);
            const auto after = extractMappings(fresh.GetData());

            if (before != after)
            {
                mmdvm->GetTGMap().ReloadStaticFromConfig(
                    prefix, mmdvm->GetName());

                mmdvm->RequestReconnect();

                std::cout << mmdvm->GetName()
                          << ": mappings changed, reconnecting"
                          << std::endl;
            }
            else
            {
                std::cout << mmdvm->GetName()
                          << ": mappings unchanged, preserving connection"
                          << std::endl;
            }
		}
		if (auto *obp = m_Protocols.FindByType(EProtocol::openbridge))
			static_cast<COpenBridgeProtocol *>(obp)->GetTGMap().ReloadStaticFromConfig("obp", "OpenBridge");
		CDmrmmdvmProtocol::LoadDynamicTimeout(true);	// a hotspot's dynamic module: the new time from its next check

		auto *svxProto = m_Protocols.FindByType(EProtocol::svxreflector);
		if (svxProto)
		{
			auto *svx = static_cast<CSvxReflectorProtocol *>(svxProto);
			svx->ReloadStaticTGMap();
		}

		auto *svxsProto = m_Protocols.FindByType(EProtocol::svx);
		if (svxsProto)
		{
			auto *svxs = static_cast<CSvxProtocol *>(svxsProto);
			svxs->ReloadStaticTGMap();
		}

		// the plugins have read their sections again
		for (size_t i = 0; i < g_Plugins.Size(); i++)
			g_Plugins.Get(i).Reload(m_Protocols.FindByType(g_Plugins.GetId(i)));

		// Reload whitelist, blacklist, and interlink files
		g_GateKeeper.ReloadLists();

		// logins changed in the database count from now on; the [Credentials]
		// settings themselves only change with a restart
		g_Credentials.Flush();

		// Update transcoder modules string; a tcd connected for a module that is no
		// longer transcoded is dropped (the accept filter reads the new list)
		m_TCmodules.assign(g_Configure.GetString(g_Keys.tc.modules));
		if (g_Configure.GetUnsigned(g_Keys.tc.port))
			for (char m : m_Modules)
				if (std::string::npos == m_TCmodules.find(m) && g_TCServer.GetFD(m) >= 0)
				{
					std::cout << "Module " << m << " is no longer transcoded, closing its transcoder connection" << std::endl;
					g_TCServer.Close(m);
				}

		
        std::cout << "Configuration reloaded successfully" << std::endl;
	}
	catch (const std::exception &e)
	{
		std::cerr << "Config reload failed: " << e.what() << std::endl;
		std::cerr << "Restoring previous configuration" << std::endl;
		g_Configure.SetData(savedConfig);
	}
}

void CReflector::Stop(void)
{
	// stop admin socket and WebSocket
	g_AdminSocket.Stop();
	CNotifierManager::Instance().Stop();

	// stop & delete all threads
	keep_running = false;

	// end the codec threads before their transcoder sockets close: they poll
	// g_TCServer, and global objects go in reverse order, g_TCServer before
	// g_Reflector, whose streams would end them only then (heap corruption,
	// "malloc_consolidate(): unaligned fastbin chunk" at every stop)
	for (auto &stream : m_Stream)
		stream.second->StopCodecStream();

	// stop transcoder comms
	// if it was never opened, then there is nothing to close;
	g_TCServer.Close();

	// stop & delete report threads
	if ( m_MaintenanceFuture.valid() )
	{
		m_MaintenanceFuture.get();
	}

	{
		std::lock_guard<std::mutex> lock(m_ExternalMutex);	// a wakeup between its check and its wait is not lost
	}
	m_ExternalWake.notify_all();
	if (m_ExternalFuture.valid())
		m_ExternalFuture.get();
	m_CallingHome.Stop();

	// stop echo thread
	if ( m_EchoFuture.valid() )
	{
		m_EchoFuture.get();
	}

	// stop & delete all router threads; they wait for packets, so wake them
	for (auto &stream : m_Stream)
		stream.second->Shutdown();
	for (auto c : m_Modules)
	{
		if (m_RouterFuture[c].valid())
			m_RouterFuture[c].get();
	}

	// close protocols
	m_Protocols.Close();
	g_Credentials.Close();

	// close gatekeeper
	g_GateKeeper.Close();

	// close databases
	g_LDid.LookupClose();
	g_LNid.LookupClose();
	g_LYtr.LookupClose();

#ifndef NO_DHT
	// kill the DHT
	if (m_DhtOn)
	{
		node.cancelPut(refhash, toUType(EUrfdValueID::Config));
		node.cancelPut(refhash, toUType(EUrfdValueID::Peers));
		node.cancelPut(refhash, toUType(EUrfdValueID::Clients));
		node.cancelPut(refhash, toUType(EUrfdValueID::Users));
		if (g_Configure.Contains(g_Keys.m17.callsign))
			node.cancelPut(m17hash, toUType(EMrefdValueID::Config));
		node.shutdown({}, true);
		node.join();
	}
#endif
}

////////////////////////////////////////////////////////////////////////////////////////
// stream opening & closing

// the D-Star suffix of MY for a stream from this protocol, nullptr for none:
// D-Star sources keep their own, a plugin's is its type ("HYT")
static const char *SourceSuffix(EProtocol p)
{
	switch (p)
	{
	case EProtocol::dmrplus: case EProtocol::dmrmmdvm: case EProtocol::mmdvmclient: case EProtocol::openbridge:
		return "DMR";
	case EProtocol::ysf: case EProtocol::ysfclient:
		return "YSF";
	case EProtocol::nxdn:
		return "NXDN";
	case EProtocol::p25:
		return "P25";
	case EProtocol::m17:
		return "M17";
	case EProtocol::usrp:
		return "USRP";
	case EProtocol::svx: case EProtocol::svxreflector:
		return "SVX";
	default:
		if (const CPlugin *plugin = g_Plugins.Find(p))
			return plugin->GetType();
		return nullptr;
	}
}

// the protocols that send to D-Star radios
static bool IsDStarProtocol(EProtocol p)
{
	switch (p)
	{
	case EProtocol::dextra: case EProtocol::dplus: case EProtocol::dcs: case EProtocol::g3:
	case EProtocol::dextraclient: case EProtocol::dplusclient: case EProtocol::dcsclient:
		return true;
	default:
		return false;
	}
}

CCallsign CReflector::DStarMy(const CCallsign &my, EProtocol src)
{
	CCallsign cs(my);
	if (!cs.HasSuffix())
	{
		if (const char *suffix = SourceSuffix(src))
			cs.SetSuffix(suffix);
	}
	return cs;
}

// clients MUST have bee locked by the caller so we can freely access it within the function
std::shared_ptr<CPacketStream> CReflector::OpenStream(std::unique_ptr<CDvHeaderPacket> &DvHeader, std::shared_ptr<CClient>client)
{
	// check sid is not zero; logged once a minute: a client caught in a loop sent
	// a hundred such packets a second (the clients are locked, one caller at a time)
	if ( 0U == DvHeader->GetStreamId() )
	{
		static unsigned zeroSids = 0;
		static CTimer zeroSidTimer;
		if (0U == zeroSids++ || zeroSidTimer.time() >= 60)
		{
			std::cerr << "StreamId for client " << client->GetCallsign() << " is zero!";
			if (zeroSids > 1)
				std::cerr << " (" << zeroSids << " such headers since the last such line)";
			std::cerr << std::endl;
			zeroSids = 0;
			zeroSidTimer.start();
		}
		return nullptr;
	}

	// check if client is valid candidate
	if ( ! m_Clients.IsClient(client) || client->IsAMaster() )
	{
		return nullptr;
	}

	// a rejected stream is logged once: DCS repeats the header in every packet, and
	// the callers retry with them (the clients are locked, one caller at a time)
	static uint16_t lastRejectedId = 0;
	const auto logReject = [&DvHeader]()
	{
		if (DvHeader->GetStreamId() == lastRejectedId)
			return false;
		lastRejectedId = DvHeader->GetStreamId();
		return true;
	};

	// check if no stream with same streamid already open
	// to prevent loops
	if ( IsStreamIdOpen(DvHeader->GetStreamId()) )
	{
		if (logReject())
			std::cerr << "Detected stream loop on module " << DvHeader->GetRpt2Module() << " for client " << client->GetCallsign() << " with sid " << DvHeader->GetStreamId() << std::endl;
		return nullptr;
	}

	// a module closed to the client's protocol ([Modules] Protocols<M>) takes nothing
	// from it; the module as it will be used, a blank RPT2 module is the client's
	{
		const char target = (DvHeader->GetRpt2Module() == ' ') ? client->GetReflectorModule() : DvHeader->GetRpt2Module();
		if (!IsModuleOpenTo(target, client->GetProtocol()))
		{
			if (logReject())
				std::cout << "Module " << target << " is closed to " << g_GateKeeper.ProtocolName(client->GetProtocol()) << ", rejecting stream from " << client->GetCallsign() << std::endl;
			return nullptr;
		}
	}

	// check if module needs a transcoder and if it's connected; with Modules = auto
	// a module without tcd is just not transcoded
	char module = DvHeader->GetRpt2Module();
	auto tcmods = g_Configure.GetString(g_Keys.tc.modules);
	if (!g_Configure.GetBoolean(g_Keys.tc.automatic) && tcmods.find(module) != std::string::npos && g_TCServer.GetFD(module) < 0)
	{
		if (logReject())
			std::cout << "Module " << module << " waiting for transcoder, rejecting stream from " << client->GetCallsign() << std::endl;
		return nullptr;
	}

	// set the packet module from the header's target module (set by protocol handler)
	char packetMod = DvHeader->GetRpt2Module();
	if (packetMod == ' ') packetMod = client->GetReflectorModule();
	DvHeader->SetPacketModule(packetMod);
	// get the module's queue
	module = DvHeader->GetPacketModule();
	auto stream = GetStream(module);
	if ( stream == nullptr )
	{
		std::cerr << "Can't find module '" << module << "' for Client " << client->GetCallsign() << std::endl;
		return nullptr;
	}

	// is it available ?
	if ( stream->OpenPacketStream(*DvHeader, client) )
	{
		// stream open, mark client as master
		// so that it can't be deleted
		client->SetMasterOfModule(module);

		// update last heard time
		client->Heard();

		// report
		std::cout << std::showbase << std::hex;
		std::cout << "Opening stream on module " << module << " for client " << client->GetCallsign() << " with sid " << ntohs(DvHeader->GetStreamId()) << " by user " << DvHeader->GetMyCallsign() << std::endl;
		std::cout << std::noshowbase << std::dec;

		// and push header packet
		const uint16_t streamid = DvHeader->GetStreamId();
		stream->Push(std::move(DvHeader));

		// WebSocket clients see the station on the module; via_peer like Hearing():
		// the peer for a stream from an interlinked reflector, else this one
		CCallsign moduleCs;
		moduleCs.SetCSModule(module);
		GetUsers()->StationStarted(stream->GetUserCallsign(), client->GetCallsign(), moduleCs, client->IsPeer() ? client->GetCallsign() : m_Callsign, client->GetProtocolName(), streamid);
		ReleaseUsers();
		return stream;
	}
	// busy: the caller must not keep another one's stream (it would close it too)
	return nullptr;
}

// the end of a stream: what the transcoder still has, and a last packet for a
// stream that ended without one (timeout), so the listeners get their
// protocol's end of transmission; returns once the router has sent it out
void CReflector::EndStream(std::shared_ptr<CPacketStream> stream)
{
	if ( stream != nullptr && stream->IsOpen() )
	{
		// Wait for transcoder pipeline to finish (input queue + pending responses)
		// Without this, the end-of-TX frame gets lost because ClosePacketStream
		// sets m_IsOpen=false and CodecStream discards pending transcoder responses
		{
			int waitMs = 0;
			while ((!stream->IsEmpty() || !stream->IsCodecPipelineEmpty()) && waitMs < 1000)
			{
				std::this_thread::sleep_for(std::chrono::milliseconds(10));
				waitMs += 10;
			}
		}

		if ( !stream->IsLastPushed() )
			stream->PushEndPacket();

		// and the router has sent it out (it reads the stream's owner while it does)
		for (int waitMs = 0; !stream->IsEnded() && waitMs < 200; waitMs += 10)
			std::this_thread::sleep_for(std::chrono::milliseconds(10));
	}
}

// how long a closed stream's id is not given to a new one: longer than tcd's report
// is waited for (Users, 10 s)
static constexpr auto RECENT_STREAM_ID = std::chrono::seconds(12);

void CReflector::CloseStream(std::shared_ptr<CPacketStream> stream)
{
	if ( stream != nullptr )
	{
		if (stream->IsOpen())
		{
			// its id is not given to a new transmission for a while (CProtocol::NewStreamId);
			// the old ones go once the table doubled since the last time
			const auto now = std::chrono::steady_clock::now();
			std::lock_guard<std::mutex> lock(m_RecentIdsMutex);
			if (m_RecentIds.size() >= m_RecentIdsPruneAt)
			{
				for (auto it = m_RecentIds.begin(); it != m_RecentIds.end(); )
					it = (now - it->second > RECENT_STREAM_ID) ? m_RecentIds.erase(it) : std::next(it);
				m_RecentIdsPruneAt = std::max<size_t>(256, 2 * m_RecentIds.size());
			}
			m_RecentIds[stream->GetStreamId()] = now;
		}
		// the stream's last packet, before the waits below: the length of the transmission
		const auto last_packet = std::chrono::steady_clock::now() - std::chrono::duration_cast<std::chrono::steady_clock::duration>(std::chrono::duration<double>(stream->GetIdleSeconds()));
		EndStream(stream);

		// Wait for output queue to fully drain (router distributes to protocols)
		while (!stream->IsEmpty())
		{
			std::this_thread::sleep_for(std::chrono::milliseconds(10));
		}

		GetClients();	// lock clients

		// get and check the master
		std::shared_ptr<CClient>client = stream->GetOwnerClient();
		if ( client != nullptr )
		{
			// client no longer a master
			client->NotAMaster();

			std::cout << "Closing stream of module " << GetStreamModule(stream) << std::endl;
		}

		// also without an owner, or the module stays on air in the dashboards
		GetUsers()->StationStopped(GetStreamModule(stream), stream->GetLostFrames(), last_packet);
		ReleaseUsers();

		// release clients
		ReleaseClients();

		// and stop the queue
		stream->ClosePacketStream();
	}
}

////////////////////////////////////////////////////////////////////////////////////////
// [Modules] Protocols<M>: modules open to some protocols only

void CReflector::LoadModuleProtocols(void)
{
	std::map<char, std::set<EProtocol>> access;
	for (char m : m_Modules)
	{
		const std::string key = ModuleProtocolsKey(m);
		if (!g_Configure.Contains(key))
			continue;
		std::set<EProtocol> open;
		std::string shown;
		for (const auto &n : SplitProtocolList(g_Configure.GetString(key)))
		{
			const auto it = ProtocolNames().find(n);
			if (it == ProtocolNames().end())
				continue;	// ReadData has said so
			open.insert(it->second);
			shown += (shown.empty() ? "" : ", ") + n;
		}
		access[m] = open;
		std::cout << "Module " << m << " is open to " << (shown.empty() ? std::string("no protocol") : shown) << " only" << std::endl;
	}
	std::unique_lock<std::shared_mutex> lock(m_ModuleProtocolsMutex);
	m_ModuleProtocols.swap(access);
}

bool CReflector::IsModuleOpenTo(char module, EProtocol p) const
{
	std::shared_lock<std::shared_mutex> lock(m_ModuleProtocolsMutex);
	const auto it = m_ModuleProtocols.find(module);
	return it == m_ModuleProtocols.end() || it->second.count(p) > 0;
}

bool CReflector::MayLinkModule(char module, EProtocol p) const
{
	if (!IsValidModule(module))
		return false;
	if (IsModuleOpenTo(module, p))
		return true;
	std::cout << "Module " << module << " is closed to " << g_GateKeeper.ProtocolName(p) << ", link refused" << std::endl;
	return false;
}

////////////////////////////////////////////////////////////////////////////////////////
// router threads


// The codec a stream from this protocol carries, none where it is not known
// (interlinks carry every codec, plugins their own): a YSF header or frame says
// VW (IMBE, as P25), else YSF is DN (AMBE+2); M17 says 1600 or 3200.
static ECodecType SourceCodec(EProtocol p, ECodecType packetCodec)
{
	switch (p)
	{
	case EProtocol::dextra: case EProtocol::dplus: case EProtocol::dcs: case EProtocol::g3:
	case EProtocol::dextraclient: case EProtocol::dplusclient: case EProtocol::dcsclient:
		return ECodecType::dstar;
	case EProtocol::dmrplus: case EProtocol::dmrmmdvm: case EProtocol::mmdvmclient: case EProtocol::openbridge: case EProtocol::nxdn: case EProtocol::ysfclient:
		return ECodecType::dmr;
	case EProtocol::ysf:
		return ECodecType::p25 == packetCodec ? ECodecType::p25 : ECodecType::dmr;
	case EProtocol::p25:
		return ECodecType::p25;
	case EProtocol::m17:
		return ECodecType::c2_1600 == packetCodec ? ECodecType::c2_1600 : ECodecType::c2_3200;
	case EProtocol::usrp:
		return ECodecType::usrp;
	case EProtocol::svx: case EProtocol::svxreflector:
		return ECodecType::svx;
	default:
		return ECodecType::none;
	}
}

// whether a protocol can send a stream of this codec as it came (no transcoder)
static bool CarriesCodec(EProtocol p, ECodecType c)
{
	switch (p)
	{
	case EProtocol::dextra: case EProtocol::dplus: case EProtocol::dcs: case EProtocol::g3:
	case EProtocol::dextraclient: case EProtocol::dplusclient: case EProtocol::dcsclient:
		return ECodecType::dstar == c;
	case EProtocol::dmrplus: case EProtocol::dmrmmdvm: case EProtocol::mmdvmclient: case EProtocol::openbridge: case EProtocol::nxdn: case EProtocol::ysfclient:
		return ECodecType::dmr == c;
	case EProtocol::ysf:
		return ECodecType::dmr == c || ECodecType::p25 == c;	// DN, and VW (since 4.31.0)
	case EProtocol::p25:
		return ECodecType::p25 == c;
	case EProtocol::m17:
		return ECodecType::c2_1600 == c || ECodecType::c2_3200 == c;
	case EProtocol::usrp: case EProtocol::svx: case EProtocol::svxreflector:
		return ECodecType::usrp == c || ECodecType::svx == c;	// PCM both
	default:
		return true;	// interlinks and plugins take every stream
	}
}

void CReflector::RouterThread(const char ThisModule)
{
	SetThreadName(std::string("urfd-router-") + char(std::tolower((unsigned char)ThisModule)));
	auto pitem = m_Stream.find(ThisModule);
	if (m_Stream.end() == pitem)
	{
		std::cerr << "Module '" << ThisModule << " CPacketStream doesn't exist! aborting RouterThread()" << std::endl;
		return;
	}
	const auto streamIn = pitem->second;
	while (keep_running)
	{
		// wait until something shows up, nullptr when shutting down
		auto packet = streamIn->PopWait();
		if (!packet)
			break;
		// the echo playback is not recorded again
		const bool echoPlayback = streamIn->IsEchoPlayback();

		packet->SetPacketModule(ThisModule);

		// Refresh dynamic TG timers on all protocols when a new transmission starts
		if (packet->IsDvHeader())
		{
			m_Protocols.Lock();
			for (const auto &cli : m_Protocols.MmdvmClients())
				cli->GetTGMap().RefreshActivityByModule(ThisModule);
			// the admin's dynamic TGs of the MMDVM server as well
			if (auto *mmdvmProto = m_Protocols.FindByType(EProtocol::dmrmmdvm))
				static_cast<CDmrmmdvmProtocol *>(mmdvmProto)->GetTGMap().RefreshActivityByModule(ThisModule);
			m_Protocols.Unlock();
			auto *svxProto = m_Protocols.FindByType(EProtocol::svxreflector);
			if (svxProto)
				static_cast<CSvxReflectorProtocol *>(svxProto)->RefreshActivityByModule(ThisModule);
			auto *svxsProto = m_Protocols.FindByType(EProtocol::svx);
			if (svxsProto)
				static_cast<CSvxProtocol *>(svxsProto)->RefreshActivityByModule(ThisModule);
		}

		// get source protocol type from stream owner, and the instance that made
		// the client where several of one protocol run (MMDVMClient)
		EProtocol srcProto = EProtocol::none;
		auto ownerClient = streamIn->GetOwnerClient();
		const CProtocol *srcInstance = nullptr;
		if (ownerClient)
		{
			srcProto = ownerClient->GetProtocol();
			srcInstance = ownerClient->GetOwnerProtocol();
		}

		const ECodecType srcCodec = SourceCodec(srcProto, packet->GetCodecIn());

		// iterate on all protocols
		m_Protocols.Lock();
		for ( auto it=m_Protocols.begin(); it!=m_Protocols.end(); it++ )
		{
			// bidirectional block: skip if target blocks source or vice versa
			EProtocol dstProto = (*it)->GetProtocolType();
			if ((*it)->IsSourceBlocked(srcProto))
			{
				if (packet->IsDvHeader() && srcProto != dstProto)
					std::cout << "Router: " << g_GateKeeper.ProtocolName(srcProto) << " -> " << g_GateKeeper.ProtocolName(dstProto) << " blocked on module " << ThisModule << std::endl;
				continue;
			}
			if (ownerClient && (*it)->IsSourceClientBlocked(*ownerClient))
			{
				// only worth a line when the other MMDVMClient connection (or OpenBridge) serves the module
				const bool serves = (dstProto != EProtocol::mmdvmclient && dstProto != EProtocol::openbridge) || static_cast<CMMDVMClientProtocol *>((*it).get())->GetTGMap().IsModuleInUse(ThisModule);
				if (packet->IsDvHeader() && (*it).get() != srcInstance && serves)
				{
					const std::string dstName = (dstProto == EProtocol::mmdvmclient) ? static_cast<CMMDVMClientProtocol *>((*it).get())->GetName() : g_GateKeeper.ProtocolName(dstProto);
					const auto *srcCli = dynamic_cast<const CMMDVMClientProtocol *>(srcInstance);
					std::cout << "Router: " << (srcCli ? srcCli->GetName() : g_GateKeeper.ProtocolName(srcProto)) << " -> " << dstName << " blocked on module " << ThisModule << std::endl;
				}
				continue;
			}
			// the other way round: the source blocks the destination, by type or,
			// for one MMDVMClient connection, by its name
			bool reverseBlocked = false;
			const unsigned dstConn = (*it)->GetMmdvmConnection();
			auto blocksDst = [&](const CProtocol *p) { return p->IsSourceBlocked(dstProto) || (dstConn && p->IsMmdvmConnectionBlocked(dstConn)); };
			if (srcInstance)
				reverseBlocked = blocksDst(srcInstance);	// only the instance the call came from
			else
			{
				for (auto sit=m_Protocols.begin(); sit!=m_Protocols.end(); sit++)
				{
					if ((*sit)->GetProtocolType() == srcProto && blocksDst((*sit).get()))
					{ reverseBlocked = true; break; }
				}
			}
			if (reverseBlocked)
			{
				if (packet->IsDvHeader())
					std::cout << "Router: " << g_GateKeeper.ProtocolName(srcProto) << " -> " << g_GateKeeper.ProtocolName(dstProto) << " blocked on module " << ThisModule << std::endl;
				continue;
			}
			// a module closed to the protocol ([Modules] Protocols<M>) sends it nothing
			if (!IsModuleOpenTo(ThisModule, dstProto))
				continue;
			// without the transcoder a module carries only the source's codec: a
			// protocol of another one would send empty frames (zeros, which decode
			// as noise), so it gets no stream
			if (!streamIn->IsTranscoding() && packet->IsLocalOrigin() && ECodecType::none != srcCodec && !CarriesCodec(dstProto, srcCodec))
				continue;

			auto copy = packet->Copy();

			// if packet is header, update RPT2 according to protocol
			if ( copy->IsDvHeader() )
			{
				// make the protocol-patched reflector callsign
				CCallsign csRPT = (*it)->GetReflectorCallsign();
				csRPT.SetCSModule(ThisModule);
				// and put it in the copy
				auto *header = dynamic_cast<CDvHeaderPacket *>(copy.get());
				header->SetRpt2Callsign(csRPT);
				// D-Star radios show the source next to the callsign ("N0CALL / DMR"),
				// the other protocols and the dashboard keep the callsign alone
				if (IsDStarProtocol(dstProto))
					header->SetMyCallsign(DStarMy(header->GetMyCallsign(), srcProto));
			}

			(*it)->Push(std::move(copy));
		}
		m_Protocols.Unlock();

		// the last packet is out: the stream can close (CProtocol::CheckStreamsTimeout)
		if (packet->IsDvFrame() && packet->IsLastPacket())
			streamIn->SetLastRouted(packet->GetStreamId());

		// echo: buffer packets for echo module (skip echo playback packets)
		if (ThisModule == m_EchoModule && !echoPlayback)
		{
			std::lock_guard<std::mutex> lock(m_EchoMutex);
			if (packet->IsDvHeader())
			{
				m_EchoBuffer.clear();
				m_EchoHeader = *dynamic_cast<CDvHeaderPacket *>(packet.get());
				m_EchoHasHeader = true;
			}
			if (packet->IsDvFrame())
			{
				m_EchoBuffer.push_back(packet->Copy());
				m_EchoLastFrame = std::chrono::steady_clock::now();
			}
		}
	}
}

// Maintenance thread: the bridges for the WebSocket clients, the transcoded
// modules for the DHT, and keeps the transcoder TCP port(s) connected
#define MAINTENANCE_PERIOD 10

void CReflector::MaintenanceThread()
{
	SetThreadName("urfd-maint");
	auto tcport = g_Configure.GetUnsigned(g_Keys.tc.port);

	while (keep_running)
	{
		// bridges for the WebSocket clients, when they changed
		NotifyMappings();

        // Reclaim retired protocols after references are released.
        m_Protocols.ReclaimRetiredProtocols();

#ifndef NO_DHT
		// the transcoded modules follow tcd (Modules = auto) and reloads: tell the DHT when they change
		if (tcport)
		{
			static std::string published = GetTranscodedModules();
			const auto now = GetTranscodedModules();
			if (now != published)
			{
				published = now;
				PutDHTConfig();
			}
		}
#endif

		// and wait a bit and do something useful at the same time
		for (int i=0; i< MAINTENANCE_PERIOD*10 && keep_running; i++)
		{
			if (tcport)
			{
				g_TCServer.TryAccept(100); // probe dead sockets + non-blocking accept
				// tcd's reports of the streams it had: to their last heard entries
				std::vector<CTCServer::SReport> reports;
				g_TCServer.TakeReports(reports);
				for (const auto &r : reports)
				{
					GetUsers()->Report(r.module, r.streamid, r.report);
					ReleaseUsers();
				}
			}
			else
			{
				std::this_thread::sleep_for(std::chrono::milliseconds(100));
			}
		}
	}
}

////////////////////////////////////////////////////////////////////////////////////////
// modules & queues

std::shared_ptr<CPacketStream> CReflector::GetStream(char module)
{
	auto it=m_Stream.find(module);
	if (it!=m_Stream.end())
		return it->second;

	return nullptr;
}

bool CReflector::IsStreamIdRecent(uint16_t streamid)
{
	std::lock_guard<std::mutex> lock(m_RecentIdsMutex);
	const auto it = m_RecentIds.find(streamid);
	return it != m_RecentIds.end() && std::chrono::steady_clock::now() - it->second <= RECENT_STREAM_ID;
}

bool CReflector::IsStreamIdOpen(uint16_t streamid)
{
	for (auto it=m_Stream.begin(); it!=m_Stream.end(); it++)
	{
		if ( (it->second->GetStreamId() == streamid) && (it->second->IsOpen()) )
			return true;
	}
	return false;
}

char CReflector::GetStreamModule(std::shared_ptr<CPacketStream> stream)
{
	for (auto it=m_Stream.begin(); it!=m_Stream.end(); it++)
	{
		if ( it->second == stream )
			return it->first;
	}
	return ' ';
}

#define PROTO_ENABLED(key) (!g_Configure.Contains(key) || g_Configure.GetBoolean(key))

// the same bridges, a dynamic TG's expiry moving by a few seconds aside: it is
// taken anew on every call, while a TG whose timer was refreshed moves by more
static bool SameMappings(const nlohmann::json &a, const nlohmann::json &b)
{
	if (a.size() != b.size())
		return false;
	for (auto it = a.begin(); it != a.end(); ++it)
	{
		if (!b.contains(it.key()) || it.value().size() != b[it.key()].size())
			return false;
		const auto &la = it.value(), &lb = b[it.key()];
		for (size_t i = 0; i < la.size(); i++)
		{
			auto ea = la[i], eb = lb[i];
			const long long xa = ea.value("expires", 0LL), xb = eb.value("expires", 0LL);
			ea.erase("expires");
			eb.erase("expires");
			if (ea != eb || std::llabs(xa - xb) > 5)
				return false;
		}
	}
	return true;
}

// module_mappings to the WebSocket clients when a bridge changed: a TG added,
// removed or refreshed, a connector up or down
void CReflector::NotifyMappings(void)
{
	auto &notifier = CNotifierManager::Instance();
	if (!notifier.IsRunning())
		return;
	nlohmann::json all = nlohmann::json::object();
	for (char m : m_Modules)
		all[std::string(1, m)] = GetModuleMappings(m);
	if (!m_SentMappings.is_null() && SameMappings(m_SentMappings, all))
		return;
	m_SentMappings = all;
	notifier.Dispatch("module_mappings", [&]() -> nlohmann::json { return { { "modules", all } }; });
}

// The bridges of one module: autolinks, TG mappings (static and dynamic, with
// the time a dynamic one expires) and the connectors to other reflectors. For
// the WebSocket; only protocols that are enabled.
nlohmann::json CReflector::GetModuleMappings(char m)
{
	const long long now = std::time(nullptr);
	nlohmann::json list = nlohmann::json::array();
	auto add = [&](const char *protocol, const char *type) -> nlohmann::json & {
		list.push_back({ { "protocol", protocol }, { "type", type } });
		return list.back();
	};
	auto addTG = [&](const char *protocol, const CTGModuleMap::STGInfo &mi, bool timeslot) -> nlohmann::json & {
		auto &e = add(protocol, "TG");
		e["id"] = mi.tg;
		if (timeslot)
			e["timeslot"] = (int)mi.timeslot;
		if (!mi.is_static)
			e["expires"] = now + mi.remainingSeconds;
		return e;
	};
	auto enabled = [](const std::string &key) { return g_Configure.Contains(key) && g_Configure.GetBoolean(key); };
	auto isModule = [&](const std::string &key) { return g_Configure.Contains(key) && g_Configure.GetString(key)[0] == m; };

	if (PROTO_ENABLED(g_Keys.ysf.enable) && isModule(g_Keys.ysf.autolinkmod))
	{
		auto &e = add("YSF", "AutoLink");
		if (g_Configure.Contains(g_Keys.ysf.ysfreflectordb.id))
			e["id"] = g_Configure.GetUnsigned(g_Keys.ysf.ysfreflectordb.id);
		if (g_Configure.Contains(g_Keys.ysf.ysfreflectordb.name))
			e["remote_name"] = g_Configure.GetString(g_Keys.ysf.ysfreflectordb.name);
	}
	if (PROTO_ENABLED(g_Keys.nxdn.enable) && isModule(g_Keys.nxdn.autolinkmod))
	{
		auto &e = add("NXDN", "AutoLink");
		if (g_Configure.Contains(g_Keys.nxdn.reflectorid))
			e["id"] = g_Configure.GetUnsigned(g_Keys.nxdn.reflectorid);
	}
	if (PROTO_ENABLED(g_Keys.p25.enable) && isModule(g_Keys.p25.autolinkmod))
	{
		auto &e = add("P25", "AutoLink");
		if (g_Configure.Contains(g_Keys.p25.reflectorid))
			e["id"] = g_Configure.GetUnsigned(g_Keys.p25.reflectorid);
	}
	if (enabled(g_Keys.usrp.enable) && isModule(g_Keys.usrp.module))
	{
		auto &e = add("USRP", "Bridge");
		if (g_Configure.Contains(g_Keys.usrp.callsign))
			e["remote_name"] = g_Configure.GetString(g_Keys.usrp.callsign);
	}
	if (enabled(g_Keys.mmdvm.enable))
	{
		if (auto *proto = m_Protocols.FindByType(EProtocol::dmrmmdvm))
			for (const auto &mi : static_cast<CDmrmmdvmProtocol *>(proto)->GetTGMap().GetAllMappings())
				if (mi.module == m)
					addTG("MMDVM", mi, true);
	}
	
{
    struct ProtocolGuard
    {
        CProtocols &p;

        explicit ProtocolGuard(CProtocols &v) : p(v)
        {
            p.Lock();
        }

        ~ProtocolGuard()
        {
            p.Unlock();
        }
    } guard(m_Protocols);

// Hide fully blocked MMDVMClient bridges
	// from the public module mappings.
	for (const auto &cli : m_Protocols.MmdvmClients())
	{
		if (cli->IsBridgePaused() ||
            cli->IsAdminDisabled())
			continue;

		bool hasPath = false;

		

		for (auto it = m_Protocols.begin();
		     it != m_Protocols.end(); ++it)
		{
			const auto *peer = (*it).get();

			if (peer == cli.get())
				continue;

			const auto type = peer->GetProtocolType();

			if (!IsModuleOpenTo(m, type))
				continue;

			const unsigned conn = peer->GetMmdvmConnection();

			if (cli->IsSourceBlocked(type))
				continue;

			if (conn && cli->IsMmdvmConnectionBlocked(conn))
				continue;

			if (peer->IsSourceBlocked(cli->GetProtocolType()))
				continue;

			if (peer->IsMmdvmConnectionBlocked(cli->GetMmdvmConnection()))
				continue;

			hasPath = true;
			break;
		}

		

		if (!hasPath)
			continue;

		for (const auto &mi : cli->GetTGMap().GetAllMappings())
			if (mi.module == m)
				addTG(cli->GetName().c_str(), mi, true)["network"] = cli->GetNetwork();
	}
	
}

if (auto *proto = m_Protocols.FindByType(EProtocol::openbridge))
	{
		auto *obp = static_cast<COpenBridgeProtocol *>(proto);
		for (const auto &mi : obp->GetTGMap().GetAllMappings())
			if (mi.module == m)
			{
				auto &e = addTG("OpenBridge", mi, false);
				e["network"] = obp->GetNetwork();
				e["remote_name"] = obp->GetMasterAddress();
			}
	}
	if (enabled(g_Keys.svx.enable))
	{
		if (auto *proto = m_Protocols.FindByType(EProtocol::svxreflector))
			for (const auto &mi : static_cast<CSvxReflectorProtocol *>(proto)->GetTGMappings())
				if (mi.module == m)
				{
					auto &e = addTG("SvxReflector", mi, false);
					if (g_Configure.Contains(g_Keys.svx.host))
						e["remote_name"] = g_Configure.GetString(g_Keys.svx.host);
				}
	}
	if (enabled(g_Keys.svxs.enable))
	{
		if (auto *proto = m_Protocols.FindByType(EProtocol::svx))
			for (const auto &mi : static_cast<CSvxProtocol *>(proto)->GetTGMappings())
				if (mi.module == m)
					addTG("SVX", mi, false);
	}
	// connectors to other reflectors: the remote module (or DG-ID) and whether it is up
	auto addConnector = [&](const char *protocol, const char *type, const std::string &host, uint16_t port, bool connected) -> nlohmann::json & {
		auto &e = add(protocol, type);
		e["remote_name"] = host + ":" + std::to_string(port);
		e["connected"] = connected;
		return e;
	};
	if (enabled(g_Keys.dcsclient.enable))
	{
		if (auto *proto = m_Protocols.FindByType(EProtocol::dcsclient))
			for (const auto &mi : static_cast<CDcsClientProtocol *>(proto)->GetMappings())
				if (mi.localModule == m)
					addConnector("DCSClient", "Module", mi.host, mi.port, mi.connected)["id"] = std::string(1, mi.remoteModule);
	}
	if (enabled(g_Keys.dextraclient.enable))
	{
		if (auto *proto = m_Protocols.FindByType(EProtocol::dextraclient))
			for (const auto &mi : static_cast<CDExtraClientProtocol *>(proto)->GetMappings())
				if (mi.localModule == m)
					addConnector("DExtraClient", "Module", mi.host, mi.port, mi.connected)["id"] = std::string(1, mi.remoteModule);
	}
	if (enabled(g_Keys.dplusclient.enable))
	{
		if (auto *proto = m_Protocols.FindByType(EProtocol::dplusclient))
			for (const auto &mi : static_cast<CDPlusClientProtocol *>(proto)->GetMappings())
				if (mi.localModule == m)
					addConnector("DPlusClient", "Module", mi.host, mi.port, mi.connected)["id"] = std::string(1, mi.remoteModule);
	}
	if (enabled(g_Keys.ysfclient.enable))
	{
		if (auto *proto = m_Protocols.FindByType(EProtocol::ysfclient))
			for (const auto &mi : static_cast<CYsfClientProtocol *>(proto)->GetMappings())
				if (mi.localModule == m)
				{
					auto &e = addConnector("YSFClient", "DG-ID", mi.host, mi.port, mi.connected);
					if (mi.dgid > 0)
						e["id"] = (unsigned)mi.dgid;
				}
	}
	return list;
}

////////////////////////////////////////////////////////////////////////////////////////
// echo thread

void CReflector::EchoThread(void)
{
	SetThreadName("urfd-echo");
	while (keep_running)
	{
		std::this_thread::sleep_for(std::chrono::milliseconds(100));

		std::vector<std::unique_ptr<CPacket>> playback;
		CDvHeaderPacket header;
		bool doPlayback = false;

		{
			std::lock_guard<std::mutex> lock(m_EchoMutex);
			if (m_EchoHasHeader && !m_EchoBuffer.empty())
			{
				auto elapsed = std::chrono::steady_clock::now() - m_EchoLastFrame;
				if (elapsed > std::chrono::seconds(3))
				{
					header = m_EchoHeader;
					playback = std::move(m_EchoBuffer);
					m_EchoBuffer.clear();
					m_EchoHasHeader = false;
					doPlayback = true;
				}
			}
		}

		if (doPlayback && !playback.empty())
		{
			std::cout << "Echo: playing back " << playback.size() << " frames on module " << m_EchoModule << std::endl;

			// get the stream for the echo module
			auto streamIt = m_Stream.find(m_EchoModule);
			if (streamIt == m_Stream.end())
				continue;
			auto stream = streamIt->second;

			// generate a new stream ID, another than the recording's
			// (none open or closed lately: the recording's is one of those)
			static uint16_t echoStreamId = 0xEC00;
			for (int n = 0; n < 256 && (++echoStreamId == 0 || IsStreamIdInUse(echoStreamId)); n++) {}

			// create echo header - MY shows "ECHO", UR is the caller; the caller's DMR
			// and NXDN ids stay, they are the source id of those protocols
			CCallsign echoCs;
			echoCs.SetCallsign("ECHO    ", false);
			echoCs.SetDmrid(header.GetMyCallsign().GetDmrid(), false);
			echoCs.SetNXDNid(header.GetMyCallsign().GetNXDNid(), false);
			CCallsign rpt1 = header.GetRpt1Callsign();
			CCallsign rpt2 = header.GetRpt2Callsign();
			auto echoHeader = std::unique_ptr<CDvHeaderPacket>(
				new CDvHeaderPacket(echoCs, header.GetMyCallsign(), rpt1, rpt2, echoStreamId, (uint8_t)0)
			);
			echoHeader->SetPacketModule(m_EchoModule);

			// open the module's stream for the playback, once a current stream has
			// finished: no one talks into it meanwhile. The recording was made after
			// the transcoder, so every listener gets its own codec without it.
			bool opened = false;
			while (keep_running && !opened)
			{
				GetClients();
				opened = stream->OpenPacketStream(*echoHeader, nullptr, true);
				ReleaseClients();
				if (!opened)
					std::this_thread::sleep_for(std::chrono::milliseconds(50));
			}
			if (!keep_running) break;
			m_EchoStreamId = echoStreamId;

			// push header to stream
			stream->Push(std::move(echoHeader));

			// push voice frames with 20ms spacing
			for (size_t i = 0; i < playback.size() && keep_running; i++)
			{
				playback[i]->SetStreamId(echoStreamId);
				playback[i]->SetPacketModule(m_EchoModule);
				playback[i]->SetLastPacket(i == playback.size() - 1);
				stream->Push(std::move(playback[i]));
				std::this_thread::sleep_for(std::chrono::milliseconds(20));
			}

			// no protocol owns this stream, so it is closed here
			CloseStream(stream);

			std::cout << "Echo: playback complete" << std::endl;
		}
	}

	std::cout << "Echo thread stopped" << std::endl;
}

std::string CReflector::GetExternalIPv4(void) const
{
	std::lock_guard<std::mutex> lock(m_ExternalMutex);
	return m_ExternalIPv4;
}

std::string CReflector::GetExternalIPv6(void) const
{
	std::lock_guard<std::mutex> lock(m_ExternalMutex);
	return m_ExternalIPv6;
}

// Asks the services of IPCheckUrl every IPCheckInterval seconds for the addresses
// that are not set in the configuration. A changed one (another uplink, a fallback
// line), told by two checks in a row, the second 10 s after the first (one odd
// answer, e.g. of a load-balancing router, changes nothing), is logged and goes to the XLX directory and the DHT at
// once; G3 and the plugins take it from GetExternalIPv4/6 for the clients that come
// from then on. A service that does not answer changes nothing. An address not known
// yet (no service answered at the start) is asked for every 10 s, and the first
// answer counts at once.
void CReflector::ExternalIpThread(void)
{
	SetThreadName("urfd-extip");
	const auto urls = ExternalIpUrls(g_Configure.GetString(g_Keys.ip.checkurl));
	const auto interval = std::chrono::seconds(g_Configure.GetUnsigned(g_Keys.ip.checkinterval));
	const bool v4 = !g_Configure.GetBoolean(g_Keys.ip.ipv4fixed);
	const bool v6 = !g_Configure.GetBoolean(g_Keys.ip.ipv6fixed) && !g_Configure.GetString(g_Keys.ip.ipv6bind).empty();
	if (!v4 && !v6)
		return;	// both set by hand
	const auto stop = [this] { return !keep_running; };
	std::string candidate[2];	// a new address seen once, IPv4 and IPv6
	auto due = std::chrono::steady_clock::now() + interval;	// the next check of both
	while (keep_running)
	{
		// a new address waits for its confirmation 10 s, not a whole interval,
		// and so does one not known yet (no answer at the start); only that
		// one is asked for then, the services limit their callers
		bool soon[2];
		{
			std::unique_lock<std::mutex> lock(m_ExternalMutex);
			soon[0] = v4 && (!candidate[0].empty() || m_ExternalIPv4.empty());
			soon[1] = v6 && (!candidate[1].empty() || m_ExternalIPv6.empty());
			const auto wake = (soon[0] || soon[1]) ? std::min(due, std::chrono::steady_clock::now() + std::chrono::seconds(10)) : due;
			m_ExternalWake.wait_until(lock, wake, [this] { return !keep_running; });
		}
		if (!keep_running)
			break;
		const bool all = std::chrono::steady_clock::now() >= due;
		if (all)
			due = std::chrono::steady_clock::now() + interval;
		bool changed = false;
		for (const bool six : { false, true })
		{
			if ((six ? !v6 : !v4) || !(all || soon[six ? 1 : 0]))
				continue;
			const std::string now = DetectExternalIp(six, urls, stop);
			if (now.empty())
				continue;
			std::lock_guard<std::mutex> lock(m_ExternalMutex);
			std::string &known = six ? m_ExternalIPv6 : m_ExternalIPv4;
			std::string &seen = candidate[six ? 1 : 0];
			if (now == known)
				seen.clear();
			else if (now != seen && !known.empty())
				seen = now;	// once: confirmed by the next check
			else
			{
				seen.clear();
				std::cout << "External IPv" << (six ? '6' : '4') << " address changed from " << (known.empty() ? std::string("none") : known) << " to " << now << std::endl;
				known = now;
				changed = true;
			}
		}
		if (changed)
		{
			m_CallingHome.PushNow();
#ifndef NO_DHT
			PutDHTConfig();
#endif
		}
	}
}

#ifndef NO_DHT
// DHT put() and get()
void CReflector::PutDHTConfig()
{
	if (!m_DhtOn)
		return;
	std::lock_guard<std::mutex> dhtlock(m_DhtMutex);
	const std::string cs(g_Configure.GetString(g_Keys.names.callsign));
	SUrfdConfig1 cfg;
	time(&cfg.timestamp);
	cfg.callsign.assign(cs);
	cfg.ipv4addr.assign(GetExternalIPv4());
	cfg.ipv6addr.assign(GetExternalIPv6());
	cfg.modules.assign(g_Configure.GetString(g_Keys.modules.modules));
	if (g_Configure.GetUnsigned(g_Keys.tc.port))
		cfg.transcodedmods.assign(GetTranscodedModules());
	cfg.url.assign(g_Configure.GetString(g_Keys.names.url));
	cfg.email.assign(g_Configure.GetString(g_Keys.names.email));
	cfg.country.assign(g_Configure.GetString(g_Keys.names.country));
	cfg.sponsor.assign(g_Configure.GetString(g_Keys.names.sponsor));
	std::ostringstream ss;
	ss << g_Version;
	cfg.version.assign(ss.str());
	cfg.almod[toUType(EUrfdAlMod::nxdn)]   = g_Configure.GetAutolinkModule(g_Keys.nxdn.autolinkmod);
	cfg.almod[toUType(EUrfdAlMod::p25)]    = g_Configure.GetAutolinkModule(g_Keys.p25.autolinkmod);
	cfg.almod[toUType(EUrfdAlMod::ysf)]    = g_Configure.GetAutolinkModule(g_Keys.ysf.autolinkmod);
	cfg.ysffreq[toUType(EUrfdTxRx::rx)]    = g_Configure.GetUnsigned(g_Keys.ysf.defaultrxfreq);
	cfg.ysffreq[toUType(EUrfdTxRx::tx)]    = g_Configure.GetUnsigned(g_Keys.ysf.defaulttxfreq);
	cfg.refid[toUType(EUrfdRefId::nxdn)]   = g_Configure.GetUnsigned(g_Keys.nxdn.reflectorid);
	cfg.refid[toUType(EUrfdRefId::p25)]    = g_Configure.GetUnsigned(g_Keys.p25.reflectorid);
	cfg.port[toUType(EUrfdPorts::dcs)]     = (uint16_t)g_Configure.GetUnsigned(g_Keys.dcs.port);
	cfg.port[toUType(EUrfdPorts::dextra)]  = (uint16_t)g_Configure.GetUnsigned(g_Keys.dextra.port);
	cfg.port[toUType(EUrfdPorts::dmrplus)] = (uint16_t)g_Configure.GetUnsigned(g_Keys.dmrplus.port);
	cfg.port[toUType(EUrfdPorts::dplus)]   = (uint16_t)g_Configure.GetUnsigned(g_Keys.dplus.port);
	cfg.port[toUType(EUrfdPorts::m17)]     = (uint16_t)g_Configure.GetUnsigned(g_Keys.m17.port);
	// [MMDVM] is commented out in the template, so the port may be missing
	cfg.port[toUType(EUrfdPorts::mmdvm)]   = g_Configure.Contains(g_Keys.mmdvm.port) ? (uint16_t)g_Configure.GetUnsigned(g_Keys.mmdvm.port) : 0;
	cfg.port[toUType(EUrfdPorts::nxdn)]    = (uint16_t)g_Configure.GetUnsigned(g_Keys.nxdn.port);
	cfg.port[toUType(EUrfdPorts::p25)]     = (uint16_t)g_Configure.GetUnsigned(g_Keys.p25.port);
	cfg.port[toUType(EUrfdPorts::urf)]     = (uint16_t)g_Configure.GetUnsigned(g_Keys.urf.port);
	cfg.port[toUType(EUrfdPorts::ysf)]     = (uint16_t)g_Configure.GetUnsigned(g_Keys.ysf.port);
	cfg.g3enabled = g_Configure.GetBoolean(g_Keys.g3.enable);
	for (const auto m : cfg.modules)
		cfg.description[m] = g_Configure.GetString(g_Keys.modules.descriptor[m-'A']);

	auto nv = std::make_shared<dht::Value>(cfg);
	nv->user_type.assign(URFD_CONFIG_1);
	nv->id = toUType(EUrfdValueID::Config);

	node.putSigned(
		refhash,
		nv,
#ifdef DEBUG
		[](bool success){ std::cout << "PutDHTConfig() " << (success ? "successful" : "unsuccessful") << std::endl; },
#else
		[](bool success){ if(! success) std::cout << "PutDHTConfig() unsuccessful" << std::endl; },
#endif
		true
	);

	// mrefd looks an interlinked reflector up by its M17-XXX designator
	if (g_Configure.Contains(g_Keys.m17.callsign))
	{
		const std::string m17cs(g_Configure.GetString(g_Keys.m17.callsign));
		SMrefdConfig1 m17cfg;
		m17cfg.timestamp = cfg.timestamp;
		m17cfg.callsign.assign(m17cs);
		m17cfg.ipv4addr.assign(cfg.ipv4addr);
		m17cfg.ipv6addr.assign(cfg.ipv6addr);
		m17cfg.modules.assign(cfg.modules);
		m17cfg.url.assign(cfg.url);
		m17cfg.email.assign(cfg.email);
		m17cfg.sponsor.assign(cfg.sponsor);
		m17cfg.country.assign(cfg.country);
		m17cfg.version.assign(cfg.version);
		m17cfg.port = cfg.port[toUType(EUrfdPorts::m17)];

		auto mv = std::make_shared<dht::Value>(m17cfg);
		mv->user_type.assign(MREFD_CONFIG_1);
		mv->id = toUType(EMrefdValueID::Config);

		m17hash = dht::InfoHash::get(m17cs);
		node.putSigned(
			m17hash,
			mv,
#ifdef DEBUG
			[](bool success){ std::cout << "PutDHTConfig() M17 " << (success ? "successful" : "unsuccessful") << std::endl; },
#else
			[](bool success){ if(! success) std::cout << "PutDHTConfig() M17 unsuccessful" << std::endl; },
#endif
			true
		);
	}
}

// an mrefd publishes its M17-XXX document with the mrefd-config-1 layout
void CReflector::GetDHTMrefdConfig(const std::string &cs)
{
	// the newest value of this one get: each get its own (several run at once)
	auto cfg = std::make_shared<SMrefdConfig1>();
	cfg->timestamp = 0;

	std::cout << "Getting " << cs << " connection info..." << std::endl;

	dht::Where w;
	w.id(toUType(EMrefdValueID::Config));

	node.get(
		dht::InfoHash::get(cs),
		[cfg](const std::shared_ptr<dht::Value> &v) {
			if (0 == v->user_type.compare(MREFD_CONFIG_1))
			{
				auto rdat = dht::Value::unpack<SMrefdConfig1>(*v);
				if (rdat.timestamp > cfg->timestamp)
					*cfg = rdat;
			}
			else
			{
				std::cerr << "Get() returned unknown user_type: '" << v->user_type << "'" << std::endl;
			}
			return true;	// check all the values returned
		},
		[cfg](bool success) {
			if (success)
			{
				if (cfg->timestamp)
				{
					auto ilmap = g_GateKeeper.GetInterlinkMap();
					// like mrefd, a version 0.x is a legacy mrefd
					ilmap->Update(cfg->callsign, cfg->modules, cfg->ipv4addr, cfg->ipv6addr, cfg->port, "",
						(cfg->version.size() && '0' == cfg->version[0]) ? "M17L" : "M17");
					g_GateKeeper.ReleaseInterlinkMap();
				}
				else
				{
					std::cerr << "node.Get() was successful, but the timestamp was zero" << std::endl;
				}
			}
			else
			{
				std::cout << "Get() was unsuccessful" << std::endl;
			}
		},
		{}, // empty filter
		w	// just the configuration section
	);
}

void CReflector::GetDHTConfig(const std::string &cs)
{
	if (!m_DhtOn)
		return;
	if (0 == cs.compare(0, 4, "M17-"))
	{
		GetDHTMrefdConfig(cs);
		return;
	}

	// the newest value of this one get: each get its own (several run at once)
	auto cfg = std::make_shared<SUrfdConfig1>();
	cfg->timestamp = 0;

	std::cout << "Getting " << cs << " connection info..." << std::endl;

	// we only want the configuration section of the reflector's document
	dht::Where w;
	w.id(toUType(EUrfdValueID::Config));

	node.get(
		dht::InfoHash::get(cs),
		[cfg](const std::shared_ptr<dht::Value> &v) {
			if (0 == v->user_type.compare(URFD_CONFIG_1))
			{
				auto rdat = dht::Value::unpack<SUrfdConfig1>(*v);
				if (rdat.timestamp > cfg->timestamp)
					*cfg = rdat;	// the newest so far
			}
			else
			{
				std::cerr << "Get() returned unknown user_type: '" << v->user_type << "'" << std::endl;
			}
			return true;	// check all the values returned
		},
		[cfg](bool success) {
			if (success)
			{
				if (cfg->timestamp)
				{
					// if the get() call was successful and there is a nonzero timestamp, then do the update
					g_GateKeeper.GetInterlinkMap()->Update(cfg->callsign, cfg->modules, cfg->ipv4addr, cfg->ipv6addr, cfg->port[toUType(EUrfdPorts::urf)], cfg->transcodedmods);
					g_GateKeeper.ReleaseInterlinkMap();
				}
				else
				{
					std::cerr << "node.Get() was successful, but the timestamp was zero" << std::endl;
				}
			}
			else
			{
				std::cout << "Get() was unsuccessful" << std::endl;
			}
		},
		{}, // empty filter
		w	// just the configuration section
	);
}

#endif
