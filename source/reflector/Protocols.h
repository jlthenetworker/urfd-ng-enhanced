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

#pragma once

#include <vector>
#include "Protocol.h"

class CProtocols
{
public:
	// destructors
	~CProtocols();

	// initialization
	bool Init(void);
    bool StartMmdvmClient(unsigned instance);
    bool RetireMmdvmClient(unsigned instance);
    bool IsMmdvmSlotRetired(unsigned instance);
    void ReclaimRetiredProtocols(void);



	void Close(void);
	void Lock(void)   { m_Mutex.lock(); }
	bool TryLock(void) { return m_Mutex.try_lock(); }
	void Unlock(void) { m_Mutex.unlock(); }

	// pass-through
	std::list<std::shared_ptr<CProtocol>>::iterator begin() { return m_Protocols.begin(); }
	std::list<std::shared_ptr<CProtocol>>::iterator end()   { return m_Protocols.end(); }

	// Find protocol by type
	CProtocol *FindByType(EProtocol type);

	// the MMDVMClient connections, instance 1 ([MMDVMClient]) to 9; call with the lock held
	std::shared_ptr<class CMMDVMClientProtocol> FindMmdvmClient(unsigned instance);
	std::vector<std::shared_ptr<class CMMDVMClientProtocol>> MmdvmClients(void) const
    {
        std::lock_guard<std::recursive_mutex> lock(m_Mutex);
        return m_Mmdvm;
    }


protected:
	bool initLocked(void);	// Init under m_Mutex
	// data
	mutable std::recursive_mutex m_Mutex;
    std::list<std::shared_ptr<CProtocol>> m_RetiredProtocols;
    std::set<unsigned> m_RetiredSlots;
    std::set<unsigned> m_CompletedRetirements;

	std::list<std::shared_ptr<CProtocol>> m_Protocols;
	std::vector<std::shared_ptr<class CMMDVMClientProtocol>> m_Mmdvm;	// active clients, protected by m_Mutex
};
