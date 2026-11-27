"""Run the stub platform: ``python -m ecommerce_ai.evals.stub_platform`` (loopback by default)."""

import argparse
import sys
from collections.abc import Sequence
from typing import Final

import uvicorn

from ecommerce_ai.evals.stub_platform.app import create_stub_app
from ecommerce_ai.infrastructure.logging import configure_logging

LOOPBACK_HOSTS: Final = frozenset({"127.0.0.1", "localhost", "::1"})


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse the command line; a non-loopback ``--host`` needs ``--allow-remote``."""
    parser = argparse.ArgumentParser(prog="python -m ecommerce_ai.evals.stub_platform")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9100)
    parser.add_argument("--issuer", default="http://localhost:3001")
    parser.add_argument("--audience", default="ecommerce")
    parser.add_argument("--allow-remote", action="store_true")
    args = parser.parse_args(argv)
    if args.host not in LOOPBACK_HOSTS and not args.allow_remote:
        parser.error("a non-loopback --host needs --allow-remote")
    return args


def main(argv: Sequence[str] | None = None) -> None:
    """Serve the stub until interrupted."""
    args = parse_args(argv)
    configure_logging("INFO")
    app = create_stub_app(issuer=args.issuer, audience=args.audience)
    uvicorn.run(app, host=args.host, port=args.port, log_config=None, access_log=False)


if __name__ == "__main__":
    main(sys.argv[1:])
