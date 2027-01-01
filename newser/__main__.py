# version: 0.1.0
"""Command line: login, run, check (newser.md, "CLI")."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

from . import config, daemon


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m newser")
    parser.add_argument("--config", type=Path, default=config.DEFAULT_CONFIG)
    # --config is also accepted after the command; SUPPRESS keeps the value given before it.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", type=Path, default=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("login", "log in to the owner account"),
        ("run", "run the daemon"),
        ("check", "validate all config files"),
    ):
        commands.add_parser(name, parents=[common], help=text)
    args = parser.parse_args(argv)
    path = args.config.expanduser()

    os.umask(0o077)  # session files, the database and media are private
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    for library in ("telethon", "openai", "httpx", "httpx2"):
        logging.getLogger(library).setLevel(logging.WARNING)

    if warning := config.permission_warning(path):
        print(warning, file=sys.stderr)
    if args.command == "check":
        errors = config.check(path)
        for error in errors:
            print(error, file=sys.stderr)
        if not errors:
            print("OK")
        return 1 if errors else 0
    command = daemon.run if args.command == "run" else daemon.login
    try:
        asyncio.run(command(path))
    except config.ConfigError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
