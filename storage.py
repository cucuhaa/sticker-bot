import asyncio
import hashlib
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path


class Packs:
    def __init__(self, path, bot_id, admin_id=None):
        self.path = Path(path)
        self.bot_id = bot_id
        self.admin_id = admin_id

    def _query(self, op, uid, kind, pack_id, name, title):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if op == "init":
                db.executescript("""
                    PRAGMA journal_mode=WAL;
                    BEGIN IMMEDIATE;
                    CREATE TABLE IF NOT EXISTS invitations (
                        bot INTEGER NOT NULL, digest BLOB NOT NULL,
                        PRIMARY KEY(bot,digest)
                    );
                    CREATE TABLE IF NOT EXISTS members (
                        bot INTEGER NOT NULL, uid INTEGER NOT NULL,
                        mode TEXT NOT NULL DEFAULT 'ask' CHECK(mode IN ('ask','trim','speed')),
                        crush TEXT NOT NULL DEFAULT 'ask' CHECK(crush IN ('ask','always')),
                        PRIMARY KEY(bot,uid)
                    );
                    CREATE TABLE IF NOT EXISTS clips (
                        bot INTEGER NOT NULL, video TEXT NOT NULL, file_id TEXT NOT NULL,
                        saved INTEGER NOT NULL, PRIMARY KEY(bot,video)
                    );
                    CREATE TABLE IF NOT EXISTS users (
                        bot INTEGER NOT NULL, uid INTEGER NOT NULL, PRIMARY KEY(bot,uid)
                    );
                    CREATE TABLE IF NOT EXISTS packs (
                        id INTEGER PRIMARY KEY,
                        bot INTEGER NOT NULL, uid INTEGER NOT NULL,
                        kind TEXT NOT NULL CHECK(kind IN ('static','video')),
                        name TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
                        selected INTEGER NOT NULL DEFAULT 0,
                        FOREIGN KEY(bot,uid) REFERENCES users(bot,uid)
                    );
                    CREATE INDEX IF NOT EXISTS by_owner ON packs(bot,uid);
                    -- Раньше выбирался набор каждого формата. Оставляем более новый из них.
                    UPDATE packs SET selected=0 WHERE selected=1 AND id NOT IN (
                        SELECT MAX(id) FROM packs WHERE selected=1 GROUP BY bot,uid
                    );
                    DROP INDEX IF EXISTS current_pack;
                    CREATE UNIQUE INDEX IF NOT EXISTS selected_per_owner
                        ON packs(bot,uid) WHERE selected=1;
                    COMMIT;
                """)
                if "crush" not in {row[1] for row in db.execute("PRAGMA table_info(members)")}:
                    db.execute(
                        "ALTER TABLE members ADD COLUMN crush TEXT NOT NULL DEFAULT 'ask' "
                        "CHECK(crush IN ('ask','always'))"
                    )
                if self.admin_id:
                    db.execute("INSERT OR IGNORE INTO members(bot,uid) VALUES (?,?)",
                               (self.bot_id, self.admin_id))
                return
            owner = (self.bot_id, uid)
            db.execute("INSERT OR IGNORE INTO users VALUES (?,?)", owner)
            if op == "list":
                rows = db.execute(
                    """SELECT * FROM packs WHERE bot=? AND uid=?
                    ORDER BY selected DESC, id DESC""",
                    owner,
                )
                return [dict(row) for row in rows]
            if op == "create":
                # Для совместимости с прежними базами храним формат первого стикера.
                pack_id = db.execute(
                    """INSERT INTO packs(bot,uid,kind,name,title)
                    VALUES (?,?,?,?,?)""",
                    (*owner, kind, name, title),
                ).lastrowid
            row = db.execute(
                "SELECT * FROM packs WHERE bot=? AND uid=? AND id=?",
                (*owner, pack_id),
            ).fetchone()
            if row is None:
                return None
            if op in ("create", "select"):
                db.execute(
                    "UPDATE packs SET selected=0 WHERE bot=? AND uid=? AND selected=1",
                    owner,
                )
                db.execute("UPDATE packs SET selected=1 WHERE id=?", (pack_id,))
            return dict(row) | {"selected": 1 if op in ("create", "select") else row["selected"]}

    async def query(self, op, uid=0, *, kind=None, pack_id=None, name=None, title=None):
        return await asyncio.to_thread(self._query, op, uid, kind, pack_id, name, title)

    async def current(self, uid):
        rows = await self.query("list", uid)
        return next((p for p in rows if p["selected"]), None)

    def _account(self, op, uid, value):
        owner = (self.bot_id, uid)
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            if op in ("mode", "crush", "crush_mode"):
                column = "mode" if op == "mode" else "crush"
                row = db.execute(
                    f"SELECT {column} FROM members WHERE bot=? AND uid=?", owner
                ).fetchone()
                return row[0] if row else None
            if op in ("setting", "crush_setting"):
                column = "mode" if op == "setting" else "crush"
                db.execute(f"UPDATE members SET {column}=? WHERE bot=? AND uid=?", (value, *owner))
                return
            if op in ("invite", "revoke", "members") and uid != self.admin_id:
                raise PermissionError
            if op == "invite":
                key = "SB-" + secrets.token_urlsafe(18)
                db.execute("INSERT INTO invitations VALUES (?,?)",
                           (self.bot_id, hashlib.sha256(key.encode()).digest()))
                return key
            if op == "redeem":
                used = db.execute("DELETE FROM invitations WHERE bot=? AND digest=?",
                                  (self.bot_id, hashlib.sha256(value.encode()).digest()))
                if used.rowcount != 1:
                    return False
                db.execute("INSERT INTO members(bot,uid) VALUES (?,?)", owner)
                return True
            if op == "members":
                return [r[0] for r in db.execute(
                    "SELECT uid FROM members WHERE bot=? AND uid<>? ORDER BY rowid DESC LIMIT 100",
                    owner)]
            if op == "revoke":
                return db.execute("DELETE FROM members WHERE bot=? AND uid=? AND uid<>?",
                                  (self.bot_id, value, self.admin_id)).rowcount == 1
            raise ValueError(op)

    async def account(self, op, uid, value=None):
        return await asyncio.to_thread(self._account, op, uid, value)

    def _clip(self, video, file_id):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            if file_id is not None:
                db.execute("DELETE FROM clips WHERE saved < unixepoch()-86400")
                db.execute("INSERT OR REPLACE INTO clips VALUES (?,?,?,unixepoch())",
                           (self.bot_id, video, file_id))
            row = db.execute(
                "SELECT file_id FROM clips WHERE bot=? AND video=? AND saved >= unixepoch()-86400",
                (self.bot_id, video)).fetchone()
            return row[0] if row else None

    async def clip(self, video, file_id=None):
        return await asyncio.to_thread(self._clip, video, file_id)
