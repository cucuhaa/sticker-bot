import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path


class Packs:
    def __init__(self, path, bot_id):
        self.path = Path(path)
        self.bot_id = bot_id

    def _query(self, op, uid, kind, pack_id, name, title):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if op == "init":
                db.executescript("""
                    PRAGMA journal_mode=WAL;
                    BEGIN IMMEDIATE;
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
