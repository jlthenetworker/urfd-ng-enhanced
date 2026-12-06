//  Copyright © 2023 Thomas A. Early N7TAE.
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

#include <cstdint>
#include <iostream>

// the version of urfd, g_Version (Main.cpp); a plugin (Plugin.h) is built for exactly this one.
// The major byte should only change if the interlink packet changes! [URF] InterlinkVersion = 3 still announces 3
#define URFD_VERSION_MAJOR    4
#define URFD_VERSION_MINOR    43
#define URFD_VERSION_REVISION 6
// the firmware an MMDVMClient link reports without [MMDVMClient] Firmware (and config/urfd.ini names)
#define URFD_DEFAULT_FIRMWARE "20261108_URFD"

class CVersion
{
public:
	// constructors
	CVersion();
	CVersion(uint8_t maj, uint8_t min, uint8_t rev);

	// get
	int GetMajor(void) const;
	int GetMinor(void) const;
	int GetRevision(void) const;
	int GetVersion(void) const;

	// set
	void Set(uint8_t, uint8_t, uint8_t);

	// comparison operators
	bool operator ==(const CVersion &v) const;
	bool operator !=(const CVersion &v) const;
	bool operator >=(const CVersion &v) const;
	bool operator <=(const CVersion &v) const;
	bool operator  >(const CVersion &v) const;
	bool operator  <(const CVersion &v) const;

	// output
	friend std::ostream &operator <<(std::ostream &os, const CVersion &v);


protected:
	// data
	int version;
};
