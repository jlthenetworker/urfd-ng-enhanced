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

#include <sys/stat.h>
#include <signal.h>
#include <pthread.h>
#include <sysexits.h>

#include "Global.h"
#include "LogBuffer.h"
#include "CurlGet.h"
#include "Plugins.h"

#ifndef UTILITY
////////////////////////////////////////////////////////////////////////////////////////
// global objects

SJsonKeys    g_Keys;
CReflector   g_Reflector;
CGateKeeper  g_GateKeeper;
CConfigure   g_Configure;
CVersion     g_Version(URFD_VERSION_MAJOR, URFD_VERSION_MINOR, URFD_VERSION_REVISION);	// Version.h
CLookupDmr   g_LDid;
CLookupNxdn  g_LNid;
CLookupYsf   g_LYtr;
CTCServer    g_TCServer;
CAdminSocket g_AdminSocket;
CCredentialStore g_Credentials;

////////////////////////////////////////////////////////////////////////////////////////

int main(int argc, char *argv[])
{
	if (argc != 2)
	{
		std::cerr << "No configuration file specified! Usage: " << argv[0] << " /pathname/to/configuration/file" << std::endl;
		return EXIT_FAILURE;
	}

	// a send() to a peer that closed its end returns EPIPE instead of ending urfd,
	// for every send: MSG_NOSIGNAL covers only the calls that pass it, and where a
	// system lacks it the fallback in TCSocket.cpp and SvxAudio.cpp makes it 0
	signal(SIGPIPE, SIG_IGN);

	// Block SIGHUP/SIGTERM/SIGINT/SIGUSR1 before any thread starts, so every thread inherits
	// the mask and only sigwait in main sees them. Blocked only after the start, the
	// threads kept SIGHUP's default action, and one arriving while main was not in
	// sigwait (a second SIGHUP during a reload) ended urfd.
	sigset_t waitset;
	sigemptyset(&waitset);
	sigaddset(&waitset, SIGHUP);
	sigaddset(&waitset, SIGTERM);
	sigaddset(&waitset, SIGINT);
	sigaddset(&waitset, SIGUSR1);
	pthread_sigmask(SIG_BLOCK, &waitset, nullptr);

	// the plugins of [Plugins] are loaded by the first ReadData
	CConfigure::PluginHook = [](CConfigure &cfg, const CIniSections &sections) { return g_Plugins.OnReadData(cfg, sections); };
	if (g_Configure.ReadData(argv[1]))
		return EXIT_FAILURE;

	g_Reflector.SetConfigPath(argv[1]);

	// Install log buffer to capture console output for admin interface
	g_LogBuffer.Install();

	std::cout << "IPv4 binding address is '" << g_Configure.GetString(g_Keys.ip.ipv4bind) << "'" << std::endl;
	// remove pidfile
	const std::string pidpath(g_Configure.GetString(g_Keys.files.pid));
	const std::string callsign(g_Configure.GetString(g_Keys.names.callsign));
	remove(pidpath.c_str());

	// splash
	std::cout << "Starting " << callsign << " " << g_Version << std::endl;
#ifdef NO_DHT
	std::cout << "DHT: not built in (DHT = false in urfd.mk), interlinks need an IP in the interlink file" << std::endl;
#else
	if (g_Configure.GetBoolean(g_Keys.dht.enable))
		std::cout << "DHT: built in, bootstrap " << g_Configure.GetString(g_Keys.names.bootstrap) << std::endl;
	else
		std::cout << "DHT: built in, off ([DHT] Enable = false), interlinks need an IP in the interlink file" << std::endl;
#endif

	// and let it run
	if (g_Reflector.Start())
	{
		std::cout << "Error starting reflector" << std::endl;
		// what did start ends here, while the globals it uses are whole (g_TCServer
		// goes before g_Reflector, the router futures would block in its destructor)
		g_Reflector.Stop();
		CCurlGet::GlobalCleanup();
		// the streams back to the console before the globals and this thread's line
		// buffers go, which the destructors would otherwise still write through
		g_LogBuffer.Uninstall();
		return EXIT_FAILURE;
	}

	std::cout << "Reflector " << callsign << " started and listening" << std::endl;

	// write new pid file
	std::ofstream ofs(pidpath, std::ofstream::out);
	ofs << getpid() << std::endl;
	ofs.close();

	// Reload on SIGHUP, stop on SIGTERM/SIGINT, request service restart on SIGUSR1.
	int exitStatus = EXIT_SUCCESS;
	int sig;
	while (true)
	{
		int rc = sigwait(&waitset, &sig);
		if (rc != 0)
		{
			std::cerr << "sigwait failed: " << strerror(rc) << std::endl;
			break;
		}
		if (sig == SIGHUP)
		{
			std::cout << "SIGHUP received, reloading configuration..." << std::endl;
			std::cout.flush();
			g_Reflector.ReloadConfig(argv[1]);
			std::cout << "Reload complete, resuming..." << std::endl;
		}
		else
		{
			// Keep the normal shutdown path, but let Restart=on-failure
			// distinguish a requested restart from a clean stop.
			if (sig == SIGUSR1)
				exitStatus = EX_TEMPFAIL;
			std::cout << "Signal " << sig << " received, shutting down..." << std::endl;
			break;
		}
	}

	g_Reflector.Stop();
	std::cout << "Reflector stopped" << std::endl;
	g_LogBuffer.Uninstall();

	// Safe here: Stop() has joined the lookup threads, so nothing can still be
	// inside libcurl.
	CCurlGet::GlobalCleanup();

	// done
	return exitStatus;
}

#else  // UTILITY is defined

////////////////////////////////////////////////////////////////////////////////////////
// global objects

SJsonKeys   g_Keys;
CConfigure  g_Configure;
CLookupDmr  g_LDid;
CLookupNxdn g_LNid;
CLookupYsf  g_LYtr;

static void usage(std::ostream &os, const char *name)
{
	os << "\nUsage: " << name << " DATABASE SOURCE ACTION INIFILE\n";
	os << "DATABASE (choose one)\n"
		"    dmr   : The  DmrId <==> Callsign databases.\n"
		"    nxdn  : The NxdnId <==> Callsign databases.\n"
		"    ysf   : The Callsign => Tx/Rx frequency database.\n"
		"SOURCE (choose one)\n"
		"    file  : The file specified by the FilePath ini parameter.\n"
		"    http  : The URL specified by the URL ini parameter.\n"
		"ACTION (choose one)\n"
		"    print : Print all lines from the SOURCE that are syntactically correct.\n"
		"    error : Print only the lines with failed syntax.\n"
		"INIFILE   : an error-free urfd ini file (check it first with inicheck).\n\n"
		"Only the first character of DATABASE, SOURCE and ACTION is read.\n"
        "Example: " << name << " y f e urfd.ini  # Check your YSF Tx/Rx database file specified in urfd.ini for syntax errors.\n\n";
}

enum class Edb { none, dmr, nxdn, ysf };

int main(int argc, char *argv[])
{
	Edb db;
	Eaction action = Eaction::parse;
	Esource source = Esource::http;

	if (5 != argc)
	{
		usage(std::cerr, argv[0]);
		return EXIT_FAILURE;
	}

	switch (argv[1][0])
	{
		case 'd':
		case 'D':
		db = Edb::dmr;
		break;
		case 'n':
		case 'N':
		db = Edb::nxdn;
		break;

		case 'y':
		case 'Y':
		db = Edb::ysf;
		break;

		default:
		std::cout << "Unrecognized DATABASE: " << argv[1];
		db = Edb::none;
		break;
	}

	switch (argv[2][0])
	{
		case 'h':
		case 'H':
		source = Esource::http;
		break;

		case 'f':
		case 'F':
		source = Esource::file;
		break;

		default:
		std::cerr << "Unrecognized SOURCE: " << argv[2] << std::endl;
		db = Edb::none;
		break;
	}

	switch (argv[3][0])
	{
		case 'p':
		case 'P':
		action = Eaction::parse;
		break;

		case 'e':
		case 'E':
		action = Eaction::error_only;
		break;

		default:
		std::cerr << "Unrecognized ACTION: " << argv[3] << std::endl;
		db = Edb::none;
		break;
	}

	if (db == Edb::none)
	{
		usage(std::cerr, argv[0]);
		return EXIT_FAILURE;
	}

	if (g_Configure.ReadData(argv[4]))
		return EXIT_FAILURE;

	switch (db)
	{
		case Edb::dmr:
		g_LDid.Utility(action, source);
		break;

		case Edb::nxdn:
		g_LNid.Utility(action, source);
		break;

		case Edb::ysf:
		g_LYtr.Utility(action, source);
		break;
	}

	return EXIT_SUCCESS;
}
#endif
