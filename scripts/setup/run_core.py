"""Run the Core Engine v0.1 initialization check."""

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from engine.core.application import Application


def main() -> int:
    """Run initialization and print a concise success or failure report."""
    application = Application()
    if application.run():
        print("SUCCESS: {}".format(application.status_message))
        return 0

    print("FAILURE: {}".format(application.status_message), file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
