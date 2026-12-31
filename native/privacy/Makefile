SHELL := /bin/sh
ARCH := $(shell /usr/bin/uname -m)

build/privacy-capture: Policy.swift Live.swift Makefile
	@umask 077; set -eu; mkdir -p build; out=$$(mktemp build/.privacy-capture.XXXXXX); \
	trap 'rm -f "$$out"' EXIT; \
	/usr/bin/xcrun swiftc -target $(ARCH)-apple-macosx14.2 -parse-as-library -O Policy.swift Live.swift -o "$$out"; \
	chmod 700 "$$out"; mv -f "$$out" "$@"
