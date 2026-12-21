# Offline by default. Nothing here can reach an exchange.
PY ?= python3
VENV ?= .venv

install:            ## clean, reproducible install (hash-locked dev deps, engine has no runtime deps)
	rm -rf $(VENV)
	$(PY) -m venv $(VENV)
	$(VENV)/bin/pip install --require-hashes -r requirements/dev.lock
	$(VENV)/bin/pip install --no-build-isolation --no-deps -e .   # the build backend comes from the lock, not the network

install-live:       ## adds request signing for the demo/production hosts
	$(VENV)/bin/pip install --require-hashes -r requirements/live.lock

install-strategy:   ## the separate, hash-locked environment the private Strategy A handoff runs in (never the engine's)
	rm -rf .venv-strategy
	uv venv --python 3.13 .venv-strategy
	uv pip install --python .venv-strategy/bin/python --no-deps --require-hashes -r requirements/strategy.lock

parity:             ## offline: live wrapper against the handoff's synthetic scenario (needs the imported handoff)
	KT_OFFLINE=1 $(VENV)/bin/kt parity

verify:             ## offline tests + offline end-to-end replay + the pilot path and the read-only series run (stand-in strategy)
	KT_OFFLINE=1 $(VENV)/bin/python -m pytest
	KT_OFFLINE=1 $(VENV)/bin/kt replay --simulate-actual
	KT_OFFLINE=1 $(VENV)/bin/kt demo scenarios
	KT_OFFLINE=1 $(VENV)/bin/kt pilot rehearse --stand-in
	KT_OFFLINE=1 $(VENV)/bin/kt pilot rehearse --stand-in --through-runner
	KT_OFFLINE=1 $(VENV)/bin/kt shadow rehearse --stand-in
	KT_OFFLINE=1 $(VENV)/bin/kt shadow rehearse --stand-in --phase observe

rehearse:           ## offline: the pilot path and the read-only series run with Strategy A itself (needs the imported handoff)
	KT_OFFLINE=1 $(VENV)/bin/kt pilot rehearse
	KT_OFFLINE=1 $(VENV)/bin/kt shadow rehearse
	KT_OFFLINE=1 $(VENV)/bin/kt shadow rehearse --phase observe

ladder-study:       ## offline, DEVELOPMENT ONLY: the hourly ladder 1 to 30 s late or stale, on the handoff's SYNTHETIC scenario (needs the imported handoff; about 3 minutes)
	KT_OFFLINE=1 $(VENV)/bin/kt ladder sensitivity

history-demo:       ## offline, DEVELOPMENT ONLY: the candle backfill on a made-up venue, then the frozen clock on its record (the clock part needs the imported handoff)
	KT_OFFLINE=1 $(VENV)/bin/kt backfill demo

.PHONY: install install-live install-strategy parity verify rehearse ladder-study history-demo
