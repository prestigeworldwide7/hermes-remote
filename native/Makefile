SHELL := /bin/sh
SWIFTC = xcrun swiftc
FLAGS = -O -warnings-as-errors -module-cache-path build/modules
SOURCES = Sources/Monitor.swift Sources/HIDCounters.swift

.PHONY: all test
all: build/input-monitor

build:
	mkdir -p build

build/input-monitor: $(SOURCES) Sources/main.swift | build
	$(SWIFTC) $(FLAGS) $^ -o $@

build/checks: $(SOURCES) tests/checks/main.swift | build
	$(SWIFTC) $(FLAGS) $^ -o $@

build/fixture: Sources/Monitor.swift tests/fixture/main.swift | build
	$(SWIFTC) $(FLAGS) $^ -o $@

test: all build/checks build/fixture
	build/checks
	python3 -B tests/runtime.py
