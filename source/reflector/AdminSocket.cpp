#include "BMConfigManager.h"
#include <signal.h>
#include "MmdvmClientConfig.h"
// AdminSocket -- TCP-based JSON admin interface for runtime management

#include <iostream>
#include <sstream>
#include <cstring>
#include <unistd.h>
#include <sys/socket.h>
#include <netinet/in.h>
#include <arpa/inet.h>
#include <fcntl.h>
#include <sys/file.h>
#include <sys/random.h>
#include <sys/stat.h>
#include <cerrno>
#include <cstdio>
#include <cstdint>
#include <ctime>
#include <poll.h>
#include <random>
#include <iomanip>
#include <algorithm>
#include <cctype>

#include "ListFile.h"
#include "Global.h"
#include "ProtocolNames.h"
#include "AdminSocket.h"
#include "LogBuffer.h"
#include "MMDVMClientProtocol.h"
#include "OpenBridgeProtocol.h"
#include "DMRMMDVMProtocol.h"
#include "DMRMMDVMClient.h"
#include "Notifier.h"
#include "SvxReflectorProtocol.h"
#include "SvxProtocol.h"
#include "Plugins.h"
#include "DCSClientProtocol.h"
#include "DExtraClientProtocol.h"
#include "DPlusClientProtocol.h"
#include "YSFClientProtocol.h"
#include "ThreadName.h"

#define ADMIN_TOKEN_TTL_SECONDS   3600   // a login ends after an hour without a command
#define ADMIN_MAX_MSG_SIZE        8192
#define ADMIN_AUTH_FAIL_DELAY     2      // seconds without logins from that address after a wrong password,
#define ADMIN_AUTH_FAIL_MAX       300    // doubling with every further one up to this
#define ADMIN_AUTH_FAIL_KEEP      3600   // seconds an address's failures are remembered
#define ADMIN_AUTH_FAIL_ENTRIES   4096   // addresses remembered at most

static const auto &s_NameToProto = ProtocolNames();

// "mmdvmclient" or "mmdvmclient2" ... "mmdvmclient9"
static bool IsMmdvmClientProtocol(const std::string &p)
{
	return p.compare(0, 11, "mmdvmclient") == 0 && (p.size() == 11 || (p.size() == 12 && p[11] >= '2' && p[11] <= '0' + MMDVMCLI_MAX_INSTANCES));
}

// the MMDVMClient connection a command means: the number in the protocol
// ("mmdvmclient2"), else "client" (1 to 9, "MMDVMClient2" or a connection's
// name like "MMDVMClient.50"), else the one
// with the TG if tg is given, else [MMDVMClient] or the first one.
// Call with the protocols lock held.
static std::shared_ptr<CMMDVMClientProtocol> FindMmdvmClient(CProtocols &protocols, const std::string &protocol, const nlohmann::json &cmd, uint32_t tg = 0, std::string *err = nullptr)
{
	unsigned n = 0;
	if (protocol.size() == 12)
		n = unsigned(protocol[11] - '0');
	else if (cmd.contains("client"))
	{
		const auto &c = cmd["client"];
		if (c.is_number_integer() && c.get<int>() > 0)
			n = c.get<unsigned>();
		else if (c.is_string())
			n = (c.get<std::string>() == "MMDVMClient") ? 1 : MmdvmClientConnection(c.get<std::string>());
		if (!n)
			return nullptr;
	}
	if (n)
		return protocols.FindMmdvmClient(n);
	const auto &all = protocols.MmdvmClients();
	if (tg)
	{
		// the connection with the TG; with two of them (two networks) it is not ours to pick
		std::shared_ptr<CMMDVMClientProtocol> found;
		for (const auto &c : all)
			if (c->GetTGMap().IsTGMapped(tg))
			{
				if (found)
				{
					if (err)
						*err = "TG" + std::to_string(tg) + " is mapped by " + found->GetName() + " and " + c->GetName() + ", give \"client\"";
					return nullptr;
				}
				found = c;
			}
		if (found)
			return found;
	}
	if (auto c = protocols.FindMmdvmClient(1))
		return c;
	return all.empty() ? nullptr : all.front();
}

static const std::map<EProtocol, std::string> s_BuiltinProtoToName = {
	{EProtocol::mmdvmclient, "MMDVMClient"}, {EProtocol::openbridge, "OpenBridge"}, {EProtocol::svxreflector, "SvxReflector"}, {EProtocol::svx, "SVX"},
	{EProtocol::dcsclient, "DCSClient"}, {EProtocol::dextraclient, "DExtraClient"},
	{EProtocol::dplusclient, "DPlusClient"}, {EProtocol::ysfclient, "YSFClient"},
	{EProtocol::dextra, "DExtra"}, {EProtocol::dplus, "DPlus"},
	{EProtocol::dcs, "DCS"}, {EProtocol::dmrplus, "DMRPlus"},
	{EProtocol::dmrmmdvm, "MMDVM"}, {EProtocol::ysf, "YSF"},
	{EProtocol::m17, "M17"}, {EProtocol::nxdn, "NXDN"},
	{EProtocol::p25, "P25"}, {EProtocol::usrp, "USRP"},
	{EProtocol::urf, "URF"}, {EProtocol::xlxpeer, "XLXPeer"},
	{EProtocol::g3, "G3"},
};

// the built in protocols and those of the plugins, which are loaded before the admin socket starts
static const std::map<EProtocol, std::string> &ProtoToName(void)
{
	static const std::map<EProtocol, std::string> names = [] {
		auto m = s_BuiltinProtoToName;
		for (size_t i = 0; i < g_Plugins.Size(); i++)
			m[g_Plugins.GetId(i)] = g_Plugins.Get(i).GetName();
		return m;
	}();
	return names;
}

// a plugin's protocol, nullptr when it does not run
static CProtocol *FindPluginProtocol(EProtocol id)
{
	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(id);
	protocols.Unlock();
	return proto;
}

static std::string Lower(std::string s)
{
	for (auto &c : s)
		c = char(std::tolower((unsigned char)c));
	return s;
}

CAdminSocket::CAdminSocket()
	: m_ListenFd(-1)
	, m_Port(10101)
	, m_Running(false)
{
}

CAdminSocket::~CAdminSocket()
{
	Stop();
}

bool CAdminSocket::Start(void)
{
	if (!g_Configure.Contains(g_Keys.admin.enable) || !g_Configure.GetBoolean(g_Keys.admin.enable))
	{
		std::cout << "Admin: disabled" << std::endl;
		return true;
	}

	m_Port = (uint16_t)g_Configure.GetUnsigned(g_Keys.admin.port);
	m_User = g_Configure.Contains(g_Keys.admin.user) ? g_Configure.GetString(g_Keys.admin.user) : std::string();
	m_Password = g_Configure.GetString(g_Keys.admin.password);
	// the dashboard's WebSocket logs in here as well, even when the TCP socket fails
	m_Enabled = true;

	m_BindAddress = "127.0.0.1";
	if (g_Configure.Contains(g_Keys.admin.bindaddress))
		m_BindAddress = g_Configure.GetString(g_Keys.admin.bindaddress);

	// Create listening socket
	m_ListenFd = socket(AF_INET, SOCK_STREAM, 0);
	if (m_ListenFd < 0)
	{
		std::cerr << "Admin: failed to create socket: " << strerror(errno) << std::endl;
		return false;
	}

	int opt = 1;
	setsockopt(m_ListenFd, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt));

	struct sockaddr_in addr{};
	addr.sin_family = AF_INET;
	addr.sin_port = htons(m_Port);
	inet_pton(AF_INET, m_BindAddress.c_str(), &addr.sin_addr);

	if (bind(m_ListenFd, (struct sockaddr *)&addr, sizeof(addr)) < 0)
	{
		std::cerr << "Admin: bind failed on " << m_BindAddress << ":" << m_Port << ": " << strerror(errno) << std::endl;
		close(m_ListenFd);
		m_ListenFd = -1;
		return false;
	}

	if (listen(m_ListenFd, 4) < 0)
	{
		std::cerr << "Admin: listen failed: " << strerror(errno) << std::endl;
		close(m_ListenFd);
		m_ListenFd = -1;
		return false;
	}

	// Runs in its own thread — does not block reflector audio processing
	m_Running = true;
	m_ListenFuture = std::async(std::launch::async, &CAdminSocket::ListenThread, this);

	std::cout << "Admin: listening on " << m_BindAddress << ":" << m_Port << std::endl;
	return true;
}

void CAdminSocket::Stop(void)
{
	m_Running = false;
	if (m_ListenFd >= 0)
	{
		shutdown(m_ListenFd, SHUT_RDWR);
		close(m_ListenFd);
		m_ListenFd = -1;
	}
	if (m_ListenFuture.valid())
		m_ListenFuture.get();
}

void CAdminSocket::ListenThread(void)
{
	SetThreadName("urfd-admin");
	while (m_Running)
	{
		struct pollfd pfd{};
		pfd.fd = m_ListenFd;
		pfd.events = POLLIN;

		int ret = poll(&pfd, 1, 1000);
		if (ret <= 0)
			continue;

		struct sockaddr_in clientAddr{};
		socklen_t addrLen = sizeof(clientAddr);
		int clientFd = accept(m_ListenFd, (struct sockaddr *)&clientAddr, &addrLen);
		if (clientFd < 0)
			continue;

		char addrStr[INET_ADDRSTRLEN];
		inet_ntop(AF_INET, &clientAddr.sin_addr, addrStr, sizeof(addrStr));
		std::string addr(addrStr);

		// Handle client in a detached thread so the listen loop stays responsive
		std::thread(&CAdminSocket::ClientThread, this, clientFd, addr).detach();
	}
}

// an answer whole (a log answer is large): send() may take only a part of it
static void SendAll(int fd, const std::string &s)
{
	size_t done = 0;
	while (done < s.size())
	{
		const ssize_t n = send(fd, s.data() + done, s.size() - done, MSG_NOSIGNAL);
		if (n < 0 && errno == EINTR)
			continue;
		if (n <= 0)
			return;	// gone or not reading (SO_SNDTIMEO): dropped by the read loop
		done += size_t(n);
	}
}

void CAdminSocket::ClientThread(int clientFd, const std::string &clientAddr)
{
	SetThreadName("urfd-admin-cl");
	struct timeval tv;
	tv.tv_sec = 5;
	tv.tv_usec = 0;
	setsockopt(clientFd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
	setsockopt(clientFd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));	// a client that does not read is dropped

	// a command may arrive split over several segments, so collect up to the newline
	std::string pending;
	while (m_Running)
	{
		char buf[ADMIN_MAX_MSG_SIZE];
		ssize_t n = recv(clientFd, buf, sizeof(buf), 0);
		if (n <= 0)
			break;
		pending.append(buf, n);

		std::string::size_type eol;
		while ((eol = pending.find('\n')) != std::string::npos)
		{
			std::string line = pending.substr(0, eol);
			pending.erase(0, eol + 1);
			if (!line.empty() && line.back() == '\r')
				line.pop_back();
			if (line.empty())
				continue;

			try
			{
				auto cmd = nlohmann::json::parse(line);
				auto response = HandleCommand(cmd, clientAddr);
				// replace: a note or log line that is no UTF-8 must not make the answer fail
				std::string respStr = response.dump(-1, ' ', false, nlohmann::json::error_handler_t::replace) + "\n";
				SendAll(clientFd, respStr);
			}
			catch (const nlohmann::json::exception &)
			{
				nlohmann::json err = {{"status", "error"}, {"message", "invalid JSON"}};
				std::string respStr = err.dump() + "\n";
				SendAll(clientFd, respStr);
			}
			catch (const std::exception &e)
			{
				// this thread is detached, an exception leaving it would end urfd
				nlohmann::json err = {{"status", "error"}, {"message", std::string("command failed: ") + e.what()}};
				std::string respStr = err.dump(-1, ' ', false, nlohmann::json::error_handler_t::replace) + "\n";
				SendAll(clientFd, respStr);
			}
		}
		// no command is that long, a client that never sends a newline is dropped
		if (pending.size() > ADMIN_MAX_MSG_SIZE)
			break;
	}

	close(clientFd);
}

enum class UrfListener { disabled, ipv4Only, withIPv6 };

static UrfListener ActivePeerListener(EProtocol protocol, uint16_t *port = nullptr)
{
	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	const auto *urf = protocols.FindByType(protocol);
	if (port)
		*port = urf ? urf->GetPort() : 0;
	const auto listener = !urf ? UrfListener::disabled : (urf->HasSocket6() ? UrfListener::withIPv6 : UrfListener::ipv4Only);
	protocols.Unlock();
	return listener;
}

static std::string OpenPeerModules(EProtocol protocol)
{
	std::string modules;
	for (const auto module : g_Reflector.GetModules())
		if (g_Reflector.IsModuleOpenTo(module, protocol))
			modules += module;
	return modules;
}

static std::string XlxPeerWriteBlock(uint16_t port)
{
	if (port >= CInterlinkMap::MinPort && port <= CInterlinkMap::MaxPort)
		return {};
	return "XLXPeer listener port " + std::to_string(port) + " is outside the interlink file's writable range (" +
		std::to_string(CInterlinkMap::MinPort) + "–" + std::to_string(CInterlinkMap::MaxPort) +
		"). Add and edit are unavailable.";
}

static nlohmann::json CmdPeerList(bool xlx)
{
	const auto protocol = xlx ? EProtocol::xlxpeer : EProtocol::urf;
	std::vector<CInterlinkMap::StaticPeer> saved;
	const auto error = g_GateKeeper.ListStaticPeers(saved, xlx);
	if (!error.empty())
		return {{"status", "error"}, {"message", error}};

	std::set<std::string> connected;
	{
		// The saved-file read released its lock. Never nest it with the live peer lock.
		const auto release = [](CPeers *) { g_Reflector.ReleasePeers(); };
		const std::unique_ptr<CPeers, decltype(release)> peers(g_Reflector.GetPeers(), release);
		for (const auto &peer : *peers)
			if (peer->GetProtocol() == protocol)
				connected.insert(peer->GetCallsign().GetBase());
	}
	uint16_t port;
	const auto listener = ActivePeerListener(protocol, &port);
	nlohmann::json peers = nlohmann::json::array();
	// Status is by callsign only; a live session need not match the saved endpoint or modules.
	for (const auto &peer : saved)
	{
		peers.push_back({{"callsign", peer.callsign}, {"address", peer.address}, {"modules", peer.modules},
			{"port", peer.port}, {"connected", connected.count(peer.callsign) != 0}});
		if (xlx)
		{
			peers.back()["saved_port"] = peer.savedPort.empty() ? nlohmann::json(nullptr) : nlohmann::json(peer.savedPort);
			if (!peer.port)
				peers.back()["port"] = nullptr;
			peers.back()["effective_port"] = listener == UrfListener::disabled ? nlohmann::json(nullptr) : nlohmann::json(port);
		}
		if (!peer.revision.empty())
			peers.back()["revision"] = peer.revision;
	}
	nlohmann::json result = {{"status", "ok"}, {"enabled", listener != UrfListener::disabled},
		{"modules", OpenPeerModules(protocol)}, {"peers", std::move(peers)}};
	if (xlx)
	{
		result["port"] = port;
		if (listener != UrfListener::disabled)
		{
			const auto blocked = XlxPeerWriteBlock(port);
			if (!blocked.empty())
				result["write_blocked"] = blocked;
		}
	}
	return result;
}

enum class PeerAction { add, edit, remove };

static nlohmann::json CmdPeerWrite(const nlohmann::json &cmd, PeerAction action, bool xlx)
{
	if (!cmd.contains("callsign") || !cmd["callsign"].is_string())
		return {{"status", "error"}, {"message", "callsign must be a string"}};
	const auto callsign = cmd["callsign"].get<std::string>();
	std::string revision;
	if (action != PeerAction::add)
	{
		if (cmd.contains("revision") && cmd["revision"].is_string())
			revision = cmd["revision"].get<std::string>();
		if (revision.size() != 64 || revision.find_first_not_of("0123456789abcdef") != std::string::npos)
			return {{"status", "error"}, {"message", "refresh the saved list and select a current peer row"}};
	}

	// Keep running policy and the watched path stable through persistence, in
	// the same lock order as SIGHUP. Don't wait for an in-progress config reload.
	std::unique_lock<std::mutex> config(BMConfigMutex(), std::try_to_lock);
	if (!config.owns_lock())
		return {{"status", "error"}, {"message", "configuration is busy; retry shortly"}};
	const auto write = [&](const CInterlinkMap::StaticPeer *replacement) -> nlohmann::json {
		const auto error = g_GateKeeper.WriteStaticPeer(callsign, revision, replacement, xlx);
		if (!error.empty())
			return {{"status", "error"}, {"message", error}};
		return {{"status", "ok"}, {"message", action == PeerAction::remove ? "removed from saved links" : "saved"}};
	};
	if (action == PeerAction::remove)
	{
		if (!cmd.contains("confirmed") || cmd["confirmed"] != true)
			return {{"status", "error"}, {"message", "confirm deletion of the saved peer link"}};
		return write(nullptr);
	}
	for (const char *field : {"address", "modules"})
		if (!cmd.contains(field) || !cmd[field].is_string())
			return {{"status", "error"}, {"message", "callsign, address and modules must be strings"}};
	const auto protocol = xlx ? EProtocol::xlxpeer : EProtocol::urf;
	uint16_t listenerPort;
	const auto listener = ActivePeerListener(protocol, &listenerPort);
	if (xlx && listener != UrfListener::disabled)
	{
		const auto blocked = XlxPeerWriteBlock(listenerPort);
		if (!blocked.empty())
			return {{"status", "error"}, {"message", blocked}};
	}
	// Use a wide unsigned value so a large or negative JSON integer cannot narrow to a valid port.
	const uint64_t port = cmd.contains("port") && cmd["port"].is_number_integer() ? cmd["port"].get<uint64_t>() : 0;
	if (port < CInterlinkMap::MinPort || port > CInterlinkMap::MaxPort)
		return {{"status", "error"}, {"message", "peer port must be an integer from 1024 to 49000"}};
	if (listener == UrfListener::disabled)
		return {{"status", "error"}, {"message", xlx ? "XLXPeer is disabled" : "URF is disabled"}};
	if (xlx && port != listenerPort)
		return {{"status", "error"}, {"message", "XLXPeer sends to its own listener port; the remote port must match"}};
	const auto modules = cmd["modules"].get<std::string>();
	if (modules.empty() || modules.find_first_not_of(OpenPeerModules(protocol)) != std::string::npos)
		return {{"status", "error"}, {"message", xlx ? "select unique modules open to XLXPeer" : "select unique modules open to URF"}};

	const auto address = cmd["address"].get<std::string>();
	in6_addr ipv6 {};
	if (inet_pton(AF_INET6, address.c_str(), &ipv6) == 1)
	{
		if (IN6_IS_ADDR_V4MAPPED(&ipv6))
			return {{"status", "error"}, {"message", "use the plain IPv4 address instead of an IPv4-mapped IPv6 literal"}};
		if (listener == UrfListener::ipv4Only)
			return {{"status", "error"}, {"message", xlx ? "IPv6 requires a running XLXPeer IPv6 listener" : "IPv6 requires a running URF IPv6 listener"}};
	}
	const CInterlinkMap::StaticPeer replacement {callsign, address, modules, uint16_t(port)};
	return write(&replacement);
}

namespace {
using nlohmann::json;

constexpr auto NativeConfig = "/usr/local/etc/urfd-ng/urfd.ini";
constexpr size_t UpdateStatusLimit = 4096;
constexpr uint64_t UpdateMaxAge = 900;

struct UpdateFd {
	explicit UpdateFd(int descriptor) : fd(descriptor) {}
	~UpdateFd() { if (fd >= 0) close(fd); }
	UpdateFd(const UpdateFd &) = delete;
	UpdateFd &operator=(const UpdateFd &) = delete;
	int fd;
};

bool SafeUpdateDirectory(int fd, bool privateMode)
{
	struct stat st {};
	return fd >= 0 && fstat(fd, &st) == 0 && S_ISDIR(st.st_mode) && st.st_uid == 0 &&
		(privateMode ? (st.st_mode & 07777) == 0700 : (st.st_mode & 0022) == 0);
}

bool OpenUpdateDirectory(UpdateFd &dir)
{
	if (g_Reflector.GetConfigPath() != NativeConfig)
		return false;
	const int flags = O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC;
	dir.fd = open("/", flags);
	if (!SafeUpdateDirectory(dir.fd, false))
		return false;
	const char *components[] = { "var", "lib", "urf-config-supervisor", "approved-update" };
	for (size_t i = 0; i < 4; ++i)
	{
		UpdateFd next(openat(dir.fd, components[i], flags));
		if (!SafeUpdateDirectory(next.fd, i >= 2))
			return false;
		std::swap(dir.fd, next.fd);
	}
	return true;
}

constexpr int UpdateFileFlags = O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC;

bool SafeUpdateFile(int fd, struct stat &st)
{
	return fd >= 0 && fstat(fd, &st) == 0 && S_ISREG(st.st_mode) && st.st_uid == 0 &&
		(st.st_mode & 07777) == 0600 && st.st_nlink == 1;
}

bool UpdateSha(const json &value)
{
	if (!value.is_string())
		return false;
	const auto &sha = value.get_ref<const std::string &>();
	return sha.size() == 40 && sha.find_first_not_of("0123456789abcdef") == std::string::npos;
}

json ReadUpdateRecord(int dir, const char *name, size_t members)
{
	struct stat st {};
	UpdateFd file(openat(dir, name, O_RDONLY | UpdateFileFlags));
	if (!SafeUpdateFile(file.fd, st) || st.st_size <= 0 || st.st_size > off_t(UpdateStatusLimit))
		return nullptr;
	std::string bytes;
	char buffer[UpdateStatusLimit + 1];
	while (bytes.size() <= UpdateStatusLimit)
	{
		const auto count = read(file.fd, buffer, sizeof(buffer) - bytes.size());
		if (count < 0)
			return nullptr;
		if (count == 0)
			break;
		bytes.append(buffer, size_t(count));
	}
	if (bytes.size() > UpdateStatusLimit || bytes.find('\0') != std::string::npos)
		return nullptr;
	// Count keys before JSON object normalization so duplicate keys cannot
	// make an invalid worker record appear to have the expected shape.
	size_t keys = 0;
	const auto data = json::parse(bytes, [&keys](int, json::parse_event_t event, json &) {
		if (event == json::parse_event_t::key) ++keys;
		return true;
	}, false);
	if (!data.is_object() || data.size() != members || keys != members ||
		!data.contains("format") || !data["format"].is_number_integer() || data["format"] != 1)
		return nullptr;
	return data;
}

// A policy file is the host's opt-in. Its contents and diagnostics stay with
// the worker; only the bounded, validated status fields can reach Admin.
json ReadSoftwareUpdateStatus(int dir, bool &fresh)
{
	struct stat st {};
	UpdateFd policy(openat(dir, "policy.json", O_RDONLY | UpdateFileFlags));
	if (!SafeUpdateFile(policy.fd, st))
		return nullptr;
	const auto data = ReadUpdateRecord(dir, "status.json", 7);
	if (data.is_null() || !data.contains("mode") || (data["mode"] != "manual" && data["mode"] != "automatic") ||
		!data.contains("phase") || !data["phase"].is_string() ||
		!data.contains("installed") || !UpdateSha(data["installed"]) ||
		!data.contains("candidate") || (data["candidate"] != "" && !UpdateSha(data["candidate"])) ||
		!data.contains("approval") || (data["approval"] != "" && !UpdateSha(data["approval"])) ||
		!data.contains("checked_at") || !data["checked_at"].is_number_integer())
		return nullptr;
	const auto &phase = data["phase"];
	if (phase != "idle" && phase != "available" && phase != "applying" && phase != "updated" &&
		phase != "blocked" && phase != "failed")
		return nullptr;
	if ((data["candidate"] == "") != (data["approval"] == "") ||
		(phase == "available" && (data["candidate"] == "" || data["candidate"] == data["installed"])))
		return nullptr;
	const auto &checked = data["checked_at"];
	const auto now = std::time(nullptr);
	if (now <= 0 || (!checked.is_number_unsigned() && checked.get<int64_t>() <= 0))
		return nullptr;
	const auto stamp = checked.get<uint64_t>();
	if (stamp == 0 || stamp > uint64_t(now))
		return nullptr;
	fresh = uint64_t(now) - stamp < UpdateMaxAge;
	return {{"format", 1}, {"mode", data["mode"]}, {"phase", phase}, {"installed", data["installed"]},
		{"candidate", data["candidate"]}, {"approval", data["approval"]}, {"checked_at", stamp}};
}

bool UpdateAlreadyQueued(int dir)
{
	struct stat st {};
	// Any entry (even an invalid one) occupies the queue. Never follow it.
	return fstatat(dir, "request.json", &st, AT_SYMLINK_NOFOLLOW) == 0 || errno != ENOENT;
}

void AddSoftwareUpdateOfferTag(int dir, json &status)
{
	const auto label = ReadUpdateRecord(dir, "offer-tag.json", 5);
	if (label.is_null() || !label.contains("candidate") || label["candidate"] != status["candidate"] ||
		!label.contains("approval") || label["approval"] != status["approval"] ||
		!label.contains("checked_at") || !label["checked_at"].is_number_integer() ||
		label["checked_at"] != status["checked_at"] || !label.contains("tag") || !label["tag"].is_string())
		return;
	const auto &tag = label["tag"].get_ref<const std::string &>();
	constexpr size_t prefixLength = sizeof("urf-update-") - 1;
	if (tag.size() > prefixLength && tag.size() <= 1024 - (sizeof("refs/tags/") - 1) &&
		tag.compare(0, prefixLength, "urf-update-") == 0 &&
		tag.find_first_not_of("0123456789", prefixLength) == std::string::npos)
		status["tag"] = tag;
}

bool CanQueueSoftwareUpdate(int dir)
{
	return geteuid() == 0 && faccessat(dir, ".", W_OK, AT_EACCESS) == 0;
}

bool SoftwareUpdateWorkerRunning(int dir)
{
	UpdateFd lock(openat(dir, "worker.lock", O_RDONLY | UpdateFileFlags));
	struct stat st {};
	return SafeUpdateFile(lock.fd, st) && flock(lock.fd, LOCK_SH | LOCK_NB) != 0 && errno == EWOULDBLOCK;
}

json SoftwareUpdateStatus()
{
	const json unavailable = {{"status", "ok"}, {"availability", "unavailable"}};
	UpdateFd dir(-1);
	if (!OpenUpdateDirectory(dir))
		return unavailable;
	UpdateFd lock(openat(dir.fd, "request.lock", O_RDONLY | UpdateFileFlags));
	struct stat st {};
	const bool safeLock = SafeUpdateFile(lock.fd, st);
	const bool held = safeLock && flock(lock.fd, LOCK_SH | LOCK_NB) == 0;
	const bool busy = safeLock && !held && errno == EWOULDBLOCK;
	bool fresh = false;
	auto status = ReadSoftwareUpdateStatus(dir.fd, fresh);
	if (status.is_null())
		return unavailable;
	const auto phase = status["phase"];
	const bool manual = status["mode"] == "manual";
	const bool queued = manual && UpdateAlreadyQueued(dir.fd);
	// Offer freshness limits new requests, not progress or the worker's
	// independent lifetime for an already queued request.
	if (!fresh && phase != "applying" && phase != "blocked" && phase != "failed" && !(phase == "available" && queued))
		return unavailable;
	const char *availability = "read_only";
	if (phase == "applying")
	{
		if (SoftwareUpdateWorkerRunning(dir.fd))
			availability = "busy";
		else
			status["phase"] = "interrupted";
	}
	else if (manual)
	{
		if (busy || queued)
			availability = "busy";
		else if (held && phase == "available" && CanQueueSoftwareUpdate(dir.fd))
			availability = "ready";
	}
	status["status"] = "ok";
	status["availability"] = availability;
	if (phase == "available")
		AddSoftwareUpdateOfferTag(dir.fd, status);
	return status;
}

json UpdateError(const char *code, const char *message)
{
	return {{"status", "error"}, {"code", code}, {"message", message}};
}

json SoftwareUpdateRequest(const json &cmd)
{
	if (cmd.size() != 5 || !cmd.contains("candidate") || !UpdateSha(cmd["candidate"]) ||
		!cmd.contains("approval") || !UpdateSha(cmd["approval"]) ||
		!cmd.contains("confirmation") || cmd["confirmation"] != "UPDATE")
		return UpdateError("update_invalid", "An exact revision, signed approval, and UPDATE confirmation are required.");
	const auto unavailable = UpdateError("update_unavailable", "Software update requests are unavailable.");
	const auto busy = UpdateError("update_busy", "An update is already queued or the host is busy.");
	UpdateFd dir(-1);
	if (!OpenUpdateDirectory(dir) || !CanQueueSoftwareUpdate(dir.fd))
		return unavailable;
	UpdateFd lock(openat(dir.fd, "request.lock", O_RDWR | UpdateFileFlags));
	struct stat st {};
	if (!SafeUpdateFile(lock.fd, st))
		return unavailable;
	if (flock(lock.fd, LOCK_EX | LOCK_NB) != 0)
		return errno == EWOULDBLOCK ? busy : unavailable;
	bool fresh = false;
	const auto status = ReadSoftwareUpdateStatus(dir.fd, fresh);
	if (status.is_null() || status["mode"] != "manual")
		return unavailable;
	if (status["phase"] == "applying")
		return SoftwareUpdateWorkerRunning(dir.fd) ? busy : unavailable;
	if (UpdateAlreadyQueued(dir.fd))
		return busy;
	if (!fresh)
		return unavailable;
	if (status["phase"] != "available" || status["candidate"] != cmd["candidate"] || status["approval"] != cmd["approval"])
		return UpdateError("update_candidate_changed", "The approved revision or signed approval changed. Refresh update status before confirming.");

	// Do not expose a partial request, replace an existing entry, or launch an
	// installer. The host is the only consumer of this fixed-size transaction.
	const auto body = json({{"format", 1}, {"candidate", cmd["candidate"]}, {"approval", cmd["approval"]}}).dump() + '\n';
	const auto unconfirmed = UpdateError("update_unconfirmed", "Could not confirm an update request. Check status before trying again.");
	uint64_t nonce;
	if (getrandom(&nonce, sizeof(nonce), GRND_NONBLOCK) != sizeof(nonce))
		return unconfirmed;
	const auto temporary = ".request-" + std::to_string(nonce);
	UpdateFd file(openat(dir.fd, temporary.c_str(), O_WRONLY | O_CREAT | O_EXCL | UpdateFileFlags, 0600));
	if (file.fd < 0)
		return unconfirmed;
	if (!SafeUpdateFile(file.fd, st) || write(file.fd, body.data(), body.size()) != ssize_t(body.size()) || fsync(file.fd) != 0)
	{
		unlinkat(dir.fd, temporary.c_str(), 0);
		return unconfirmed;
	}
	if (renameat2(dir.fd, temporary.c_str(), dir.fd, "request.json", RENAME_NOREPLACE) != 0)
	{
		const bool alreadyQueued = errno == EEXIST;
		unlinkat(dir.fd, temporary.c_str(), 0);
		return alreadyQueued ? busy : unconfirmed;
	}
	// A directory flush failure is indeterminate: leave the published request
	// alone and never retry a write on behalf of the operator.
	if (fsync(dir.fd) != 0)
		return unconfirmed;
	return {{"status", "ok"}, {"queued", true}};
}
} // namespace

nlohmann::json CAdminSocket::HandleCommand(const nlohmann::json &cmd, const std::string &clientAddr)
{
	if (!cmd.contains("cmd"))
		return {{"status", "error"}, {"message", "missing 'cmd' field"}};

	std::string command = cmd["cmd"];

	// Auth does not require token
	if (command == "auth")
		return CmdAuth(cmd, clientAddr);

	// All other commands require valid token
	if (!cmd.contains("token") || !cmd["token"].is_string() || !ValidateToken(cmd["token"]))
		return {{"status", "error"}, {"code", "auth"}, {"message", "authentication required"}};

	// Software updates never mutate the configuration. The host worker owns
	// installation and the config transaction guard; Admin only uses its queue lock.
	if (command == "software_update_status")
		return SoftwareUpdateStatus();
	if (command == "software_update_request")
		return SoftwareUpdateRequest(cmd);

    // All mutating commands (including unknown/plugin commands) are serialized
    // against the supervisor. A durable queue/journal blocks writes after a crash.
    const auto action = cmd.contains("action") && cmd["action"].is_string()
        ? cmd["action"].get<std::string>() : std::string();
    const bool readOnly = command == "status" || command == "bm_list" ||
        command == "general_config_list" || command == "tg_list" ||
        command == "tc_stats" || command == "log" || command == "credentials_status" ||
        command == "whitelist_list" || command == "blacklist_list" ||
        command == "dcs_map_list" || command == "dextra_map_list" ||
        command == "dplus_map_list" || command == "ysf_map_list" ||
        command == "svxs_user_list" || command == "svxs_peer_list" ||
        command == "mmdvm_user_list" || command == "mmdvm_tg_list" ||
        command == "mmdvm_peer_list" || command == "urf_peer_list" || command == "xlx_peer_list" ||
        (command == "general_config_edit" && action == "load") ||
        (command == "general_config_backups" && (action.empty() || action == "list" || action == "preview")) ||
        (command == "general_config_activation" && (action == "status" || action == "review"));
    struct TransactionFD {
        int fd = -1;
        ~TransactionFD() { if (fd >= 0) close(fd); }
    } transaction;
    if (!readOnly) {
        const auto path = g_Reflector.GetConfigPath();
        const auto busy = nlohmann::json{{"status","error"},{"code","activation_busy"},
            {"message","Configuration transaction busy or unavailable; retry after activation recovery."}};
        transaction.fd = open((path + ".transaction.lock").c_str(),
            O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK, 0600);
        struct stat st {};
        if (transaction.fd < 0 || fstat(transaction.fd,&st) || !S_ISREG(st.st_mode) ||
            st.st_uid != 0 || (st.st_mode & 0077) || st.st_nlink != 1 ||
            flock(transaction.fd, LOCK_EX | LOCK_NB)) return busy;
        auto present = [](const std::string &p) {
            struct stat info {};
            return lstat(p.c_str(), &info) == 0 || errno != ENOENT;
        };
        if (present(path + ".activation-request.json") ||
            present(path + ".activation-transaction.json") ||
            (path == "/usr/local/etc/urfd-ng/urfd.ini" &&
             present("/var/lib/urf-config-supervisor/transaction.json"))) return busy;
    }


	




if (command == "bm_disable" || command == "bm_enable")
{
    const auto name = cmd.value("name", std::string());
    const bool disabled = command == "bm_disable";

    auto &protocols = g_Reflector.GetProtocols();

    protocols.Lock();

    bool found = false;

    for (const auto &client : protocols.MmdvmClients())
    {
        if (client->GetName() == name)
        {
            found = true;
            break;
        }
    }

    protocols.Unlock();

    if (!found)
        return {
            {"status", "error"},
            {"message", "Client is not initialized"}
        };

    const auto config = BMConfigList();

    if (config.value("status", std::string()) != "ok")
        return config;

    if (config.value("pending", false))
        return {
            {"status", "error"},
            {"message", "Apply pending configuration changes first"}
        };

    const auto saved = BMConfigSetDisabled({
        {"name", name},
        {"disabled", disabled}
    });

    if (saved.value("status", std::string()) != "ok")
        return saved;

    if (kill(getpid(), SIGHUP) != 0)
        return {
            {"status", "error"},
            {"message", "State saved, but reload signal failed"}
        };

    return {
        {"status", "ok"},
        {"name", name},
        {"disabled", disabled},
        {"message", name + (disabled
            ? " disable saved; applying"
            : " enable saved; applying")}
    };
}
else if (command == "bm_pause" || command == "bm_resume")
{
    const auto name = cmd.value("name", std::string());

    if (name.empty())
        return {
            {"status", "error"},
            {"message", "Client name required"}
        };

    auto &protocols = g_Reflector.GetProtocols();
    protocols.Lock();

    bool found = false;
    const bool paused = command == "bm_pause";

    for (const auto &client : protocols.MmdvmClients())
    {
        if (client->GetName() == name)
        {
            client->SetBridgePaused(paused);
            found = true;
            break;
        }
    }

    protocols.Unlock();

    if (!found)
        return {
            {"status", "error"},
            {"message", "Client is not running"}
        };

    std::cout << "Admin: " << name
              << (paused ? " paused" : " resumed")
              << std::endl;

    return {
        {"status", "ok"},
        {"name", name},
        {"paused", paused},
        {"message", name + (paused ? " paused" : " resumed")}
    };
}
else 
if (command == "bm_remove")
    return BMConfigRemove(cmd);
else if (command == "bm_save")
    return BMConfigSave(cmd);
else 
if (command == "general_config_activation")
    return BMGeneralActivation(cmd);
else if (command == "general_config_backups")
    return BMGeneralBackups(cmd);
else if (command == "general_config_edit")
    return BMGeneralConfigEdit(cmd);
else if (command == "general_config_list")
    return BMGeneralConfigList();
else if (command == "bm_list")
    return BMConfigList();
else if (command == "config_reload")
{
    const auto config = BMConfigList();

    if (config.value("status", std::string()) != "ok")
        return config;

    if (config.value("listener_autolink_restart_required", false))
        return {{"status", "error"},
            {"message", "Pending listener autolink changes require a full restart. Use Restart URFD-NG instead."}};

    if (config.value("restart_required", false))
        return {
            {"status", "error"},
            {"message",
             "Pending client changes require a full restart. "
             "Use Restart URFD-NG instead."}
        };


    std::cout << "Admin: configuration reload requested" << std::endl;

    if (kill(getpid(), SIGHUP) != 0)
        return {{"status", "error"}, {"message", "Reload signal failed"}};

    return {{"status", "ok"}, {"message", "Configuration reload requested"}};
}
else if (command == "service_restart")
{
    std::cout << "Admin: reflector restart requested" << std::endl;

    if (kill(getpid(), SIGUSR1) != 0)
        return {{"status", "error"}, {"message", "Restart signal failed"}};

    return {{"status", "ok"}, {"message", "Reflector restart requested"}};
}
else if (command == "tg_add")
		return CmdTGAdd(cmd);
	else if (command == "tg_remove")
		return CmdTGRemove(cmd);
	else if (command == "tg_list")
		return CmdTGList(cmd);
	else if (command == "status")
		return CmdStatus();
	else if (command == "reconnect")
		return CmdReconnect(cmd);
	else if (command == "tc_stats")
		return CmdTCStats();
	else if (command == "log")
		return CmdLog(cmd);
	else if (command == "kerchunk")
		return CmdKerchunk(cmd);
	else if (command == "block")
		return CmdBlock(cmd);
	else if (command == "unblock")
		return CmdUnblock(cmd);
	else if (command == "block_reset")
		return CmdBlockReset();
	else if (command == "whitelist_list" || command == "whitelist_add" || command == "whitelist_remove")
		return CmdAccessList(cmd, true, command.substr(10));
	else if (command == "blacklist_list" || command == "blacklist_add" || command == "blacklist_remove")
		return CmdAccessList(cmd, false, command.substr(10));
	else if (command == "dcs_map_add")
		return CmdDcsMapAdd(cmd);
	else if (command == "dcs_map_remove")
		return CmdDcsMapRemove(cmd);
	else if (command == "dcs_map_list")
		return CmdDcsMapList();
	else if (command == "dextra_map_add")
		return CmdDExtraMapAdd(cmd);
	else if (command == "dextra_map_remove")
		return CmdDExtraMapRemove(cmd);
	else if (command == "dextra_map_list")
		return CmdDExtraMapList();
	else if (command == "dplus_map_add")
		return CmdDPlusMapAdd(cmd);
	else if (command == "dplus_map_remove")
		return CmdDPlusMapRemove(cmd);
	else if (command == "dplus_map_list")
		return CmdDPlusMapList();
	else if (command == "ysf_map_add")
		return CmdYsfMapAdd(cmd);
	else if (command == "ysf_map_remove")
		return CmdYsfMapRemove(cmd);
	else if (command == "ysf_map_list")
		return CmdYsfMapList();
	else if (command == "svxs_user_add")
		return CmdSvxsUserAdd(cmd);
	else if (command == "svxs_user_remove")
		return CmdSvxsUserRemove(cmd);
	else if (command == "svxs_user_list")
		return CmdSvxsUserList();
	else if (command == "svxs_peer_list")
		return CmdSvxsPeerList();
	else if (command == "mmdvm_user_add")
		return CmdMmdvmUserAdd(cmd);
	else if (command == "mmdvm_user_remove")
		return CmdMmdvmUserRemove(cmd);
	else if (command == "mmdvm_user_list")
		return CmdMmdvmUserList();
	else if (command == "mmdvm_tg_add")
		return CmdMmdvmTGAdd(cmd);
	else if (command == "mmdvm_tg_remove")
		return CmdMmdvmTGRemove(cmd);
	else if (command == "mmdvm_tg_list")
		return CmdMmdvmTGList();
	else if (command == "mmdvm_peer_list")
		return CmdMmdvmPeerList();
	else if (command == "urf_peer_list" || command == "xlx_peer_list")
		return CmdPeerList(command == "xlx_peer_list");
	else if (command == "urf_peer_add" || command == "xlx_peer_add")
		return CmdPeerWrite(cmd, PeerAction::add, command == "xlx_peer_add");
	else if (command == "urf_peer_edit" || command == "xlx_peer_edit")
		return CmdPeerWrite(cmd, PeerAction::edit, command == "xlx_peer_edit");
	else if (command == "urf_peer_delete" || command == "xlx_peer_delete")
		return CmdPeerWrite(cmd, PeerAction::remove, command == "xlx_peer_delete");
	else if (command == "credentials_flush")
		return CmdCredentialsFlush(cmd);
	else if (command == "credentials_status")
		return CmdCredentialsStatus();
	else if (command == "clear_users")
	{
		auto *users = g_Reflector.GetUsers();
		users->Clear();
		g_Reflector.ReleaseUsers();
		return {{"status", "ok"}, {"message", "last heard list cleared"}};
	}

	// the commands of the plugins: "plugin" names one ("name"), with the command in
	// "command"; a command of a plugin also works by itself
	if (command == "plugin")
	{
		if (!cmd.contains("name") || !cmd["name"].is_string() || !cmd.contains("command") || !cmd["command"].is_string())
			return {{"status", "error"}, {"message", "missing required fields: name, command"}};
		for (size_t i = 0; i < g_Plugins.Size(); i++)
		{
			auto &plugin = g_Plugins.Get(i);
			if (cmd["name"].get<std::string>() != plugin.GetName())
				continue;
			nlohmann::json result;
			if (plugin.AdminCommand(FindPluginProtocol(g_Plugins.GetId(i)), cmd["command"].get<std::string>(), cmd, result))
				return result;
			return {{"status", "error"}, {"message", "unknown command of " + std::string(plugin.GetName()) + ": " + cmd["command"].get<std::string>()}};
		}
		return {{"status", "error"}, {"message", "no plugin " + cmd["name"].get<std::string>()}};
	}
	for (size_t i = 0; i < g_Plugins.Size(); i++)
	{
		nlohmann::json result;
		if (g_Plugins.Get(i).AdminCommand(FindPluginProtocol(g_Plugins.GetId(i)), command, cmd, result))
			return result;
	}

	return {{"status", "error"}, {"message", "unknown command: " + command}};
}

////////////////////////////////////////////////////////////////////////////////////////
// Auth

// clientAddr: where the login comes from (the TCP peer, or "ws:" and the
// browser's address); a wrong password pauses that address only, so nobody
// can keep the sysop out by failing on purpose
nlohmann::json CAdminSocket::CmdAuth(const nlohmann::json &cmd, const std::string &clientAddr)
{
	if (!cmd.contains("password") || !cmd["password"].is_string())
		return {{"status", "error"}, {"message", "missing password"}};

	std::string pw = cmd["password"];

	// after a wrong password, refuse every attempt from there for a while,
	// longer with every further one, so that passwords can't be guessed at any speed
	const auto now = std::chrono::steady_clock::now();
	{
		std::lock_guard<std::mutex> lock(m_TokenMutex);
		auto it = m_AuthFailures.find(clientAddr);
		if (it != m_AuthFailures.end())
		{
			const unsigned shift = std::min(it->second.count - 1, 16u);
			const auto pause = std::chrono::seconds(std::min<long>(long(ADMIN_AUTH_FAIL_DELAY) << shift, ADMIN_AUTH_FAIL_MAX));
			if (now - it->second.last < pause)
				return {{"status", "error"}, {"message", "too many attempts, try again later"}};
		}
	}

	// compare in constant time; with an [Admin] User the user as well
	auto same = [](const std::string &given, const std::string &secret) {
		size_t diff = given.size() ^ secret.size();	// no early return: the time tells no length
		for (size_t i = 0; i < given.size(); i++)
			diff |= (unsigned char)given[i] ^ (unsigned char)(i < secret.size() ? secret[i] : 0);
		return 0 == diff;
	};
	const std::string user = cmd.contains("user") && cmd["user"].is_string() ? cmd["user"].get<std::string>() : std::string();
	const bool userOk = same(user, m_User) || m_User.empty();
	const bool match = !m_Password.empty() && same(pw, m_Password) && userOk;
	if (!match)
	{
		std::lock_guard<std::mutex> lock(m_TokenMutex);
		// forget old failures, and the oldest ones when too many addresses tried
		for (auto it = m_AuthFailures.begin(); it != m_AuthFailures.end(); )
		{
			if (now - it->second.last > std::chrono::seconds(ADMIN_AUTH_FAIL_KEEP))
				it = m_AuthFailures.erase(it);
			else
				++it;
		}
		while (m_AuthFailures.size() >= ADMIN_AUTH_FAIL_ENTRIES)
			m_AuthFailures.erase(std::min_element(m_AuthFailures.begin(), m_AuthFailures.end(),
				[](const auto &a, const auto &b) { return a.second.last < b.second.last; }));
		auto &f = m_AuthFailures[clientAddr];
		f.count++;
		f.last = now;
		std::cerr << "Admin: authentication failed from " << clientAddr << std::endl;
		return {{"status", "error"}, {"message", m_User.empty() ? "invalid password" : "invalid user or password"}};
	}

	std::string token = GenerateToken();

	{
		std::lock_guard<std::mutex> lock(m_TokenMutex);
		m_AuthFailures.erase(clientAddr);
		m_Tokens[token] = std::chrono::steady_clock::now() + std::chrono::seconds(ADMIN_TOKEN_TTL_SECONDS);

		// Purge expired tokens (now: of this login, above)
		for (auto it = m_Tokens.begin(); it != m_Tokens.end(); )
		{
			if (now >= it->second)
				it = m_Tokens.erase(it);
			else
				++it;
		}
	}

	return {{"status", "ok"}, {"token", token}};
}

nlohmann::json CAdminSocket::Execute(const nlohmann::json &cmd, const std::string &clientAddr)
{
	if (!m_Enabled)
		return {{"status", "error"}, {"message", "admin interface disabled"}};
	try
	{
		return HandleCommand(cmd, clientAddr);
	}
	catch (const std::exception &e)
	{
		// a field of the wrong type
		return {{"status", "error"}, {"message", std::string("invalid command: ") + e.what()}};
	}
}

void CAdminSocket::RevokeToken(const std::string &token)
{
	std::lock_guard<std::mutex> lock(m_TokenMutex);
	m_Tokens.erase(token);
}

// a valid token counts as used: it runs out an hour after its last command
bool CAdminSocket::ValidateToken(const std::string &token)
{
	std::lock_guard<std::mutex> lock(m_TokenMutex);
	auto it = m_Tokens.find(token);
	if (it == m_Tokens.end())
		return false;
	const auto now = std::chrono::steady_clock::now();
	if (now >= it->second)
	{
		m_Tokens.erase(it);
		return false;
	}
	it->second = now + std::chrono::seconds(ADMIN_TOKEN_TTL_SECONDS);
	return true;
}

// 128 bits straight from the system's random source
std::string CAdminSocket::GenerateToken(void)
{
	std::random_device rd;
	std::ostringstream oss;
	oss << std::hex << std::setfill('0');
	for (int i = 0; i < 4; i++)
		oss << std::setw(8) << rd();
	return oss.str();
}

////////////////////////////////////////////////////////////////////////////////////////
// TG commands

nlohmann::json CAdminSocket::CmdTGAdd(const nlohmann::json &cmd)
{

    // Serialize administrative TG operations with lifecycle changes.
    std::lock_guard<std::mutex> configLock(BMConfigMutex());

	if (!cmd.contains("protocol") || !cmd.contains("tg") || !cmd.contains("module"))
		return {{"status", "error"}, {"message", "missing required fields: protocol, tg, module"}};

	std::string protocol = cmd["protocol"];
	uint32_t tg = cmd["tg"];
	std::string modStr = cmd["module"];
	if (modStr.empty() || modStr[0] < 'A' || modStr[0] > 'Z')
		return {{"status", "error"}, {"message", "module must be A-Z"}};
	char module = modStr[0];

	uint8_t timeslot = 2;
	if (cmd.contains("ts"))
		timeslot = cmd["ts"];

	int ttl = DYNAMIC_TG_TTL;
	if (cmd.contains("ttl"))
		ttl = cmd["ttl"];

	// Validate module exists in reflector
	if (!g_Reflector.IsValidModule(module))
		return {{"status", "error"}, {"message", std::string("module ") + module + " is not configured"}};

	if (IsMmdvmClientProtocol(protocol))
	{
		auto &protocols = g_Reflector.GetProtocols();
		protocols.Lock();
		auto mmdvm = FindMmdvmClient(protocols, protocol, cmd);
		if (!mmdvm)
		{
			protocols.Unlock();
			return {{"status", "error"}, {"message", "MMDVMClient connection not active"}};
		}
		
        // Prevent cross-network dynamic TG assignments.
        for (const auto &other : protocols.MmdvmClients())
        {
            if (other == mmdvm)
                continue;

            const auto &a = mmdvm->GetNetwork();
            const auto &b = other->GetNetwork();

            const bool conflict =
                (a == "brandmeister.network" &&
                 b == "amcomm.network") ||
                (a == "amcomm.network" &&
                 b == "brandmeister.network");

            if (conflict &&
                other->GetTGMap().IsModuleInUse(module))
            {
                protocols.Unlock();

                return {
                    {"status", "error"},
                    {"message",
                     "Module already assigned to another DMR network"}
                };
            }
        }

        // the network would get the TG from two of its hotspots
		for (const auto &other : protocols.MmdvmClients())
			if (other != mmdvm && other->GetNetwork() == mmdvm->GetNetwork() && other->GetTGMap().IsTGMapped(tg))
			{
				protocols.Unlock();
				return {{"status", "error"}, {"message", "TG" + std::to_string(tg) + " is mapped by " + other->GetName() + " in the same network already"}};
			}
		bool ok = mmdvm->GetTGMap().AddDynamic(tg, module, timeslot, ttl);
		protocols.Unlock();

		if (!ok)
			return {{"status", "error"}, {"message", "failed to add TG (module in use or static conflict)"}};

		// BM API / kerchunk / reconnect outside lock (HTTP I/O): the reconnect
		// after the API has the TG, before the kerchunk, which goes out on the
		// new login
		if (mmdvm->GetBmApi().IsConfigured())
		{
			mmdvm->GetBmApi().AddStaticTG(tg, timeslot);
			mmdvm->RequestReconnect();
		}
		else
		{
			mmdvm->RequestReconnect();
			mmdvm->RequestKerchunk(tg);
		}

		std::string method = mmdvm->GetBmApi().IsConfigured() ? "API" : "kerchunk";
		return {{"status", "ok"}, {"message", mmdvm->GetName() + " TG" + std::to_string(tg) + " -> Module " + module + " added via " + method}};
	}
	else if (protocol == "svxreflector")
	{
		auto &protocols = g_Reflector.GetProtocols();
		protocols.Lock();
		auto *proto = protocols.FindByType(EProtocol::svxreflector);
		if (!proto)
		{
			protocols.Unlock();
			return {{"status", "error"}, {"message", "SvxReflector protocol not active"}};
		}
		auto *svx = static_cast<CSvxReflectorProtocol *>(proto);
		bool ok = svx->AddDynamicTG(tg, module, ttl);
		protocols.Unlock();

		if (!ok)
			return {{"status", "error"}, {"message", "failed to add TG (module in use or conflict)"}};

		return {{"status", "ok"}, {"message", "SVX TG" + std::to_string(tg) + " -> Module " + module + " added"}};
	}
	else if (protocol == "svx")
	{
		auto &protocols = g_Reflector.GetProtocols();
		protocols.Lock();
		auto *proto = protocols.FindByType(EProtocol::svx);
		if (!proto)
		{
			protocols.Unlock();
			return {{"status", "error"}, {"message", "SVXServer protocol not active"}};
		}
		auto *svxs = static_cast<CSvxProtocol *>(proto);
		bool ok = svxs->AddDynamicTG(tg, module, ttl);
		protocols.Unlock();

		if (!ok)
			return {{"status", "error"}, {"message", "failed to add TG (module in use or conflict)"}};

		return {{"status", "ok"}, {"message", "SVXServer TG" + std::to_string(tg) + " -> Module " + module + " added"}};
	}

	return {{"status", "error"}, {"message", "unknown protocol: " + protocol}};
}

nlohmann::json CAdminSocket::CmdTGRemove(const nlohmann::json &cmd)
{

    // Serialize administrative TG operations with lifecycle changes.
    std::lock_guard<std::mutex> configLock(BMConfigMutex());

	if (!cmd.contains("protocol") || !cmd.contains("tg"))
		return {{"status", "error"}, {"message", "missing required fields: protocol, tg"}};

	std::string protocol = cmd["protocol"];
	uint32_t tg = cmd["tg"];

	if (IsMmdvmClientProtocol(protocol))
	{
		auto &protocols = g_Reflector.GetProtocols();
		protocols.Lock();
		std::string err;
		auto mmdvm = FindMmdvmClient(protocols, protocol, cmd, tg, &err);
		if (!mmdvm)
		{
			protocols.Unlock();
			return {{"status", "error"}, {"message", err.empty() ? std::string("MMDVMClient connection not active") : err}};
		}
		// Get timeslot before removing (needed for BM API)
		const uint8_t ts = mmdvm->GetTGMap().TimeslotOf(tg, 2);
		bool ok = mmdvm->GetTGMap().RemoveDynamic(tg);
		protocols.Unlock();

		if (!ok)
			return {{"status", "error"}, {"message", "failed to remove TG (not found or static)"}};

		// BM API / reconnect outside lock (HTTP I/O)
		if (mmdvm->GetBmApi().IsConfigured())
			mmdvm->GetBmApi().RemoveStaticTG(tg, ts);
		mmdvm->RequestReconnect();

		return {{"status", "ok"}, {"message", mmdvm->GetName() + " TG" + std::to_string(tg) + " removed"}};
	}
	else if (protocol == "svxreflector")
	{
		auto &protocols = g_Reflector.GetProtocols();
		protocols.Lock();
		auto *proto = protocols.FindByType(EProtocol::svxreflector);
		if (!proto)
		{
			protocols.Unlock();
			return {{"status", "error"}, {"message", "SvxReflector protocol not active"}};
		}
		auto *svx = static_cast<CSvxReflectorProtocol *>(proto);
		bool ok = svx->RemoveDynamicTG(tg);
		protocols.Unlock();

		if (!ok)
			return {{"status", "error"}, {"message", "failed to remove TG (not found or static)"}};

		return {{"status", "ok"}, {"message", "SVX TG" + std::to_string(tg) + " removed"}};
	}
	else if (protocol == "svx")
	{
		auto &protocols = g_Reflector.GetProtocols();
		protocols.Lock();
		auto *proto = protocols.FindByType(EProtocol::svx);
		if (!proto)
		{
			protocols.Unlock();
			return {{"status", "error"}, {"message", "SVXServer protocol not active"}};
		}
		auto *svxs = static_cast<CSvxProtocol *>(proto);
		bool ok = svxs->RemoveDynamicTG(tg);
		protocols.Unlock();

		if (!ok)
			return {{"status", "error"}, {"message", "failed to remove TG (not found or static)"}};

		return {{"status", "ok"}, {"message", "SVXServer TG" + std::to_string(tg) + " removed"}};
	}

	return {{"status", "error"}, {"message", "unknown protocol: " + protocol}};
}

nlohmann::json CAdminSocket::CmdTGList(const nlohmann::json &cmd)
{
	std::string protocol = "all";
	if (cmd.contains("protocol"))
		protocol = cmd["protocol"];

	nlohmann::json result;
	result["status"] = "ok";
	result["mappings"] = nlohmann::json::array();

	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();

	if (protocol == "all" || IsMmdvmClientProtocol(protocol))
	{
		// every connection, or the one asked for; "protocol" stays "mmdvmclient"
		// for older dashboards, "client" says which
		for (const auto &mmdvm : protocols.MmdvmClients())
		{
			if ((protocol.size() == 12 || (protocol != "all" && cmd.contains("client"))) && mmdvm != FindMmdvmClient(protocols, protocol, cmd))
				continue;
			auto mappings = mmdvm->GetTGMap().GetAllMappings();
			for (const auto &m : mappings)
			{
				result["mappings"].push_back({
					{"protocol", "mmdvmclient"},
					{"client", mmdvm->GetInstance()},
					{"client_name", mmdvm->GetName()},
					{"network", mmdvm->GetNetwork()},
					{"tg", m.tg},
					{"module", std::string(1, m.module)},
					{"ts", m.timeslot},
					{"static", m.is_static},
					{"primary", m.is_primary},
					{"remaining", m.remainingSeconds}
				});
			}
		}
	}

	// OpenBridge: its TGs come from urfd.ini only (SIGHUP reloads them)
	if (protocol == "all" || protocol == "openbridge")
	{
		if (auto *proto = protocols.FindByType(EProtocol::openbridge))
		{
			auto *obp = static_cast<COpenBridgeProtocol *>(proto);
			for (const auto &m : obp->GetTGMap().GetAllMappings())
				result["mappings"].push_back({
					{"protocol", "openbridge"},
					{"client_name", obp->GetName()},
					{"network", obp->GetNetwork()},
					{"tg", m.tg},
					{"module", std::string(1, m.module)},
					{"static", true},
					{"primary", m.is_primary},
					{"remaining", 0}
				});
		}
	}

	if (protocol == "all" || protocol == "svxreflector")
	{
		auto *proto = protocols.FindByType(EProtocol::svxreflector);
		if (proto)
		{
			auto *svx = static_cast<CSvxReflectorProtocol *>(proto);
			auto mappings = svx->GetTGMappings();
			for (const auto &m : mappings)
			{
				result["mappings"].push_back({
					{"protocol", "svxreflector"},
					{"tg", m.tg},
					{"module", std::string(1, m.module)},
					{"static", m.is_static},
					{"primary", m.is_primary},
					{"remaining", m.remainingSeconds}
				});
			}
		}
	}

	for (size_t i = 0; i < g_Plugins.Size(); i++)
	{
		auto &plugin = g_Plugins.Get(i);
		if (protocol != "all" && protocol != Lower(plugin.GetName()))
			continue;
		if (auto *proto = protocols.FindByType(g_Plugins.GetId(i)))
			plugin.AdminMappings(proto, result["mappings"]);
	}

	if (protocol == "all" || protocol == "svx")
	{
		auto *proto = protocols.FindByType(EProtocol::svx);
		if (proto)
		{
			auto *svxs = static_cast<CSvxProtocol *>(proto);
			auto mappings = svxs->GetTGMappings();
			for (const auto &m : mappings)
			{
				result["mappings"].push_back({
					{"protocol", "svx"},
					{"tg", m.tg},
					{"module", std::string(1, m.module)},
					{"static", m.is_static},
					{"primary", m.is_primary},
					{"remaining", m.remainingSeconds}
				});
			}
		}
	}

	protocols.Unlock();
	return result;
}

////////////////////////////////////////////////////////////////////////////////////////
// SVX Server User Management

// a user's callsign and password go into a line of urfd.ini: no line breaks or the like
static bool HasControlChar(const std::string &s)
{
	for (unsigned char c : s)
		if (c < 0x20 || c == 0x7f)
			return true;
	return false;
}

// a user added or removed; one urfd.ini did not take (read-only, changed meanwhile) holds
// in urfd until a restart only: said as an error, so it is seen
static nlohmann::json UserReply(const std::string &who, bool added, bool saved)
{
	if (saved)
		return {{"status", "ok"}, {"message", who + (added ? " added" : " removed")}};
	return {{"status", "error"}, {"message", who + (added ? " added, but urfd.ini could not be changed (see the log): it is gone after a restart"
		: " removed, but urfd.ini could not be changed (see the log): it is back after a restart")}};
}

nlohmann::json CAdminSocket::CmdSvxsUserAdd(const nlohmann::json &cmd)
{
	if (!cmd.contains("callsign") || !cmd.contains("password"))
		return {{"status", "error"}, {"message", "missing required fields: callsign, password"}};

	std::string callsign = cmd["callsign"];
	std::string password = cmd["password"];
	if (HasControlChar(callsign) || HasControlChar(password))
		return {{"status", "error"}, {"message", "no control characters in callsign and password"}};

	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(EProtocol::svx);
	if (!proto)
	{
		protocols.Unlock();
		return {{"status", "error"}, {"message", "SVXServer protocol not active"}};
	}
	auto *svxs = static_cast<CSvxProtocol *>(proto);
	protocols.Unlock();
	bool saved = true;
	if (!svxs->AddUser(callsign, password, &saved))
		return {{"status", "error"}, {"message", "failed to add user (credential database)"}};

	return UserReply("user " + callsign, true, saved);
}

nlohmann::json CAdminSocket::CmdSvxsUserRemove(const nlohmann::json &cmd)
{
	if (!cmd.contains("callsign"))
		return {{"status", "error"}, {"message", "missing required field: callsign"}};

	std::string callsign = cmd["callsign"];

	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(EProtocol::svx);
	if (!proto)
	{
		protocols.Unlock();
		return {{"status", "error"}, {"message", "SVXServer protocol not active"}};
	}
	auto *svxs = static_cast<CSvxProtocol *>(proto);
	protocols.Unlock();
	bool saved = true;
	const int r = svxs->RemoveUser(callsign, &saved);

	if (r < 0)
		return {{"status", "error"}, {"message", "credential database unavailable, the user may still be there"}};
	if (0 == r)
		return {{"status", "error"}, {"message", "user not found"}};
	return UserReply("user " + callsign, false, saved);
}

nlohmann::json CAdminSocket::CmdSvxsUserList(void)
{
	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(EProtocol::svx);
	// GetUsers may ask the credential database: not with the lock every packet's routing needs
	protocols.Unlock();
	nlohmann::json result;
	result["status"] = "ok";
	result["users"] = nlohmann::json::array();
	if (proto)
	{
		auto *svxs = static_cast<CSvxProtocol *>(proto);
		auto users = svxs->GetUsers();
		// the callsigns stay plain strings, older dashboards read them so
		result["sources"] = nlohmann::json::object();
		for (const auto &u : users)
		{
			result["users"].push_back(u.first);
			result["sources"][u.first] = u.second;
		}
	}
	return result;
}

////////////////////////////////////////////////////////////////////////////////////////
// Status

nlohmann::json CAdminSocket::CmdStatus(void)
{
	nlohmann::json status;
	status["status"] = "ok";
	status["reflector"] = g_Configure.GetString(g_Keys.names.callsign);
	status["version"] = g_Version.GetVersion();
	status["modules"] = g_Reflector.GetModules();
	status["tc_modules"] = g_Reflector.GetTranscodedModules();	// transcoded now
	status["tc_auto"] = g_Configure.GetBoolean(g_Keys.tc.automatic);

	// Report which protocols are active and their block lists
	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();

	status["mmdvm_active"] = (!protocols.MmdvmClients().empty());
	status["mmdvm_clients"] = nlohmann::json::array();
	for (const auto &c : protocols.MmdvmClients())
		status["mmdvm_clients"].push_back({{"client", c->GetInstance()}, {"name", c->GetName()}, {"network", c->GetNetwork()},
			{"dmrid", c->GetDmrId()}, {"master", c->GetMasterAddress()}, {"connected", c->IsConnected()}, {"paused", c->IsBridgePaused()}, {"disabled", c->IsAdminDisabled()}});
	status["mmdvm_server_active"] = (protocols.FindByType(EProtocol::dmrmmdvm) != nullptr);
	status["svx_active"] = (protocols.FindByType(EProtocol::svxreflector) != nullptr);
	status["svxs_active"] = (protocols.FindByType(EProtocol::svx) != nullptr);
	if (auto *proto = protocols.FindByType(EProtocol::openbridge))
	{
		auto *obp = static_cast<COpenBridgeProtocol *>(proto);
		status["openbridge"] = obp->Status();
	}
	// the plugins: name, whether they run, and what they add themselves (after the lock)
	std::vector<CProtocol *> pluginProtos;
	status["plugins"] = nlohmann::json::array();
	for (size_t i = 0; i < g_Plugins.Size(); i++)
	{
		auto *proto = protocols.FindByType(g_Plugins.GetId(i));
		pluginProtos.push_back(proto);
		status["plugins"].push_back({{"name", g_Plugins.Get(i).GetName()}, {"description", g_Plugins.Get(i).GetDescription()}, {"active", proto != nullptr}, {"ui", g_Plugins.Get(i).AdminUi()}});
	}
	status["dcsclient_active"] = (protocols.FindByType(EProtocol::dcsclient) != nullptr);
	status["dextraclient_active"] = (protocols.FindByType(EProtocol::dextraclient) != nullptr);
	status["dplusclient_active"] = (protocols.FindByType(EProtocol::dplusclient) != nullptr);
	status["ysfclient_active"] = (protocols.FindByType(EProtocol::ysfclient) != nullptr);

	// List all active protocol names. With several MMDVMClient connections each
	// one is listed by its name (MMDVMClient.50, or MMDVMClient1, MMDVMClient2 ...),
	// and MMDVMClient once for all of them: the names block and unblock take
	const bool severalMmdvm = protocols.MmdvmClients().size() > 1;
	auto connName = [](unsigned n) -> std::string {
		const std::string name = MmdvmClientName(n);
		return (name == "MMDVMClient") ? std::string("MMDVMClient1") : name;
	};
	auto protoName = [&](const CProtocol &p) -> std::string {
		if (severalMmdvm && p.GetMmdvmConnection())
			return connName(p.GetMmdvmConnection());
		const auto nameIt = ProtoToName().find(p.GetProtocolType());
		return (nameIt != ProtoToName().end()) ? nameIt->second : std::string();
	};
	nlohmann::json activeProtos = nlohmann::json::array();
	if (severalMmdvm)
		activeProtos.push_back("MMDVMClient");
	for (auto it = protocols.begin(); it != protocols.end(); ++it)
	{
		const std::string name = protoName(**it);
		if (!name.empty())
			activeProtos.push_back(name);
	}
	status["active_protocols"] = activeProtos;

	// Collect block rules
	nlohmann::json blocks = nlohmann::json::array();

	for (auto it = protocols.begin(); it != protocols.end(); ++it)
	{
		auto dstType = (*it)->GetProtocolType();
		const std::string dstName = protoName(**it);
		if (dstName.empty()) continue;

		for (const auto &[proto, name] : ProtoToName())
		{
			// skip self-blocks, the client protocols block their own type; between
			// MMDVMClient connections the type means all the others
			if (proto == dstType && !(*it)->GetMmdvmConnection()) continue;
			if ((*it)->IsSourceBlocked(proto))
				blocks.push_back({{"from", name}, {"to", dstName}});
		}
		for (unsigned n : (*it)->GetBlockedMmdvm())
			blocks.push_back({{"from", connName(n)}, {"to", dstName}});
	}
	status["blocks"] = blocks;

	protocols.Unlock();

	// Peer counts (no protocols lock needed, uses separate clients lock)
	{
		int mmdvmPeerCount = 0;
		int svxsPeerCount = 0;
		auto *clients = g_Reflector.GetClients();
		for (auto it = clients->begin(); it != clients->end(); ++it)
		{
			auto proto = (*it)->GetProtocol();
			if (proto == EProtocol::dmrmmdvm)
				mmdvmPeerCount++;
			else if (proto == EProtocol::svx)
				svxsPeerCount++;
		}
		g_Reflector.ReleaseClients();
		status["mmdvm_peer_count"] = mmdvmPeerCount;
		status["svxs_peer_count"] = svxsPeerCount;
	}
	for (size_t i = 0; i < g_Plugins.Size(); i++)
		g_Plugins.Get(i).AdminStatus(pluginProtos[i], status);

	return status;
}

nlohmann::json CAdminSocket::CmdReconnect(const nlohmann::json &cmd)
{
	if (!cmd.contains("protocol"))
		return {{"status", "error"}, {"message", "missing protocol field"}};

	std::string protocol = cmd["protocol"];

	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();

	if (IsMmdvmClientProtocol(protocol))
	{
		// one connection when named, else all of them
		if (protocol.size() == 12 || cmd.contains("client"))
		{
			if (auto c = FindMmdvmClient(protocols, protocol, cmd))
			{
				c->RequestReconnect();
				protocols.Unlock();
				return {{"status", "ok"}, {"message", c->GetName() + " reconnect requested"}};
			}
		}
		else if (!protocols.MmdvmClients().empty())
		{
			for (const auto &c : protocols.MmdvmClients())
				c->RequestReconnect();
			protocols.Unlock();
			return {{"status", "ok"}, {"message", "MMDVMClient reconnect requested"}};
		}
	}
	else if (protocol == "svxreflector")
	{
		auto *proto = protocols.FindByType(EProtocol::svxreflector);
		if (proto)
		{
			static_cast<CSvxReflectorProtocol *>(proto)->RequestReconnect();
			protocols.Unlock();
			return {{"status", "ok"}, {"message", "SVX reconnect requested"}};
		}
	}
	else if (protocol == "dcsclient")
	{
		auto *proto = protocols.FindByType(EProtocol::dcsclient);
		if (proto)
		{
			static_cast<CDcsClientProtocol *>(proto)->RequestReconnect();
			protocols.Unlock();
			return {{"status", "ok"}, {"message", "DCSClient reconnect requested"}};
		}
	}
	else if (protocol == "dextraclient")
	{
		auto *proto = protocols.FindByType(EProtocol::dextraclient);
		if (proto)
		{
			static_cast<CDExtraClientProtocol *>(proto)->RequestReconnect();
			protocols.Unlock();
			return {{"status", "ok"}, {"message", "DExtraClient reconnect requested"}};
		}
	}
	else if (protocol == "dplusclient")
	{
		auto *proto = protocols.FindByType(EProtocol::dplusclient);
		if (proto)
		{
			static_cast<CDPlusClientProtocol *>(proto)->RequestReconnect();
			protocols.Unlock();
			return {{"status", "ok"}, {"message", "DPlusClient reconnect requested"}};
		}
	}
	else if (protocol == "ysfclient")
	{
		auto *proto = protocols.FindByType(EProtocol::ysfclient);
		if (proto)
		{
			static_cast<CYsfClientProtocol *>(proto)->RequestReconnect();
			protocols.Unlock();
			return {{"status", "ok"}, {"message", "YSFClient reconnect requested"}};
		}
	}

	protocols.Unlock();
	return {{"status", "error"}, {"message", "protocol not found: " + protocol}};
}

nlohmann::json CAdminSocket::CmdTCStats(void)
{
	nlohmann::json result;
	result["status"] = "ok";
	result["modules"] = nlohmann::json::array();

	// with Modules = auto every module may be transcoded: list those tcd is connected for
	const std::string tcModules = g_Configure.GetBoolean(g_Keys.tc.automatic) ? g_Reflector.GetTranscodedModules() : g_Configure.GetString(g_Keys.tc.modules);

	for (char mod : tcModules)
	{
		nlohmann::json modInfo;
		modInfo["module"] = std::string(1, mod);
		modInfo["connected"] = g_TCServer.IsModuleConnected(mod);

		auto stream = g_Reflector.GetStream(mod);
		if (stream)
		{
			modInfo["streaming"] = stream->IsOpen();
			if (stream->IsOpen())
			{
				modInfo["stream_id"] = stream->GetStreamId();
				modInfo["user"] = stream->GetUserCallsign().GetCS();
			}

			CCodecStream *cs = stream->GetCodecStream();
			if (cs)
			{
				const auto st = cs->GetStats();
				modInfo["codec_in"] = (int)st.codec_in;
				modInfo["total_packets"] = st.total_packets;
				modInfo["mismatch_count"] = st.mismatch_count;
				modInfo["rt_count"] = st.rt_count;
				if (st.rt_count > 0 && st.rt_min >= 0)
				{
					modInfo["rt_min_ms"] = (int)(st.rt_min * 1000.0);
					modInfo["rt_avg_ms"] = (int)(st.rt_avg * 1000.0);
					modInfo["rt_max_ms"] = (int)(st.rt_max * 1000.0);
				}
			}
		}
		else
		{
			modInfo["streaming"] = false;
		}

		result["modules"].push_back(modInfo);
	}

	return result;
}

nlohmann::json CAdminSocket::CmdLog(const nlohmann::json &cmd)
{
	int count = 50;
	if (cmd.contains("lines"))
		count = cmd["lines"];
	if (count < 1) count = 1;
	if (count > LOG_BUFFER_SIZE) count = LOG_BUFFER_SIZE;
	// since: the seq of an earlier answer, only the lines after it
	uint64_t since = 0, seq = 0;
	if (cmd.contains("since") && cmd["since"].is_number_unsigned())
		since = cmd["since"].get<uint64_t>();

	auto lines = g_LogBuffer.GetLines(count, since, seq);

	nlohmann::json result;
	result["status"] = "ok";
	result["seq"] = seq;
	result["start"] = int64_t(g_LogBuffer.GetStart());
	result["lines"] = nlohmann::json::array();
	for (const auto &line : lines)
		result["lines"].push_back(line);

	return result;
}

////////////////////////////////////////////////////////////////////////////////////////
// Kerchunk — send a brief DMR transmission to keep a TG alive on BrandMeister

nlohmann::json CAdminSocket::CmdKerchunk(const nlohmann::json &cmd)
{

    // Serialize administrative TG operations with lifecycle changes.
    std::lock_guard<std::mutex> configLock(BMConfigMutex());

	if (!cmd.contains("tg"))
		return {{"status", "error"}, {"message", "missing 'tg' field"}};

	uint32_t tg = cmd["tg"];

	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	std::string err;
	auto mmdvm = FindMmdvmClient(protocols, cmd.contains("protocol") && cmd["protocol"].is_string() ? cmd["protocol"].get<std::string>() : std::string(), cmd, tg, &err);
	if (!mmdvm)
	{
		protocols.Unlock();
		return {{"status", "error"}, {"message", err.empty() ? std::string("MMDVMClient connection not active") : err}};
	}

	// Verify TG is actually mapped
	char module = mmdvm->GetTGMap().TGToModule(tg);
	if (module == ' ')
	{
		protocols.Unlock();
		return {{"status", "error"}, {"message", "TG not mapped"}};
	}

	mmdvm->RequestKerchunk(tg);
	protocols.Unlock();

	// Also refresh local timer
	mmdvm->GetTGMap().RefreshActivity(tg);

	std::cout << "Admin: kerchunk requested for TG" << tg << std::endl;
	return {{"status", "ok"}, {"tg", tg}, {"module", std::string(1, module)}};
}

////////////////////////////////////////////////////////////////////////////////////////
// Block commands — runtime protocol blocking (not persisted to config)

// one side of a block: a protocol type, or one MMDVMClient connection
struct SBlockEnd
{
	EProtocol type = EProtocol::none;
	unsigned connection = 0;	// 1 to 9 for "MMDVMClient1" ... "MMDVMClient9" or a connection's name
	bool Matches(const CProtocol &p) const
	{
		return p.GetProtocolType() == type && (connection == 0 || p.GetMmdvmConnection() == connection);
	}
};

static bool ParseBlockEnd(const std::string &name, SBlockEnd &e)
{
	if (const unsigned n = MmdvmClientConnection(name))
	{
		e.type = EProtocol::mmdvmclient;
		e.connection = n;
		return true;
	}
	const auto it = s_NameToProto.find(name);
	if (it == s_NameToProto.end())
		return false;
	e.type = it->second;
	return true;
}

nlohmann::json CAdminSocket::CmdBlock(const nlohmann::json &cmd)
{
	if (!cmd.contains("a") || !cmd.contains("b") || !cmd["a"].is_string() || !cmd["b"].is_string())
		return {{"status", "error"}, {"message", "missing 'a' and 'b' fields"}};

	const std::string aName = cmd["a"];
	const std::string bName = cmd["b"];
	SBlockEnd a, b;
	if (!ParseBlockEnd(aName, a))
		return {{"status", "error"}, {"message", "unknown protocol: " + aName}};
	if (!ParseBlockEnd(bName, b))
		return {{"status", "error"}, {"message", "unknown protocol: " + bName}};

	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();

    if ((a.connection && !protocols.FindMmdvmClient(a.connection)) ||
        (b.connection && !protocols.FindMmdvmClient(b.connection)))
    {
        protocols.Unlock();
        return {{"status", "error"},
                {"message", "MMDVMClient connection is not active"}};
    }


	// Bidirectional: B as a source on every A, and A as a source on every B; an
	// MMDVMClient connection named alone (MMDVMClient2) is one connection, not the type
	auto apply = [](CProtocol &p, const SBlockEnd &other) {
		if (other.connection)
			p.SetMmdvmConnectionBlocked(other.connection);
		else
			p.SetSourceBlocked(other.type);
	};
	for (auto it = protocols.begin(); it != protocols.end(); ++it)
	{
		if (a.Matches(**it))
			apply(**it, b);
		if (b.Matches(**it))
			apply(**it, a);
	}

	protocols.Unlock();
	std::cout << "Admin: blocked " << aName << " <-> " << bName << std::endl;
	return {{"status", "ok"}, {"message", aName + " <-> " + bName + " blocked"}};
}

nlohmann::json CAdminSocket::CmdUnblock(const nlohmann::json &cmd)
{
	if (!cmd.contains("a") || !cmd.contains("b") || !cmd["a"].is_string() || !cmd["b"].is_string())
		return {{"status", "error"}, {"message", "missing 'a' and 'b' fields"}};

	const std::string aName = cmd["a"];
	const std::string bName = cmd["b"];
	SBlockEnd a, b;
	if (!ParseBlockEnd(aName, a))
		return {{"status", "error"}, {"message", "unknown protocol: " + aName}};
	if (!ParseBlockEnd(bName, b))
		return {{"status", "error"}, {"message", "unknown protocol: " + bName}};

	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();

    if ((a.connection && !protocols.FindMmdvmClient(a.connection)) ||
        (b.connection && !protocols.FindMmdvmClient(b.connection)))
    {
        protocols.Unlock();
        return {{"status", "error"},
                {"message", "MMDVMClient connection is not active"}};
    }


	// Bidirectional: B as a source on every A, and A as a source on every B; an
	// MMDVMClient connection named alone (MMDVMClient2) is one connection, not the type
	auto apply = [](CProtocol &p, const SBlockEnd &other) {
		if (other.connection)
			p.ClearMmdvmConnectionBlocked(other.connection);
		else
			p.ClearSourceBlocked(other.type);
	};
	for (auto it = protocols.begin(); it != protocols.end(); ++it)
	{
		if (a.Matches(**it))
			apply(**it, b);
		if (b.Matches(**it))
			apply(**it, a);
	}

	protocols.Unlock();
	std::cout << "Admin: unblocked " << aName << " <-> " << bName << std::endl;
	return {{"status", "ok"}, {"message", aName + " <-> " + bName + " unblocked"}};
}

nlohmann::json CAdminSocket::CmdBlockReset(void)
{
	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();

	for (auto it = protocols.begin(); it != protocols.end(); ++it)
		(*it)->ResetBlocksToDefault();

	protocols.Unlock();
	std::cout << "Admin: blocks reset to config defaults" << std::endl;
	return {{"status", "ok"}, {"message", "all blocks reset to config defaults"}};
}

////////////////////////////////////////////////////////////////////////////////////////
// white- and blacklist: the files of [Files], changed in place and loaded at once

nlohmann::json CAdminSocket::CmdAccessList(const nlohmann::json &cmd, bool white, const std::string &op)
{
	auto &set = white ? g_GateKeeper.GetWhiteSet() : g_GateKeeper.GetBlackSet();
	const std::string name(white ? "whitelist" : "blacklist");

	if (op == "list")
	{
		nlohmann::json entries = nlohmann::json::array();
		for (const auto &e : set.GetEntries())
			entries.push_back({{"callsign", e.first}, {"note", e.second}});
		// what the gatekeeper does with it: a whitelist that lets everybody in, or that cannot be read
		return {{"status", "ok"}, {"file", set.GetFilename()}, {"entries", entries},
			{"admits_all", white && set.AdmitsAll()}, {"unreadable", set.IsUnreadable()}};
	}

	if (!cmd.contains("callsign") || !cmd["callsign"].is_string())
		return {{"status", "error"}, {"message", "missing required field: callsign"}};

	std::string cs = cmd["callsign"].get<std::string>();
	CListFile::TrimUpper(cs);
	// remove takes any entry the file has (one written by hand may look different), as one token
	bool token = !cs.empty();
	for (unsigned char c : cs)
		token = token && c > 0x20 && c != 0x7f && c != ',';
	if (!token)
		return {{"status", "error"}, {"message", "not a callsign"}};

	std::string err;
	bool wasOpen = false, isOpen = false;	// a whitelist that lets everybody in, before and after
	if (op == "add")
	{
		// a base callsign as the gatekeeper compares it (letters and digits, at most 7: CCallsign
		// keeps the 8th for the module), a * only at the end; * alone would match everybody,
		// that one is left to an edit of the file
		bool valid = cs.size() >= 2 && cs.size() <= 8;
		for (size_t i = 0; valid && i < cs.size(); i++)
			valid = std::isalnum(static_cast<unsigned char>(cs[i])) || (cs[i] == '*' && i + 1 == cs.size());
		if (!valid || (cs.back() != '*' && cs.size() > 7))
			return {{"status", "error"}, {"message", "not a callsign: letters and digits, up to 7, a * only at the end after at least one"}};
		// and as the gatekeeper sees it: the callsign, or the part before the *, is a base a
		// station can have (CCallsign cuts a suffix of more than 3 letters after the last digit)
		const std::string part(cs.back() == '*' ? cs.substr(0, cs.size() - 1) : cs);
		CCallsign base;
		base.SetCallsign(part, false);
		if (base.GetBase() != part)
			return {{"status", "error"}, {"message", part + " is no base callsign as the gatekeeper compares them (that would be " + base.GetBase() + "), so " + cs + " would never match"}};

		// the note stays on its line: no control characters, at most 80 characters,
		// cut between two UTF-8 sequences (a cut one would be no UTF-8)
		std::string note;
		if (cmd.contains("note") && cmd["note"].is_string())
		{
			for (unsigned char c : cmd["note"].get<std::string>())
				if (c >= 0x20 && c != 0x7f)
					note += c;
			note = CutUtf8(note, 80);
		}
		note.erase(0, note.find_first_not_of(" ,\t"));	// as the file is read back
		note.erase(note.find_last_not_of(' ') + 1);

		err = set.Add(cs, note, &wasOpen, &isOpen);
		if (err.empty())
		{
			std::cout << "Admin: " << cs << " added to the " << name << std::endl;
			std::string msg = cs + " added to the " + name;
			if (white && wasOpen && !isOpen)
				msg += ", only listed callsigns may link and transmit now";
			return {{"status", "ok"}, {"message", msg}};
		}
	}
	else if (op == "remove")
	{
		err = set.Remove(cs, &wasOpen, &isOpen);
		if (err.empty())
		{
			std::cout << "Admin: " << cs << " removed from the " << name << std::endl;
			std::string msg = cs + " removed from the " + name;
			if (white && !wasOpen && isOpen)
				msg += ", everybody may link and transmit again";
			return {{"status", "ok"}, {"message", msg}};
		}
	}
	else
		return {{"status", "error"}, {"message", "unknown command"}};

	return {{"status", "error"}, {"message", name + ": " + err}};
}

////////////////////////////////////////////////////////////////////////////////////////
// DCSClient mapping management

nlohmann::json CAdminSocket::CmdDcsMapAdd(const nlohmann::json &cmd)
{
	if (!cmd.contains("host") || !cmd.contains("port") || !cmd.contains("remote_module") || !cmd.contains("local_module"))
		return {{"status", "error"}, {"message", "missing required fields: host, port, remote_module, local_module"}};

	std::string host = cmd["host"];
	uint16_t port = cmd["port"];
	std::string remoteMod = cmd["remote_module"];
	std::string localMod = cmd["local_module"];

	if (remoteMod.empty() || localMod.empty() || remoteMod[0] < 'A' || remoteMod[0] > 'Z' || localMod[0] < 'A' || localMod[0] > 'Z')
		return {{"status", "error"}, {"message", "modules must be A-Z"}};

	if (!g_Reflector.IsValidModule(localMod[0]))
		return {{"status", "error"}, {"message", std::string("module ") + localMod[0] + " is not configured"}};

	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(EProtocol::dcsclient);
	if (!proto)
	{
		protocols.Unlock();
		return {{"status", "error"}, {"message", "DCSClient protocol not active"}};
	}

	auto *dcs = static_cast<CDcsClientProtocol *>(proto);
	bool ok = dcs->AddMapping(host, port, remoteMod[0], localMod[0]);
	protocols.Unlock();

	if (!ok)
		return {{"status", "error"}, {"message", "failed to add mapping (local module already mapped)"}};

	return {{"status", "ok"}, {"message", "DCSClient mapping " + host + ":" + std::to_string(port) + " " + remoteMod[0] + " -> " + localMod[0] + " added"}};
}

nlohmann::json CAdminSocket::CmdDcsMapRemove(const nlohmann::json &cmd)
{
	if (!cmd.contains("local_module"))
		return {{"status", "error"}, {"message", "missing required field: local_module"}};

	std::string localMod = cmd["local_module"];
	if (localMod.empty() || localMod[0] < 'A' || localMod[0] > 'Z')
		return {{"status", "error"}, {"message", "module must be A-Z"}};

	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(EProtocol::dcsclient);
	if (!proto)
	{
		protocols.Unlock();
		return {{"status", "error"}, {"message", "DCSClient protocol not active"}};
	}

	auto *dcs = static_cast<CDcsClientProtocol *>(proto);
	protocols.Unlock();
	bool ok = dcs->RemoveMapping(localMod[0]);

	if (!ok)
		return {{"status", "error"}, {"message", "mapping not found for module " + localMod}};

	return {{"status", "ok"}, {"message", "DCSClient mapping for module " + localMod + " removed"}};
}

nlohmann::json CAdminSocket::CmdDcsMapList(void)
{
	nlohmann::json result;
	result["status"] = "ok";
	result["mappings"] = nlohmann::json::array();

	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(EProtocol::dcsclient);
	if (proto)
	{
		auto *dcs = static_cast<CDcsClientProtocol *>(proto);
		auto mappings = dcs->GetMappings();
		for (const auto &m : mappings)
		{
			result["mappings"].push_back({
				{"host", m.host},
				{"port", m.port},
				{"remote_module", std::string(1, m.remoteModule)},
				{"local_module", std::string(1, m.localModule)},
				{"connected", m.connected}
			});
		}
	}
	protocols.Unlock();

	return result;
}

////////////////////////////////////////////////////////////////////////////////////////
// DExtraClient mapping management

nlohmann::json CAdminSocket::CmdDExtraMapAdd(const nlohmann::json &cmd)
{
	if (!cmd.contains("host") || !cmd.contains("port") || !cmd.contains("remote_module") || !cmd.contains("local_module"))
		return {{"status", "error"}, {"message", "missing required fields: host, port, remote_module, local_module"}};

	std::string host = cmd["host"];
	uint16_t port = cmd["port"];
	std::string remoteMod = cmd["remote_module"];
	std::string localMod = cmd["local_module"];

	if (remoteMod.empty() || localMod.empty() || remoteMod[0] < 'A' || remoteMod[0] > 'Z' || localMod[0] < 'A' || localMod[0] > 'Z')
		return {{"status", "error"}, {"message", "modules must be A-Z"}};

	if (!g_Reflector.IsValidModule(localMod[0]))
		return {{"status", "error"}, {"message", std::string("module ") + localMod[0] + " is not configured"}};

	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(EProtocol::dextraclient);
	if (!proto)
	{
		protocols.Unlock();
		return {{"status", "error"}, {"message", "DExtraClient protocol not active"}};
	}

	auto *dextra = static_cast<CDExtraClientProtocol *>(proto);
	bool ok = dextra->AddMapping(host, port, remoteMod[0], localMod[0]);
	protocols.Unlock();

	if (!ok)
		return {{"status", "error"}, {"message", "failed to add mapping (local module already mapped)"}};

	return {{"status", "ok"}, {"message", "DExtraClient mapping " + host + ":" + std::to_string(port) + " " + remoteMod[0] + " -> " + localMod[0] + " added"}};
}

nlohmann::json CAdminSocket::CmdDExtraMapRemove(const nlohmann::json &cmd)
{
	if (!cmd.contains("local_module"))
		return {{"status", "error"}, {"message", "missing required field: local_module"}};

	std::string localMod = cmd["local_module"];
	if (localMod.empty() || localMod[0] < 'A' || localMod[0] > 'Z')
		return {{"status", "error"}, {"message", "module must be A-Z"}};

	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(EProtocol::dextraclient);
	if (!proto)
	{
		protocols.Unlock();
		return {{"status", "error"}, {"message", "DExtraClient protocol not active"}};
	}

	auto *dextra = static_cast<CDExtraClientProtocol *>(proto);
	protocols.Unlock();
	bool ok = dextra->RemoveMapping(localMod[0]);

	if (!ok)
		return {{"status", "error"}, {"message", "mapping not found for module " + localMod}};

	return {{"status", "ok"}, {"message", "DExtraClient mapping for module " + localMod + " removed"}};
}

nlohmann::json CAdminSocket::CmdDExtraMapList(void)
{
	nlohmann::json result;
	result["status"] = "ok";
	result["mappings"] = nlohmann::json::array();

	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(EProtocol::dextraclient);
	if (proto)
	{
		auto *dextra = static_cast<CDExtraClientProtocol *>(proto);
		auto mappings = dextra->GetMappings();
		for (const auto &m : mappings)
		{
			result["mappings"].push_back({
				{"host", m.host},
				{"port", m.port},
				{"remote_module", std::string(1, m.remoteModule)},
				{"local_module", std::string(1, m.localModule)},
				{"connected", m.connected}
			});
		}
	}
	protocols.Unlock();

	return result;
}

////////////////////////////////////////////////////////////////////////////////////////
// DPlusClient mapping management

nlohmann::json CAdminSocket::CmdDPlusMapAdd(const nlohmann::json &cmd)
{
	if (!cmd.contains("host") || !cmd.contains("port") || !cmd.contains("remote_module") || !cmd.contains("local_module"))
		return {{"status", "error"}, {"message", "missing required fields: host, port, remote_module, local_module"}};

	std::string host = cmd["host"];
	uint16_t port = cmd["port"];
	std::string remoteMod = cmd["remote_module"];
	std::string localMod = cmd["local_module"];

	if (remoteMod.empty() || localMod.empty() || remoteMod[0] < 'A' || remoteMod[0] > 'Z' || localMod[0] < 'A' || localMod[0] > 'Z')
		return {{"status", "error"}, {"message", "modules must be A-Z"}};

	if (!g_Reflector.IsValidModule(localMod[0]))
		return {{"status", "error"}, {"message", std::string("module ") + localMod[0] + " is not configured"}};

	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(EProtocol::dplusclient);
	if (!proto)
	{
		protocols.Unlock();
		return {{"status", "error"}, {"message", "DPlusClient protocol not active"}};
	}

	auto *dplus = static_cast<CDPlusClientProtocol *>(proto);
	bool ok = dplus->AddMapping(host, port, remoteMod[0], localMod[0]);
	protocols.Unlock();

	if (!ok)
		return {{"status", "error"}, {"message", "failed to add mapping (local module already mapped)"}};

	return {{"status", "ok"}, {"message", "DPlusClient mapping " + host + ":" + std::to_string(port) + " " + remoteMod[0] + " -> " + localMod[0] + " added"}};
}

nlohmann::json CAdminSocket::CmdDPlusMapRemove(const nlohmann::json &cmd)
{
	if (!cmd.contains("local_module"))
		return {{"status", "error"}, {"message", "missing required field: local_module"}};

	std::string localMod = cmd["local_module"];
	if (localMod.empty() || localMod[0] < 'A' || localMod[0] > 'Z')
		return {{"status", "error"}, {"message", "module must be A-Z"}};

	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(EProtocol::dplusclient);
	if (!proto)
	{
		protocols.Unlock();
		return {{"status", "error"}, {"message", "DPlusClient protocol not active"}};
	}

	auto *dplus = static_cast<CDPlusClientProtocol *>(proto);
	protocols.Unlock();
	bool ok = dplus->RemoveMapping(localMod[0]);

	if (!ok)
		return {{"status", "error"}, {"message", "mapping not found for module " + localMod}};

	return {{"status", "ok"}, {"message", "DPlusClient mapping for module " + localMod + " removed"}};
}

nlohmann::json CAdminSocket::CmdDPlusMapList(void)
{
	nlohmann::json result;
	result["status"] = "ok";
	result["mappings"] = nlohmann::json::array();

	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(EProtocol::dplusclient);
	if (proto)
	{
		auto *dplus = static_cast<CDPlusClientProtocol *>(proto);
		auto mappings = dplus->GetMappings();
		for (const auto &m : mappings)
		{
			result["mappings"].push_back({
				{"host", m.host},
				{"port", m.port},
				{"remote_module", std::string(1, m.remoteModule)},
				{"local_module", std::string(1, m.localModule)},
				{"connected", m.connected}
			});
		}
	}
	protocols.Unlock();

	return result;
}

////////////////////////////////////////////////////////////////////////////////////////
// YSFClient mapping management

nlohmann::json CAdminSocket::CmdYsfMapAdd(const nlohmann::json &cmd)
{
	if (!cmd.contains("host") || !cmd.contains("port") || !cmd.contains("local_module"))
		return {{"status", "error"}, {"message", "missing required fields: host, port, local_module"}};

	std::string host = cmd["host"];
	uint16_t port = cmd["port"];
	std::string localMod = cmd["local_module"];
	uint8_t dgid = cmd.contains("dgid") ? (uint8_t)(int)cmd["dgid"] : 0;

	if (localMod.empty() || localMod[0] < 'A' || localMod[0] > 'Z')
		return {{"status", "error"}, {"message", "module must be A-Z"}};

	if (!g_Reflector.IsValidModule(localMod[0]))
		return {{"status", "error"}, {"message", std::string("module ") + localMod[0] + " is not configured"}};

	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(EProtocol::ysfclient);
	if (!proto)
	{
		protocols.Unlock();
		return {{"status", "error"}, {"message", "YSFClient protocol not active"}};
	}

	auto *ysf = static_cast<CYsfClientProtocol *>(proto);
	bool ok = ysf->AddMapping(host, port, localMod[0], dgid);
	protocols.Unlock();

	if (!ok)
		return {{"status", "error"}, {"message", "failed to add mapping (local module already mapped)"}};

	std::string msg = "YSFClient mapping " + host + ":" + std::to_string(port) + " -> " + localMod[0];
	if (dgid > 0) msg += " DG-ID " + std::to_string(dgid);
	return {{"status", "ok"}, {"message", msg + " added"}};
}

nlohmann::json CAdminSocket::CmdYsfMapRemove(const nlohmann::json &cmd)
{
	if (!cmd.contains("local_module"))
		return {{"status", "error"}, {"message", "missing required field: local_module"}};

	std::string localMod = cmd["local_module"];
	if (localMod.empty() || localMod[0] < 'A' || localMod[0] > 'Z')
		return {{"status", "error"}, {"message", "module must be A-Z"}};

	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(EProtocol::ysfclient);
	if (!proto)
	{
		protocols.Unlock();
		return {{"status", "error"}, {"message", "YSFClient protocol not active"}};
	}

	auto *ysf = static_cast<CYsfClientProtocol *>(proto);
	protocols.Unlock();
	bool ok = ysf->RemoveMapping(localMod[0]);

	if (!ok)
		return {{"status", "error"}, {"message", "mapping not found for module " + localMod}};

	return {{"status", "ok"}, {"message", "YSFClient mapping for module " + localMod + " removed"}};
}

nlohmann::json CAdminSocket::CmdYsfMapList(void)
{
	nlohmann::json result;
	result["status"] = "ok";
	result["mappings"] = nlohmann::json::array();

	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(EProtocol::ysfclient);
	if (proto)
	{
		auto *ysf = static_cast<CYsfClientProtocol *>(proto);
		auto mappings = ysf->GetMappings();
		for (const auto &m : mappings)
		{
			result["mappings"].push_back({
				{"host", m.host},
				{"port", m.port},
				{"local_module", std::string(1, m.localModule)},
				{"dgid", m.dgid},
				{"connected", m.connected}
			});
		}
	}
	protocols.Unlock();

	return result;
}

////////////////////////////////////////////////////////////////////////////////////////
// MMDVM Server User Management

nlohmann::json CAdminSocket::CmdMmdvmUserAdd(const nlohmann::json &cmd)
{
	std::string password;
	if (cmd.contains("password"))
		password = cmd["password"];
	if (HasControlChar(password) || (cmd.contains("callsign") && cmd["callsign"].is_string() && HasControlChar(cmd["callsign"].get<std::string>())))
		return {{"status", "error"}, {"message", "no control characters in callsign and password"}};

	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(EProtocol::dmrmmdvm);
	protocols.Unlock();
	if (!proto)
		return {{"status", "error"}, {"message", "MMDVM server protocol not active"}};
	auto *mmdvm = static_cast<CDmrmmdvmProtocol *>(proto);

	if (cmd.contains("callsign"))
	{
		std::string callsign = cmd["callsign"];
		bool saved = true;
		if (!mmdvm->AddUserByCallsign(callsign, password, &saved))
			return {{"status", "error"}, {"message", "failed to add user by callsign (not found in DMR ID database)"}};
		return UserReply("user " + callsign, true, saved);
	}
	else if (cmd.contains("dmrid"))
	{
		uint32_t dmrid = cmd["dmrid"];
		bool saved = true;
		if (!mmdvm->AddUser(dmrid, password, &saved))
			return {{"status", "error"}, {"message", "failed to add user (credential database)"}};
		return UserReply("user " + std::to_string(dmrid), true, saved);
	}

	return {{"status", "error"}, {"message", "missing required field: dmrid or callsign"}};
}

nlohmann::json CAdminSocket::CmdMmdvmUserRemove(const nlohmann::json &cmd)
{
	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(EProtocol::dmrmmdvm);
	protocols.Unlock();
	if (!proto)
		return {{"status", "error"}, {"message", "MMDVM server protocol not active"}};
	auto *mmdvm = static_cast<CDmrmmdvmProtocol *>(proto);

	if (cmd.contains("callsign"))
	{
		std::string callsign = cmd["callsign"];
		bool saved = true;
		const int r = mmdvm->RemoveUserByCallsign(callsign, &saved);
		if (r < 0)
			return {{"status", "error"}, {"message", "credential database unavailable, the user may still be there"}};
		if (0 == r)
			return {{"status", "error"}, {"message", "user not found"}};
		return UserReply("user " + callsign, false, saved);
	}
	else if (cmd.contains("dmrid"))
	{
		uint32_t dmrid = cmd["dmrid"];
		bool saved = true;
		const int r = mmdvm->RemoveUser(dmrid, &saved);
		if (r < 0)
			return {{"status", "error"}, {"message", "credential database unavailable, the user may still be there"}};
		if (0 == r)
			return {{"status", "error"}, {"message", "user not found"}};
		return UserReply("user " + std::to_string(dmrid), false, saved);
	}

	return {{"status", "error"}, {"message", "missing required field: dmrid or callsign"}};
}

nlohmann::json CAdminSocket::CmdMmdvmUserList(void)
{
	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(EProtocol::dmrmmdvm);
	protocols.Unlock();

	nlohmann::json result;
	result["status"] = "ok";
	result["users"] = nlohmann::json::array();
	if (proto)
	{
		auto *mmdvm = static_cast<CDmrmmdvmProtocol *>(proto);
		auto users = mmdvm->GetUsers();
		for (const auto &u : users)
			result["users"].push_back({{"dmrid", u.dmrid}, {"callsign", u.callsign}, {"source", u.source}});
	}
	return result;
}

////////////////////////////////////////////////////////////////////////////////////////
// MMDVM Server TG Management

nlohmann::json CAdminSocket::CmdMmdvmTGAdd(const nlohmann::json &cmd)
{
	if (!cmd.contains("tg") || !cmd.contains("module"))
		return {{"status", "error"}, {"message", "missing required fields: tg, module"}};

	uint32_t tg = cmd["tg"];
	std::string modStr = cmd["module"];
	if (modStr.empty() || modStr[0] < 'A' || modStr[0] > 'Z')
		return {{"status", "error"}, {"message", "module must be A-Z"}};
	char module = modStr[0];

	uint8_t timeslot = 2;
	if (cmd.contains("ts"))
		timeslot = cmd["ts"];

	int ttl = DYNAMIC_TG_TTL;
	if (cmd.contains("ttl"))
		ttl = cmd["ttl"];

	if (!g_Reflector.IsValidModule(module))
		return {{"status", "error"}, {"message", std::string("module ") + module + " is not configured"}};

	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(EProtocol::dmrmmdvm);
	protocols.Unlock();
	if (!proto)
		return {{"status", "error"}, {"message", "MMDVM server protocol not active"}};
	auto *mmdvm = static_cast<CDmrmmdvmProtocol *>(proto);
	bool ok = mmdvm->GetTGMap().AddDynamic(tg, module, timeslot, ttl);

	if (!ok)
		return {{"status", "error"}, {"message", "failed to add TG (module in use or static conflict)"}};

	return {{"status", "ok"}, {"message", "MMDVM server TG" + std::to_string(tg) + " -> Module " + module + " added"}};
}

nlohmann::json CAdminSocket::CmdMmdvmTGRemove(const nlohmann::json &cmd)
{
	if (!cmd.contains("tg"))
		return {{"status", "error"}, {"message", "missing required field: tg"}};

	uint32_t tg = cmd["tg"];

	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(EProtocol::dmrmmdvm);
	protocols.Unlock();
	if (!proto)
		return {{"status", "error"}, {"message", "MMDVM server protocol not active"}};
	auto *mmdvm = static_cast<CDmrmmdvmProtocol *>(proto);
	bool ok = mmdvm->GetTGMap().RemoveDynamic(tg);

	if (!ok)
		return {{"status", "error"}, {"message", "failed to remove TG (not found or static)"}};

	return {{"status", "ok"}, {"message", "MMDVM server TG" + std::to_string(tg) + " removed"}};
}

nlohmann::json CAdminSocket::CmdMmdvmTGList(void)
{
	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(EProtocol::dmrmmdvm);
	protocols.Unlock();

	nlohmann::json result;
	result["status"] = "ok";
	result["mappings"] = nlohmann::json::array();
	if (proto)
	{
		auto *mmdvm = static_cast<CDmrmmdvmProtocol *>(proto);
		auto mappings = mmdvm->GetTGMap().GetAllMappings();
		for (const auto &m : mappings)
		{
			result["mappings"].push_back({
				{"tg", m.tg},
				{"module", std::string(1, m.module)},
				{"ts", m.timeslot},
				{"static", m.is_static},
				{"primary", m.is_primary},
				{"remaining", m.remainingSeconds}
			});
		}
	}
	return result;
}

////////////////////////////////////////////////////////////////////////////////////////
// MMDVM Server Peer List

nlohmann::json CAdminSocket::CmdMmdvmPeerList(void)
{
	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(EProtocol::dmrmmdvm);
	protocols.Unlock();

	nlohmann::json result;
	result["status"] = "ok";
	result["peers"] = nlohmann::json::array();
	if (proto)
	{
		auto *mmdvm = static_cast<CDmrmmdvmProtocol *>(proto);
		const auto peerInfoMap = mmdvm->GetPeerInfo();

		// Iterate clients for this protocol
		auto *clients = g_Reflector.GetClients();
		for (auto it = clients->begin(); it != clients->end(); ++it)
		{
			if ((*it)->GetProtocol() != EProtocol::dmrmmdvm)
				continue;

			nlohmann::json peer;
			peer["callsign"] = (*it)->GetCallsign().GetCS();
			peer["ip"] = std::string((*it)->GetIp().GetAddress());
			peer["module"] = std::string(1, (*it)->GetReflectorModule());
			// every module of each timeslot, the static ones of its options first
			if (const auto *dmr = dynamic_cast<const CDmrmmdvmClient *>((*it).get()))
			{
				if (!dmr->GetSlotModules(1).empty())
					peer["ts1"] = dmr->GetSlotModules(1);
				if (!dmr->GetSlotModules(2).empty())
					peer["ts2"] = dmr->GetSlotModules(2);
				AddDynamicSlots(peer, *dmr);
			}
			peer["connected_since"] = (int64_t)(*it)->GetConnectTime();

			// Look up peer info by IP
			std::string ipStr = (*it)->GetIp().GetAddress();
			auto infoIt = peerInfoMap.find(ipStr);
			if (infoIt != peerInfoMap.end() && infoIt->second.populated)
			{
				const auto &info = infoIt->second;
				peer["peer_info"] = {
					{"dmrid", info.dmrid},
					{"callsign", info.callsign},
					{"rxFreq", info.rxFreq},
					{"txFreq", info.txFreq},
					{"txPower", info.txPower},
					{"colorCode", info.colorCode},
					{"latitude", info.latitude},
					{"longitude", info.longitude},
					{"height", info.height},
					{"location", info.location},
					{"description", info.description},
					{"slots", info.slots},
					{"url", info.url},
					{"softwareId", info.softwareId},
					{"packageId", info.packageId}
				};
			}

			result["peers"].push_back(peer);
		}
		g_Reflector.ReleaseClients();
	}
	return result;
}

////////////////////////////////////////////////////////////////////////////////////////
// SVX Server Peer List

nlohmann::json CAdminSocket::CmdSvxsPeerList(void)
{
	nlohmann::json result;
	result["status"] = "ok";
	result["peers"] = nlohmann::json::array();

	auto &protocols = g_Reflector.GetProtocols();
	protocols.Lock();
	auto *proto = protocols.FindByType(EProtocol::svx);
	if (proto)
	{
		auto *svxs = static_cast<CSvxProtocol *>(proto);
		auto peers = svxs->GetConnectedPeers();
		for (const auto &p : peers)
		{
			nlohmann::json peer;
			peer["callsign"] = p.callsign;
			peer["ip"] = p.ip;
			peer["udp_discovered"] = p.udpDiscovered;

			// subscribed TGs
			nlohmann::json tgs = nlohmann::json::array();
			for (uint32_t tg : p.subscribedTGs)
				tgs.push_back(tg);
			peer["subscribed_tgs"] = tgs;
			peer["monitored_tgs"] = p.monitoredTGs;
			peer["connected_since"] = (int64_t)p.connectedSince;

			// node info if available
			if (p.nodeInfo.populated)
			{
				peer["node_info"] = {
					{"software", p.nodeInfo.software},
					{"location", p.nodeInfo.location},
					{"qth", p.nodeInfo.qth},
					{"rx_site", p.nodeInfo.rxSiteName},
					{"tx_site", p.nodeInfo.txSiteName}
				};
			}

			result["peers"].push_back(peer);
		}
	}
	protocols.Unlock();
	return result;
}

// forgets cached database logins: all, or one with "service" (mmdvm, svx, a plugin's) and "user"
nlohmann::json CAdminSocket::CmdCredentialsFlush(const nlohmann::json &cmd)
{
	if (!cmd.contains("service") && !cmd.contains("user"))
	{
		g_Credentials.Flush();
		return {{"status", "ok"}, {"message", "credential cache flushed"}};
	}
	if (!cmd.contains("service") || !cmd.contains("user") || !cmd["service"].is_string() || !cmd["user"].is_string())
		return {{"status", "error"}, {"message", "service and user go together"}};
	const std::string service = cmd["service"];
	if (!ECredService::Valid(service))
		return {{"status", "error"}, {"message", "service must be mmdvm, svx or the one of a plugin"}};
	g_Credentials.Flush(ECredService(service), cmd["user"].get<std::string>());
	return {{"status", "ok"}, {"message", "cached login of " + cmd["user"].get<std::string>() + " flushed"}};
}

nlohmann::json CAdminSocket::CmdCredentialsStatus(void)
{
	const auto st = g_Credentials.GetStatus();
	return {{"status", "ok"}, {"backend", st.backend}, {"connected", st.connected}, {"cached", st.cached},
		{"hits", st.hits}, {"misses", st.misses}, {"errors", st.errors}, {"built", CCredentialStore::BuiltBackends()}};
}

