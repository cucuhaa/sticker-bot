"""Проверка настоящего диспетчера Aiogram с локальным транспортом."""

import asyncio
import importlib.util
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

if importlib.util.find_spec("aiogram") is None:
    raise unittest.SkipTest("aiogram")

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import Message, User

import bot
from storage import Packs


def base_message(uid):
    return {
        "message_id": 10,
        "date": 1700000000,
        "chat": {"type": "private", "id": uid},
        "from": {"id": uid, "is_bot": False, "first_name": "Тест"},
    }


class LocalBot(Bot):
    def __init__(self):
        super().__init__("123456:" + secrets.token_urlsafe(30))
        self.calls = []
        self.saved_size = None

    async def download(self, file, destination, **kwargs):
        Image.new("RGB", (480, 320), "red").save(destination, "JPEG")

    async def __call__(self, method, request_timeout=None):
        self.calls.append(method)
        name = method.__api_method__
        if name == "getMe":
            return User(id=self.id, is_bot=True, first_name="Тест", username="DemoBot")
        if name in ("createNewStickerSet", "addStickerToSet", "answerCallbackQuery", "deleteMessage"):
            return True
        msg = base_message(method.chat_id)
        if name == "sendSticker":
            video = Path(method.sticker.path).suffix == ".webm"
            if not video:
                with Image.open(method.sticker.path) as im:
                    self.saved_size = im.size
            msg["sticker"] = {
                "file_id": "movie" if video else "result",
                "file_unique_id": "r",
                "type": "regular",
                "width": 512,
                "height": 512,
                "is_animated": False,
                "is_video": video,
            }
        elif name in ("editMessageText", "sendMessage"):
            msg["text"] = method.text
        else:
            raise AssertionError(name)
        return Message.model_validate(msg, context={"bot": self})


class Conversation(unittest.IsolatedAsyncioTestCase):
    async def test_photo_create_add(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        client = LocalBot()
        self.addAsyncCleanup(client.session.close)
        db = Packs(Path(tmp.name) / "test.db", client.id)
        await db.query("init")
        dp = Dispatcher(events_isolation=SimpleEventIsolation())
        dp.include_router(bot.router)
        uid = 42
        jobs = asyncio.Semaphore(2)

        async def submit(action=None, **fields):
            update = {"update_id": len(client.calls) + 1}
            msg = base_message(uid)
            if action is None:
                update["message"] = msg | fields
            else:
                update["callback_query"] = {
                    "id": "test",
                    "from": msg["from"],
                    "chat_instance": "chat",
                    "message": msg,
                    "data": action,
                }
            await dp.feed_raw_update(client, update, db=db, jobs=jobs)
            return client.calls[-1]

        photo = [{"file_id": "src", "file_unique_id": "s", "width": 480, "height": 320}]
        first = await submit(photo=photo)
        fit, square, _ = [row[0].callback_data for row in first.reply_markup.inline_keyboard]
        menu = await submit(square)
        self.assertEqual(client.saved_size, (512, 512))
        self.assertEqual(len(menu.reply_markup.inline_keyboard), 5)
        await submit(menu.reply_markup.inline_keyboard[2][0].callback_data)
        done = await submit(text="Летние фото")
        saved = await db.current(uid)
        self.assertEqual(saved["title"], "Летние фото")
        self.assertTrue(done.reply_markup.inline_keyboard[0][0].url.endswith(saved["name"]))
        stale = await submit(fit)
        self.assertTrue(stale.show_alert)
        first = await submit(photo=photo)
        menu = await submit(first.reply_markup.inline_keyboard[0][0].callback_data)
        self.assertEqual(client.saved_size, (512, 341))
        await submit(menu.reply_markup.inline_keyboard[0][0].callback_data)
        additions = [c for c in client.calls if c.__api_method__ == "addStickerToSet"]
        self.assertEqual(len(additions), 1)
        self.assertEqual(additions[0].name, saved["name"])
        self.assertEqual(additions[0].sticker.sticker, "result")
        video = {"file_id": "v", "file_unique_id": "v1", "width": 512, "height": 512, "duration": 2}
        with patch("bot.convert", return_value=Path(tmp.name) / "clip.webm"):
            menu = await submit(video=video)
        self.assertIn(saved["title"], menu.text)
        listing = await submit(text="/packs")
        choice = listing.reply_markup.inline_keyboard[0][0]
        self.assertEqual(choice.text, "✓ Летние фото")
        menu = await submit(choice.callback_data)
        await submit(menu.reply_markup.inline_keyboard[0][0].callback_data)
        added = [c for c in client.calls if c.__api_method__ == "addStickerToSet"][-1]
        self.assertEqual(added.name, saved["name"])
        self.assertEqual(added.sticker.sticker, "movie")
        self.assertEqual(added.sticker.format, "video")

        other = await db.query("create", uid, kind="video", name="clips", title="Ролики")
        first = await submit(photo=photo)
        menu = await submit(first.reply_markup.inline_keyboard[0][0].callback_data)
        self.assertIn(other["title"], menu.text)
        await submit(menu.reply_markup.inline_keyboard[0][0].callback_data)
        added = [c for c in client.calls if c.__api_method__ == "addStickerToSet"][-1]
        self.assertEqual(added.name, other["name"])
        self.assertEqual(added.sticker.format, "static")
        self.assertFalse(
            any(
                Path(c.sticker.path).exists() for c in client.calls if c.__api_method__ == "sendSticker"
            )
        )
