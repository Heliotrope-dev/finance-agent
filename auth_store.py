"""Finance-only account storage and operator-issued invitations."""

import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import secrets
import sqlite3
import stat

_SCHEMA = """
CREATE TABLE users (
    email TEXT PRIMARY KEY NOT NULL,
    password_hash TEXT NOT NULL,
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT
);
CREATE TABLE invites (
    email TEXT PRIMARY KEY NOT NULL,
    digest TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE sessions (
    digest TEXT PRIMARY KEY NOT NULL,
    email TEXT NOT NULL REFERENCES users(email),
    expires_at TEXT NOT NULL
);
CREATE INDEX sessions_expiration ON sessions(expires_at);
"""


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _path() -> Path:
    path = Path(os.environ["FINANCE_AUTH_DB"])
    if not path.is_absolute():
        raise ValueError("FINANCE_AUTH_DB must be an absolute path")
    parent = path.parent.stat()
    if parent.st_uid != os.geteuid() or parent.st_mode & 0o077:
        raise PermissionError("The database directory must be private to the service user")
    return path


def initialize() -> None:
    path = _path()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    try:
        with closing(sqlite3.connect(path)) as conn:
            conn.executescript(_SCHEMA)
    except BaseException:
        path.unlink()
        raise


@contextmanager
def connect(*, write: bool = False):
    path = _path()
    file = path.lstat()
    if not stat.S_ISREG(file.st_mode) or file.st_uid != os.geteuid() or file.st_mode & 0o077:
        raise PermissionError("The account database must be a private regular file")
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        if write:
            conn.execute("BEGIN IMMEDIATE")
        yield conn


def issue_invite(email: str) -> str:
    if email != email.strip() or email.count("@") != 1 or not all(email.split("@")):
        raise ValueError("Supply the exact account email")
    token = secrets.token_urlsafe(32)
    expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    with connect(write=True) as conn:
        if conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
            raise ValueError("This account already exists")
        conn.execute(
            "INSERT INTO invites(email, digest, expires_at) VALUES (?, ?, ?) "
            "ON CONFLICT(email) DO UPDATE SET digest=excluded.digest, expires_at=excluded.expires_at",
            (email, digest(token), expires),
        )
    return token


def consume_invite(email: str, token: str, password_hash: str) -> bool:
    with connect(write=True) as conn:
        now = datetime.now(timezone.utc).isoformat()
        deleted = conn.execute(
            "DELETE FROM invites WHERE email = ? AND digest = ? AND expires_at > ?",
            (email, digest(token), now),
        ).rowcount
        if deleted != 1:
            return False
        conn.execute("INSERT INTO users(email, password_hash) VALUES (?, ?)", (email, password_hash))
        return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    invite = commands.add_parser("invite")
    invite.add_argument("email")
    args = parser.parse_args()
    if args.command == "init":
        initialize()
    else:
        if not os.isatty(1):
            parser.error("Show the invitation only in a private terminal")
        print(issue_invite(args.email))
