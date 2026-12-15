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
#include <algorithm>
#include <array>
#include <charconv>
#include <set>
#include <openssl/sha.h>
#include <string_view>
#include <string.h>
#include <arpa/inet.h>
#include <fcntl.h>
#include <sys/stat.h>

#include "Global.h"
#include "InterlinkMap.h"

namespace
{
constexpr unsigned DefaultUrfPort = 10017;

bool IsDigit(char c) { return c >= '0' && c <= '9'; }
bool IsUpper(char c) { return c >= 'A' && c <= 'Z'; }

bool IsUrfCallsign(std::string_view cs)
{
	return cs.size() == 6 && cs.substr(0, 3) == "URF" &&
		std::all_of(cs.begin() + 3, cs.end(), [](char c) { return IsUpper(c) || IsDigit(c); });
}

bool IsXlxCallsign(std::string_view cs)
{
	return cs.size() == 6 && (cs.substr(0, 3) == "XLX" || cs.substr(0, 3) == "DCS") &&
		std::all_of(cs.begin() + 3, cs.end(), [](char c) { return IsUpper(c) || IsDigit(c); });
}

bool IsXlxSelfLink(const std::string &callsign)
{
	CCallsign local(g_Configure.GetString(g_Keys.names.callsign));
	if (g_Configure.Contains(g_Keys.xlxpeer.peercallsign))
		local.SetCallsign(g_Configure.GetString(g_Keys.xlxpeer.peercallsign), false);
	else
		local.PatchCallsign(0, "XLX", 3);
	return callsign == local.GetBase();
}

bool ValidModules(std::string_view modules)
{
	return !modules.empty() && modules.size() <= 26 &&
		std::all_of(modules.begin(), modules.end(), [modules](char c) {
			return IsUpper(c) && modules.find(c) == modules.rfind(c);
		});
}

bool IsUnicastV4(const in_addr &ip)
{
	// Disallow 0/8, multicast, reserved high addresses and the limited broadcast.
	const auto first = ntohl(ip.s_addr) >> 24;
	return first > 0 && first < 224;
}

// Check syntax only. DNS lookup belongs to the regular GateKeeper reload, not Admin.
bool ValidAddress(const std::string &address)
{
	if (address.empty() || address.size() > 254 || address.find('\0') != std::string::npos)
		return false;
	in_addr ipv4 {};
	if (inet_pton(AF_INET, address.c_str(), &ipv4) == 1)
		return IsUnicastV4(ipv4);
	in6_addr ipv6 {};
	if (inet_pton(AF_INET6, address.c_str(), &ipv6) == 1)
	{
		if (IN6_IS_ADDR_V4MAPPED(&ipv6))
		{
			memcpy(&ipv4, ipv6.s6_addr + 12, sizeof(ipv4));
			return IsUnicastV4(ipv4);
		}
		return ! IN6_IS_ADDR_UNSPECIFIED(&ipv6) && ! IN6_IS_ADDR_MULTICAST(&ipv6);
	}
	// Do not allow abbreviated/octal/hex address literals through as DNS names.
	if (inet_aton(address.c_str(), &ipv4))
		return false;
	std::string_view name(address);
	if (name.back() == '.')
		name.remove_suffix(1);
	if (name.empty() || name.size() > 253)
		return false;
	while (true)
	{
		const auto dot = name.find('.');
		const auto label = name.substr(0, dot);
		if (label.empty() || label.size() > 63 || label.front() == '-' || label.back() == '-' ||
			! std::all_of(label.begin(), label.end(), [](char c) {
				return IsUpper(c) || (c >= 'a' && c <= 'z') || IsDigit(c) || c == '-';
			}))
			return false;
		if (dot == std::string_view::npos)
			return ! std::all_of(label.begin(), label.end(), IsDigit);
		name.remove_prefix(dot + 1);
	}
}

// Match the loader's tokenizer, including that only a leading # starts a comment.
std::array<std::string_view, 5> RowFields(std::string_view row)
{
	row = row.substr(0, row.find('\0')); // what the loader's tokenizer can see
	std::array<std::string_view, 5> fields {};
	const auto first = row.find_first_not_of(" 	\r");
	if (first == std::string_view::npos || row[first] == '#')
		return fields;
	for (auto &field : fields)
	{
		const auto start = row.find_first_not_of(" 	\r");
		if (start == std::string_view::npos)
			break;
		row.remove_prefix(start);
		field = row.substr(0, row.find_first_of(" \t\r"));
		row.remove_prefix(field.size());
	}
	return fields;
}

std::string UpperField(std::string_view field)
{
	std::string upper(field);
	CListFile::TrimUpper(upper);
	return upper;
}

struct StaticTail
{
	int port;
	std::string_view protocol;
	bool resetPort;
};

StaticTail ParseStaticTail(std::string_view fourth, std::string_view fifth, int defaultPort, std::string_view defaultProtocol)
{
	if (fourth.empty())
		return {defaultPort, defaultProtocol, false};
	if (!IsDigit(fourth.front()))
		return {defaultPort, fourth, false};
	// Legacy rows use the numeric prefix; an out-of-range port falls back to the default.
	int port = defaultPort;
	const auto parsed = std::from_chars(fourth.data(), fourth.data() + fourth.size(), port);
	const bool resetPort = parsed.ec != std::errc() || port < CInterlinkMap::MinPort || port > CInterlinkMap::MaxPort;
	return {resetPort ? defaultPort : port, fifth.empty() ? defaultProtocol : fifth, resetPort};
}

bool IsSelfLink(const std::string &callsign)
{
	return callsign == g_Configure.GetString(g_Keys.names.callsign) ||
		(g_Configure.Contains(g_Keys.m17.callsign) && callsign == g_Configure.GetString(g_Keys.m17.callsign));
}

bool HasPortField(std::string_view field) { return !field.empty() && IsDigit(field.front()); }

std::string_view WithoutComment(std::string_view field)
{
	return !field.empty() && field.front() == '#' ? std::string_view{} : field;
}

StaticTail ParsePeerTail(const std::array<std::string_view, 5> &fields, const std::string &callsign, bool xlx)
{
	if (xlx && callsign.compare(0, 3, "DCS") == 0)
		return ParseStaticTail(fields[3], fields[4], 30051, "DCS");
	return ParseStaticTail(WithoutComment(fields[3]), WithoutComment(fields[4]),
		xlx ? 10002 : DefaultUrfPort, xlx ? "XLX" : "URF");
}

bool IsCanonicalPeerRow(const std::array<std::string_view, 5> &fields, const std::string &callsign, bool xlx)
{
	// Legacy casing and unusual protocol tags are deliberately read-only.
	return fields[0] == callsign && (!xlx || IsXlxCallsign(callsign)) &&
		ParsePeerTail(fields, callsign, xlx).protocol == (xlx ? "XLX" : "URF");
}

uint16_t StrictSavedPort(std::string_view token)
{
	if (token.empty())
		return 0;
	unsigned port = 0;
	const auto end = token.data() + token.size();
	const auto parsed = std::from_chars(token.data(), end, port);
	return parsed.ec == std::errc() && parsed.ptr == end &&
		port >= CInterlinkMap::MinPort && port <= CInterlinkMap::MaxPort ? uint16_t(port) : 0;
}

bool ParseSavedPeer(const std::array<std::string_view, 5> &fields,
                    const std::string &callsign, CInterlinkMap::StaticPeer &peer, bool xlx)
{
	const std::string address(fields[1]), modules = UpperField(fields[2]);
	if (!xlx && (!ValidAddress(address) || !ValidModules(modules)))
		return false;
	const auto route = ParsePeerTail(fields, callsign, xlx);
	const auto protocol = UpperField(route.protocol);
	// Native XLX dispatch also uses the callsign prefix. Do not silently hide
	// legacy rows it can dial, but only offer writes to canonical XLX entries.
	if ((!xlx && protocol != "URF") || (xlx && callsign.compare(0, 3, "DCS") == 0 && protocol == "DCS"))
		return false;
	const auto token = HasPortField(fields[3]) ? fields[3] : std::string_view{};
	peer = {callsign, address, modules, xlx ? StrictSavedPort(token) : uint16_t(route.port)};
	if (xlx)
		peer.savedPort = token;
	return true;
}

bool CanManagePeerRow(std::string_view row, const std::array<std::string_view, 5> &fields,
                      const CInterlinkMap::StaticPeer &peer, bool xlx)
{
	return row.find('\0') == std::string_view::npos && IsCanonicalPeerRow(fields, peer.callsign, xlx) &&
		(!xlx || (ValidAddress(peer.address) && ValidModules(peer.modules) &&
			(peer.savedPort.empty() || peer.port != 0)));
}

std::string PeerRevision(const std::string &path, const std::string &content, const std::string &callsign)
{
	// Bind the edit to the exact saved file and its configured path, not live state.
	const auto input = path + '\0' + callsign + '\0' + content;
	unsigned char digest[SHA256_DIGEST_LENGTH];
	SHA256(reinterpret_cast<const unsigned char *>(input.data()), input.size(), digest);
	std::string hex;
	for (auto byte : digest)
	{
		hex += "0123456789abcdef"[byte >> 4];
		hex += "0123456789abcdef"[byte & 15];
	}
	return hex;
}
}

std::string CInterlinkMap::ListStaticPeers(std::vector<StaticPeer> &peers, bool xlx)
{
	std::string content, path;
	{
		// A background reload may be resolving DNS while holding this mutex.
		std::unique_lock<std::mutex> file(m_FileMutex, std::try_to_lock);
		if (!file.owns_lock())
			return "interlink file is busy; retry shortly";
		path = GetFilename();
		SFileStamp stamp;
		if (! ReadWholeFile(path, content, &stamp) || stamp != SFileStamp::Of(path))
			return "cannot read the configured interlink file";
	}
	peers.clear();
	std::set<std::string> seen, present, ambiguous;
	const bool loadDht =
#ifdef NO_DHT
		false;
#else
		g_Reflector.IsDhtOn();
#endif
	std::istringstream rows(content);
	std::string row;
	while (std::getline(rows, row))
	{
		const auto fields = RowFields(row);
		const auto callsign = UpperField(fields[0]);
		// Match HandlePeerLinks' prefixes; the DCS protocol check follows below.
		const auto prefix = callsign.substr(0, 3);
		if ((xlx ? !(prefix == "XLX" || prefix == "DCS" || callsign.compare(0, 2, "BM") == 0) : !IsUrfCallsign(callsign)) ||
			IsSelfLink(callsign) || (xlx && IsXlxSelfLink(callsign)))
			continue;
		if (!present.insert(callsign).second)
			ambiguous.insert(callsign);
		const bool isStatic = !fields[2].empty();
		// A bare callsign never enters the runtime map. A one-token DHT entry
		// only does when DHT is running. Any static entry takes precedence even
		// if it is for another protocol or not displayable in the URF editor.
		if (!isStatic && (fields[1].empty() || !loadDht))
			continue;
		if (!seen.insert(callsign).second || !isStatic)
			continue;
		StaticPeer peer;
		if (!ParseSavedPeer(fields, callsign, peer, xlx))
			continue;
		if (CanManagePeerRow(row, fields, peer, xlx))
			peer.revision = PeerRevision(path, content, callsign);
		peers.push_back(std::move(peer));
	}
	for (auto &peer : peers)
		if (ambiguous.count(peer.callsign))
			peer.revision.clear();
	return "";
}

std::string CInterlinkMap::WriteStaticPeer(const std::string &callsign, const std::string &revision,
                                            const StaticPeer *replacement, bool xlx)
{
	if (!(xlx ? IsXlxCallsign(callsign) : IsUrfCallsign(callsign)) || IsSelfLink(callsign) || (xlx && IsXlxSelfLink(callsign)))
		return xlx ? "invalid XLX peer callsign or self-link" : "invalid URF peer callsign or self-link";
	if (replacement)
	{
		if (!ValidAddress(replacement->address))
			return "invalid peer hostname or IP address";
		if (!ValidModules(replacement->modules))
			return xlx ? "select unique modules open to XLXPeer" : "select unique modules open to URF";
		if (replacement->port < MinPort || replacement->port > MaxPort)
			return "peer port must be an integer from 1024 to 49000";
	}

	std::unique_lock<std::mutex> file(m_FileMutex, std::try_to_lock);
	if (!file.owns_lock())
		return "interlink file is busy; retry shortly";
	const auto path = GetFilename();
	SFileStamp stamp;
	std::string content;
	if (!ReadWholeFile(path, content, &stamp))
		return "cannot read the configured interlink file";

	const bool add = replacement && revision.empty();
	std::string_view target;
	size_t targetStart = std::string::npos, targetEnd = 0;
	for (size_t start = 0; start < content.size();)
	{
		const auto lf = content.find('\n', start);
		const auto end = lf == std::string::npos ? content.size() : lf;
		const auto row = std::string_view(content).substr(start, end - start);
		if (UpperField(RowFields(row)[0]) == callsign)
		{
			if (add)
				return "peer callsign is already listed";
			if (targetStart != std::string::npos)
				return "ambiguous peer callsign; resolve duplicate rows in the interlink file";
			target = row;
			targetStart = start;
			targetEnd = end;
		}
		start = end + 1;
	}

	if (add)
	{
		const auto firstLf = content.find('\n');
		const char *eol = firstLf != std::string::npos && firstLf > 0 && content[firstLf - 1] == '\r' ? "\r\n" : "\n";
		if (!content.empty() && content.back() != '\n')
			content += eol;
		content += callsign + ' ' + replacement->address + ' ' + replacement->modules + ' ' +
			std::to_string(replacement->port) + (xlx ? " XLX" : " URF") + eol;
	}
	else
	{
		if (targetStart == std::string::npos || revision != PeerRevision(path, content, callsign))
			return "stale peer selection; refresh the saved list";
		const auto fields = RowFields(target);
		StaticPeer saved;
		if (!ParseSavedPeer(fields, callsign, saved, xlx) || !CanManagePeerRow(target, fields, saved, xlx))
			return xlx ? "selected row is not an editable static XLX peer" : "selected row is not an editable static URF peer";
		if (!replacement)
			content.erase(targetStart, targetEnd - targetStart + (targetEnd < content.size()));
		else
		{
			// Replace the three editable fields right-to-left. Keep the callsign,
			// protocol spelling, comment, spacing and line ending as written.
			const auto offset = [&](std::string_view field) { return targetStart + (field.data() - target.data()); };
			const auto addressAt = offset(fields[1]), modulesAt = offset(fields[2]);
			const auto port = std::to_string(replacement->port);
			if (HasPortField(fields[3]))
			{
				const auto suffix = fields[3].find_first_not_of("0123456789");
				content.replace(offset(fields[3]), std::min(suffix, fields[3].size()), port);
			}
			else
				content.insert(modulesAt + fields[2].size(), " " + port);
			content.replace(modulesAt, fields[2].size(), replacement->modules);
			content.replace(addressAt, fields[1].size(), replacement->address);
		}
	}
	// Do not reload here: the regular file watcher will resolve addresses and load it.
	return ReplaceFile(path, content, false, &stamp).empty() ? "" : "cannot safely replace the configured interlink file";
}

// read into a map of its own without the lock, under m_FileMutex (ListFile.h), swapped in
// when the whole file was read
bool CInterlinkMap::Load(const std::string &filename)
{
	bool ok = false;
	std::string sline;
	std::map<std::string, CInterlinkMapItem> map;

	// and load
	SFileStamp stamp;
	std::string content;
	if ( ReadWholeFile(filename, content, &stamp) )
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
							default_port = DefaultUrfPort;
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
								const auto route = ParseStaticTail(token[3] ? token[3] : "", token[4] ? token[4] : "", default_port, default_proto);
								if (route.resetPort)
									std::cout << token[0] << " Port " << token[3] << " is out of range, resetting to " << default_port << std::endl;
								auto &item = map[token[0]] = CInterlinkMapItem(token[1], token[2], uint16_t(route.port));
								item.SetProtocol(std::string(route.protocol));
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
