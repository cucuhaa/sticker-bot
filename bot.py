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
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputSticker,
    Message,
)
from dotenv import load_dotenv

import tiktok
from media import BAD_FILE, MAX_INPUT, TOO_LONG, Problem, convert
from storage import Packs

router = Router()
router.message.filter(F.chat.type == "private")
HELP = (
    "Пришлите фото и выберите размер. Для сохранения прозрачности отправьте PNG или WebP файлом.\n\n"
    "Видео и анимации должны быть не длиннее 3 секунд. Звук будет удалён. "
    "Размер исходного файла — до 20 МБ.\n\n"
    "Для TikTok пришлите одну публичную HTTPS-ссылку на стикер. "
    "Если файл недоступен, отправьте его вручную.\n\n"
    "После обработки выберите набор или создайте новый. Для фото и видео наборы отдельные. "
    "Ссылка на созданный набор доступна всем, у кого она есть.\n\n"
    "/packs — мои стикерпаки\n/start — начать заново\n/help — справка"
)
EMOJI = "🙂"
LABELS = {"static": "Фото", "video": "Видео"}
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


def menu(job, pack):
    return keyboard(
        button("Добавить в стикерпак", job, "add"),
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
    pack = await db.current(m.chat.id, data["kind"])
    text = (
        ("Выбран набор «" + pack["title"] + "».")
        if pack
        else "Создайте первый набор для этого формата."
    )
    await state.update_data(naming=False, pack_id=pack["id"] if pack else None)
    send = m.edit_text if edit else m.answer
    await send(text, reply_markup=menu(data["job"], pack))


async def show_list(m, data, db, page=0, edit=True):
    job = data["job"]
    packs = await db.query("list", m.chat.id, data.get("kind"))
    buttons = []
    for pack in packs[page : page + PAGE]:
        label = ("✓ " if pack["selected"] else "") + LABELS[pack["kind"]] + " · " + pack["title"]
        buttons.append(button(label, job, f"choose:{pack['id']}"))
    if page:
        buttons.append(button("← Назад", job, f"list:{page - PAGE}"))
    if page + PAGE < len(packs):
        buttons.append(button("Далее →", job, f"list:{page + PAGE}"))
    if data.get("sticker"):
        buttons.append(button("Создать стикерпак", job, "new"))
        buttons.append(button("К стикеру", job, "back"))
    buttons.append(cancel(job))
    send = m.edit_text if edit else m.answer
    text = (
        "Выберите стикерпак. Галочкой отмечен текущий."
        if packs
        else (
            "Нет наборов для этого формата."
            if data.get("sticker")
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
        "Стикер сразу попадёт в набор. Любой, у кого есть ссылка, сможет его открыть.",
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
    await m.bot.create_new_sticker_set(user_id=uid, name=name, title=title, stickers=[sticker(data)])
    pack = await db.query("create", uid, data["kind"], name=name, title=title)
    await state.clear()
    await m.answer(
        f"Набор «{title}» создан. Первый стикер добавлен.", reply_markup=keyboard(open_pack(pack))
    )


async def process(m, state, db, jobs, *, file_id=None, url=None, square=False, edit=False):
    await state.clear()
    text = "Проверяю ссылку TikTok…" if url else "Загружаю и обрабатываю файл…"
    status = await (m.edit_text(text) if edit else m.answer(text))
    try:
        async with jobs:
            with tempfile.TemporaryDirectory(prefix="sticker-") as folder:
                src = Path(folder) / "input.bin"
                if url:
                    await asyncio.to_thread(tiktok.download, url, src)
                    await status.edit_text("Обрабатываю стикер…")
                else:
                    await m.bot.download(file_id, destination=src, timeout=60)
                result = await asyncio.to_thread(convert, src, square)
                kind = "static" if result.suffix == ".webp" else "video"
                sent = await m.answer_sticker(FSInputFile(result), emoji=EMOJI)
                if not sent.sticker:
                    raise Problem("Telegram не распознал стикер. Попробуйте другой файл.")
        await new_job(state, sticker=sent.sticker.file_id, kind=kind)
    except Problem as e:
        error = str(e)
        if url and tiktok.MANUAL not in error:
            error += tiktok.MANUAL
        await status.edit_text(error)
        return
    except Exception:
        with suppress(TelegramAPIError):
            await status.delete()
        raise
    with suppress(TelegramAPIError):
        await status.delete()
    await show_menu(m, state, db)


@router.message(Command("start", "help"))
async def start(m: Message, state: FSMContext):
    if m.text and m.text.startswith("/start"):
        await state.clear()
    await m.answer(HELP)


@router.message(Command("packs"))
async def packs(m: Message, state: FSMContext, db: Packs):
    data = await state.get_data()
    if data.get("sticker"):
        # Старые кнопки не должны добавлять стикер в только что выбранный набор.
        await new_job(state, sticker=data["sticker"], kind=data["kind"])
    else:
        await new_job(state)
    await show_list(m, await state.get_data(), db, edit=False)


@router.message(F.photo | F.video | F.animation | F.document | F.sticker)
async def upload(m: Message, state: FSMContext, db: Packs, jobs: asyncio.Semaphore):
    obj = m.photo[-1] if m.photo else m.animation or m.video or m.document or m.sticker
    if (obj.file_size or 0) > MAX_INPUT:
        raise Problem("Файл больше 20 МБ. Уменьшите его и отправьте снова.")
    if m.sticker and m.sticker.is_animated:
        raise Problem("Векторный TGS не поддерживается. Пришлите GIF, WebP или видео.")
    if (m.animation or m.video) and obj.duration > 3:
        raise Problem(TOO_LONG)
    if m.photo or (
        m.document
        and not m.animation
        and m.document.mime_type in {"image/jpeg", "image/png", "image/webp"}
    ):
        job = await new_job(state, original=obj.file_id)
        await m.answer(
            "Как изменить размер?",
            reply_markup=keyboard(
                button("Сохранить пропорции", job, "fit"),
                button("Растянуть до квадрата", job, "square"),
                cancel(job),
            ),
        )
        return
    await process(m, state, db, jobs, file_id=obj.file_id)


@router.message(F.text)
async def message(m: Message, state: FSMContext, db: Packs, jobs: asyncio.Semaphore):
    data = await state.get_data()
    text = m.text.strip()
    if re.match(r"(?i)^(?:https?://|(?:[\w-]+\.)*tiktok(?:cdn(?:-us|-eu)?|v)?\.com/)", text):
        url = text if "://" in text else "https://" + text
        await process(m, state, db, jobs, url=url)
    elif data.get("naming") and not text.startswith("/"):
        await create(m, data, state, db)
    else:
        await m.answer("Пришлите фото, видео или одну ссылку TikTok. Подробности — /help.")


@router.message()
async def unsupported(m: Message):
    await m.answer(BAD_FILE)


@router.callback_query()
async def callback(q: CallbackQuery, state: FSMContext, db: Packs, jobs: asyncio.Semaphore):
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
        await state.clear()
        await m.edit_text("Отменено. Можно прислать следующий файл.")
    elif action in ("fit", "square") and data.get("original"):
        await process(
            m, state, db, jobs, file_id=data["original"], square=action == "square", edit=True
        )
    elif action == "list" and value.isdigit():
        await state.update_data(naming=False)
        await show_list(m, data, db, int(value))
    elif action == "choose" and value.isdigit():
        pack = await db.query("select", m.chat.id, data.get("kind"), int(value))
        if not pack:
            raise Problem("Набор не найден. Откройте /packs.")
        if data.get("sticker"):
            await show_menu(m, state, db, edit=True)
        else:
            await m.edit_text(
                f"Выбран набор «{pack['title']}».",
                reply_markup=keyboard(
                    open_pack(pack), button("Все наборы", job, "list:0"), cancel(job)
                ),
            )
    elif data.get("sticker"):
        if action == "back":
            await show_menu(m, state, db, edit=True)
        elif action == "new" or (action == "add" and not data.get("pack_id")):
            await ask_name(m, data, state)
        elif action == "add":
            pack = await db.query("get", m.chat.id, data["kind"], data["pack_id"])
            if not pack:
                raise Problem("Выберите другой набор через /packs.")
            await m.bot.add_sticker_to_set(user_id=m.chat.id, name=pack["name"], sticker=sticker(data))
            await state.clear()
            await m.edit_text(
                f"Стикер в наборе «{pack['title']}».", reply_markup=keyboard(open_pack(pack))
            )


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
    limit = os.getenv("MAX_JOBS", "2")
    if not limit.isdecimal() or not 1 <= int(limit) <= 8:
        raise SystemExit("MAX_JOBS должен быть целым числом от 1 до 8.")
    async with Bot(token) as bot:
        db = Packs(os.getenv("DB_PATH", "data/bot.sqlite3"), bot.id)
        await db.query("init")
        dp = Dispatcher(events_isolation=SimpleEventIsolation())
        dp.include_router(router)
        await bot.set_my_commands(
            [
                BotCommand(command=c, description=d)
                for c, d in (
                    ("start", "Начать заново"),
                    ("help", "Как создать стикер"),
                    ("packs", "Мои стикерпаки"),
                )
            ]
        )
        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(
            bot,
            db=db,
            jobs=asyncio.Semaphore(int(limit)),
            tasks_concurrency_limit=32,
            close_bot_session=False,
        )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
