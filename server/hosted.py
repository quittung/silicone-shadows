"""Small persistent and in-memory state for hosted review mode."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import secrets
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

CLAIM_IDLE_SECONDS = 3 * 60
CLAIM_MAX_SECONDS = 15 * 60
SESSION_SECONDS = 90 * 24 * 60 * 60
SESSION_RENEW_SECONDS = 24 * 60 * 60
DEVICE_LINK_SECONDS = 10 * 60
TICKET_SECONDS = 5 * 60
TICKET_HEARTBEAT_SECONDS = 30
UPLOAD_RESERVATION_SECONDS = 30
RATE_SECONDS = 10 * 60
RATE_COUNT = 5
QUEUE_LIMIT = 20
ARCHIVE_TOKEN_SECONDS = 60 * 60

# Anonymous usage counted per UTC day: only totals, never who or which product.
USAGE_EVENTS = {
    "home_opened": "Home opened",
    "home_compare_clicked": "Compare clicked",
    "photo_submitted": "Photo submitted",
    "guest_processed": "Photo processed",
    "guest_downloaded": "Result downloaded",
    "compare_opened": "Compare opened",
    "outlines_added": "Outlines added",
}


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass(frozen=True)
class User:
    id: int
    name: str
    reviewer: bool


@dataclass(frozen=True)
class Session:
    id: int
    user: User
    renewed: bool


@dataclass(frozen=True)
class Invite:
    name: str
    existing_user: bool


class ClaimError(Exception):
    def __init__(self, message: str, current_item_id: str | None = None):
        super().__init__(message)
        self.current_item_id = current_item_id


class HostedStore:
    def __init__(self, path: Path):
        self.path = path.resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript(
                """
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    reviewer INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS invites (
                    token_hash TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    reviewer INTEGER NOT NULL DEFAULT 0,
                    expires_at REAL NOT NULL,
                    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    expires_at REAL NOT NULL,
                    created_at REAL NOT NULL DEFAULT 0,
                    last_seen_at REAL NOT NULL DEFAULT 0,
                    label TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS claims (
                    item_id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    claimed_at REAL NOT NULL,
                    heartbeat_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS item_activity (
                    item_id TEXT PRIMARY KEY,
                    last_opened_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS usage (
                    day TEXT NOT NULL,
                    event TEXT NOT NULL,
                    count INTEGER NOT NULL,
                    PRIMARY KEY (day, event)
                );
                CREATE TABLE IF NOT EXISTS submissions (
                    item_id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id),
                    kind TEXT NOT NULL DEFAULT 'catalog',
                    source TEXT NOT NULL,
                    state_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                """
            )
            self._add_missing_columns(
                db, "submissions", {"kind": "TEXT NOT NULL DEFAULT 'catalog'"}
            )
            self._add_missing_columns(
                db,
                "invites",
                {"user_id": "INTEGER REFERENCES users(id) ON DELETE CASCADE"},
            )
            self._add_missing_columns(
                db,
                "sessions",
                {
                    "created_at": "REAL NOT NULL DEFAULT 0",
                    "last_seen_at": "REAL NOT NULL DEFAULT 0",
                    "label": "TEXT NOT NULL DEFAULT ''",
                },
            )

    @staticmethod
    def _add_missing_columns(
        db: sqlite3.Connection, table: str, columns: dict[str, str]
    ) -> None:
        existing = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
        for name, definition in columns.items():
            if name not in existing:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA busy_timeout = 5000")
        return db

    def create_invite(
        self, name: str, reviewer: bool = False, lifetime: float = 7 * 24 * 60 * 60
    ) -> str:
        """Invite a new contributor; existing accounts get device links instead."""
        name = name.strip()
        if not name:
            raise ValueError("invite name must not be empty")
        now = time.time()
        with self.connect() as db:
            db.execute("DELETE FROM invites WHERE expires_at <= ?", (now,))
            taken = db.execute(
                "SELECT 1 FROM users WHERE name = ? UNION ALL "
                "SELECT 1 FROM invites WHERE name = ? AND user_id IS NULL",
                (name, name),
            ).fetchone()
            if taken:
                raise ValueError(
                    f"{name} already has an account or a pending invite; "
                    "create a login link instead"
                )
            token = secrets.token_urlsafe(32)
            db.execute(
                "INSERT INTO invites(token_hash, name, reviewer, expires_at) "
                "VALUES (?, ?, ?, ?)",
                (token_hash(token), name, reviewer, now + lifetime),
            )
        return token

    def create_device_link(self, user_id: int) -> str:
        """Create a short-lived, one-use link that signs a new device in as user_id.

        Creating a link replaces any unused link for the same account.
        """
        now = time.time()
        token = secrets.token_urlsafe(32)
        with self.connect() as db:
            user = db.execute(
                "SELECT name, reviewer FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            if not user:
                raise ValueError("account does not exist")
            db.execute(
                "DELETE FROM invites WHERE expires_at <= ? OR user_id = ?",
                (now, user_id),
            )
            db.execute(
                "INSERT INTO invites(token_hash, name, reviewer, expires_at, user_id) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    token_hash(token),
                    user["name"],
                    user["reviewer"],
                    now + DEVICE_LINK_SECONDS,
                    user_id,
                ),
            )
        return token

    def create_login_link(self, name: str) -> str:
        with self.connect() as db:
            rows = db.execute("SELECT id FROM users WHERE name = ?", (name,)).fetchall()
        if not rows:
            raise ValueError(f"no account is named {name}")
        if len(rows) > 1:
            raise ValueError(f"{name} has {len(rows)} accounts; merge them first")
        return self.create_device_link(rows[0]["id"])

    def invite(self, token: str) -> Invite | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT name, user_id FROM invites "
                "WHERE token_hash = ? AND expires_at > ?",
                (token_hash(token), time.time()),
            ).fetchone()
        return Invite(row["name"], row["user_id"] is not None) if row else None

    def redeem_invite(self, token: str, label: str = "") -> tuple[str, User] | None:
        """Consume an invite or device link and start a session for its account."""
        now = time.time()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM invites WHERE expires_at <= ?", (now,))
            invite = db.execute(
                "SELECT * FROM invites WHERE token_hash = ?",
                (token_hash(token),),
            ).fetchone()
            if not invite:
                return None
            db.execute(
                "DELETE FROM invites WHERE token_hash = ?", (invite["token_hash"],)
            )
            if invite["user_id"] is None:
                user = User(
                    db.execute(
                        "INSERT INTO users(name, reviewer, created_at) VALUES (?, ?, ?)",
                        (invite["name"], invite["reviewer"], now),
                    ).lastrowid,
                    invite["name"],
                    bool(invite["reviewer"]),
                )
            else:
                row = db.execute(
                    "SELECT id, name, reviewer FROM users WHERE id = ?",
                    (invite["user_id"],),
                ).fetchone()
                user = User(row["id"], row["name"], bool(row["reviewer"]))
            session = secrets.token_urlsafe(32)
            db.execute(
                "INSERT INTO sessions(token_hash, user_id, expires_at, created_at, "
                "last_seen_at, label) VALUES (?, ?, ?, ?, ?, ?)",
                (token_hash(session), user.id, now + SESSION_SECONDS, now, now, label),
            )
        return session, user

    def session_for_token(self, token: str | None) -> Session | None:
        """Resolve a session cookie, sliding its expiry forward at most once a day."""
        if not token:
            return None
        now = time.time()
        with self.connect() as db:
            row = db.execute(
                """
                SELECT sessions.rowid AS session_id, sessions.expires_at,
                       users.id, users.name, users.reviewer
                FROM sessions JOIN users ON users.id = sessions.user_id
                WHERE sessions.token_hash = ? AND sessions.expires_at > ?
                """,
                (token_hash(token), now),
            ).fetchone()
            db.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            if not row:
                return None
            renewed = row["expires_at"] - now < SESSION_SECONDS - SESSION_RENEW_SECONDS
            if renewed:
                db.execute(
                    "UPDATE sessions SET expires_at = ?, last_seen_at = ? "
                    "WHERE rowid = ?",
                    (now + SESSION_SECONDS, now, row["session_id"]),
                )
        return Session(
            row["session_id"],
            User(row["id"], row["name"], bool(row["reviewer"])),
            renewed,
        )

    def user_sessions(self, user_id: int) -> list[sqlite3.Row]:
        with self.connect() as db:
            return db.execute(
                "SELECT rowid AS id, label, created_at, last_seen_at FROM sessions "
                "WHERE user_id = ? AND expires_at > ? ORDER BY last_seen_at DESC",
                (user_id, time.time()),
            ).fetchall()

    def end_session(self, user_id: int, session_id: int) -> int | None:
        """End one of user_id's sessions and return how many remain, or None."""
        with self.connect() as db:
            cursor = db.execute(
                "DELETE FROM sessions WHERE rowid = ? AND user_id = ?",
                (session_id, user_id),
            )
            if cursor.rowcount != 1:
                return None
            return db.execute(
                "SELECT count(*) FROM sessions WHERE user_id = ? AND expires_at > ?",
                (user_id, time.time()),
            ).fetchone()[0]

    def revoke_sessions(self, name: str) -> int:
        with self.connect() as db:
            cursor = db.execute(
                "DELETE FROM sessions WHERE user_id IN "
                "(SELECT id FROM users WHERE name = ?)",
                (name,),
            )
        return cursor.rowcount

    def merge_users(self, name: str) -> int:
        """Fold duplicate accounts named name into the oldest one.

        Sessions, claims, submissions and links move to the kept account, which
        keeps reviewer access if any duplicate had it. Returns the number of
        accounts removed.
        """
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT id, reviewer FROM users WHERE name = ? ORDER BY id", (name,)
            ).fetchall()
            if len(rows) < 2:
                return 0
            keep, duplicates = rows[0]["id"], [row["id"] for row in rows[1:]]
            placeholders = ", ".join("?" * len(duplicates))
            for table in ("sessions", "claims", "submissions", "invites"):
                db.execute(
                    f"UPDATE {table} SET user_id = ? WHERE user_id IN ({placeholders})",
                    (keep, *duplicates),
                )
            db.execute(
                "UPDATE users SET reviewer = ? WHERE id = ?",
                (any(row["reviewer"] for row in rows), keep),
            )
            db.execute(f"DELETE FROM users WHERE id IN ({placeholders})", duplicates)
        return len(duplicates)

    @staticmethod
    def claim_is_live(row: sqlite3.Row, now: float) -> bool:
        return (
            now - row["heartbeat_at"] < CLAIM_IDLE_SECONDS
            and now - row["claimed_at"] < CLAIM_MAX_SECONDS
        )

    def acquire_claim(
        self,
        item_id: str,
        user: User,
        discard: Callable[[str], None] | None = None,
    ) -> tuple[list[str], float]:
        now = time.time()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            target = db.execute(
                "SELECT claims.*, users.name FROM claims JOIN users ON users.id = claims.user_id WHERE item_id = ?",
                (item_id,),
            ).fetchone()
            expired = []
            if target and not self.claim_is_live(target, now):
                if discard:
                    discard(item_id)
                db.execute("DELETE FROM claims WHERE item_id = ?", (item_id,))
                target = None
                expired.append(item_id)
            if target and target["user_id"] != user.id:
                raise ClaimError(f"{target['name']} is already working on this product")
            other = db.execute(
                "SELECT * FROM claims WHERE user_id = ? AND item_id != ?",
                (user.id, item_id),
            ).fetchone()
            if other and self.claim_is_live(other, now):
                raise ClaimError(
                    "Release the current product before opening another.",
                    current_item_id=other["item_id"],
                )
            if target:
                db.execute(
                    "UPDATE claims SET heartbeat_at = ? WHERE item_id = ?",
                    (now, item_id),
                )
                claimed_at = target["claimed_at"]
            else:
                db.execute(
                    "INSERT INTO claims VALUES (?, ?, ?, ?)",
                    (item_id, user.id, now, now),
                )
                db.execute(
                    "INSERT OR REPLACE INTO item_activity VALUES (?, ?)",
                    (item_id, now),
                )
                claimed_at = now
        return expired, claimed_at + CLAIM_MAX_SECONDS

    def heartbeat(
        self,
        item_id: str,
        user: User,
        discard: Callable[[str], None] | None = None,
    ) -> float:
        now = time.time()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM claims WHERE item_id = ?", (item_id,)
            ).fetchone()
            if not row or row["user_id"] != user.id:
                raise ClaimError("this product is not claimed by your session")
            if not self.claim_is_live(row, now):
                if discard:
                    discard(item_id)
                db.execute("DELETE FROM claims WHERE item_id = ?", (item_id,))
                raise ClaimError("the claim expired; unfinished work was discarded")
            db.execute(
                "UPDATE claims SET heartbeat_at = ? WHERE item_id = ?",
                (now, item_id),
            )
            return row["claimed_at"] + CLAIM_MAX_SECONDS

    def require_claim(
        self,
        item_id: str,
        user: User,
        discard: Callable[[str], None] | None = None,
    ) -> None:
        now = time.time()
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM claims WHERE item_id = ?", (item_id,)
            ).fetchone()
            if not row or row["user_id"] != user.id or not self.claim_is_live(row, now):
                if row and not self.claim_is_live(row, now):
                    if discard:
                        discard(item_id)
                    db.execute("DELETE FROM claims WHERE item_id = ?", (item_id,))
                raise ClaimError("this product is not claimed by your session")

    def release_claims(
        self,
        user: User,
        item_id: str | None = None,
        discard: Callable[[str], None] | None = None,
    ) -> list[str]:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if item_id is None:
                rows = db.execute(
                    "SELECT item_id FROM claims WHERE user_id = ?", (user.id,)
                ).fetchall()
                db.execute("DELETE FROM claims WHERE user_id = ?", (user.id,))
            else:
                rows = db.execute(
                    "SELECT item_id FROM claims WHERE user_id = ? AND item_id = ?",
                    (user.id, item_id),
                ).fetchall()
                db.execute(
                    "DELETE FROM claims WHERE user_id = ? AND item_id = ?",
                    (user.id, item_id),
                )
            if discard:
                for row in rows:
                    discard(row["item_id"])
        return [row["item_id"] for row in rows]

    def claims(self) -> dict[str, dict]:
        now = time.time()
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT claims.*, users.name FROM claims
                JOIN users ON users.id = claims.user_id
                """
            ).fetchall()
            expired = [
                row["item_id"] for row in rows if not self.claim_is_live(row, now)
            ]
        return {
            row["item_id"]: {
                "user_id": row["user_id"],
                "name": row["name"],
                "expires_at": min(
                    row["heartbeat_at"] + CLAIM_IDLE_SECONDS,
                    row["claimed_at"] + CLAIM_MAX_SECONDS,
                ),
            }
            for row in rows
            if row["item_id"] not in expired
        }

    def item_activity(self) -> dict[str, float]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT item_id, last_opened_at FROM item_activity"
            ).fetchall()
        return {row["item_id"]: row["last_opened_at"] for row in rows}

    def count_usage(self, event: str, amount: int = 1) -> None:
        if event not in USAGE_EVENTS:
            raise ValueError(f"unknown usage event: {event}")
        day = time.strftime("%Y-%m-%d", time.gmtime())
        with self.connect() as db:
            db.execute(
                "INSERT INTO usage (day, event, count) VALUES (?, ?, ?) "
                "ON CONFLICT (day, event) DO UPDATE SET count = count + excluded.count",
                (day, event, amount),
            )

    def usage(self, days: int = 30) -> dict[str, dict[str, int]]:
        """Counts by UTC day, newest first, for the last ``days`` days."""
        since = time.strftime("%Y-%m-%d", time.gmtime(time.time() - (days - 1) * 86400))
        with self.connect() as db:
            rows = db.execute(
                "SELECT day, event, count FROM usage WHERE day >= ? ORDER BY day DESC",
                (since,),
            ).fetchall()
        result: dict[str, dict[str, int]] = {}
        for row in rows:
            result.setdefault(row["day"], {})[row["event"]] = row["count"]
        return result

    def put_submission(
        self,
        item_id: str,
        user: User,
        source: str,
        state_json: str,
        kind: str = "catalog",
    ) -> None:
        with self.connect() as db:
            db.execute(
                """
                INSERT INTO submissions(item_id, user_id, kind, source, state_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (item_id, user.id, kind, source, state_json, time.time()),
            )
            db.execute("DELETE FROM claims WHERE item_id = ?", (item_id,))

    def save_submission_revision(
        self,
        item_id: str,
        user: User,
        source: str,
        state_json: str,
        replace: bool = False,
        kind: str = "catalog",
    ) -> None:
        if not replace:
            self.put_submission(item_id, user, source, state_json, kind=kind)
            return
        if not user.reviewer:
            raise ClaimError("reviewer access required")
        with self.connect() as db:
            cursor = db.execute(
                "UPDATE submissions SET source = ?, state_json = ?, kind = ? WHERE item_id = ?",
                (source, state_json, kind, item_id),
            )
            if cursor.rowcount != 1:
                raise ClaimError("submission changed during editing")
            db.execute("DELETE FROM claims WHERE item_id = ?", (item_id,))

    def submission(self, item_id: str) -> sqlite3.Row | None:
        with self.connect() as db:
            return db.execute(
                """
                SELECT submissions.*, users.name AS user_name
                FROM submissions JOIN users ON users.id = submissions.user_id
                WHERE item_id = ?
                """,
                (item_id,),
            ).fetchone()

    def submissions(self) -> list[sqlite3.Row]:
        with self.connect() as db:
            return db.execute(
                """
                SELECT submissions.*, users.name AS user_name
                FROM submissions JOIN users ON users.id = submissions.user_id
                ORDER BY submissions.created_at
                """
            ).fetchall()

    def remove_submission(self, item_id: str) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM submissions WHERE item_id = ?", (item_id,))


class QueueError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


class PublicQueue:
    def __init__(self):
        self.lock = threading.Lock()
        self.secret = secrets.token_bytes(32)
        self.tickets: dict[str, dict] = {}
        self.order: list[str] = []
        self.active: str | None = None
        self.rates: dict[str, deque[float]] = {}
        self.archive_tokens: dict[str, dict] = {}

    def address_key(self, address: str) -> str:
        try:
            value = ipaddress.ip_address(address)
            normalized = (
                str(ipaddress.ip_network(f"{value}/64", strict=False))
                if value.version == 6
                else str(value)
            )
        except ValueError:
            normalized = "unknown"
        return hmac.new(self.secret, normalized.encode(), hashlib.sha256).hexdigest()

    def _cleanup(self, now: float) -> None:
        for key, timestamps in list(self.rates.items()):
            while timestamps and now - timestamps[0] >= RATE_SECONDS:
                timestamps.popleft()
            if not timestamps:
                del self.rates[key]
        for token, record in list(self.archive_tokens.items()):
            if record["expires_at"] <= now:
                del self.archive_tokens[token]
        expired = []
        for token, ticket in self.tickets.items():
            stale = (
                ticket["status"] != "processing"
                and now - ticket["last_seen"] >= TICKET_HEARTBEAT_SECONDS
            )
            old = now - ticket["created_at"] >= TICKET_SECONDS
            abandoned = (
                token == self.active
                and ticket["status"] == "ready"
                and now - ticket["reserved_at"] >= UPLOAD_RESERVATION_SECONDS
            )
            if stale or old or abandoned:
                expired.append(token)
        for token in expired:
            self.tickets.pop(token, None)
            if token in self.order:
                self.order.remove(token)
            if self.active == token:
                self.active = None

    def create(self, address: str) -> dict:
        now = time.time()
        key = self.address_key(address)
        with self.lock:
            self._cleanup(now)
            existing = next(
                (ticket for ticket in self.tickets.values() if ticket["key"] == key),
                None,
            )
            if existing:
                existing["last_seen"] = now
                return self._response(existing)
            timestamps = self.rates.setdefault(key, deque())
            if len(timestamps) >= RATE_COUNT:
                raise QueueError("rate limit reached; try again later", 429)
            if len(self.order) >= QUEUE_LIMIT:
                raise QueueError("the processing queue is full", 503)
            token = secrets.token_urlsafe(24)
            ticket = {
                "token": token,
                "key": key,
                "created_at": now,
                "last_seen": now,
                "status": "queued",
                "reserved_at": None,
            }
            self.tickets[token] = ticket
            self.order.append(token)
            timestamps.append(now)
            return self._response(ticket)

    def status(self, token: str, address: str) -> dict:
        now = time.time()
        key = self.address_key(address)
        with self.lock:
            self._cleanup(now)
            ticket = self.tickets.get(token)
            if not ticket or ticket["key"] != key:
                raise QueueError("queue ticket expired", 404)
            ticket["last_seen"] = now
            if self.active is None and self.order and self.order[0] == token:
                self.active = token
                ticket["status"] = "ready"
                ticket["reserved_at"] = now
            return self._response(ticket)

    def begin(self, token: str, address: str) -> None:
        now = time.time()
        key = self.address_key(address)
        with self.lock:
            self._cleanup(now)
            ticket = self.tickets.get(token)
            if (
                not ticket
                or ticket["key"] != key
                or self.active != token
                or ticket["status"] != "ready"
            ):
                raise QueueError("queue ticket is not ready", 409)
            ticket["status"] = "processing"
            ticket["last_seen"] = now

    def finish(self, token: str, address: str | None = None) -> str | None:
        with self.lock:
            self.tickets.pop(token, None)
            if token in self.order:
                self.order.remove(token)
            if self.active == token:
                self.active = None
            if address is None:
                return None
            archive_token = secrets.token_urlsafe(24)
            self.archive_tokens[archive_token] = {
                "key": self.address_key(address),
                "expires_at": time.time() + ARCHIVE_TOKEN_SECONDS,
            }
            return archive_token

    def consume_archive(self, token: str, address: str) -> None:
        now = time.time()
        key = self.address_key(address)
        with self.lock:
            self._cleanup(now)
            record = self.archive_tokens.pop(token, None)
            if not record or record["key"] != key:
                raise QueueError("background-removal proof expired", 403)

    def _response(self, ticket: dict) -> dict:
        return {
            "ticket": ticket["token"],
            "status": ticket["status"],
            "position": self.order.index(ticket["token"]) + 1,
            "expires_in": max(
                0, round(TICKET_SECONDS - (time.time() - ticket["created_at"]))
            ),
        }
