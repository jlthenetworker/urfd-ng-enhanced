//
//  ccallsignlist.cpp
//  m17ref
//
//  Created by Jean-Luc Deltombe (LX3JL) on 30/12/2015.
//  Copyright © 2015 Jean-Luc Deltombe (LX3JL). All rights reserved.
//  Copyright © 2020,2022 Thomas A. Early, N7TAE
//
// ----------------------------------------------------------------------------
//    This file is part of m17ref.
//
//    m17ref is free software: you can redistribute it and/or modify
//    it under the terms of the GNU General Public License as published by
//    the Free Software Foundation, either version 3 of the License, or
//    (at your option) any later version.
//
//    m17ref is distributed in the hope that it will be useful,
//    but WITHOUT ANY WARRANTY; without even the implied warranty of
//    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
//    GNU General Public License for more details.
//
//    You should have received a copy of the GNU General Public License
//    with this software.  If not, see <http://www.gnu.org/licenses/>.
// ----------------------------------------------------------------------------

#include <fstream>
#include <sstream>
#include <string.h>
#include <fcntl.h>
#include <sys/stat.h>

#include "Global.h"
#include "InterlinkMap.h"

// read into a map of its own without the lock, under m_FileMutex (ListFile.h), swapped in
// when the whole file was read
bool CInterlinkMap::Load(const std::string &filename)
{
	bool ok = false;
	std::string sline;
	std::map<std::string, CInterlinkMapItem> map;

	// and load
	const SFileStamp stamp = SFileStamp::Of(filename);
	std::string content;
	if ( ReadWholeFile(filename, content) )
	{
		// fill with file content, lines of any length
		std::istringstream file(content);
		while ( std::getline(file, sline) )
		{
			TrimUpper(sline);
			char *token[5];
			token[0] = &sline[0];	// writable and NUL terminated (C++11)
			// crack it
			if ( (strlen(token[0]) > 0) && (token[0][0] != '#') )
			{
				const char *delim = " \t\r";
				// 1st token is callsign
				char *save = nullptr;
				if ( (token[0] = strtok_r(token[0], delim, &save)) != nullptr )
				{
					// mrefd marks a legacy (< 1.0) M17 reflector with a trailing L: M17-QQQL
					bool m17legacy = false;
					if (8 == strlen(token[0]) && 0 == memcmp(token[0], "M17-", 4) && 'L' == token[0][7])
					{
						token[0][7] = 0;
						m17legacy = true;
					}

					const bool ownM17 = g_Configure.Contains(g_Keys.m17.callsign) && 0 == g_Configure.GetString(g_Keys.m17.callsign).compare(token[0]);
					if (strcmp(token[0], g_Configure.GetString(g_Keys.names.callsign).c_str()) && !ownM17)
					{
						// default port and protocol depend on callsign prefix
						int default_port;
						std::string default_proto;
						if (0 == memcmp(token[0], "URF", 3)) {
							default_port = 10017;
							default_proto = "URF";
						} else if (0 == memcmp(token[0], "DCS", 3)) {
							default_port = 30051;
							default_proto = "DCS";
						} else if (0 == memcmp(token[0], "M17-", 4)) {
							default_port = 17000;
							default_proto = m17legacy ? "M17L" : "M17";
						} else {
							default_port = 10002;
							default_proto = "XLX";
						}
						if (map.end() == map.find(token[0]))
						{
							// read remaining tokens
							// 1=IP 2=Modules 3=Port 4=Protocol (Port and Protocol optional)
							// OR... 1=Modules and the dht will be used
							for (int i=1; i<5; i++)
							{
								token[i] = strtok_r(nullptr, delim, &save);
							}

							if (token[2])
							{
								int port = default_port;
								std::string proto = default_proto;
								if (token[3])
								{
									// token[3] could be a port number or a protocol name
									if (std::isdigit(token[3][0]))
									{
										port = std::atoi(token[3]);
										if (port < 1024 || port > 49000)
										{
											std::cout << token[0] << " Port " << port << " is out of range, resetting to " << default_port << std::endl;
											port = default_port;
										}
										// token[4] is protocol if present
										if (token[4])
											proto = token[4];
									}
									else
									{
										// token[3] is protocol (no port specified)
										proto = token[3];
									}
								}
								auto &item = map[token[0]] = CInterlinkMapItem(token[1], token[2], (uint16_t)port);
								item.SetProtocol(proto);
							}
#ifndef NO_DHT
							else if (token[1] && !g_Reflector.IsDhtOn())
							{
								std::cout << token[0] << " needs an IP address, the DHT is off ([DHT] Enable = false)" << std::endl;
							}
							else if (token[1])
							{
								auto &item = map[token[0]] = CInterlinkMapItem(token[1]);
								if (0 == memcmp(token[0], "M17-", 4))
									item.SetProtocol(default_proto);
							}
#else
							else if (token[1] && 0 == memcmp(token[0], "M17-", 4))
							{
								std::cout << token[0] << " needs an IP address, this urfd is built without the DHT" << std::endl;
							}
#endif
							else
							{
								std::cout << token[0] << " has insufficient parameters!" << std::endl;
							}
						}
						else
						{
							std::cerr << "Duplicate found: " << token[0] << " in " << filename << std::endl;
						}
					}
					else
					{
						std::cerr << "Self linking is not allowed! You cannot use " << token[0] << " in " << filename << std::endl;
					}
				}
			}
		}
		const size_t n = map.size();
#ifndef NO_DHT
		std::vector<std::string> askDht;	// the reflectors the DHT is asked about again
#endif
		Lock();
		m_InterlinkMap.swap(map);
#ifndef NO_DHT
		// what the DHT told of a reflector stays (also what came while the file was read,
		// into the old map), so a reload does not cut its link; each is asked again at once
		// below, so a changed address comes in
		for ( auto &it : m_InterlinkMap )
		{
			const auto old = map.find(it.first);
			if ( it.second.UsesDHT() && old != map.end() && old->second.UsesDHT()
				 && ! (old->second.GetIPv4().empty() && old->second.GetIPv6().empty()) )
			{
				it.second.UpdateItem(old->second.GetCMods(), old->second.GetIPv4(), old->second.GetIPv6(), old->second.GetPort(), old->second.GetTCMods());
				it.second.UpdateIP(g_Reflector.GetExternalIPv6().empty());
				askDht.push_back(it.first);
			}
		}
#endif
		Unlock();
		Loaded(filename, stamp);	// the file as it was before it was read
#ifndef NO_DHT
		for ( const auto &cs : askDht )
			g_Reflector.GetDHTConfig(cs);
#endif
		ok = true;
		std::cout << "Gatekeeper loaded " << n << " lines from " << filename <<  std::endl;
	}
	else
	{
		// read again when it is there or changes; the interlinks stay as they were
		const int err = errno;
		std::cout << "Gatekeeper cannot read " << filename << ": " << strerror(err) << std::endl;
		Missing(filename);
	}

	return ok;
}

bool CInterlinkMap::IsCallsignListed(const std::string &callsign, char module) const
{
	const auto item = m_InterlinkMap.find(callsign);
	if (m_InterlinkMap.cend() == item)
		return false;
	else
		return item->second.HasModuleListed(module);
}

bool CInterlinkMap::IsCallsignListed(const std::string &callsign, const CIp &ip, const char *modules) const
{
	const auto item = m_InterlinkMap.find(callsign);
	if (m_InterlinkMap.cend() != item)
	{
		if ( item->second.CheckListedModules(modules) )
		{
			if ( item->second.HasSameIp(ip) )
			{
				return true;
			}
		}
	}
	else
	{
		std::cout << "'" << callsign << "' not found in interlink map\n";
	}

	return false;
}

CInterlinkMapItem *CInterlinkMap::FindMapItem(const std::string &cs)
{
	auto it = m_InterlinkMap.find(cs);
	if (m_InterlinkMap.end() == it)
		return nullptr;
	return &it->second;
}

#ifndef NO_DHT
void CInterlinkMap::Update(const std::string &cs, const std::string &cmods, const std::string &ipv4, const std::string &ipv6, uint16_t port, const std::string &emods, const std::string &protocol)
{
	auto it = m_InterlinkMap.find(cs);
	if (m_InterlinkMap.end() == it)
	{
		std::cerr << "Can't Update CInterlinkMap item '" << cs << "' because it doesn't exist!" << std::endl;
	}
	else
	{
		it->second.UpdateItem(cmods, ipv4, ipv6, port, emods);
		if (!protocol.empty())
			it->second.SetProtocol(protocol);
	}
}
#endif
