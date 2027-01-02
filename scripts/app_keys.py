#!/usr/bin/env python
"""Create, list and revoke app keys (#475). Run it where the gateway's database is.

In production, inside the gateway container:

    docker compose exec --user "$(id -u):$(id -g)" gateway python scripts/app_keys.py create news-digest \
        --access web --engine claude:sonnet --max-parallel 2 --max-per-day 50
    docker compose exec --user "$(id -u):$(id -g)" gateway python scripts/app_keys.py list
    docker compose exec --user "$(id -u):$(id -g)" gateway python scripts/app_keys.py revoke <key_id>

Run as the account that owns the data directory so the database is writable.

``create`` prints the raw key once, alone on standard output. It is stored nowhere:
only its SHA-256 is kept. ``--engine`` and ``--read-folder`` can be repeated.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pydantic import ValidationError

from src.control import db as mesh_db
from src.control.app_keys import AppKeyScope, ReadFolder, clean_app_name, new_key
from src.control.turn_queue import TurnQueueError


def _scope(args: argparse.Namespace) -> AppKeyScope:
    engines: dict[str, tuple[str, ...]] = {}
    for item in args.engine:
        backend, _, models = item.partition(":")
        names = tuple(name for name in models.split(",") if name)
        if not backend or not names:
            raise ValueError(f"--engine takes backend:model[,model], not {item!r}")
        engines[backend] = (*engines.get(backend, ()), *names)
    folders: list[ReadFolder] = []
    for item in args.read_folder:
        node, _, path = item.partition(":")
        folders.append(ReadFolder(node=node, path=path))
    return AppKeyScope(
        access=tuple(args.access.split(",")),
        engines=engines,
        read_folders=tuple(folders),
        max_parallel=args.max_parallel,
        max_per_day=args.max_per_day,
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="make a key and print it once")
    create.add_argument("app", help="the app the key belongs to")
    create.add_argument("--access", default="none", help="comma list of none, web, read")
    create.add_argument("--engine", action="append", required=True, help="backend:model[,model]")
    create.add_argument("--read-folder", action="append", default=[], help="node:/absolute/path")
    create.add_argument("--max-parallel", type=int, default=1)
    create.add_argument("--max-per-day", type=int, default=100)
    commands.add_parser("list", help="keys, and waiting and running runs per app")
    revoke = commands.add_parser("revoke", help="stop a key at once")
    revoke.add_argument("key_id")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    db = mesh_db.get_db()
    if db is None:
        print("the gateway database is not available", file=sys.stderr)
        return 1
    try:
        if args.command == "create":
            app = clean_app_name(args.app)
            scope = _scope(args)
            key_id, raw, digest = new_key()
            db.create_app_key(key_id, app, digest, scope)
            print(f"key {key_id} for app {app}. It is shown only now:", file=sys.stderr)
            print(raw)
        elif args.command == "list":
            for key in db.list_app_keys():
                state = "revoked" if key.revoked_at else "active"
                print(f"{key.key_id} {key.app} {state} {key.scope.model_dump_json()}")
            for count in db.app_run_counts():
                print(f"runs {count.app} waiting={count.waiting} running={count.running}")
        elif not db.revoke_app_key(args.key_id):
            print("no active key has that id", file=sys.stderr)
            return 1
    except (ValueError, ValidationError, TurnQueueError) as error:
        print(error, file=sys.stderr)
        return 2
    except sqlite3.OperationalError as error:
        if "readonly" not in str(error):
            raise
        print(
            "gateway database is not writable by this account; run the command as the account that owns the data directory",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
