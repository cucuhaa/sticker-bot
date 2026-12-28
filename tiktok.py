"""Только публичные HTTPS-ответы. Нет cookies, авторизации и выполнения JS."""

import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
from html.parser import HTMLParser
from urllib.parse import parse_qs, urljoin, urlsplit

from media import MAX_INPUT, Problem

DOMAINS = ("tiktok.com", "tiktokcdn.com", "tiktokcdn-us.com", "tiktokcdn-eu.com", "tiktokv.com")
MANUAL = " Загрузите сам файл вручную как изображение, GIF, WebP или видео до 3 секунд."
MISSING = (
    "На странице нет открытого файла именно этого стикера. Ссылка может вести к ролику или комментарию."
)
INVALID = "Нужна HTTPS-ссылка TikTok или его сети доставки файлов."
REDIRECTS = {301, 302, 303, 307, 308}


def checked(url):
    if (
        len(url) > 4096
        or not url.isascii()
        or "\\" in url
        or any(ord(c) < 33 or ord(c) == 127 for c in url)
    ):
        raise Problem(INVALID)
    try:
        p = urlsplit(url)
        host = p.hostname or ""
        if (
            p.scheme != "https"
            or p.username is not None
            or p.port not in (443, None)
            or not any(host == d or host.endswith("." + d) for d in DOMAINS)
            or not re.fullmatch(r"[a-z0-9.-]+", host)
        ):
            raise Problem(INVALID)
        return p
    except ValueError as exc:
        raise Problem(INVALID) from exc


class PublicConnection(http.client.HTTPSConnection):
    def connect(self):
        # TLS проверяет исходное имя, а сокет подключается к уже проверенному IP.
        addresses = socket.getaddrinfo(self.host, 443, type=socket.SOCK_STREAM)
        for *_, addr in addresses:
            ip = ipaddress.ip_address(addr[0])
            if not ip.is_global or ip.is_multicast or getattr(ip, "ipv4_mapped", None):
                raise Problem(INVALID)
        for family, kind, proto, _, addr in addresses:
            sock = socket.socket(family, kind, proto)
            try:
                sock.settimeout(self.timeout)
                sock.connect(addr)
            except OSError:
                sock.close()
                continue
            with sock:
                self.sock = ssl.create_default_context().wrap_socket(sock, server_hostname=self.host)
            return
        raise OSError("DNS")


class StickerMarkup(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = set()
        self.scripts = []
        self.recording = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "script" and a.get("type") in ("application/json", "application/ld+json"):
            self.recording = True
        if tag in ("img", "video", "source") and a.get("data-sticker-url"):
            self.urls.add(a["data-sticker-url"])
        if tag == "meta" and a.get("property") in ("sticker:url", "tiktok:sticker"):
            if a.get("content"):
                self.urls.add(a["content"])

    def handle_data(self, data):
        if self.recording:
            self.scripts.append(data)

    def handle_endtag(self, tag):
        if tag == "script":
            self.recording = False


def media_url(value, depth=0):
    if depth > 6:
        return None
    if isinstance(value, str) and value.startswith(("https://", "/")):
        return value
    if isinstance(value, list):
        return next((url for item in value if (url := media_url(item, depth + 1))), None)
    if isinstance(value, dict):
        for key in (
            "animated_url",
            "animatedUrl",
            "video_url",
            "original_url",
            "sticker_url",
            "stickerUrl",
            "url_list",
            "urlList",
            "url",
            "image",
        ):
            if url := media_url(value.get(key), depth + 1):
                return url
    return None


def extract(url, body):
    p = checked(url)
    query = parse_qs(p.query)
    cid = next((query[k][0] for k in ("comment_id", "commentId", "cid") if k in query), None)
    dedicated = re.search(r"/(?:sticker|stickers)/[^/]+", p.path)
    if not cid and not dedicated:
        raise Problem(MISSING)
    parser = StickerMarkup()
    decoded = body.decode("utf-8", "replace")
    if decoded.lstrip().startswith(("{", "[")):
        parser.scripts.append(decoded)
    else:
        parser.feed(decoded)
    found = set() if cid else parser.urls
    for script in parser.scripts:
        try:
            stack = [json.loads(script)]
        except (ValueError, RecursionError):
            continue
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
            if not isinstance(item, dict):
                continue
            stack.extend(item.values())
            if cid and not any(
                str(item.get(k, "")) == cid for k in ("cid", "comment_id", "commentId", "id")
            ):
                continue
            for key in (
                "sticker",
                "sticker_info",
                "stickerInfo",
                "sticker_url",
                "stickerUrl",
                "stickers",
            ):
                value = item.get(key)
                for obj in value if isinstance(value, list) else [value]:
                    if src := media_url(obj):
                        found.add(src)
    if len(found) != 1:
        raise Problem(MISSING)
    result = urljoin(url, found.pop())
    checked(result)
    return result


def request(url, deadline):
    p = checked(url)
    conn = PublicConnection(p.hostname, timeout=6)
    try:
        conn.request(
            "GET",
            (p.path or "/") + ("?" + p.query if p.query else ""),
            headers={"User-Agent": "StickerBot/1.0", "Accept-Encoding": "identity"},
        )
        res = conn.getresponse()
        if res.status in REDIRECTS and res.getheader("Location"):
            return "redirect", urljoin(url, res.getheader("Location"))
        if res.status in (401, 403, 429, 451):
            raise Problem("TikTok ограничил доступ или требует входа.")
        if res.status != 200:
            raise Problem("TikTok не предоставил файл. Ссылка могла устареть.")
        mime = res.headers.get_content_type()
        if mime in ("text/html", "application/json", "application/ld+json"):
            kind, limit = "page", 2 * 1024**2
        elif mime.startswith(("image/", "video/")) or mime == "application/octet-stream":
            kind, limit = "file", MAX_INPUT
        else:
            raise Problem(MISSING)
        buf = bytearray()
        while chunk := res.read1(65536):
            if time.monotonic() > deadline:
                raise TimeoutError
            buf.extend(chunk)
            if len(buf) > limit:
                raise Problem("Ответ TikTok слишком большой.")
        return kind, bytes(buf)
    finally:
        conn.close()


def download(url, target):
    deadline = time.monotonic() + 25
    page_seen = False
    try:
        for _ in range(7):
            checked(url)
            if time.monotonic() > deadline:
                raise TimeoutError
            kind, value = request(url, deadline)
            if kind == "file":
                target.write_bytes(value)
                return
            if kind == "redirect":
                url = value
            elif not page_seen:
                url = extract(url, value)
                page_seen = True
            else:
                raise Problem(MISSING)
        raise Problem("Слишком много перенаправлений TikTok.")
    except Problem as e:
        raise Problem(str(e) + MANUAL) from e
    except (OSError, ValueError, http.client.HTTPException, RecursionError) as e:
        raise Problem("Не удалось получить публичный файл TikTok." + MANUAL) from e
