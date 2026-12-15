"""无 pytest 时的极简替代：仅在导入时把项目根加入 sys.path，并提供 approx。"""

import math
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


class approx:
    def __init__(self, value, rel=1e-6, abs=None):
        self.value = value
        self.rel = rel
        self.abs = abs or 0.0

    def __eq__(self, other):
        return math.isclose(other, self.value, rel_tol=self.rel, abs_tol=self.abs)

    def __repr__(self):
        return f"approx({self.value})"
