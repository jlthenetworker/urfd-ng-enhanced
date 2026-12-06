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

#pragma once

#include <cstdint>
#include <string>
#include <vector>
#include <regex>
#include <utility>
#include <algorithm>

#include "CodecChoice.h"

enum class EGainType { dmrin, dmrout, dstarin, dstarout, outgain_dstar, outgain_dmr, outgain_usrp, outgain_imbe, outgain_m17 };

// the bounds of a float setting, for the ini file and the monitor's REST API alike
struct SRange { float lo, hi; };
namespace AgcRange
{
	constexpr SRange target{-60, 0}, attack{1, 1000}, release{10, 10000}, maxgain{0, 60}, gate{-90, 0}, floor{-60, 0}, noisesuppress{-40, 0};
}

#define IS_TRUE(a) ((a)=='t' || (a)=='T' || (a)=='1')

class CConfigure
{
public:
	bool ReadData(const std::string &path);
	int GetGain(EGainType gt) const;
	// Modules and then StandbyModules
	std::string GetTCMods(void) const { return tcmods; }
	// StandbyModules: modules taken only while no other tcd has them
	const std::string &GetStandbyMods(void) const { return standbymods; }
	std::string GetAddress(void) const { return address; }
	const std::string &GetPassword(void) const { return password; }
	unsigned GetPort(void) const { return port; }
	const std::vector<std::string> &GetDeviceSerials(void) const { return device_serials; }
	// DeviceSerial = none: no AMBE device at all, even with sticks plugged in
	bool GetNoDevices(void) const { return no_devices; }
	// the DeviceSerial lines with "mixed" after the serial: a DV3003 alone does D-Star
	// and DMR for one module (channel 0 and 1) instead of D-Star for three
	const std::vector<std::string> &GetMixedSerials(void) const { return mixed_serials; }
	// DeviceChannels = pool: a stream takes any free AMBE channel, whatever its
	// module, instead of the channels of the first modules
	bool GetDevicePool(void) const { return device_pool; }
	// DeviceModules: the modules that take the fixed AMBE channels first, in this
	// order; the others follow in the order of GetTCMods. Empty: that order alone
	const std::string &GetDeviceMods(void) const { return devicemods; }
	// DeviceCompand: the speech packets of the AMBE devices as 16-bit linear (0), 8-bit
	// µ-law (1) or A-law (3), the values of PKT_COMPAND (G711.h)
	int GetDeviceCompand(void) const { return device_compand; }

	// the part of an output gain `total` that goes through b2 after the encoder
	// (OutputGain*Bitstream = bs): never more than the gain itself, only an attenuation
	static int BitstreamPart(int total, int bs) { return (total >= 0) ? 0 : std::max(bs, total); }
	// X -> X, a mode's frames passed on in that mode, on or off: DmrGainMode
	// (DMR -> DMR/YSF), DStarGainMode, P25GainMode, M17GainMode on = the AGC's and
	// the output gain in the frame (AMBE and IMBE b2, the Codec2 energy);
	// USRPGainMode on = the audio after noise suppression and AGC; off = unchanged
	enum ESameMode { kSameDmr, kSameDStar, kSameP25, kSameM17, kSameUsrp, kSameModes };
	static const char *SameModeKey(int k) { static const char *const keys[] = { "DmrGainMode", "DStarGainMode", "P25GainMode", "M17GainMode", "USRPGainMode" }; return keys[k]; }
	// its key in the monitor's JSON and REST API
	static const char *SameModeJson(int k) { static const char *const keys[] = { "same_dmr", "same_dstar", "same_p25", "same_m17", "same_usrp" }; return keys[k]; }
	bool GetSameMode(int k) const { return same_mode[k]; }
	// the ESameMode of an ini key, -1 for none
	static int SameModeOf(const std::string &key) { for (int k = 0; k < kSameModes; k++) if (key == SameModeKey(k)) return k; return -1; }
	// Transcode = direct (the default): a codec plugin that can codes D-Star,
	// DMR/YSF and P25 from each other's frames, skipping the decoded audio;
	// audio: every codec is encoded from the audio, as before
	bool GetTranscodeDirect(void) const { return transcode_direct; }
	// Workers: the threads that code the modules, each module on one of them; 0 = auto
	// (one per CPU core, at most one per module)
	int GetWorkers(void) const { return workers; }

	// AGC
	bool  GetAGCEnabled(void) const    { return agc_enabled; }
	float GetAGCTarget(void) const     { return agc_target; }
	float GetAGCAttack(void) const     { return agc_attack; }
	float GetAGCRelease(void) const    { return agc_release; }
	float GetAGCMaxGainDown(void) const { return agc_maxgain_down; }
	// AGC digital: D-Star, DMR/YSF/NXDN, M17, P25 input
	float GetAGCDigitalNoiseGate(void) const { return agc_digital_noisegate; }
	float GetAGCDigitalMaxGainUp(void) const { return agc_digital_maxgain_up; }
	float GetAGCDigitalGateFloor(void) const { return agc_digital_gatefloor; }
	// AGC analog: SVX and USRP input, FM audio with a noise floor in its pauses
	float GetAGCAnalogNoiseGate(void) const  { return agc_analog_noisegate; }
	float GetAGCAnalogMaxGainUp(void) const  { return agc_analog_maxgain_up; }
	float GetAGCAnalogGateFloor(void) const  { return agc_analog_gatefloor; }
	float GetAGCAnalogNoiseSuppress(void) const { return agc_analog_noisesuppress; }

	// Monitor
	const std::string &GetMonitorBindAddress(void) const { return monitor_bind; }
	uint16_t GetMonitorHttpPort(void) const  { return monitor_http_port; }
	uint16_t GetMonitorStatsPort(void) const { return monitor_stats_port; }
	// the monitor's module view: 0 = auto (compact from five modules on), 1 = cards, 2 = compact
	int      GetMonitorView(void) const      { return monitor_view; }
	bool     GetMonitorEnabled(void) const   { return monitor_enabled; }
	// the monitor's password: the web page always asks for it, tcdmon from other hosts than 127.0.0.1; empty = none
	const std::string &GetMonitorPassword(void) const { return monitor_password; }
	// with it the login takes the user as well; empty = the password alone
	const std::string &GetMonitorUser(void) const { return monitor_user; }
	const std::string &GetIniPath(void) const { return ini_path; }
	// the part of OutputGainDMR (dB) that non-DMR sources get through b2 in the AMBE2+ frame after the encoder
	int GetOutputGainDMRBitstream(void) const { return outgain_dmr_bitstream; }
	// the output gain of the DN frames to YSF, as OutputGainDMR is DMR's and NXDN's;
	// OutputGainDMR without the key. They are one frame: the reflector moves the
	// ones to YSF by the difference (STCSettings)
	int GetOutputGainYSF(void) const { return outgain_ysf_set ? outgain_ysf : outgain_dmr; }
	bool HasOutputGainYSF(void) const { return outgain_ysf_set; }
	// the part of OutputGainDStar (dB) that non-D-Star sources get through b2 in the D-Star frame after the encoder
	int GetOutputGainDStarBitstream(void) const { return outgain_dstar_bitstream; }

	// one log line per stream at its end: the vocoder of every codec, and the FEC counts of an AMBE device's frames
	bool               GetStreamLog(void) const        { return streamlog; }
	// Stats logging
	bool               GetStatsLogEnabled(void) const { return statslog_enabled; }
	const std::string &GetStatsLogDir(void) const     { return statslog_dir; }
	int                GetStatsLogRetain(void) const   { return statslog_retain; }

	// codec plugins (CodecPlugin.h): the CodecPlugin lines, and the lines tcd does not know, for them
	const std::vector<std::string> &GetCodecPlugins(void) const { return codec_plugins; }
	const std::vector<std::pair<std::string, std::string>> &GetUnknownLines(void) const { return unknown_lines; }
	// the line of a vocoder choice (CodecChoice.h): a codec plugin's name, the
	// device ("dvsi") or tcd's own vocoder ("op25", "codec2"); empty without one.
	// For D-Star or DMR a plugin's name puts the codec in software, even when a
	// device could do it
	const std::string &GetCodecChoice(int choice) const { return codec_choice[choice]; }

private:
	std::string tcmods, standbymods, devicemods, address, password, ini_path;
	std::vector<std::string> device_serials, mixed_serials;
	bool no_devices = false;
	bool device_pool = false;
	int device_compand = 0;
	std::vector<std::string> codec_plugins;
	std::string codec_choice[kNumChoices];
	std::vector<std::pair<std::string, std::string>> unknown_lines;
	uint16_t port;
	int dstar_in = 0, dstar_out = 0, dmr_in = 0, dmr_out = 0;
	int outgain_dstar = 0, outgain_dmr = 0, outgain_usrp = 0, outgain_imbe = 0, outgain_m17 = 0;
	int outgain_dmr_bitstream = -6;  // clean at -4 and -6 since 0.7.1, more crackles
	int outgain_ysf = 0;
	bool outgain_ysf_set = false;
	int outgain_dstar_bitstream = 0;  // D-Star's b2 steps are fine (0.7-1.8 dB), but 0 keeps the encoder's path as before
	bool same_mode[kSameModes] = { true, true, true, true, true };
	bool transcode_direct = true;
	int workers = 0;
	bool  agc_enabled = false;
	float agc_target  = -16.0f;
	float agc_attack  = 50.0f;
	float agc_release = 500.0f;
	float agc_maxgain_down = 24.0f;   // max attenuation (dB)
	float agc_digital_noisegate  = -55.0f;  // gate threshold (dBFS)
	float agc_digital_maxgain_up = 30.0f;   // max amplification (dB)
	float agc_digital_gatefloor  = 0.0f;    // gain with the gate closed (dB)
	float agc_analog_noisegate  = -40.0f;  // SVX/USRP: above the FM noise floor of a good signal
	float agc_analog_maxgain_up = 12.0f;   // SVX/USRP: max amplification (dB)
	float agc_analog_gatefloor  = 0.0f;    // SVX/USRP: gain with the gate closed (dB), the noise suppression lowers the pauses
	float agc_analog_noisesuppress = -10.0f; // SVX/USRP: speexdsp noise suppression (dB, 0 = off)
	bool     monitor_enabled    = true;
	int      monitor_view       = 0;
	std::string monitor_bind    = "127.0.0.1";
	std::string monitor_password;
	std::string monitor_user;
	uint16_t monitor_http_port  = 8080;
	uint16_t monitor_stats_port = 8081;
	bool        streamlog        = true;
	bool        statslog_enabled = false;
	std::string statslog_dir     = "/tmp/tcd-stats";
	int         statslog_retain  = 24;

	// a number of the ini file; def, with a warning, when the value is no number
	int getSigned(const std::string &key, const std::string &value, int def) const;
	unsigned getUnsigned(const std::string &key, const std::string &value, unsigned lo, unsigned hi, unsigned def) const;
	float getFloat(const std::string &key, const std::string &value, SRange range, float def) const;
};
