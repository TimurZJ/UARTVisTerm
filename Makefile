# Cross-platform build for the native fast serial engine (fast_serial.c).
#
# Output is placed in build/ so it can be excluded from version control:
#   Linux/macOS : build/libfast_serial.so / build/libfast_serial.dylib
#   Windows     : build/fast_serial.dll
#
# Usage:
#   make          # build the shared library
#   make clean    # remove build/

UNAME_S := $(shell uname -s 2>/dev/null)

# Tkinter font/DPI diagnostic (bitmap-font fallback check).
PYTHON          ?= python3
REMOTE_USER     ?= mylabpc2
REMOTE_HOST     ?= 172.17.11.115
REMOTE_DIR      ?= /home/mylabpc2/.mik32/mik32-utilites
REMOTE_DISPLAY  ?= :0
SSH_KEY         ?= $(HOME)/.ssh/id_ed25519

ifeq ($(OS),Windows_NT)
  LIB      := build/fast_serial.dll
  CC       ?= gcc
  CFLAGS   := -O3 -std=c11 -Wall -Wextra
  LDFLAGS  := -shared -static-libgcc -Wl,--out-implib,build/libfast_serial.a
  LDLIBS   :=
  MKDIR    := if not exist build mkdir build
else ifeq ($(UNAME_S),Darwin)
  LIB      := build/libfast_serial.dylib
  CC       ?= cc
  CFLAGS   := -O3 -std=c11 -Wall -Wextra -fPIC
  LDFLAGS  := -dynamiclib
  LDLIBS   := -lpthread
  MKDIR    := mkdir -p build
else
  LIB      := build/libfast_serial.so
  CC       ?= cc
  CFLAGS   := -O3 -std=c11 -Wall -Wextra -fPIC
  LDFLAGS  := -shared
  LDLIBS   := -lpthread
  MKDIR    := mkdir -p build
endif

all: $(LIB)

$(LIB): fast_serial.c | build
	$(CC) $(CFLAGS) $(LDFLAGS) -o $@ $< $(LDLIBS)

build:
	$(MKDIR)

clean:
	rm -rf build

# Local font/DPI check: is Tk using Xft (antialiased) or bitmap fonts?
check-fonts:
	$(PYTHON) check_tk_fonts.py

# Same check on the remote lab machine (script piped over SSH, no copy).
# DISPLAY defaults to :0; the X auth cookie (Wayland/Xwayland) is
# auto-discovered for the ssh user's own runtime dir.
check-fonts-remote:
	ssh -i $(SSH_KEY) $(REMOTE_USER)@$(REMOTE_HOST) \
	    'cd $(REMOTE_DIR) && \
	     export DISPLAY=$(REMOTE_DISPLAY); \
	     export XAUTHORITY=$$(ls /run/user/$$(id -u)/.mutter-Xwaylandauth.* \
	        /run/user/$$(id -u)/.Xauthority $$HOME/.Xauthority 2>/dev/null | head -1); \
	     $(PYTHON) -' \
	    < check_tk_fonts.py

.PHONY: all clean check-fonts check-fonts-remote
