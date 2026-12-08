import asyncio
import logging
import os
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram import BaseMiddleware
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, InputPaidMediaPhoto, InputPaidMediaVideo
from dotenv import load_dotenv


ENV_FILE = Path(__file__).resolve().with_name(".env")
load_dotenv(dotenv_path=ENV_FILE, override=False)
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("paid-media-bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

def parse_admin_ids(raw: str) -> set[int]:
    result: set[int] = set()
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        if not item.isdigit():
            raise RuntimeError("ADMIN_IDS должен содержать только числовые Telegram ID через запятую.")
        result.add(int(item))
    return result


ADMIN_IDS = parse_admin_ids(os.getenv("ADMIN_IDS", ""))

INITIAL_CHANNELS = [
    x.strip()
    for x in os.getenv("CHANNELS", "").split(",")
    if x.strip()
]

DB_PATH = os.getenv("DB_PATH", "bot_data.sqlite3").strip() or "bot_data.sqlite3"
Path(DB_PATH).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
MAX_CHANNELS = 50
try:
    TZ_OFFSET = float(os.getenv("TZ_OFFSET_HOURS", "").strip())
except (ValueError, TypeError):
    TZ_OFFSET = None  # not set -> server local time


def now():
    """Current time of the bot: server local time, or UTC+TZ_OFFSET_HOURS if set in .env."""
    if TZ_OFFSET is not None:
        return datetime.now(timezone(timedelta(hours=TZ_OFFSET))).replace(tzinfo=None)
    return datetime.now()


if not BOT_TOKEN:
    raise RuntimeError("\u0423\u043a\u0430\u0436\u0438 BOT_TOKEN \u0432 .env")

if not ADMIN_IDS:
    raise RuntimeError("\u0423\u043a\u0430\u0436\u0438 ADMIN_IDS \u0432 .env")

db = sqlite3.connect(DB_PATH, timeout=30)
db.row_factory = sqlite3.Row
db.execute("PRAGMA busy_timeout=30000")
db.execute("PRAGMA foreign_keys=ON")
db.execute("""CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)""")
db.execute("""CREATE TABLE IF NOT EXISTS channels (channel TEXT PRIMARY KEY)""")
db.execute("""CREATE TABLE IF NOT EXISTS queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, file_id TEXT NOT NULL,
    price INTEGER NOT NULL, caption TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL, published_at TEXT
)""")
if "last_error" not in {r["name"] for r in db.execute("PRAGMA table_info(queue)")}:
    db.execute("ALTER TABLE queue ADD COLUMN last_error TEXT")
if "media_json" not in {r["name"] for r in db.execute("PRAGMA table_info(queue)")}:
    db.execute("ALTER TABLE queue ADD COLUMN media_json TEXT")
db.execute("""CREATE TABLE IF NOT EXISTS published_messages (
    material_id INTEGER NOT NULL,
    channel TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(channel, message_id)
)""")
db.commit()

def setting(key, default):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    if row:
        return row["value"]
    db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (key, str(default)))
    db.commit()
    return str(default)

def set_setting(key, value):
    db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
    db.commit()

if not db.execute("SELECT 1 FROM channels LIMIT 1").fetchone():
    for ch in INITIAL_CHANNELS[:MAX_CHANNELS]:
        db.execute("INSERT OR IGNORE INTO channels(channel) VALUES(?)", (ch,))
    db.commit()

def channels():
    return [r["channel"] for r in db.execute("SELECT channel FROM channels ORDER BY rowid")]

def admin(uid):
    return uid in ADMIN_IDS

class AdminOnlyMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user is not None and not admin(user.id):
            if isinstance(event, Message):
                await event.answer("\u0414\u043e\u0441\u0442\u0443\u043f \u0442\u043e\u043b\u044c\u043a\u043e \u0434\u043b\u044f \u0430\u0434\u043c\u0438\u043d\u0438\u0441\u0442\u0440\u0430\u0442\u043e\u0440\u0430.")
            elif isinstance(event, CallbackQuery):
                await event.answer("\u041d\u0435\u0442 \u0434\u043e\u0441\u0442\u0443\u043f\u0430", show_alert=True)
            return
        return await handler(event, data)

class Flow(StatesGroup):
    media = State()
    media_collect = State()
    price = State()
    caption = State()
    add_channel = State()
    remove_channel = State()
    interval = State()
    start_time = State()
    end_time = State()
    links = State()
    edit_caption = State()

def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t,d in row] for row in rows
    ])

def main_kb():
    return kb([
        [("📤 Добавить материал (сразу)", "q_add"), ("📚 История материалов", "q_list")],
        [("📢 Каналы", "channels"), ("🔗 Ссылки", "set_links")],
        [("✍️ Текст по умолчанию", "set_caption"), ("⚙️ Параметры", "settings")],
        [("📊 Статистика", "stats"), ("🔄 Обновить меню", "menu")],
        [("🗑 Удалить все публикации", "delete_posts_confirm")]
    ])

def back_kb():
    return kb([[("\u2b05\ufe0f \u0412 \u043c\u0435\u043d\u044e", "menu")]])

async def say(message, text, reply_markup=None):
    await message.answer(text, reply_markup=reply_markup or main_kb())

async def start(message: Message, state: FSMContext):
    if not message.from_user or not admin(message.from_user.id):
        await message.answer("\u0414\u043e\u0441\u0442\u0443\u043f \u0442\u043e\u043b\u044c\u043a\u043e \u0434\u043b\u044f \u0430\u0434\u043c\u0438\u043d\u0438\u0441\u0442\u0440\u0430\u0442\u043e\u0440\u0430.")
        return
    await state.clear()
    await message.answer("\u041f\u0430\u043d\u0435\u043b\u044c \u0443\u043f\u0440\u0430\u0432\u043b\u0435\u043d\u0438\u044f \u043f\u043b\u0430\u0442\u043d\u044b\u043c\u0438 \u043f\u0443\u0431\u043b\u0438\u043a\u0430\u0446\u0438\u044f\u043c\u0438.", reply_markup=main_kb())

async def menu(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.message.answer("\u041f\u0430\u043d\u0435\u043b\u044c \u0443\u043f\u0440\u0430\u0432\u043b\u0435\u043d\u0438\u044f:", reply_markup=main_kb())
    await call.answer()

async def q_add(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(Flow.media)
    await call.message.answer(
        "Отправь фото или первое видео. Если хочешь один пост с несколькими видео, "
        "отправляй видео по одному, затем напиши /done. Максимум 10 видео в одном посте."
    )
    await call.answer()

async def receive_media(message: Message, state: FSMContext):
    if not message.from_user or not admin(message.from_user.id):
        return
    if message.photo:
        media_items = [{"kind": "photo", "file_id": message.photo[-1].file_id}]
        await state.update_data(media_items=media_items)
        await state.set_state(Flow.price)
        await message.answer("Укажи цену этого материала в Telegram Stars (1–25000).")
    elif message.video:
        media_items = [{"kind": "video", "file_id": message.video.file_id}]
        await state.update_data(media_items=media_items)
        await state.set_state(Flow.media_collect)
        await message.answer(
            "Видео добавлено (1/10). Можешь отправить ещё видео по одному. "
            "Когда закончишь, напиши /done."
        )
    else:
        await message.answer("Отправь фото или видео.")

async def receive_more_video(message: Message, state: FSMContext):
    if not message.from_user or not admin(message.from_user.id):
        return
    if not message.video:
        await message.answer("На этом шаге отправляй видео или напиши /done.")
        return
    data = await state.get_data()
    media_items = data.get("media_items", [])
    if len(media_items) >= 10:
        await message.answer("В одном платном посте максимум 10 медиа. Напиши /done, чтобы продолжить.")
        return
    media_items.append({"kind": "video", "file_id": message.video.file_id})
    await state.update_data(media_items=media_items)
    await message.answer(f"Добавлено видео: {len(media_items)}/10. Отправь ещё или напиши /done.")

async def finish_media(message: Message, state: FSMContext):
    data = await state.get_data()
    media_items = data.get("media_items", [])
    if not media_items:
        await message.answer("Сначала отправь хотя бы одно видео.")
        return
    await state.set_state(Flow.price)
    await message.answer(
        f"Готово: {len(media_items)} видео в одном посте. "
        "Теперь укажи общую цену в Telegram Stars (1–25000)."
    )

async def receive_price(message: Message, state: FSMContext):
    if not message.from_user or not admin(message.from_user.id): return
    try: price = int((message.text or "").strip())
    except ValueError:
        await message.answer("\u0412\u0432\u0435\u0434\u0438 \u0446\u0435\u043b\u043e\u0435 \u0447\u0438\u0441\u043b\u043e Stars.")
        return
    if not 1 <= price <= 25000:
        await message.answer("\u0426\u0435\u043d\u0430 \u0434\u043e\u043b\u0436\u043d\u0430 \u0431\u044b\u0442\u044c \u043e\u0442 1 \u0434\u043e 25000 Stars.")
        return
    await state.update_data(price=price)
    await state.set_state(Flow.caption)
    await message.answer("\u041e\u0442\u043f\u0440\u0430\u0432\u044c \u043f\u043e\u0434\u043f\u0438\u0441\u044c \u0434\u043b\u044f \u044d\u0442\u043e\u0433\u043e \u043c\u0430\u0442\u0435\u0440\u0438\u0430\u043b\u0430 \u0438\u043b\u0438 '-', \u0447\u0442\u043e\u0431\u044b \u0438\u0441\u043f\u043e\u043b\u044c\u0437\u043e\u0432\u0430\u0442\u044c \u0442\u0435\u043a\u0441\u0442 \u043f\u043e \u0443\u043c\u043e\u043b\u0447\u0430\u043d\u0438\u044e.")

async def save_sent_message_ids(material_id: int, channel: str, sent_messages):
    """Store every Telegram message ID returned for a published paid-media post."""
    stamp = now().isoformat(timespec="seconds")
    for sent_message in sent_messages or []:
        db.execute(
            "INSERT OR IGNORE INTO published_messages(material_id,channel,message_id,created_at) VALUES(?,?,?,?)",
            (material_id, str(channel), sent_message.message_id, stamp)
        )
    db.commit()

async def send_material_to_channel(bot: Bot, channel: str, media_items, price: int, caption: str, material_id: int):
    media = []
    for item in media_items:
        if item["kind"] == "photo":
            media.append(InputPaidMediaPhoto(media=item["file_id"]))
        else:
            media.append(InputPaidMediaVideo(media=item["file_id"]))
    sent_messages = await bot.send_paid_media(
        chat_id=channel,
        star_count=price,
        media=media,
        caption=caption or None,
        protect_content=setting("protect_content", "1") == "1"
    )
    await save_sent_message_ids(material_id, channel, sent_messages)

async def receive_caption(message: Message, state: FSMContext, bot: Bot):
    if not message.from_user or not admin(message.from_user.id):
        return

    caption = (message.text or "").strip()
    if caption == "-":
        caption = ""
    if len(caption) > 1024:
        await message.answer("Максимум 1024 символа.")
        return

    data = await state.get_data()
    if not caption:
        caption = setting("default_caption", "")
    media_items = data.get("media_items") or []
    if not media_items:
        await message.answer("Не нашёл медиа. Начни добавление материала заново.")
        await state.clear()
        return

    target_channels = channels()
    if not target_channels:
        await message.answer("Нет подключённых каналов. Добавь каналы в разделе «Каналы».")
        await state.clear()
        return

    extra = setting("links", "").strip()
    full_caption = caption
    if extra:
        full_caption = (full_caption + "\n" if full_caption else "") + extra
    if len(full_caption) > 1024:
        await message.answer("Итоговая подпись вместе со ссылками превышает лимит Telegram — 1024 символа. Сократи текст или ссылки.")
        return

    first_kind = media_items[0]["kind"] if len(media_items) == 1 else "video_group"
    cur = db.execute(
        "INSERT INTO queue(kind,file_id,price,caption,status,created_at,media_json) VALUES(?,?,?,?,?,?,?)",
        (first_kind, media_items[0]["file_id"], data["price"], caption, "sending",
         now().isoformat(timespec="seconds"), json.dumps(media_items, ensure_ascii=False))
    )
    material_id = cur.lastrowid
    db.commit()

    ok, errors = [], []
    for ch in target_channels:
        try:
            await send_material_to_channel(bot, ch, media_items, data["price"], full_caption, material_id)
            ok.append(ch)
        except Exception as exc:
            log.error("Ошибка публикации в канале %s (%s)", ch, type(exc).__name__)
            errors.append(f"{ch}: ошибка Telegram API ({type(exc).__name__})")
        await asyncio.sleep(0.2)

    status = "sent" if ok and not errors else ("failed" if not ok else "partial")
    stamp = now().isoformat(timespec="seconds")
    db.execute(
        "UPDATE queue SET status=?,published_at=?,last_error=? WHERE id=?",
        (status, stamp, "; ".join(errors)[:900] or None, material_id)
    )
    db.commit()
    await state.clear()

    result = (
        f"Публикация завершена.\nМедиа в посте: {len(media_items)}\n"
        f"Успешно: {len(ok)} из {len(target_channels)}\nОшибок: {len(errors)}"
    )
    if errors:
        result += "\n\nОшибки:\n" + "\n".join(errors[:10])
    await message.answer(result, reply_markup=main_kb())

async def channel_menu(call: CallbackQuery):
    chs = channels()
    text = "\u041a\u0430\u043d\u0430\u043b\u044b \u0441\u0435\u0439\u0447\u0430\u0441:\n" + ("\n".join(f"{i+1}. {c}" for i,c in enumerate(chs)) if chs else "\u043d\u0435\u0442 \u043a\u0430\u043d\u0430\u043b\u043e\u0432")
    await call.message.answer(text, reply_markup=kb([
        [("\u2795 \u0414\u043e\u0431\u0430\u0432\u0438\u0442\u044c", "channel_add"), ("\u2796 \u0423\u0434\u0430\u043b\u0438\u0442\u044c", "channel_remove")],
        [("\u2b05\ufe0f \u0412 \u043c\u0435\u043d\u044e", "menu")]
    ]))
    await call.answer()

async def channels_clear_confirm(call: CallbackQuery):
    count = len(channels())
    if not count:
        await call.message.answer("Список каналов уже пуст.", reply_markup=main_kb())
    else:
        await call.message.answer(
            f"Удалить из настроек все {count} каналов? Сами каналы в Telegram не удалятся.",
            reply_markup=kb([[ ("Да, удалить все каналы", "channels_clear_yes") ], [("Отмена", "channels_clear_no")]])
        )
    await call.answer()

async def channels_clear_yes(call: CallbackQuery):
    count = db.execute("SELECT COUNT(*) FROM channels").fetchone()[0]
    db.execute("DELETE FROM channels")
    db.commit()
    await call.message.answer(f"Готово. Из бота удалено каналов: {count}. Сами каналы в Telegram не затронуты.", reply_markup=main_kb())
    await call.answer()

async def channels_clear_no(call: CallbackQuery):
    await call.message.answer("Отменено. Каналы оставлены.", reply_markup=main_kb())
    await call.answer()

async def delete_posts_confirm(call: CallbackQuery):
    count = db.execute("SELECT COUNT(*) FROM published_messages").fetchone()[0]
    if not count:
        await call.message.answer(
            "Пока нет сохранённых ID публикаций для удаления. Новые публикации будут учитываться автоматически.",
            reply_markup=main_kb()
        )
    else:
        await call.message.answer(
            f"Найдено сообщений для удаления: {count}. Удалить публикации бота во всех каналах? "
            "Это действие нельзя отменить. Старые публикации, сделанные до установки этой версии, здесь не учитываются.",
            reply_markup=kb([[ ("Да, удалить все публикации", "delete_posts_yes") ], [("Отмена", "delete_posts_no")]])
        )
    await call.answer()

async def delete_posts_yes(call: CallbackQuery, bot: Bot):
    rows = db.execute(
        "SELECT channel,message_id FROM published_messages ORDER BY channel,message_id"
    ).fetchall()
    deleted = 0
    failed = 0
    failed_channels = set()
    for row in rows:
        try:
            await bot.delete_message(chat_id=row["channel"], message_id=row["message_id"])
            db.execute(
                "DELETE FROM published_messages WHERE channel=? AND message_id=?",
                (row["channel"], row["message_id"])
            )
            deleted += 1
        except Exception as exc:
            failed += 1
            failed_channels.add(row["channel"])
            log.warning("Не удалось удалить сообщение %s в %s (%s)", row["message_id"], row["channel"], type(exc).__name__)
        if (deleted + failed) % 20 == 0:
            db.commit()
        await asyncio.sleep(0.05)
    db.commit()
    summary = f"Удалено сообщений: {deleted}. Не удалось удалить: {failed}."
    if failed_channels:
        summary += "\nПроверь, что бот — администратор с правом удаления сообщений в этих каналах. Также Telegram ограничивает удаление некоторых старых сообщений."
    await call.message.answer(summary, reply_markup=main_kb())
    await call.answer()

async def delete_posts_no(call: CallbackQuery):
    await call.message.answer("Удаление отменено.", reply_markup=main_kb())
    await call.answer()

async def channel_add(call: CallbackQuery, state: FSMContext):
    if len(channels()) >= MAX_CHANNELS:
        await call.answer(f"\u041c\u0430\u043a\u0441\u0438\u043c\u0443\u043c {MAX_CHANNELS} \u043a\u0430\u043d\u0430\u043b\u043e\u0432.", show_alert=True); return
    await state.set_state(Flow.add_channel)
    await call.message.answer("\u041f\u0440\u0438\u0448\u043b\u0438 @username \u043a\u0430\u043d\u0430\u043b\u0430 \u0438\u043b\u0438 \u0447\u0438\u0441\u043b\u043e\u0432\u043e\u0439 chat_id.")
    await call.answer()

async def receive_channel(message: Message, state: FSMContext, bot: Bot):
    if not message.from_user or not admin(message.from_user.id):
        return

    raw = (message.text or "").strip()
    if not raw or len(raw) > 100:
        await message.answer("Отправь @username публичного канала или числовой chat_id приватного канала.")
        return

    # Invite links are not chat IDs and cannot be resolved by Telegram Bot API.
    if "t.me/+" in raw or "joinchat" in raw.lower():
        await message.answer("Пригласительная ссылка приватного канала не подходит. Нужен числовой chat_id вида -1001234567890.")
        return

    if raw.startswith("https://t.me/") or raw.startswith("http://t.me/"):
        raw = "@" + raw.rstrip("/").split("/")[-1]

    if raw.startswith("@"):
        if not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", raw):
            await message.answer("Некорректный @username канала.")
            return
        chat_ref = raw
    elif re.fullmatch(r"-100[0-9]{5,}", raw):
        chat_ref = int(raw)
    else:
        await message.answer("Неверный формат. Используй @username или числовой ID вида -1001234567890.")
        return

    try:
        chat = await bot.get_chat(chat_ref)
        if chat.type != "channel":
            await message.answer("Указанный объект не является Telegram-каналом.")
            return

        me = await bot.get_me()
        member = await bot.get_chat_member(chat.id, me.id)
        if member.status != "administrator" or getattr(member, "can_post_messages", False) is not True:
            await message.answer("Сначала добавь бота администратором канала с правом публикации сообщений.")
            return
        stored = str(chat.id)
    except Exception as exc:
        log.warning("Не удалось проверить канал (%s)", type(exc).__name__)
        await message.answer("Не удалось проверить канал. Проверь chat_id и права бота. Подробности смотри в панели Telegram/на сервере.")
        return

    if stored in channels():
        await message.answer("Этот канал уже добавлен.")
        return
    if len(channels()) >= MAX_CHANNELS:
        await message.answer(f"Достигнут лимит {MAX_CHANNELS} каналов.")
        await state.clear()
        return

    db.execute("INSERT INTO channels(channel) VALUES(?)", (stored,))
    db.commit()
    await state.clear()
    await message.answer(f"Канал {chat.title or stored} добавлен.", reply_markup=main_kb())

async def channel_remove(call: CallbackQuery, state: FSMContext):
    chs = channels()
    if not chs:
        await call.message.answer("\u0421\u043f\u0438\u0441\u043e\u043a \u043a\u0430\u043d\u0430\u043b\u043e\u0432 \u043f\u0443\u0441\u0442."); await call.answer(); return
    buttons = [[(f"\u0432\u045c\u040a {c}", "rmch:" + c)] for c in chs]
    buttons.append([("\u2b05\ufe0f \u0412 \u043c\u0435\u043d\u044e", "menu")])
    await call.message.answer("\u0412\u044b\u0431\u0435\u0440\u0438 \u043a\u0430\u043d\u0430\u043b \u0434\u043b\u044f \u0443\u0434\u0430\u043b\u0435\u043d\u0438\u044f:", reply_markup=kb(buttons))
    await call.answer()

async def remove_channel_callback(call: CallbackQuery):
    ch = call.data.split(":",1)[1]
    db.execute("DELETE FROM channels WHERE channel=?", (ch,)); db.commit()
    await call.message.answer(f"\u041a\u0430\u043d\u0430\u043b {ch} \u0443\u0434\u0430\u043b\u0451\u043d.", reply_markup=main_kb())
    await call.answer()

async def set_interval(call: CallbackQuery, state: FSMContext):
    await state.set_state(Flow.interval)
    await call.message.answer(f"\u0422\u0435\u043a\u0443\u0449\u0438\u0439 \u0438\u043d\u0442\u0435\u0440\u0432\u0430\u043b: {setting('interval_minutes','30')} \u043c\u0438\u043d\u0443\u0442.\n\u0412\u0432\u0435\u0434\u0438 \u043d\u043e\u0432\u044b\u0439 \u0438\u043d\u0442\u0435\u0440\u0432\u0430\u043b \u0432 \u043c\u0438\u043d\u0443\u0442\u0430\u0445 (1\u201310080).")
    await call.answer()

async def receive_interval(message: Message, state: FSMContext):
    try: value = int((message.text or "").strip())
    except ValueError:
        await message.answer("\u0412\u0432\u0435\u0434\u0438 \u0447\u0438\u0441\u043b\u043e \u043c\u0438\u043d\u0443\u0442."); return
    if not 1 <= value <= 10080:
        await message.answer("\u0414\u043e\u043f\u0443\u0441\u0442\u0438\u043c\u043e \u043e\u0442 1 \u0434\u043e 10080 \u043c\u0438\u043d\u0443\u0442."); return
    set_setting("interval_minutes", value)
    await state.clear()
    await message.answer(f"\u0418\u043d\u0442\u0435\u0440\u0432\u0430\u043b \u0441\u043e\u0445\u0440\u0430\u043d\u0451\u043d: {value} \u043c\u0438\u043d\u0443\u0442. \u0418\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u0435 \u043f\u0440\u0438\u043c\u0435\u043d\u044f\u0435\u0442\u0441\u044f \u0431\u0435\u0437 \u043f\u0435\u0440\u0435\u0437\u0430\u043f\u0443\u0441\u043a\u0430.", reply_markup=main_kb())

async def schedule_menu(call: CallbackQuery):
    await call.message.answer(
        f"\u0420\u0430\u0441\u043f\u0438\u0441\u0430\u043d\u0438\u0435 \u043f\u043e \u0432\u0440\u0435\u043c\u0435\u043d\u0438 \u0431\u043e\u0442\u0430 (\u0441\u0435\u0439\u0447\u0430\u0441 {now():%H:%M}):\n\u041d\u0430\u0447\u0430\u043b\u043e: {setting('start_time','00:00')}\n\u041e\u043a\u043e\u043d\u0447\u0430\u043d\u0438\u0435: {setting('end_time','23:59')}\n"
        "\u0418\u0437\u043c\u0435\u043d\u0438\u0442\u044c \u0432\u0440\u0435\u043c\u044f \u043c\u043e\u0436\u043d\u043e \u043a\u043d\u043e\u043f\u043a\u0430\u043c\u0438 \u043d\u0438\u0436\u0435. \u0414\u043b\u044f \u0440\u0430\u0431\u043e\u0442\u044b \u0432\u0435\u0441\u044c \u0434\u0435\u043d\u044c \u043e\u0441\u0442\u0430\u0432\u044c 00:00\u201323:59.",
        reply_markup=kb([[("\u041d\u0430\u0447\u0430\u043b\u043e", "set_start"), ("\u041e\u043a\u043e\u043d\u0447\u0430\u043d\u0438\u0435", "set_end")],[("\u2b05\ufe0f \u0412 \u043c\u0435\u043d\u044e","menu")]])
    )
    await call.answer()

async def set_start(call: CallbackQuery, state: FSMContext):
    await ask_time(call, state, "start_time")

async def set_end(call: CallbackQuery, state: FSMContext):
    await ask_time(call, state, "end_time")

async def queue_on(call: CallbackQuery):
    await queue_toggle(call, True)

async def queue_off(call: CallbackQuery):
    await queue_toggle(call, False)

async def receive_start_time(message: Message, state: FSMContext):
    await receive_time(message, state, "start_time")

async def receive_end_time(message: Message, state: FSMContext):
    await receive_time(message, state, "end_time")

async def ask_time(call: CallbackQuery, state: FSMContext, field):
    await state.set_state(Flow.start_time if field=="start_time" else Flow.end_time)
    await call.message.answer("\u0412\u0432\u0435\u0434\u0438 \u0432\u0440\u0435\u043c\u044f \u0432 \u0444\u043e\u0440\u043c\u0430\u0442\u0435 \u0427\u0427:\u041c\u041c, \u043d\u0430\u043f\u0440\u0438\u043c\u0435\u0440 08:30.")
    await call.answer()

async def receive_time(message: Message, state: FSMContext, field):
    value = (message.text or "").strip()
    try: value = datetime.strptime(value, "%H:%M").strftime("%H:%M")
    except ValueError:
        await message.answer("\u041d\u0435\u0432\u0435\u0440\u043d\u044b\u0439 \u0444\u043e\u0440\u043c\u0430\u0442. \u041f\u0440\u0438\u043c\u0435\u0440: 08:30."); return
    set_setting(field, value)
    await state.clear()
    await message.answer(f"\u0412\u0440\u0435\u043c\u044f \u0441\u043e\u0445\u0440\u0430\u043d\u0435\u043d\u043e: {value}.", reply_markup=main_kb())

async def set_links(call: CallbackQuery, state: FSMContext):
    await state.set_state(Flow.links)
    await call.message.answer("\u041f\u0440\u0438\u0448\u043b\u0438 \u0441\u0441\u044b\u043b\u043a\u0438, \u043a\u043e\u0442\u043e\u0440\u044b\u0435 \u043d\u0443\u0436\u043d\u043e \u0434\u043e\u0431\u0430\u0432\u043b\u044f\u0442\u044c \u043a \u043a\u0430\u0436\u0434\u043e\u0439 \u043d\u043e\u0432\u043e\u0439 \u043f\u0443\u0431\u043b\u0438\u043a\u0430\u0446\u0438\u0438 (\u043a\u0430\u0436\u0434\u0430\u044f \u0441 \u043d\u043e\u0432\u043e\u0439 \u0441\u0442\u0440\u043e\u043a\u0438). \u041e\u0442\u043f\u0440\u0430\u0432\u044c '-' \u0447\u0442\u043e\u0431\u044b \u043e\u0447\u0438\u0441\u0442\u0438\u0442\u044c.")
    await call.answer()

async def receive_links(message: Message, state: FSMContext):
    value = (message.text or "").strip()
    if value == "-": value = ""
    set_setting("links", value)
    await state.clear()
    await message.answer("\u0421\u0441\u044b\u043b\u043a\u0438 \u0441\u043e\u0445\u0440\u0430\u043d\u0435\u043d\u044b. \u041e\u043d\u0438 \u0431\u0443\u0434\u0443\u0442 \u0434\u043e\u0431\u0430\u0432\u043b\u044f\u0442\u044c\u0441\u044f \u043a \u043f\u043e\u0434\u043f\u0438\u0441\u0438 \u043d\u043e\u0432\u044b\u0445 \u043c\u0430\u0442\u0435\u0440\u0438\u0430\u043b\u043e\u0432.", reply_markup=main_kb())

async def set_caption(call: CallbackQuery, state: FSMContext):
    await state.set_state(Flow.edit_caption)
    await call.message.answer("\u041f\u0440\u0438\u0448\u043b\u0438 \u0442\u0435\u043a\u0441\u0442 \u043f\u043e \u0443\u043c\u043e\u043b\u0447\u0430\u043d\u0438\u044e \u0434\u043b\u044f \u043d\u043e\u0432\u044b\u0445 \u043f\u0443\u0431\u043b\u0438\u043a\u0430\u0446\u0438\u0439. '-' \u0447\u0442\u043e\u0431\u044b \u043e\u0447\u0438\u0441\u0442\u0438\u0442\u044c.")
    await call.answer()

async def receive_default_caption(message: Message, state: FSMContext):
    value = (message.text or "").strip()
    if value == "-": value = ""
    set_setting("default_caption", value)
    await state.clear()
    await message.answer("\u0422\u0435\u043a\u0441\u0442 \u043f\u043e \u0443\u043c\u043e\u043b\u0447\u0430\u043d\u0438\u044e \u0441\u043e\u0445\u0440\u0430\u043d\u0451\u043d.", reply_markup=main_kb())

async def settings_menu(call: CallbackQuery):
    await call.message.answer(
        f"Защита контента: {'включена' if setting('protect_content','1')=='1' else 'выключена'}\\n"
        f"Ссылки:\\n{setting('links','(не заданы)') or '(не заданы)'}",
        reply_markup=kb([[("🔒 Переключить защиту контента", "toggle_protect")],
                         [("⬅️ В меню", "menu")]])
    )
    await call.answer()

async def toggle_protect(call: CallbackQuery):
    new = "0" if setting("protect_content","1")=="1" else "1"
    set_setting("protect_content", new)
    status_text = "включена" if new == "1" else "выключена"
    await call.message.answer(f"Защита контента: {status_text}.", reply_markup=main_kb())
    await call.answer()

async def queue_list(call: CallbackQuery):
    rows = db.execute("SELECT id,kind,price,caption,status,last_error FROM queue ORDER BY id DESC LIMIT 15").fetchall()
    if not rows:
        await call.message.answer("\u041e\u0447\u0435\u0440\u0435\u0434\u044c \u043f\u043e\u043a\u0430 \u043f\u0443\u0441\u0442\u0430.", reply_markup=main_kb())
    else:
        lines = []
        for r in rows:
            media_icon = "📷" if r["kind"] == "photo" else "🎥"
            caption_text = (r["caption"] or "без подписи")[:60]
            line = f"#{r['id']} {media_icon} {r['price']}⭐ — {r['status']} — {caption_text}"
            if r["last_error"] and r["status"] in ("failed", "partial"):
                line += f"\n    ⚠ {r['last_error'][:120]}"
            lines.append(line)
        await call.message.answer("\u041f\u043e\u0441\u043b\u0435\u0434\u043d\u0438\u0435 15 \u043c\u0430\u0442\u0435\u0440\u0438\u0430\u043b\u043e\u0432:\n" + "\n".join(lines), reply_markup=main_kb())
    await call.answer()

async def queue_toggle(call: CallbackQuery, enabled):
    set_setting("queue_enabled", "1" if enabled else "0")
    await call.message.answer("\u0410\u0432\u0442\u043e\u043c\u0430\u0442\u0438\u0447\u0435\u0441\u043a\u0430\u044f \u043e\u0447\u0435\u0440\u0435\u0434\u044c " + ("\u0437\u0430\u043f\u0443\u0449\u0435\u043d\u0430." if enabled else "\u043e\u0441\u0442\u0430\u043d\u043e\u0432\u043b\u0435\u043d\u0430."), reply_markup=main_kb())
    await call.answer()

async def publish_now(call: CallbackQuery):
    set_setting("last_publish_at", "")
    reason = block_reason()
    await call.message.answer(
        "\u0418\u043d\u0442\u0435\u0440\u0432\u0430\u043b \u0441\u0431\u0440\u043e\u0448\u0435\u043d: \u0441\u043b\u0435\u0434\u0443\u044e\u0449\u0438\u0439 \u043c\u0430\u0442\u0435\u0440\u0438\u0430\u043b \u0443\u0439\u0434\u0451\u0442 \u0432 \u0442\u0435\u0447\u0435\u043d\u0438\u0435 \u043d\u0435\u0441\u043a\u043e\u043b\u044c\u043a\u0438\u0445 \u0441\u0435\u043a\u0443\u043d\u0434." if reason is None
        else f"\u0418\u043d\u0442\u0435\u0440\u0432\u0430\u043b \u0441\u0431\u0440\u043e\u0448\u0435\u043d, \u043d\u043e \u043f\u0443\u0431\u043b\u0438\u043a\u0430\u0446\u0438\u044f \u043f\u043e\u043a\u0430 \u043d\u0435 \u043d\u0430\u0447\u043d\u0451\u0442\u0441\u044f: {reason}.", reply_markup=main_kb())
    await call.answer()

async def retry_failed(call: CallbackQuery):
    n = db.execute("UPDATE queue SET status='pending', last_error=NULL WHERE status='failed'").rowcount
    db.commit()
    await call.message.answer(f"\u0412\u043e\u0437\u0432\u0440\u0430\u0449\u0435\u043d\u043e \u0432 \u043e\u0447\u0435\u0440\u0435\u0434\u044c \u043d\u0435\u0443\u0434\u0430\u0447\u043d\u044b\u0445 \u043c\u0430\u0442\u0435\u0440\u0438\u0430\u043b\u043e\u0432: {n}.", reply_markup=main_kb())
    await call.answer()

async def stats(call: CallbackQuery):
    pending = db.execute("SELECT COUNT(*) n FROM queue WHERE status='pending'").fetchone()["n"]
    sent = db.execute("SELECT COUNT(*) n FROM queue WHERE status='sent'").fetchone()["n"]
    partial = db.execute("SELECT COUNT(*) n FROM queue WHERE status='partial'").fetchone()["n"]
    failed = db.execute("SELECT COUNT(*) n FROM queue WHERE status='failed'").fetchone()["n"]
    publisher_status = block_reason() or "готов, материал уйдёт в течение нескольких секунд"
    await call.message.answer(
        f"Ожидают: {pending}\nОпубликовано: {sent}\nЧастично: {partial}\nОшибки: {failed}\n\nСтатус публикатора: {publisher_status}",
        reply_markup=main_kb()
    )
    await call.answer()

def in_schedule():
    cur = now().strftime("%H:%M")
    start, end = setting("start_time","00:00"), setting("end_time","23:59")
    if start <= end:
        return start <= cur <= end
    return cur >= start or cur <= end

def next_publish_at():
    """Moment of the next allowed publication: last publication + interval (recomputed every time,
    so changing the interval or pausing the queue takes effect immediately)."""
    last = setting("last_publish_at", "")
    if not last:
        return now()
    try:
        return datetime.fromisoformat(last) + timedelta(minutes=int(setting("interval_minutes","30")))
    except ValueError:
        return now()

def block_reason():
    """Why the publisher is not publishing right now (None = it will publish)."""
    if setting("queue_enabled","1") != "1":
        return "\u043e\u0447\u0435\u0440\u0435\u0434\u044c \u043e\u0441\u0442\u0430\u043d\u043e\u0432\u043b\u0435\u043d\u0430 (\u043d\u0430\u0436\u043c\u0438 \u00ab\u0417\u0430\u043f\u0443\u0441\u0442\u0438\u0442\u044c \u043e\u0447\u0435\u0440\u0435\u0434\u044c\u00bb)"
    if not in_schedule():
        return f"\u0441\u0435\u0439\u0447\u0430\u0441 \u0432\u043d\u0435 \u0432\u0440\u0435\u043c\u0435\u043d\u043d\u043e\u0433\u043e \u043e\u043a\u043d\u0430 {setting('start_time','00:00')}\u2013{setting('end_time','23:59')} (\u0432\u0440\u0435\u043c\u044f \u0431\u043e\u0442\u0430 {now():%H:%M})"
    if not channels():
        return "\u043d\u0435 \u0434\u043e\u0431\u0430\u0432\u043b\u0435\u043d\u043e \u043d\u0438 \u043e\u0434\u043d\u043e\u0433\u043e \u043a\u0430\u043d\u0430\u043b\u0430"
    if not db.execute("SELECT 1 FROM queue WHERE status='pending' LIMIT 1").fetchone():
        return "\u043d\u0435\u0442 \u043c\u0430\u0442\u0435\u0440\u0438\u0430\u043b\u043e\u0432 \u0441\u043e \u0441\u0442\u0430\u0442\u0443\u0441\u043e\u043c pending"
    nxt = next_publish_at()
    if now() < nxt:
        return f"\u0436\u0434\u0451\u043c \u0438\u043d\u0442\u0435\u0440\u0432\u0430\u043b, \u0441\u043b\u0435\u0434\u0443\u044e\u0449\u0430\u044f \u043f\u0443\u0431\u043b\u0438\u043a\u0430\u0446\u0438\u044f \u0432 {nxt:%d.%m %H:%M:%S}"
    return None

async def publisher(bot: Bot):
    last_reason = object()
    while True:
        try:
            reason = block_reason()
            if reason != last_reason:
                log.info("\u041f\u0443\u0431\u043b\u0438\u043a\u0430\u0442\u043e\u0440: %s", reason or "\u0433\u043e\u0442\u043e\u0432 \u043a \u043f\u0443\u0431\u043b\u0438\u043a\u0430\u0446\u0438\u0438")
                last_reason = reason
            if reason is not None:
                await asyncio.sleep(3)
                continue
            row = db.execute("SELECT * FROM queue WHERE status='pending' ORDER BY id LIMIT 1").fetchone()
            ok, errors = [], []
            for ch in channels():
                try:
                    saved_media = json.loads(row["media_json"]) if row["media_json"] else [{"kind": row["kind"], "file_id": row["file_id"]}]
                    caption = row["caption"]
                    extra = setting("links", "").strip()
                    if extra:
                        caption = (caption + "\n" if caption else "") + extra
                    await send_material_to_channel(bot, ch, saved_media, row["price"], caption, row["id"])
                    ok.append(ch)
                except Exception as exc:
                    log.error("Ошибка публикации в канале %s (%s)", ch, type(exc).__name__)
                    errors.append(f"{ch}: ошибка Telegram API ({type(exc).__name__})")
                await asyncio.sleep(0.2)
            status = "sent" if ok and not errors else ("failed" if not ok else "partial")
            stamp = now().isoformat(timespec="seconds")
            db.execute("UPDATE queue SET status=?,published_at=?,last_error=? WHERE id=?",
                       (status, stamp, "; ".join(errors)[:900] or None, row["id"]))
            db.commit()
            set_setting("last_publish_at", stamp)
            log.info("\u041e\u0447\u0435\u0440\u0435\u0434\u044c #%s: %s; \u0443\u0441\u043f\u0435\u0445 %s; \u043e\u0448\u0438\u0431\u043e\u043a %s", row["id"], status, len(ok), len(errors))
            last_reason = object()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.error("Внутренняя ошибка планировщика (проверь серверные логи)")
            await asyncio.sleep(5)

async def main():
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.message.outer_middleware(AdminOnlyMiddleware())
    dp.callback_query.outer_middleware(AdminOnlyMiddleware())
    dp.message.register(start, CommandStart())
    dp.message.register(start, Command("menu"))
    dp.callback_query.register(menu, F.data=="menu")
    dp.callback_query.register(q_add, F.data=="q_add")
    dp.callback_query.register(queue_list, F.data=="q_list")
    dp.callback_query.register(channel_menu, F.data=="channels")
    dp.callback_query.register(channels_clear_confirm, F.data=="channels_clear_confirm")
    dp.callback_query.register(channels_clear_yes, F.data=="channels_clear_yes")
    dp.callback_query.register(channels_clear_no, F.data=="channels_clear_no")
    dp.callback_query.register(delete_posts_confirm, F.data=="delete_posts_confirm")
    dp.callback_query.register(delete_posts_yes, F.data=="delete_posts_yes")
    dp.callback_query.register(delete_posts_no, F.data=="delete_posts_no")
    dp.callback_query.register(channel_add, F.data=="channel_add")
    dp.callback_query.register(channel_remove, F.data=="channel_remove")
    dp.callback_query.register(remove_channel_callback, F.data.startswith("rmch:"))
    dp.callback_query.register(set_interval, F.data=="set_interval")
    dp.callback_query.register(schedule_menu, F.data=="schedule")
    dp.callback_query.register(set_start, F.data=="set_start")
    dp.callback_query.register(set_end, F.data=="set_end")
    dp.callback_query.register(set_links, F.data=="set_links")
    dp.callback_query.register(set_caption, F.data=="set_caption")
    dp.callback_query.register(settings_menu, F.data=="settings")
    dp.callback_query.register(toggle_protect, F.data=="toggle_protect")
    dp.callback_query.register(queue_on, F.data=="queue_on")
    dp.callback_query.register(queue_off, F.data=="queue_off")
    dp.callback_query.register(stats, F.data=="stats")
    dp.callback_query.register(publish_now, F.data=="publish_now")
    dp.callback_query.register(retry_failed, F.data=="retry_failed")
    dp.message.register(receive_media, Flow.media)
    dp.message.register(finish_media, Command("done"), Flow.media_collect)
    dp.message.register(receive_more_video, Flow.media_collect)
    dp.message.register(receive_price, Flow.price)
    dp.message.register(receive_caption, Flow.caption)
    dp.message.register(receive_channel, Flow.add_channel)
    dp.message.register(receive_interval, Flow.interval)
    dp.message.register(receive_start_time, Flow.start_time)
    dp.message.register(receive_end_time, Flow.end_time)
    dp.message.register(receive_links, Flow.links)
    dp.message.register(receive_default_caption, Flow.edit_caption)

    worker = asyncio.create_task(publisher(bot))
    try:
        await dp.start_polling(bot)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await bot.session.close()
        db.close()

if __name__ == "__main__":
    asyncio.run(main())
