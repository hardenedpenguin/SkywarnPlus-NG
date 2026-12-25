"""Entry point for ``python -m skywarnplus_ng.cli`` (used by systemd unit)."""

from __future__ import annotations

from . import main

if __name__ == "__main__":
    main()
