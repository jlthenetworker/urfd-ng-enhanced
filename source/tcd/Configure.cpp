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

#include <algorithm>
#include <iostream>
#include <fstream>
#include <vector>
#include <sstream>
#include <regex>
#include <cerrno>
#include <cmath>
#include "Configure.h"
#include "G711.h"

// ini file keywords
#define DMRGAININ      "DmrGainIn"
#define DMRGAINOUT     "DmrGainOut"
#define DSTARGAININ    "DStarGainIn"
#define DSTARGAINOUT   "DStarGainOut"
#define OUTGAIN_DSTAR  "OutputGainDStar"
#define OUTGAIN_DMR    "OutputGainDMR"
#define OUTGAIN_DMRBS  "OutputGainDMRBitstream"
#define OUTGAIN_YSF    "OutputGainYSF"
#define OUTGAIN_DSTARBS "OutputGainDStarBitstream"
#define OUTGAIN_USRP   "OutputGainUSRP"
#define OUTGAIN_IMBE   "OutputGainIMBE"
#define OUTGAIN_M17    "OutputGainM17"
#define TRANSCODE      "Transcode"
#define WORKERS        "Workers"
#define MODULES        "Modules"
#define STANDBYMODULES "StandbyModules"
#define SERVERADDRESS  "ServerAddress"
#define PASSWORD       "Password"
#define PORT           "Port"
#define DEVICESERIAL   "DeviceSerial"
#define DEVICECHANNELS "DeviceChannels"
#define DEVICEMODULES  "DeviceModules"
#define DEVICECOMPAND  "DeviceCompand"
#define AGCENABLE      "AGC"
#define AGCTARGET      "AGCTarget"
#define AGCATTACK      "AGCAttack"
#define AGCRELEASE     "AGCRelease"
#define AGCMAXGAINDOWN "AGCMaxGainDown"
#define AGCDIGITALGATE  "AGCDigitalNoiseGate"
#define AGCDIGITALUP    "AGCDigitalMaxGainUp"
#define AGCDIGITALFLOOR "AGCDigitalGateFloor"
#define AGCANALOGGATE  "AGCAnalogNoiseGate"
#define AGCANALOGUP    "AGCAnalogMaxGainUp"
#define AGCANALOGFLOOR "AGCAnalogGateFloor"
#define AGCANALOGNS    "AGCAnalogNoiseSuppress"
#define MONITORENABLE  "Monitor"
#define MONITORBIND    "MonitorBindAddress"
#define MONITORHTTP    "MonitorHttpPort"
#define MONITORSTATS   "MonitorStatsPort"
#define MONITORVIEW    "MonitorView"
#define MONITORPASS    "MonitorPassword"
#define MONITORUSER    "MonitorUser"
#define STREAMLOG      "StreamLog"
#define STATSLOG       "StatsLog"
#define STATSLOGDIR    "StatsLogDir"
#define STATSLOGRETAIN "StatsLogRetain"
#define CODECPLUGIN    "CodecPlugin"

static inline void split(const std::string &s, char delim, std::vector<std::string> &v)
{
	std::istringstream iss(s);
	std::string item;
	while (std::getline(iss, item, delim))
		v.push_back(item);
}

// trim from start (in place)
static inline void ltrim(std::string &s) {
    s.erase(s.begin(), std::find_if(s.begin(), s.end(), [](int ch) {
        return !std::isspace(ch);
    }));
}

// trim from end (in place)
static inline void rtrim(std::string &s) {
    s.erase(std::find_if(s.rbegin(), s.rend(), [](int ch) {
        return !std::isspace(ch);
    }).base(), s.end());
}

// trim from both ends (in place)
static inline void trim(std::string &s) {
    ltrim(s);
    rtrim(s);
}

bool CConfigure::ReadData(const std::string &path)
// returns true on failure
{
	ini_path = path;
	std::regex IPv4RegEx = std::regex("^((25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9][0-9]|[0-9])\\.){3,3}(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9][0-9]|[0-9]){1,1}$", std::regex::extended);
	std::regex IPv6RegEx = std::regex("^(([0-9a-fA-F]{1,4}:){7,7}[0-9a-fA-F]{1,4}|([0-9a-fA-F]{1,4}:){1,7}:|([0-9a-fA-F]{1,4}:){1,6}(:[0-9a-fA-F]{1,4}){1,1}|([0-9a-fA-F]{1,4}:){1,5}(:[0-9a-fA-F]{1,4}){1,2}|([0-9a-fA-F]{1,4}:){1,4}(:[0-9a-fA-F]{1,4}){1,3}|([0-9a-fA-F]{1,4}:){1,3}(:[0-9a-fA-F]{1,4}){1,4}|([0-9a-fA-F]{1,4}:){1,2}(:[0-9a-fA-F]{1,4}){1,5}|([0-9a-fA-F]{1,4}:){1,1}(:[0-9a-fA-F]{1,4}){1,6}|:((:[0-9a-fA-F]{1,4}){1,7}|:))$", std::regex::extended);
	// a host name is resolved by getaddrinfo() on every connect, so a changed DNS entry is picked up on reconnect
	std::regex HostRegEx = std::regex("^([a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\\.)*[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\\.?$", std::regex::extended);

	std::string modstmp, standbytmp, devmodstmp, porttmp;

	std::ifstream cfgfile(path.c_str(), std::ifstream::in);
	if (! cfgfile.is_open()) {
		std::cerr << "ERROR: '" << path << "' was not found!" << std::endl;
		return true;
	}

	std::string line;
	while (std::getline(cfgfile, line))
	{
		trim(line);
		if (3 > line.size())
			continue;	// can't be anything
		if ('#' == line.at(0))
			continue;	// skip comments

		std::vector<std::string> tokens;
		split(line, '=', tokens);
		// check value for end-of-line comment
		if (2 > tokens.size())
		{
			std::cout << "WARNING: '" << line << "' does not contain an equal sign, skipping" << std::endl;
			continue;
		}
		auto pos = tokens[1].find('#');
		if (std::string::npos != pos)
		{
			tokens[1].assign(tokens[1].substr(0, pos));
			rtrim(tokens[1]); // whitespace between the value and the end-of-line comment
		}
		// trim whitespace from around the '='
		rtrim(tokens[0]);
		ltrim(tokens[1]);
		const std::string key(tokens[0]);
		const std::string value(tokens[1]);
		if (key.empty() || value.empty())
		{
			std::cout << "WARNING: missing key or value: '" << line << "'" << std::endl;
			continue;
		}
		if (0 == key.compare(SERVERADDRESS))
			address.assign(value);
		else if (0 == key.compare(PASSWORD))
			password.assign(value);
		else if (0 == key.compare(PORT))
			porttmp.assign(value);
		else if (0 == key.compare(MODULES))
			modstmp.assign(value);
		else if (0 == key.compare(STANDBYMODULES))
			standbytmp.assign(value);
		else if (0 == key.compare(DSTARGAININ))
			dstar_in = getSigned(key, value, dstar_in);
		else if (0 == key.compare(DSTARGAINOUT))
			dstar_out = getSigned(key, value, dstar_out);
		else if (0 == key.compare(DMRGAININ))
			dmr_in = getSigned(key, value, dmr_in);
		else if (0 == key.compare(DMRGAINOUT))
			dmr_out = getSigned(key, value, dmr_out);
		else if (0 == key.compare(OUTGAIN_DSTAR))
			outgain_dstar = getSigned(key, value, outgain_dstar);
		else if (0 == key.compare(OUTGAIN_DMR))
		{
			outgain_dmr = getSigned(key, value, outgain_dmr);
			if (outgain_dmr > 0) std::cerr << "Warning: " << OUTGAIN_DMR << " > 0 is unusual (amplifies all DMR/YSF output)" << std::endl;
		}
		else if (0 == key.compare(OUTGAIN_DMRBS))
			outgain_dmr_bitstream = std::clamp(getSigned(key, value, outgain_dmr_bitstream), -24, 0);
		else if (0 == key.compare(OUTGAIN_YSF))
		{
			outgain_ysf = std::clamp(getSigned(key, value, outgain_ysf), -36, 24);
			outgain_ysf_set = true;
		}
		else if (0 == key.compare(OUTGAIN_DSTARBS))
			outgain_dstar_bitstream = std::clamp(getSigned(key, value, outgain_dstar_bitstream), -24, 0);
		else if (0 == key.compare(OUTGAIN_USRP))
			outgain_usrp = getSigned(key, value, outgain_usrp);
		else if (0 == key.compare(OUTGAIN_IMBE))
			outgain_imbe = getSigned(key, value, outgain_imbe);
		else if (0 == key.compare(OUTGAIN_M17))
			outgain_m17 = getSigned(key, value, outgain_m17);
		else if (0 == key.compare(TRANSCODE))
		{
			if (value == "direct")     transcode_direct = true;
			else if (value == "audio") transcode_direct = false;
			else { std::cerr << "Warning: unknown " << TRANSCODE << " '" << value << "', using 'direct'" << std::endl; transcode_direct = true; }
		}
		else if (0 == key.compare(WORKERS))
		{
			// a bad value keeps 0: auto
			workers = value == "auto" ? 0 : int(getUnsigned(key, value, 1, 26, 0));
		}
		else if (const int k = SameModeOf(key); k >= 0)
		{
			if (value == "off")                     same_mode[k] = false;
			else if (value == "on")                same_mode[k] = true;
			else
			{
				std::cerr << "Warning: unknown " << key << " '" << value << "' (on or off), using 'on'" << std::endl;
				same_mode[k] = true;
			}
		}
		else if (0 == key.compare(DEVICESERIAL))
		{
			// the serial, then the options of the device
			std::istringstream words(value);
			std::string serial, option;
			words >> serial;
			if (serial == "none")
			{
				no_devices = true;
				continue;
			}
			device_serials.push_back(serial);
			while (words >> option)
			{
				if (option == "mixed")
					mixed_serials.push_back(serial);
				else
					std::cerr << "Warning: unknown option '" << option << "' of " << DEVICESERIAL << " " << serial << std::endl;
			}
		}
		else if (0 == key.compare(DEVICECOMPAND))
		{
			if (value == "linear")    device_compand = COMPAND_LINEAR;
			else if (value == "ulaw") device_compand = COMPAND_ULAW;
			else if (value == "alaw") device_compand = COMPAND_ALAW;
			else std::cerr << "Warning: unknown " << DEVICECOMPAND << " '" << value << "', using 'linear'" << std::endl;
		}
		else if (0 == key.compare(DEVICECHANNELS))
		{
			if (value == "pool")       device_pool = true;
			else if (value == "fixed") device_pool = false;
			else std::cerr << "Warning: unknown " << DEVICECHANNELS << " '" << value << "', using 'fixed'" << std::endl;
		}
		else if (0 == key.compare(DEVICEMODULES))
			devmodstmp.assign(value);
		else if (0 == key.compare(AGCENABLE))
			agc_enabled = IS_TRUE(value[0]);
		else if (0 == key.compare(AGCTARGET))
			agc_target = getFloat(key, value, AgcRange::target, agc_target);
		else if (0 == key.compare(AGCATTACK))
			agc_attack = getFloat(key, value, AgcRange::attack, agc_attack);
		else if (0 == key.compare(AGCRELEASE))
			agc_release = getFloat(key, value, AgcRange::release, agc_release);
		else if (0 == key.compare(AGCMAXGAINDOWN))
			agc_maxgain_down = getFloat(key, value, AgcRange::maxgain, agc_maxgain_down);
		else if (0 == key.compare(AGCDIGITALGATE))
			agc_digital_noisegate = getFloat(key, value, AgcRange::gate, agc_digital_noisegate);
		else if (0 == key.compare(AGCDIGITALUP))
			agc_digital_maxgain_up = getFloat(key, value, AgcRange::maxgain, agc_digital_maxgain_up);
		else if (0 == key.compare(AGCDIGITALFLOOR))
			agc_digital_gatefloor = getFloat(key, value, AgcRange::floor, agc_digital_gatefloor);
		else if (0 == key.compare(AGCANALOGGATE))
			agc_analog_noisegate = getFloat(key, value, AgcRange::gate, agc_analog_noisegate);
		else if (0 == key.compare(AGCANALOGUP))
			agc_analog_maxgain_up = getFloat(key, value, AgcRange::maxgain, agc_analog_maxgain_up);
		else if (0 == key.compare(AGCANALOGFLOOR))
			agc_analog_gatefloor = getFloat(key, value, AgcRange::floor, agc_analog_gatefloor);
		else if (0 == key.compare(AGCANALOGNS))
			agc_analog_noisesuppress = getFloat(key, value, AgcRange::noisesuppress, agc_analog_noisesuppress);
		else if (0 == key.compare(MONITORENABLE))
			monitor_enabled = IS_TRUE(value[0]);
		else if (0 == key.compare(MONITORBIND))
			monitor_bind = value;
		else if (0 == key.compare(MONITORHTTP))
			monitor_http_port = (uint16_t)getUnsigned(key, value, 1, 65535, monitor_http_port);
		else if (0 == key.compare(MONITORPASS))
			monitor_password = value;
		else if (0 == key.compare(MONITORUSER))
		{
			if (value.find(':') != std::string::npos)
				std::cerr << "ERROR: MonitorUser '" << value << "' has a ':', which tcdmon puts between user and password: MonitorUser is not set" << std::endl;
			else
				monitor_user = value;
		}
		else if (0 == key.compare(MONITORVIEW))
		{
			if (value == "cards") monitor_view = 1;
			else if (value == "compact") monitor_view = 2;
			else if (value == "auto") monitor_view = 0;
			else std::cerr << "Warning: unknown " << MONITORVIEW << " '" << value << "', using 'auto'" << std::endl;
		}
		else if (0 == key.compare(MONITORSTATS))
			monitor_stats_port = (uint16_t)getUnsigned(key, value, 1, 65535, monitor_stats_port);
		else if (0 == key.compare(STREAMLOG))
			streamlog = IS_TRUE(value[0]);
		else if (0 == key.compare(STATSLOG))
			statslog_enabled = IS_TRUE(value[0]);
		else if (0 == key.compare(STATSLOGDIR))
			statslog_dir = value;
		else if (0 == key.compare(STATSLOGRETAIN))
			statslog_retain = (int)getUnsigned(key, value, 1, 8760, statslog_retain);
		else if (0 == key.compare(CODECPLUGIN))
			codec_plugins.push_back(value);
		else if (const int k = ChoiceOfIni(key); k >= 0)
			codec_choice[k] = value;
		else
			unknown_lines.emplace_back(key, value);	// perhaps a codec plugin's, see CodecPlugins.cpp
	}
	cfgfile.close();

	for (auto c : modstmp)
	{
		if (isalpha(c))
		{
			if (islower(c))
				c = toupper(c);
			if (std::string::npos == tcmods.find(c))
				tcmods.append(1, c);
		}
	}
	// standby modules come after the others: the devices take the first modules
	for (auto c : standbytmp)
	{
		if (isalpha(c))
		{
			c = toupper(c);
			if (std::string::npos != tcmods.find(c) && std::string::npos == standbymods.find(c))
			{
				std::cerr << "ERROR: module " << c << " is in " << MODULES << " and " << STANDBYMODULES << ". Halt." << std::endl;
				return true;
			}
			if (std::string::npos == standbymods.find(c))
				standbymods.append(1, c);
		}
	}
	tcmods.append(standbymods);
	if (tcmods.empty())
	{
		std::cerr << "ERROR: no identifable module letters in '" << modstmp << "'. Halt." << std::endl;
		return true;
	}
	// the modules that take the fixed AMBE channels first, in this order
	for (auto c : devmodstmp)
	{
		if (isalpha(c))
		{
			c = toupper(c);
			if (std::string::npos == tcmods.find(c))
				std::cerr << "Warning: module " << c << " of " << DEVICEMODULES << " is not in " << MODULES << " or " << STANDBYMODULES << ", ignored" << std::endl;
			else if (std::string::npos == devicemods.find(c))
				devicemods.append(1, c);
		}
	}

	if (! std::regex_match(address, IPv4RegEx) && ! std::regex_match(address, IPv6RegEx) && (address.size() > 253 || ! std::regex_match(address, HostRegEx)))
	{
		std::cerr << "ERROR: '" << address << "' is neither an IP address nor a host name, Halt." << std::endl;
		return true;
	}

	port = std::strtoul(porttmp.c_str(), nullptr, 10);
	if (port < 1025 || port > 49000)
	{
		std::cerr << "ERROR: Port '" << porttmp << "' must be between 1025 and 49000. Halt." << std::endl;
		return true;
	}

	std::cout << MODULES << " = " << tcmods.substr(0, tcmods.size() - standbymods.size()) << std::endl;
	if (! standbymods.empty())
		std::cout << STANDBYMODULES << " = " << standbymods << " (taken while no other transcoder has them)" << std::endl;
	std::cout << SERVERADDRESS << " = " << address << std::endl;
	std::cout << PASSWORD << " = " << (password.empty() ? "(none)" : "(set)") << std::endl;
	std::cout << PORT << " = " << port << std::endl;
	if (device_pool)
		std::cout << DEVICECHANNELS << " = pool (a stream takes a free AMBE channel, whatever its module)" << std::endl;
	if (! devicemods.empty())
		std::cout << DEVICEMODULES << " = " << devicemods << " (the fixed AMBE channels go to these modules first)" << std::endl;
	if (device_compand != COMPAND_LINEAR)
		std::cout << DEVICECOMPAND << " = " << CompandName(device_compand) << " (speech to and from the AMBE devices in 8 bits)" << std::endl;
	std::cout << DSTARGAININ << " = " << dstar_in << std::endl;
	std::cout << DSTARGAINOUT << " = " << dstar_out << std::endl;
	std::cout << DMRGAININ << " = " << dmr_in << std::endl;
	std::cout << DMRGAINOUT << " = " << dmr_out << std::endl;
	const int bs_dstar = BitstreamPart(outgain_dstar, outgain_dstar_bitstream), bs_dmr = BitstreamPart(outgain_dmr, outgain_dmr_bitstream);
	if (outgain_dstar != 0) std::cout << OUTGAIN_DSTAR << " = " << outgain_dstar << (bs_dstar ? " (non-D-Star sources: " + std::to_string(bs_dstar) + " dB of it through b2 after the encoder)" : std::string()) << std::endl;
	if (outgain_dmr != 0)   std::cout << OUTGAIN_DMR << " = " << outgain_dmr << (bs_dmr ? " (non-DMR sources: " + std::to_string(bs_dmr) + " dB of it through b2 after the encoder)" : std::string()) << std::endl;
	if (outgain_ysf_set && outgain_ysf != outgain_dmr)
	{
		const int diff = std::clamp(outgain_ysf - outgain_dmr, -24, 12);
		std::cout << OUTGAIN_YSF << " = " << outgain_ysf << " (YSF DN; the reflector sets the " << diff << " dB to " << OUTGAIN_DMR << " in the frames it sends to YSF)" << std::endl;
		if (diff != outgain_ysf - outgain_dmr)
			std::cerr << "Warning: " << OUTGAIN_YSF << " is " << (outgain_ysf - outgain_dmr) << " dB from " << OUTGAIN_DMR << ", the reflector moves YSF DN by -24 to +12 dB: " << (outgain_dmr + diff) << " in effect" << std::endl;
	}
	if (outgain_usrp != 0)  std::cout << OUTGAIN_USRP << " = " << outgain_usrp << std::endl;
	if (outgain_imbe != 0)  std::cout << OUTGAIN_IMBE << " = " << outgain_imbe << std::endl;
	if (outgain_m17 != 0)   std::cout << OUTGAIN_M17 << " = " << outgain_m17 << std::endl;
	static const char *const sameWhat[kSameModes] = {
		"DMR -> DMR/YSF: AGC gain + DmrGainOut/In + OutputGainDMR through b2 in the AMBE2+ frame",
		"D-Star -> D-Star: AGC gain + DStarGainOut/In + OutputGainDStar through b2 in the D-Star frame",
		"P25 -> P25: AGC gain + OutputGainIMBE through b2 in the IMBE frame",
		"M17 -> M17: AGC gain + OutputGainM17 through the Codec2 energy",
		"USRP/SVX -> USRP/SVX: the audio after noise suppression, AGC and OutputGainUSRP" };
	for (int k = 0; k < kSameModes; k++)
		std::cout << SameModeKey(k) << " = " << (same_mode[k] ? std::string("on (") + sameWhat[k] + ")" : std::string("off")) << std::endl;
	std::cout << WORKERS << " = " << (workers ? std::to_string(workers) : std::string("auto")) << std::endl;
	std::cout << TRANSCODE << " = " << (transcode_direct ? "direct (a codec plugin codes D-Star, DMR/YSF and P25 from each other's frames where it can)" : "audio (every codec is encoded from the decoded audio)") << std::endl;
	if (agc_enabled)
	{
		std::cout << "AGC = enabled, Target=" << agc_target << "dBFS, Attack=" << agc_attack << "ms, Release=" << agc_release << "ms, Down=-" << agc_maxgain_down << "dB" << std::endl;
		std::cout << "AGC digital: Up=+" << agc_digital_maxgain_up << "dB, Gate=" << agc_digital_noisegate << "dBFS, GateFloor=" << agc_digital_gatefloor << "dB" << std::endl;
		std::cout << "AGC analog (SVX/USRP): Up=+" << agc_analog_maxgain_up << "dB, Gate=" << agc_analog_noisegate << "dBFS, GateFloor=" << agc_analog_gatefloor << "dB, NoiseSuppress=" << agc_analog_noisesuppress << "dB" << std::endl;
	}
	else
		std::cout << "AGC = disabled" << std::endl;
	if (monitor_enabled)
	{
		std::cout << "Monitor = " << monitor_bind << ", HTTP:" << monitor_http_port << " Stats:" << monitor_stats_port << ", password " << (monitor_password.empty() ? "none" : "set") << (monitor_user.empty() ? "" : ", user " + monitor_user) << std::endl;
		if (monitor_password.empty() && 0 != monitor_bind.compare(0, 4, "127."))
			std::cout << "WARNING: the monitor listens on " << monitor_bind << " without a MonitorPassword: anyone who reaches it can change the levels and save them" << std::endl;
	}

	return false;
}

int CConfigure::getSigned(const std::string &key, const std::string &value, int def) const
{
	char *end = nullptr;
	errno = 0;
	const long l = strtol(value.c_str(), &end, 10);
	if (*end || errno)
	{
		std::cout << "WARNING: " << key << " = " << value << " is no number. Keep " << def << "!" << std::endl;
		return def;
	}
	int i = int(std::clamp(l, -1000L, 1000L));
	if (i < -40)
	{
		std::cout << "WARNING: " << key << " = " << value << " is too low. Limit to -40!" << std::endl;
		i = -40;
	}
	else if (i > 40)
	{
		std::cout << "WARNING: " << key << " = " << value << " is too high. Limit to 40!" << std::endl;
		i = 40;
	}
	return i;
}

unsigned CConfigure::getUnsigned(const std::string &key, const std::string &value, unsigned lo, unsigned hi, unsigned def) const
{
	char *end = nullptr;
	errno = 0;
	const unsigned long l = strtoul(value.c_str(), &end, 10);
	if (!isdigit((unsigned char)value[0]) || *end || errno)
	{
		std::cout << "WARNING: " << key << " = " << value << " is no number. Keep " << def << "!" << std::endl;
		return def;
	}
	if (l < lo || l > hi)
	{
		std::cout << "WARNING: " << key << " = " << value << " is out of range (" << lo << " to " << hi << "). Keep " << def << "!" << std::endl;
		return def;
	}
	return unsigned(l);
}

float CConfigure::getFloat(const std::string &key, const std::string &value, SRange range, float def) const
{
	char *end = nullptr;
	const float f = strtof(value.c_str(), &end);
	if (*end || !std::isfinite(f))
	{
		std::cout << "WARNING: " << key << " = " << value << " is no number. Keep " << def << "!" << std::endl;
		return def;
	}
	if (f < range.lo || f > range.hi)
	{
		const float c = std::clamp(f, range.lo, range.hi);
		std::cout << "WARNING: " << key << " = " << value << " is out of range (" << range.lo << " to " << range.hi << "). Limit to " << c << "!" << std::endl;
		return c;
	}
	return f;
}


int CConfigure::GetGain(EGainType gt) const
{
	switch (gt)
	{
		case EGainType::dmrin:    return dmr_in;
		case EGainType::dmrout:   return dmr_out;
		case EGainType::dstarin:  return dstar_in;
		case EGainType::dstarout: return dstar_out;
		case EGainType::outgain_dstar: return outgain_dstar;
		case EGainType::outgain_dmr:   return outgain_dmr;
		case EGainType::outgain_usrp:  return outgain_usrp;
		case EGainType::outgain_imbe:  return outgain_imbe;
		case EGainType::outgain_m17:   return outgain_m17;
		default:                       return 0;
	}
}
