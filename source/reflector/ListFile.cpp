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

#include <cerrno>
#include <climits>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <unistd.h>
#include <sys/stat.h>
#include <iostream>
#include <sstream>

#include "ListFile.h"

bool ReadWholeFile(const std::string &path, std::string &content)
{
	content.clear();
	const int fd = ::open(path.c_str(), O_RDONLY | O_CLOEXEC);
	if ( fd < 0 )
		return false;
	char buf[4096];
	ssize_t n;
	while ( (n = ::read(fd, buf, sizeof(buf))) != 0 )
	{
		if ( n < 0 && errno == EINTR )
			continue;
		if ( n < 0 )
		{
			const int err = errno;
			::close(fd);
			errno = err;
			return false;
		}
		content.append(buf, size_t(n));
	}
	::close(fd);
	return true;
}

// the whole content to an open file, synced to the disk; closes it, false and errno on failure
static bool WriteFd(int fd, const std::string &content)
{
	size_t done = 0;
	bool ok = true;
	while ( ok && done < content.size() )
	{
		const ssize_t n = ::write(fd, content.data() + done, content.size() - done);
		if ( n > 0 )
			done += size_t(n);
		else if ( n < 0 && errno == EINTR )
			continue;
		else
		{
			if ( n == 0 )
				errno = EIO;	// nothing written and no error said
			ok = false;
		}
	}
	// a file system without fsync (some FUSE and network ones) does not fail the write
	ok = ok && (0 == ::fsync(fd) || errno == EINVAL || errno == ENOTSUP || errno == EROFS);
	const int err = errno;
	if ( 0 != ::close(fd) )
		return false;
	errno = err;
	return ok;
}

std::string ReplaceFile(const std::string &path, const std::string &content, bool inPlace)
{
	// a link stays a link: the file it points to is the one replaced
	std::string target(path);
	char real[PATH_MAX];
	if ( ::realpath(path.c_str(), real) )
		target = real;
	struct stat st;
	const bool exists = 0 == ::stat(target.c_str(), &st);

	// a copy next to it, with the mode and owner of the file it replaces, renamed over it
	std::string tmp(target + ".urfd-tmp-XXXXXX");
	const int fd = ::mkstemp(&tmp[0]);
	if ( fd >= 0 )
	{
		// only root may give a file away, else it stays ours
		if ( exists && ::fchown(fd, st.st_uid, st.st_gid) != 0 && ::fchown(fd, uid_t(-1), st.st_gid) != 0 ) {}	// the group, if it may
		if ( ::fchmod(fd, exists ? (st.st_mode & 07777) : 0644) != 0 ) {}
		if ( ! WriteFd(fd, content) )
		{
			// the copy could not be written (a full disk): the file stays as it is
			const std::string err(strerror(errno));
			::unlink(tmp.c_str());
			return "cannot write " + path + ": " + err;
		}
		if ( 0 == ::rename(tmp.c_str(), target.c_str()) )
			return "";
		const std::string err(strerror(errno));
		::unlink(tmp.c_str());
		if ( ! inPlace )
			return "cannot replace " + path + ": " + err + " (urfd needs write access to its directory, a file mounted on its own cannot be changed here)";
	}
	else if ( ! inPlace )
		return "cannot write next to " + path + ": " + strerror(errno) + " (urfd needs write access to its directory)";

	// in place (urfd.ini mounted on its own): a write that fails half done leaves it broken
	const int ifd = ::open(target.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, exists ? (st.st_mode & 07777) : 0644);
	if ( ifd < 0 )
		return "cannot write " + path + ": " + strerror(errno);
	if ( ! WriteFd(ifd, content) )
		return "cannot write " + path + ": " + strerror(errno) + ", it may be cut short now: check it";
	return "";
}

std::mutex &IniFileMutex(void)
{
	static std::mutex m;
	return m;
}

bool ReadIniLines(const std::string &path, std::vector<std::string> &lines)
{
	lines.clear();
	std::string content;
	if ( ! ReadWholeFile(path, content) )
	{
		std::cerr << "cannot read " << path << ": " << strerror(errno) << std::endl;
		return false;
	}
	std::istringstream in(content);
	std::string line;
	while ( std::getline(in, line) )
		lines.push_back(line);
	return true;
}

bool WriteIniLines(const std::string &path, const std::vector<std::string> &lines)
{
	std::string content;
	for ( const auto &l : lines )
		content += l + '\n';
	const std::string err = ReplaceFile(path, content, true);
	if ( ! err.empty() )
		std::cerr << err << std::endl;
	return err.empty();
}

bool SetIniKey(const std::string &path, const std::string &section, const std::string &key, const std::string *value, const std::string &alias)
{
	if ( path.empty() )
		return false;
	// one line each: a line break or another control character would write lines of its own
	for ( const std::string *t : { &key, &alias, value } )
		if ( t )
			for ( unsigned char c : *t )
				if ( c < 0x20 || c == 0x7f )
					return false;
	std::lock_guard<std::mutex> lock(IniFileMutex());
	std::vector<std::string> lines;
	if ( ! ReadIniLines(path, lines) )
		return false;

	// the lines of the key (or its alias) in the section: all removed, or the first set and
	// the others removed
	const std::string header("[" + section + "]");
	bool inSection = false, set = false, changed = false;
	int sectionPos = -1, lastKeyPos = -1;
	for ( size_t i = 0; i < lines.size(); )
	{
		std::string line(lines[i]);
		CListFile::Trim(line);
		if ( ! line.empty() && line[0] == '[' )
		{
			if ( inSection )
				break;	// the next section
			if ( 0 == line.compare(0, header.size(), header) )
			{
				inSection = true;
				sectionPos = int(i);
			}
			i++;
			continue;
		}
		// comments may contain '=' too ("# RequireAuth = false")
		const auto eq = line.find('=');
		if ( ! inSection || line.empty() || line[0] == '#' || line[0] == ';' || eq == std::string::npos )
		{
			i++;
			continue;
		}
		std::string k(line.substr(0, eq));
		CListFile::Trim(k);
		if ( k == key || ( ! alias.empty() && k == alias ) )
		{
			changed = true;
			if ( value && ! set )
			{
				lines[i] = key + " = " + *value;
				set = true;
				lastKeyPos = int(i++);
			}
			else
				lines.erase(lines.begin() + i);
			continue;
		}
		lastKeyPos = int(i++);
	}
	if ( value && ! set )
	{
		if ( sectionPos < 0 )
		{
			lines.push_back("");
			lines.push_back(header);
			sectionPos = int(lines.size()) - 1;
		}
		lines.insert(lines.begin() + (lastKeyPos >= 0 ? lastKeyPos + 1 : sectionPos + 1), key + " = " + *value);
		changed = true;
	}
	return ! changed || WriteIniLines(path, lines);	// not in the file (any more): nothing to write
}
