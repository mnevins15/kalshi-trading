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

verify:             ## offline tests + offline end-to-end replay + the pilot path on the mock exchange (stand-in strategy)
	KT_OFFLINE=1 $(VENV)/bin/python -m pytest
	KT_OFFLINE=1 $(VENV)/bin/kt replay --simulate-actual
	KT_OFFLINE=1 $(VENV)/bin/kt demo scenarios
	KT_OFFLINE=1 $(VENV)/bin/kt pilot rehearse --stand-in

rehearse:           ## offline: the whole pilot path with Strategy A itself on the mock exchange (needs the imported handoff)
	KT_OFFLINE=1 $(VENV)/bin/kt pilot rehearse

.PHONY: install install-live install-strategy parity verify rehearse
