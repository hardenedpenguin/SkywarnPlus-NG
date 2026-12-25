"""
``describe-request <node> <index>``: queue a DTMF SkyDescribe request for the central server.

Run by app_rpt (as ``asterisk``) from a ``cmd,`` DTMF function. It validates its two
arguments, writes one small file into the request directory, and exits immediately; the
central skywarnplus-ng collects it over SSH and plays the description on ``<node>``.
"""

import sys
from collections.abc import Sequence

from .describe_queue import QueueError, enqueue_request
from .paths import REQUESTS_DIR

EXIT_USAGE = 2


def main(argv: Sequence[str] | None = None, requests_dir: str = REQUESTS_DIR) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2:
        print("usage: describe-request <node> <alert-index 1-9>", file=sys.stderr)
        return EXIT_USAGE
    try:
        enqueue_request(requests_dir, args[0], args[1])
    except QueueError as e:
        print(f"describe-request: {e}", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"describe-request: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
