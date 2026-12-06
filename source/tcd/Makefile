#Copyright (C) 2021 by Thomas A. Early, N7TAE

include tcd.mk

GCC = g++

# Shared source files from urfd, in the same repository
URFD_DIR ?= ../reflector
export URFD_DIR
URFD_FILES = IP.cpp IP.h TCPacketDef.h TCSocket.cpp TCSocket.h WakeFd.h Timer.h Golay24128.cpp Golay24128.h YSFDefines.h SHA256.cpp SHA256.h RejectLog.cpp RejectLog.h ThreadName.h AmbeGain.h AmbeFrameCheck.h LevelTable.h ModuleIndex.h

ifeq ($(debug), true)
CFLAGS = -ggdb3 -W -Werror -Icodec2 -MMD -std=c++17
else
CFLAGS = -O2 -W -Werror -Icodec2 -MMD -std=c++17
endif

CFLAGS += -Iimbe

# a single DVSI device needs a codec plugin for DMR (CodecPlugin.h), loaded with dlopen
LDFLAGS = -lspeexdsp -lwebsockets -pthread -latomic -ldl

# macOS (clang, the libraries from Homebrew): no libatomic (it is in libSystem),
# the serial ports are found through IOKit; libm has exp10f only as __exp10f,
# TCP_KEEPIDLE is called TCP_KEEPALIVE, and clang flags the VLAs in codec2
ifeq ($(shell uname -s),Darwin)
BREW ?= $(shell brew --prefix 2>/dev/null || echo /opt/homebrew)
CFLAGS += -I$(BREW)/include -Dexp10f=__exp10f -DTCP_KEEPIDLE=TCP_KEEPALIVE -Wno-vla-extension
LDFLAGS = -L$(BREW)/lib -lspeexdsp -lwebsockets -pthread -ldl -framework IOKit -framework CoreFoundation
endif

# Explicit source list (includes urfd shared files)
SRCS = BuiltinCodecs.cpp CodecPlugins.cpp Configure.cpp Controller.cpp DV3000.cpp DV3003.cpp DVSIDevice.cpp \
		 IP.cpp Main.cpp RejectLog.cpp SHA256.cpp TCSocket.cpp TranscoderPacket.cpp \
		 DeviceIO_posix.cpp \
       MonitorServer.cpp StatsLogger.cpp monitor_html.cpp Golay24128.cpp \
       codec2/codebooks.cpp codec2/codec2.cpp codec2/kiss_fft.cpp \
       codec2/lpc.cpp codec2/nlp.cpp codec2/pack.cpp codec2/qbase.cpp \
       codec2/quantise.cpp
# the P25 IMBE vocoder from OP25, see imbe/README.md
IMBESRCS = $(wildcard imbe/*.cc)
OBJS = $(SRCS:.cpp=.o) $(IMBESRCS:.cc=.o)
DEPS = $(SRCS:.cpp=.d) $(IMBESRCS:.cc=.d)
EXE = tcd
MON = tcdmon

# Copy urfd files first, generate HTML embed, then build
all : urfd-files monitor_html.cpp
	$(MAKE) $(EXE) $(MON)

$(EXE) : $(OBJS)
	$(GCC) $(OBJS) $(LDFLAGS) $(IMBE_LTO) -o $@

$(MON) : tcdmon.o
	$(GCC) tcdmon.o -lncurses -o $@

tcdmon.o : tcdmon.cpp
	$(GCC) $(CFLAGS) -c $< -o $@

monitor_html.cpp : monitor.html embed_html.sh $(wildcard ../dashboard/fonts/saira-latin.woff2) $(wildcard $(URFD_DIR)/Version.h)
	bash embed_html.sh

%.o : %.cpp
	$(GCC) $(CFLAGS) -c $< -o $@

# its own code, built as it comes, without -W -Werror. With link-time
# optimization: its basic operations (basicop2.cc) are a call each otherwise,
# and -O3 vectorizes the pitch search; the encoder takes a third of the time
# (Raspberry Pi 4: 1.06 to 0.37 ms a frame), the bits stay the same
IMBE_LTO = -O3 -flto=auto
imbe/%.o : imbe/%.cc
	$(GCC) $(IMBE_LTO) -MMD -std=c++17 -c $< -o $@

urfd-files :
	@for f in $(URFD_FILES); do \
		if [ ! -f $$f ] || [ $(URFD_DIR)/$$f -nt $$f ]; then \
			cp $(URFD_DIR)/$$f . && echo "Copied $$f from urfd"; \
		fi \
	done

clean :
	$(RM) $(EXE) $(MON) $(OBJS) $(DEPS) $(URFD_FILES) tcdmon.o monitor_html.cpp

-include $(DEPS)

# The install and uninstall targets need to be run by root. install depends on
# all, as usual: run make as yourself first, then sudo make install only copies
# (else the build runs as root and leaves root owned files in the checkout).
# install does not put a tcd.ini in place; without one tcd is not started.
INI = /usr/local/etc/$(EXE).ini

install : all
	cp $(EXE) $(MON) $(BINDIR)
	cp config/$(EXE).service /etc/systemd/system/
	systemctl daemon-reload
	systemctl enable $(EXE)
	@if [ -f $(INI) ]; then \
		echo "systemctl start $(EXE)"; systemctl start $(EXE); \
	else \
		echo "$(INI) is missing, tcd is not started: copy config/$(EXE).ini there, edit it, then systemctl start $(EXE)"; \
	fi

uninstall :
	-systemctl stop $(EXE)
	-systemctl disable $(EXE)
	rm -f /etc/systemd/system/$(EXE).service
	systemctl daemon-reload
	rm -f $(BINDIR)/$(EXE) $(BINDIR)/$(MON)
