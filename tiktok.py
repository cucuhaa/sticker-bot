"""Публичные страницы TikTok. Без авторизации, выполнения JS и сторонних загрузчиков."""

import http.client
import ipaddress
import json
import logging
import re
import socket
import ssl
import time
from dataclasses import dataclass, field
from http.cookiejar import CookieJar, DefaultCookiePolicy
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit
from urllib.request import Request

from media import Problem, probe

DOMAINS = ("tiktok.com", "tiktokcdn.com", "tiktokcdn-us.com", "tiktokcdn-eu.com", "tiktokv.com")
MAX_CLIP = 40 * 1024**2
MISSING = "Не удалось получить видео. Пришлите публичную ссылку на ролик с разрешённым скачиванием."
INVALID = "Пришлите ссылку на ролик TikTok."
DENIED = "Скачивание этого ролика недоступно."
FILE_DENIED = "TikTok открыл страницу, но отказал в выдаче MP4. Можно открыть ролик в TikTok."
TOO_BIG = "Ролик TikTok больше 40 МБ."
POST = re.compile(r"/(?:@[^/]+/video|share/video)/(\d+)/?")
SHORT = re.compile(r"/(?:t/)?[A-Za-z0-9_-]{5,}/?")


def new_session():
    # Только анонимные cookies текущей ссылки, без авторизации и записи на диск.
    policy = DefaultCookiePolicy(strict_ns_domain=DefaultCookiePolicy.DomainStrictNonDomain)
    return CookieJar(policy=policy)


@dataclass(frozen=True)
class Clip:
    id: str
    url: str = field(repr=False)
    cover: str = field(repr=False)
    size: int
    page: str = ""
    session: CookieJar = field(default_factory=new_session, repr=False, compare=False)

    def needs_session(self):
        for url in (self.url, self.cover):
            if url:
                req = Request(url)
                self.session.add_cookie_header(req)
                if req.has_header("Cookie"):
                    return True
        return False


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


def link(text):
    url = text.strip()
    if "://" not in url:
        url = "https://" + url
    p = checked(url)
    if p.hostname not in ("tiktok.com", "www.tiktok.com", "m.tiktok.com", "vm.tiktok.com", "vt.tiktok.com"):
        raise Problem(INVALID)
    if not POST.fullmatch(p.path) and not (
        SHORT.fullmatch(p.path) and (p.hostname in ("vm.tiktok.com", "vt.tiktok.com") or p.path.startswith("/t/"))
    ):
        raise Problem(INVALID)
    return url


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.data = []
        self.recording = False

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self.recording = dict(attrs).get("id") == "__UNIVERSAL_DATA_FOR_REHYDRATION__"

    def handle_data(self, data):
        if self.recording:
            self.data.append(data)

    def handle_endtag(self, tag):
        if tag == "script":
            self.recording = False


def extract(url, body, session=None):
    match = POST.fullmatch(checked(url).path)
    if not match:
        raise Problem(MISSING)
    parser = Page()
    parser.feed(body.decode("utf-8", "replace"))
    try:
        scope = json.loads("".join(parser.data))["__DEFAULT_SCOPE__"]
        item = scope["webapp.video-detail"]["itemInfo"]["itemStruct"]
        if str(item["id"]) != match[1] or item.get("imagePost"):
            raise Problem(MISSING)
        controls = item.get("item_control") or {}
        if (any(item.get(k) for k in ("secret", "privateItem", "forFriend", "isProhibited", "takeDown"))
                or item.get("author", {}).get("privateAccount")
                or item.get("shareEnabled") is False
                or item.get("downloadEnabled") is False
                or controls.get("can_download") is False
                or controls.get("can_share") is False):
            raise Problem(DENIED)
        video = item["video"]
        # Используем только адрес скачивания. Ссылку для просмотра не подставляем.
        src = video.get("downloadAddr")
        if not src or not isinstance(src, str):
            raise Problem(DENIED)
        checked(src)
        cover = video.get("cover") or ""
        if cover:
            checked(cover)
        size = int(video.get("size") or 0)
        if size > MAX_CLIP:
            raise Problem(TOO_BIG)
        p = checked(url)
        return Clip(match[1], src, cover, size, f"https://{p.hostname}{p.path}",
                    session if session is not None else new_session())
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as e:
        raise Problem(MISSING) from e


def fetch(url, timeout, target=None, session=None):
    if session is None:
        session = new_session()
    deadline = time.monotonic() + timeout
    try:
        for _ in range(7):
            p = checked(url)
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            conn = PublicConnection(p.hostname, timeout=min(6, left))
            try:
                req = Request(url, headers={"User-Agent": "StickerBot/1.0",
                                            "Accept-Encoding": "identity",
                                            "Referer": "https://www.tiktok.com/"})
                session.add_cookie_header(req)
                conn.request("GET", (p.path or "/") + ("?" + p.query if p.query else ""),
                             headers=dict(req.header_items()))
                res = conn.getresponse()
                session.extract_cookies(res, req)
                if res.status in REDIRECTS and res.getheader("Location"):
                    url = urljoin(url, res.getheader("Location"))
                    continue
                if res.status != 200:
                    logging.warning("TikTok %s HTTP %d", "page" if target is None else "mp4", res.status)
                    if res.status == 429:
                        raise Problem("TikTok временно ограничил запросы. Попробуйте позже.")
                    if res.status in (401, 403, 451):
                        raise Problem(DENIED if target is None else FILE_DENIED)
                    raise Problem(MISSING)
                mime = res.headers.get_content_type()
                if target is None:
                    if mime != "text/html":
                        raise Problem(MISSING)
                    body = res.read(2 * 1024**2 + 1)
                    if len(body) > 2 * 1024**2:
                        raise Problem(MISSING)
                    return extract(url, body, session)
                if mime not in ("video/mp4", "application/octet-stream"):
                    raise Problem(MISSING)
                if int(res.getheader("Content-Length") or 0) > MAX_CLIP:
                    raise Problem(TOO_BIG)
                with target.open("wb") as stream:
                    while chunk := res.read1(65536):
                        if time.monotonic() > deadline:
                            raise TimeoutError
                        if stream.tell() + len(chunk) > MAX_CLIP:
                            raise Problem(TOO_BIG)
                        stream.write(chunk)
                with target.open("rb") as stream:
                    if stream.read(8)[4:] != b"ftyp":
                        raise Problem(MISSING)
                try:
                    probe(target, max_seconds=float("inf"))
                except Problem as e:
                    raise Problem(MISSING) from e
                return
            finally:
                conn.close()
        raise Problem(MISSING)
    except (OSError, ValueError, http.client.HTTPException, RecursionError) as e:
        raise Problem(MISSING) from e


def resolve(url, timeout=15):
    return fetch(link(url), timeout)


def download(clip, target):
    fetch(clip.url, 45, target, clip.session)
