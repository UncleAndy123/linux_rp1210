# Builds inline6.so (RP1210 API for the INLINE 6) and the rp1210-test client.
CC ?= cc
VERSION ?= $(shell cd .. && python3 -c 'import inline6can; print(inline6can.__version__)')
CFLAGS ?= -O2 -g
CFLAGS += -Wall -Wextra -Wno-unused-parameter -std=gnu11 -pthread -DINLINE6_VERSION='"$(VERSION)"'

all: inline6.so rp1210-test

inline6.so: inline6.c rp1210.h
	$(CC) $(CFLAGS) -fPIC -fvisibility=hidden -shared -Wl,-soname,inline6.so -Wl,-z,defs -o $@ inline6.c -pthread $(LDFLAGS)

rp1210-test: rp1210-test.c rp1210.h
	$(CC) $(CFLAGS) -o $@ rp1210-test.c -ldl $(LDFLAGS)

clean:
	rm -f inline6.so rp1210-test

.PHONY: all clean
