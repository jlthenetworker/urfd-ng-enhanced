/*
 *   Copyright (c) 2023 by Thomas A. Early N7TAE
 *
 *   This program is free software; you can redistribute it and/or modify
 *   it under the terms of the GNU General Public License as published by
 *   the Free Software Foundation; either version 2 of the License, or
 *   (at your option) any later version.
 *
 *   This program is distributed in the hope that it will be useful,
 *   but WITHOUT ANY WARRANTY; without even the implied warranty of
 *   MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 *   GNU General Public License for more details.
 *
 *   You should have received a copy of the GNU General Public License
 *   along with this program; if not, write to the Free Software
 *   Foundation, Inc., 675 Mass Ave, Cambridge, MA 02139, USA.
 */

#include <string>

#pragma once

// where the configuration keeps a module's talkgroup ([Modules] TG<M> = <number>)
inline std::string ModuleTGKey(char module) { return std::string("ModuleTG") + module; }
// [Modules] Protocols<M>: the protocols module M is open to, as written there
inline std::string ModuleProtocolsKey(char module) { return std::string("ModuleProtocols") + module; }
// [Modules] HideUnlisted: the modules whose talkers without an ID database entry are not shown
inline const std::string ModuleHideUnlistedKey = "ModuleHideUnlisted";

// configuration key names
struct SJsonKeys {
	struct DCS { const std::string port, enable, peercallsign; }
	dcs { "DCSPort", "DCSEnable", "DCSPeerCallsign" };

	struct PORTENABLE { const std::string port, enable; }
	dextra { "DExtraPort", "DExtraEnable" },
	dmrplus { "DMRPlusPort", "DMRPlusEnable" },
	dplus { "DPlusPort", "DPlusEnable" };

	struct M17 { const std::string port, enable, callsign; }
	m17 { "M17Port", "M17Enable", "M17Callsign" };

	struct URF { const std::string port, enable, interlinkversion; }
	urf { "URFPort", "URFEnable", "URFInterlinkVersion" };

	struct G3 { const std::string enable; }
	g3 { "G3Enable" };

	struct XLXPEER { const std::string enable, port, peercallsign; }
	xlxpeer { "bmEnable", "bmPort", "bmPeerCallsign" };

	struct MMDVM { const std::string port, fallbackdmrid, enable, requireauth, dynamictimeout, autolinkmod; }
	mmdvm { "MMDVMPort", "mmdvmFallbackDmrId", "MMDVMEnable", "mmdvmRequireAuth", "mmdvmDynamicTimeout", "mmdvmAutoLinkModule" };

	struct NAMES { const std::string callsign, bootstrap, url, email, country, sponsor; }
	names { "Callsign", "bootstrap", "DashboardUrl", "SysopEmail", "Country", "Sponsor" };

	struct IP { const std::string ipv4bind, ipv4address, ipv6bind, ipv6address, ipv4fixed, ipv6fixed, checkurl, checkinterval; }
	ip { "ipv4bind", "IPv4Address", "ipv6bind", "IPv6Address", "IPv4Fixed", "IPv6Fixed", "IPCheckUrl", "IPCheckInterval" };

	struct TC { const std::string port, bind, modules, password, automatic; }
	tc { "tcport", "tcbind", "TranscodedModules", "tcpassword", "tcauto" };

	struct MODULES { const std::string modules, descriptor[26]; }
	modules { "Modules",
		"DescriptionA", "DescriptionB", "DescriptionC", "DescriptionD", "DescriptionE", "DescriptionF", "DescriptionG", "DescriptionH", "DescriptionI", "DescriptionJ", "DescriptionK", "DescriptionL", "DescriptionM", "DescriptionN", "DescriptionO", "DescriptionP", "DescriptionQ", "DescriptionR", "DescriptionS", "DescriptionT", "DescriptionU", "DescriptionV", "DescriptionW", "DescriptionX", "DescriptionY", "DescriptionZ" };

	struct USRP { const std::string enable, ip, txport, rxport, module, callsign, filepath, rxgain, txgain; }
	usrp { "usrpEnable", "usrpIpAddress", "urspTxPort", "usrpRxPort", "usrpModule", "usrpCallsign", "usrpFilePath", "usrpRxGain", "usrpTxGain" };

	struct P25NXDN { const std::string port, autolinkmod, reflectorid, enable; }
	p25 { "P25Port",  "P25AutolinkMod",   "P25ReflectorID",  "P25Enable" };

	struct NXDN { const std::string port, autolinkmod, reflectorid, enable, fallbacknxdnid, moduledstidbase; }
	nxdn { "NXDNPort", "NXDNAutolinkMod", "NXDNReflectorID", "NXDNEnable", "NXDNFallbackNxdnId", "NXDNModuleDstIdBase" };

	struct YSF { const std::string port, autolinkmod, enabledgid, defaulttxfreq, defaultrxfreq, enable;
		struct YSLREG { const std::string id, name, description; } ysfreflectordb; }
	ysf { "YSFPort", "YSFAutoLinkMod", "YSFEnableDGID", "YSFDefaultTxFreq", "YSFDefaultRxFreq", "YSFEnable",
		{ "ysfrefdbid", "ysfrefdbname", "ysfrefdbdesc" } };

	struct DB { const std::string url, mode, refreshmin, filepath; }
	dmriddb   {  "dmrIdDbUrl",  "dmrIdDbMode",  "dmrIdDbRefresh",  "dmrIdDbFilePath" },
	nxdniddb  { "nxdnIdDbUrl", "nxdnIdDbMode", "nxdnIdDbRefresh", "nxdnIdDbFilePath" },
	ysftxrxdb {  "ysfIdDbUrl",  "ysfIdDbMode",  "ysfIdDbRefresh",  "ysfIdDbFilePath" };

	struct ECHO { const std::string enable, module; }
	echo { "EchoEnable", "EchoModule" };

	struct CALLINGHOME { const std::string enable, country, comment, hash, overrideip, server, pushdelay, timeout; }
	callinghome { "chEnable", "chCountry", "chComment", "chHash", "chOverrideIP", "chServer", "chPushDelay", "chTimeout" };

	struct FILES { const std::string pid, white, black, interlink, terminal; }
	files { "pidFilePath", "whitelistFilePath", "blacklistFilePath", "interlinkFilePath", "g3TerminalFilePath" };
	// [MMDVMClient]; [MMDVMClient2] to [MMDVMClient9] use MmdvmClientKeys() in MmdvmClientConfig.h
	struct MMDVMCLIENT { const std::string enable, address, port, localport, dmrid, password, callsign, latitude, longitude, location, description, url, rxfreq, txfreq, software, firmware, fallbackdmrid, blockprotocols, bmapikey, network; }
	mmdvmclient { "mmdvmcliEnable", "mmdvmcliAddress", "mmdvmcliPort", "mmdvmcliLocalPort", "mmdvmcliDmrId", "mmdvmcliPassword", "mmdvmcliCallsign", "mmdvmcliLatitude", "mmdvmcliLongitude", "mmdvmcliLocation", "mmdvmcliDescription", "mmdvmcliUrl", "mmdvmcliRxFreq", "mmdvmcliTxFreq", "mmdvmcliSoftware", "mmdvmcliFirmware", "mmdvmcliFallbackDmrId", "mmdvmcliBlockProtocols", "mmdvmcliBmApiKey", "mmdvmcliNetwork" };
	// [OpenBridge]: a DMR network linked server to server (OpenBridgeProtocol.h)
	struct OPENBRIDGE { const std::string enable, address, port, localport, networkid, sourceserver, peerid, passphrase, dialect, autoupgrade, preservesourcepeer, fallbackdmrid, blockprotocols, network; }
	openbridge { "obpEnable", "obpAddress", "obpPort", "obpLocalPort", "obpNetworkId", "obpSourceServer", "obpPeerId", "obpPassphrase", "obpDialect", "obpAutoUpgrade", "obpPreserveSourcePeer", "obpFallbackDmrId", "obpBlockProtocols", "obpNetwork" };
	struct SVX { const std::string enable, host, port, callsign, password, blockprotocols, rxgain, txgain, software; }
	svx { "svxEnable", "svxHost", "svxPort", "svxCallsign", "svxPassword", "svxBlockProtocols", "svxRxGain", "svxTxGain", "svxSoftware" };
	struct SVXS { const std::string enable, port, blockprotocols, rxgain, txgain; }
	svxs { "svxsEnable", "svxsPort", "svxsBlockProtocols", "svxsRxGain", "svxsTxGain" };
	struct DCSCLIENT { const std::string enable, callsign, blockprotocols; }
	dcsclient { "dcsClientEnable", "dcsClientCallsign", "dcsClientBlockProtocols" };
	struct YSFCLIENT { const std::string enable, callsign, blockprotocols; }
	ysfclient { "ysfClientEnable", "ysfClientCallsign", "ysfClientBlockProtocols" };
	struct DEXTRACLIENT { const std::string enable, callsign, blockprotocols; }
	dextraclient { "dextraClientEnable", "dextraClientCallsign", "dextraClientBlockProtocols" };
	struct DPLUSCLIENT { const std::string enable, callsign, blockprotocols; }
	dplusclient { "dplusClientEnable", "dplusClientCallsign", "dplusClientBlockProtocols" };
	struct PLUGINS { const std::string load; }
	plugins { "pluginsLoad" };
	struct ADMIN { const std::string enable, port, user, password, bindaddress; }
	admin { "adminEnable", "adminPort", "adminUser", "adminPassword", "adminBindAddress" };

	struct CRED { const std::string backend, path, host, port, database, user, password, table, timeout, cachettl, negativettl, cachesize; }
	cred { "credBackend", "credPath", "credHost", "credPort", "credDatabase", "credUser", "credPassword", "credTable", "credTimeout", "credCacheTTL", "credNegativeTTL", "credCacheSize" };

	struct WS { const std::string enable, port, bindaddress, maxclients, queuelen, pinginterval, idletimeout; }
	ws { "wsEnable", "wsPort", "wsBindAddress", "wsMaxClients", "wsQueueLen", "wsPingInterval", "wsIdleTimeout" };

	// what the dashboard shows, sent to it over the WebSocket
	struct DASHBOARD { const std::string motd, lastheard, filter, links, peers, linksip, peersip, ipmask, admin; }
	dashboard { "dashMotd", "dashLastHeard", "dashFilter", "dashLinks", "dashPeers", "dashLinksIP", "dashPeersIP", "dashIPMask", "dashAdmin" };

	// the Ham-DHT (URF/mrefd interlinks by name, QuadNet Live): on unless [DHT] Enable = false
	struct DHT { const std::string enable; }
	dht { "dhtEnable" };
};
