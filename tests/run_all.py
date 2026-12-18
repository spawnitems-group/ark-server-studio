"""Discover and run every test in tests/ (stdlib unittest only).

Usage (from anywhere):
    python tests/run_all.py            normal output (one line per failing test + summary)
    python tests/run_all.py -v         verbose (one line per test)
    python tests/run_all.py -q         quiet (dots + summary)
    python tests/run_all.py -k rcon    only tests whose name contains "rcon"
    python tests/run_all.py -x         stop at the first failure

Exit code 0 = all tests passed (skips are fine), 1 = failures/errors, 2 = no tests found.
Used by pkg/build.bat (the build stops if this fails) and by CI.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run all SpawnItems ARK Server Manager tests")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("-q", "--quiet", action="store_true")
    ap.add_argument("-k", dest="patterns", action="append", default=[],
                    help="only run tests matching this substring/pattern (repeatable)")
    ap.add_argument("-x", "--failfast", action="store_true")
    ap.add_argument("-p", "--pattern", default="test*.py", help="file pattern (default test*.py)")
    a = ap.parse_args(argv)

    # `import app` must work regardless of the current directory; tests must never need the network
    # or a real ARK/SteamCMD and must not write bytecode into the source tree.
    sys.path.insert(0, str(ROOT))
    sys.dont_write_bytecode = True
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")

    loader = unittest.TestLoader()
    if a.patterns:
        loader.testNamePatterns = [p if "*" in p else f"*{p}*" for p in a.patterns]
    suite = loader.discover(start_dir=str(TESTS_DIR), pattern=a.pattern, top_level_dir=str(TESTS_DIR))
    count = suite.countTestCases()
    if count == 0:
        print("run_all: keine Tests gefunden / no tests found", file=sys.stderr)
        return 2

    verbosity = 2 if a.verbose else (0 if a.quiet else 1)
    print(f"run_all: {count} tests in {TESTS_DIR} (Python {sys.version.split()[0]})", flush=True)
    t0 = time.monotonic()
    result = unittest.TextTestRunner(verbosity=verbosity, failfast=a.failfast, buffer=True).run(suite)
    dt = time.monotonic() - t0

    # Import errors of whole test modules show up as "unittest.loader._FailedTest" errors.
    broken = [t.id() for t, _ in result.errors if "_FailedTest" in type(t).__name__ or t.id().startswith("unittest.loader")]
    if broken:
        print("run_all: test modules that failed to import:", *broken, sep="\n  ", file=sys.stderr)
    ok = result.wasSuccessful()
    print(f"run_all: {'OK' if ok else 'FEHLGESCHLAGEN / FAILED'} - {result.testsRun} run, "
          f"{len(result.failures)} failures, {len(result.errors)} errors, {len(result.skipped)} skipped "
          f"in {dt:.1f}s")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
