import asyncio
import io
import json
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

from PIL import Image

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
        with self.assertRaisesRegex(media.Problem, "Укоротите"):
            media.convert(self.src)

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

    def check_output(self, duration):
        out = media.convert(self.src)
        self.assertLessEqual(out.stat().st_size, media.MAX_VIDEO)
        v, count, actual = media.probe(out)
        self.assertEqual(count, 1)
        self.assertEqual(v["codec_name"], "vp9")
        self.assertEqual(max(v["width"], v["height"]), 512)
        self.assertLessEqual(Fraction(v["avg_frame_rate"]), 30)
        self.assertAlmostEqual(actual, duration, delta=0.07)

    @unittest.skipUnless(HAS_VIDEO, "ffmpeg/ffprobe")
    def test_ffmpeg_animation(self):
        self.make_animation("WEBP")
        self.check_output(0.3)

    @unittest.skipUnless(HAS_VIDEO, "ffmpeg/ffprobe")
    def test_video_with_audio(self):
        for seconds in ("3", "3.1"):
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
            else:
                with self.assertRaisesRegex(media.Problem, "Укоротите"):
                    media.convert(self.src)


class TikTok(unittest.TestCase):
    link = "https://www.tiktok.com/@author/video/111?comment_id=42"
    asset = "https://p16.tiktokcdn.com/example.webp?sig=x%2By"
    short = "https://vm.tiktok.com/abc/"

    def test_exact_comment(self):
        data = {
            "comments": [
                {"cid": "41", "sticker_url": "https://www.tiktok.com/other"},
                {"cid": "42", "sticker": {"animated_url": self.asset}},
            ]
        }
        html = '<script type="application/json">' + json.dumps(data) + "</script>"
        self.assertEqual(tiktok.extract(self.link, html.encode()), self.asset)

    def test_short_link_to_webp(self):
        source = io.BytesIO()
        Image.new("RGB", (240, 320), "green").save(source, "PNG")
        page = json.dumps(
            {"comment_id": "42", "sticker_info": {"image": {"url_list": [self.asset]}}}
        ).encode()
        responses = [("redirect", self.link), ("page", page), ("file", source.getvalue())]
        with patch("tiktok.request", side_effect=responses), tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "input.bin"
            tiktok.download(self.short, src)
            with Image.open(media.convert(src)) as output:
                self.assertEqual(output.format, "WEBP")
                self.assertEqual(output.size, (384, 512))

    def test_access_denied(self):
        with patch("tiktok.PublicConnection") as conn:
            conn.return_value.getresponse.return_value.status = 403
            with self.assertRaisesRegex(media.Problem, "вручную"):
                tiktok.download(self.short, None)
            conn.return_value.close.assert_called_once()

    def test_no_thumbnail(self):
        for html in (
            b'<meta property="og:image" content="https://p16.tiktokcdn.com/x">',
            b'{"cid":"43","sticker_url":"https://p16.tiktokcdn.com/x"}',
        ):
            with self.assertRaises(media.Problem):
                tiktok.extract(self.link, html)

    def test_redirect(self):
        answers = [
            ("redirect", "https://www.tiktok.com/sticker/123"),
            ("page", f'<img data-sticker-url="{self.asset}">'.encode()),
            ("file", b"asset"),
        ]
        with patch("tiktok.request", side_effect=answers) as req, tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "download"
            tiktok.download(self.short, dest)
            self.assertEqual(req.call_args.args[0], self.asset)
            self.assertEqual(dest.read_bytes(), b"asset")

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
        with patch("tiktok.request", return_value=("redirect", "https://example.com/")) as req:
            with self.assertRaisesRegex(media.Problem, "вручную"):
                tiktok.download(self.short, None)
            req.assert_called_once()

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
