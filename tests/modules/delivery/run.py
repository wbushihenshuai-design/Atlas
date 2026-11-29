"""Run WS8 tests with unittest; expected failures are open product blockers."""
import sys
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent


def main():
    sys.dont_write_bytecode = True
    suite = unittest.defaultTestLoader.discover(str(BASE), pattern="test_*.py")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
