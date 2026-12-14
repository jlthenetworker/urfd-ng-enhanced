// urfd -- The universal reflector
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

#include <cctype>
#include <cstdint>
#include <mutex>
#include <string>
#include <vector>
#include <sys/types.h>
#include <sys/stat.h>

// what tells that a list file changed: its time in ns, its size, its inode (an editor or
// the admin page that saves by rename) and its ctime (a chmod or chown that makes it
// readable). Taken before the file is read, so a change made while it is read gives
// another stamp and a reload after
struct SFileStamp
{
	bool    valid = false;
	int64_t ns = 0;
	int64_t cns = 0;
	off_t   size = 0;
	ino_t   ino = 0;
	dev_t   dev = 0;

	static SFileStamp Of(const std::string &path)
	{
		struct stat st;
		if ( path.empty() || ::stat(path.c_str(), &st) != 0 )
			return {};
		return Of(st);
	}

	static SFileStamp Of(const struct stat &st)
	{
		SFileStamp s;
#ifdef __APPLE__
		s.ns = int64_t(st.st_mtimespec.tv_sec) * 1000000000 + st.st_mtimespec.tv_nsec;
		s.cns = int64_t(st.st_ctimespec.tv_sec) * 1000000000 + st.st_ctimespec.tv_nsec;
#else
		s.ns = int64_t(st.st_mtim.tv_sec) * 1000000000 + st.st_mtim.tv_nsec;
		s.cns = int64_t(st.st_ctim.tv_sec) * 1000000000 + st.st_ctim.tv_nsec;
#endif
		s.size = st.st_size;
		s.ino = st.st_ino;
		s.dev = st.st_dev;
		s.valid = true;
		return s;
	}

	bool operator!=(const SFileStamp &o) const { return valid != o.valid || ns != o.ns || cns != o.cns || size != o.size || ino != o.ino || dev != o.dev; }
};

// at most that many characters of a UTF-8 text, cut between two of its sequences
inline std::string CutUtf8(const std::string &s, size_t chars)
{
	size_t pos = 0;
	for ( size_t n = 0; pos < s.size() && n < chars; n++ )
		do pos++; while ( pos < s.size() && 0x80 == (0xC0 & (unsigned char)s[pos]) );
	return s.substr(0, pos);
}

// a whole file read with read(2), so that a read error is told and not taken for its end
// (as an ifstream can); false with errno set. With regularStamp, read only a regular
// file and record the stamp of the open file before reading.
bool ReadWholeFile(const std::string &path, std::string &content, SFileStamp *regularStamp = nullptr);

// a file replaced by a copy written next to it and renamed over it (owner, mode and a link
// kept), so it is never seen half written and a failed write leaves it as it was. With
// inPlace, where that cannot be (a file mounted on its own, a directory urfd may not write)
// it is written in place instead. With expected, require the same existing regular file,
// verify its owner, mode and access ACL are preserved, and forbid in-place writes.
// The caller must coordinate writers: the pre-rename checks are not an atomic CAS.
// An empty string means done, else the error.
std::string ReplaceFile(const std::string &path, const std::string &content, bool inPlace, const SFileStamp *expected = nullptr);

// urfd.ini changed by urfd itself (users of the admin page, the CallingHome hash): one change
// at a time in this process (hold IniFileMutex() from the read to the write), read and written
// back whole; errors are logged
std::mutex &IniFileMutex(void);
bool ReadIniLines(const std::string &path, std::vector<std::string> &lines);
bool WriteIniLines(const std::string &path, const std::vector<std::string> &lines);

// "key = value" in [section] of urfd.ini set (its first line updated, else one added after the
// section's last key, the section added when missing), or removed with value null; lines of
// the key or of alias (another name of it) beyond that are removed. true when written or
// nothing was to be written, false for a control character in it. Takes IniFileMutex() itself
bool SetIniKey(const std::string &path, const std::string &section, const std::string &key, const std::string *value, const std::string &alias = "");

// a list the gatekeeper reads from a file (white-, blacklist, interlinks): loaded on start,
// on SIGHUP and when the file changed. The file is read without the list's own lock, so
// a check of the list never waits for the disk; loads (and the admin page's changes) run
// one at a time under m_FileMutex. A deleted file keeps the list in force until a restart
class CListFile
{
public:
	virtual ~CListFile() {}

	// on start and on SIGHUP, at the path urfd.ini has
	bool LoadFromFile(const std::string &filename)
	{
		std::lock_guard<std::mutex> file(m_FileMutex);
		return Load(filename);
	}

	// when the file changed (asked again under the lock: a change of the admin page
	// in between has loaded it already)
	bool ReloadFromFile(void)
	{
		std::lock_guard<std::mutex> file(m_FileMutex);
		const std::string filename(GetFilename());
		return ! filename.empty() && NeedReload() && Load(filename);
	}

	bool NeedReload(void) const
	{
		std::string filename;
		SFileStamp loaded;
		{
			std::lock_guard<std::mutex> lock(m_StateMutex);
			filename = m_Filename;
			loaded = m_Stamp;
		}
		// there and changed, or gone since it was there (a whitelist that could not be read)
		const SFileStamp stamp = SFileStamp::Of(filename);
		return stamp != loaded && (stamp.valid || loaded.valid);
	}

	// a line without the spaces around it
	static void Trim(std::string &s)
	{
		const size_t b = s.find_first_not_of(" \t\r");
		s.erase(0, b == std::string::npos ? s.size() : b);
		s.erase(s.find_last_not_of(" \t\r") + 1);
	}

	// and in upper case, as callsigns are compared
	static void TrimUpper(std::string &s)
	{
		Trim(s);
		for ( auto &c : s )
			c = std::toupper(static_cast<unsigned char>(c));
	}

	std::string GetFilename(void) const
	{
		std::lock_guard<std::mutex> lock(m_StateMutex);
		return m_Filename;
	}

protected:
	// reads the file into the list, under m_FileMutex; calls Loaded or Missing
	virtual bool Load(const std::string &filename) = 0;

	void Loaded(const std::string &filename, const SFileStamp &stamp)
	{
		std::lock_guard<std::mutex> lock(m_StateMutex);
		m_Filename = filename;
		m_WasLoaded = true;
		m_Stamp = stamp;
	}

	bool WasLoaded(void) const
	{
		std::lock_guard<std::mutex> lock(m_StateMutex);
		return m_WasLoaded;
	}

	// a file missing or unreadable: the one to wait for (the poll loads it once it is there or
	// changed), or for the admin page to create; the list in force stays
	void Missing(const std::string &filename)
	{
		std::lock_guard<std::mutex> lock(m_StateMutex);
		m_Filename = filename;
		m_Stamp = SFileStamp::Of(filename);	// unreadable: read again when it changes, not every poll
	}

	std::mutex m_FileMutex;

private:
	mutable std::mutex m_StateMutex;
	std::string m_Filename;		// the file watched, read and changed
	bool        m_WasLoaded = false;
	SFileStamp  m_Stamp;
};
