#!/usr/bin/env python3
"""Run independent integration suites concurrently with live, labeled output."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import threading
import time

SUITES = ("test-delivery.py", "test-packages.py", "test-factory.py", "test-factory-recovery.py", "test-factory-spec.py")
OUTPUT_LOCK = threading.Lock()


def report(message):
    with OUTPUT_LOCK:
        print(message, flush=True)


def run_suite(name):
    started = time.monotonic()
    report(f"Starting {name}")
    command = [sys.executable, "-u", str(Path(__file__).parent / name), "-v"]
    try:
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as child:
            for line in child.stdout:
                report(f"[{name}] {line.rstrip()}")
            code = child.wait()
    except OSError as exc:
        report(f"{name}: {exc}")
        code = 1
    report(f"{name}: exit {code}, {time.monotonic() - started:.1f}s")
    return code


if __name__ == "__main__":
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run_suite, SUITES))
    sys.exit(1 if any(results) else 0)
