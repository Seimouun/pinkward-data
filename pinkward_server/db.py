"""SQLite für Konten, Sitzungen, Freundschaften und KI-Analysen.

Eine Datei im Volume, ein Prozess (uvicorn mit einem Worker); die Abfragen sind klein, darum synchron mit Lock.
PUUIDs bleiben hier auf dem Server, nach außen gehen nur Riot-IDs (Name#Tag).
"""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    puuid TEXT PRIMARY KEY,
    game_name TEXT NOT NULL,
    tag_line TEXT NOT NULL,
    name_key TEXT NOT NULL,
    platform TEXT NOT NULL,
    show_in_lobby INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    last_seen REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'offline',
    champion_id INTEGER,
    queue_id INTEGER
);
CREATE INDEX IF NOT EXISTS accounts_name ON accounts(name_key);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    puuid TEXT NOT NULL REFERENCES accounts(puuid) ON DELETE CASCADE,
    created_at REAL NOT NULL,
    last_used REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS challenges (
    id TEXT PRIMARY KEY,
    puuid TEXT NOT NULL,
    game_name TEXT NOT NULL,
    tag_line TEXT NOT NULL,
    platform TEXT NOT NULL,
    icon_id INTEGER NOT NULL,
    expires_at REAL NOT NULL
);

-- Eine Zeile je Anfrage; angenommen = status 'accepted'
CREATE TABLE IF NOT EXISTS friendships (
    requester TEXT NOT NULL REFERENCES accounts(puuid) ON DELETE CASCADE,
    addressee TEXT NOT NULL REFERENCES accounts(puuid) ON DELETE CASCADE,
    status TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (requester, addressee)
);

CREATE TABLE IF NOT EXISTS analyses (
    key TEXT PRIMARY KEY,
    result TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_usage (
    puuid TEXT NOT NULL,
    day TEXT NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (puuid, day)
);
"""

#: So lange gilt jemand nach dem letzten Lebenszeichen als online (die App meldet sich alle 30 s).
ONLINE_SECONDS = 90


def name_key(game_name: str, tag_line: str) -> str:
    """Riot-IDs sind ohne Groß/klein eindeutig."""
    return f"{game_name.strip().casefold()}#{tag_line.strip().casefold()}"


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class Account:
    puuid: str
    game_name: str
    tag_line: str
    platform: str
    show_in_lobby: bool
    last_seen: float
    status: str
    champion_id: int | None
    queue_id: int | None

    @property
    def riot_id(self) -> dict:
        return {"gameName": self.game_name, "tagLine": self.tag_line}

    def online(self, now: float) -> bool:
        return now - self.last_seen < ONLINE_SECONDS


class Database:
    def __init__(self, path: str | Path):
        self.con = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA foreign_keys = ON")
        self.con.execute("PRAGMA journal_mode = WAL")
        self.con.executescript(SCHEMA)
        self.lock = threading.Lock()

    def _all(self, sql: str, *args) -> list[sqlite3.Row]:
        with self.lock:
            return self.con.execute(sql, args).fetchall()

    def _one(self, sql: str, *args) -> sqlite3.Row | None:
        with self.lock:
            return self.con.execute(sql, args).fetchone()

    def _run(self, sql: str, *args) -> int:
        with self.lock:
            return self.con.execute(sql, args).rowcount

    @staticmethod
    def _account(row: sqlite3.Row | None) -> Account | None:
        if row is None:
            return None
        return Account(
            puuid=row["puuid"],
            game_name=row["game_name"],
            tag_line=row["tag_line"],
            platform=row["platform"],
            show_in_lobby=bool(row["show_in_lobby"]),
            last_seen=row["last_seen"],
            status=row["status"],
            champion_id=row["champion_id"],
            queue_id=row["queue_id"],
        )

    # Konten und Sitzungen

    def upsert_account(self, puuid: str, game_name: str, tag_line: str, platform: str) -> None:
        now = time.time()
        self._run(
            """INSERT INTO accounts (puuid, game_name, tag_line, name_key, platform, created_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(puuid) DO UPDATE SET game_name = excluded.game_name, tag_line = excluded.tag_line,
                   name_key = excluded.name_key, platform = excluded.platform""",
            puuid, game_name, tag_line, name_key(game_name, tag_line), platform, now,
        )
        # Riot-IDs lassen sich ändern; ein anderes Konto mit dem alten Namen gibt ihn frei.
        self._run(
            "UPDATE accounts SET name_key = '' WHERE name_key = ? AND puuid != ?", name_key(game_name, tag_line), puuid
        )

    def account(self, puuid: str) -> Account | None:
        return self._account(self._one("SELECT * FROM accounts WHERE puuid = ?", puuid))

    def account_by_name(self, game_name: str, tag_line: str) -> Account | None:
        key = name_key(game_name, tag_line)
        return self._account(self._one("SELECT * FROM accounts WHERE name_key = ?", key)) if key != "#" else None

    def create_session(self, puuid: str) -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        self._run("INSERT INTO sessions VALUES (?, ?, ?, ?)", hash_token(token), puuid, now, now)
        return token

    def session_account(self, token: str) -> Account | None:
        row = self._one(
            "SELECT a.* FROM sessions s JOIN accounts a ON a.puuid = s.puuid WHERE s.token_hash = ?", hash_token(token)
        )
        if row is not None:
            self._run("UPDATE sessions SET last_used = ? WHERE token_hash = ?", time.time(), hash_token(token))
        return self._account(row)

    def delete_session(self, token: str) -> None:
        self._run("DELETE FROM sessions WHERE token_hash = ?", hash_token(token))

    def delete_account(self, puuid: str) -> None:
        """Konto samt Sitzungen, Freundschaften, offenen Anmeldungen und KI-Zählern entfernen (Recht auf Löschung)."""
        with self.lock:
            self.con.execute("BEGIN")
            try:
                for sql in (
                    "DELETE FROM sessions WHERE puuid = ?",
                    "DELETE FROM friendships WHERE requester = ? OR addressee = ?",
                    "DELETE FROM challenges WHERE puuid = ?",
                    "DELETE FROM ai_usage WHERE puuid = ?",
                    "DELETE FROM accounts WHERE puuid = ?",
                ):
                    self.con.execute(sql, (puuid,) * sql.count("?"))
                self.con.execute("COMMIT")
            except Exception:
                self.con.execute("ROLLBACK")
                raise

    def set_show_in_lobby(self, puuid: str, show: bool) -> None:
        self._run("UPDATE accounts SET show_in_lobby = ? WHERE puuid = ?", int(show), puuid)

    def set_presence(self, puuid: str, status: str, champion_id: int | None, queue_id: int | None) -> None:
        self._run(
            "UPDATE accounts SET last_seen = ?, status = ?, champion_id = ?, queue_id = ? WHERE puuid = ?",
            time.time(), status, champion_id, queue_id, puuid,
        )

    def go_offline(self, puuid: str) -> None:
        self._run("UPDATE accounts SET last_seen = 0, status = 'offline' WHERE puuid = ?", puuid)

    # Anmeldung per Profil-Icon

    def create_challenge(self, puuid: str, game_name: str, tag_line: str, platform: str, icon_id: int, ttl: float) -> tuple[str, float]:
        challenge_id = secrets.token_urlsafe(16)
        expires = time.time() + ttl
        self._run("DELETE FROM challenges WHERE expires_at < ? OR puuid = ?", time.time(), puuid)
        self._run(
            "INSERT INTO challenges VALUES (?, ?, ?, ?, ?, ?, ?)",
            challenge_id, puuid, game_name, tag_line, platform, icon_id, expires,
        )
        return challenge_id, expires

    def challenge(self, challenge_id: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM challenges WHERE id = ? AND expires_at >= ?", challenge_id, time.time())

    def delete_challenge(self, challenge_id: str) -> None:
        self._run("DELETE FROM challenges WHERE id = ?", challenge_id)

    # Freunde

    def friendship(self, a: str, b: str) -> sqlite3.Row | None:
        return self._one(
            "SELECT * FROM friendships WHERE (requester = ? AND addressee = ?) OR (requester = ? AND addressee = ?)",
            a, b, b, a,
        )

    def request_friend(self, requester: str, addressee: str) -> str:
        """Legt eine Anfrage an; liegt schon eine Anfrage in die andere Richtung, sind beide sofort Freunde."""
        existing = self.friendship(requester, addressee)
        if existing is None:
            self._run("INSERT INTO friendships VALUES (?, ?, 'pending', ?)", requester, addressee, time.time())
            return "pending"
        if existing["status"] == "pending" and existing["requester"] == addressee:
            self._run(
                "UPDATE friendships SET status = 'accepted' WHERE requester = ? AND addressee = ?", addressee, requester
            )
            return "accepted"
        return existing["status"]

    def accept_friend(self, addressee: str, requester: str) -> bool:
        return (
            self._run(
                "UPDATE friendships SET status = 'accepted' WHERE requester = ? AND addressee = ? AND status = 'pending'",
                requester, addressee,
            )
            > 0
        )

    def remove_friend(self, a: str, b: str) -> bool:
        return (
            self._run(
                "DELETE FROM friendships WHERE (requester = ? AND addressee = ?) OR (requester = ? AND addressee = ?)",
                a, b, b, a,
            )
            > 0
        )

    def friend_rows(self, puuid: str) -> list[tuple[str, Account]]:
        """(Art, Konto) mit Art = friend | incoming | outgoing."""
        rows = self._all(
            """SELECT f.status AS friendship, f.requester AS requested_by, a.* FROM friendships f
               JOIN accounts a ON a.puuid = CASE WHEN f.requester = ? THEN f.addressee ELSE f.requester END
               WHERE f.requester = ? OR f.addressee = ?""",
            puuid, puuid, puuid,
        )
        result = []
        for row in rows:
            kind = "friend" if row["friendship"] == "accepted" else ("outgoing" if row["requested_by"] == puuid else "incoming")
            result.append((kind, self._account(row)))
        return result

    # KI

    def analysis(self, key: str) -> str | None:
        row = self._one("SELECT result FROM analyses WHERE key = ?", key)
        return row["result"] if row else None

    def store_analysis(self, key: str, result: str) -> None:
        self._run("INSERT OR REPLACE INTO analyses VALUES (?, ?, ?)", key, result, time.time())
        # Analysen sind nur während des Spiels interessant
        self._run("DELETE FROM analyses WHERE created_at < ?", time.time() - 2 * 86400)

    def ai_count(self, day: str, puuid: str | None = None) -> int:
        if puuid is None:
            row = self._one("SELECT COALESCE(SUM(count), 0) AS n FROM ai_usage WHERE day = ?", day)
        else:
            row = self._one("SELECT COALESCE(SUM(count), 0) AS n FROM ai_usage WHERE day = ? AND puuid = ?", day, puuid)
        return int(row["n"]) if row else 0

    def count_ai(self, puuid: str, day: str) -> None:
        self._run(
            "INSERT INTO ai_usage VALUES (?, ?, 1) ON CONFLICT(puuid, day) DO UPDATE SET count = count + 1", puuid, day
        )
