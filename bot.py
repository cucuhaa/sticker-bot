"""Запуск через python bot.py. Один polling-процесс на токен."""

import asyncio
import logging
import os
import re
import secrets
import shutil
import tempfile
from contextlib import suppress
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultCachedVideo,
    InlineQueryResultVideo,
    InlineQueryResultsButton,
    InputSticker,
    Message,
)
from dotenv import load_dotenv

import tiktok
from jobs import Jobs
from media import BAD_FILE, ChooseMode, MAX_SECONDS, MAX_INPUT, TOO_LONG, Problem, convert
from storage import Packs

router = Router()
router.message.filter(F.chat.type == "private")
HELP = (
    "Пришлите фото и выберите размер. Для сохранения прозрачности отправьте PNG или WebP файлом.\n\n"
    "Можно отправить альбом до 10 файлов. Выберите пропорции для всего альбома. "
    "«Жмых» сделает картинку мыльной, как у мема после десятков пересылок.\n\n"
    f"Видео и анимации — до {MAX_SECONDS} секунд и 20 МБ. Для файлов длиннее 3 секунд выберите "
    "обрезку или ускорение. Стикеры будут без звука.\n\n"
    "Пришлите ссылку на доступный для скачивания ролик TikTok до 40 МБ. "
    "Вы получите видео со звуком отдельно от стикеров. Для отправки в другом чате "
    "введите @имя_бота и ссылку через пробел.\n\n"
    "После обработки выберите набор или создайте новый. Фото и видео можно добавлять в один набор. "
    "Ссылка на созданный набор доступна всем, у кого она есть.\n\n"
    "/settings — обрезка, ускорение или жмых\n"
    "/packs — мои стикерпаки\n/start — начать заново\n/help — справка"
)
EMOJI = "🙂"
PAGE = 7


def keyboard(*buttons):
    return InlineKeyboardMarkup(inline_keyboard=[[b] for b in buttons])


def button(text, job, action):
    return InlineKeyboardButton(text=text, callback_data=f"{job}:{action}")


def cancel(job):
    return button("Отмена", job, "cancel")


def open_pack(pack):
    return InlineKeyboardButton(
        text="Открыть стикерпак", url="https://t.me/addstickers/" + pack["name"]
    )


def menu(job, pack, count):
    return keyboard(
        button(f"Добавить все ({count})" if count > 1 else "Добавить в стикерпак", job, "add"),
        button("Выбрать другой стикерпак", job, "list:0"),
        button("Создать стикерпак", job, "new"),
        open_pack(pack) if pack else button("Открыть стикерпак", job, "open"),
        cancel(job),
    )


async def new_job(state, **data):
    job = secrets.token_hex(6)
    await state.set_data({"job": job, **data})
    return job


async def show_menu(m, state, db, edit=False):
    data = await state.get_data()
    pack = await db.current(m.chat.id)
    text = (
        ("Выбран набор «" + pack["title"] + "».")
        if pack
        else "Создайте первый набор."
    )
    await state.update_data(naming=False, pack_id=pack["id"] if pack else None)
    send = m.edit_text if edit else m.answer
    if data.get("summary"):
        text = data["summary"] + "\n\n" + text
    await send(text, reply_markup=menu(data["job"], pack, len(data["ready"])))


async def show_list(m, data, db, page=0, edit=True):
    job = data["job"]
    packs = await db.query("list", m.chat.id)
    buttons = []
    for pack in packs[page : page + PAGE]:
        label = ("✓ " if pack["selected"] else "") + pack["title"]
        buttons.append(button(label, job, f"choose:{pack['id']}"))
    if page:
        buttons.append(button("← Назад", job, f"list:{page - PAGE}"))
    if page + PAGE < len(packs):
        buttons.append(button("Далее →", job, f"list:{page + PAGE}"))
    if data.get("ready"):
        buttons.append(button("Создать стикерпак", job, "new"))
        buttons.append(button("К стикеру", job, "back"))
    buttons.append(cancel(job))
    send = m.edit_text if edit else m.answer
    text = (
        "Выберите стикерпак. Галочкой отмечен текущий."
        if packs
        else (
            "Наборов пока нет. Создайте первый с этим стикером."
            if data.get("ready")
            else "Наборов пока нет. Пришлите фото или видео и создайте набор с первым стикером."
        )
    )
    await send(text, reply_markup=keyboard(*buttons))


def sticker(data):
    return InputSticker(sticker=data["sticker"], format=data["kind"], emoji_list=[EMOJI])


async def ask_name(m, data, state):
    await state.update_data(naming=True)
    job = data["job"]
    await m.edit_text(
        "Как назвать набор? Напишите от 1 до 64 символов. "
        "Все готовые стикеры сразу попадут в набор. Любой, у кого есть ссылка, сможет его открыть.",
        reply_markup=keyboard(button("К стикеру", job, "back"), cancel(job)),
    )


async def create(m, data, state, db):
    title = m.text.strip()
    if not 1 <= len(title) <= 64 or not title.isprintable():
        await m.answer("Введите название в одну строку, от 1 до 64 символов.")
        return
    me = await m.bot.me()
    name = f"pack{secrets.token_hex(9)}_by_{me.username}"
    uid = m.chat.id
    ready = data["ready"]
    await m.bot.create_new_sticker_set(user_id=uid, name=name, title=title,
                                       stickers=[sticker(item) for item in ready])
    pack = await db.query("create", uid, kind=ready[0]["kind"], name=name, title=title)
    await state.clear()
    await m.answer(
        f"Набор «{title}» создан. Отправлено стикеров: {len(ready)}.", reply_markup=keyboard(open_pack(pack))
    )


PROMPT = "🔑 Введите ключ доступа."
ADMIN_HELP = "\n\n/key — новый одноразовый ключ\n/members — список ID\n/revoke ID — закрыть доступ"


async def inline_hint(q, text, parameter="help"):
    await q.answer([], is_personal=True, cache_time=0,
                   button=InlineQueryResultsButton(text=text, start_parameter=parameter))


async def access(handler, event, data):
    db, jobs = data["db"], data["jobs"]
    uid = event.from_user.id
    if isinstance(event, Message) and event.chat.id != uid:
        return
    album_key = None
    if isinstance(event, Message) and event.media_group_id:
        album_key = (uid, event.media_group_id)
        if album_key in jobs.albums:
            jobs.albums[album_key][event.message_id] = event
            return
    if uid in jobs.busy:
        if isinstance(event, InlineQuery):
            return await inline_hint(event, "Запрос уже обрабатывается")
        if isinstance(event, CallbackQuery):
            return await event.answer("Дождитесь завершения обработки.")
        return await event.answer("Дождитесь завершения предыдущего запроса.")
    jobs.busy.add(uid)
    try:
        if album_key:
            jobs.albums[album_key] = {event.message_id: event}
            try:
                data["album"] = await jobs.collect(album_key)
            finally:
                jobs.albums.pop(album_key, None)
        mode = await db.account("mode", uid)
        if mode is None:
            if isinstance(event, InlineQuery):
                return await inline_hint(event, "Ввести ключ в личном чате")
            if isinstance(event, CallbackQuery):
                return await event.answer(PROMPT, show_alert=True)
            key = (event.text or "").strip()
            if key.startswith("/start "):
                key = key[7:].strip()
            if not re.fullmatch(r"SB-[A-Za-z0-9_-]{24}", key):
                return await event.answer(PROMPT)
            if not await db.account("redeem", uid, key):
                return await event.answer("Ключ недействителен или уже использован. " + PROMPT)
            await data["state"].clear()
            with suppress(TelegramAPIError):
                await event.delete()
            me = await event.bot.me()
            return await event.answer("Доступ открыт.\n\n" + HELP.replace("@имя_бота", "@" + me.username))
        data["mode"] = mode
        data["crush"] = await db.account("crush", uid) or "ask"
        return await handler(event, data)
    finally:
        jobs.busy.discard(uid)


for observer in (router.message, router.callback_query, router.inline_query):
    observer.middleware(access)


@router.message(Command("key", "members", "revoke"))
async def admin(m: Message, db: Packs, jobs: Jobs):
    if m.chat.id != db.admin_id:
        await m.answer("Эта команда доступна только владельцу.")
        return
    cmd, _, arg = m.text.partition(" ")
    cmd = cmd.split("@")[0]
    if cmd == "/key":
        key = await db.account("invite", m.chat.id)
        await m.answer("Одноразовый ключ. Перешлите его одному человеку отдельным сообщением.")
        await m.answer(key)
    elif cmd == "/members":
        ids = await db.account("members", m.chat.id)
        await m.answer("Последние 100 участников\n" + "\n".join(map(str, ids)) if ids else "Участников пока нет.")
    elif re.fullmatch(r"[1-9][0-9]{0,15}", arg.strip()):
        uid = int(arg)
        if await db.account("revoke", m.chat.id, uid):
            jobs.discard(uid)
            jobs.pop_link(uid)
            await m.answer("Доступ закрыт. Наборы сохранены.")
        else:
            await m.answer("Участник не найден или это владелец.")
    else:
        await m.answer("Используйте /revoke и числовой ID участника.")


MODES = {"ask": "Спрашивать каждый раз", "trim": "Первые 3 секунды", "speed": "Ускорять до 3 секунд"}
CRUSH_MODES = {"ask": "Спрашивать всегда", "always": "Шакалить всегда"}
SETTINGS_TEXT = (
    "Что делать с видео и анимациями длиннее 3 секунд?\n\n"
    "Шакаливание (Жмых): спрашивать или применять всегда?"
)


def settings_keyboard(job, mode, crush):
    return keyboard(
        *(button(("✓ " if k == mode else "") + label, job, "mode:" + k)
          for k, label in MODES.items()),
        *(button(("✓ " if k == crush else "") + label, job, "crush:" + k)
          for k, label in CRUSH_MODES.items()),
        cancel(job),
    )


@router.message(Command("settings"))
async def settings(m: Message, state: FSMContext, jobs: Jobs, mode: str, crush: str):
    jobs.discard(m.chat.id)
    job = await new_job(state, settings=True)
    await m.answer(SETTINGS_TEXT, reply_markup=settings_keyboard(job, mode, crush))


def decimal(value):
    return f"{value:.3f}".rstrip("0").rstrip(".").replace(".", ",")


async def make_sticker(m, state, jobs, status, batch, mode):
    uid = m.chat.id
    index = batch["index"]
    entry = batch["files"][index]
    if "error" in entry:
        raise Problem(entry["error"])
    folder = jobs.take(uid)
    try:
        src = Path(folder.name) / "input.bin"
        if not src.exists():
            await m.bot.download(entry["file_id"], destination=src, timeout=60)
        try:
            result = await asyncio.to_thread(
                convert, src, batch["square"], mode, crush=batch["crush"]
            )
        except ChooseMode as choice:
            duration = choice.duration
            job = await new_job(state, batch=batch)
            multiple = len(batch["files"]) > 1
            header = f"Файл №{index + 1}. " if multiple else ""
            note = " Выбор применится ко всем длинным файлам альбома." if multiple else ""
            await status.edit_text(
                f"🎬 {header}Длительность — {decimal(duration)} с. Как сделать стикер?{note}",
                reply_markup=keyboard(
                    button("✂️ Первые 3 секунды", job, "trim"),
                    button(f"⏩ Ускорить до 3 секунд (×{decimal(duration / 3)})", job, "speed"),
                    cancel(job),
                ),
            )
            jobs.keep(uid, folder)
            folder = None
            return None
        kind = "static" if result.suffix == ".webp" else "video"
        sent = await m.answer_sticker(FSInputFile(result), emoji=EMOJI)
        if not sent.sticker:
            raise Problem("Telegram не распознал стикер. Попробуйте другой файл.")
        return {"sticker": sent.sticker.file_id, "kind": kind}
    finally:
        if folder is not None:
            folder.cleanup()


async def process(m, state, db, jobs, *, mode, batch):
    count = len(batch["files"])
    text = "Подготавливаю файл…" if count == 1 else f"Файлов в альбоме: {count}. Обрабатываю по очереди…"
    status = await m.edit_text(text)
    try:
        async with jobs.slot(jobs.stickers, status):
            await state.clear()
            while batch["index"] < count:
                index = batch["index"]
                try:
                    if count > 1:
                        await status.edit_text(f"Обрабатываю файл {index + 1} из {count}…")
                    item = await make_sticker(m, state, jobs, status, batch, mode)
                    if item is None:
                        return
                    batch["ready"].append(item)
                except (Problem, TelegramBadRequest, TelegramNetworkError, OSError) as exc:
                    if count == 1:
                        raise
                    reason = str(exc) if isinstance(exc, Problem) else "Не удалось обработать файл."
                    batch["errors"].append(f"№{index + 1} — {reason}")
                except TelegramRetryAfter as exc:
                    batch["errors"].append(
                        f"Telegram ограничил запросы. Отправьте файлы начиная с №{index + 1} "
                        f"через {exc.retry_after} сек.")
                    break
                batch["index"] += 1
                if count > 1 and batch["index"] < count:
                    await asyncio.sleep(0.8)
        ready = batch["ready"]
        summary = ""
        if count > 1:
            summary = "\n".join([f"Готово {len(ready)} из {count}.", *batch["errors"]])
        if not ready:
            raise Problem(summary or batch["errors"][0])
        await new_job(state, ready=ready, summary=summary)
    except Problem as e:
        await status.edit_text(str(e))
        return
    except Exception:
        with suppress(TelegramAPIError):
            await status.delete()
        raise
    with suppress(TelegramAPIError):
        await status.delete()
    await show_menu(m, state, db)


async def add_ready(m, state, data, pack):
    ready = data["ready"]
    remaining = []
    notice = ""
    for index, item in enumerate(ready):
        try:
            await m.bot.add_sticker_to_set(user_id=m.chat.id, name=pack["name"], sticker=sticker(item))
        except TelegramRetryAfter as e:
            notice = f"Повторите через {e.retry_after} сек."
            remaining.extend(ready[index:])
            break
        except TelegramAPIError as e:
            if len(ready) == 1:
                raise
            if isinstance(e, TelegramBadRequest) and "full" in e.message.lower():
                notice = "Набор заполнен. Выберите другой или создайте новый."
                remaining.extend(ready[index:])
                break
            remaining.append(item)
    text = f"В набор «{pack['title']}» отправлено: {len(ready) - len(remaining)} из {len(ready)}."
    if remaining:
        summary = f"{text} Осталось: {len(remaining)}. {notice}".strip()
        job = await new_job(state, ready=remaining, pack_id=pack["id"], summary=summary)
        await m.edit_text(summary, reply_markup=menu(job, pack, len(remaining)))
    else:
        await state.clear()
        await m.edit_text(text, reply_markup=keyboard(open_pack(pack)))


async def send_clip(m, url, db, jobs):
    status = await m.answer("Проверяю ссылку TikTok…")
    clip = None
    try:
        async with jobs.slot(jobs.clips, status):
            clip = await asyncio.to_thread(tiktok.resolve, url)
            cached = await db.clip(clip.id)
            markup = keyboard(InlineKeyboardButton(
                text="Отправить в другой чат", switch_inline_query=clip.page or url[:256]
            ))
            if cached:
                try:
                    await m.answer_video(cached, reply_markup=markup)
                    return
                except TelegramBadRequest:
                    pass
            await status.edit_text("Загружаю ролик…")
            with tempfile.TemporaryDirectory(prefix="tiktok-") as folder:
                path = Path(folder) / "video.mp4"
                await asyncio.to_thread(tiktok.download, clip, path)
                sent = await m.answer_video(FSInputFile(path), supports_streaming=True,
                                            reply_markup=markup, request_timeout=90)
                if sent.video:
                    await db.clip(clip.id, sent.video.file_id)
    except Problem as e:
        buttons = None
        if clip and clip.page:
            buttons = keyboard(InlineKeyboardButton(text="Открыть в TikTok", url=clip.page))
        await status.edit_text(str(e), reply_markup=buttons)
        status = None
    finally:
        if status:
            with suppress(TelegramAPIError):
                await status.delete()


@router.inline_query()
async def inline(q: InlineQuery, db: Packs, jobs: Jobs):
    try:
        url = tiktok.link(q.query)
        async with jobs.slot(jobs.clips):
            clip = await asyncio.to_thread(tiktok.resolve, url, 5)
            cached = await db.clip(clip.id)
        if cached:
            result = InlineQueryResultCachedVideo(id=clip.id, video_file_id=cached, title="Отправить TikTok")
        elif clip.cover and 0 < clip.size <= MAX_INPUT and not clip.needs_session():
            result = InlineQueryResultVideo(id=clip.id, video_url=clip.url, mime_type="video/mp4",
                                            thumbnail_url=clip.cover, title="Отправить TikTok")
        else:
            code = jobs.remember_link(q.from_user.id, clip.page or url)
            return await inline_hint(q, "Подготовить видео в личном чате", code)
        await q.answer([result], cache_time=0, is_personal=True)
    except Problem as e:
        await inline_hint(q, str(e) if len(str(e)) <= 64 else "Проверьте ссылку в личном чате")


@router.message(Command("start", "help"))
async def start(m: Message, state: FSMContext, db: Packs, jobs: Jobs):
    parameter = (m.text or "").partition(" ")[2]
    if parameter.startswith("tt_"):
        url = jobs.pop_link(m.chat.id, parameter)
        if url:
            await send_clip(m, url, db, jobs)
        else:
            await m.answer("Запрос устарел. Отправьте ссылку TikTok повторно.")
        return
    if m.text and m.text.startswith("/start"):
        jobs.discard(m.chat.id)
        await state.clear()
    me = await m.bot.me()
    await m.answer(HELP.replace("@имя_бота", "@" + me.username) + (ADMIN_HELP if m.chat.id == db.admin_id else ""))


@router.message(Command("packs"))
async def packs(m: Message, state: FSMContext, db: Packs, jobs: Jobs):
    jobs.discard(m.chat.id)
    data = await state.get_data()
    if data.get("ready"):
        # Старые кнопки не должны добавлять стикер в только что выбранный набор.
        await new_job(state, ready=data["ready"], summary=data.get("summary"))
    else:
        await new_job(state)
    await show_list(m, await state.get_data(), db, edit=False)


def source(m):
    obj = m.photo[-1] if m.photo else m.animation or m.video or m.document or m.sticker
    if not obj:
        return {"error": BAD_FILE}
    if (obj.file_size or 0) > MAX_INPUT:
        return {"error": "Файл больше 20 МБ. Уменьшите его и отправьте снова."}
    if m.sticker and m.sticker.is_animated:
        return {"error": "Векторный TGS не поддерживается. Пришлите GIF, WebP или видео."}
    if (m.animation or m.video) and obj.duration > MAX_SECONDS:
        return {"error": TOO_LONG}
    return {"file_id": obj.file_id}


STYLES = {
    "fit": ("Сохранить пропорции", False, False),
    "square": ("Растянуть до квадрата", True, False),
    "crush": ("🗜 Жмых · с пропорциями", False, True),
    "crush_square": ("🗜 Жмых · квадрат", True, True),
}


@router.message(F.media_group_id | F.photo | F.video | F.animation | F.document | F.sticker)
async def upload(m: Message, state: FSMContext, db: Packs, jobs: Jobs,
                 mode: str, crush: str, album=None):
    files = [source(part) for part in (album or [m])]
    count = len(files)
    if all("error" in entry for entry in files):
        if count == 1:
            raise Problem(files[0]["error"])
        raise Problem("\n".join(f"№{i} — {file['error']}" for i, file in enumerate(files, 1)))
    jobs.discard(m.chat.id)
    if crush == "always":
        batch = {"files": files, "index": 0, "ready": [], "errors": [],
                 "square": False, "crush": True}
        status = await m.answer("🗜 Режим «Жмых» включён. Подготавливаю файл…")
        await process(status, state, db, jobs, batch=batch, mode=mode)
        return
    job = await new_job(state, files=files)
    text = "Сохранить пропорции или растянуть до квадрата?"
    if count > 1:
        noun = "файла" if count <= 4 else "файлов"
        text = f"Получил {count} {noun}. Сохранить пропорции?\nВыбор для всего альбома."
    await m.answer(
        text + "\n\n🗜 Жмых — как мем после десятков пересылок.",
        reply_markup=keyboard(
            *(button(label, job, key) for key, (label, _, _) in STYLES.items()), cancel(job)
        ),
    )


@router.message(F.text)
async def message(m: Message, state: FSMContext, db: Packs, jobs: Jobs):
    data = await state.get_data()
    text = m.text.strip()
    if re.match(r"(?i)^(?:https?://|(?:[\w-]+\.)*tiktok(?:cdn(?:-us|-eu)?|v)?\.com/)", text):
        url = text if "://" in text else "https://" + text
        await send_clip(m, url, db, jobs)
    elif data.get("naming") and not text.startswith("/"):
        await create(m, data, state, db)
    else:
        await m.answer("Пришлите фото, видео или ссылку на ролик TikTok. Подробности — /help.")


@router.message()
async def unsupported(m: Message):
    await m.answer(BAD_FILE)


@router.callback_query()
async def callback(q: CallbackQuery, state: FSMContext, db: Packs, jobs: Jobs,
                   mode: str, crush: str):
    m = q.message
    data = await state.get_data()
    job, _, command = (q.data or "").partition(":")
    if (
        not isinstance(m, Message)
        or m.chat.type != "private"
        or m.chat.id != q.from_user.id
        or job != data.get("job")
    ):
        await q.answer(
            "Эти кнопки устарели. Пришлите файл ещё раз или откройте /packs.", show_alert=True
        )
        return
    action, _, value = command.partition(":")
    if action == "open":
        await q.answer("Сначала создайте стикерпак.", show_alert=True)
        return
    await q.answer()
    if action == "cancel":
        jobs.discard(m.chat.id)
        await state.clear()
        await m.edit_text("Отменено. Можно прислать следующий файл.")
    elif action == "mode" and data.get("settings") and value in MODES:
        await db.account("setting", m.chat.id, value)
        await m.edit_text(
            SETTINGS_TEXT + "\n\nСохранено.",
            reply_markup=settings_keyboard(job, value, crush),
        )
    elif action == "crush" and data.get("settings") and value in CRUSH_MODES:
        await db.account("crush_setting", m.chat.id, value)
        await m.edit_text(
            SETTINGS_TEXT + "\n\nСохранено.",
            reply_markup=settings_keyboard(job, mode, value),
        )
    elif action in ("trim", "speed") and data.get("batch"):
        await process(m, state, db, jobs, batch=data["batch"], mode=action)
    elif action in STYLES and data.get("files"):
        _, square, use_crush = STYLES[action]
        batch = {"files": data["files"], "index": 0, "ready": [], "errors": [],
                 "square": square, "crush": use_crush}
        await process(m, state, db, jobs, batch=batch, mode=mode)
    elif action == "list" and value.isdigit():
        await state.update_data(naming=False)
        await show_list(m, data, db, int(value))
    elif action == "choose" and value.isdigit():
        pack = await db.query("select", m.chat.id, pack_id=int(value))
        if not pack:
            raise Problem("Набор не найден. Откройте /packs.")
        if data.get("ready"):
            await show_menu(m, state, db, edit=True)
        else:
            await m.edit_text(
                f"Выбран набор «{pack['title']}».",
                reply_markup=keyboard(
                    open_pack(pack), button("Все наборы", job, "list:0"), cancel(job)
                ),
            )
    elif data.get("ready"):
        if action == "back":
            await show_menu(m, state, db, edit=True)
        elif action == "new" or (action == "add" and not data.get("pack_id")):
            await ask_name(m, data, state)
        elif action == "add":
            pack = await db.query("get", m.chat.id, pack_id=data["pack_id"])
            if not pack:
                raise Problem("Выберите другой набор через /packs.")
            await add_ready(m, state, data, pack)


@router.error()
async def error(event):
    exc = event.exception
    m = event.update.message or (event.update.callback_query and event.update.callback_query.message)
    if isinstance(exc, Problem):
        text = str(exc)
    elif isinstance(exc, TelegramRetryAfter):
        text = f"Telegram просит подождать {exc.retry_after} сек. Попробуйте ещё раз."
    elif isinstance(exc, TelegramBadRequest):
        reason = exc.message.lower()
        if "message is not modified" in reason:
            return True
        if "full" in reason or "too_many" in reason:
            text = "Набор заполнен. Выберите другой или создайте новый."
        elif "stickerset_invalid" in reason or "sticker set not found" in reason:
            text = "Этот набор больше недоступен. Создайте новый или выберите другой."
        elif "title" in reason:
            text = "Telegram отклонил название. Введите другое."
        else:
            text = "Telegram отклонил запрос. Проверьте файл или выберите другой набор."
    else:
        logging.error("Ошибка обработки %s", type(exc).__name__)
        text = "Не удалось выполнить действие. Попробуйте ещё раз немного позже."
    if isinstance(m, Message):
        with suppress(TelegramAPIError):
            await m.answer(text)
    return True


async def main():
    load_dotenv()
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Укажите BOT_TOKEN в .env или переменных окружения.")
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            raise SystemExit(f"Не найден {tool}. Установите FFmpeg и проверьте PATH.")
    admin = os.getenv("ADMIN_ID", "").strip()
    if not re.fullmatch(r"[1-9][0-9]{0,15}", admin):
        raise SystemExit("Укажите ADMIN_ID — числовой Telegram ID владельца.")
    async with Bot(token) as bot:
        db = Packs(os.getenv("DB_PATH", "data/bot.sqlite3"), bot.id, int(admin))
        await db.query("init")
        jobs = Jobs()
        dp = Dispatcher()
        dp.include_router(router)
        dp.shutdown.register(jobs.close)
        await bot.set_my_commands(
            [
                BotCommand(command=c, description=d)
                for c, d in (
                    ("start", "Начать заново"),
                    ("help", "Как создать стикер"),
                    ("packs", "Мои стикерпаки"),
                    ("settings", "Обрезка, ускорение или жмых"),
                )
            ]
        )
        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(
            bot,
            db=db,
            jobs=jobs,
            tasks_concurrency_limit=32,
            close_bot_session=False,
        )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
