"""Strategy A integration.

`chain.py`, `parity.py` and `worker.py` run ONLY in the isolated strategy environment (.venv-strategy, `python -I -B`)
next to the private handoff; they import numpy/pandas and the frozen research code and are never imported by the engine.
`client.py`, `sources.py` and `live.py` are engine-side and standard-library only.
"""
