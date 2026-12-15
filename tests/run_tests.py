"""不依赖 pytest 的测试运行器：python tests/run_tests.py"""

import importlib.util
import os
import sys
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import pytest_shim  # noqa: E402,F401


def _load(path):
    spec = importlib.util.spec_from_file_location("t_" + os.path.basename(path)[:-3], path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main():
    files = [f for f in sorted(os.listdir(HERE)) if f.startswith("test_") and f.endswith(".py")]
    total = failed = 0
    for f in files:
        mod = _load(os.path.join(HERE, f))
        for name in sorted(dir(mod)):
            if not name.startswith("test_"):
                continue
            total += 1
            try:
                getattr(mod, name)()
                print(f"  ok   {f}::{name}")
            except Exception:
                failed += 1
                print(f"  FAIL {f}::{name}")
                traceback.print_exc()
    print(f"\n{total - failed}/{total} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
