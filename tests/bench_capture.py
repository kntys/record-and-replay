#!/usr/bin/env python3
"""Capture-path benchmark for Record & Replay (manual/bench use only).

Runs N engine ticks back-to-back with a stub GUI and reports wall time and
CPU (this process + waited-for children) per path:

    bench_capture.py [legacy|rust|both] [ticks]

Legacy children CPU is exact: screencapture/sips are waited subprocesses,
so RUSAGE_CHILDREN accounts for every spawn. The Rust helper is a resident
process (not waited), so its CPU is self-reported via its stats command.

Must run inside a GUI session (e.g. a one-shot LaunchAgent) for real
captures. Sessions are written under /tmp and are the caller's to remove.
Prints one JSON object on stdout.
"""

import json
import resource
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engine  # noqa: E402
import app as rr_app  # noqa: E402

ROOT = "/tmp/rr-bench-sessions"


class StubGui:
    def hide_windows(self):
        return []

    def show_windows(self, hidden):
        pass


def _cpu(who) -> float:
    r = resource.getrusage(who)
    return r.ru_utime + r.ru_stime


def run(label: str, capture, ticks: int) -> dict:
    before_self = _cpu(resource.RUSAGE_SELF)
    before_child = _cpu(resource.RUSAGE_CHILDREN)
    wall0 = time.time()
    rec = engine.Recorder(ROOT, capture_fn=capture.capture,
                          app_fn=capture.front_app,
                          process_fn=capture.process,
                          fingerprint_fn=capture.fingerprint)
    start_status = rec.start(f"bench-{label}")
    tick_results = [rec.tick() for _ in range(ticks - 1)]
    kept = rec.kept_count
    failures = rec.consecutive_failures
    rec.stop()
    out = {
        "label": label,
        "ticks": ticks,
        "start_status": start_status,
        "kept": kept,
        "tick_results": tick_results,
        "consecutive_failures_at_end": failures,
        "wall_sec": round(time.time() - wall0, 3),
        "self_cpu_sec": round(_cpu(resource.RUSAGE_SELF) - before_self, 3),
        "children_cpu_sec": round(_cpu(resource.RUSAGE_CHILDREN) - before_child, 3),
    }
    stats = getattr(capture, "helper_stats", None)
    if callable(stats):
        out["helper_stats"] = stats()
    timings = getattr(capture, "last_timings", None)
    if timings:
        out["last_timings"] = timings
    return out


def main() -> None:
    which = sys.argv[1] if len(sys.argv) > 1 else "both"
    ticks = int(sys.argv[2]) if len(sys.argv) > 2 else 15
    results = []
    if which in ("legacy", "both"):
        results.append(run("legacy", rr_app.MacCapture(StubGui()), ticks))
    if which in ("rust", "both"):
        cap = rr_app.RustCapture(StubGui())
        try:
            results.append(run("rust", cap, ticks))
        finally:
            cap.close()
    print(json.dumps({"results": results}, ensure_ascii=False))


if __name__ == "__main__":
    main()
