//
//  Created by Jean-Luc Deltombe (LX3JL) on 30/12/2015.
//  Copyright © 2015 Jean-Luc Deltombe (LX3JL). All rights reserved.
//  Copyright © 2020 Thomas A. Early, N7TAE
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

#pragma once

#include <mutex>
#include <map>

#include "InterlinkMapItem.h"
#include "ListFile.h"

////////////////////////////////////////////////////////////////////////////////////////
// class

class CInterlinkMap : public CListFile
{
public:
	static constexpr int MinPort = 1024, MaxPort = 49000;

	struct StaticPeer
	{
		std::string callsign, address, modules;
		uint16_t port;
		std::string revision {};
		std::string savedPort {}; // XLX: literal saved token, empty when omitted
	};
	// Saved rows, not the resolved runtime map. These take only the file lock.
	std::string ListStaticPeers(std::vector<StaticPeer> &peers, bool xlx);
	// A null replacement deletes the uniquely identified saved row.
	std::string WriteStaticPeer(const std::string &callsign, const std::string &revision,
		const StaticPeer *replacement, bool xlx);

	// constructor
	CInterlinkMap() = default;

	// destructor
	virtual ~CInterlinkMap() {}

	// locks
	void Lock(void)   const { m_Mutex.lock(); }
	void Unlock(void) const { m_Mutex.unlock(); }

#ifndef NO_DHT
	// protocol: an M17 reflector's M17 or M17L, empty to keep it
	void Update(const std::string &cs, const std::string &mods, const std::string &ipv4, const std::string &ipv6, uint16_t port, const std::string &tcmods, const std::string &protocol = "");
#endif

	// compare
	bool IsCallsignListed(const std::string &, const char) const;
	bool IsCallsignListed(const std::string &, const CIp &ip, const char*) const;

	// pass-through
	bool empty() const { return m_InterlinkMap.empty(); }
	std::map<std::string, CInterlinkMapItem>::iterator begin() { return m_InterlinkMap.begin(); }
	std::map<std::string, CInterlinkMapItem>::iterator end()   { return m_InterlinkMap.end(); }
	std::map<std::string, CInterlinkMapItem>::const_iterator cbegin() { return m_InterlinkMap.cbegin(); }
	std::map<std::string, CInterlinkMapItem>::const_iterator cend()   { return m_InterlinkMap.cend(); }

	// find
	CInterlinkMapItem *FindMapItem(const std::string &);

protected:
	bool Load(const std::string &filename) override;

	// data
	mutable std::mutex m_Mutex;
	std::map<std::string, CInterlinkMapItem> m_InterlinkMap;
};
