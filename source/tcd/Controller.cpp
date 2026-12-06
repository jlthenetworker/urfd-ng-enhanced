// tcd - a hybid transcoder using DVSI hardware and Codec2 software
// Copyright © 2021 Thomas A. Early N7TAE
// Copyright © 2021 Doug McLain AD8DP

// This program is free software: you can redistribute it and/or modify
// it under the terms of the GNU General Public License as published by
// the Free Software Foundation, either version 3 of the License, or
// (at your option) any later version.

// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
// GNU General Public License for more details.

// You should have received a copy of the GNU General Public License
// along with this program.  If not, see <https://www.gnu.org/licenses/>.

#include <unistd.h>
#include <algorithm>
#include <csignal>
#include <climits>
#include <cstdlib>
#include <libgen.h>
#include <cstring>
#include <dirent.h>
#include <sys/select.h>
#include <iostream>
#include <iomanip>
#include <sstream>
#include <fstream>
#include <thread>
#include <pthread.h>
#include <sched.h>
#include <queue>
#include <vector>
#include "TranscoderPacket.h"
#include "CodecPlugins.h"
#include "G711.h"
#include "Controller.h"
#include "Configure.h"
#include "TcdStats.h"
#include "StatsLogger.h"
#include "AmbeGain.h"
#include "BitstreamGain.h"
#include "AmbeFrameCheck.h"
#include "StreamReport.h"
#include "SteadyClock.h"
#ifdef __APPLE__
#include <CoreFoundation/CoreFoundation.h>
#include <IOKit/IOKitLib.h>
#include <IOKit/serial/IOSerialKeys.h>
#endif

extern CTcdStats g_Stats;

extern CConfigure g_Conf;

// Codec2 3200 silence: the second half of a payload not encoded yet, and what
// a plugin that fails to encode gives instead
static const uint8_t (&C2_3200_SILENCE)[8] = Codec2Gain::SILENCE3200;

// the thread's name in top -H and the like
static void SetThreadName(const char *name)
{
#if defined(__linux__)
	pthread_setname_np(pthread_self(), name);
#elif defined(__APPLE__)
	pthread_setname_np(name);
#else
	(void)name;
#endif
}

// a frame's levels, after the AGC (UpdateLevelsIn/Out, UpdateAGC): to the CSV log
// (StatsLog) and the stream's report
static void FrameLevels(const std::shared_ptr<CTranscoderPacket> &packet, const char *codec)
{
	const int i = ModuleSlot(packet->GetModule());
	if (i == kModuleOther)
		return;
	const auto &ms = g_Stats.modules[i];
	g_StatsLog.LogFrame(packet->GetModule(), packet->GetStreamId(), codec,
		ms.rms_in.load(), ms.peak_in.load(), ms.rms_out.load(), ms.peak_out.load(),
		ms.agc_gain_db.load(), ms.agc_gate.load());
	g_Reports.Levels(packet->GetModule(), packet->GetStreamId(), ms.rms_in.load(), ms.peak_in.load(), ms.rms_out.load(),
		ms.agc_gain_db.load(), g_Stats.config.agc_enabled.load(std::memory_order_relaxed));
}

struct SSerialDevice
{
	std::string devnode;	// /dev/ttyUSB0
	std::string desc;		// its name in /dev/serial/by-id
	std::string serial;		// USB serial number, empty if the device has none
	char port;				// port letter as libftd2xx named the ports of multi-port chips, A for the first
};

#ifdef __APPLE__
// macOS has neither /dev/serial/by-id nor sysfs: the serial ports come from IOKit,
// with the USB vendor, product and serial of the device above each, and get a name
// built like udev's by-id name (usb-FTDI_DVstick-33_DKB7FXGE-if00-port0), so the
// AMBE device names and DeviceSerial work as on Linux
static std::string IORegString(io_object_t o, const char *key)
{
	std::string out;
	CFStringRef k = CFStringCreateWithCString(kCFAllocatorDefault, key, kCFStringEncodingUTF8);
	CFTypeRef v = IORegistryEntrySearchCFProperty(o, kIOServicePlane, k, kCFAllocatorDefault, kIORegistryIterateRecursively | kIORegistryIterateParents);
	CFRelease(k);
	if (v)
	{
		char buf[256];
		if (CFGetTypeID(v) == CFStringGetTypeID() && CFStringGetCString((CFStringRef)v, buf, sizeof(buf), kCFStringEncodingUTF8))
			out = buf;
		else if (CFGetTypeID(v) == CFNumberGetTypeID())
		{
			long n = 0;
			CFNumberGetValue((CFNumberRef)v, kCFNumberLongType, &n);
			out = std::to_string(n);
		}
		CFRelease(v);
	}
	return out;
}

// the USB serial ports (/dev/cu.*), false if IOKit cannot list them
static bool ListSerialDevices(std::vector<SSerialDevice> &devices)
{
	CFMutableDictionaryRef match = IOServiceMatching(kIOSerialBSDServiceValue);
	if (nullptr == match)
		return false;
	CFDictionarySetValue(match, CFSTR(kIOSerialBSDTypeKey), CFSTR(kIOSerialBSDAllTypes));
	io_iterator_t it;
	if (KERN_SUCCESS != IOServiceGetMatchingServices(MACH_PORT_NULL, match, &it))
		return false;
	io_object_t o;
	while ((o = IOIteratorNext(it)))
	{
		const std::string node = IORegString(o, kIOCalloutDeviceKey);
		const std::string product = IORegString(o, "USB Product Name");
		if (!node.empty() && !product.empty())	// USB serial ports only
		{
			SSerialDevice dev;
			dev.devnode = node;
			dev.serial = IORegString(o, "USB Serial Number");
			const std::string intf = IORegString(o, "bInterfaceNumber");
			const int n = intf.empty() ? 0 : std::atoi(intf.c_str());
			std::string name = "usb-" + IORegString(o, "USB Vendor Name") + "_" + product + (dev.serial.empty() ? "" : "_" + dev.serial);
			for (auto &c : name)
				if (c == ' ')
					c = '_';
			char suffix[32];
			snprintf(suffix, sizeof(suffix), "-if%02d-port0", n);
			dev.desc = name + suffix;
			dev.port = char('A' + n);
			devices.push_back(dev);
		}
		IOObjectRelease(o);
	}
	IOObjectRelease(it);
	return true;
}

static std::string GetUsbSerialForDevnode(const std::string &devnode)
{
	std::vector<SSerialDevice> devices;
	ListSerialDevices(devices);
	for (const auto &d : devices)
		if (d.devnode == devnode)
			return d.serial;
	return std::string();
}

#else // Linux

static std::string ReadFirstLine(const std::string &path)
{
	std::ifstream f(path);
	std::string s;
	std::getline(f, s);
	while (!s.empty() && (s.back()=='\n' || s.back()=='\r')) s.pop_back();
	return s;
}

// sysfs directory of the USB device a tty (ttyUSB0, ttyACM0) belongs to: the first
// directory above its tty device that has an idVendor, never a hub further up
static std::string UsbDeviceDir(const std::string &tty)
{
	char real[PATH_MAX];
	const std::string path = "/sys/class/tty/" + tty + "/device";
	if (nullptr == realpath(path.c_str(), real))
		return std::string();
	std::string dir(real);
	for (int i = 0; i < 3 && dir.size() > 1; i++)
	{
		if (0 == access((dir + "/idVendor").c_str(), F_OK))
			return dir;
		dir = dir.substr(0, dir.rfind('/'));
	}
	return std::string();
}

static std::string GetUsbSerialForDevnode(const std::string &devnode)
{
	const std::string dir = UsbDeviceDir(devnode.substr(devnode.find_last_of('/') + 1));
	return dir.empty() ? std::string() : ReadFirstLine(dir + "/serial");
}

// the USB serial devices udev lists in /dev/serial/by-id, false if there is no such directory
static bool ListSerialDevices(std::vector<SSerialDevice> &devices)
{
	const std::string byid = "/dev/serial/by-id";
	DIR *dir = opendir(byid.c_str());
	if (nullptr == dir)
		return false;

	struct dirent *entry;
	while ((entry = readdir(dir)) != nullptr)
	{
		if (entry->d_name[0] == '.')
			continue;
		char target[PATH_MAX];
		const ssize_t len = readlink((byid + "/" + entry->d_name).c_str(), target, sizeof(target)-1);
		if (len <= 0)
			continue;
		target[len] = '\0';

		SSerialDevice dev;
		dev.devnode = std::string("/dev/") + basename(target);
		dev.desc = entry->d_name;
		dev.serial = GetUsbSerialForDevnode(dev.devnode);
		// by-id names end in -ifNN-portM, NN being the USB interface
		const auto pos = dev.desc.rfind("-if");
		dev.port = (std::string::npos == pos) ? 'A' : char('A' + std::atoi(dev.desc.c_str() + pos + 3));
		devices.push_back(dev);
	}
	closedir(dir);
	return true;
}
#endif // __APPLE__

// DeviceSerial = matches the USB serial, the libftd2xx style serial with the port
// letter (DA1234A), the by-id name or the device node, exactly
static bool IsWhitelisted(const SSerialDevice &dev, const std::vector<std::string> &whitelist)
{
	for (const auto &ws : whitelist)
	{
		if ((!dev.serial.empty() && (ws == dev.serial || ws == dev.serial + dev.port)) || ws == dev.desc || ws == dev.devnode)
			return true;
	}
	return false;
}

// The names of the DVSI devices, found without DeviceSerial. The generic FTDI
// names many clones report (FT232R_USB_UART, FT230X_Basic_UART) are those of
// every other USB serial adapter too (programming and CAT cables, GPS): such a
// device is only taken with DeviceSerial, as probing one sends bytes at 460800
// baud to whatever hangs on it. Names as /dev/serial/by-id has them, or as the
// USB product string with blanks
static bool IsDvsiName(std::string desc)
{
	std::replace(desc.begin(), desc.end(), ' ', '_');
	for (const char *name : { "ThumbDV", "DVstick-30", "DVstick-33", "USB-3000", "USB-3003", "USB-3006", "USB-3012", "DF2ET" })
		if (std::string::npos != desc.find(name))
			return true;
	return false;
}

static bool IsGenericFtdiName(std::string desc)
{
	std::replace(desc.begin(), desc.end(), ' ', '_');
	return std::string::npos != desc.find("FT232R_USB_UART") || std::string::npos != desc.find("FT230X_Basic_UART");
}

#ifdef __APPLE__
static void BindFtdiSio(const std::vector<std::string> &) {}	// nothing to bind on macOS
#else
// libftd2xx builds of tcd unbound the AMBE devices from ftdi_sio, and they stay
// unbound until replugged or rebooted. Bind the FTDI interfaces without a driver
// back, so an upgraded tcd finds them.
static void BindFtdiSio(const std::vector<std::string> &whitelist)
{
	const std::string usb = "/sys/bus/usb/devices/";
	const std::string bind = "/sys/bus/usb/drivers/ftdi_sio/bind";
	DIR *dir = opendir(usb.c_str());
	if (nullptr == dir || 0 != access(bind.c_str(), W_OK))
	{
		if (dir)
			closedir(dir);
		return;
	}

	int bound = 0;
	struct dirent *entry;
	while ((entry = readdir(dir)) != nullptr)
	{
		const std::string intf(entry->d_name);
		if (std::string::npos == intf.find(':'))
			continue;	// a device, not an interface
		const std::string devdir = usb + intf.substr(0, intf.find(':'));
		if (ReadFirstLine(devdir + "/idVendor") != "0403" || 0 == access((usb + intf + "/driver").c_str(), F_OK))
			continue;	// not FTDI, or it has a driver
		const std::string serial = ReadFirstLine(devdir + "/serial");
		// without DeviceSerial only a device named as a DVSI one: another FTDI
		// device may be unbound on purpose, for a program that uses it through libftdi
		bool wanted = whitelist.empty() && IsDvsiName(ReadFirstLine(devdir + "/product"));
		for (const auto &ws : whitelist)
			wanted = wanted || (!serial.empty() && 0 == ws.compare(0, serial.size(), serial));
		if (!wanted)
			continue;
		std::ofstream b(bind);
		if (b << intf << std::flush)
		{
			std::cout << "Bound " << intf << " (SN=" << serial << ") to ftdi_sio" << std::endl;
			bound++;
		}
	}
	closedir(dir);

	// give udev a moment for the /dev/serial/by-id links
	if (bound)
		std::this_thread::sleep_for(std::chrono::seconds(2));
}
#endif // __APPLE__

// a single channel AMBE3000 device, by its /dev/serial/by-id name
static bool IsDV3000(const std::string &desc)
{
	for (const char *name : { "ThumbDV", "DVstick-30", "USB-3000", "FT230X_Basic_UART", "FT232R_USB_UART" })
		if (std::string::npos != desc.find(name))
			return true;
	return false;
}

// an AMBE device, as its chip told its type
struct SAmbeDevice
{
	std::string node;	// device node
	std::string desc;	// by-id name
	Edvtype type;
	unsigned long baud;
};

// The type of each device comes from its chip's product ID (AMBE3000, AMBE3003),
// not from the USB name, which clones often leave generic. The rate is the one the
// name suggests (460800 for the single channel sticks, 921600 for the others) and
// never another one: bytes at a wrong rate can leave an AMBE3003 deaf until it is
// replugged. A device that does not answer is left out, the others carry on.
static void IdentifyDevices(const std::list<std::pair<std::string, std::string>> &found, std::list<SAmbeDevice> &devices)
{
	for (const auto &[node, desc] : found)
	{
		const Edvtype named = IsDV3000(desc) ? Edvtype::dv3000 : Edvtype::dv3003;
		const unsigned long baud = (Edvtype::dv3000 == named) ? 460800 : 921600;
		CDV3000 probe(Encoding::dstar);	// only control packets, the same for both types
		bool opened;
		if (probe.Probe(node, desc, named, baud, opened))
		{
			if (opened)
			{
				std::cerr << "WARNING: " << desc << " (" << node << ") does not answer at " << baud << " baud and is left out." << std::endl;
				std::cerr << "         An AMBE device that answers nothing at all needs to be unplugged and plugged in again." << std::endl;
			}
			else
				std::cerr << "WARNING: " << desc << " (" << node << ") cannot be used and is left out." << std::endl;
			continue;
		}
		const std::string id = probe.GetProductID();
		Edvtype type = named;
		if (0 == id.compare(0, 8, "AMBE3000"))
			type = Edvtype::dv3000;
		else if (0 == id.compare(0, 8, "AMBE3003"))
			type = Edvtype::dv3003;
		else
			std::cerr << "WARNING: unknown product ID '" << id << "' of " << desc << ", taken as " << (Edvtype::dv3000 == named ? "DV3000" : "DV3003") << " by its name" << std::endl;
		if (type != named)
			std::cout << desc << " is named like a " << (Edvtype::dv3000 == named ? "DV3000" : "DV3003") << ", its chip is a " << id << ": used as a " << (Edvtype::dv3000 == type ? "DV3000" : "DV3003") << " at " << baud << " baud" << std::endl;
		devices.push_back(SAmbeDevice{ node, desc, type, baud });
	}
}

// the devices by name, the DV3003s first; at most CTcdStats::MAX_DEVICES (the
// monitor's), the ones beyond are left out with a warning
static std::vector<SAmbeDevice> SortedDevices(const std::list<SAmbeDevice> &set)
{
	std::vector<SAmbeDevice> devs(set.begin(), set.end());
	std::sort(devs.begin(), devs.end(), [](const SAmbeDevice &a, const SAmbeDevice &b) {
		if ((Edvtype::dv3003 == a.type) != (Edvtype::dv3003 == b.type))
			return Edvtype::dv3003 == a.type;
		return a.desc < b.desc;
	});
	if (devs.size() > size_t(CTcdStats::MAX_DEVICES))
	{
		for (size_t i = CTcdStats::MAX_DEVICES; i < devs.size(); i++)
			std::cerr << "WARNING: more than " << CTcdStats::MAX_DEVICES << " AMBE devices, " << devs[i].desc << " is left out" << std::endl;
		devs.resize(CTcdStats::MAX_DEVICES);
	}
	return devs;
}

int32_t CController::calcNumerator(int32_t db)
{
	float num = 256.0f * powf(10.0f, (float(db)/20.0f));

	return int32_t(roundf(num));
}

void CController::ApplyGain(int16_t *samples, int count, int32_t num)
{
	if (num != 256)
	{
		for (int i = 0; i < count; i++)
		{
			int32_t v = ((int32_t)samples[i] * num) >> 8;
			if (v > 32767) v = 32767;
			else if (v < -32768) v = -32768;
			samples[i] = (int16_t)v;
		}
	}
}

// counts a call of a vocoder in software (an entry of g_Stats.sw) for the monitor
static void Stat(int stats, char module, std::atomic<uint32_t> SwVocoderStats::*counter)
{
	if (stats < 0)
		return;
	auto &st = g_Stats.sw[stats];
	(st.*counter).fetch_add(1, std::memory_order_relaxed);
	st.active_module.store(module, std::memory_order_relaxed);
	st.last_active_ms.store((uint64_t)SteadyMs(), std::memory_order_relaxed);
}

// counts a call of a codec plugin for the monitor
static void SwStat(const CSoftCodec *sw, char module, std::atomic<uint32_t> SwVocoderStats::*counter)
{
	if (sw)
		Stat(sw->stats, module, counter);
}

// counts a decode of a codec plugin and how the frame came out, for the monitor and the stream's report
static void SwDecodeStat(const CSoftCodec *sw, char module, uint16_t streamid, const tcd_frame_info &info)
{
	if (!sw)
		return;
	// a codec plugin's decode goes into the report (TC_REPORT_DEC); tcd's own
	// vocoders were never reported and say nothing of repeats and mutes
	if (!sw->IsBuiltin())
		g_Reports.Decoded(module, streamid, info.flags & TCD_FRAME_REPEAT, info.flags & TCD_FRAME_MUTE);
	if (sw->stats < 0)
		return;
	Stat(sw->stats, module, &SwVocoderStats::decodes);
	auto &st = g_Stats.sw[sw->stats];
	if (info.errors > 0)
		st.error_frames.fetch_add(1, std::memory_order_relaxed);
	if (info.flags & TCD_FRAME_REPEAT)
		st.repeats.fetch_add(1, std::memory_order_relaxed);
	if (info.flags & TCD_FRAME_MUTE)
		st.mutes.fetch_add(1, std::memory_order_relaxed);
}

// a gain numerator (256 = 0 dB) in dB
static float GainDb(int32_t num)
{
	return (num > 0) ? 20.0f * log10f((float)num / 256.0f) : -100.0f;
}

// the monitor: which codecs the module's stream is coded into directly
static void ModuleDirect(const std::shared_ptr<CTranscoderPacket> &packet, uint8_t direct)
{
	const int i = ModuleSlot(packet->GetModule());
	if (i != kModuleOther)
		g_Stats.modules[i].direct.store(direct, std::memory_order_relaxed);
}

// the plugin codec a stream's target goes to (tcd's own vocoders count as
// plugins): nullptr for an AMBE device. A stream not pinned yet gets its pin
// here (Pick, without the stream's counts) when it goes to a plugin: its choice
// is one, or it is a device but no channel would be taken for it now
// (FindChannel, the rule of TakeChannel). One a channel would be taken for is
// left to Pick in ToDStar/ToDmr, which takes it
CSoftCodec *CController::PluginChoice(uint32_t codec, const std::shared_ptr<CTranscoderPacket> &packet)
{
	const int k = ChoiceOfCodec(codec);
	if (k < 0 || codec == TCD_CODEC_M17_1600)
		return nullptr;
	const auto &list = choices[k];
	{
		auto &ms = StateOf(packet->GetStreamKey());
		std::lock_guard<std::mutex> lock(ms.mx);
		auto it = ms.pinned[k].find(packet->GetStreamKey());
		if (it != ms.pinned[k].end())
			return (it->second.choice >= 0 && it->second.choice < int(list.size())) ? list[it->second.choice] : nullptr;
		int c = g_Stats.config.codec_choice[k].load(std::memory_order_relaxed);
		if (c < 0 || c >= int(list.size()))
			return nullptr;
		if (!list[c])
		{
			// a device for new streams: a stream a channel would be taken for now
			// goes the device path (ToDStar, ToDmr take it); else, by the same rule
			// as TakeChannel (the devices phased out or lost, its fixed channel
			// gone, no free one in the pool), it goes to a plugin for its whole
			// transmission, and so may be coded directly from its first frame on.
			// Pick pins it below: a device back in the meantime is taken there
			// instead, and the stream goes the device path whole, not split
			const bool device = k == kChoiceDStar || k == kChoiceDMR;
			if (!device)
				return nullptr;
			std::lock_guard<std::mutex> hw(hw_mux);
			if (FindChannel(k, packet->GetModule()) >= 0)
				return nullptr;
			if (std::none_of(list.begin(), list.end(), [](CSoftCodec *sw) { return sw != nullptr; }))
				return nullptr;
		}
	}
	// pinned now (or before): a plugin, or nullptr for a device's channel
	return list[Pick(k, list.size(), packet, nullptr, nullptr, false)];
}

// the codec `to` of from's plugin, nullptr without one: from the choice lists, set
// at start (no lock, unlike g_Codecs.Get)
CSoftCodec *CController::SiblingOf(const CSoftCodec *from, uint32_t to) const
{
	const int k = ChoiceOfCodec(to);
	if (k < 0)
		return nullptr;
	for (auto *sw : choices[k])
		if (sw && sw->SamePlugin(from) && sw->GetCodec() == to)
			return sw;
	return nullptr;
}

bool CController::Transcode(uint32_t to, CSoftCodec *from, bool decoded, float source_db, const std::shared_ptr<CTranscoderPacket> &packet, uint8_t *direct)
{
	if (!from || !from->HasTranscode())
		return false;
	// a frame not coded directly leaves a transmission on the direct path to the
	// audio path for its rest (its target, if direct, is on the decoder's plugin)
	if (!decoded || !g_Stats.config.transcode_direct.load(std::memory_order_relaxed))
	{
		from->LeaveDirect(packet->GetStreamKey(), packet->IsLast(), SiblingOf(from, to));
		return false;
	}
	auto *sw = PluginChoice(to, packet);
	if (!from->CanTranscode(sw))
		return false;
	float gain_db = source_db;
	switch (to)
	{
	case TCD_CODEC_DSTAR: gain_db += GainDb(outgain_dstar_num) + GainDb(dstar_in_num); break;
	case TCD_CODEC_DMR:   gain_db += GainDb(outgain_dmr_num) + GainDb(ambe_in_num); break;	// all of OutputGainDMR, the bitstream part too
	case TCD_CODEC_P25:   gain_db += GainDb(outgain_imbe_num); break;
	default: return false;
	}
	uint8_t frame[11] = {};
	if (!from->Transcode(packet->GetStreamKey(), packet->GetSequence(), packet->IsLast(), sw, gain_db, frame))
		return false;
	switch (to)
	{
	case TCD_CODEC_DSTAR: packet->SetDStarData(frame); break;
	case TCD_CODEC_DMR:   packet->SetDMRData(frame); break;
	default:              packet->SetP25Data(frame); break;
	}
	SwStat(sw, packet->GetModule(), &SwVocoderStats::transcodes);
	*direct |= uint8_t(to);
	return true;
}

CController::CController() : keep_running(true), ambe_in_num(256), ambe_out_num(256), outgain_dstar_num(256), outgain_dmr_num(256), outgain_usrp_num(256), outgain_imbe_num(256), outgain_m17_num(256)
{
}

bool CController::Start()
{
	UpdateSplits();	// the live config is filled (Main), the devices open below
	outgain_dstar_num = calcNumerator(g_Conf.GetGain(EGainType::outgain_dstar));
	outgain_dmr_num = calcNumerator(g_Conf.GetGain(EGainType::outgain_dmr));
	outgain_usrp_num = calcNumerator(g_Conf.GetGain(EGainType::outgain_usrp));
	outgain_imbe_num = calcNumerator(g_Conf.GetGain(EGainType::outgain_imbe));
	outgain_m17_num = calcNumerator(g_Conf.GetGain(EGainType::outgain_m17));
	m_agcDigital.Configure(g_Conf.GetAGCEnabled(), g_Conf.GetAGCTarget(), g_Conf.GetAGCAttack(), g_Conf.GetAGCRelease(), g_Conf.GetAGCDigitalMaxGainUp(), g_Conf.GetAGCMaxGainDown(), g_Conf.GetAGCDigitalNoiseGate(), g_Conf.GetAGCDigitalGateFloor());
	m_agcAnalog.Configure(g_Conf.GetAGCEnabled(), g_Conf.GetAGCTarget(), g_Conf.GetAGCAttack(), g_Conf.GetAGCRelease(), g_Conf.GetAGCAnalogMaxGainUp(), g_Conf.GetAGCMaxGainDown(), g_Conf.GetAGCAnalogNoiseGate(), g_Conf.GetAGCAnalogGateFloor());
	m_nsAnalog.Configure(g_Conf.GetAGCAnalogNoiseSuppress());

	tcClient.SetPassword(g_Conf.GetPassword());
	tcClient.SetStandby(g_Conf.GetStandbyMods());
	tcClient.SetYsfGain(YsfDifference(), !g_Stats.config.same_mode[CConfigure::kSameDmr].load());	// in the first ping of every connection
	// the workers first: the AMBE devices InitVocoders opens deliver to them
	StartWorkers();
	if (InitVocoders() || tcClient.Open(g_Conf.GetAddress(), g_Conf.GetTCMods(), g_Conf.GetPort()))
	{
		keep_running = false;
		StopWorkers();
		return true;
	}
	reflectorFuture = std::async(std::launch::async, &CController::ReadReflectorThread, this);
	return false;
}

void CController::ReconfigureAGC()
{
	m_agcDigital.Configure(
		g_Stats.config.agc_enabled.load(),
		g_Stats.config.agc_target.load(),
		g_Stats.config.agc_attack.load(),
		g_Stats.config.agc_release.load(),
		g_Stats.config.agc_digital_maxgain_up.load(),
		g_Stats.config.agc_maxgain_down.load(),
		g_Stats.config.agc_digital_noisegate.load(),
		g_Stats.config.agc_digital_gatefloor.load()
	);
	m_agcAnalog.Configure(
		g_Stats.config.agc_enabled.load(),
		g_Stats.config.agc_target.load(),
		g_Stats.config.agc_attack.load(),
		g_Stats.config.agc_release.load(),
		g_Stats.config.agc_analog_maxgain_up.load(),
		g_Stats.config.agc_maxgain_down.load(),
		g_Stats.config.agc_analog_noisegate.load(),
		g_Stats.config.agc_analog_gatefloor.load()
	);
	m_nsAnalog.Configure(g_Stats.config.agc_analog_noisesuppress.load());
	// Also update gain numerators from live config
	ambe_in_num = calcNumerator(g_Stats.config.gain_dmr_in.load());
	ambe_out_num = calcNumerator(g_Stats.config.gain_dmr_out.load());
	dstar_in_num = calcNumerator(g_Stats.config.gain_dstar_in.load());
	dstar_out_num = calcNumerator(g_Stats.config.gain_dstar_out.load());
	outgain_dstar_num = calcNumerator(g_Stats.config.outgain_dstar.load());
	outgain_dmr_num = calcNumerator(g_Stats.config.outgain_dmr.load());
	outgain_usrp_num = calcNumerator(g_Stats.config.outgain_usrp.load());
	outgain_imbe_num = calcNumerator(g_Stats.config.outgain_imbe.load());
	outgain_m17_num = calcNumerator(g_Stats.config.outgain_m17.load());
	UpdateSplits();
	std::lock_guard<std::mutex> lock(hw_mux);
	for (auto &s : slots)
		if (s->dev)
			SetDeviceGains(*s->dev);
}

void CController::Stop()
{
	keep_running = false;

	// the reflector thread and the device watch end first (no new packets), then
	// the workers are woken in their queues and joined (StopWorkers)
	for (auto *f : { &reflectorFuture, &watchFuture })
		if (f->valid())
			f->get();
	StopWorkers();

	tcClient.Close();
	// all closed before any is dropped: a reader still running routes to the others
	for (auto &s : slots)
		if (s->dev && !s->closed)
			s->dev->CloseDevice();
	std::lock_guard<std::mutex> lock(hw_mux);
	for (auto &s : slots)
		s->dev.reset();
}

void CController::ListDevices()
{
	if (!g_Conf.GetNoDevices())
		BindFtdiSio(g_Conf.GetDeviceSerials());
	std::vector<SSerialDevice> devices;
	if (!ListSerialDevices(devices) || devices.empty())
	{
		std::cout << "No USB serial devices found, is the AMBE device plugged in?" << std::endl;
		return;
	}

	std::cout << "Detected USB serial devices:" << std::endl;
	int idx = 0;
	for (const auto &dev : devices)
		std::cout << "  [" << idx++ << "] Serial: " << (dev.serial.empty() ? "(none)" : dev.serial)
		          << "  " << dev.desc << " -> " << dev.devnode
		          << (IsAmbeDevice(dev.desc) ? "  (AMBE)" : IsGenericFtdiName(dev.desc) ? "  (AMBE clone or any USB serial adapter: only with DeviceSerial)" : "") << std::endl;
	std::cout << std::endl;
	std::cout << "Use 'DeviceSerial = <serial>' in tcd.ini to select your AMBE device, 'DeviceSerial = none' for none." << std::endl;
}

bool CController::IsAmbeDevice(const std::string &desc)
{
	return !desc.empty() && IsDvsiName(desc);
}

bool CController::DiscoverFtdiDevices(std::list<std::pair<std::string, std::string>> &found)
{
	// the AMBE devices are used through the kernel's ftdi_sio driver
	const auto &whitelist = g_Conf.GetDeviceSerials();
	if (g_Conf.GetNoDevices())
	{
		if (!whitelist.empty())
			std::cerr << "WARNING: DeviceSerial = none, the other DeviceSerial lines are ignored" << std::endl;
		std::cout << "DeviceSerial = none: no AMBE device is used" << std::endl;
		return false;
	}
	BindFtdiSio(whitelist);

	// none at all is fine with codec plugins; InitVocoders says what is missing
	std::vector<SSerialDevice> devices;
	if (!ListSerialDevices(devices))
		return false;

	for (const auto &dev : devices)
	{
		const std::string sn = dev.serial.empty() ? "(none)" : dev.serial;
		if (whitelist.empty() ? IsAmbeDevice(dev.desc) : IsWhitelisted(dev, whitelist))
		{
			const bool mixed = IsWhitelisted(dev, g_Conf.GetMixedSerials());
			std::cout << "Found AMBE device" << (whitelist.empty() ? "" : " (whitelisted)") << ": " << dev.desc << " (SN=" << sn << ") -> " << dev.devnode << (mixed ? ", mixed" : "") << std::endl;
			found.emplace_back(std::make_pair(dev.devnode, dev.desc));
			if (mixed)
				mixed_nodes.push_back(dev.devnode);
		}
		else if (whitelist.empty() && IsGenericFtdiName(dev.desc))
			std::cout << "Skipping serial device: " << dev.desc << " (SN=" << sn << "), an AMBE clone or any USB serial adapter by its name; "
			          << "if it is an AMBE device, add 'DeviceSerial = " << sn << "' to tcd.ini" << std::endl;
		else
		{
			std::cout << "Skipping serial device" << (whitelist.empty() ? "" : " (not whitelisted)") << ": " << dev.desc << " (SN=" << sn << ")" << std::endl;
		}
	}
	return false;
}

bool CController::InitVocoders()
{
	const std::string modules(g_Conf.GetTCMods());
	for (unsigned int i=0; i<modules.size(); i++)
	{
		auto c = modules.at(i);
		if (c < 'A' || c > 'Z') {
			std::cerr << "Transcoded modules[" << i << "] is not an uppercase letter!" << std::endl;
			return true;
		}
	}

	// the vocoder each choice names in tcd.ini, empty for the default: the
	// device ("dvsi") for D-Star and DMR, tcd's own (op25, codec2) or else the
	// first plugin for P25 and M17
	std::string names[kNumChoices];
	for (int k = 0; k < kNumChoices; k++)
	{
		names[k] = g_Conf.GetCodecChoice(k);
		if (!g_CodecChoices[k].own && names[k] == "dvsi")
			names[k].clear();
	}
	// the software vocoders of the codec plugins: CodecDStar / CodecDMR in tcd.ini
	// put the codec in software, else the devices come first and a plugin only
	// does what no device does
	const std::string &dstar_name = names[kChoiceDStar], &dmr_name = names[kChoiceDMR];
	const bool dstar_named = !dstar_name.empty();
	const bool dmr_named = !dmr_name.empty();
	// how the devices are laid out: a plugin named for one codec leaves the
	// devices to the other; named for both, the devices are laid out as without
	// a name, so the monitor can still switch new streams to them (the names
	// are only where new streams start)
	const bool dstar_forced = dstar_named && !dmr_named;
	const bool dmr_forced = dmr_named && !dstar_named;
	CSoftCodec *dstar_plugin = g_Codecs.Get(TCD_CODEC_DSTAR, dstar_name);
	dmr_sw = g_Codecs.Get(TCD_CODEC_DMR, dmr_name);
	if ((dstar_named && !dstar_plugin) || (dmr_named && !dmr_sw))
	{
		std::cerr << "ERROR: CodecDStar/CodecDMR names no loaded codec plugin that does that codec" << std::endl;
		return true;
	}
	// P25 and M17: tcd's own vocoder or a plugin that does the codec (tcd's own is
	// loaded unless its line is missing and a plugin is chosen, see CCodecPlugins::Load)
	for (int k = 0; k < kNumChoices; k++)
	{
		const auto &ch = g_CodecChoices[k];
		if (ch.own && !names[k].empty() && !g_Codecs.Get(ch.codec, names[k]))
		{
			std::cerr << "ERROR: " << ch.ini << " = " << names[k] << ": no loaded vocoder of that name does " << ch.name << " (" << ch.own << " is tcd's own)" << std::endl;
			return true;
		}
	}

	// the 3000 or 3003 devices that answer
	std::list<std::pair<std::string, std::string>> found;
	if (DiscoverFtdiDevices(found))
		return true;
	std::list<SAmbeDevice> deviceset;
	IdentifyDevices(found, deviceset);

	// "mixed" is for a DV3003 alone; anywhere else it changes nothing
	auto is_mixed = [&](const SAmbeDevice &d) { return std::find(mixed_nodes.begin(), mixed_nodes.end(), d.node) != mixed_nodes.end(); };
	const bool lone_mixed = deviceset.size() == 1 && Edvtype::dv3003 == deviceset.front().type && is_mixed(deviceset.front());
	for (const auto &d : deviceset)
		if (is_mixed(d) && !(lone_mixed && !dstar_forced && !dmr_forced))
			std::cerr << "WARNING: 'mixed' is for a DV3003 alone, without a plugin named for only one of CodecDStar and CodecDMR: ignored for " << d.desc << std::endl;

	if (dstar_named && dmr_named && !deviceset.empty())
		std::cout << "CodecDStar and CodecDMR are set: new streams start in software, the AMBE devices are ready for a switch in the monitor" << std::endl;
	if (lone_mixed && !dstar_forced && !dmr_forced)
	{
		// a DV3003 alone in mixed mode: D-Star on channel 0 and DMR on channels 1 and 2:
		// one module (with the pool: one stream) both ways on the device, a second one
		// its DMR (its D-Star on the plugin, as the D-Star and DMR of the others)
		const auto &dev = deviceset.front();
		const Encoding ch_enc[3] { Encoding::dstar, Encoding::dmrsf, Encoding::dmrsf };
		AddSlot(dev.node, dev.desc, dev.type, dev.baud, Encoding::dmrsf, "mixed", ch_enc);
		AddChannels(kChoiceDStar, 0, { 0 });
		AddChannels(kChoiceDMR, 0, { 1, 2 });
		std::cout << "Mixed mode: " << dev.desc << " (" << dev.node << "), D-Star on channel 0, DMR on channels 1 and 2" << std::endl;
	}
	else if (dstar_forced || dmr_forced || deviceset.size() == 1)
	{
		// one device for one of the two, a plugin for the other
		if (deviceset.empty())
		{
			std::cerr << "Could not find an AMBE device for " << (dstar_forced ? "DMR" : "D-Star") << "!" << std::endl;
			std::cerr << "Run 'tcd --list-devices' to see the connected USB serial devices." << std::endl;
			return true;
		}
		// without a choice in tcd.ini the device does D-Star, a DMR plugin DMR
		const bool device_does_dmr = dstar_forced || (!dmr_forced && !dmr_sw && dstar_plugin);
		if (!device_does_dmr && !dmr_sw)
		{
			std::cerr << "ERROR: A single DVSI device needs a codec plugin for DMR (CodecPlugin = ... in tcd.ini)." << std::endl;
			std::cerr << "       Without one, two devices are needed: 2x DV3000, 2x DV3003," << std::endl;
			std::cerr << "       or one DV3000 + one DV3003 (mixed mode)." << std::endl;
			return true;
		}
		// with the other codec chosen in software every device does this one, by name
		const int k = device_does_dmr ? kChoiceDMR : kChoiceDStar;
		for (const auto &dev : SortedDevices(deviceset))
		{
			const int slot = int(slots.size());
			AddSlot(dev.node, dev.desc, dev.type, dev.baud, device_does_dmr ? Encoding::dmrsf : Encoding::dstar, device_does_dmr ? "dmr" : "dstar");
			for (int c = 0; c < ChannelCount(dev.type); c++)
				AddChannels(k, slot, { uint8_t(c) });
			std::cout << "Using " << dev.desc << " for " << (device_does_dmr ? "DMR" : "D-Star") << std::endl;
		}
	}
	else if (deviceset.size() >= 3)
	{
		// three devices and more (several DV3003, boards of four chips like the
		// USB-3012): every channel of every device, D-Star and DMR in turn, so a
		// pair mostly sits on one chip; the last of an odd number does DMR. The
		// DV3003s first, the single channel DV3000s after them
		const auto devs = SortedDevices(deviceset);
		size_t total = 0;
		for (const auto &d : devs)
			total += ChannelCount(d.type);
		std::cout << devs.size() << " AMBE devices, " << total << " channels: " << total / 2 << " for D-Star, " << total - total / 2 << " for DMR" << std::endl;
		size_t n = 0;
		for (const auto &d : devs)
		{
			const int chans = ChannelCount(d.type);
			Encoding ch_enc[3] { Encoding::dmrsf, Encoding::dmrsf, Encoding::dmrsf };
			int dstars = 0;
			for (int c = 0; c < chans; c++, n++)
			{
				const bool dstar = (0 == n % 2) && (n + 1 != total || 0 == total % 2);
				ch_enc[c] = dstar ? Encoding::dstar : Encoding::dmrsf;
				dstars += dstar ? 1 : 0;
			}
			const int slot = int(slots.size());
			// a DV3003 here always has both codecs (it starts at a multiple of 3)
			if (Edvtype::dv3000 == d.type)
				AddSlot(d.node, d.desc, d.type, d.baud, ch_enc[0], dstars ? "dstar" : "dmr");
			else
				AddSlot(d.node, d.desc, d.type, d.baud, dstars >= 2 ? Encoding::dstar : Encoding::dmrsf, "mixed", ch_enc);
			for (int c = 0; c < chans; c++)
				AddChannels(Encoding::dstar == ch_enc[c] ? kChoiceDStar : kChoiceDMR, slot, { uint8_t(c) });
		}
	}
	else if (deviceset.size() >= 2)
	{
		// Classify each device by type
		SAmbeDevice dv3000_dev{}, dv3003_dev{};
		for (const auto &dev : deviceset)
		{
			if (Edvtype::dv3000 == dev.type)
				dv3000_dev = dev;
			else
				dv3003_dev = dev;
		}

		// Mixed mode: DV3000 (D-Star) + DV3003 (1x D-Star + 2x DMR) = 2 modules
		if (!dv3000_dev.node.empty() && !dv3003_dev.node.empty())
		{
			std::cout << "Mixed mode: " << dv3000_dev.desc << " (" << dv3000_dev.node << ") + "
			          << dv3003_dev.desc << " (" << dv3003_dev.node << ")" << std::endl;
			// DV3000: D-Star of the first module; DV3003: ch0 D-Star of the second,
			// ch1 and ch2 DMR of the first and the second
			const Encoding ch_enc[3] { Encoding::dstar, Encoding::dmrsf, Encoding::dmrsf };
			AddSlot(dv3000_dev.node, dv3000_dev.desc, Edvtype::dv3000, dv3000_dev.baud, Encoding::dstar, "dstar");
			AddSlot(dv3003_dev.node, dv3003_dev.desc, Edvtype::dv3003, dv3003_dev.baud, Encoding::dmrsf, "mixed", ch_enc);
			AddChannels(kChoiceDStar, 0, { 0 });
			AddChannels(kChoiceDStar, 1, { 0 });
			AddChannels(kChoiceDMR, 1, { 1, 2 });
		}
		// Two same-type devices
		else
		{
			const auto dev1 = deviceset.front();
			deviceset.pop_front();
			const auto dev2 = deviceset.front();
			const Edvtype dvtype = dev1.type;
			AddSlot(dev1.node, dev1.desc, dvtype, dev1.baud, Encoding::dstar, "dstar");
			AddSlot(dev2.node, dev2.desc, dvtype, dev2.baud, Encoding::dmrsf, "dmr");
			if (Edvtype::dv3000 == dvtype)
			{
				AddChannels(kChoiceDStar, 0, { 0 });
				AddChannels(kChoiceDMR, 1, { 0 });
			}
			else
			{
				AddChannels(kChoiceDStar, 0, { 0, 1, 2 });
				AddChannels(kChoiceDMR, 1, { 0, 1, 2 });
			}
		}
	}
	else if (dstar_plugin && dmr_sw)
	{
		std::cout << "No AMBE device: D-Star and DMR in software" << std::endl;
	}
	else
	{
		std::cerr << "Could not find an AMBE device!" << std::endl;
		std::cerr << "Run 'tcd --list-devices' to see the connected USB serial devices." << std::endl;
		std::cerr << "Use 'DeviceSerial = <serial>' in tcd.ini to select your AMBE device," << std::endl;
		std::cerr << "or load codec plugins for D-Star and DMR (CodecPlugin = ...)." << std::endl;
		return true;
	}

	// the devices in the monitor, then open them
	g_Stats.config.device_compand.store(g_Conf.GetDeviceCompand());
	// the devices open with the settings of tcd.ini
	device_target = watch_live = LiveDeviceSettings();
	watch_since = std::chrono::steady_clock::now();
	for (size_t i = 0; i < slots.size() && int(i) < CTcdStats::MAX_DEVICES; i++)
	{
		auto &s = *slots[i];
		const std::string usb = GetUsbSerialForDevnode(s.node);
		g_Stats.devices[i].serial = usb.empty() ? s.node : usb;
		g_Stats.devices[i].type = Edvtype::dv3000 == s.type ? "DV3000" : "DV3003";
		g_Stats.devices[i].role = s.role;
		s.stats = int(i);
		g_Stats.num_devices = int(i) + 1;
	}
	for (size_t i = 0; i < slots.size(); i++)
	{
		auto &s = *slots[i];
		s.dev = OpenSlot(int(i), s.node);
		if (!s.dev)
			return true;
	}
	// the fixed channels in the order of DeviceModules, then of Modules
	g_Stats.SetDeviceOrder(g_Conf.GetDeviceMods(), modules);
	const std::string order(g_Stats.DeviceOrder(modules));
	for (int k : { kChoiceDStar, kChoiceDMR })
		hw_modules[k] = order.substr(0, std::min(hw_channels[k].size(), order.size()));
	g_Stats.pool_available.store(HwAny(kChoiceDStar) || HwAny(kChoiceDMR));
	g_Stats.config.device_pool.store(g_Conf.GetDevicePool() && g_Stats.pool_available.load() ? 1 : 0);
	if (Pool())
	{
		for (int k : { kChoiceDStar, kChoiceDMR })
			if (HwAny(k))
			{
				std::cout << g_CodecChoices[k].label << ": a pool of " << hw_channels[k].size() << " AMBE channel" << (hw_channels[k].size() > 1 ? "s" : "") << " (";
				for (size_t c = 0; c < hw_channels[k].size(); c++)
					std::cout << (c ? ", " : "") << ChannelName(k, c);
				std::cout << ") for the streams of any module" << std::endl;
			}
	}
	else
	{
		for (size_t m = 0; m < order.size(); m++)
		{
			std::string line;
			for (int k : { kChoiceDStar, kChoiceDMR })
				if (m < hw_channels[k].size())
					line += std::string(line.empty() ? "" : " + ") + g_CodecChoices[k].label + "(" + ChannelName(k, m) + ")";
			if (!line.empty())
				std::cout << "  Module " << order[m] << ": " << line << std::endl;
		}
	}

	// what may do D-Star and DMR: the device first, then every plugin that has the
	// codec; P25 and M17: tcd's own OP25 vocoder or Codec2 first when loaded, then
	// the plugins. The monitor switches between them, CodecDStar/CodecDMR/CodecP25/
	// CodecM17 is the start
	// DStarGainIn/Out and DmrGainIn/Out for the plugins, in software as a device
	// applies them, from the first stream on (ReconfigureAGC keeps them current)
	dstar_in_num = calcNumerator(g_Conf.GetGain(EGainType::dstarin));
	dstar_out_num = calcNumerator(g_Conf.GetGain(EGainType::dstarout));
	ambe_in_num = calcNumerator(g_Conf.GetGain(EGainType::dmrin));
	ambe_out_num = calcNumerator(g_Conf.GetGain(EGainType::dmrout));
	for (int k = 0; k < kNumChoices; k++)
	{
		const auto &ch = g_CodecChoices[k];
		auto &options = g_Stats.codec_options[k];
		const bool device = (k == kChoiceDStar || k == kChoiceDMR) && HwAny(k);
		if (device)
		{
			choices[k].push_back(nullptr);
			options.push_back("dvsi");
		}
		for (auto *sw : g_Codecs.All(ch.codec))
		{
			choices[k].push_back(sw);
			options.push_back(sw->GetName());
			if (g_Stats.num_sw < CTcdStats::MAX_SW)
			{
				auto &st = g_Stats.sw[g_Stats.num_sw];
				st.name = sw->IsBuiltin() && ch.own_row ? ch.own_row : sw->GetName();
				st.codec = ch.key;
				st.builtin = sw->IsBuiltin();
				sw->stats = g_Stats.num_sw++;
			}
		}
		int start = 0;
		for (size_t i = 0; i < options.size(); i++)
			if (!names[k].empty() && options[i] == names[k])
				start = int(i);
		g_Stats.config.codec_choice[k].store(start, std::memory_order_relaxed);
		std::string list;
		for (size_t i = 0; i < options.size(); i++)
			list += (i ? ", " : "") + options[i] + (int(i) == start ? " (now)" : "");
		std::cout << ch.label << ": " << list << std::endl;
	}
	// M17 1600 goes with the M17 choice: the plugin's 1600 codec when it has one,
	// it counts in the plugin's M17 entry; else tcd's own Codec2, when loaded
	// (counted in its own entry)
	CSoftCodec *own1600 = g_Codecs.Get(TCD_CODEC_M17_1600, g_CodecChoices[kChoiceM17].own);
	for (auto *sw : choices[kChoiceM17])
	{
		CSoftCodec *sw1600 = sw ? g_Codecs.Get(TCD_CODEC_M17_1600, sw->GetName()) : nullptr;
		// one CSoftCodec per plugin and codec: the same entry each time, so it
		// does not matter how often this runs
		if (sw1600)
			sw1600->stats = sw->stats;
		m17_1600_choices.push_back(sw1600 ? sw1600 : own1600);
		if (sw && !sw1600 && !own1600)
			std::cout << "WARNING: " << sw->GetName() << " has no Codec2 1600 and codec2 is not loaded: M17 voice+data streams on it stay silent" << std::endl;
		else if (sw && !sw1600)
			std::cout << "M17: " << sw->GetName() << " has no Codec2 1600, its voice+data streams go to " << own1600->GetName() << std::endl;
	}
	// the modules beyond the devices' channels go to a plugin
	for (int k : { kChoiceDStar, kChoiceDMR })
	{
		const std::string &hw = hw_modules[k];
		const auto &list = choices[k];
		const char *label = g_CodecChoices[k].label;
		std::string rest;
		for (char m : modules)
			if (std::string::npos == hw.find(m))
				rest += m;
		const bool plugin = std::count(list.begin(), list.end(), nullptr) < (long)list.size();
		if (!hw.empty() && !rest.empty() && !Pool())
			std::cout << label << ": modules " << hw << " on the devices, " << rest << (plugin ? " on a codec plugin" : "") << std::endl;
		if (!hw.empty() && Pool() && plugin)
			std::cout << label << ": a stream that finds no free AMBE channel goes to a codec plugin" << std::endl;
		if (!rest.empty() && !plugin)
		{
			std::cerr << "ERROR: the devices do " << label << " for " << (hw.empty() ? std::string("no module") : "modules " + hw) << " only; modules " << rest
			          << " need a codec plugin for " << label << " (CodecPlugin = ...) or fewer Modules" << std::endl;
			return true;
		}
	}
	{
		// the direct path needs one plugin with transcode for two of D-Star, DMR and P25
		auto pair = [](uint32_t a, uint32_t b) {
			for (auto *sw : g_Codecs.All(a))
				if (sw->CanTranscode(g_Codecs.Get(b, sw->GetName())))
					return true;
			return false;
		};
		const bool any = pair(TCD_CODEC_DSTAR, TCD_CODEC_DMR) || pair(TCD_CODEC_DSTAR, TCD_CODEC_P25) || pair(TCD_CODEC_DMR, TCD_CODEC_P25);
		g_Stats.transcode_available.store(any, std::memory_order_relaxed);
		if (any)
			std::cout << "Transcode = " << (g_Stats.config.transcode_direct.load() ? "direct" : "audio") << ": a codec plugin can code D-Star, DMR/YSF and P25 from each other's frames" << std::endl;
	}
	// a device may be phased out from the monitor when a plugin does its codecs
	for (size_t i = 0; i < slots.size(); i++)
		if (slots[i]->stats >= 0)
			g_Stats.devices[slots[i]->stats].can_out.store(UncoveredChoice(int(i)) < 0);

	for (auto &s : slots)
	{
		s->dev->Start();
		s->up = true;
		if (s->stats >= 0)
			g_Stats.devices[s->stats].online.store(true);
	}
	// a lost device comes back here while tcd runs
	if (!slots.empty())
		watchFuture = std::async(std::launch::async, &CController::DeviceWatchThread, this);

	return false;
}

// Encapsulate the incoming STCPacket into a CTranscoderPacket and push it into the appropriate queue
// based on packet's codec_in.
void CController::ReadReflectorThread()
{
	SetThreadName("tcd-reflector");
	uint32_t reconf_counter = 0;
	while (keep_running)
	{
		// what OutputGainYSF differs from OutputGainDMR goes to the reflector with the pings, a change at once
		tcClient.SetYsfGain(YsfDifference(), !g_Stats.config.same_mode[CConfigure::kSameDmr].load(std::memory_order_relaxed));
		// preemptively check the connection(s)...
		tcClient.ReConnect();
		WorkerStatsTick();

		// Every ~1s: re-read config + age idle modules
		if (++reconf_counter >= 10)
		{
			reconf_counter = 0;
			ReconfigureAGC();

			// Age idle timers and reset stale modules
			for (char mod : g_Conf.GetTCMods())
			{
				const int idx = ModuleSlot(mod);
				if (idx == kModuleOther) continue;
				auto &ms = g_Stats.modules[idx];
				float idle = ms.last_activity.load(std::memory_order_relaxed);
				if (idle < 1.0e6f)  // whole seconds stay exact in a float far beyond this
					ms.last_activity.store(idle + 1.0f, std::memory_order_relaxed);
				// Reset display after 2s of no packets
				if (idle >= 2.0f && ms.codec_in.load(std::memory_order_relaxed) != 0)
				{
					ms.codec_in.store(0, std::memory_order_relaxed);
					ms.direct.store(0, std::memory_order_relaxed);
					ms.stream_id.store(0, std::memory_order_relaxed);
					ms.rms_in.store(-100.0f, std::memory_order_relaxed);
					ms.peak_in.store(-100.0f, std::memory_order_relaxed);
					ms.rms_out.store(-100.0f, std::memory_order_relaxed);
					ms.peak_out.store(-100.0f, std::memory_order_relaxed);
					ms.agc_gain_db.store(0.0f, std::memory_order_relaxed);
					ms.agc_gate.store(false, std::memory_order_relaxed);
					ms.agc_gate_count.store(0, std::memory_order_relaxed);
				}
			}

			// Sync DVSI device stats (buf_depth, active channels)
			{
				const auto now_ms = (uint64_t)SteadyMs();
				for (int di = 0; di < g_Stats.num_devices; di++)
				{
					auto &ds = g_Stats.devices[di];
					// Reset stale channels (2s timeout)
					for (int ch = 0; ch < DeviceStats::MAX_CHANNELS; ch++)
					{
						uint64_t last = ds.ch_last_ms[ch].load(std::memory_order_relaxed);
						if (last > 0 && (now_ms - last) > 2000)
							ds.ch_module[ch].store(' ', std::memory_order_relaxed);
					}
				}
				std::lock_guard<std::mutex> lock(hw_mux);
				for (auto &s : slots)
					if (s->dev && s->stats >= 0)
						g_Stats.devices[s->stats].buf_depth.store(s->up ? s->dev->GetBufferDepth() : 0, std::memory_order_relaxed);
				// whether a device may be phased out now (a plugin or, in the pool, the
				// other devices take its streams)
				for (size_t i = 0; i < slots.size(); i++)
					if (slots[i]->stats >= 0)
						g_Stats.devices[slots[i]->stats].can_out.store(slots[i]->draining || slots[i]->out || UncoveredChoice(int(i)) < 0, std::memory_order_relaxed);
				// the hardware channels of each codec: in service, and of them in use
				for (int k : { kChoiceDStar, kChoiceDMR })
				{
					int total = 0, busy = 0;
					for (const auto &c : hw_channels[k])
						if (Usable(c))
						{
							total++;
							busy += c.busy ? 1 : 0;
						}
					g_Stats.hw_total[k].store(total, std::memory_order_relaxed);
					g_Stats.hw_busy[k].store(busy, std::memory_order_relaxed);
				}
			}

			// Sync the stats of the codec plugins
			{
				const auto now_ms = (uint64_t)SteadyMs();
				for (int i = 0; i < g_Stats.num_sw; i++)
				{
					auto &st = g_Stats.sw[i];
					uint64_t last = st.last_active_ms.load(std::memory_order_relaxed);
					if (last > 0 && (now_ms - last) > 2000)
						st.active_module.store(' ', std::memory_order_relaxed);
				}
				for (int k = 0; k < kNumChoices; k++)
					for (size_t i = 0; i < choices[k].size(); i++)
					{
						auto *sw = choices[k][i];
						if (!sw || sw->stats < 0 || sw->IsBuiltin())
							continue;	// tcd's own show no stream count (every module)
						auto &st = g_Stats.sw[sw->stats];
						// a plugin's M17 entry counts its M17 1600 streams as well
						// (not those of tcd's Codec2 standing in for it)
						auto *sw1600 = k == kChoiceM17 ? m17_1600_choices[i] : nullptr;
						if (sw1600 && sw1600->GetPlugin() != sw->GetPlugin())
							sw1600 = nullptr;
						st.cached_streams.store(sw->Streams() + (sw1600 ? sw1600->Streams() : 0), std::memory_order_relaxed);
					}
				PurgePinned();
				// the states of streams quiet for 30 s, on modules where no new stream came
				g_Codecs.Purge();
				m_agcDigital.Purge();
				m_agcAnalog.Purge();
				m_ambeGain.Purge();
			}
		}

		// Check if at least one module has an open FD
		{
			bool conn = false;
			for (char m : g_Conf.GetTCMods())
			{
				const bool linked = tcClient.GetFD(m) >= 0;
				conn = conn || linked;
				if (ModuleSlot(m) != kModuleOther)
					g_Stats.modules[ModuleSlot(m)].linked.store(linked, std::memory_order_relaxed);
			}
			g_Stats.reflector.connected.store(conn, std::memory_order_relaxed);
		}

		std::queue<std::unique_ptr<STCPacket>> queue;
		// wait up to 100 ms to read something on the unix port
		tcClient.Receive(queue, 100);
		// the streams whose audio is through: their reports to the reflector
		g_Reports.Flush([this](const STCPacket &report) { if (tcClient.GetFD(report.module) >= 0) tcClient.Send(&report); });
		// If no module is connected, poll returns instantly (all FDs -1).
		// Sleep to avoid busy-spinning the loop.
		if (queue.empty())
		{
			bool any_connected = false;
			for (char m : g_Conf.GetTCMods())
				if (tcClient.GetFD(m) >= 0) { any_connected = true; break; }
			if (!any_connected)
				std::this_thread::sleep_for(std::chrono::milliseconds(100));
		}
		while (! queue.empty())
		{
			// create a shared pointer to a new packet
			// there is only one CTranscoderPacket created for each new STCPacket received from the reflector
			auto packet = std::make_shared<CTranscoderPacket>(*queue.front());
			queue.pop();
			g_Stats.PacketIn(packet->GetModule(), packet->GetStreamId(), packet->GetCodecIn());
			// a D-Star end frame whose voice bytes are the end pattern carries no
			// voice: it is transcoded as the silence frame, not decoded as it is
			if (ECodecType::dstar == packet->GetCodecIn() && AmbeFrameCheck::DStarEndPattern(packet->GetDStarData()))
				packet->SetDStarData(AmbeFrameCheck::DSTAR_SILENCE);
			{
				// the FEC of an AMBE frame as it came, for the stream's report
				int fec = -1;
				bool unc = false;
				if (ECodecType::dstar == packet->GetCodecIn() || ECodecType::dmr == packet->GetCodecIn())
				{
					const SAmbeFec r = ECodecType::dstar == packet->GetCodecIn() ? AmbeFrameCheck::DStar(packet->GetDStarData()) : AmbeFrameCheck::Dmr(packet->GetDMRData());
					fec = r.errors;
					unc = r.uncorrectable;
				}
				g_Reports.FrameIn(packet->GetModule(), packet->GetStreamId(), packet->GetCodecIn(), packet->IsLast(), packet->GetSequence(), fec, unc);
			}
			g_Stats.reflector.packets_rx.fetch_add(1, std::memory_order_relaxed);
			// Idle reset is handled by 2s timeout in reconf loop
			// (not here, because the packet still flows through the pipeline
			// and Route functions would overwrite the reset values)
			// on to the module's worker
			ToWorker(packet);
		}
	}
}

// the CPU cores tcd may use: those of its affinity mask (docker --cpuset-cpus),
// at most its cgroup's CPU quota rounded up (docker --cpus); the host's cores elsewhere
static int UsableCores(void)
{
	int cores = int(std::thread::hardware_concurrency());
#if defined(__linux__)
	cpu_set_t set;
	CPU_ZERO(&set);
	if (0 == sched_getaffinity(0, sizeof(set), &set) && CPU_COUNT(&set) > 0)
		cores = CPU_COUNT(&set);
	// the process's cgroup (/proc/self/cgroup): v2 "0::/<path>", v1 "<n>:cpu,cpuacct:/<path>"
	std::string v2, v1;	// empty: none (a path always starts with '/')
	{
		std::ifstream cg("/proc/self/cgroup");
		std::string line;
		while (std::getline(cg, line))
		{
			const auto a = line.find(':');
			if (a == std::string::npos)
				continue;
			const auto b = line.find(':', a + 1);
			if (b == std::string::npos)
				continue;
			const std::string ctrl = line.substr(a + 1, b - a - 1), path = line.substr(b + 1);
			if (ctrl.empty() && line.compare(0, a, "0") == 0)
				v2 = path;
			else if (("," + ctrl + ",").find(",cpu,") != std::string::npos)
				v1 = path;
		}
	}
	// without a line for them: the hierarchy's top (a container sees its own there)
	if (v2.empty() && v1.empty())
	{
		v2 = "/";
		v1 = "/";
	}
	// v2: cpu.max ("<quota> <period>" or "max <period>") of its cgroup and those above
	// it (v2 has cgroup namespaces): the smallest counts, rounded up to whole cores
	for (std::string path = v2; !path.empty(); )
	{
		std::ifstream f("/sys/fs/cgroup" + (path == "/" ? std::string() : path) + "/cpu.max");
		std::string q;
		long p = 0;
		if (f >> q >> p && q != "max" && p > 0 && atol(q.c_str()) > 0)
			cores = std::min<long>(cores, (atol(q.c_str()) + p - 1) / p);
		if (path == "/")
			break;
		const auto slash = path.find_last_of('/');
		path = slash == 0 || slash == std::string::npos ? std::string("/") : path.substr(0, slash);
	}
	// cgroup v1: cpu.cfs_quota_us (-1: none) and cpu.cfs_period_us of tcd's own cgroup
	// and of the mount's top (a container sees its own there), at the first mount
	// there is; not the levels between (in a container a host path's levels can be
	// other cgroups of the container's)
	if (!v1.empty())
		for (const char *mount : { "/sys/fs/cgroup/cpu", "/sys/fs/cgroup/cpu,cpuacct" })
		{
			if (0 != access(mount, F_OK))
				continue;
			std::vector<std::string> dirs{ std::string(mount) };
			if (v1 != "/")
				dirs.insert(dirs.begin(), std::string(mount) + v1);	// its own first, then the top
			for (const auto &dir : dirs)
			{
				std::ifstream fq(dir + "/cpu.cfs_quota_us"), fp(dir + "/cpu.cfs_period_us");
				long q = 0, p = 0;
				if (fq >> q && fp >> p && q > 0 && p > 0)
					cores = std::min<long>(cores, (q + p - 1) / p);
			}
			break;
		}
#endif
	return std::max(1, cores);
}

void CController::StartWorkers(void)
{
	const std::string mods(g_Conf.GetTCMods());
	int n = g_Conf.GetWorkers();
	if (n <= 0)
		n = UsableCores();
	n = std::max(1, std::min(n, int(mods.size())));	// at most 26, a worker per module
	static_assert(CTcdStats::MAX_WORKERS >= 26, "a worker per module at most, 26");
	// the modules in turn, in the order of Modules and StandbyModules
	std::vector<std::string> of(n);
	for (size_t i = 0; i < mods.size(); i++)
	{
		worker_of[ModuleSlot(mods[i])] = int(i % size_t(n));
		of[i % size_t(n)] += mods[i];
	}
	for (int i = 0; i < n; i++)
		workers.push_back(std::make_unique<SWorker>());
	for (int i = 0; i < n; i++)
		g_Stats.workers[i].modules = of[i];
	worker_tick = std::chrono::steady_clock::now();
	g_Stats.num_workers.store(n);
	for (int i = 0; i < n; i++)
		workers[i]->thread = std::thread(&CController::WorkerThread, this, i);
	std::cout << n << (n == 1 ? " module worker:" : " module workers:");
	for (const auto &m : of)
		std::cout << " " << m;
	std::cout << std::endl;
}

void CController::StopWorkers(void)
{
	// a job that comes after (a device's answer) is dropped by the queue
	for (auto &w : workers)
		w->queue.Shutdown();
	for (auto &w : workers)
		if (w->thread.joinable())
			w->thread.join();
	for (auto &w : workers)
		w->queue.TakeAll();	// the jobs left: dropped now (pop leaves them for TakeAll)
}

void CController::WorkerThread(int i)
{
	char name[16];
	snprintf(name, sizeof(name), "tcd-worker%d", i);
	SetThreadName(name);
	auto &w = *workers[i];
	SJob job;
	while (w.queue.pop(job))
	{
		const auto start = std::chrono::steady_clock::now();
		const int64_t start_ns = std::max<int64_t>(1, SteadyNs(start));
		const uint32_t waited = uint32_t(std::min<int64_t>(UINT32_MAX, std::chrono::duration_cast<std::chrono::microseconds>(start - job.queued).count()));
		for (uint32_t prev = w.wait_us.load(std::memory_order_relaxed); waited > prev && !w.wait_us.compare_exchange_weak(prev, waited, std::memory_order_relaxed); )
			;
		if (TooLate(job, start))
		{
			job.packet.reset();
			job.answer.reset();
			continue;
		}
		w.job_start_ns.store(start_ns, std::memory_order_release);
		try
		{
			RunJob(job);
		}
		catch (const std::exception &e)
		{
			// one frame lost, not tcd: the other modules of the worker go on
			std::cerr << "Worker " << i << ": a frame of module " << job.packet->GetModule() << " failed: " << e.what() << std::endl;
		}
		job.packet.reset();
		job.answer.reset();
		const int64_t end_ns = SteadyNs(std::chrono::steady_clock::now());
		// the running job's mark off first: a tick in between misses this job's
		// time for now (the next one has it), it never counts it twice
		w.job_start_ns.store(0, std::memory_order_release);
		w.busy_ns.fetch_add(uint64_t(std::max<int64_t>(0, end_ns - start_ns)), std::memory_order_release);
	}
}

// what is never dropped, by the queue's bound or as too late: a device's answer
// (that frame is done), a stream's last frame (its states, channel and line end
// with it) and its first (the direct path, Transcode, starts there only)
bool CController::MustKeep(const SJob &job)
{
	return job.answer.has_value() || job.packet->IsLast() || 0 == job.packet->GetSequence();
}

// a dropped frame: its stream goes on, so its report waits and its AMBE channels
// stay its own (PurgePinned frees a channel quiet for 1.5 s)
void CController::DroppedFrame(const std::shared_ptr<CTranscoderPacket> &packet)
{
	g_Reports.Touch(packet->GetModule(), packet->GetStreamId());
	auto &ms = StateOf(packet->GetStreamKey());
	std::lock_guard<std::mutex> lock(ms.mx);
	const auto now = std::chrono::steady_clock::now();
	// its stream line too (PurgePinned puts out a line quiet for 5 s)
	auto log = ms.stream_log.find(packet->GetStreamKey());
	if (log != ms.stream_log.end())
		log->second.last = now;
	for (int k : { kChoiceDStar, kChoiceDMR })
	{
		auto it = ms.pinned[k].find(packet->GetStreamKey());
		if (it == ms.pinned[k].end())
			continue;
		it->second.last = now;
		if (it->second.hw >= 0)
		{
			std::lock_guard<std::mutex> hw(hw_mux);
			auto &c = hw_channels[k][it->second.hw];
			if (c.busy && c.module == packet->GetModule() && c.streamid == packet->GetStreamId())
				c.last = now;
		}
	}
}

// a packet from the reflector that waited longer than WORKER_JOB_MAX_AGE for its
// worker is dropped: that late it is of no use to urfd, and the worker catches up
// (its channels and reports stay in time). Not what MustKeep keeps. A second
// packet whose first is missing is coded against silence (SStoreTag).
// In the module's worker
bool CController::TooLate(const SJob &job, std::chrono::steady_clock::time_point now)
{
	if (MustKeep(job))
		return false;
	const int slot = ModuleSlot(job.packet->GetModule());
	const bool drop = now - job.queued > WORKER_JOB_MAX_AGE;
	if (drop)
	{
		DroppedFrame(job.packet);
		auto &w = *workers[worker_of[slot]];
		if (OncePerSecond(w.told_late))
			std::cerr << "Worker " << worker_of[slot] << " (modules " << g_Stats.workers[worker_of[slot]].modules << ") is behind: frames older than "
			          << std::chrono::duration_cast<std::chrono::milliseconds>(WORKER_JOB_MAX_AGE).count() << " ms dropped" << std::endl;
	}
	return drop;
}

void CController::WorkerStatsTick(void)
{
	// once a second: the reflector loop runs more often while packets come
	const auto now = std::chrono::steady_clock::now();
	const double elapsed = std::chrono::duration<double>(now - worker_tick).count();
	if (elapsed < 1.0)
		return;
	worker_tick = now;
	const int64_t now_ns = SteadyNs(now);
	for (size_t i = 0; i < workers.size(); i++)
	{
		auto &w = *workers[i];
		// the time in jobs done, and of the one it is in so far; read again when a
		// job ended in between, so it is not counted twice
		uint64_t busy;
		for (int tries = 0; ; tries++)
		{
			// acquire: a busy_ns with a job's time comes with its job_start_ns cleared
			const uint64_t done = w.busy_ns.load(std::memory_order_acquire);
			const int64_t start = w.job_start_ns.load(std::memory_order_acquire);
			if (w.busy_ns.load(std::memory_order_acquire) != done && tries < 3)
				continue;
			busy = done + uint64_t(start > 0 && now_ns > start ? now_ns - start : 0);
			break;
		}
		const double pct = busy > w.last_busy_ns ? double(busy - w.last_busy_ns) / 1e9 / elapsed * 100.0 : 0.0;
		w.last_busy_ns = std::max(w.last_busy_ns, busy);
		g_Stats.workers[i].busy_pct.store(float(std::min(100.0, pct)), std::memory_order_relaxed);
		g_Stats.workers[i].wait_ms.store(float(w.wait_us.exchange(0, std::memory_order_relaxed)) / 1000.0f, std::memory_order_relaxed);
	}
}

void CController::ToWorker(std::shared_ptr<CTranscoderPacket> packet, const SDeviceAnswer *answer)
{
	if (workers.empty())
		return;	// not started
	const int w = worker_of[ModuleSlot(packet->GetModule())];
	SJob job{ std::move(packet), std::nullopt, std::chrono::steady_clock::now() };
	if (answer)
		job.answer = *answer;
	// a worker that cannot keep up (a send that blocks, a plugin that hangs) takes
	// at most WORKER_QUEUE_MAX packets from the reflector, some seconds of its
	// modules; more are dropped, said once a second at most. A device's answer is
	// always taken: the device's FIFO bounds them, and the frame is done there
	auto &wk = *workers[w];
	const bool always = MustKeep(job);
	const bool taken = wk.queue.push(std::move(job), always ? SIZE_MAX : WORKER_QUEUE_MAX) != 0;
	if (!taken && job.packet)	// a refused job stays here (push moves only what it takes)
		DroppedFrame(job.packet);
	if (!taken && keep_running)
	{
		if (OncePerSecond(wk.told_full))
			std::cerr << "Worker " << w << " (modules " << g_Stats.workers[w].modules << ") is " << WORKER_QUEUE_MAX << " jobs behind: frames dropped" << std::endl;
	}
}

void CController::DeviceAnswer(std::shared_ptr<CTranscoderPacket> packet, const SDeviceAnswer &answer)
{
	ToWorker(std::move(packet), &answer);
}

void CController::RunJob(SJob &job)
{
	const auto &packet = job.packet;
	if (!job.answer.has_value())
	{
		StageIn(packet);	// from the reflector
		return;
	}
	const bool dstar = Encoding::dstar == job.answer->enc;
	if (job.answer->audio)
		packet->SetAudioSamples(job.answer->pcm, false);
	else if (dstar)
		packet->SetDStarData(job.answer->ambe);
	else
		packet->SetDMRData(job.answer->ambe);
	// a lost answer (silence in its place) counts as a frame that did not decode
	// the GainOut the device decoded with and its GainIn, for the same mode
	const SDeviceGains dev{ float(job.answer->gain_out), float(job.answer->gain_in) };
	if (dstar)
		RouteDstPacket(packet, nullptr, !job.answer->lost, 256, &dev);
	else
		RouteDmrPacket(packet, !job.answer->lost, &dev);
}

void CController::StageIn(std::shared_ptr<CTranscoderPacket> packet)
{
	switch (packet->GetCodecIn())
	{
	case ECodecType::dstar:
		ToDStar(packet);
		break;
	case ECodecType::dmr:
		ToDmr(packet);
		break;
	case ECodecType::p25:
		IMBEtoAudio(packet);
		break;
	case ECodecType::usrp:
		AnalogToAudio(packet, "usrp");
		break;
	case ECodecType::svx:
		AnalogToAudio(packet, "svx");
		break;
	case ECodecType::c2_1600:
	case ECodecType::c2_3200:
		Codec2toAudio(packet);
		break;
	default:
		Dump(packet, "ERROR: Received a reflector packet with unknown Codec:");
		break;
	}
}

void CController::SendIfDone(const std::shared_ptr<CTranscoderPacket> &packet)
{
	if (packet->AllCodecsAreSet() && packet->HasNotBeenSent())
		SendToReflector(packet);
}

// 4th order Butterworth high-pass, 300 Hz at 8 kHz, two biquads (direct form II
// transposed). The IMBE decoder puts 4-5 dB more energy below 120 Hz than the
// original had, which throws Codec2's pitch and voicing estimation off: P25 to
// M17 drops to PESQ 1.3-1.7, with this filter 2.3-3.1. Other sources do not gain
// from it consistently, so only P25 goes through it.
void CController::HighPass(char module, uint16_t streamid, int16_t *samples)
{
	static const float sos[2][5] = {	// b0 b1 b2 a1 a2
		{ 0.734407998f, -1.468815996f, 0.734407998f, -1.5997196711f, 0.6451760153f },
		{ 1.0f, -2.0f, 1.0f, -1.7852530573f, 0.8359813686f }
	};
	auto &hp = c2_highpass[ModuleSlot(module)];
	if (hp.streamid != streamid)
	{
		hp = SHighPass{ {{0.0f, 0.0f}, {0.0f, 0.0f}}, streamid };
	}
	for (int i = 0; i < 160; i++)
	{
		float x = samples[i];
		for (int k = 0; k < 2; k++)
		{
			const float y = sos[k][0] * x + hp.z[k][0];
			hp.z[k][0] = sos[k][1] * x - sos[k][3] * y + hp.z[k][1];
			hp.z[k][1] = sos[k][2] * x - sos[k][4] * y;
			x = y;
		}
		samples[i] = int16_t(std::max(-32768.0f, std::min(32767.0f, roundf(x))));
	}
}

// This is only called when codec_in was not M17. Obviously, the incoming
// packet was already decoded to audio.
// This might complete the packet. If so, send it back to the reflector

void CController::AudiotoCodec2(std::shared_ptr<CTranscoderPacket> packet)
{
	int16_t gained[160];
	memcpy(gained, packet->GetAudioSamples(), sizeof(gained));
	ApplyGain(gained, 160, outgain_m17_num);
	if (ECodecType::p25 == packet->GetCodecIn())
		HighPass(packet->GetModule(), packet->GetStreamId(), gained);

	uint8_t m17data[16] = {};
	memcpy(m17data + 8, C2_3200_SILENCE, sizeof(C2_3200_SILENCE));
	const int slot = ModuleSlot(packet->GetModule());
	if (packet->IsSecond())
	{
		// the first half of its payload, or silence when that one did not come here
		// (dropped as too late, lost before urfd): not a half of an older payload
		if (data_tag[slot].Of(packet))
			memcpy(m17data, data_store[slot], 8);
		else
			memcpy(m17data, C2_3200_SILENCE, 8);
		EncodeM17(packet, gained, m17data+8);
		packet->SetM17Data(m17data);
	}
	else
	{
		EncodeM17(packet, gained, m17data);
		memcpy(data_store[slot], m17data, 8);
		data_tag[slot].Set(packet);
		packet->SetM17Data(m17data);
	}

	// we might be all done...
	SendIfDone(packet);
}

void CController::EncodeM17(const std::shared_ptr<CTranscoderPacket> &packet, const int16_t *gained, uint8_t *bits)
{
	auto *sw = SwCodec(TCD_CODEC_M17, packet);
	if (!sw || !sw->Encode(packet->GetStreamKey(), packet->GetSequence(), packet->IsLast(), gained, bits))
		memcpy(bits, C2_3200_SILENCE, sizeof(C2_3200_SILENCE));
	SwStat(sw, packet->GetModule(), &SwVocoderStats::encodes);
}

bool CController::DecodeM17(const std::shared_ptr<CTranscoderPacket> &packet, const uint8_t *bits, bool is1600, int16_t *pcm)
{
	auto *sw = SwCodec(is1600 ? TCD_CODEC_M17_1600 : TCD_CODEC_M17, packet);
	tcd_frame_info info{ 0, 0 };
	const bool decoded = sw && sw->Decode(packet->GetStreamKey(), packet->GetSequence(), packet->IsLast(), bits, pcm, &info);
	if (!decoded)
		memset(pcm, 0, (is1600 ? 320 : 160) * sizeof(int16_t));
	SwDecodeStat(sw, packet->GetModule(), packet->GetStreamId(), info);
	return decoded;
}

// the AGC on one 20 ms half of an M17 payload, its gain into the frame for M17 -> M17
void CController::M17Half(const std::shared_ptr<CTranscoderPacket> &packet, int16_t *tmp, bool decoded)
{
	g_Stats.UpdateLevelsIn(packet->GetModule(), tmp, 160);
	float agc_db; bool agc_gate;
	m_agcDigital.Process(tmp, 160, packet->GetStreamKey(), agc_db, agc_gate);
	g_Stats.UpdateAGC(packet->GetModule(), agc_db, agc_gate);
	M17SameCodecGain(packet, agc_db, decoded);
	packet->SetAudioSamples(tmp, false);
}

// an M17 packet: decoded to audio, then coded to D-Star, DMR, P25 and USRP
void CController::Codec2toAudio(std::shared_ptr<CTranscoderPacket> packet)
{
	const int slot = ModuleSlot(packet->GetModule());
	if (packet->IsSecond())
	{
		if (packet->GetCodecIn() == ECodecType::c2_1600)
		{
			// the payload was decoded with the first packet; a plugin's state
			// learns here that the transmission ended
			if (packet->IsLast())
				if (auto *sw = SwCodec(TCD_CODEC_M17_1600, packet))
					sw->End(packet->GetStreamKey(), false);
			// the payload's second half from its first packet, or silence when that
			// one did not come here (dropped as too late, lost before urfd)
			int16_t tmp[160] = {};
			const bool stored = audio_tag[slot].Of(packet);
			if (stored)
				memcpy(tmp, audio_store[slot], sizeof(tmp));
			M17Half(packet, tmp, stored && audio_decoded[slot]);
		}
		else /* codec_in is ECodecType::c2_3200 */
		{
			int16_t tmp[160];
			const bool decoded = DecodeM17(packet, packet->GetM17Data()+8, false, tmp);
			M17Half(packet, tmp, decoded);
		}
	}
	else /* it's a "first packet" */
	{
		if (packet->GetCodecIn() == ECodecType::c2_1600)
		{
			int16_t tmp[320];
			const bool decoded = DecodeM17(packet, packet->GetM17Data(), true, tmp);
			M17Half(packet, tmp, decoded);
			// the second half goes through the AGC with the second packet
			memcpy(audio_store[slot], &(tmp[160]), 320);
			audio_decoded[slot] = decoded;
			audio_tag[slot].Set(packet);
		}
		else /* codec_in is ECodecType::c2_3200 */
		{
			int16_t tmp[160];
			const bool decoded = DecodeM17(packet, packet->GetM17Data(), false, tmp);
			M17Half(packet, tmp, decoded);
		}
	}
	g_Stats.UpdateLevelsOut(packet->GetModule(), packet->GetAudioSamples(), 160);
	FrameLevels(packet, "codec2");
	// D-Star and DMR first: an AMBE device gets its frame before the software
	// encodes here (a codec plugin codes them right away, in this worker); the
	// packet goes to the reflector when its last codec is set
	ToDStar(packet);
	ToDmr(packet);
	AudiotoIMBE(packet);
	AudiotoUSRP(packet);
}

void CController::AudiotoSWAMBE2(std::shared_ptr<CTranscoderPacket> packet)
{
	if (packet->DMRIsSet())	// coded from the source's frame already (Transcode)
	{
		SendIfDone(packet);
		return;
	}
	uint8_t ambe2[9] = {};
	int16_t gained[160];
	memcpy(gained, packet->GetAudioSamples(), sizeof(gained));
	int32_t pcm_num; int bs;
	OutputSplit(false, pcm_num, bs);
	ApplyGain(gained, 160, pcm_num);
	const int32_t in_num = ambe_in_num;	// one value for the frame, the monitor may change it
	if (in_num != 256)
	{
		ApplyGain(gained, 160, in_num);	// clipped
	}
	auto *sw = SwCodec(TCD_CODEC_DMR, packet, nullptr, nullptr, false);	// ToDmr counted the frame
	sw->Encode(packet->GetStreamKey(), packet->GetSequence(), packet->IsLast(), gained, ambe2);
	SwStat(sw, packet->GetModule(), &SwVocoderStats::encodes);
	if (bs != 0)
		m_ambeGain.Process(ambe2, packet->GetStreamKey(), float(bs), 1.2f);  // at most 1.2 dB per frame: no crackling on quiet frames
	packet->SetDMRData(ambe2);

	// we might be all done...
	SendIfDone(packet);
}

void CController::SWAMBE2toAudio(std::shared_ptr<CTranscoderPacket> packet)
{
	int16_t tmp[160] = {};
	auto *sw = SwCodec(TCD_CODEC_DMR, packet, nullptr, nullptr, false);	// ToDmr counted the frame
	tcd_frame_info info;
	const bool decoded = sw->Decode(packet->GetStreamKey(), packet->GetSequence(), packet->IsLast(), packet->GetDMRData(), tmp, &info, sw->HasTranscode());
	SwDecodeStat(sw, packet->GetModule(), packet->GetStreamId(), info);
	const int32_t out_num = ambe_out_num;	// one value for the frame, the monitor may change it
	if (out_num != 256)
	{
		ApplyGain(tmp, 160, out_num);	// clipped, as SWDStarToAudio
	}
	g_Stats.UpdateLevelsIn(packet->GetModule(), tmp, 160);
	float agc_db = 0.0f;
	{
		bool agc_gate;
		m_agcDigital.Process(tmp, 160, packet->GetStreamKey(), agc_db, agc_gate);
		g_Stats.UpdateAGC(packet->GetModule(), agc_db, agc_gate);
	}
	packet->SetAudioSamples(tmp, false);
	g_Stats.UpdateLevelsOut(packet->GetModule(), tmp, 160);
	FrameLevels(packet, "dmr");
	// D-Star and P25 from the DMR frame itself, where the plugin can
	uint8_t direct = 0;
	const float source_db = agc_db + GainDb(out_num);
	Transcode(TCD_CODEC_DSTAR, sw, decoded, source_db, packet, &direct);
	Transcode(TCD_CODEC_P25, sw, decoded, source_db, packet, &direct);
	// DMR -> DMR/YSF: the AGC in b2 (DmrGainMode); after the direct path, which
	// codes from the decoder's frame
	AmbeSameMode(packet, agc_db, decoded, false, GainDb(out_num), GainDb(ambe_in_num));
	if (packet->IsLast())
		sw->End(packet->GetStreamKey(), false);
	if (decoded)	// a failed decode keeps the marks: no flicker
		ModuleDirect(packet, direct);
	ToDStar(packet);
	AudiotoCodec2(packet);
	AudiotoIMBE(packet);
	AudiotoUSRP(packet);
}

void CController::StageSWAMBE2(std::shared_ptr<CTranscoderPacket> packet)
{
	if (ECodecType::dmr == packet->GetCodecIn())
		SWAMBE2toAudio(packet);
	else
		AudiotoSWAMBE2(packet);
}

// D-Star from a codec plugin, when no device does it

void CController::AudioToSWDStar(std::shared_ptr<CTranscoderPacket> packet)
{
	if (packet->DStarIsSet())	// coded from the source's frame already (Transcode), with all of OutputGainDStar
	{
		SendIfDone(packet);
		return;
	}
	// OutputGainDStar and DStarGainIn, as a device applies them before its encoder
	int16_t pcm[160];
	memcpy(pcm, packet->GetAudioSamples(), sizeof(pcm));
	int32_t pcm_num; int bs;
	OutputSplit(true, pcm_num, bs);
	ApplyGain(pcm, 160, pcm_num);
	ApplyGain(pcm, 160, dstar_in_num);
	uint8_t frame[9] = {};
	auto *sw = SwCodec(TCD_CODEC_DSTAR, packet, nullptr, nullptr, false);	// ToDStar counted the frame
	sw->Encode(packet->GetStreamKey(), packet->GetSequence(), packet->IsLast(), pcm, frame);
	SwStat(sw, packet->GetModule(), &SwVocoderStats::encodes);
	if (bs != 0)
		DStarAmbe::Gain(frame, float(bs));
	packet->SetDStarData(frame);
	// not RouteDstPacket: its OutputGainDStarBitstream is for a device's frames
	SendIfDone(packet);
}

void CController::SWDStarToAudio(std::shared_ptr<CTranscoderPacket> packet)
{
	int16_t pcm[160] = {};
	auto *sw = SwCodec(TCD_CODEC_DSTAR, packet, nullptr, nullptr, false);	// ToDStar counted the frame
	tcd_frame_info info;
	const bool decoded = sw->Decode(packet->GetStreamKey(), packet->GetSequence(), packet->IsLast(), packet->GetDStarData(), pcm, &info, sw->HasTranscode());
	SwDecodeStat(sw, packet->GetModule(), packet->GetStreamId(), info);
	const int32_t out_num = dstar_out_num;	// one value for the frame, the monitor may change it
	ApplyGain(pcm, 160, out_num);
	packet->SetAudioSamples(pcm, false);
	RouteDstPacket(packet, sw, decoded, out_num);
}

void CController::StageSWDStar(std::shared_ptr<CTranscoderPacket> packet)
{
	if (ECodecType::dstar == packet->GetCodecIn())
		SWDStarToAudio(packet);
	else
		AudioToSWDStar(packet);
}

// the choice that decodes a stream whose input codec is `in`, -1 for none (USRP, SVX: audio)
static int ChoiceOfInput(ECodecType in)
{
	switch (in)
	{
	case ECodecType::dstar:   return kChoiceDStar;
	case ECodecType::dmr:     return kChoiceDMR;
	case ECodecType::p25:     return kChoiceP25;
	case ECodecType::c2_1600:
	case ECodecType::c2_3200: return kChoiceM17;
	default:                  return -1;
	}
}

// whether a stream whose input codec is `in` has choice k decode it (else encode)
static bool StreamDecodes(int k, ECodecType in)
{
	return k >= 0 && ChoiceOfInput(in) == k;
}

// StreamLog, from Pick() with the module's lock: the codec's part of the stream's
// line, added at the stream's first frame with the vocoder it got; `note` when the
// vocoder was (re)chosen, so a change mid-stream is noted
CController::SStreamPart *CController::StreamLogPart(SModuleState &ms, int k, const std::shared_ptr<CTranscoderPacket> &packet, int choice, int hw, bool note)
{
	if (!g_Conf.GetStreamLog())
		return nullptr;
	auto &log = ms.stream_log[packet->GetStreamKey()];
	if (log.parts.empty())
	{
		// should a stream's last frame come by again after its line went out:
		// no line of one frame for it
		if (packet->IsLast())
		{
			ms.stream_log.erase(packet->GetStreamKey());
			return nullptr;
		}
		log.module = packet->GetModule();
		log.first = std::chrono::steady_clock::now();
	}
	auto part = std::find_if(log.parts.begin(), log.parts.end(), [k](const SStreamPart &p) { return p.k == k; });
	if (part != log.parts.end() && !note)
		return &*part;
	const auto &list = choices[k];
	std::string by;
	bool device = false;
	// an M17 voice+data stream: the codec that decodes its 1600 frames, tcd's own
	// Codec2 where the chosen plugin has none
	const CSoftCodec *by_sw = choice >= 0 && choice < int(list.size()) ? list[choice] : nullptr;
	if (by_sw && k == kChoiceM17 && packet->GetCodecIn() == ECodecType::c2_1600 && m17_1600_choices[choice])
		by_sw = m17_1600_choices[choice];
	if (by_sw)
		by = by_sw->IsBuiltin() && g_CodecChoices[k].own_row ? g_CodecChoices[k].own_row : by_sw->GetName();
	else if (hw >= 0)
	{
		by = ChannelName(k, size_t(hw));
		device = true;
	}
	else
		by = "nothing (no free AMBE channel, no plugin)";
	if (part == log.parts.end())
	{
		log.parts.push_back(SStreamPart{ k, by, device, StreamDecodes(k, packet->GetCodecIn()), false, 0, 0, 0, 0 });
		return &log.parts.back();
	}
	if (part->by != by && part->by.find(" then " + by) == std::string::npos)
	{
		part->by += " then " + by;	// its channel went away: another vocoder for the rest
		part->device = device;
	}
	return &*part;
}

// every packet counts; the last one completes the part, unless a device still has
// to answer it (DeviceFrameOut); the line goes out when every part is done
void CController::StreamLogCount(SModuleState &ms, int k, const std::shared_ptr<CTranscoderPacket> &packet, LogLines &lines)
{
	if (!g_Conf.GetStreamLog())
		return;
	auto it = ms.stream_log.find(packet->GetStreamKey());
	if (it == ms.stream_log.end())
		return;
	auto &log = it->second;
	log.last = std::chrono::steady_clock::now();
	for (auto &p : log.parts)
		if (p.k == k)
		{
			p.frames++;
			if (packet->IsLast() && !(p.device && !p.decode))
				p.done = true;
		}
	if (std::all_of(log.parts.begin(), log.parts.end(), [](const SStreamPart &p) { return p.done; }))
		StreamLogFlush(ms, packet->GetStreamKey(), lines);
}

void CController::PrintLines(const LogLines &lines)
{
	if (lines.empty())
		return;
	// in one write, so the lines of several workers do not mix
	std::string out;
	for (const auto &l : lines)
		out += l + '\n';
	std::cout << out << std::flush;
}

// the stream's line, with the module's lock: into lines, printed after it
void CController::StreamLogFlush(SModuleState &ms, uint32_t key, LogLines &lines)
{
	auto it = ms.stream_log.find(key);
	if (it == ms.stream_log.end())
		return;
	const auto &log = it->second;
	uint32_t frames = 0;
	for (const auto &p : log.parts)
		frames = std::max(frames, p.frames);
	const double secs = std::chrono::duration<double>(log.last - log.first).count() + 0.02;
	char head[64];
	snprintf(head, sizeof(head), "Stream 0x%04x module %c: %u frames in %.1f s", unsigned(key & 0xffffu), log.module, frames, secs);
	std::ostringstream line;
	line << head;
	for (const auto &p : log.parts)
	{
		line << "; " << g_CodecChoices[p.k].name << (p.decode ? " in " : " out ") << p.by;
		if (p.device && p.decode)
		{
			if (p.fec || p.unc)
				line << " fec " << p.fec << " unc " << p.unc;
			else
				line << " ok";
		}
		else if (p.device)
			line << (p.bad ? " bad " : " ok") << (p.bad ? std::to_string(p.bad) : std::string());
		if (!p.done)
			line << " (no last frame)";
	}
	lines.push_back(line.str());
	ms.stream_log.erase(it);
}

// a frame an AMBE device decodes: its FEC as the device sees it, counted for the
// stream's line and the device (from Pick, with the module's lock)
void CController::DeviceFrameIn(SModuleState &ms, int k, int hw, const std::shared_ptr<CTranscoderPacket> &packet)
{
	if (k != kChoiceDStar && k != kChoiceDMR)
		return;
	const SAmbeFec r = (k == kChoiceDStar) ? AmbeFrameCheck::DStar(packet->GetDStarData()) : AmbeFrameCheck::Dmr(packet->GetDMRData());
	const int st = slots[hw_channels[k][hw].slot]->stats;
	if (st >= 0)
	{
		auto &d = g_Stats.devices[st];
		d.decodes.fetch_add(1, std::memory_order_relaxed);
		if (r.errors)
			d.error_frames.fetch_add(1, std::memory_order_relaxed);
		if (r.uncorrectable)
			d.uncorrectable.fetch_add(1, std::memory_order_relaxed);
	}
	auto it = ms.stream_log.find(packet->GetStreamKey());
	if (it == ms.stream_log.end())
		return;
	for (auto &p : it->second.parts)
		if (p.k == k)
		{
			if (r.errors)
				p.fec++;
			if (r.uncorrectable)
				p.unc++;
		}
}

// a frame an AMBE device encoded, at the device's answer: a device that answers
// with no AMBE frame at all shows here, as the radios mute such a stream without
// a word; the answer to the stream's last frame completes its part of the line
void CController::DeviceFrameOut(int k, const std::shared_ptr<CTranscoderPacket> &packet)
{
	if (k != kChoiceDStar && k != kChoiceDMR)
		return;
	LogLines lines;
	{
		auto &ms = StateOf(packet->GetStreamKey());
		std::lock_guard<std::mutex> lock(ms.mx);
		auto pin = ms.pinned[k].find(packet->GetStreamKey());
		if (pin == ms.pinned[k].end() || pin->second.hw < 0 || choices[k][pin->second.choice])
			return;	// not on an AMBE device
		// hw_channels' slot and the slots' stats are set at start only: no hw_mux
		const SAmbeFec r = (k == kChoiceDStar) ? AmbeFrameCheck::DStar(packet->GetDStarData()) : AmbeFrameCheck::Dmr(packet->GetDMRData());
		const int st = slots[hw_channels[k][pin->second.hw].slot]->stats;
		if (st >= 0)
		{
			auto &d = g_Stats.devices[st];
			d.encodes.fetch_add(1, std::memory_order_relaxed);
			if (r.errors || r.uncorrectable)
				d.bad_out.fetch_add(1, std::memory_order_relaxed);
		}
		auto it = ms.stream_log.find(packet->GetStreamKey());
		if (it == ms.stream_log.end())
			return;
		auto &log = it->second;
		log.last = std::chrono::steady_clock::now();
		for (auto &p : log.parts)
			if (p.k == k)
			{
				if (r.errors || r.uncorrectable)
					p.bad++;
				if (packet->IsLast())
					p.done = true;
			}
		if (std::all_of(log.parts.begin(), log.parts.end(), [](const SStreamPart &p) { return p.done; }))
			StreamLogFlush(ms, packet->GetStreamKey(), lines);
	}
	PrintLines(lines);
}

// the choice of a stream, made at its first packet: the one for new streams, but a
// module the devices do not serve always goes to a plugin (the chosen one, else the first)
int CController::Pick(int k, size_t list_size, const std::shared_ptr<CTranscoderPacket> &packet, std::shared_ptr<CDVDevice> *dev, uint8_t *ch, bool count)
{
	const auto &list = choices[k];	// M17 1600's list runs alongside, of the same size
	const uint16_t streamid = packet->GetStreamId();
	const char module = packet->GetModule();
	const uint32_t key = packet->GetStreamKey();
	auto &ms = StateOf(key);
	auto &pins = ms.pinned[k];
	LogLines lines;	// printed once the locks are released
	int choice;
	{
		std::lock_guard<std::mutex> lock(ms.mx);
		// the devices' lock, after the module's: only where a device comes in
		std::unique_lock<std::mutex> hw(hw_mux, std::defer_lock);
		auto with_hw = [&]() { if (!hw.owns_lock()) hw.lock(); };
		const auto now = std::chrono::steady_clock::now();
		// the plugin that decoded the stream's source (pinned before its targets), nullptr
		// for a device, tcd's own vocoder or none
		auto source = [&]() -> const CSoftCodec * {
			const int ks = ChoiceOfInput(packet->GetCodecIn());
			if (ks < 0 || ks == k)
				return nullptr;
			auto sp = ms.pinned[ks].find(key);
			if (sp == ms.pinned[ks].end() || sp->second.choice < 0 || sp->second.choice >= int(choices[ks].size()))
				return nullptr;
			return choices[ks][sp->second.choice];
		};
		// for a stream no AMBE channel takes: the plugin that decoded its source when
		// that one has the codec (one plugin for the transmission, which can code it
		// directly), else the first plugin; c without one
		auto plugin = [&](int c) {
			if (const CSoftCodec *from = source())
				for (size_t i = 0; i < list.size(); i++)
					if (list[i] && list[i]->SamePlugin(from))
						return int(i);
			for (size_t i = 0; i < list.size(); i++)
				if (list[i])
					return int(i);
			return c;
		};
		// a codec in software does every module; the devices only the streams they
		// have a channel for (D-Star and DMR, whose list is the one asked for)
		auto device = [&](int c) { return !list[c]; };
		auto it = pins.find(key);
		bool fresh = false, moved = false;
		if (it == pins.end())
		{
			fresh = true;
			int c = g_Stats.config.codec_choice[k].load(std::memory_order_relaxed);
			if (c < 0 || c >= int(list_size))
				c = 0;
			int hw = -1;
			if (device(c))
			{
				with_hw();
				hw = TakeChannel(k, module, streamid);
				if (hw < 0)
					c = plugin(c);
			}
			it = pins.emplace(key, SPinned{ c, hw, now }).first;
		}
		else if (device(it->second.choice) && (with_hw(), !HasChannel(k, it->second.hw, module, streamid)))
		{
			// its channel is gone: the device was lost, or the channel went to another
			// stream after a pause; another channel, else a plugin for the rest of the stream
			it->second.hw = TakeChannel(k, module, streamid);
			if (it->second.hw < 0)
				it->second.choice = plugin(it->second.choice);
			moved = true;
		}
		auto &pin = it->second;
		pin.last = now;
		if (device(pin.choice) && pin.hw >= 0)
		{
			with_hw();
			auto &c = hw_channels[k][pin.hw];
			c.last = now;
			if (dev)
			{
				*dev = slots[c.slot]->dev;
				*ch = c.ch;
			}
			// the channel is free after the stream's last frame, once that frame is
			// queued to the device (ReleaseChannel in ToDStar, ToDmr): freed here,
			// another module's worker could take it and queue its first frame before
			// this last one (the device answers its frames in order). A last frame
			// that does not reach the device frees it after 1.5 s (PurgePinned)
			// the stream's part of its line under the devices' lock: ChannelName reads
			// the slot's node, which the device watch sets when it opens the device again
			// (once per stream, else a lookup)
			StreamLogPart(ms, k, packet, pin.choice, pin.hw, fresh || moved);
			// the FEC check needs no device lock: a channel's slot and the slots' stats
			// are set at start only
			hw.unlock();
			// a frame the device is to decode: its FEC, counted for the stream and the device
			if (StreamDecodes(k, packet->GetCodecIn()))
				DeviceFrameIn(ms, k, pin.hw, packet);
		}
		else
		{
			// no device channel (a plugin, or none free): no device lock for the line
			if (hw.owns_lock())
				hw.unlock();
			StreamLogPart(ms, k, packet, pin.choice, pin.hw, fresh || moved);
		}
		if (count)
			StreamLogCount(ms, k, packet, lines);
		choice = pin.choice;
	}
	PrintLines(lines);
	return choice;
}

// streams quiet for 30 s are forgotten; a channel quiet for 1.5 s is free again
// (a stream whose last frame was lost)
void CController::PurgePinned(void)
{
	const auto now = std::chrono::steady_clock::now();
	const auto cutoff = now - std::chrono::seconds(30);
	LogLines lines;
	for (auto &ms : module_state)
	{
		std::lock_guard<std::mutex> lock(ms.mx);
		for (auto &p : ms.pinned)
			for (auto it = p.begin(); it != p.end(); )
				it = it->second.last < cutoff ? p.erase(it) : std::next(it);
		// a stream's line whose last frame did not come: out after 5 s of quiet
		for (auto it = ms.stream_log.begin(); it != ms.stream_log.end(); )
		{
			const uint32_t id = it->first;
			const bool quiet = now - it->second.last > std::chrono::seconds(5);
			++it;
			if (quiet)
				StreamLogFlush(ms, id, lines);
		}
	}
	{
		std::lock_guard<std::mutex> lock(hw_mux);
		for (auto &list : hw_channels)
			for (auto &c : list)
				if (c.busy && now - c.last > std::chrono::milliseconds(1500))
					c.busy = false;
	}
	PrintLines(lines);
}

int CController::FindChannel(int k, char module) const
{
	const auto &list = hw_channels[k];
	const auto now = std::chrono::steady_clock::now();
	// a device that is lost or phased out takes no new stream
	int take = -1;
	if (!Pool())
	{
		// fixed: the i-th channel belongs to the i-th module of the device order
		// (DeviceModules, then Modules); a stream of another module that has it
		// (from the pool or the order before a switch) keeps it
		const size_t i = g_Stats.Rank(module);
		if (i < list.size() && Usable(list[i]) && (!list[i].busy || list[i].module == module || now - list[i].last > std::chrono::milliseconds(1500)))
			take = int(i);
		// its channel still held by a stream from the pool (the switch was just now): a free one
		else if (i < list.size())
			for (size_t j = 0; j < list.size() && take < 0; j++)
				if (Usable(list[j]) && !list[j].busy)
					take = int(j);
	}
	else for (size_t i = 0; i < list.size(); i++)
	{
		const auto &c = list[i];
		if (!Usable(c))
			continue;
		if (c.busy && c.module == module)
		{
			take = int(i);	// the module's stream before, which lost its last frame
			break;
		}
		if (!c.busy && take < 0)
			take = int(i);
	}
	return take;
}

void CController::ReleaseChannel(int k, const std::shared_ptr<CTranscoderPacket> &packet)
{
	std::lock_guard<std::mutex> lock(hw_mux);
	for (auto &c : hw_channels[k])
		if (c.busy && c.module == packet->GetModule() && c.streamid == packet->GetStreamId())
			c.busy = false;
}

int CController::TakeChannel(int k, char module, uint16_t streamid)
{
	const int take = FindChannel(k, module);
	if (take >= 0)
	{
		auto &c = hw_channels[k][take];
		const auto now = std::chrono::steady_clock::now();
		c.busy = true;
		c.module = module;
		c.streamid = streamid;
		c.last = now;
	}
	return take;
}

bool CController::HasChannel(int k, int hw, char module, uint16_t streamid) const
{
	if (hw < 0 || hw >= int(hw_channels[k].size()))
		return false;
	const auto &c = hw_channels[k][hw];
	return slots[c.slot]->up && c.busy && c.module == module && c.streamid == streamid;
}

// with hw_mux, or before the workers run: the slot's node changes when the device
// watch opens the device again
std::string CController::ChannelName(int k, size_t c) const
{
	const auto &h = hw_channels[k][c];
	const auto &s = *slots[h.slot];
	// the device's node, the type alone does not tell several apart
	const std::string node = s.node.substr(s.node.find_last_of('/') + 1);
	return std::string(Edvtype::dv3000 == s.type ? "DV3000 " : "DV3003 ") + node + (Edvtype::dv3000 == s.type ? "" : " ch" + std::to_string(h.ch));
}

void CController::AddSlot(const std::string &node, const std::string &desc, Edvtype type, unsigned long baud, Encoding enc, const char *role, const Encoding *ch_enc)
{
	auto s = std::make_unique<SDeviceSlot>();
	s->node = node;
	s->desc = desc;
	s->type = type;
	s->baud = baud;
	s->enc = enc;
	s->per_channel = ch_enc != nullptr;
	for (int c = 0; c < 3; c++)
		s->ch_enc[c] = ch_enc ? ch_enc[c] : enc;
	s->role = role;
	s->has_dstar = Encoding::dstar == enc;
	s->has_dmr = Encoding::dmrsf == enc;
	for (int c = 0; ch_enc && c < 3; c++)
	{
		s->has_dstar = s->has_dstar || Encoding::dstar == ch_enc[c];
		s->has_dmr = s->has_dmr || Encoding::dmrsf == ch_enc[c];
	}
	slots.push_back(std::move(s));
}

void CController::AddChannels(int k, int slot, std::initializer_list<uint8_t> channels)
{
	for (auto c : channels)
	{
		SHwChannel h;
		h.slot = slot;
		h.ch = c;
		hw_channels[k].push_back(h);
	}
}

std::shared_ptr<CDVDevice> CController::OpenSlot(int i, const std::string &node)
{
	auto &s = *slots[i];
	std::shared_ptr<CDVDevice> dev;
	if (Edvtype::dv3000 == s.type)
		dev = std::make_shared<CDV3000>(s.enc);
	else
	{
		auto dv3003 = std::make_shared<CDV3003>(s.enc);
		if (s.per_channel)
			for (uint8_t c = 0; c < 3; c++)
				dv3003->SetChannelEncoding(c, s.ch_enc[c]);
		dev = dv3003;
	}
	const SDeviceSettings set = device_target;
	dev->SetCompand(set.compand);
	if (dev->OpenDevice(node, s.desc, s.type, s.baud, int8_t(set.dstar_in), int8_t(set.dstar_out), int8_t(set.dmr_in), int8_t(set.dmr_out)))
		return nullptr;
	s.opened = set;
	s.reopen = false;
	SetDeviceGains(*dev);
	dev->SetStatsIndex(s.stats);
	const CDVDevice *raw = dev.get();
	dev->SetLostHandler([this, i, raw] { DeviceLost(i, raw); });
	return dev;
}

// the codec (D-Star or DMR) slot i has channels for that no codec plugin does, -1
// for none: without it the device may go (phased out, or lost while tcd runs)
// with hw_mux, or before the workers run (it reads the slots' up and draining)
int CController::UncoveredChoice(int i) const
{
	for (int k : { kChoiceDStar, kChoiceDMR })
	{
		bool uses = false;
		for (const auto &c : hw_channels[k])
			uses = uses || c.slot == i;
		const auto &list = choices[k];
		if (!uses || std::count(list.begin(), list.end(), nullptr) < (long)list.size())
			continue;	// a plugin does the codec
		// without one: in the pool the channels of the other devices take its streams
		// (with fixed channels its modules would go silent)
		bool others = false;
		for (const auto &c : hw_channels[k])
			others = others || (c.slot != i && Usable(c));
		if (!Pool() || !others)
			return k;
	}
	return -1;
}

// from the lost device's reader thread: its channels go to the codec plugins until
// DeviceWatchThread has it back. Without a plugin for one of its codecs tcd stops,
// as before, and its service restarts it (or a standby tcd takes the modules)
void CController::DeviceLost(int i, const CDVDevice *dev)
{
	if (!keep_running)
		return;
	auto &s = *slots[i];
	int k;
	{
		// the check and the slot going out in one step: two devices lost at once
		// (a USB hub reset) must not each count on the other
		std::lock_guard<std::mutex> lock(hw_mux);
		if (s.dev.get() != dev || !s.up)
			return;	// an older device of the slot, or already out
		k = UncoveredChoice(i);
		if (k < 0)
		{
			s.next_try = std::chrono::steady_clock::now() + std::chrono::seconds(2);
			s.up = false;
			for (auto &list : hw_channels)
				for (auto &c : list)
					if (c.slot == i)
						c.busy = false;
		}
	}
	if (k >= 0)
	{
		std::cerr << "No codec plugin does " << g_CodecChoices[k].label << " in place of " << s.desc << ": shutting down" << std::endl;
		kill(getpid(), SIGINT);
		return;
	}
	if (s.stats >= 0)
		g_Stats.devices[s.stats].online.store(false);
	std::cerr << s.desc << " is out: its streams go to a codec plugin until it is back" << std::endl;
}

// phasing out from the monitor: a device that is asked to go takes no new streams;
// when its streams are done (its channels free) it is closed and can be unplugged.
// Taken back, it is opened again like a lost one
void CController::PhaseOut(int i)
{
	auto &s = *slots[i];
	if (s.stats < 0)
		return;
	auto &st = g_Stats.devices[s.stats];
	// asked from the monitor, or new settings (DeviceCompand, DVSI gains): the device is opened again for them
	// when its streams are done (not shown as phased out)
	const bool asked = st.want_out.load();
	const bool want = asked || s.reopen;
	if (want && !s.out)
	{
		// asked also while it drains for new settings
		if (asked && 0 == st.phase.load())
		{
			st.phase.store(1);
			std::cout << s.desc << " is phased out: no new streams, the ones on it run to their end" << std::endl;
		}
		if (!s.draining)
		{
			{
				// under the devices' lock: a worker taking a channel sees it at once
				std::lock_guard<std::mutex> lock(hw_mux);
				s.draining = true;
			}
			if (!asked)
				std::cout << s.desc << " is opened again for new settings (DeviceCompand, DVSI gains): no new streams, the ones on it run to their end" << std::endl;
		}
		{
			std::lock_guard<std::mutex> lock(hw_mux);
			if (!SlotBusyLocked(i))
			{
				s.up = false;
				s.out = true;
			}
		}
		if (s.out)
		{
			if (s.dev && !s.closed)
			{
				s.dev->CloseDevice();
				s.closed = true;
			}
			st.online.store(false);
			s.reopen = false;	// taken back (now, or by the monitor) it is opened with them
			if (asked)
			{
				st.phase.store(2);
				std::cout << s.desc << " is closed and can be unplugged" << std::endl;
			}
			else
				std::cout << s.desc << " is closed, opening it again" << std::endl;
		}
	}
	else if (!want && (s.draining || s.out))
	{
		const bool was_out = s.out;
		{
			std::lock_guard<std::mutex> lock(hw_mux);
			s.draining = false;
			s.out = false;
			s.next_try = std::chrono::steady_clock::time_point::min();	// at this pass of the watch
		}
		// a device still open (taken back before it closed) is up as it was
		if (st.phase.exchange(0))
			std::cout << s.desc << (was_out ? " is taken back, opening it" : " is taken back") << std::endl;
	}
}

// its streams are done when its channels are free and quiet for a second and the
// device has every frame sent and answered (its input queue and its buffer are
// empty); with hw_mux
bool CController::SlotBusyLocked(int i)
{
	auto &s = *slots[i];
	const auto now = std::chrono::steady_clock::now();
	bool busy = false;
	for (const auto &list : hw_channels)
		for (const auto &c : list)
			busy = busy || (c.slot == i && (c.busy || now - c.last < std::chrono::seconds(1)));
	return busy || (s.dev && s.up && (s.dev->GetBufferDepth() > 0 || s.dev->QueuedPackets() > 0));
}

bool CController::SlotBusy(int i)
{
	std::lock_guard<std::mutex> lock(hw_mux);
	return SlotBusyLocked(i);
}

// opens a lost device again when it is there: by its by-id name, as a replug can
// give it another node; a hung one is reset by the opening
void CController::DeviceWatchThread()
{
	while (keep_running)
	{
		std::this_thread::sleep_for(std::chrono::milliseconds(500));
		const auto now = std::chrono::steady_clock::now();
		// the monitor's settings the devices take: DeviceCompand at once, the gains once
		// they held for 2 s (a slider dragged sends every value on its way)
		const SDeviceSettings live = LiveDeviceSettings();
		if (live != watch_live)
		{
			watch_live = live;
			watch_since = now;
		}
		// a new DeviceCompand takes the gains of the moment along: one reopen
		if (now - watch_since >= std::chrono::seconds(2) || live.compand != device_target.compand)
			device_target = live;
		const SDeviceSettings &target = device_target;
		for (size_t i = 0; i < slots.size() && keep_running; i++)
		{
			auto &s = *slots[i];
			// a mixed DV3003 (gains in software) takes new gains at once, no reopen to spare
			if (s.up && s.dev && s.dev->IsMixed() && s.opened.compand == live.compand && s.opened != live
				&& s.dev->SetSoftGains(int8_t(live.dstar_in), int8_t(live.dstar_out), int8_t(live.dmr_in), int8_t(live.dmr_out)))
				s.opened = live;
			// new settings (DeviceCompand, the DVSI gains of its codecs): a device opened
			// with others is opened again, one at a time, when a codec plugin or another
			// device takes its streams meanwhile, else when it is idle; set back before
			// it closed, it stays as it is
			if (s.reopen && !s.out && !SettingsDiffer(s, target))
			{
				s.reopen = false;
				std::cout << s.desc << " keeps its settings" << std::endl;
			}
			// this thread's own fields and the slot's atomics first: the lock only for a
			// slot that could take new settings now
			if (!s.reopen && SettingsDiffer(s, target) && s.up && !s.draining && !s.out)
			{
				// the slots' up, out and draining as the workers and a lost device's
				// reader set and see them (reopen and opened are this thread's)
				std::lock_guard<std::mutex> lock(hw_mux);
				bool other = false;
				for (size_t j = 0; j < slots.size(); j++)
					other = other || (j != i && (slots[j]->reopen	// draining for it, or closed and not yet open again
						|| (slots[j]->out && slots[j]->stats >= 0 && !g_Stats.devices[slots[j]->stats].want_out.load())
						|| (!slots[j]->up && !slots[j]->out && !slots[j]->told && SettingsDiffer(*slots[j], target))));	// or it did not open again (not a device that is gone)
				if (!other && s.up && !s.draining && !s.out
					&& (UncoveredChoice(int(i)) < 0 || !SlotBusyLocked(int(i))))
					s.reopen = true;
			}
			PhaseOut(int(i));
			if (s.up || s.out || now < s.next_try)
				continue;
			s.next_try = now + std::chrono::seconds(5);
			if (s.dev && !s.closed)
			{
				s.dev->CloseDevice();	// its reader has returned, this joins the feeder
				s.closed = true;
			}
			// by its by-id name, never the node of another slot
			std::string node;
			std::vector<SSerialDevice> list;
			if (ListSerialDevices(list))
				for (const auto &d : list)
				{
					bool other = false;
					for (size_t j = 0; j < slots.size(); j++)
						other = other || (j != i && slots[j]->up && slots[j]->node == d.devnode);
					if (d.desc == s.desc && !other)
						node = d.devnode;
				}
			if (node.empty())
			{
				if (!s.told)
					std::cout << s.desc << " is not plugged in, waiting for it" << std::endl;
				s.told = true;
				continue;
			}
			auto dev = OpenSlot(int(i), node);
			if (!dev)
			{
				if (!s.told)
					std::cerr << s.desc << " (" << node << ") does not open or answer, trying again every 5 s" << std::endl;
				s.told = true;
				continue;
			}
			// in the slot before its reader runs: a reader that fails at once finds it there
			{
				std::lock_guard<std::mutex> lock(hw_mux);
				s.dev = dev;
				s.node = node;
				s.closed = false;
				s.told = false;
				s.up = true;
			}
			if (s.stats >= 0)
				g_Stats.devices[s.stats].online.store(true);
			std::cout << s.desc << " is back on " << node << ": new streams use it again" << std::endl;
			dev->Start();
		}
	}
}

// a stream without a plugin and without a channel (none can be free then) loses the frame
static void NoChannel(const char *codec, char module)
{
	static std::atomic<int> told{0};
	if (told++ < 5)
		std::cerr << "No AMBE channel and no codec plugin for " << codec << " on module " << module << ", frame dropped" << std::endl;
}

void CController::ToDStar(std::shared_ptr<CTranscoderPacket> packet)
{
	std::shared_ptr<CDVDevice> dev;
	uint8_t ch = 0;
	if (SwCodec(TCD_CODEC_DSTAR, packet, &dev, &ch))
	{
		StageSWDStar(packet);
		return;
	}
	if (dev)
		dev->AddPacketToChannel(packet, ch);
	else
		NoChannel("D-Star", packet->GetModule());
	if (packet->IsLast())
		ReleaseChannel(kChoiceDStar, packet);	// after the frame is queued, see Pick
}

void CController::ToDmr(std::shared_ptr<CTranscoderPacket> packet)
{
	std::shared_ptr<CDVDevice> dev;
	uint8_t ch = 0;
	if (SwCodec(TCD_CODEC_DMR, packet, &dev, &ch))
	{
		StageSWAMBE2(packet);
		return;
	}
	if (dev)
		dev->AddPacketToChannel(packet, ch);
	else
		NoChannel("DMR", packet->GetModule());
	if (packet->IsLast())
		ReleaseChannel(kChoiceDMR, packet);	// after the frame is queued, see Pick
}

// IMBE silence, as MMDVMHost and P25Gateway (and urfd's P25Protocol) fill a lost frame with
static const uint8_t (&IMBE_SILENCE)[11] = ImbeGain::SILENCE;

void CController::EncodeIMBE(const std::shared_ptr<CTranscoderPacket> &packet, const int16_t *gained, uint8_t *imbe)
{
	auto *sw = SwCodec(TCD_CODEC_P25, packet);
	if (!sw || !sw->Encode(packet->GetStreamKey(), packet->GetSequence(), packet->IsLast(), gained, imbe))
		memcpy(imbe, IMBE_SILENCE, sizeof(IMBE_SILENCE));
	SwStat(sw, packet->GetModule(), &SwVocoderStats::encodes);
}

CSoftCodec *CController::DecodeIMBE(const std::shared_ptr<CTranscoderPacket> &packet, int16_t *pcm, bool *decoded)
{
	auto *sw = SwCodec(TCD_CODEC_P25, packet);
	tcd_frame_info info{ 0, 0 };
	const bool ok = sw && sw->Decode(packet->GetStreamKey(), packet->GetSequence(), packet->IsLast(), packet->GetP25Data(), pcm, &info, sw->HasTranscode());
	if (!ok)
		memset(pcm, 0, 160 * sizeof(int16_t));
	if (decoded)
		*decoded = ok;
	SwDecodeStat(sw, packet->GetModule(), packet->GetStreamId(), info);
	return sw;
}

void CController::AudiotoIMBE(std::shared_ptr<CTranscoderPacket> packet)
{
	if (packet->P25IsSet())	// coded from the source's frame already (Transcode)
	{
		SwCodec(TCD_CODEC_P25, packet);	// its StreamLog count, as EncodeIMBE's lookup would make it
		SendIfDone(packet);
		return;
	}
	uint8_t imbe[11];
	int16_t gained[160];
	memcpy(gained, packet->GetAudioSamples(), sizeof(gained));
	ApplyGain(gained, 160, outgain_imbe_num);
	EncodeIMBE(packet, gained, imbe);
	packet->SetP25Data(imbe);
	// we might be all done...
	SendIfDone(packet);
}

void CController::IMBEtoAudio(std::shared_ptr<CTranscoderPacket> packet)
{
	int16_t tmp[160] = { 0 };
	bool decoded = false;
	auto *from = DecodeIMBE(packet, tmp, &decoded);
	g_Stats.UpdateLevelsIn(packet->GetModule(), tmp, 160);
	float agc_db = 0.0f;
	{
		bool agc_gate;
		m_agcDigital.Process(tmp, 160, packet->GetStreamKey(), agc_db, agc_gate);
		g_Stats.UpdateAGC(packet->GetModule(), agc_db, agc_gate);
	}
	packet->SetAudioSamples(tmp, false);
	P25SameCodecGain(packet, agc_db, decoded);
	g_Stats.UpdateLevelsOut(packet->GetModule(), tmp, 160);
	FrameLevels(packet, "imbe");
	// D-Star and DMR from the IMBE frame itself, where the plugin that decoded it can
	uint8_t direct = 0;
	Transcode(TCD_CODEC_DSTAR, from, decoded, agc_db, packet, &direct);
	Transcode(TCD_CODEC_DMR, from, decoded, agc_db, packet, &direct);
	if (from && packet->IsLast())
		from->End(packet->GetStreamKey(), false);
	if (decoded || !from)	// a failed decode keeps the marks: no flicker
		ModuleDirect(packet, direct);
	// the AMBE codecs first: a device gets its frame before the software encodes
	ToDStar(packet);
	ToDmr(packet);
	AudiotoCodec2(packet);
	AudiotoUSRP(packet);
}

void CController::AudiotoUSRP(std::shared_ptr<CTranscoderPacket> packet)
{
	int16_t tmp[160];
	memcpy(tmp, packet->GetAudioSamples(), sizeof(tmp));
	ApplyGain(tmp, 160, outgain_usrp_num);
	packet->SetUSRPData(tmp);


	// we might be all done...
	SendIfDone(packet);
}

// USRP and SVX (their PCM in the USRP frame): noise suppression and the analog AGC
void CController::AnalogToAudio(std::shared_ptr<CTranscoderPacket> packet, const char *label)
{
	int16_t tmp[160];
	memcpy(tmp, packet->GetUSRPData(), sizeof(tmp));
	g_Stats.UpdateLevelsIn(packet->GetModule(), tmp, 160);
	{
		float agc_db; bool agc_gate;
		m_nsAnalog.Process(tmp, packet->GetModule());
		m_agcAnalog.Process(tmp, 160, packet->GetStreamKey(), agc_db, agc_gate);
		g_Stats.UpdateAGC(packet->GetModule(), agc_db, agc_gate);
	}
	packet->SetAudioSamples(tmp, false);
	g_Stats.UpdateLevelsOut(packet->GetModule(), tmp, 160);
	FrameLevels(packet, label);
	// USRP and SVX out (they share the frame): this audio, not the input
	// (USRPGainMode = on); first, the packet goes once the other codecs are set
	if (g_Stats.config.same_mode[CConfigure::kSameUsrp].load(std::memory_order_relaxed))
		AudiotoUSRP(packet);
	// the AMBE codecs first: a device gets its frame before the software encodes
	ToDStar(packet);
	ToDmr(packet);
	AudiotoCodec2(packet);
	AudiotoIMBE(packet);
}

void CController::SendToReflector(std::shared_ptr<CTranscoderPacket> packet)
{
	packet->Sent();
	const bool sent = !tcClient.Send(packet->GetTCPacket());
	// the stream's report goes once its last frame is through: after the send, so the
	// report never comes before the frame (sent or not)
	if (packet->IsLast())
		g_Reports.LastSent(packet->GetModule(), packet->GetStreamId(), packet->GetSequence());
	if (sent)
	{
		g_Stats.PacketOut(packet->GetModule());
		g_Stats.reflector.packets_tx.fetch_add(1, std::memory_order_relaxed);
		return;
	}
	// the module's connection is closed (Send() logs why, or says nothing when it
	// was closed before): the frame is dropped at once. Waiting for the reflector
	// thread's reconnect here held up every module of this worker, and a frame
	// that late is of no use to urfd. Said once a second at most per module
	static std::atomic<int64_t> told[kModuleSlots] = {};
	if (OncePerSecond(told[ModuleSlot(packet->GetModule())]))
		std::cerr << "SendToReflector: no connection for module " << packet->GetModule() << ", frame dropped (the reflector thread reconnects)" << std::endl;
}

void CController::RouteDstPacket(std::shared_ptr<CTranscoderPacket> packet, CSoftCodec *from, bool decoded, int32_t dec_out_num, const SDeviceGains *dev)
{
	if (ECodecType::dstar == packet->GetCodecIn())
	{
		// codec_in is dstar, the audio has just completed — apply AGC before encoding
		g_Stats.UpdateLevelsIn(packet->GetModule(), packet->GetAudioSamples(), 160);
		float agc_db = 0.0f;
		if (m_agcDigital.IsEnabled())
		{
			int16_t tmp[160];
			bool agc_gate;
			memcpy(tmp, packet->GetAudioSamples(), sizeof(tmp));
			m_agcDigital.Process(tmp, 160, packet->GetStreamKey(), agc_db, agc_gate);
			packet->SetAudioSamples(tmp, false);
			g_Stats.UpdateAGC(packet->GetModule(), agc_db, agc_gate);
		}
		g_Stats.UpdateLevelsOut(packet->GetModule(), packet->GetAudioSamples(), 160);
		FrameLevels(packet, "dstar");
		// DMR and P25 from the D-Star frame itself, where the plugin that decoded it can
		uint8_t direct = 0;
		if (from)
		{
			const float source_db = agc_db + GainDb(dec_out_num);
			Transcode(TCD_CODEC_DMR, from, decoded, source_db, packet, &direct);
			Transcode(TCD_CODEC_P25, from, decoded, source_db, packet, &direct);
		}
		if (decoded)	// a failed decode keeps the marks: no flicker
			ModuleDirect(packet, direct);
		// D-Star -> D-Star: the AGC in b2 (DStarGainMode), with the GainOut the
		// decoder used: a plugin's from the monitor, a device's as it was opened with them
		AmbeSameMode(packet, agc_db, decoded, true, from ? GainDb(dec_out_num) : (dev ? dev->out_db : 0.0f), from ? GainDb(dstar_in_num) : (dev ? dev->in_db : 0.0f));
		// the decoder's state ends with the stream, as on the DMR path
		if (from && packet->IsLast())
			from->End(packet->GetStreamKey(), false);
		// Output gains applied in encode functions and DVSI FeedDevice
		// DMR first: a device gets its frame before the software encodes
		ToDmr(packet);
		AudiotoCodec2(packet);
		AudiotoIMBE(packet);
		AudiotoUSRP(packet);
	}
	else
	{
		DeviceFrameOut(kChoiceDStar, packet);
		// the DVSI encoded audio of another codec: OutputGainDStarBitstream in the bitstream
		// the part the devices took as b2, not the live one: their PCM part
		// changes with it, once a second (SetDeviceGains)
		if (const int bs = device_bs_dstar.load(std::memory_order_relaxed))
		{
			uint8_t frame[9];
			memcpy(frame, packet->GetDStarData(), 9);
			DStarAmbe::Gain(frame, float(bs));
			packet->SetDStarData(frame);
		}
		SendIfDone(packet);
	}
}

// the AGC's gain for a frame of X -> X: a frame that did not decode (its audio
// is silence or a repeat, the AGC's gain for it means nothing) keeps the gain of
// the stream's last frame that did, so its level does not jump
float CController::HeldAgc(const std::shared_ptr<CTranscoderPacket> &packet, bool decoded, float agc_db)
{
	auto &h = held_agc[ModuleSlot(packet->GetModule())];
	if (decoded)
	{
		h = SHeldAgc{ true, packet->GetStreamId(), agc_db };
		return agc_db;
	}
	return (h.valid && h.streamid == packet->GetStreamId()) ? h.db : 0.0f;
}

// X -> X of D-Star or DMR/YSF (DStarGainMode, DmrGainMode = on): the level
// the frame would have, coded from the AGC'd audio as every other source is
// (OutputGain, then the encoder's GainIn; the decoder's GainOut is in the audio
// the AGC measured), put into the frame's b2. A frame that did not decode gets
// the stream's last AGC gain (HeldAgc)
void CController::AmbeSameMode(const std::shared_ptr<CTranscoderPacket> &packet, float agc_db, bool decoded, bool dstar, float dec_out_db, float in_db)
{
	if (!g_Stats.config.same_mode[dstar ? CConfigure::kSameDStar : CConfigure::kSameDmr].load(std::memory_order_relaxed))
	{
		// DMR: the tracker follows the unchanged frames too (D-Star's b2 has no memory)
		if (!dstar)
			m_ambeGain.Follow(packet->GetDMRData(), packet->GetStreamKey());
		return;
	}
	const float gain_db = HeldAgc(packet, decoded, agc_db) + dec_out_db + in_db
		+ GainDb(dstar ? outgain_dstar_num.load() : outgain_dmr_num.load());
	uint8_t frame[9];
	if (dstar)
	{
		if (fabsf(gain_db) <= 0.01f)
			return;
		memcpy(frame, packet->GetDStarData(), 9);
		DStarAmbe::Gain(frame, gain_db);
		packet->SetDStarData(frame);
	}
	else
	{
		// always: CAmbeGain follows gamma through every frame of the stream
		memcpy(frame, packet->GetDMRData(), 9);
		m_ambeGain.Process(frame, packet->GetStreamKey(), gain_db);
		packet->SetDMRData(frame);
	}
}

void CController::P25SameCodecGain(const std::shared_ptr<CTranscoderPacket> &packet, float agc_db, bool decoded)
{
	if (!g_Stats.config.same_mode[CConfigure::kSameP25].load(std::memory_order_relaxed))
		return;
	const float gain_db = HeldAgc(packet, decoded, agc_db) + GainDb(outgain_imbe_num);
	if (fabsf(gain_db) <= 0.01f)
		return;
	uint8_t imbe[11];
	memcpy(imbe, packet->GetP25Data(), sizeof(imbe));
	ImbeGain::Process(imbe, gain_db);
	packet->SetP25Data(imbe);
}

// the energy of one 20 ms half of an M17 payload (the first or the second)
static void M17GainHalf(uint8_t *m17, bool is1600, bool second, float gain_db)
{
	if (is1600)
		Codec2Gain::Energy(m17, second ? Codec2Gain::k1600Second : Codec2Gain::k1600First, gain_db);
	else
		Codec2Gain::Gain3200(m17 + (second ? 8 : 0), gain_db);
}

// the reflector sends a pair's payload with its second packet: the first packet
// puts its gain into the first 8 bytes and keeps them for the second, which adds
// its own to its half (Codec2 3200: the second 20 ms frame; 1600: the frame's
// second energy, the data half stays)
void CController::M17SameCodecGain(const std::shared_ptr<CTranscoderPacket> &packet, float agc_db, bool decoded)
{
	if (!g_Stats.config.same_mode[CConfigure::kSameM17].load(std::memory_order_relaxed))
		return;
	const float gain_db = HeldAgc(packet, decoded, agc_db) + GainDb(outgain_m17_num);
	const bool change = Codec2Gain::Steps(gain_db) != 0;
	const bool is1600 = packet->GetCodecIn() == ECodecType::c2_1600;
	const int slot = ModuleSlot(packet->GetModule());
	uint8_t m17[16];
	memcpy(m17, packet->GetM17Data(), sizeof(m17));
	if (packet->IsSecond())
	{
		const bool stored = m17gain_tag[slot].Of(packet);
		if (!change && !stored)
			return;
		// the first half with the first packet's gain, or with this one's when that
		// packet did not come here (dropped as too late)
		if (stored)
			memcpy(m17, m17gain_store[slot], 8);
		else
			M17GainHalf(m17, is1600, false, gain_db);
		M17GainHalf(m17, is1600, true, gain_db);
	}
	else
	{
		if (change)
			M17GainHalf(m17, is1600, false, gain_db);
		// for the second packet (unchanged when this half needs nothing: it came)
		memcpy(m17gain_store[slot], m17, 8);
		m17gain_tag[slot].Set(packet);
		if (!change)
			return;
		// the stream's last packet, no second one follows: its half the same gain
		if (packet->IsLast())
			M17GainHalf(m17, is1600, true, gain_db);
	}
	packet->SetM17Data(m17);
}

void CController::RouteDmrPacket(std::shared_ptr<CTranscoderPacket> packet, bool decoded, const SDeviceGains *dev)
{
	if (ECodecType::dmr == packet->GetCodecIn())
	{
		// codec_in is dmr (hardware decode), apply AGC before encoding
		g_Stats.UpdateLevelsIn(packet->GetModule(), packet->GetAudioSamples(), 160);
		float agc_db = 0.0f;
		if (m_agcDigital.IsEnabled())
		{
			int16_t tmp[160];
			bool agc_gate;
			memcpy(tmp, packet->GetAudioSamples(), sizeof(tmp));
			m_agcDigital.Process(tmp, 160, packet->GetStreamKey(), agc_db, agc_gate);
			packet->SetAudioSamples(tmp, false);
			g_Stats.UpdateAGC(packet->GetModule(), agc_db, agc_gate);
		}
		g_Stats.UpdateLevelsOut(packet->GetModule(), packet->GetAudioSamples(), 160);
		FrameLevels(packet, "dmr");
		// DMR -> DMR/YSF: the AGC in b2 (DmrGainMode)
		AmbeSameMode(packet, agc_db, decoded, false, dev ? dev->out_db : 0.0f, dev ? dev->in_db : 0.0f);
		// D-Star first: a device gets its frame before the software encodes
		ToDStar(packet);
		AudiotoCodec2(packet);
		AudiotoIMBE(packet);
		AudiotoUSRP(packet);
	}
	else
	{
		DeviceFrameOut(kChoiceDMR, packet);
		// the DVSI encoded audio of another codec: OutputGainDMR in the bitstream
		// the part the devices took as b2 (SetDeviceGains)
		if (const int bs = device_bs_dmr.load(std::memory_order_relaxed))
		{
			uint8_t dmr_data[9];
			memcpy(dmr_data, packet->GetDMRData(), 9);
			m_ambeGain.Process(dmr_data, packet->GetStreamKey(), float(bs), 1.2f);
			packet->SetDMRData(dmr_data);
		}
		SendIfDone(packet);
	}
}

// the settings differ for this device: DeviceCompand, or a gain of one of its codecs
bool CController::SettingsDiffer(const SDeviceSlot &s, const SDeviceSettings &live)
{
	if (s.opened.compand != live.compand)
		return true;
	// a mixed DV3003 applies its gains in software and takes them without a reopen
	if (s.dev && s.dev->IsMixed())
		return false;
	return (s.has_dstar && (s.opened.dstar_in != live.dstar_in || s.opened.dstar_out != live.dstar_out))
		|| (s.has_dmr && (s.opened.dmr_in != live.dmr_in || s.opened.dmr_out != live.dmr_out));
}

CController::SDeviceSettings CController::LiveDeviceSettings(void)
{
	SDeviceSettings s;
	s.compand = g_Stats.config.device_compand.load();
	s.dstar_in = g_Stats.config.gain_dstar_in.load();
	s.dstar_out = g_Stats.config.gain_dstar_out.load();
	s.dmr_in = g_Stats.config.gain_dmr_in.load();
	s.dmr_out = g_Stats.config.gain_dmr_out.load();
	return s;
}

// the devices' output gains: the PCM part of OutputGainDStar/DMR in the
// device, the b2 part (device_bs_*) after it, from the same values (OutputSplit)
void CController::SetDeviceGains(CDVDevice &dev)
{
	int32_t pcm_dstar, pcm_dmr;
	int bs_dstar, bs_dmr;
	OutputSplit(true, pcm_dstar, bs_dstar);
	OutputSplit(false, pcm_dmr, bs_dmr);
	dev.SetOutputGains(pcm_dstar, pcm_dmr);
	device_bs_dstar.store(bs_dstar, std::memory_order_relaxed);
	device_bs_dmr.store(bs_dmr, std::memory_order_relaxed);
}

// the split of OutputGainDStar/DMR for an encoder (a device's or a plugin's) of
// another codec's audio: the PCM gain before it (numerator) and the
// OutputGain*Bitstream part after it in b2 (dB). The encoder works better with more
// level, but b2 moves quiet frames in coarse steps (DMR), so all of it in b2 can
// leave artifacts. Worked out once a second
// with the other gains (ReconfigureAGC), so every path changes at the same frame
void CController::UpdateSplits(void)
{
	for (int k = 0; k < 2; k++)
	{
		const bool dstar = k == 0;
		const int total = (dstar ? g_Stats.config.outgain_dstar : g_Stats.config.outgain_dmr).load(std::memory_order_relaxed);
		const int bs = CConfigure::BitstreamPart(total, (dstar ? g_Stats.config.outgain_dstar_bitstream : g_Stats.config.outgain_dmr_bitstream).load(std::memory_order_relaxed));
		const uint32_t pcm = uint32_t(calcNumerator(total - bs));
		split[k].store((uint64_t(pcm) << 32) | uint32_t(bs), std::memory_order_relaxed);
	}
}

void CController::OutputSplit(bool dstar, int32_t &pcm_num, int &bs) const
{
	const uint64_t v = split[dstar ? 0 : 1].load(std::memory_order_relaxed);
	pcm_num = int32_t(v >> 32);
	bs = int32_t(uint32_t(v));
}

void CController::Dump(const std::shared_ptr<CTranscoderPacket> p, const std::string &title) const
{
	std::stringstream line;
	line << title << " Mod='" << p->GetModule() << "' SID=" << std::showbase << std::hex << ntohs(p->GetStreamId()) << std::noshowbase;

	ECodecType in = p->GetCodecIn();
	if (p->DStarIsSet())
		line << " DStar";
	if (ECodecType::dstar == in)
		line << '*';
	if (p->DMRIsSet())
		line << " DMR";
	if (ECodecType::dmr == in)
		line << '*';
	if (p->M17IsSet())
		line << " M17";
	if (ECodecType::c2_1600 == in)
		line << "**";
	else if (ECodecType::c2_3200 == in)
		line << '*';
	if (p->P25IsSet())
		line << " P25";
	if (ECodecType::p25 == in)
		line << "*";
	if (p->USRPIsSet())
		line << " USRP";
	if (ECodecType::usrp == in)
		line << "*";
	if (ECodecType::svx == in)
		line << "(svx)";
	if (p->IsSecond())
		line << " IsSecond";
	if (p->IsLast())
		line << " IsLast";

	std::cout << line.str() << std::dec << std::endl;
}
