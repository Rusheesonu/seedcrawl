"""API keys: creation, lookup and the `python -m seedcrawl.keys` command.

Only the sha256 of a key is stored. Keys are 256-bit random values, so a plain
hash is enough, and looking a key up by its hash needs no constant-time
compare: the database matches on the hash, never on the secret itself.
"""

import argparse
import hashlib
import secrets

import psycopg

from seedcrawl.config import Settings
from seedcrawl.db import connect

KEY_PREFIX = "sc_"


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def create_key(conn: psycopg.Connection, name: str) -> str:
    """Store a new key under `name` and return it. It cannot be recovered later."""
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    conn.execute("INSERT INTO api_keys (name, key_hash) VALUES (%s, %s)", (name, hash_key(key)))
    return key


def find_key_id(conn: psycopg.Connection, key: str) -> int | None:
    row = conn.execute("SELECT id FROM api_keys WHERE key_hash = %s", (hash_key(key),)).fetchone()
    return row[0] if row else None


def list_keys(conn: psycopg.Connection) -> list[dict]:
    rows = conn.execute("SELECT id, name, created_at FROM api_keys ORDER BY id").fetchall()
    return [{"id": id_, "name": name, "created_at": created} for id_, name, created in rows]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m seedcrawl.keys")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="create a key and print it once")
    create.add_argument("--name", required=True)
    commands.add_parser("list", help="list keys without their secrets")
    args = parser.parse_args(argv)

    with connect(Settings().database_url) as conn:
        if args.command == "create":
            print(create_key(conn, args.name))
        else:
            for row in list_keys(conn):
                print(f"{row['id']}\t{row['name']}\t{row['created_at']:%Y-%m-%d %H:%M}")


if __name__ == "__main__":
    main()
