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
#ifdef __linux__
#include <sys/xattr.h>
#endif
#include <iostream>
#include <sstream>

#include "ListFile.h"

bool ReadWholeFile(const std::string &path, std::string &content, SFileStamp *regularStamp)
{
	content.clear();
	const int fd = ::open(path.c_str(), O_RDONLY | O_CLOEXEC | (regularStamp ? O_NONBLOCK : 0));
	if ( fd < 0 )
		return false;
	if ( regularStamp )
	{
		struct stat st;
		const int err = ::fstat(fd, &st) ? errno : (S_ISREG(st.st_mode) ? 0 : EINVAL);
		if ( err )
		{
			::close(fd);
			errno = err;
			return false;
		}
		*regularStamp = SFileStamp::Of(st);
	}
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

namespace
{
struct SAccessAcl
{
	enum { absent, unsupported, present } state = absent;
	std::vector<char> bytes;
};

struct SReplacementMetadata
{
	struct stat original {};
	SAccessAcl acl;
	SFileStamp written;
};

#ifdef __linux__
constexpr char AccessAclName[] = "system.posix_acl_access";

bool ReadAccessAcl(int fd, SAccessAcl &acl)
{
	const auto size = ::fgetxattr(fd, AccessAclName, nullptr, 0);
	if ( size < 0 )
	{
		if ( errno != ENODATA && errno != ENOTSUP )
			return false;
		acl.state = errno == ENODATA ? SAccessAcl::absent : SAccessAcl::unsupported;
		acl.bytes.clear();
		return true;
	}
	acl.state = SAccessAcl::present;
	acl.bytes.resize(size);
	const auto read = ::fgetxattr(fd, AccessAclName, acl.bytes.data(), acl.bytes.size());
	if ( read < 0 )
		return false;
	if ( read != size )
	{
		errno = EIO;
		return false;
	}
	return true;
}
#else
bool ReadAccessAcl(int, SAccessAcl &)
{
	// Do not replace a file when we cannot check its ACL.
	errno = ENOTSUP;
	return false;
}
#endif

bool PreserveMetadata(int fd, SReplacementMetadata &metadata)
{
	struct stat temp;
	SAccessAcl acl;
	if ( ::fstat(fd, &temp) || ! ReadAccessAcl(fd, acl) )
		return false;
	const auto &original = metadata.original;
	if ( temp.st_dev != original.st_dev ||
		(acl.state == SAccessAcl::unsupported) != (metadata.acl.state == SAccessAcl::unsupported) )
	{
		errno = EIO; // ENOTSUP is safe only when both files have the same ACL support.
		return false;
	}
	if ( (temp.st_uid != original.st_uid || temp.st_gid != original.st_gid) && ::fchown(fd, original.st_uid, original.st_gid) )
		return false;
	const auto mode = original.st_mode & 07777;
#ifdef __linux__
	// mkstemp can inherit a default ACL with an empty mask. Remove it before
	// chmod can grant access through it, even if the original has no ACL.
	if ( acl.state == SAccessAcl::present && ::fremovexattr(fd, AccessAclName) )
		return false;
	if ( metadata.acl.state == SAccessAcl::present )
	{
		// The ACL will set the group mode bits from its mask. Until then, do
		// not use the mask as permissions for the owning group itself.
		if ( ::fchmod(fd, mode & ~0070) || ::fsetxattr(fd, AccessAclName, metadata.acl.bytes.data(), metadata.acl.bytes.size(), 0) )
			return false;
	}
	else
#endif
	if ( ::fchmod(fd, mode) )
		return false;
	if ( ::fstat(fd, &temp) || ! ReadAccessAcl(fd, acl) )
		return false;
	if ( temp.st_uid != original.st_uid || temp.st_gid != original.st_gid || (temp.st_mode & 07777) != mode ||
		acl.state != metadata.acl.state || acl.bytes != metadata.acl.bytes )
	{
		errno = EIO; // e.g. the filesystem silently cleared a set-ID bit
		return false;
	}
	metadata.written = SFileStamp::Of(temp);
	return true;
}

bool IsSameRegularFile(const std::string &path, const SFileStamp &stamp)
{
	struct stat st;
	return 0 == ::lstat(path.c_str(), &st) && S_ISREG(st.st_mode) && !(stamp != SFileStamp::Of(st));
}
}

// The whole content to an open file, synced to the disk; closes it, false and errno on failure.
// Strict replacements restore metadata after writing (writes may clear set-ID bits).
static bool WriteFd(int fd, const std::string &content, SReplacementMetadata *metadata = nullptr)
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
	ok = ok && (! metadata || PreserveMetadata(fd, *metadata));
	// a file system without fsync (some FUSE and network ones) does not fail the write
	ok = ok && (0 == ::fsync(fd) || errno == EINVAL || errno == ENOTSUP || errno == EROFS);
	const int err = errno;
	if ( 0 != ::close(fd) )
		return false;
	errno = err;
	return ok;
}

std::string ReplaceFile(const std::string &path, const std::string &content, bool inPlace, const SFileStamp *expected)
{
	// a link stays a link: the file it points to is the one replaced
	std::string target(path);
	char real[PATH_MAX];
	if ( ::realpath(path.c_str(), real) )
		target = real;
	struct stat st;
	const bool exists = 0 == ::stat(target.c_str(), &st);
	SReplacementMetadata metadata;
	if ( expected )
	{
		inPlace = false;
		if ( ! exists || ! S_ISREG(st.st_mode) || *expected != SFileStamp::Of(st) )
			return "file changed: " + path;
		const int original = ::open(target.c_str(), O_RDONLY | O_CLOEXEC | O_NONBLOCK | O_NOFOLLOW);
		if ( original < 0 )
			return "cannot open original file: " + path;
		const bool ok = 0 == ::fstat(original, &metadata.original) && S_ISREG(metadata.original.st_mode) &&
			! (*expected != SFileStamp::Of(metadata.original)) && ReadAccessAcl(original, metadata.acl);
		if ( ::close(original) || ! ok )
			return "cannot read original file metadata: " + path;
	}

	// a copy next to it, with the mode and owner of the file it replaces, renamed over it
	std::string tmp(target + ".urfd-tmp-XXXXXX");
	const int fd = ::mkstemp(&tmp[0]);
	if ( fd >= 0 )
	{
		if ( ! expected )
		{
			// Keep the legacy best-effort metadata behavior for other callers.
			if ( exists && ::fchown(fd, st.st_uid, st.st_gid) != 0 && ::fchown(fd, uid_t(-1), st.st_gid) != 0 ) {}
			if ( ::fchmod(fd, exists ? (st.st_mode & 07777) : 0644) != 0 ) {}
		}
		if ( ! WriteFd(fd, content, expected ? &metadata : nullptr) )
		{
			// the copy could not be written (a full disk): the file stays as it is
			const std::string err(strerror(errno));
			::unlink(tmp.c_str());
			return "cannot write " + path + ": " + err;
		}
		// Re-resolve the configured path: two different names may refer to the
		// same inode, but rename affects only the selected directory entry.
		// These checks are not atomic with rename; independent writers must not overlap.
		char current[PATH_MAX];
		if ( expected && (*expected != SFileStamp::Of(path) || ! IsSameRegularFile(target, *expected) ||
			! IsSameRegularFile(tmp, metadata.written) || ! ::realpath(path.c_str(), current) || target != current) )
		{
			::unlink(tmp.c_str());
			return "file changed: " + path;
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
