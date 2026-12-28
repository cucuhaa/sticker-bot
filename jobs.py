"""Ограничения для одного процесса polling. Все изменения очереди идут в одном event loop."""

import asyncio
import secrets
import tempfile
from contextlib import asynccontextmanager

from media import Problem


class Jobs:
    def __init__(self):
        self.stickers = asyncio.Lock()
        self.clips = asyncio.Lock()
        self.waiting = 0
        self.busy = set()
        self.pending = {}
        self.albums = {}
        self.inline_links = {}

    def remember_link(self, uid, url):
        # В deep link передаётся только одноразовый идентификатор, без cookies и URL CDN.
        self.pop_link(uid)
        code = "tt_" + secrets.token_urlsafe(12)
        timer = asyncio.get_running_loop().call_later(600, self.pop_link, uid)
        self.inline_links[uid] = (code, url, timer)
        return code

    def pop_link(self, uid, code=None):
        entry = self.inline_links.get(uid)
        if entry and (code is None or entry[0] == code):
            self.inline_links.pop(uid)
            entry[2].cancel()
            return entry[1]

    async def collect(self, key):
        # Telegram передаёт части альбома отдельными обновлениями без счётчика.
        parts = self.albums[key]
        for _ in range(4):
            count = len(parts)
            if count >= 10:
                break
            await asyncio.sleep(1)
            if len(parts) == count:
                break
        return [parts[i] for i in sorted(parts)]

    @asynccontextmanager
    async def slot(self, lane, status=None):
        if lane.locked() and (self.waiting >= 10 or status is None):
            raise Problem("Очередь занята. Попробуйте чуть позже.")
        if lane.locked():
            self.waiting += 1
            try:
                await status.edit_text(f"В очереди перед вами задач: {self.waiting}. Подождите…")
                await lane.acquire()
            finally:
                self.waiting -= 1
        else:
            await lane.acquire()
        try:
            yield
        finally:
            lane.release()

    def discard(self, uid):
        entry = self.pending.pop(uid, None)
        if entry:
            folder, timer = entry
            timer.cancel()
            folder.cleanup()

    def keep(self, uid, folder):
        self.discard(uid)
        if len(self.pending) >= 10:
            self.discard(next(iter(self.pending)))
        timer = asyncio.get_running_loop().call_later(120, self.discard, uid)
        self.pending[uid] = (folder, timer)

    def take(self, uid):
        entry = self.pending.pop(uid, None)
        if not entry:
            return tempfile.TemporaryDirectory(prefix="sticker-")
        folder, timer = entry
        timer.cancel()
        return folder

    def close(self):
        for uid in list(self.pending):
            self.discard(uid)
        for uid in list(self.inline_links):
            self.pop_link(uid)
