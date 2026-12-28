"""Проверка настоящего диспетчера Aiogram с локальным транспортом."""

import asyncio
import importlib.util
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from PIL import Image

if importlib.util.find_spec("aiogram") is None:
    raise unittest.SkipTest("aiogram")

from aiogram import Bot, Dispatcher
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
        self.downloads = 0

    async def download(self, file, destination, **kwargs):
        self.downloads += 1
        Image.new("RGB", (480, 320), "red").save(destination, "JPEG")

    async def __call__(self, method, request_timeout=None):
        self.calls.append(method)
        name = method.__api_method__
        if name == "getMe":
            return User(id=self.id, is_bot=True, first_name="Тест", username="DemoBot")
        if name in ("answerInlineQuery", "createNewStickerSet", "addStickerToSet", "answerCallbackQuery", "deleteMessage"):
            return True
        msg = base_message(method.chat_id)
        if name == "sendVideo":
            msg["video"] = {"file_id": "tt", "file_unique_id": "tt1", "duration": 30,
                            "width": 720, "height": 1280}
        elif name == "sendSticker":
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
    async def test_partial_album_retry(self):
        message = AsyncMock()
        state = AsyncMock()
        ready = [{"sticker": str(i), "kind": "static"} for i in range(3)]
        pack = {"id": 5, "title": "Фото", "name": "my_by_test"}
        message.bot.add_sticker_to_set.side_effect = [
            True, bot.TelegramBadRequest(method=None, message="sticker invalid"), True
        ]
        await bot.add_ready(message, state, {"ready": ready}, pack)
        pending = state.set_data.await_args.args[0]
        self.assertEqual(pending["ready"], [ready[1]])
        self.assertEqual(pending["pack_id"], pack["id"])
        message.bot.add_sticker_to_set.side_effect = [True]
        await bot.add_ready(message, state, pending, pack)
        state.clear.assert_awaited_once()

    async def test_photo_create_add(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        client = LocalBot()
        self.addAsyncCleanup(client.session.close)
        db = Packs(Path(tmp.name) / "test.db", client.id, admin_id=42)
        await db.query("init")
        dp = Dispatcher()
        dp.include_router(bot.router)
        uid = 42
        jobs = bot.Jobs()
        self.addCleanup(jobs.close)

        async def submit(action=None, inline=None, **fields):
            update = {"update_id": len(client.calls) + 1}
            msg = base_message(uid)
            if inline is not None:
                update["inline_query"] = {"id": "test", "from": msg["from"], "query": inline, "offset": ""}
            elif action is None:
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

        def action(prompt, key):
            return next(row[0].callback_data for row in prompt.reply_markup.inline_keyboard
                        if row[0].callback_data.endswith(":" + key))

        photo = [{"file_id": "src", "file_unique_id": "s", "width": 480, "height": 320}]
        key = (await submit(text="/key")).text
        self.assertTrue(key.startswith("SB-"))
        uid = 50
        self.assertEqual((await submit(photo=photo)).text, bot.PROMPT)
        self.assertTrue((await submit("fake:add")).show_alert)
        query = await submit(inline="https://vm.tiktok.com/12345/")
        self.assertEqual(query.results, [])
        self.assertTrue(query.is_personal)
        self.assertIn("Доступ открыт", (await submit(text=key)).text)
        self.assertIn("владельцу", (await submit(text="/key")).text)
        uid = 51
        self.assertIn("использован", (await submit(text=key)).text)
        uid = 42
        await submit(text="/revoke 50")
        self.assertIsNone(await db.account("mode", 50))
        first = await submit(photo=photo)
        fit, square = action(first, "fit"), action(first, "square")
        self.assertIn("Жмых", first.reply_markup.inline_keyboard[2][0].text)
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
        with patch("bot.convert", return_value=Path(tmp.name) / "clip.webm") as cv:
            prompt = await submit(video=video)
            cv.assert_not_called()
            menu = await submit(action(prompt, "crush"))
            self.assertTrue(cv.call_args.kwargs["crush"])
            self.assertFalse(cv.call_args.args[1])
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
        before = client.downloads
        self.assertIn(
            f"{bot.MAX_SECONDS} секунд",
            (await submit(video=video | {"duration": bot.MAX_SECONDS + 1})).text,
        )
        self.assertEqual(client.downloads, before)
        with patch("bot.convert", side_effect=[bot.ChooseMode(7.5), Path(tmp.name) / "clip.webm"]) as cv:
            options = await submit(video=video | {"duration": 7})
            prompt = await submit(action(options, "crush_square"))
            self.assertIn("7,5", prompt.text)
            speed_button = prompt.reply_markup.inline_keyboard[1][0]
            self.assertIn("2,5", speed_button.text)
            await submit(speed_button.callback_data)
            self.assertEqual(cv.call_args.args[-1], "speed")
            for call in cv.call_args_list:
                self.assertTrue(call.args[1] and call.kwargs["crush"])
            self.assertEqual(client.downloads, before + 1)
            self.assertFalse(jobs.pending)
        prefs = await submit(text="/settings")
        await submit(prefs.reply_markup.inline_keyboard[1][0].callback_data)
        self.assertEqual(await db.account("mode", uid), "trim")
        with patch("bot.convert", return_value=Path(tmp.name) / "clip.webm") as cv:
            options = await submit(video=video | {"duration": 8})
            await submit(action(options, "fit"))
            self.assertEqual(cv.call_args.args[-1], "trim")
            self.assertFalse(cv.call_args.kwargs["crush"])
        link = "https://vm.tiktok.com/12345/"
        clip = bot.tiktok.Clip("123", "https://v.tiktok.com/a.mp4", "https://v.tiktok.com/a.jpg", 100)
        with patch("bot.tiktok.resolve", return_value=clip), patch("bot.tiktok.download") as dl:
            inline = await submit(inline=link)
            self.assertEqual(inline.results[0].video_url, clip.url)
            self.assertTrue(inline.is_personal)
            with patch.object(bot.tiktok.Clip, "needs_session", return_value=True):
                button = (await submit(inline=link)).button
                self.assertTrue(button.start_parameter.startswith("tt_"))
                self.assertIsNone(jobs.pop_link(99, button.start_parameter))
                await submit(text="/start " + button.start_parameter)
                self.assertIsNone(jobs.pop_link(uid, button.start_parameter))
            await submit(text=link)
            dl.assert_called_once()
            self.assertEqual((await submit(inline=link)).results[0].video_file_id, "tt")
        # Альбом приходит несколькими обновлениями в произвольном порядке.
        await db.account("setting", uid, "ask")
        before = client.downloads
        real_convert = bot.convert

        def fake_video(src, square, mode, *, crush):
            self.assertTrue(square and crush)
            if client.downloads == before + 1:
                return real_convert(src, square, crush=crush)
            if mode == "ask":
                raise bot.ChooseMode(7.5)
            return src.parent / "clip.webm"

        with patch("bot.convert", side_effect=fake_video):
            await asyncio.gather(
                submit(media_group_id="g1", message_id=13, video=video | {"duration": 8}),
                submit(media_group_id="g1", message_id=11, photo=photo),
                submit(media_group_id="g1", message_id=12,
                       video=video | {"duration": bot.MAX_SECONDS + 1}),
                submit(media_group_id="g1", message_id=14, video=video | {"duration": 6}),
            )
            options = client.calls[-1]
            self.assertIn("Получил 4 файла", options.text)
            self.assertEqual(client.downloads, before)
            prompt = await submit(action(options, "crush_square"))
            self.assertIn("№3", prompt.text)
            done = await submit(prompt.reply_markup.inline_keyboard[1][0].callback_data)
        self.assertIn("Готово 3 из 4", done.text)
        self.assertIn("№2", done.text)
        self.assertEqual(client.downloads - before, 3)
        self.assertFalse(jobs.pending or jobs.albums or jobs.busy)
        listing = await submit(text="/packs")
        menu = await submit(listing.reply_markup.inline_keyboard[0][0].callback_data)
        self.assertIn("Добавить все (3)", menu.reply_markup.inline_keyboard[0][0].text)
        await submit(menu.reply_markup.inline_keyboard[0][0].callback_data)
        additions = [c for c in client.calls if c.__api_method__ == "addStickerToSet"][-3:]
        self.assertEqual([a.sticker.format for a in additions], ["static", "video", "video"])
        self.assertTrue(all(a.name == other["name"] for a in additions))
        await asyncio.gather(*(submit(media_group_id="g2", message_id=i, photo=photo) for i in [20, 21]))
        menu = await submit(action(client.calls[-1], "fit"))
        self.assertEqual(client.saved_size, (512, 341))
        await submit(menu.reply_markup.inline_keyboard[2][0].callback_data)
        await submit(text="Альбом")
        created = [c for c in client.calls if c.__api_method__ == "createNewStickerSet"][-1]
        self.assertEqual(len(created.stickers), 2)
        before = client.downloads
        await asyncio.gather(*(submit(media_group_id="g3", message_id=i, photo=photo) for i in range(10)))
        options = client.calls[-1]
        self.assertIn("Получил 10 файлов. Сохранить пропорции?", options.text)
        await submit(action(options, "cancel"))
        self.assertTrue((await submit(action(options, "crush"))).show_alert)
        self.assertEqual(client.downloads, before)
        self.assertFalse(
            any(
                Path(c.sticker.path).exists() for c in client.calls if c.__api_method__ == "sendSticker"
            )
        )
        prefs = await submit(text="/settings")
        labels = [row[0].text for row in prefs.reply_markup.inline_keyboard]
        self.assertTrue(any("Спрашивать всегда" in label for label in labels))
        self.assertTrue(any("Шакалить всегда" in label for label in labels))
        await submit(action(prefs, "crush:always"))
        self.assertEqual(await db.account("crush", uid), "always")
        calls = []
        real_convert = bot.convert

        def spy(src, square, mode, *, crush):
            calls.append((square, crush, mode))
            return real_convert(src, square, mode, crush=crush)

        with patch("bot.convert", side_effect=spy):
            menu = await submit(photo=photo)
        self.assertEqual(calls, [(False, True, "ask")])
        self.assertEqual(client.saved_size, (512, 341))
        self.assertIn("Выбран набор «Альбом»", menu.text)
        self.assertNotIn("Сохранить пропорции", menu.text)
