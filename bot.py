import asyncio
import json
import logging
import os
import random
import threading
from html import escape
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)


logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


PRAISES = [
    "Есть. Шаг засчитан.",
    "Круто. Это шаг.",
    "Отлично. Движение есть.",
    "Засчитано. Продолжаем.",
    "Сделано. Это в копилку.",
    "Заебись. Красавчик.",
    "Вот это да. Красавчик.",
]

PINGS = ["🎉", "✨", "🧨", "👏", "🔥"]
SALUTES = ["🎆✨🎆", "🎉🎉🎉", "🧨✨👏", "🎇🎇✨", "✨🎊✨"]

CATEGORY_LABELS = {
    "sport": "Спорт",
    "household": "Быт",
    "social": "Соцсети",
    "work": "Работа",
    "rest": "Отдых",
}
CATEGORY_ORDER = ["sport", "household", "social", "work", "rest"]


@dataclass(frozen=True)
class Settings:
    token: str
    bot_mode: str
    data_file: Path
    max_score: int
    daily_cap: int
    tz_name: str

    @property
    def timezone(self) -> ZoneInfo:
        return ZoneInfo(self.tz_name)


class JsonStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self._write({"users": {}})

    def _read(self) -> dict[str, Any]:
        with self.path.open("r", encoding="utf-8") as f:
            return json.load(f)

    def _write(self, data: dict[str, Any]) -> None:
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        tmp_path.replace(self.path)

    def _ensure_user(self, root: dict[str, Any], user_id: int) -> dict[str, Any]:
        users = root.setdefault("users", {})
        user = users.setdefault(str(user_id), {"current_score": 0, "log": []})
        user.setdefault("current_score", 0)
        user.setdefault("log", [])
        return user

    def get_user(self, user_id: int) -> dict[str, Any]:
        with self._lock:
            root = self._read()
            user = self._ensure_user(root, user_id)
            self._write(root)
            return json.loads(json.dumps(user))

    def add_entry(
        self,
        user_id: int,
        text: str,
        points: int,
        timestamp_iso: str,
        category: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            root = self._read()
            user = self._ensure_user(root, user_id)
            entry = {"timestamp": timestamp_iso, "text": text, "points": points}
            if category:
                entry["category"] = category
            user["log"].append(entry)
            user["current_score"] = max(0, user.get("current_score", 0) + points)
            self._write(root)
            return json.loads(json.dumps(user))

    def undo_last(self, user_id: int) -> tuple[dict[str, Any], dict[str, Any] | None]:
        with self._lock:
            root = self._read()
            user = self._ensure_user(root, user_id)
            if not user["log"]:
                self._write(root)
                return json.loads(json.dumps(user)), None
            entry = user["log"].pop()
            user["current_score"] = max(0, user.get("current_score", 0) - int(entry.get("points", 0)))
            self._write(root)
            return json.loads(json.dumps(user)), entry

    def reset_user(self, user_id: int) -> None:
        with self._lock:
            root = self._read()
            user = self._ensure_user(root, user_id)
            user["current_score"] = 0
            user["log"] = []
            self._write(root)

    def set_score(self, user_id: int, score: int) -> dict[str, Any]:
        with self._lock:
            root = self._read()
            user = self._ensure_user(root, user_id)
            user["current_score"] = score
            self._write(root)
            return json.loads(json.dumps(user))


def load_settings() -> Settings:
    load_dotenv()
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is required")

    bot_mode = os.getenv("BOT_MODE", "simple").strip().lower()
    if bot_mode not in {"simple", "manual"}:
        raise RuntimeError("BOT_MODE must be 'simple' or 'manual'")

    data_file = Path(os.getenv("DATA_FILE", "data.json"))
    max_score = int(os.getenv("MAX_SCORE", "100"))
    daily_cap = int(os.getenv("DAILY_CAP", "15"))
    tz_name = os.getenv("TIMEZONE", "Europe/Moscow").strip()
    try:
        ZoneInfo(tz_name)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"Invalid TIMEZONE: {tz_name}") from exc

    return Settings(
        token=token,
        bot_mode=bot_mode,
        data_file=data_file,
        max_score=max_score,
        daily_cap=daily_cap,
        tz_name=tz_name,
    )


def now_local(settings: Settings) -> datetime:
    return datetime.now(timezone.utc).astimezone(settings.timezone)


def parse_ts(ts: str, settings: Settings) -> datetime:
    return datetime.fromisoformat(ts).astimezone(settings.timezone)


def category_label(category_key: str | None) -> str:
    return CATEGORY_LABELS.get(str(category_key or "").strip(), "Без категории")


def render_progress_bar(score: int, max_score: int, cells: int = 10) -> str:
    if max_score <= 0:
        max_score = 100
    ratio = max(0, min(score, max_score)) / max_score
    filled = round(ratio * cells)
    percent = round(ratio * 100)
    return f"{'🟩' * filled}{'⬜' * (cells - filled)} {percent}%"


def count_actions(log_entries: list[dict[str, Any]], settings: Settings) -> tuple[int, int, int]:
    now = now_local(settings)
    today = now.date()
    week_start = now - timedelta(days=7)
    today_count = 0
    week_count = 0
    today_points = 0

    for entry in log_entries:
        ts = parse_ts(entry["timestamp"], settings)
        if ts.date() == today:
            today_count += 1
            today_points += int(entry.get("points", 0))
        if ts >= week_start:
            week_count += 1

    return today_count, week_count, today_points


def today_category_counts(log_entries: list[dict[str, Any]], settings: Settings) -> dict[str, int]:
    today = now_local(settings).date()
    counts = {key: 0 for key in CATEGORY_ORDER}
    for entry in log_entries:
        ts = parse_ts(entry["timestamp"], settings)
        if ts.date() != today:
            continue
        key = str(entry.get("category", "")).strip()
        if key in counts:
            counts[key] += 1
    return counts


def format_status(user: dict[str, Any], settings: Settings) -> str:
    score = min(int(user.get("current_score", 0)), settings.max_score)
    log_entries = user.get("log", [])
    today_count, week_count, _ = count_actions(log_entries, settings)
    bar = render_progress_bar(score, settings.max_score)
    lines = [
        f"Автономность: <b>{score}/{settings.max_score}</b>\n"
        f"{bar}\n"
        f"Сегодня действий: <b>{today_count}</b>\n"
        f"За 7 дней: <b>{week_count}</b>"
    ]
    category_counts = today_category_counts(log_entries, settings)
    parts = [
        f"{CATEGORY_LABELS[key]}: <b>{category_counts[key]}</b>"
        for key in CATEGORY_ORDER
        if category_counts.get(key, 0) > 0
    ]
    if parts:
        lines.append("Сегодня по категориям: " + " | ".join(parts))
    return "\n".join(lines)


def build_undo_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("Отменить последнее", callback_data="undo_last")]]
    )


def build_reset_confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Да", callback_data="reset_yes"),
                InlineKeyboardButton("Нет", callback_data="reset_no"),
            ]
        ]
    )


def build_difficulty_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Лёгкое (+1)", callback_data="points:1")],
            [InlineKeyboardButton("Среднее (+3)", callback_data="points:3")],
            [InlineKeyboardButton("Сложное (+5)", callback_data="points:5")],
        ]
    )


def build_category_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Спорт", callback_data="cat:sport"),
                InlineKeyboardButton("Быт", callback_data="cat:household"),
            ],
            [
                InlineKeyboardButton("Соцсети", callback_data="cat:social"),
                InlineKeyboardButton("Работа", callback_data="cat:work"),
            ],
            [InlineKeyboardButton("Отдых", callback_data="cat:rest")],
        ]
    )


def effective_award(
    requested_points: int,
    user: dict[str, Any],
    settings: Settings,
) -> tuple[int, list[str]]:
    reasons: list[str] = []
    requested_points = max(0, requested_points)
    current_score = int(user.get("current_score", 0))
    log_entries = user.get("log", [])
    _, _, today_points = count_actions(log_entries, settings)

    effective = requested_points
    if settings.daily_cap > 0:
        remaining_daily = max(0, settings.daily_cap - today_points)
        if remaining_daily <= 0:
            return 0, ["Дневной лимит на сегодня достигнут."]
        if effective > remaining_daily:
            effective = remaining_daily
            reasons.append("ограничено дневным лимитом")

    remaining_score = max(0, settings.max_score - current_score)
    if remaining_score <= 0:
        return 0, ["Шкала уже заполнена: 100/100."]
    if effective > remaining_score:
        effective = remaining_score
        reasons.append("достигнут потолок шкалы")

    return effective, reasons


def praise_message(points: int, reasons: list[str]) -> str:
    phrase = random.choice(PRAISES)
    ping = random.choice(PINGS)
    salute = random.choice(SALUTES)
    reason_text = f" ({', '.join(reasons)})" if reasons else ""
    return f"Засчитано: +{points}{reason_text}\n{phrase} {ping}\n{salute}"


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    mode_hint = "simple (+1 за любое действие)" if settings.bot_mode == "simple" else "manual (выбор +1/+3/+5)"
    text = (
        "Бот автономности запущен.\n"
        f"Режим: <b>{mode_hint}</b>\n\n"
        "Пиши любое действие текстом.\n"
        "Команды: /status /log /undo /reset"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    store: JsonStore = context.application.bot_data["store"]
    settings: Settings = context.application.bot_data["settings"]
    user = store.get_user(update.effective_user.id)
    if user["current_score"] > settings.max_score:
        user = store.set_score(update.effective_user.id, settings.max_score)
    await update.message.reply_text(format_status(user, settings), parse_mode=ParseMode.HTML)


async def log_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    store: JsonStore = context.application.bot_data["store"]
    settings: Settings = context.application.bot_data["settings"]
    user = store.get_user(update.effective_user.id)
    entries = user.get("log", [])
    if not entries:
        await update.message.reply_text("Журнал пока пуст.")
        return

    lines = ["Последние записи:"]
    for entry in reversed(entries[-10:]):
        ts = parse_ts(entry["timestamp"], settings).strftime("%d.%m %H:%M")
        text = str(entry.get("text", "")).strip()
        points = int(entry.get("points", 0))
        cat = category_label(entry.get("category"))
        lines.append(f"• {ts} | {cat} | +{points} | {text}")
    await update.message.reply_text("\n".join(lines))


async def undo_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _undo_last(update, context, via_callback=False)


async def reset_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Сбросить прогресс и журнал?",
        reply_markup=build_reset_confirm_keyboard(),
    )


async def text_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return

    text = update.message.text.strip()
    if not text:
        await update.message.reply_text("Напиши действие текстом, чтобы засчитать шаг.")
        return

    context.user_data["pending_action_text"] = text
    context.user_data.pop("pending_action_category", None)
    await update.message.reply_text(
        "Выбери категорию:",
        reply_markup=build_category_keyboard(),
    )


async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    await query.answer()

    data = query.data or ""
    if data == "undo_last":
        await _undo_last(update, context, via_callback=True)
        return
    if data == "reset_yes":
        await _reset_confirmed(update, context)
        return
    if data == "reset_no":
        await query.edit_message_text("Сброс отменён.")
        return
    if data.startswith("cat:"):
        category_key = data.split(":", 1)[1].strip()
        if category_key not in CATEGORY_LABELS:
            await query.edit_message_text("Не удалось распознать категорию.")
            return
        pending_text = str(context.user_data.get("pending_action_text", "")).strip()
        if not pending_text:
            await query.edit_message_text("Нет ожидающего действия. Отправь текст заново.")
            return
        context.user_data["pending_action_category"] = category_key
        settings: Settings = context.application.bot_data["settings"]
        if settings.bot_mode == "simple":
            context.user_data.pop("pending_action_text", None)
            context.user_data.pop("pending_action_category", None)
            await _apply_action(
                update,
                context,
                pending_text,
                requested_points=1,
                category_key=category_key,
                via_callback=True,
            )
            return
        await query.edit_message_text(
            f"Категория: {CATEGORY_LABELS[category_key]}\nОценка сложности?",
            reply_markup=build_difficulty_keyboard(),
        )
        return
    if data.startswith("points:"):
        raw = data.split(":", 1)[1]
        try:
            requested_points = int(raw)
        except ValueError:
            await query.edit_message_text("Не удалось распознать выбор.")
            return
        pending_text = str(context.user_data.pop("pending_action_text", "")).strip()
        pending_category = str(context.user_data.pop("pending_action_category", "")).strip()
        if not pending_text:
            await query.edit_message_text("Нет ожидающего действия. Отправь текст заново.")
            return
        if pending_category not in CATEGORY_LABELS:
            await query.edit_message_text("Сначала выбери категорию. Отправь текст заново.")
            return
        await _apply_action(
            update,
            context,
            pending_text,
            requested_points=requested_points,
            category_key=pending_category,
            via_callback=True,
        )
        return


async def _apply_action(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    requested_points: int,
    category_key: str,
    via_callback: bool = False,
) -> None:
    store: JsonStore = context.application.bot_data["store"]
    settings: Settings = context.application.bot_data["settings"]
    user_id = update.effective_user.id
    user = store.get_user(user_id)

    effective_points, reasons = effective_award(requested_points, user, settings)
    if effective_points <= 0:
        msg = reasons[0] if reasons else "Не удалось начислить баллы."
        if via_callback and update.callback_query:
            await update.callback_query.edit_message_text(msg)
        else:
            await update.message.reply_text(msg)
        return

    ts = now_local(settings).isoformat()
    user = store.add_entry(
        user_id,
        text=text,
        points=effective_points,
        timestamp_iso=ts,
        category=category_key,
    )
    if user["current_score"] > settings.max_score:
        user = store.set_score(user_id, settings.max_score)

    score = min(int(user.get("current_score", 0)), settings.max_score)
    bar = render_progress_bar(score, settings.max_score)
    category_text = category_label(category_key)
    message = (
        f"{praise_message(effective_points, reasons)}\n\n"
        f"Категория: <b>{category_text}</b>\n"
        f"Автономность: <b>{score}/{settings.max_score}</b>\n"
        f"{bar}"
    )

    if via_callback and update.callback_query:
        await update.callback_query.edit_message_text(message, parse_mode=ParseMode.HTML)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Можно продолжать присылать действия.",
            reply_markup=build_undo_keyboard(),
        )
    else:
        await update.message.reply_text(
            message,
            parse_mode=ParseMode.HTML,
            reply_markup=build_undo_keyboard(),
        )


async def _undo_last(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    via_callback: bool,
) -> None:
    store: JsonStore = context.application.bot_data["store"]
    settings: Settings = context.application.bot_data["settings"]
    user, entry = store.undo_last(update.effective_user.id)
    if entry is None:
        text = "Нечего отменять."
    else:
        if user["current_score"] > settings.max_score:
            user = store.set_score(update.effective_user.id, settings.max_score)
        text = (
            f"Последнее действие удалено: {escape(str(entry.get('text', '')))}\n"
            f"Категория: {escape(category_label(entry.get('category')))}\n"
            f"Откат: -{int(entry.get('points', 0))}\n\n"
            f"{format_status(user, settings)}"
        )

    if via_callback and update.callback_query:
        await update.callback_query.edit_message_text(text, parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def _reset_confirmed(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    store: JsonStore = context.application.bot_data["store"]
    settings: Settings = context.application.bot_data["settings"]
    store.reset_user(update.effective_user.id)
    user = store.get_user(update.effective_user.id)
    text = f"Сброшено.\n\n{format_status(user, settings)}"
    await update.callback_query.edit_message_text(text, parse_mode=ParseMode.HTML)


def build_app(settings: Settings) -> Application:
    app = Application.builder().token(settings.token).build()
    app.bot_data["settings"] = settings
    app.bot_data["store"] = JsonStore(settings.data_file)

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("log", log_cmd))
    app.add_handler(CommandHandler("undo", undo_cmd))
    app.add_handler(CommandHandler("reset", reset_cmd))
    app.add_handler(CallbackQueryHandler(callbacks))
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, text_action)
    )
    return app


def main() -> None:
    settings = load_settings()
    app = build_app(settings)
    logger.info("Starting bot in mode=%s data=%s", settings.bot_mode, settings.data_file)
    # Python 3.14 no longer creates a default event loop automatically.
    asyncio.set_event_loop(asyncio.new_event_loop())
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
