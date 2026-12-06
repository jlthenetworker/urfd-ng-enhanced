# Copyright (c) 2021 by Thomas A. Early N7TAE
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

# locations for the executibles and other files are set here
# NOTE: IF YOU CHANGE THESE, YOU WILL NEED TO UPDATE THE service.* FILES AND
# if you change these locations, make sure the sgs.service file is updated!

EXE = urfd

INICHECK = inicheck

DBUTIL = dbutil

include urfd.mk

ifeq ($(debug), true)
CFLAGS = -ggdb3 -DDEBUG -W -Werror -std=c++17 -MMD -MD
else
CFLAGS = -O2 -W -Werror -std=c++17 -MMD -MD
endif

LDFLAGS=-pthread -lcurl -lopus -lssl -lcrypto -lwebsockets

# Disposable native acceptance only; never used by the installer or updater.
ifeq ($(ACTIVATION_TEST_GATE), true)
CFLAGS += -DURF_ACTIVATION_TEST_GATE
endif

ifeq ($(DHT), true)
LDFLAGS += -lopendht
else
CFLAGS += -DNO_DHT
endif

# credential database backends for [Credentials], see urfd.mk
PKG_CONFIG ?= pkg-config
MYSQL_PC := $(firstword $(foreach p,libmariadb mysqlclient,$(shell $(PKG_CONFIG) --exists $(p) 2>/dev/null && echo $(p))))
ifeq ($(CRED_SQLITE), auto)
CRED_SQLITE := $(shell $(PKG_CONFIG) --exists sqlite3 2>/dev/null && echo true)
endif
ifeq ($(CRED_MYSQL), auto)
CRED_MYSQL := $(if $(MYSQL_PC),true)
endif
ifeq ($(CRED_PGSQL), auto)
CRED_PGSQL := $(shell $(PKG_CONFIG) --exists libpq 2>/dev/null && echo true)
endif
ifeq ($(CRED_SQLITE), true)
CFLAGS += -DCRED_SQLITE $(shell $(PKG_CONFIG) --cflags sqlite3)
LDFLAGS += $(shell $(PKG_CONFIG) --libs sqlite3)
endif
ifeq ($(CRED_MYSQL), true)
CFLAGS += -DCRED_MYSQL $(shell $(PKG_CONFIG) --cflags $(or $(MYSQL_PC),libmariadb))
LDFLAGS += $(shell $(PKG_CONFIG) --libs $(or $(MYSQL_PC),libmariadb))
endif
ifeq ($(CRED_PGSQL), true)
CFLAGS += -DCRED_PGSQL $(shell $(PKG_CONFIG) --cflags libpq)
LDFLAGS += $(shell $(PKG_CONFIG) --libs libpq)
endif

SRCS = $(wildcard *.cpp)
OBJS = $(SRCS:.cpp=.o)
DEPS = $(SRCS:.cpp=.d)
DBUTILOBJS = Configure.o CurlGet.o ExternalIp.o Lookup.o LookupDmr.o LookupNxdn.o LookupYsf.o YSFNode.o Callsign.o

all : $(EXE) $(INICHECK) $(DBUTIL)

# -rdynamic: the plugins (Plugin.h) use the classes and globals of urfd
$(EXE) : $(OBJS)
	$(CXX) $^ -o $@ $(LDFLAGS) -rdynamic -ldl

$(INICHECK) : Configure.cpp CurlGet.o ExternalIp.o
	$(CXX) -DINICHECK $(CFLAGS) $< CurlGet.o ExternalIp.o -o $@ -lcurl

$(DBUTIL) : Main.cpp $(DBUTILOBJS)
	$(CXX) -DUTILITY $(CFLAGS) $< $(DBUTILOBJS) -o $@ -pthread -lcurl

%.o : %.cpp
	$(CXX) $(CFLAGS) -c $< -o $@

clean :
	$(RM) *.o *.d $(EXE) $(INICHECK) $(DBUTIL)

-include $(DEPS)

install :
	cp -f ../config/$(EXE).service /etc/systemd/system/
	cp -f $(EXE) $(BINDIR)
	systemctl enable $(EXE).service
	systemctl daemon-reload
	systemctl start $(EXE)

uninstall :
	systemctl stop $(EXE).service
	systemctl disable $(EXE).service
	$(RM) /etc/systemd/system/$(EXE).service
	systemctl daemon-reload
	$(RM) $(BINDIR)/$(EXE)

# the protocol plugins in ../plugins/<name>/, each with a Makefile taking URFD=
# (see Plugins in the README); they must be rebuilt with every urfd update
PLUGINS = $(patsubst %/Makefile,%,$(wildcard ../plugins/*/Makefile))
PLUGINDIR ?= /usr/local/lib/urfd

plugins :
	@for d in $(PLUGINS); do $(MAKE) -C $$d URFD=$(CURDIR) || exit 1; done

plugins-install : plugins
	mkdir -p $(PLUGINDIR)
	@for d in $(PLUGINS); do cp -f $$d/*.so $(PLUGINDIR)/ || exit 1; done

plugins-clean :
	@for d in $(PLUGINS); do $(MAKE) -C $$d clean URFD=$(CURDIR); done
