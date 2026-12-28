import asyncio
import json
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import unittest
from email.message import Message
from fractions import Fraction
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from jobs import Jobs

from PIL import Image, ImageChops, ImageStat

import media
import tiktok
from storage import Packs

HAS_VIDEO = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


class Files(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "input.bin"

    def test_sizes_and_alpha(self):
        im = Image.new("RGBA", (240, 120), (22, 111, 77, 100))
        im.save(self.src, "PNG")
        for square, size in [(False, (512, 256)), (True, (512, 512))]:
            out = media.convert(self.src, square)
            self.assertLessEqual(out.stat().st_size, media.MAX_IMAGE)
            with Image.open(out) as result:
                self.assertEqual(result.format, "WEBP")
                self.assertEqual(result.size, size)
                self.assertEqual(result.getpixel((1, 1))[3], 100)

    def test_exif(self):
        obj = Image.new("RGB", (800, 600), "orange")
        exif = obj.getexif()
        exif[274] = 6
        obj.save(self.src, "JPEG", exif=exif)
        with Image.open(media.convert(self.src)) as result:
            self.assertEqual(result.size, (384, 512))

    def test_crush_photo(self):
        image = Image.new("RGBA", (256, 128))
        image.putdata([(x % 256, (x * 9 + y) % 256, (y * 17) % 256, 255 if x > 20 else 0)
                       for y in range(128) for x in range(256)])
        image.save(self.src, "PNG")
        with Image.open(media.convert(self.src)) as ordinary:
            baseline = ordinary.convert("RGBA")
        with Image.open(media.convert(self.src, crush=True)) as output:
            self.assertEqual(output.size, (512, 256))
            self.assertEqual(output.getchannel("A").tobytes(), baseline.getchannel("A").tobytes())
            diff = ImageChops.difference(output.convert("RGB"), baseline.convert("RGB"))
            self.assertGreater(sum(ImageStat.Stat(diff).mean), 25)
        with Image.open(media.convert(self.src, square=True, crush=True)) as output:
            self.assertEqual(output.size, (512, 512))

    def test_crush_softens_edges(self):
        image = Image.new("RGB", (512, 128), "black")
        image.paste("white", (256, 0, 512, 128))
        image.save(self.src, "PNG")
        with Image.open(media.convert(self.src, crush=True)) as output:
            row = list(output.convert("L").crop((208, 64, 304, 65)).tobytes())
        self.assertGreater(row[-1] - row[0], 160)
        self.assertGreaterEqual(sum(30 < value < 225 for value in row), 6)
        self.assertLess(max(abs(a - b) for a, b in zip(row, row[1:])), 55)

    def test_noise(self):
        import random

        Image.frombytes("RGBA", (512, 512), random.Random(0).randbytes(512**2 * 4)).save(
            self.src, "PNG"
        )
        self.assertLessEqual(media.convert(self.src).stat().st_size, media.MAX_IMAGE)

    def test_bad_input(self):
        for body in (b"", b"#EXTM3U\n", b"arbitrary"):
            self.src.write_bytes(body)
            with self.assertRaises(media.Problem):
                media.convert(self.src)
        with self.src.open("wb") as stream:
            stream.truncate(media.MAX_INPUT + 1)
        with self.assertRaises(media.Problem):
            media.convert(self.src)

    def make_animation(self, fmt="GIF", duration=(100, 200)):
        a, b = [Image.new("RGBA", (80, 40), c) for c in ("red", "blue")]
        a.save(self.src, fmt, save_all=True, append_images=[b], duration=list(duration), loop=0)

    def test_real_animation_frames(self):
        for fmt in ("GIF", "PNG", "WEBP"):
            with self.subTest(fmt=fmt):
                self.make_animation(fmt)
                raw = self.root / "frames"
                with Image.open(self.src) as im:
                    media.animation(im, raw)
                step = 512 * 256 * 4
                self.assertEqual(raw.stat().st_size, step * 9)
                with raw.open("rb") as stream:
                    self.assertGreater(stream.read(1)[0], 200)
                    stream.seek(step * 3 + 2)
                    self.assertGreater(stream.read(1)[0], 200)

    def test_long_animation(self):
        self.make_animation(duration=(1500, 1510))
        with self.assertRaises(media.ChooseMode):
            media.convert(self.src)
        over = media.MAX_SECONDS * 500 + 10
        self.make_animation(duration=(over, over))
        for mode in ("trim", "speed"):
            with self.assertRaisesRegex(media.Problem, f"{media.MAX_SECONDS} секунд"):
                media.convert(self.src, mode=mode)

    def test_animation_modes(self):
        self.make_animation(duration=(5000, 5000))
        for mode, blue in (("trim", False), ("speed", True)):
            raw = self.root / "frames"
            with Image.open(self.src) as im:
                media.animation(im, raw, mode)
            self.assertEqual(raw.stat().st_size, 512 * 256 * 4 * 90)
            with raw.open("rb") as stream:
                stream.seek(-4, 2)
                self.assertEqual(stream.read(4)[2] > 200, blue)

    def test_time_boundary(self):
        self.src.write_bytes(b"0123ftyp")
        for duration in ("3.000", "3.001", "N/A"):
            info = {
                "streams": [{"codec_type": "video", "width": 720, "height": 720}],
                "format": {"duration": duration},
            }
            with patch("media.run", return_value=json.dumps(info)):
                if duration == "3.000":
                    self.assertEqual(media.probe(self.src)[2], 3)
                else:
                    with self.assertRaises(media.Problem):
                        media.probe(self.src)

    def check_output(self, duration, mode="ask", **style):
        out = media.convert(self.src, mode=mode, **style)
        self.assertLessEqual(out.stat().st_size, media.MAX_VIDEO)
        v, count, actual = media.probe(out)
        self.assertEqual(count, 1)
        self.assertEqual(v["codec_name"], "vp9")
        self.assertEqual(max(v["width"], v["height"]), 512)
        self.assertLessEqual(Fraction(v["avg_frame_rate"]), 30)
        self.assertAlmostEqual(actual, duration, delta=0.07)
        return v

    @unittest.skipUnless(HAS_VIDEO, "ffmpeg/ffprobe")
    def test_ffmpeg_animation(self):
        self.make_animation("WEBP")
        self.check_output(0.3)
        v = self.check_output(0.3, square=True, crush=True)
        self.assertEqual((v["width"], v["height"]), (512, 512))
        self.assertEqual(v["tags"]["alpha_mode"], "1")

    @unittest.skipUnless(HAS_VIDEO, "ffmpeg/ffprobe")
    def test_crush_video(self):
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=20",
                        "-t", "0.5", "-c:v", "mpeg4", "-f", "mp4", str(self.src)], check=True)
        v = self.check_output(0.5, crush=True)
        self.assertEqual((v["width"], v["height"]), (512, 288))
        self.assertEqual(Fraction(v["avg_frame_rate"]), 20)
        v = self.check_output(0.5, square=True)
        self.assertEqual((v["width"], v["height"]), (512, 512))

    @unittest.skipUnless(HAS_VIDEO, "ffmpeg/ffprobe")
    def test_video_with_audio(self):
        limit = media.MAX_SECONDS
        for seconds in ("3", "3.1", str(limit), f"{limit}.1"):
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=s=320x240:r=60",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine",
                    "-t",
                    seconds,
                    "-c:v",
                    "mpeg4",
                    "-c:a",
                    "aac",
                    "-f",
                    "mp4",
                    str(self.src),
                ],
                check=True,
            )
            if seconds == "3":
                self.check_output(3)
            elif float(seconds) > limit:
                with self.assertRaisesRegex(media.Problem, f"{limit} секунд"):
                    media.convert(self.src, mode="trim")
            else:
                with self.assertRaises(media.ChooseMode):
                    media.convert(self.src)
                self.check_output(3, "trim")
                self.check_output(3, "speed")


class TikTok(unittest.TestCase):
    url = "https://www.tiktok.com/@author/video/111"
    asset = "https://v16-webapp-prime.tiktok.com/file.mp4?sig=x%2By"
    short = "https://vm.tiktok.com/abcde/"

    def page(self, **overrides):
        item = {"id": "111", "video": {"downloadAddr": self.asset, "size": "1234"}}
        item.update(overrides)
        data = {"__DEFAULT_SCOPE__": {"webapp.video-detail": {"itemInfo": {"itemStruct": item}}}}
        return ('<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">' +
                json.dumps(data) + '</script>').encode()

    def test_exact_video(self):
        result = tiktok.extract(self.url + "?share_comment_id=42", self.page())
        self.assertEqual((result.id, result.url, result.size), ("111", self.asset, 1234))
        for changes in ({"id": "112"}, {"privateItem": True}, {"downloadEnabled": False},
                        {"item_control": {"can_download": False}}, {"video": {"playAddr": self.asset}},
                        {"video": {"downloadAddr": self.asset, "size": tiktok.MAX_CLIP + 1}},
                        {"video": {"downloadAddr": "https://localhost/a.mp4"}}):
            with self.subTest(changes=changes), self.assertRaises(media.Problem):
                tiktok.extract(self.url, self.page(**changes))

    def test_redirect(self):
        with patch("tiktok.PublicConnection") as conn:
            res = conn.return_value.getresponse.return_value
            res.status = 302
            res.getheader.return_value = "https://example.com/a"
            with self.assertRaises(media.Problem):
                tiktok.resolve(self.short)
            conn.return_value.close.assert_called_once()

    def test_access_denied(self):
        with patch("tiktok.PublicConnection") as conn:
            conn.return_value.getresponse.return_value.status = 403
            with self.assertRaisesRegex(media.Problem, "недоступно"):
                tiktok.resolve(self.short)

    def test_scoped_anonymous_session(self):
        def response(status, mime, cookies=()):
            res = Mock(status=status)
            headers = Message()
            headers["Content-Type"] = mime
            for value in cookies:
                headers["Set-Cookie"] = value
            res.headers = headers
            res.info.return_value = headers
            res.getheader.side_effect = headers.get
            return res

        redirect = response(301, "text/html", ["initial=a; Domain=.tiktok.com; Path=/; Secure"])
        redirect.headers["Location"] = self.url
        page = response(200, "text/html", [
            "session=b; Domain=.tiktok.com; Path=/; Secure; HttpOnly",
            "local=c; Path=/; Secure",
        ])
        page.read.return_value = self.page()
        media_redirect = response(302, "text/html")
        media_redirect.headers["Location"] = "https://v.tiktokcdn.com/video.mp4"
        file = response(200, "video/mp4")
        file.read1.side_effect = [b"1234ftyptest", b""]
        with patch("tiktok.PublicConnection") as conn, tempfile.TemporaryDirectory() as tmp:
            conn.return_value.getresponse.side_effect = [redirect, page, media_redirect, file, page]
            clip = tiktok.resolve(self.short)
            self.assertTrue(clip.needs_session())
            with patch("tiktok.probe"):
                tiktok.download(clip, Path(tmp) / "download.mp4")
            tiktok.resolve(self.url)
            headers = [c.kwargs["headers"] for c in conn.return_value.request.call_args_list]
            self.assertNotIn("Cookie", headers[0])
            self.assertEqual(headers[1]["Cookie"], "initial=a")
            self.assertIn("session=b", headers[2]["Cookie"])
            self.assertNotIn("local=c", headers[2]["Cookie"])
            self.assertNotIn("Cookie", headers[3])
            self.assertNotIn("Cookie", headers[4])
            self.assertNotIn("session=b", repr(clip))

    def test_file_denied(self):
        clip = tiktok.extract(self.url, self.page())
        with patch("tiktok.PublicConnection") as conn:
            conn.return_value.getresponse.return_value.status = 403
            with self.assertRaisesRegex(media.Problem, "MP4"):
                tiktok.download(clip, Path("unused"))
            conn.assert_called_once()

    def test_stream(self):
        with patch("tiktok.PublicConnection") as conn, tempfile.TemporaryDirectory() as tmp:
            res = conn.return_value.getresponse.return_value
            res.status = 200
            res.getheader.return_value = None
            res.headers.get_content_type.return_value = "video/mp4"
            target = Path(tmp) / "video.mp4"
            clip = tiktok.extract(self.url, self.page())
            res.read1.side_effect = [b"1234ftyp", b"tail", b""]
            with patch("tiktok.probe"):
                tiktok.download(clip, target)
            self.assertEqual(target.read_bytes(), b"1234ftyptail")
            res.read1.side_effect = [b"1234ftyp", b"x"]
            with patch("tiktok.MAX_CLIP", 8), self.assertRaises(media.Problem):
                tiktok.download(clip, target)

    def test_bad_hosts(self):
        for url in (
            "http://tiktok.com",
            "https://tiktok.com.evil.example",
            "https://user@tiktok.com",
            "https://not-tiktok.com",
            "https://tiktok.com:8000",
            "https://127.0.0.1",
            "https://tiktok.com/\r\n",
        ):
            with self.assertRaises(media.Problem):
                tiktok.checked(url)

    def test_private_dns(self):
        addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
        with patch("socket.getaddrinfo", return_value=addr), self.assertRaises(media.Problem):
            tiktok.PublicConnection("vm.tiktok.com").connect()


class Storage(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "sqlite.db"
        self.db = Packs(self.path, 10)
        await self.db.query("init")

    async def test_keys(self):
        db = Packs(self.path, 10, 1)
        await db.query("init")
        self.assertEqual(await db.account("mode", 1), "ask")
        self.assertEqual(await db.account("crush", 1), "ask")
        with self.assertRaises(PermissionError):
            await db.account("invite", 2)
        key = await db.account("invite", 1)
        won = await asyncio.gather(*(db.account("redeem", i, key) for i in (2, 3)))
        self.assertEqual(sum(won), 1)
        user = won.index(True) + 2
        await db.account("setting", user, "speed")
        await db.account("crush_setting", user, "always")
        await db.query("init")
        self.assertEqual(await db.account("mode", user), "speed")
        self.assertEqual(await db.account("crush", user), "always")
        self.assertIsNone(await Packs(self.path, 11).account("mode", user))
        self.assertTrue(await db.account("revoke", 1, user))
        self.assertIsNone(await db.account("mode", user))
        self.assertIsNone(await db.account("crush", user))
        self.assertFalse(await db.account("redeem", user, key))
        self.assertFalse(await db.account("revoke", 1, 1))

    async def test_member_settings_migration(self):
        path = self.path.parent / "old.db"
        conn = sqlite3.connect(path)
        try:
            conn.executescript("""
                CREATE TABLE members (
                    bot INTEGER NOT NULL, uid INTEGER NOT NULL,
                    mode TEXT NOT NULL DEFAULT 'ask' CHECK(mode IN ('ask','trim','speed')),
                    PRIMARY KEY(bot,uid)
                );
                INSERT INTO members(bot,uid,mode) VALUES (10,1,'speed');
            """)
        finally:
            conn.close()
        db = Packs(path, 10, 1)
        await db.query("init")
        await db.query("init")
        self.assertEqual(await db.account("mode", 1), "speed")
        self.assertEqual(await db.account("crush", 1), "ask")
        await db.account("crush_setting", 1, "always")
        self.assertEqual(await db.account("crush", 1), "always")

    async def test_queue(self):
        jobs = Jobs()
        async with jobs.slot(jobs.stickers):
            jobs.waiting = 10
            with self.assertRaises(media.Problem):
                async with jobs.slot(jobs.stickers, AsyncMock()):
                    self.fail()
            jobs.waiting = 0
            status = AsyncMock()
            async def waiting():
                async with jobs.slot(jobs.stickers, status):
                    self.assertTrue(jobs.stickers.locked())
            task = asyncio.create_task(waiting())
            await asyncio.sleep(0)
            self.assertEqual(jobs.waiting, 1)
            status.edit_text.assert_awaited_once()
        await task
        self.assertEqual(jobs.waiting, 0)
        self.assertFalse(jobs.stickers.locked())

    async def test_persistence(self):
        first = await self.db.query("create", 1, kind="static", name="a", title="Мои")
        await self.db.query("create", 1, kind="video", name="b", title="Видео")
        self.assertEqual((await self.db.current(1))["name"], "b")
        for op in ("get", "select"):
            self.assertIsNone(await self.db.query(op, 2, pack_id=first["id"]))
            self.assertIsNone(await Packs(self.path, 20).query(op, 1, pack_id=first["id"]))
        await self.db.query("select", 1, pack_id=first["id"])
        reopened = Packs(self.path, 10)
        await reopened.query("init")
        self.assertEqual((await reopened.current(1))["name"], "a")
        self.assertEqual([p["selected"] for p in await reopened.query("list", 1)], [1, 0])
        self.assertEqual(await Packs(self.path, 20).query("list", 1), [])

    async def test_merge_old_selections(self):
        await self.db.query("create", 1, kind="static", name="a", title="Фото")
        await self.db.query("create", 1, kind="video", name="b", title="Видео")
        await self.db.query("create", 2, kind="static", name="c", title="Другой")
        conn = sqlite3.connect(self.path)
        try:
            conn.executescript("""
                DROP INDEX selected_per_owner;
                CREATE UNIQUE INDEX current_pack ON packs(bot,uid,kind) WHERE selected=1;
                UPDATE packs SET selected=1;
            """)
        finally:
            conn.close()
        await self.db.query("init")
        await self.db.query("init")
        rows = await self.db.query("list", 1)
        self.assertEqual([(p["name"], p["selected"]) for p in rows], [("b", 1), ("a", 0)])
        self.assertEqual((await self.db.current(2))["name"], "c")

    async def test_concurrent(self):
        await asyncio.gather(
            *(self.db.query("create", n % 3, kind="static", name=str(n), title="тест") for n in range(12))
        )
        for uid in range(3):
            rows = await self.db.query("list", uid)
            self.assertEqual(len(rows), 4)
            self.assertEqual(sum(r["selected"] for r in rows), 1)
