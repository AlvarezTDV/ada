"""Manage ADA's project allowlist from the machine running ADA."""

import argparse
import sqlite3
import sys

from ada_adapters.projects_sqlite import SqliteProjectAllowlistStore


def main(argv=None, db_path="ada_state.db") -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add", help="Authorize a local Git root.")
    add.add_argument("path")
    add.add_argument("--alias")
    commands.add_parser("list", help="List authorized projects.")
    remove = commands.add_parser("remove", help="Revoke a project by alias or ID.")
    remove.add_argument("identifier", metavar="ALIAS_OR_ID")
    args = parser.parse_args(argv)
    try:
        store = SqliteProjectAllowlistStore(db_path)
        if args.command == "remove":
            if not store.remove_project(args.identifier):
                raise ValueError(f"Unknown project: {args.identifier}")
        else:
            projects = (store.add_project(args.path, args.alias),) if args.command == "add" else store.list_projects()
            for project in projects:
                print(f"{project.project_id}\t{project.alias}\t{project.canonical_path}")
    except (ValueError, sqlite3.Error) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
