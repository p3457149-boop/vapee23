
from __future__ import annotations

import asyncio
import json
import os
import random
import sqlite3
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from html import escape
from typing import Any

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse


def env_str(name: str, default: str = "") -> str:
    return (os.getenv(name, default) or default).strip()


def env_int(name: str, default: int) -> int:
    try:
        return int(env_str(name, str(default)))
    except Exception:
        return default


def env_bool(name: str, default: bool) -> bool:
    return env_str(name, "true" if default else "false").lower() in {"1", "true", "yes", "y", "on"}


BOT_TOKEN = env_str("BOT_TOKEN")
ADMIN_ID = env_int("ADMIN_ID", 0)
BASE_URL = env_str("BASE_URL")
WEBHOOK_SECRET = env_str("WEBHOOK_SECRET", "change-me-webhook-secret")
PAYMENT_PRICE_RUB = env_int("PAYMENT_PRICE_RUB", 499)
CURRENCY = env_str("CURRENCY", "RUB")
APP_NAME = env_str("APP_NAME", "TrustCheck Premium")
PYTHON_VERSION = env_str("PYTHON_VERSION", "3.12.10")
WEBHOOK_ENABLED = env_bool("WEBHOOK_ENABLED", True)

YOOKASSA_SHOP_ID = env_str("YOOKASSA_SHOP_ID")
YOOKASSA_SECRET_KEY = env_str("YOOKASSA_SECRET_KEY")

DEFAULT_APPROVAL_THRESHOLD = env_int("APPROVAL_THRESHOLD", 72)
DEFAULT_MANUAL_THRESHOLD = env_int("MANUAL_THRESHOLD", 48)
DEFAULT_ANALYSIS_MIN = env_int("ANALYSIS_MIN_SEC", 9)
DEFAULT_ANALYSIS_MAX = env_int("ANALYSIS_MAX_SEC", 14)

DB_PATH = env_str("DB_PATH", "trustcheck.db")

if not BOT_TOKEN:
    # keep importable for Render logs; actual startup will raise clearer error
    pass


def db_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    conn = db_conn()
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            username TEXT,
            full_name TEXT,
            phone TEXT,
            age TEXT,
            city TEXT,
            employment TEXT,
            monthly_income TEXT,
            housing_goal TEXT,
            known_debts TEXT,
            contact_label TEXT,
            notes TEXT,
            consent INTEGER DEFAULT 0,
            status TEXT DEFAULT 'draft',
            payment_status TEXT DEFAULT 'free',
            payment_id TEXT,
            decision TEXT,
            approved INTEGER DEFAULT 0,
            score INTEGER DEFAULT 0,
            approval_probability INTEGER DEFAULT 0,
            risk_index INTEGER DEFAULT 0,
            report_text TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    conn.commit()

    defaults = {
        "price_rub": str(PAYMENT_PRICE_RUB),
        "approval_threshold": str(DEFAULT_APPROVAL_THRESHOLD),
        "manual_threshold": str(DEFAULT_MANUAL_THRESHOLD),
        "analysis_min_sec": str(DEFAULT_ANALYSIS_MIN),
        "analysis_max_sec": str(DEFAULT_ANALYSIS_MAX),
        "app_name": APP_NAME,
        "report_mode": "detailed",
    }
    for k, v in defaults.items():
        cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))
    conn.commit()
    conn.close()


def setting(key: str, default: str = "") -> str:
    conn = db_conn()
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    conn = db_conn()
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    conn.commit()
    conn.close()


def price_rub() -> int:
    return int(setting("price_rub", str(PAYMENT_PRICE_RUB)))


def approval_threshold() -> int:
    return int(setting("approval_threshold", str(DEFAULT_APPROVAL_THRESHOLD)))


def manual_threshold() -> int:
    return int(setting("manual_threshold", str(DEFAULT_MANUAL_THRESHOLD)))


def analysis_range() -> tuple[int, int]:
    a = int(setting("analysis_min_sec", str(DEFAULT_ANALYSIS_MIN)))
    b = int(setting("analysis_max_sec", str(DEFAULT_ANALYSIS_MAX)))
    if a > b:
        a, b = b, a
    return a, b


def app_title() -> str:
    return setting("app_name", APP_NAME)


def now_iso() -> str:
    return datetime.utcnow().replace(microsecond=0).isoformat() + "Z"


def is_admin(user_id: int | None) -> bool:
    return bool(user_id and ADMIN_ID and int(user_id) == int(ADMIN_ID))


def create_request(user_id: int, username: str | None, payload: dict[str, Any]) -> int:
    conn = db_conn()
    ts = now_iso()
    cur = conn.execute(
        """
        INSERT INTO requests (
            user_id, username, full_name, phone, age, city, employment, monthly_income,
            housing_goal, known_debts, contact_label, notes, consent, status, payment_status, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'created', ?, ?, ?)
        """,
        (
            user_id,
            username or "",
            payload.get("full_name", ""),
            payload.get("phone", ""),
            payload.get("age", ""),
            payload.get("city", ""),
            payload.get("employment", ""),
            payload.get("monthly_income", ""),
            payload.get("housing_goal", ""),
            payload.get("known_debts", ""),
            payload.get("contact_label", ""),
            payload.get("notes", ""),
            1 if payload.get("consent") else 0,
            "free" if is_admin(user_id) else "pending",
            ts,
            ts,
        ),
    )
    rid = int(cur.lastrowid)
    conn.commit()
    conn.close()
    return rid


def get_request(request_id: int) -> sqlite3.Row | None:
    conn = db_conn()
    row = conn.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
    conn.close()
    return row


def get_latest_request_for_user(user_id: int) -> sqlite3.Row | None:
    conn = db_conn()
    row = conn.execute(
        "SELECT * FROM requests WHERE user_id = ? ORDER BY id DESC LIMIT 1",
        (user_id,),
    ).fetchone()
    conn.close()
    return row


def mark_paid(request_id: int, payment_id: str = "") -> None:
    conn = db_conn()
    conn.execute(
        "UPDATE requests SET payment_status = 'paid', payment_id = ?, updated_at = ? WHERE id = ?",
        (payment_id, now_iso(), request_id),
    )
    conn.commit()
    conn.close()


def mark_status(request_id: int, status: str) -> None:
    conn = db_conn()
    conn.execute(
        "UPDATE requests SET status = ?, updated_at = ? WHERE id = ?",
        (status, now_iso(), request_id),
    )
    conn.commit()
    conn.close()


def save_report(request_id: int, decision: str, approved: bool, score: int, approval_prob: int, risk_index: int, report_text: str) -> None:
    conn = db_conn()
    conn.execute(
        """
        UPDATE requests
        SET decision = ?, approved = ?, score = ?, approval_probability = ?, risk_index = ?, report_text = ?, status = 'reported', updated_at = ?
        WHERE id = ?
        """,
        (decision, 1 if approved else 0, score, approval_prob, risk_index, report_text, now_iso(), request_id),
    )
    conn.commit()
    conn.close()


def list_recent(limit: int = 8) -> list[sqlite3.Row]:
    conn = db_conn()
    rows = conn.execute(
        "SELECT * FROM requests ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    conn.close()
    return rows


def list_pending(limit: int = 8) -> list[sqlite3.Row]:
    conn = db_conn()
    rows = conn.execute(
        "SELECT * FROM requests WHERE payment_status != 'paid' AND payment_status != 'free' ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    conn.close()
    return rows


def stats() -> dict[str, int]:
    conn = db_conn()
    total = conn.execute("SELECT COUNT(*) c FROM requests").fetchone()["c"]
    paid = conn.execute("SELECT COUNT(*) c FROM requests WHERE payment_status = 'paid'").fetchone()["c"]
    approved = conn.execute("SELECT COUNT(*) c FROM requests WHERE approved = 1").fetchone()["c"]
    rejected = conn.execute("SELECT COUNT(*) c FROM requests WHERE decision = 'Не одобрено'").fetchone()["c"]
    manual = conn.execute("SELECT COUNT(*) c FROM requests WHERE decision = 'Ручная проверка'").fetchone()["c"]
    conn.close()
    return {"total": total, "paid": paid, "approved": approved, "rejected": rejected, "manual": manual}


def safe_int_from_text(text: str) -> int | None:
    m = "".join(ch for ch in text if ch.isdigit())
    if not m:
        return None
    try:
        return int(m)
    except Exception:
        return None


@dataclass
class Report:
    approved: bool
    decision: str
    score: int
    approval_probability: int
    risk_index: int
    profile_summary: str
    strengths: list[str]
    risks: list[str]
    request_more: list[str]
    consistency: str
    raw_data_block: str

    def to_text(self) -> str:
        approved_text = "ДА" if self.approved else "НЕТ"
        strengths_block = "\n".join(f"• {x}" for x in self.strengths) if self.strengths else "• Явных положительных факторов немного."
        risks_block = "\n".join(f"• {x}" for x in self.risks) if self.risks else "• Критичных рисков не найдено."
        request_more_block = "\n".join(f"• {x}" for x in self.request_more) if self.request_more else "• Дополнительные документы не обязательны."
        return (
            f"<b>Итог по анкете</b>\n"
            f"Одобрено: <b>{approved_text}</b>\n"
            f"Решение: <b>{escape(self.decision)}</b>\n"
            f"Балл надежности: <b>{self.score}/100</b>\n"
            f"Вероятность одобрения: <b>{self.approval_probability}%</b>\n"
            f"Индекс риска: <b>{self.risk_index}%</b>\n\n"
            f"<b>Профиль клиента</b>\n{escape(self.profile_summary)}\n\n"
            f"<b>Инфо о клиенте</b>\n{escape(self.raw_data_block)}\n\n"
            f"<b>Положительные сигналы</b>\n{escape(strengths_block)}\n\n"
            f"<b>Факторы риска</b>\n{escape(risks_block)}\n\n"
            f"<b>Согласованность анкеты</b>\n{escape(self.consistency)}\n\n"
            f"<b>Что запросить дополнительно</b>\n{escape(request_more_block)}"
        )


def build_report(data: dict[str, str]) -> Report:
    score = 50
    strengths: list[str] = []
    risks: list[str] = []
    request_more: list[str] = []

    full_name = data.get("full_name", "").strip()
    phone = data.get("phone", "").strip()
    age = data.get("age", "").strip()
    city = data.get("city", "").strip()
    employment = data.get("employment", "").strip()
    income_text = data.get("monthly_income", "").strip()
    housing_goal = data.get("housing_goal", "").strip()
    known_debts = data.get("known_debts", "").strip().lower()
    contact_label = data.get("contact_label", "").strip()
    notes = data.get("notes", "").strip()

    if full_name and len(full_name.split()) >= 2:
        score += 8
        strengths.append("Указаны полные анкетные данные.")
    else:
        score -= 8
        risks.append("Анкета заполнена не полностью по ФИО.")
        request_more.append("Запросить полное имя и документ, подтверждающий личность.")

    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) >= 10:
        score += 6
        strengths.append("Номер телефона заполнен в полном формате.")
    else:
        score -= 12
        risks.append("Телефон указан неполно или в нестандартном формате.")
        request_more.append("Попросить актуальный номер телефона и подтверждение контакта.")

    age_n = safe_int_from_text(age or "")
    if age_n is not None:
        if 23 <= age_n <= 60:
            score += 7
            strengths.append("Возраст находится в рабочем и платежеспособном диапазоне.")
        elif 18 <= age_n < 23:
            score -= 3
            risks.append("Молодой возраст — данных для устойчивой оценки может быть меньше.")
        elif age_n < 18:
            score -= 40
            risks.append("Возраст не подходит для принятия решения.")
        else:
            score -= 2
    else:
        risks.append("Возраст не указан.")
        request_more.append("Уточнить возраст или дату рождения.")

    if city:
        score += 3
        strengths.append("Указан город проживания.")
    else:
        risks.append("Не указан город проживания.")

    if employment:
        if any(word in employment.lower() for word in ["работ", "ип", "ооо", "самозан", "фрил", "предпри"]):
            score += 8
            strengths.append("Есть описание занятости или источника дохода.")
        else:
            score += 3
            strengths.append("Информация о занятости указана.")
    else:
        score -= 12
        risks.append("Не указана работа или источник дохода.")
        request_more.append("Запросить место работы, должность или альтернативный источник дохода.")

    income_n = safe_int_from_text(income_text)
    if income_n is not None:
        if income_n >= 120000:
            score += 12
            strengths.append("Высокий заявленный ежемесячный доход.")
        elif income_n >= 70000:
            score += 8
            strengths.append("Доход выглядит достаточным для базовой финансовой нагрузки.")
        elif income_n >= 40000:
            score += 3
            strengths.append("Указан умеренный доход.")
        else:
            score -= 6
            risks.append("Низкий заявленный доход — выше риск просрочки или отказа.")
            request_more.append("Уточнить дополнительные источники дохода.")
    else:
        score -= 10
        risks.append("Доход не указан или указан непонятно.")
        request_more.append("Запросить справку о доходах или выписку.")

    if housing_goal:
        score += 4
        strengths.append("Цель обращения сформулирована.")
    else:
        risks.append("Не указана цель обращения / формат сделки.")

    if known_debts:
        if any(word in known_debts for word in ["нет", "не имею", "отсутств"]):
            score += 6
            strengths.append("Клиент указывает отсутствие текущих долговых обязательств.")
        elif any(word in known_debts for word in ["есть", "кредит", "займ", "ипот", "расср"]):
            score -= 9
            risks.append("Есть указание на текущую долговую нагрузку.")
            request_more.append("Запросить детализацию текущих долгов и ежемесячных платежей.")
    else:
        risks.append("Информация о долгах не указана.")
        request_more.append("Уточнить наличие действующих кредитов/займов.")

    if contact_label:
        score += 2
        strengths.append("Есть дополнительная пометка по контакту / способу сохранения.")
    if notes and len(notes) >= 15:
        score += 2
        strengths.append("Есть дополнительные пояснения по клиенту.")

    contradictions = 0
    if income_n is not None and income_n < 40000 and any(word in housing_goal.lower() for word in ["ипот", "дорог", "квартира", "аренда квартиры"]):
        contradictions += 1
    if age_n is not None and age_n < 20 and employment == "":
        contradictions += 1

    if contradictions == 0:
        consistency = "Сильных противоречий в анкете не выявлено."
        score += 4
    elif contradictions == 1:
        consistency = "Есть 1 спорный момент — лучше проверить вручную."
        score -= 6
        risks.append("Замечено одно значимое несоответствие между полями анкеты.")
    else:
        consistency = "Есть несколько несоответствий в анкете — требуется ручная проверка."
        score -= 14
        risks.append("Замечено несколько несоответствий между данными анкеты.")
        request_more.append("Запросить подтверждающие документы и провести ручную верификацию.")

    score = max(1, min(99, score))
    risk_index = max(1, min(99, 100 - score))
    approval_prob = max(1, min(99, score + 3))

    if score >= approval_threshold():
        decision = "Одобрено"
        approved = True
    elif score >= manual_threshold():
        decision = "Ручная проверка"
        approved = False
    else:
        decision = "Не одобрено"
        approved = False

    profile_summary = (
        f"Клиент {full_name or 'без полного имени'}; "
        f"город: {city or 'не указан'}; "
        f"занятость: {employment or 'не указана'}; "
        f"доход: {income_text or 'не указан'}; "
        f"цель: {housing_goal or 'не указана'}."
    )
    raw_data_block = (
        f"ФИО: {full_name or '—'}\n"
        f"Телефон: {phone or '—'}\n"
        f"Возраст: {age or '—'}\n"
        f"Город: {city or '—'}\n"
        f"Занятость: {employment or '—'}\n"
        f"Доход: {income_text or '—'}\n"
        f"Цель: {housing_goal or '—'}\n"
        f"Долги: {data.get('known_debts') or '—'}\n"
        f"Как сохранен / пометка: {contact_label or '—'}\n"
        f"Комментарий: {notes or '—'}"
    )
    return Report(
        approved=approved,
        decision=decision,
        score=score,
        approval_probability=approval_prob,
        risk_index=risk_index,
        profile_summary=profile_summary,
        strengths=strengths,
        risks=risks,
        request_more=request_more,
        consistency=consistency,
        raw_data_block=raw_data_block,
    )


class Intake(StatesGroup):
    full_name = State()
    phone = State()
    age = State()
    city = State()
    employment = State()
    monthly_income = State()
    housing_goal = State()
    known_debts = State()
    contact_label = State()
    notes = State()
    consent = State()


class AdminEdit(StatesGroup):
    waiting = State()


storage = MemoryStorage()
bot = Bot(BOT_TOKEN, parse_mode=ParseMode.HTML) if BOT_TOKEN else None
dp = Dispatcher(storage=storage)
router = Router()
dp.include_router(router)


def kb_main(user_id: int) -> ReplyKeyboardMarkup:
    rows = [[KeyboardButton(text="🔎 Новая проверка")], [KeyboardButton(text="📄 Моя последняя заявка")]]
    if is_admin(user_id):
        rows.append([KeyboardButton(text="🛡 Админка")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def kb_after_create(is_free: bool) -> InlineKeyboardMarkup:
    buttons = []
    if is_free:
        buttons.append([InlineKeyboardButton(text="🚀 Запустить анализ", callback_data="analyze_latest")])
    else:
        buttons.append([InlineKeyboardButton(text=f"💳 Оплатить {price_rub()} ₽", callback_data="pay_latest")])
        buttons.append([InlineKeyboardButton(text="🧪 Тестовая оплата", callback_data="demo_pay_latest")])
    buttons.append([InlineKeyboardButton(text="📄 Показать анкету", callback_data="show_latest")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def kb_admin() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📊 Статистика", callback_data="admin_stats")],
            [InlineKeyboardButton(text="🧾 Последние заявки", callback_data="admin_recent")],
            [InlineKeyboardButton(text="💸 Ждут оплаты", callback_data="admin_pending")],
            [InlineKeyboardButton(text="⚙️ Настройки", callback_data="admin_settings")],
            [InlineKeyboardButton(text="🧪 Отметить последнюю как оплачено", callback_data="admin_mark_latest_paid")],
        ]
    )


def admin_settings_text() -> str:
    amin, amax = analysis_range()
    return (
        "<b>Текущие настройки бота</b>\n"
        f"Название: <b>{escape(app_title())}</b>\n"
        f"Цена проверки: <b>{price_rub()} ₽</b>\n"
        f"Порог одобрения: <b>{approval_threshold()}</b>\n"
        f"Порог ручной проверки: <b>{manual_threshold()}</b>\n"
        f"Время анализа: <b>{amin}-{amax} сек</b>\n\n"
        "Чтобы поменять параметр, отправьте команду:\n"
        "<code>/set price 499</code>\n"
        "<code>/set approval 72</code>\n"
        "<code>/set manual 48</code>\n"
        "<code>/set analysis_min 9</code>\n"
        "<code>/set analysis_max 14</code>\n"
        "<code>/set app_name TrustCheck Premium</code>"
    )


def format_request_short(row: sqlite3.Row) -> str:
    return (
        f"#{row['id']} • {row['full_name'] or 'Без имени'}\n"
        f"Телефон: {row['phone'] or '—'}\n"
        f"Оплата: {row['payment_status']}\n"
        f"Решение: {row['decision'] or 'ещё нет'}\n"
        f"Балл: {row['score'] or 0}/100\n"
        f"Создано: {row['created_at']}"
    )


async def send_analysis_progress(message: Message) -> None:
    amin, amax = analysis_range()
    total = random.randint(amin, amax)
    checkpoints = [
        (0.12, "Проверяю анкетные данные…"),
        (0.32, "Сопоставляю долговую нагрузку и доход…"),
        (0.56, "Оцениваю признаки риска и стабильности…"),
        (0.78, "Формирую профиль клиента…"),
        (0.93, "Готовлю итоговый вердикт…"),
    ]
    sent = await message.answer("⏳ Запускаю проверку…")
    started = time.time()
    for fraction, text in checkpoints:
        target = started + total * fraction
        await asyncio.sleep(max(0, target - time.time()))
        percent = int(fraction * 100)
        await sent.edit_text(f"⏳ {text}\nПрогресс: <b>{percent}%</b>")
    await asyncio.sleep(max(0, started + total - time.time()))
    await sent.edit_text("✅ Анализ завершён. Формирую отчёт…")


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    text = (
        f"<b>{escape(app_title())}</b>\n"
        "Сервис скоринговой оценки клиента по анкете и согласию.\n\n"
        "Что внутри:\n"
        "• подробный отчёт по анкете\n"
        "• итоговый балл из 100\n"
        "• решение: одобрено / ручная проверка / не одобрено\n"
        "• оценка факторов риска\n\n"
        "Нажмите <b>🔎 Новая проверка</b>, чтобы начать."
    )
    await message.answer(text, reply_markup=kb_main(message.from_user.id))


@router.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    if not is_admin(message.from_user.id):
        return
    await message.answer("<b>Админка</b>\nУправление ботом и заявками.", reply_markup=kb_admin())


@router.message(Command("set"))
async def cmd_set(message: Message) -> None:
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split(maxsplit=2)
    if len(parts) < 3:
        await message.answer("Пример: <code>/set price 499</code>")
        return
    key_map = {
        "price": "price_rub",
        "approval": "approval_threshold",
        "manual": "manual_threshold",
        "analysis_min": "analysis_min_sec",
        "analysis_max": "analysis_max_sec",
        "app_name": "app_name",
    }
    key = key_map.get(parts[1].strip().lower())
    if not key:
        await message.answer("Неизвестный параметр.")
        return
    set_setting(key, parts[2].strip())
    await message.answer("✅ Настройка обновлена.\n\n" + admin_settings_text())


@router.message(F.text == "🛡 Админка")
async def admin_menu_msg(message: Message) -> None:
    if not is_admin(message.from_user.id):
        return
    await message.answer("<b>Админка</b>\nВыберите раздел.", reply_markup=kb_admin())


@router.message(F.text == "🔎 Новая проверка")
async def start_intake(message: Message, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(Intake.full_name)
    await message.answer("Введите <b>ФИО клиента</b>:", reply_markup=ReplyKeyboardRemove())


@router.message(F.text == "📄 Моя последняя заявка")
async def latest_info(message: Message) -> None:
    row = get_latest_request_for_user(message.from_user.id)
    if not row:
        await message.answer("У вас пока нет заявок.", reply_markup=kb_main(message.from_user.id))
        return
    if row["report_text"]:
        await message.answer(row["report_text"], reply_markup=kb_main(message.from_user.id))
    else:
        text = format_request_short(row)
        extra = "\n\nОплата требуется." if row["payment_status"] not in {"paid", "free"} else "\n\nМожно запускать анализ."
        await message.answer(text + extra, reply_markup=kb_main(message.from_user.id))


@router.message(Intake.full_name)
async def intake_full_name(message: Message, state: FSMContext) -> None:
    await state.update_data(full_name=message.text.strip())
    await state.set_state(Intake.phone)
    await message.answer("Введите <b>номер телефона</b> клиента:")


@router.message(Intake.phone)
async def intake_phone(message: Message, state: FSMContext) -> None:
    await state.update_data(phone=message.text.strip())
    await state.set_state(Intake.age)
    await message.answer("Введите <b>возраст</b> клиента:")


@router.message(Intake.age)
async def intake_age(message: Message, state: FSMContext) -> None:
    await state.update_data(age=message.text.strip())
    await state.set_state(Intake.city)
    await message.answer("Введите <b>город проживания</b>:")


@router.message(Intake.city)
async def intake_city(message: Message, state: FSMContext) -> None:
    await state.update_data(city=message.text.strip())
    await state.set_state(Intake.employment)
    await message.answer("Введите <b>занятость / место работы</b>:")


@router.message(Intake.employment)
async def intake_employment(message: Message, state: FSMContext) -> None:
    await state.update_data(employment=message.text.strip())
    await state.set_state(Intake.monthly_income)
    await message.answer("Введите <b>ежемесячный доход</b>:")


@router.message(Intake.monthly_income)
async def intake_income(message: Message, state: FSMContext) -> None:
    await state.update_data(monthly_income=message.text.strip())
    await state.set_state(Intake.housing_goal)
    await message.answer("Введите <b>цель сделки</b> (рассрочка / аренда / займ и т.д.):")


@router.message(Intake.housing_goal)
async def intake_goal(message: Message, state: FSMContext) -> None:
    await state.update_data(housing_goal=message.text.strip())
    await state.set_state(Intake.known_debts)
    await message.answer("Есть ли <b>известные долги / кредиты</b>? Напишите кратко:")


@router.message(Intake.known_debts)
async def intake_debts(message: Message, state: FSMContext) -> None:
    await state.update_data(known_debts=message.text.strip())
    await state.set_state(Intake.contact_label)
    await message.answer("Как контакт сохранён / пометка по клиенту (если есть):")


@router.message(Intake.contact_label)
async def intake_contact_label(message: Message, state: FSMContext) -> None:
    await state.update_data(contact_label=message.text.strip())
    await state.set_state(Intake.notes)
    await message.answer("Дополнительный комментарий по клиенту:")


@router.message(Intake.notes)
async def intake_notes(message: Message, state: FSMContext) -> None:
    await state.update_data(notes=message.text.strip())
    await state.set_state(Intake.consent)
    kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="✅ Согласие получено")], [KeyboardButton(text="❌ Отмена")]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )
    await message.answer(
        "Подтвердите, что есть <b>согласие на обработку персональных данных</b>.",
        reply_markup=kb,
    )


@router.message(Intake.consent)
async def intake_consent(message: Message, state: FSMContext) -> None:
    if message.text == "❌ Отмена":
        await state.clear()
        await message.answer("Отменено.", reply_markup=kb_main(message.from_user.id))
        return
    consent = message.text == "✅ Согласие получено"
    data = await state.get_data()
    data["consent"] = consent
    if not consent:
        await message.answer("Без согласия проверка недоступна.", reply_markup=kb_main(message.from_user.id))
        await state.clear()
        return

    rid = create_request(message.from_user.id, message.from_user.username, data)
    row = get_request(rid)
    await state.clear()

    text = (
        f"<b>Заявка #{rid} создана</b>\n"
        f"Клиент: <b>{escape(row['full_name'] or '—')}</b>\n"
        f"Телефон: <b>{escape(row['phone'] or '—')}</b>\n"
        f"Статус оплаты: <b>{escape(row['payment_status'])}</b>\n"
    )
    free = row["payment_status"] == "free"
    if free:
        text += "\nДля этой заявки анализ доступен сразу."
    else:
        text += f"\nДля продолжения требуется оплата: <b>{price_rub()} ₽</b>."
    await message.answer(text, reply_markup=kb_main(message.from_user.id))
    await message.answer("Выберите действие ниже:", reply_markup=kb_after_create(free))


@router.callback_query(F.data == "show_latest")
async def cb_show_latest(callback) -> None:
    row = get_latest_request_for_user(callback.from_user.id)
    if not row:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    await callback.message.answer(format_request_short(row))
    await callback.answer()


@router.callback_query(F.data == "pay_latest")
async def cb_pay_latest(callback) -> None:
    row = get_latest_request_for_user(callback.from_user.id)
    if not row:
        await callback.answer("Нет заявки", show_alert=True)
        return
    if row["payment_status"] in {"paid", "free"}:
        await callback.message.answer("Оплата уже отмечена. Можно запускать анализ.", reply_markup=kb_after_create(True))
        await callback.answer()
        return
    text = (
        f"<b>Оплата проверки</b>\n"
        f"Стоимость: <b>{price_rub()} ₽</b>\n\n"
        "YooKassa пока не подключена, поэтому для теста доступен режим <b>🧪 Тестовая оплата</b>.\n"
        "После подключения кассы сюда подставится реальная ссылка на оплату."
    )
    await callback.message.answer(text, reply_markup=kb_after_create(False))
    await callback.answer()


@router.callback_query(F.data == "demo_pay_latest")
async def cb_demo_pay_latest(callback) -> None:
    row = get_latest_request_for_user(callback.from_user.id)
    if not row:
        await callback.answer("Нет заявки", show_alert=True)
        return
    mark_paid(int(row["id"]), payment_id="demo-payment")
    await callback.message.answer("✅ Тестовая оплата отмечена. Теперь можно запускать анализ.", reply_markup=kb_after_create(True))
    await callback.answer("Оплачено")


@router.callback_query(F.data == "analyze_latest")
async def cb_analyze_latest(callback) -> None:
    row = get_latest_request_for_user(callback.from_user.id)
    if not row:
        await callback.answer("Нет заявки", show_alert=True)
        return
    if row["payment_status"] not in {"paid", "free"}:
        await callback.answer("Сначала нужна оплата", show_alert=True)
        return

    mark_status(int(row["id"]), "analysis")
    await callback.answer()
    await send_analysis_progress(callback.message)
    row = get_request(int(row["id"]))
    report = build_report({k: row[k] for k in row.keys() if isinstance(k, str)})
    text = report.to_text()
    save_report(int(row["id"]), report.decision, report.approved, report.score, report.approval_probability, report.risk_index, text)
    await callback.message.answer(text, reply_markup=kb_main(callback.from_user.id))


@router.callback_query(F.data == "admin_stats")
async def cb_admin_stats(callback) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer()
        return
    s = stats()
    text = (
        "<b>Статистика</b>\n"
        f"Всего заявок: <b>{s['total']}</b>\n"
        f"Оплаченных: <b>{s['paid']}</b>\n"
        f"Одобрено: <b>{s['approved']}</b>\n"
        f"Ручная проверка: <b>{s['manual']}</b>\n"
        f"Не одобрено: <b>{s['rejected']}</b>\n"
    )
    await callback.message.answer(text)
    await callback.answer()


@router.callback_query(F.data == "admin_recent")
async def cb_admin_recent(callback) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer()
        return
    rows = list_recent(10)
    if not rows:
        await callback.message.answer("Заявок пока нет.")
    else:
        text = "<b>Последние заявки</b>\n\n" + "\n\n".join(format_request_short(r) for r in rows)
        await callback.message.answer(text[:4000])
    await callback.answer()


@router.callback_query(F.data == "admin_pending")
async def cb_admin_pending(callback) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer()
        return
    rows = list_pending(10)
    if not rows:
        await callback.message.answer("Неоплаченных заявок нет.")
    else:
        text = "<b>Ждут оплаты</b>\n\n" + "\n\n".join(format_request_short(r) for r in rows)
        await callback.message.answer(text[:4000])
    await callback.answer()


@router.callback_query(F.data == "admin_settings")
async def cb_admin_settings(callback) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer()
        return
    await callback.message.answer(admin_settings_text())
    await callback.answer()


@router.callback_query(F.data == "admin_mark_latest_paid")
async def cb_admin_mark_latest_paid(callback) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer()
        return
    rows = list_pending(1)
    if not rows:
        await callback.message.answer("Нет заявки для пометки.")
    else:
        rid = int(rows[0]["id"])
        mark_paid(rid, "admin-marked")
        await callback.message.answer(f"✅ Заявка #{rid} отмечена как оплаченная.")
    await callback.answer()


@router.message()
async def fallback(message: Message) -> None:
    if message.text and message.text.startswith("/"):
        return
    await message.answer("Используйте кнопки меню ниже.", reply_markup=kb_main(message.from_user.id))


async def setup_webhook() -> None:
    if not (bot and BASE_URL and WEBHOOK_SECRET):
        return
    url = f"{BASE_URL.rstrip('/')}/telegram/{WEBHOOK_SECRET}"
    await bot.set_webhook(url=url, drop_pending_updates=True)


async def delete_webhook() -> None:
    if bot:
        await bot.delete_webhook(drop_pending_updates=False)


async def process_update(update_data: dict[str, Any]) -> None:
    if not bot:
        return
    update = Update.model_validate(update_data)
    await dp.feed_update(bot, update)


def bootstrap() -> None:
    init_db()


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is empty")
    bootstrap()
    if WEBHOOK_ENABLED and BASE_URL:
        await setup_webhook()
    yield
    if bot:
        await bot.session.close()


app = FastAPI(title=APP_NAME, lifespan=lifespan)


@app.get("/", response_class=HTMLResponse)
async def root() -> str:
    return f"""
    <html>
      <head><title>{escape(app_title())}</title></head>
      <body style="font-family: -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif; padding: 24px;">
        <h2>{escape(app_title())}</h2>
        <p>Бот запущен. Используйте Telegram для работы.</p>
        <p><a href="/health">/health</a></p>
      </body>
    </html>
    """


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "ok": True,
        "app": app_title(),
        "webhook_enabled": WEBHOOK_ENABLED,
        "has_bot_token": bool(BOT_TOKEN),
        "has_base_url": bool(BASE_URL),
    }


@app.post("/telegram/{secret}")
async def telegram_webhook(secret: str, request: Request):
    if secret != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden")
    data = await request.json()
    await process_update(data)
    return JSONResponse({"ok": True})


@app.post("/payments/yookassa")
async def yookassa_webhook(request: Request):
    data = await request.json()
    obj = data.get("object") or {}
    metadata = obj.get("metadata") or {}
    request_id = str(metadata.get("request_id", "")).strip()
    payment_id = str(obj.get("id", "")).strip()
    status = str(obj.get("status", "")).strip()
    if data.get("event") == "payment.succeeded" and request_id.isdigit():
        mark_paid(int(request_id), payment_id)
    return JSONResponse({"ok": True, "status": status})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
