"""Ограничения для одного процесса polling. Все изменения очереди идут в одном event loop."""

import asyncio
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
