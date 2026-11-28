"""Latency baseline for the TealTiger Python SDK.

Phase 0 deliverable 8: publish p50/p95/p99 evaluation latency. Exit criterion: *a
published latency baseline nobody disputes*.

**The previous version of this file never ran.** It was a TypeScript benchmark
transliterated into Python syntax: it called ``TealPolicy(tools=...)``,
``engine.evaluate(RequestContext(...))``, ``ModeConfig(default_mode=...)`` and
``ContentRedactor().redact(...)``, none of which exist in this SDK, and it failed at
import on line 19. So every target in its docstring was aspirational and no number it
describes was ever produced. It is rewritten here rather than replaced, because a second
benchmark file beside a broken one is how a codebase ends up with two of everything.

Methodology
-----------
Stated explicitly, because a latency number is only comparable to another one measured
the same way — the same reason the conformance harness fixes its judgement rules (§8.3
H-3). An implementation in another language should mirror this exactly:

- ``time.perf_counter()`` for every measurement. Monotonic and high resolution; §3.6
  forbids wall-clock elapsed time, and on Windows ``time.time()`` cannot see a
  sub-millisecond operation at all.
- One timed call per sample. Timing a batch and dividing hides the distribution, and the
  distribution is the deliverable.
- **Warmup iterations are discarded.** First calls pay for imports, branch prediction and
  cold caches, and including them reports a startup cost as a steady-state one.
- Percentiles by **nearest-rank on the sorted samples**: index ``ceil(p/100 * n) - 1``.
  Interpolating would produce a number no single request ever experienced.
- Every figure in **milliseconds**.

What this does and does not measure
-----------------------------------
It measures **policy evaluation** — the decision path from request context to
``Decision``. That is what Phase 0 asks for and what the conformance corpus scores.

It is **not** the end-to-end governance overhead of a request. That would also include
guardrail execution, audit writes and provider wrapping, which are benchmarked
separately below and are not additive in any simple way. RFC #387's "< 5ms overhead"
design principle is about the whole path; the evaluation figure here is a component of
it, and quoting one as the other would be the kind of unverified claim this programme
exists to retire.

Budgets
-------
The ``budget_ms`` values are **chosen regression guards, not specified requirements.**
No specification states a latency requirement for any of these operations. They exist so
a 10x regression fails loudly, and they are set generously above the measured figures for
that purpose. A PASS here means "no worse than before", not "fast enough" — nobody has
defined fast enough.

Usage
-----
    python benchmarks/performance_benchmarks.py            # measure and report
    python benchmarks/performance_benchmarks.py --check    # also fail on a blown budget
    python benchmarks/performance_benchmarks.py --json out.json
"""

import argparse
import importlib.metadata
import json
import math
import platform
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import tealtiger
from tealtiger.core.audit.redaction import RedactionLevel, redact_content
from tealtiger.core.audit.teal_audit import AuditConfig, CustomOutput, TealAudit
from tealtiger.core.audit.types import AuditEvent, AuditEventType
from tealtiger.core.context import ContextManager
from tealtiger.core.engine import ModeConfig, PolicyMode, TealEngine
from tealtiger.core.engine.teal_engine import resolve_policy_mode
from tealtiger.core.engine.testing import PolicyTester as PolicyTestRunner
from tealtiger.core.engine.testing.types import PolicyTestCase

WARMUP = 500
"""Discarded iterations before measurement begins."""

_SCALE = 1.0
"""Multiplier applied to every iteration and warmup count.

A module global because this is a single-process script that sets it once, before any
measurement runs, and threading a scale factor through every call site would add noise
to the thing being read. ``--smoke`` lowers it so CI can *execute* this file on every
run in about a second.

That smoke run is the point. The previous version of this benchmark was unrunnable for
long enough that its targets became fiction, and nothing noticed, because nothing ever
executed it — linting would not have caught it either, since ruff does not resolve
imports. A benchmark that is never run is not a benchmark, it is a document that
resembles one.
"""


def percentile(sorted_samples: List[float], p: float) -> float:
    """Nearest-rank percentile: the smallest sample at or above the p-th position.

    No interpolation, so every reported figure is a duration some single call actually
    took. Documented because comparing percentiles computed by different methods across
    implementations produces a difference that is about arithmetic rather than speed.
    """
    if not sorted_samples:
        return float("nan")
    rank = max(1, math.ceil(p / 100 * len(sorted_samples)))
    return sorted_samples[min(rank, len(sorted_samples)) - 1]


def measure(
    operation: Callable[[], Any], iterations: int = 5000, warmup: int = WARMUP
) -> Dict[str, float]:
    """Time ``operation`` one call at a time and summarise the distribution."""
    iterations = max(50, int(iterations * _SCALE))
    warmup = max(10, int(warmup * _SCALE))

    for _ in range(warmup):
        operation()

    samples: List[float] = []
    for _ in range(iterations):
        started = time.perf_counter()
        operation()
        samples.append((time.perf_counter() - started) * 1000)

    samples.sort()
    return {
        "iterations": iterations,
        "warmup": warmup,
        "min": samples[0],
        "p50": percentile(samples, 50),
        "p95": percentile(samples, 95),
        "p99": percentile(samples, 99),
        "max": samples[-1],
        "mean": statistics.fmean(samples),
    }


# ---------------------------------------------------------------------------
# The operations under test
# ---------------------------------------------------------------------------

POLICY = {
    "tools": {
        "search": {"allowed": True},
        "file_delete": {"allowed": False},
    }
}

WILDCARD_POLICY = {"tools": {"*": {"allowed": False}, "search": {"allowed": True}}}


def _engine(policy=None, mode=PolicyMode.ENFORCE) -> TealEngine:
    return TealEngine(
        policies=policy if policy is not None else POLICY,
        mode=ModeConfig(default=mode),
    )


def _request(tool=None, action="tool.execute"):
    context = {"agentId": "bench-agent", "action": action}
    if tool is not None:
        context["tool"] = tool
    return context


def evaluation_benchmarks() -> List[Dict[str, Any]]:
    """Policy evaluation, split by the clause that decides.

    Split deliberately. A single "decision evaluation" figure averages over paths with
    different work: an exact hit returns on the first lookup, an absent tool only decides
    after both the exact and wildcard lookups miss, and REPORT_ONLY returns before
    evaluating anything. Reporting the mean of those hides which path a caller is on.
    """
    enforce = _engine()
    wildcard = _engine(WILDCARD_POLICY)
    monitor = _engine(mode=PolicyMode.MONITOR)
    report_only = _engine(mode=PolicyMode.REPORT_ONLY)

    allow_request = _request("search")
    deny_request = _request("file_delete")
    absent_request = _request("unregistered_tool")

    return [
        {
            "name": "evaluate: allow via exact entry",
            "note": "TA-3. One lookup, hits, permits.",
            "budget_ms": 1.0,
            "result": measure(lambda: enforce.evaluate_with_mode(allow_request)),
        },
        {
            "name": "evaluate: deny via exact entry",
            "note": "TA-2. One lookup, hits, denies.",
            "budget_ms": 1.0,
            "result": measure(lambda: enforce.evaluate_with_mode(deny_request)),
        },
        {
            "name": "evaluate: deny as absent (default-deny)",
            "note": "TA-4. Both the exact and wildcard lookups miss before deciding.",
            "budget_ms": 1.0,
            "result": measure(lambda: enforce.evaluate_with_mode(absent_request)),
        },
        {
            "name": "evaluate: deny via wildcard fallback",
            "note": "TA-8. Exact lookup misses, fallback decides.",
            "budget_ms": 1.0,
            "result": measure(lambda: wildcard.evaluate_with_mode(absent_request)),
        },
        {
            "name": "evaluate: MONITOR (evaluates, then allows)",
            "note": "§5.4. Full evaluation plus the preserved would-be denial.",
            "budget_ms": 1.0,
            "result": measure(lambda: monitor.evaluate_with_mode(deny_request)),
        },
        {
            "name": "evaluate: REPORT_ONLY (skips evaluation)",
            "note": "§5.4. The floor: Decision construction with no policy read.",
            "budget_ms": 1.0,
            "result": measure(lambda: report_only.evaluate_with_mode(deny_request)),
        },
    ]


def component_benchmarks() -> List[Dict[str, Any]]:
    """The other components on a governed request's path.

    Measured separately and **not** additive: a real request does not pay all of these,
    and the ones it does pay overlap. Present so the evaluation figure can be read in
    proportion rather than mistaken for the whole cost of governance.
    """
    mode_config = ModeConfig(
        default=PolicyMode.MONITOR,
        environment={"production": PolicyMode.ENFORCE},
        policy={"tools.file_delete": PolicyMode.ENFORCE},
    )

    content_10kb = "This is sensitive data. " * 400

    # A discarding sink, not ConsoleOutput. With console output this benchmark times
    # terminal I/O — which varies by terminal, by redirection, and by how fast the
    # scrollback is — and reports it as the cost of an audit write. It also emits one
    # JSON line per iteration, burying the results it is supposed to produce.
    #
    # What is measured here is the audit path: redaction config, context propagation,
    # event serialisation and the dispatch to a sink. Whatever a real sink then costs
    # (a file, a socket, a terminal) is that sink's figure, not this one's.
    audit = TealAudit(
        outputs=[CustomOutput(handler=lambda event: None)],
        config=AuditConfig(
            input_redaction=RedactionLevel.HASH,
            output_redaction=RedactionLevel.HASH,
        ),
    )
    audit_context = ContextManager.create_context()
    # The event is built once, outside the timed section. Constructing it per iteration
    # would fold pydantic validation into the audit-write figure and report the two as
    # one number.
    audit_event = AuditEvent(
        event_type=AuditEventType.POLICY_EVALUATION,
        timestamp=datetime.now(timezone.utc).isoformat(),
        correlation_id=audit_context.correlation_id,
    )

    runner = PolicyTestRunner(_engine())
    test_case = PolicyTestCase(
        name="Block file deletion",
        context=_request("file_delete"),
        expected={"action": "DENY"},
    )

    return [
        {
            "name": "mode resolution",
            "note": "Policy override, then environment, then default (§5.4).",
            "budget_ms": 0.5,
            "result": measure(
                lambda: resolve_policy_mode(
                    "tools.file_delete", mode_config, environment="production"
                ),
                iterations=10000,
            ),
        },
        {
            "name": "context creation",
            "note": "Correlation and trace identifiers for one request.",
            "budget_ms": 0.5,
            "result": measure(ContextManager.create_context, iterations=10000),
        },
        {
            "name": "redaction: HASH, 10KB",
            "note": f"SHA-256 over {len(content_10kb)} bytes.",
            "budget_ms": 5.0,
            "result": measure(
                lambda: redact_content(content_10kb, RedactionLevel.HASH),
                iterations=2000,
            ),
        },
        {
            "name": "audit log write",
            # The note said "console output" while the code deliberately uses a
            # discarding sink, for the reason given above. A note that contradicts the
            # code it describes is published into the baseline artifact and read by
            # whoever compares against it later.
            "note": (
                "In-process, synchronous, discarding sink. Excludes a real sink's I/O."
            ),
            "budget_ms": 2.0,
            "result": measure(
                lambda: audit.log(audit_event, audit_context), iterations=2000
            ),
        },
        {
            "name": "policy test case execution",
            "note": "PolicyTestRunner against a real engine.",
            "budget_ms": 10.0,
            "result": measure(lambda: runner.run_test(test_case), iterations=1000),
        },
    ]


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def build_identity() -> Dict[str, str]:
    """What was measured, reported before any number.

    Same discipline as the conformance harness (§8.3 H-1): a latency figure detached from
    the build and machine that produced it is not a baseline, because nothing can be
    compared to it later.
    """
    try:
        version = importlib.metadata.version("tealtiger")
    except importlib.metadata.PackageNotFoundError:
        version = "unknown (not installed as a distribution)"

    identity = {
        "package": f"tealtiger {version}",
        "module": str(Path(tealtiger.__file__).resolve()),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "processor": platform.processor() or "unknown",
    }

    declared = _declared_source_version()
    if declared and declared != version:
        # An editable install keeps its dist-info from the day it was made, so the
        # version reported here can lag the code actually imported. The first run of
        # this benchmark recorded "tealtiger 1.5.0" while measuring 1.7.0 code. A
        # baseline that names the wrong build is worse than no baseline, because it
        # will be compared against later.
        identity["version_mismatch"] = (
            f"installed distribution metadata says {version}, but the source tree "
            f"imported from declares {declared} in pyproject.toml. The metadata is "
            f"stale (reinstall with 'pip install -e .'); the measured code is "
            f"{declared}."
        )

    return identity


def _declared_source_version() -> Optional[str]:
    """The version in pyproject.toml, when the imported package is this source tree.

    Returns None when the imported ``tealtiger`` is an installed copy rather than a
    checkout, in which case the distribution metadata is the only answer available and
    there is nothing to disagree with.
    """
    module_dir = Path(tealtiger.__file__).resolve().parent
    for candidate in module_dir.parents:
        pyproject = candidate / "pyproject.toml"
        if not pyproject.is_file():
            continue
        for line in pyproject.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("version") and "=" in stripped:
                return stripped.split("=", 1)[1].strip().strip('"').strip("'")
        return None
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit non-zero if a regression budget is exceeded",
    )
    parser.add_argument("--json", type=Path, help="write the full results to this path")
    parser.add_argument(
        "--smoke",
        action="store_true",
        help=(
            "run a tiny number of iterations. For CI: proves this file still executes, "
            "which is the failure mode it has actually had. The numbers it produces are "
            "not a baseline and should not be quoted."
        ),
    )
    args = parser.parse_args()

    global _SCALE
    if args.smoke:
        _SCALE = 0.01

    identity = build_identity()
    print("build under test")
    for key, value in identity.items():
        print(f"  {key:<10}: {value}")

    print("\nmethodology")
    print("  clock      : time.perf_counter(), one timed call per sample")
    print(f"  warmup     : {max(10, int(WARMUP * _SCALE))} iterations discarded")
    print("  percentiles: nearest-rank, no interpolation")
    print("  units      : milliseconds")

    sections = [
        ("policy evaluation (the Phase 0 deliverable)", evaluation_benchmarks()),
        ("other components on a governed request's path", component_benchmarks()),
    ]

    blown = []
    for title, entries in sections:
        print(f"\n{title}")
        print(f"  {'operation':<42} {'p50':>9} {'p95':>9} {'p99':>9} {'budget':>9}")
        for entry in entries:
            r = entry["result"]
            over = r["p99"] > entry["budget_ms"]
            if over:
                blown.append(entry)
            print(
                f"  {entry['name']:<42} {r['p50']:>9.4f} {r['p95']:>9.4f} "
                f"{r['p99']:>9.4f} {entry['budget_ms']:>9.1f}"
                + ("  OVER" if over else "")
            )

    worst_p99 = max(e["result"]["p99"] for e in sections[0][1])

    print("\npolicy evaluation, worst p99 across all paths: " f"{worst_p99:.4f} ms")
    print(
        "  RFC #387 asserts a '< 5ms overhead' design principle for the governed path as\n"
        "  a whole. Policy evaluation is one component of that path, not the whole of it;\n"
        "  this figure should not be quoted as having verified that claim. What it does\n"
        "  establish is that evaluation is not where a 5ms budget would be spent."
    )

    if blown:
        print(f"\n{len(blown)} operation(s) exceeded a regression budget:")
        for entry in blown:
            print(
                f"  {entry['name']}: p99 {entry['result']['p99']:.4f} ms "
                f"> {entry['budget_ms']} ms"
            )
        print(
            "  Budgets are chosen regression guards, not specified requirements. An\n"
            "  OVER means this got slower than it was, not that it is too slow."
        )

    if args.json:
        payload = {
            "build": identity,
            "methodology": {
                "clock": "time.perf_counter",
                "samples": "one timed call per sample",
                "warmup_iterations": WARMUP,
                "percentile_method": "nearest-rank, no interpolation",
                "units": "milliseconds",
            },
            "sections": [
                {"title": title, "benchmarks": entries} for title, entries in sections
            ],
            "policy_evaluation_worst_p99_ms": worst_p99,
        }
        args.json.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"\nresults written to {args.json}")

    return 1 if (blown and args.check) else 0


if __name__ == "__main__":
    raise SystemExit(main())
