//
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

#include <map>
#include <string>
#include <vector>
#include <utility>
#include <mutex>

#include "ListFile.h"

////////////////////////////////////////////////////////////////////////////////////////
// class

class CBlackWhiteSet : public CListFile
{
public:
	explicit CBlackWhiteSet(bool whitelist) : m_IsWhitelist(whitelist) {}

	// the gatekeeper's checks, they lock themselves: as a whitelist (empty: everybody),
	// as a blacklist
	bool Admits(const std::string &callsign) const;
	bool Blocks(const std::string &callsign) const;

	// the admin page: the entries with their notes, and changes written to the file
	// (other lines and comments stay); an empty string means done, else the error
	std::vector<std::pair<std::string, std::string>> GetEntries(void) const;
	bool AdmitsAll(void) const;	// as a whitelist: empty, or a * that matches everybody
	bool IsUnreadable(void) const;	// there but never read: as a whitelist it admits nobody, as a blacklist it blocks nobody
	// wasOpen, isOpen: AdmitsAll before and after the change
	std::string Add(const std::string &callsign, const std::string &note, bool *wasOpen = nullptr, bool *isOpen = nullptr);
	std::string Remove(const std::string &callsign, bool *wasOpen = nullptr, bool *isOpen = nullptr);

protected:
	bool IsMatched(const std::string &) const;	// under m_Mutex
	// the callsign (upper case) and its note of a line, false for an empty line or a comment;
	// loading and changing the file read the lines the same way
	static bool ParseLine(const std::string &line, std::string &callsign, std::string &note);
	bool Load(const std::string &filename) override;
	void Take(const std::string &content, const std::string &filename, const SFileStamp &stamp);
	// the one rule for that: an entry that starts with * matches every callsign
	static bool MatchesEverybody(const std::string &entry) { return ! entry.empty() && entry[0] == '*'; }
	std::string Rewrite(const std::string &callsign, const std::string *addNote, bool *wasOpen, bool *isOpen);

	// data
	mutable std::mutex  m_Mutex;		// the list
	std::map<std::string, std::string> m_Notes;	// every entry -> its note (the rest of its line); the ones without a * are looked up here
	std::vector<std::string> m_Wildcards;		// the entries with a *, compared one by one
	const bool m_IsWhitelist;
	bool m_Unreadable = false;					// there but never read (see IsUnreadable)
};
