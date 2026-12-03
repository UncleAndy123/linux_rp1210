# Builds lrp1210.so (RP1210 API for the INLINE 6) and the rp1210-test client.
CC ?= cc
VERSION ?= $(shell cd .. && python3 -c 'import lrp1210; print(lrp1210.__version__)')
CFLAGS ?= -O2 -g
CFLAGS += -Wall -Wextra -Wno-unused-parameter -std=gnu11 -pthread -DLRP1210_VERSION='"$(VERSION)"'

all: lrp1210.so rp1210-test

lrp1210.so: lrp1210.c rp1210.h
	$(CC) $(CFLAGS) -fPIC -fvisibility=hidden -shared -Wl,-soname,lrp1210.so -Wl,-z,defs -o $@ lrp1210.c -pthread $(LDFLAGS)

rp1210-test: rp1210-test.c rp1210.h
	$(CC) $(CFLAGS) -o $@ rp1210-test.c -ldl $(LDFLAGS)

clean:
	rm -f lrp1210.so rp1210-test

.PHONY: all clean
