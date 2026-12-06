#pragma once

// LogBuffer -- Thread-safe circular log buffer for admin interface
// Captures urfd console output for live log viewing.
//
// std::cout and std::cerr go through a line buffer per thread: a line reaches
// the console (and this buffer) only whole, at its '\n', so lines that threads
// write at the same time no longer run into each other.

#include <string>
#include <vector>
#include <mutex>
#include <sstream>
#include <iostream>
#include <cstdint>
#include <ctime>

#define LOG_BUFFER_SIZE 2000	// lines kept for the admin page

class CLogBuffer
{
public:
	CLogBuffer();
	~CLogBuffer();

	// Install: redirect std::cout and std::cerr through line buffers
	void Install(void);
	void Uninstall(void);

	// the last count lines, of them only the ones after since (a number of an earlier
	// call; 0: all); seq: the number of the last line written, for the next call
	std::vector<std::string> GetLines(int count, uint64_t since, uint64_t &seq) const;

	// when this urfd started: a client that sees another one starts its log anew
	time_t GetStart(void) const { return m_Start; }

	// a whole line, '\n' included: to the file descriptor and into the buffer
	void WriteLine(int fd, const std::string &line);

private:
	// a stream's output, collected per thread up to the end of each line
	class CLineBuf : public std::streambuf
	{
	public:
		CLineBuf(CLogBuffer &log, int fd) : m_Log(log), m_Fd(fd) {}
	protected:
		int overflow(int c) override;
		std::streamsize xsputn(const char *s, std::streamsize n) override;
	private:
		std::string &Pending(void);
		CLogBuffer &m_Log;
		int m_Fd;
	};

	mutable std::mutex m_Mutex;
	std::vector<std::string> m_Lines;
	int m_Head;          // next write position
	int m_Count;         // number of valid lines
	uint64_t m_Seq = 0;  // lines written since the start
	time_t m_Start = time(nullptr);

	CLineBuf m_OutBuf, m_ErrBuf;
	std::streambuf *m_OrigOut;  // original cout buffer
	std::streambuf *m_OrigErr;  // original cerr buffer
};

extern CLogBuffer g_LogBuffer;
