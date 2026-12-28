"""Локальная конвертация. Вызывается в рабочем потоке."""

import json
import math
import subprocess
from fractions import Fraction
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageEnhance, ImageFilter, ImageOps, UnidentifiedImageError

MAX_INPUT = 20 * 1024**2
MAX_IMAGE = 512 * 1024
MAX_VIDEO = 256 * 1024
MAX_SECONDS = 30
TOO_LONG = (
    f"Для стикера нужен файл до {MAX_SECONDS} секунд включительно. "
    "Укоротите его и отправьте снова."
)
BAD_FILE = "Не удалось прочитать файл. Пришлите JPEG, PNG, WebP, GIF, MP4, MOV или WebM."
FORMATS = ["JPEG", "PNG", "WEBP", "GIF"]


class Problem(Exception):
    """Текст безопасно показывать пользователю."""


class ChooseMode(Exception):
    def __init__(self, duration):
        self.duration = duration


def playback_speed(duration, mode):
    if duration > MAX_SECONDS:
        raise Problem(TOO_LONG)
    if duration <= 3 or mode == "trim":
        return 1
    if mode == "speed":
        return duration / 3
    raise ChooseMode(duration)


def dimensions(w, h, square=False, even=False):
    if square:
        return 512, 512
    step = 2 if even else 1
    return tuple(max(step, round(x * 512 / max(w, h) / step) * step) for x in (w, h))


def check_pixels(w, h, limit):
    if min(w, h) <= 0 or w * h > limit or max(w, h) > 16000:
        raise Problem("Слишком большое разрешение. Уменьшите файл и отправьте снова.")


def crush_photo(frame):
    # Несколько пересохранений в разных размерах размывают и детали, и границы блоков JPEG.
    rgb = ImageEnhance.Contrast(frame.convert("RGB")).enhance(0.94)
    rgb = ImageEnhance.Color(rgb).enhance(0.92)
    for edge, quality in ((300, 42), (176, 39), (96, 46), (155, 33), (252, 32)):
        size = tuple(max(1, round(n * edge / max(frame.size))) for n in frame.size)
        with BytesIO() as buf:
            rgb.resize(size, Image.Resampling.BILINEAR).save(buf, "JPEG", quality=quality, subsampling=2)
            buf.seek(0)
            with Image.open(buf) as jpeg:
                rgb = jpeg.copy()
    result = rgb.resize(frame.size, Image.Resampling.BILINEAR).filter(ImageFilter.GaussianBlur(1.25))
    result.putalpha(frame.getchannel("A"))
    return result


def static(im, target, square, crush=False):
    frame = ImageOps.exif_transpose(im).convert("RGBA")
    frame = frame.resize(dimensions(*frame.size, square), Image.Resampling.LANCZOS)
    if crush:
        frame = crush_photo(frame)
    for quality in (95, 85, 70, 50, 30, 10):
        frame.save(target, "WEBP", quality=quality, method=5)
        if target.stat().st_size <= MAX_IMAGE:
            return target
    raise Problem("Не получилось сжать изображение до 512 КБ.")


def animation(im, raw, mode="ask", square=False):
    # Pillow собирает слои GIF, APNG и WebP с учётом их прозрачности и задержек.
    check_pixels(*im.size, 4_194_304)
    size = dimensions(*im.size, square=square, even=True)
    start = int(bool(im.info.get("default_image")))
    ends = []
    total = 0
    for index in range(start, start + 301):
        try:
            im.seek(index)
        except EOFError:
            break
        if index == start + 300:
            raise Problem("В анимации слишком много кадров. Уменьшите частоту кадров.")
        im.load()
        delay = float(im.info.get("duration", 100))
        total += delay if delay > 0 else 100
        if total > MAX_SECONDS * 1000:
            raise Problem(TOO_LONG)
        ends.append(total)
    speed = playback_speed(total / 1000, mode)
    frames = 0
    with raw.open("wb") as stream:
        for index, end in enumerate(ends, start):
            if frames >= 90:
                break
            if frames * 1000 * speed < end * 30:
                im.seek(index)
                pixels = im.convert("RGBA").resize(size, Image.Resampling.LANCZOS).tobytes()
                while frames * 1000 * speed < end * 30 and frames < 90:
                    stream.write(pixels)
                    frames += 1
    if frames < 2:
        raise Problem("Анимация слишком короткая для 30 кадров/с. Замедлите её.")
    return [
        "-f",
        "rawvideo",
        "-pixel_format",
        "rgba",
        "-video_size",
        f"{size[0]}x{size[1]}",
        "-framerate",
        "30",
        "-i",
        str(raw),
    ]


def run(cmd, timeout=40):
    try:
        return subprocess.run(
            cmd,
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        ).stdout
    except FileNotFoundError as e:
        raise Problem("На сервере не установлен FFmpeg или ffprobe.") from e
    except subprocess.TimeoutExpired as e:
        raise Problem("Обработка заняла слишком много времени. Уменьшите разрешение.") from e
    except subprocess.CalledProcessError as e:
        raise Problem(BAD_FILE) from e


def video_input(path):
    with path.open("rb") as head:
        data = head.read(16)
    if data.startswith(bytes.fromhex("1a45dfa3")):
        fmt = "matroska"
    elif data[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free"):
        fmt = "mov"
    else:
        raise Problem(BAD_FILE)
    return ["-protocol_whitelist", "file", "-f", fmt, "-i", str(path)]


def probe(path, max_seconds=3):
    fields = (
        "format=duration:stream=codec_type,codec_name,width,height,"
        "duration,avg_frame_rate,r_frame_rate:stream_tags=alpha_mode"
    )
    info = json.loads(
        run(["ffprobe", "-v", "error", "-show_entries", fields, "-of", "json", *video_input(path)], 12)
    )
    streams = info.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video:
        raise Problem(BAD_FILE)
    check_pixels(video["width"], video["height"], 9_000_000)
    times = [
        float(s["duration"])
        for s in (video, info.get("format", {}))
        if s.get("duration") not in (None, "N/A")
    ]
    if not times or not all(math.isfinite(t) and t > 0 for t in times):
        raise Problem("Не удалось определить длительность. Экспортируйте видео в MP4.")
    if max(times) > max_seconds:
        raise Problem(TOO_LONG)
    return video, len(streams), max(times)


def encode(args, out, alpha, speed=1, *, square=False, crush=False):
    scale = "scale=512:512"
    if not square:
        scale += ":force_original_aspect_ratio=decrease:force_divisible_by=2"
    pixel_format = "yuva420p" if alpha else "yuv420p"
    effect = ""
    if crush:
        # При кодировании VP9 артефакты даёт низкий битрейт. Смягчаем только цветовые каналы.
        effect = (
            f",format={pixel_format},gblur=sigma=3.2:steps=3:planes=7,"
            "lutyuv=y='(val-128)*0.94+128':u='(val-128)*0.92+128':v='(val-128)*0.92+128'"
        )
    # Повторные попытки снижают битрейт, последняя также снижает FPS.
    presets = ((145, 20), (90, 15)) if crush else ((630, 30), (440, 30), (280, 20), (155, 15))
    for rate, fps in presets:
        vf = (
            f"settb=AVTB,setpts=(PTS-STARTPTS)/{speed},trim=duration=3,fps={fps}:round=up,"
            f"{scale},setsar=1{effect}"
        )
        run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-threads",
                "2",
                *args,
                "-map",
                "0:v:0",
                "-map_metadata",
                "-1",
                "-map_chapters",
                "-1",
                "-an",
                "-sn",
                "-dn",
                "-vf",
                vf,
                "-frames:v",
                str(3 * fps),
                "-c:v",
                "libvpx-vp9",
                "-pix_fmt",
                pixel_format,
                "-auto-alt-ref",
                "0",
                "-threads",
                "2",
                "-deadline",
                "good",
                "-cpu-used",
                "4",
                "-b:v",
                f"{rate}k",
                "-f",
                "webm",
                str(out),
            ]
        )
        if out.stat().st_size > MAX_VIDEO:
            continue
        v, count, _ = probe(out)
        rate_text = v.get("avg_frame_rate", "0/0")
        if rate_text == "0/0":
            rate_text = v["r_frame_rate"]
        if (
            count == 1
            and v["codec_name"] == "vp9"
            and max(v["width"], v["height"]) == 512
            and 0 < Fraction(rate_text) <= 30
        ):
            return out
    raise Problem("Не удалось уложить видео в 256 КБ. Попробуйте более простой фрагмент.")


def convert(src: Path, square=False, mode="ask", *, crush=False):
    if not 0 < src.stat().st_size <= MAX_INPUT:
        raise Problem("Пришлите непустой файл до 20 МБ.")
    out = src.parent / "sticker.webm"
    try:
        try:
            im = Image.open(src, formats=FORMATS)
        except UnidentifiedImageError:
            v, _, duration = probe(src, MAX_SECONDS)
            speed = playback_speed(duration, mode)
            alpha = v.get("tags", {}).get("alpha_mode") == "1" and v["codec_name"] == "vp9"
            args = ["-c:v", "libvpx-vp9"] if alpha else []
            return encode(args + video_input(src), out, alpha, speed, square=square, crush=crush)
        with im:
            check_pixels(*im.size, 24_000_000)
            if not getattr(im, "is_animated", False):
                return static(im, src.parent / "sticker.webp", square, crush)
            args = animation(im, src.parent / "frames.rgba", mode, square)
        return encode(args, out, True, square=square, crush=crush)
    except (
        OSError,
        ValueError,
        SyntaxError,
        EOFError,
        KeyError,
        ZeroDivisionError,
        Image.DecompressionBombError,
    ) as e:
        raise Problem(BAD_FILE) from e
