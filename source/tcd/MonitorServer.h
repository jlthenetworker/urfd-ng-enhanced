#pragma once

// MonitorServer — embedded HTTP + WebSocket + plain TCP stats server
// Uses libwebsockets for HTTP/WS, plus a separate TCP stats socket for tcdmon.
// MonitorPassword protects the page, the API and the WebSocket (session cookie, rate limit
// per address) and the stats socket for clients from another host than 127.0.0.1.

#include <atomic>
#include <future>
#include <string>
#include <unordered_map>
#include <chrono>
#include <libwebsockets.h>

class CMonitorServer
{
public:
	CMonitorServer();
	~CMonitorServer();

	bool Start(const std::string &bind, uint16_t http_port, uint16_t stats_port, const std::string &user, const std::string &password);
	void Stop();
	bool IsRunning() const { return m_running.load(); }

	// Called by REST handler to save config to ini file
	bool SaveConfig(const std::string &ini_path);

private:
	void HttpThread();
	void StatsThread();

	// HTTP and WebSocket (libwebsockets), in the service thread
	// one HTTP request or WebSocket client, used by the service thread only
	struct SSession
	{
		bool ws = false;
		// a WebSocket client gets the next stats only after it acknowledged the
		// last: a frozen browser tab would let them pile up in the socket buffers
		// of tcd and every proxy in between (megabytes, minutes behind), which the
		// proxies then pass on in tiny pieces as the window opens
		bool ready = true;
		std::string uri, body;	// a POST collects its body first
		std::string out;		// the response body still to send
		size_t sent = 0;
		bool responded = false;	// a POST with Content-Length: 0 also gets HTTP_BODY_COMPLETION
		std::string cookie;		// a Set-Cookie value for the response (login, logout)
	};
	static int Callback(struct lws *wsi, enum lws_callback_reasons reason, void *user, void *in, size_t len);
	int Respond(struct lws *wsi);
	int WriteBody(struct lws *wsi);
	static int HandleRest(const std::string &uri, const std::string &body, std::string &reply);
	struct lws_context *m_Ctx = nullptr;
	struct lws_protocols m_Protocols[2];
	std::unordered_map<struct lws *, SSession> m_Sessions;
	std::string m_Push;					// the stats being sent to the WebSocket clients

	// MonitorPassword: sessions (cookie token -> last use) and failed logins per address,
	// used by the service thread only (the stats thread keeps its own failures)
	std::string m_User;		// MonitorUser: empty, the password alone logs in
	std::string m_Password;
	bool Credentials(const std::string &user, const std::string &password) const;
	std::unordered_map<std::string, std::chrono::steady_clock::time_point> m_Tokens;
	struct SFails { int count = 0; std::chrono::steady_clock::time_point until, last; };
	std::unordered_map<std::string, SFails> m_Fails;
	bool Authorized(struct lws *wsi);
	int Login(struct lws *wsi, SSession &s);
	std::atomic<bool> m_PushDue{false};

	// Stats socket (plain TCP, line-delimited JSON)
	void StatsAcceptLoop();
	std::string BuildStatsJson();

	std::atomic<bool> m_running{false};
	std::string m_bind{"127.0.0.1"};
	uint16_t m_httpPort{8080};
	uint16_t m_statsPort{8081};
	std::future<void> m_httpFuture;
	std::future<void> m_statsFuture;
};

// Defined in Main.cpp, used by MonitorServer.cpp static handlers
extern CMonitorServer g_Monitor;
