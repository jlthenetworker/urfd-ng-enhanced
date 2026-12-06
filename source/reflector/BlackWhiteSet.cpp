//
//  ccallsignlist.cpp
//  m17ref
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

#include <iostream>
#include <algorithm>
#include <cctype>
#include <cerrno>
#include <climits>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <unistd.h>
#include <sys/stat.h>
#include <sstream>

#include "BlackWhiteSet.h"

////////////////////////////////////////////////////////////////////////////////////////
// file io

bool CBlackWhiteSet::ParseLine(const std::string &line, std::string &callsign, std::string &note)
{
	std::string l(line);
	Trim(l);
	l.erase(0, std::min(l.find_first_not_of(" ,\t"), l.size()));	// leading separators too, as strtok skipped them
	if ( l.empty() || l[0] == '#' )
		return false;

	// the 1st token is the callsign, the rest of the line its note: one # before it
	// (the admin page writes "N0CALL<tab># note") and the spaces around it dropped
	const size_t c = std::min(l.find_first_of(" ,\t"), l.size());
	callsign = l.substr(0, c);
	TrimUpper(callsign);
	note.clear();
	size_t n = l.find_first_not_of(" ,\t", c);
	if ( n != std::string::npos && l[n] == '#' )
		n = l.find_first_not_of(" \t", n + 1);
	if ( n != std::string::npos )
		note = l.substr(n);
	return ! callsign.empty();
}

// the file is read without the list's lock, under m_FileMutex (ListFile.h)
bool CBlackWhiteSet::Load(const std::string &filename)
{
	const SFileStamp stamp = SFileStamp::Of(filename);
	std::string content;
	if ( ! ReadWholeFile(filename, content) )
	{
		// read again when it is there or changes; the list in force stays. A whitelist that is
		// there but was never read (wrong owner, say) does not let everybody in; one that is
		// gone is no whitelist
		const int err = errno;
		const bool there = err != ENOENT;
		const bool neverRead = ! WasLoaded();
		std::cout << "Gatekeeper cannot read " << filename << ": " << strerror(err) << std::endl;
		if ( there && neverRead )
			std::cerr << "ERROR: " << filename << " is not in force: " << (m_IsWhitelist ? "the whitelist admits nobody" : "the blacklist blocks nobody") << " until it can be read" << std::endl;
		if ( neverRead )
		{
			std::lock_guard<std::mutex> lock(m_Mutex);
			m_Unreadable = there;
		}
		Missing(filename);
		return false;
	}
	Take(content, filename, stamp);
	return true;
}

// the list in force from the content of the file, as it had that stamp
void CBlackWhiteSet::Take(const std::string &content, const std::string &filename, const SFileStamp &stamp)
{
	std::map<std::string, std::string> callsigns;
	std::istringstream lines(content);
	std::string line, cs, note;
	while ( std::getline(lines, line) )
	{
		if ( ! ParseLine(line, cs, note) )
			continue;
		if ( ! callsigns.emplace(cs, note).second )
			std::cerr << "Duplicate " << cs << " in " << filename << " will be ignored." << std::endl;
	}

	const size_t n = callsigns.size();
	{
		std::vector<std::string> wildcards;
		for ( const auto &e : callsigns )
			if ( e.first.find('*') != std::string::npos )
				wildcards.push_back(e.first);
		std::lock_guard<std::mutex> lock(m_Mutex);
		m_Notes.swap(callsigns);
		m_Wildcards.swap(wildcards);
		m_Unreadable = false;
	}
	Loaded(filename, stamp);
	std::cout << "Gatekeeper loaded " << n << " lines from " << filename <<  std::endl;
}

////////////////////////////////////////////////////////////////////////////////////////
// compare

bool CBlackWhiteSet::IsMatched(const std::string &cs) const
{
	// an entry without a * is the callsign, else a * first matches everybody and one
	// later the callsigns that start with the part before it
	if ( m_Notes.count(cs) )	// a callsign has no *: only an entry without one is found
		return true;
	for ( const auto &item : m_Wildcards )
	{
		const auto pos = item.find('*');	// 0: MatchesEverybody
		if ( 0 == item.compare(0, pos, cs, 0, pos) )
			return true;
	}
	return false;
}

bool CBlackWhiteSet::Admits(const std::string &cs) const
{
	std::lock_guard<std::mutex> lock(m_Mutex);
	if ( m_Unreadable )
		return false;	// a whitelist that could not be read admits nobody
	return m_Notes.empty() || IsMatched(cs);
}

bool CBlackWhiteSet::Blocks(const std::string &cs) const
{
	std::lock_guard<std::mutex> lock(m_Mutex);
	return IsMatched(cs);
}

////////////////////////////////////////////////////////////////////////////////////////
// the admin page

std::vector<std::pair<std::string, std::string>> CBlackWhiteSet::GetEntries(void) const
{
	std::lock_guard<std::mutex> lock(m_Mutex);
	return std::vector<std::pair<std::string, std::string>>(m_Notes.begin(), m_Notes.end());
}

bool CBlackWhiteSet::IsUnreadable(void) const
{
	std::lock_guard<std::mutex> lock(m_Mutex);
	return m_Unreadable;
}

bool CBlackWhiteSet::AdmitsAll(void) const
{
	std::lock_guard<std::mutex> lock(m_Mutex);
	if ( m_Unreadable )
		return false;
	if ( m_Notes.empty() )
		return true;
	for ( const auto &item : m_Wildcards )
		if ( MatchesEverybody(item) )
			return true;
	return false;
}

std::string CBlackWhiteSet::Add(const std::string &callsign, const std::string &note, bool *wasOpen, bool *isOpen)
{
	return Rewrite(callsign, &note, wasOpen, isOpen);
}

std::string CBlackWhiteSet::Remove(const std::string &callsign, bool *wasOpen, bool *isOpen)
{
	return Rewrite(callsign, nullptr, wasOpen, isOpen);
}

// the file again with the callsign's lines dropped (addNote null) or one line added;
// comments and the other lines stay as they are, then the list is loaded from it
std::string CBlackWhiteSet::Rewrite(const std::string &callsign, const std::string *addNote, bool *wasOpen, bool *isOpen)
{
	std::lock_guard<std::mutex> file(m_FileMutex);
	const std::string filename(GetFilename());	// a link is followed by the reading and by ReplaceFile
	if ( filename.empty() )
		return "no file configured";

	// the lines as they are; a missing file is an empty one only while no list is in force
	// (one deleted after it was loaded stays in force until a restart: a new file with one
	// entry must not replace it unseen)
	struct stat st;
	const bool exists = 0 == ::stat(filename.c_str(), &st);
	if ( ! exists && errno != ENOENT )
		return "cannot read " + filename + ": " + strerror(errno);
	bool inForce;
	{
		std::lock_guard<std::mutex> lock(m_Mutex);
		inForce = ! m_Notes.empty();
	}
	if ( ! exists && inForce )
		return filename + " is not there, the list in force was loaded before: put the file back or restart urfd";
	std::string original, content;	// the file as it is, as it will be
	bool found = false, crlf = false;
	if ( exists )
	{
		if ( ! ReadWholeFile(filename, original) )
			return "cannot read " + filename + ": " + strerror(errno);
		std::istringstream lines(original);
		std::string line, cs, note;
		while ( std::getline(lines, line) )
		{
			crlf = crlf || (! line.empty() && line.back() == '\r');	// a new line ends like the file's
			if ( ParseLine(line, cs, note) && cs == callsign )
			{
				found = true;
				if ( ! addNote )
					continue;	// removed
			}
			content += line + '\n';
		}
	}

	// already listed or not listed (the poll loads a file changed by hand within 30 s)
	if ( addNote ? found : ! found )
		return callsign + (found ? " is already listed" : " is not listed") + " in " + filename;
	if ( addNote )
		content += (addNote->empty() ? callsign : callsign + "\t# " + *addNote) + (crlf ? "\r\n" : "\n");

	// never written in place: the list in force must not come from a file cut short
	const std::string err = ReplaceFile(filename, content, false);
	if ( ! err.empty() )
		return err;
	if ( wasOpen )
		*wasOpen = AdmitsAll();
	Take(content, filename, SFileStamp::Of(filename));
	if ( isOpen )
		*isOpen = AdmitsAll();
	return "";
}
