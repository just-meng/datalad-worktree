"""Allow running as `python -m datalad_worktree`."""

import sys

from datalad_worktree.cli import main

if __name__ == "__main__":
    sys.exit(main())
