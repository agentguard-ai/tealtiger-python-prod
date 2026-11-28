# Recorded latency baselines

Each file here is one full run of `benchmarks/performance_benchmarks.py`, kept so that a
later measurement has something to be compared against. Phase 0 deliverable 8 asks for a
published p50/p95/p99 latency baseline; these are the raw artifacts behind it.

Naming: `python-sdk-<version>-<platform>-<arch>-<python>.json`.

## How to produce one

```
python benchmarks/performance_benchmarks.py --json benchmarks/baselines/<name>.json
```

Before you do, make sure the version the file will claim is the version it measures. The
benchmark reads the installed distribution metadata, and an editable install keeps the
`dist-info` from the day it was made — the first run of this suite recorded
`tealtiger 1.5.0` while measuring 1.7.0 code. The suite now compares that metadata against
the `version` in the source tree's `pyproject.toml` and writes a `version_mismatch` note
into the artifact when they disagree. If you see that note, run `pip install -e .` and
measure again rather than publishing the file.

## What these numbers are not

They are not a CI gate, and nothing compares against them automatically. They are
single-machine measurements, and a laptop under load produces different figures from the
same build. `--check` enforces the per-benchmark budgets written into the suite, which are
deliberately loose; it does not diff against a file here.

They also do not verify RFC #387's "< 5ms overhead" design principle. That figure is for
the whole governed path. Policy evaluation is one component of it, and what these runs
establish is that evaluation is not where a 5ms budget would be spent.
