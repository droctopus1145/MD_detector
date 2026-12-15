"""mdwatch 可执行入口：python -m mdwatch / ./mdwatch"""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())