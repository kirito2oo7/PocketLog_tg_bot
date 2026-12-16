"""
Personal Expense Tracker Telegram Bot
Stack: python-telegram-bot 21.x + asyncpg + PostgreSQL
Timezone: Asia/Tashkent

Amount convention (same as the supplied Excel workbook):
    negative amount = expense
    positive amount = income

Text entry:
    -15000 coffee
    -20000 | Korzinka | bread
    +1500000 | Mine | salary
    -30000 | Behruz | lunch | 2026-12-10

The pipe-separated format is:
    signed_amount | person/place | explanation [| YYYY-MM-DD]
"""

import asyncio
import logging
import os
import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import asyncpg
from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
ALLOWED_USER_ID = int(os.getenv("ALLOWED_USER_ID", "0"))
TIMEZONE_NAME = os.getenv("TIMEZONE", "Asia/Tashkent")
TZ = ZoneInfo(TIMEZONE_NAME)

MAX_QUICK_PLACES = 8
RECENT_LIMIT = 10
PAGE_SIZE = 10

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

DB_POOL: asyncpg.Pool | None = None

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        ["➕ Add transaction", "📊 Reports"],
        ["📅 Daily", "🗓 Weekly", "📆 Monthly"],
        ["🧾 Recent transactions", "❓ Help"],
    ],
    resize_keyboard=True,
    is_persistent=True,
)


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    telegram_id BIGINT PRIMARY KEY,
    username TEXT,
    first_name TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS transactions (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(telegram_id) ON DELETE CASCADE,
    transaction_date TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    place TEXT NOT NULL,
    explanation TEXT NOT NULL DEFAULT '',
    amount BIGINT NOT NULL CHECK (amount <> 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_transactions_user_date
    ON transactions(user_id, transaction_date DESC);

CREATE INDEX IF NOT EXISTS idx_transactions_user_place
    ON transactions(user_id, LOWER(place));
"""


async def init_db() -> None:
    global DB_POOL
    DB_POOL = await asyncpg.create_pool(
        dsn=DATABASE_URL,
        min_size=1,
        max_size=5,
        command_timeout=30,
        server_settings={"application_name": "personal_expense_tracker"},
    )
    async with DB_POOL.acquire() as conn:
        await conn.execute(SCHEMA_SQL)
    logger.info("Database initialized.")


async def close_db() -> None:
    global DB_POOL
    if DB_POOL:
        await DB_POOL.close()
        DB_POOL = None


def db() -> asyncpg.Pool:
    if DB_POOL is None:
        raise RuntimeError("Database pool has not been initialized.")
    return DB_POOL


async def register_user(user) -> None:
    async with db().acquire() as conn:
        await conn.execute(
            """
            INSERT INTO users (telegram_id, username, first_name)
            VALUES ($1, $2, $3)
            ON CONFLICT (telegram_id) DO UPDATE SET
                username = EXCLUDED.username,
                first_name = EXCLUDED.first_name,
                updated_at = NOW()
            """,
            user.id,
            user.username,
            user.first_name,
        )


async def add_transaction(
    user_id: int,
    amount: int,
    place: str,
    explanation: str = "",
    transaction_date: datetime | None = None,
) -> int:
    async with db().acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO transactions
                (user_id, amount, place, explanation, transaction_date)
            VALUES ($1, $2, $3, $4, COALESCE($5, NOW()))
            RETURNING id
            """,
            user_id,
            amount,
            place.strip(),
            explanation.strip(),
            transaction_date,
        )
    return row["id"]


async def get_frequent_places(user_id: int, limit: int = MAX_QUICK_PLACES):
    async with db().acquire() as conn:
        return await conn.fetch(
            """
            SELECT place, COUNT(*) AS usage_count
            FROM transactions
            WHERE user_id = $1 AND place <> ''
            GROUP BY LOWER(place), place
            ORDER BY usage_count DESC, MAX(transaction_date) DESC
            LIMIT $2
            """,
            user_id,
            limit,
        )


async def get_recent_transactions(user_id: int, limit: int = RECENT_LIMIT):
    async with db().acquire() as conn:
        return await conn.fetch(
            """
            SELECT id, transaction_date, place, explanation, amount
            FROM transactions
            WHERE user_id = $1
            ORDER BY transaction_date DESC, id DESC
            LIMIT $2
            """,
            user_id,
            limit,
        )


async def get_transaction(user_id: int, transaction_id: int):
    async with db().acquire() as conn:
        return await conn.fetchrow(
            """
            SELECT id, transaction_date, place, explanation, amount
            FROM transactions
            WHERE user_id = $1 AND id = $2
            """,
            user_id,
            transaction_id,
        )


async def update_transaction(
    user_id: int,
    transaction_id: int,
    amount: int,
    place: str,
    explanation: str,
    transaction_date: datetime,
) -> bool:
    async with db().acquire() as conn:
        result = await conn.execute(
            """
            UPDATE transactions
            SET amount = $3, place = $4, explanation = $5,
                transaction_date = $6, updated_at = NOW()
            WHERE user_id = $1 AND id = $2
            """,
            user_id,
            transaction_id,
            amount,
            place.strip(),
            explanation.strip(),
            transaction_date,
        )
    return result.endswith("1")


async def delete_transaction(user_id: int, transaction_id: int) -> bool:
    async with db().acquire() as conn:
        result = await conn.execute(
            "DELETE FROM transactions WHERE user_id = $1 AND id = $2",
            user_id,
            transaction_id,
        )
    return result.endswith("1")


async def summary_for_period(user_id: int, start: datetime | None = None,
                             end: datetime | None = None):
    async with db().acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT
                COALESCE(SUM(amount) FILTER (WHERE amount > 0), 0)::BIGINT AS income,
                COALESCE(-SUM(amount) FILTER (WHERE amount < 0), 0)::BIGINT AS expenses,
                COALESCE(SUM(amount), 0)::BIGINT AS balance,
                COUNT(*)::BIGINT AS count,
                COALESCE(-AVG(amount) FILTER (WHERE amount < 0), 0)::NUMERIC AS avg_expense,
                MIN(transaction_date) AS first_date,
                MAX(transaction_date) AS last_date
            FROM transactions
            WHERE user_id = $1
              AND ($2::timestamptz IS NULL OR transaction_date >= $2)
              AND ($3::timestamptz IS NULL OR transaction_date < $3)
            """,
            user_id, start, end,
        )
    return row


async def period_transactions(user_id: int, start: datetime, end: datetime, limit=20):
    async with db().acquire() as conn:
        return await conn.fetch(
            """
            SELECT id, transaction_date, place, explanation, amount
            FROM transactions
            WHERE user_id = $1 AND transaction_date >= $2 AND transaction_date < $3
            ORDER BY transaction_date DESC, id DESC
            LIMIT $4
            """,
            user_id, start, end, limit,
        )


async def top_places(user_id: int, limit: int = 10):
    async with db().acquire() as conn:
        return await conn.fetch(
            """
            SELECT place, (-SUM(amount))::BIGINT AS spent, COUNT(*) AS tx_count
            FROM transactions
            WHERE user_id = $1 AND amount < 0
            GROUP BY LOWER(place), place
            ORDER BY spent DESC
            LIMIT $2
            """,
            user_id, limit,
        )


async def biggest_expenses(user_id: int, limit: int = 5):
    async with db().acquire() as conn:
        return await conn.fetch(
            """
            SELECT id, transaction_date, place, explanation, (-amount)::BIGINT AS spent
            FROM transactions
            WHERE user_id = $1 AND amount < 0
            ORDER BY amount ASC, transaction_date DESC
            LIMIT $2
            """,
            user_id, limit,
        )


async def monthly_breakdown(user_id: int, months: int = 6):
    async with db().acquire() as conn:
        return await conn.fetch(
            """
            SELECT
                DATE_TRUNC('month', transaction_date AT TIME ZONE $2)::date AS month,
                COALESCE(SUM(amount) FILTER (WHERE amount > 0), 0)::BIGINT AS income,
                COALESCE(-SUM(amount) FILTER (WHERE amount < 0), 0)::BIGINT AS expenses,
                COALESCE(SUM(amount), 0)::BIGINT AS net
            FROM transactions
            WHERE user_id = $1
              AND transaction_date >=
                  (DATE_TRUNC('month', NOW() AT TIME ZONE $2)
                   - (($3 - 1) * INTERVAL '1 month')) AT TIME ZONE $2
            GROUP BY 1
            ORDER BY 1
            """,
            user_id, TIMEZONE_NAME, months,
        )


async def daily_breakdown(user_id: int, days: int = 30):
    async with db().acquire() as conn:
        return await conn.fetch(
            """
            SELECT
                (transaction_date AT TIME ZONE $2)::date AS day,
                (-SUM(amount) FILTER (WHERE amount < 0))::BIGINT AS spent
            FROM transactions
            WHERE user_id = $1
              AND transaction_date >=
                  ((NOW() AT TIME ZONE $2)::date - ($3 - 1)) AT TIME ZONE $2
            GROUP BY 1
            ORDER BY 1
            """,
            user_id, TIMEZONE_NAME, days,
        )


# ---------------------------------------------------------------------------
# Helpers and parsing
# ---------------------------------------------------------------------------

def money(value: int | float) -> str:
    return f"{int(round(value)):,}".replace(",", " ") + " UZS"


def signed_money(value: int) -> str:
    sign = "+" if value > 0 else "-"
    return f"{sign}{money(abs(value))}"


def local_now() -> datetime:
    return datetime.now(TZ)


def local_day_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time.min, TZ)
    return start, start + timedelta(days=1)


def parse_date(value: str) -> datetime:
    """Parse YYYY-MM-DD as midnight in Tashkent time."""
    parsed = date.fromisoformat(value.strip())
    return datetime.combine(parsed, time.min, TZ)


def parse_transaction_text(text: str):
    """
    Supported:
      -15000 coffee
      -20000 | Korzinka | bread
      +1500000 | Mine | salary
      -30000 | Behruz | lunch | 2026-12-10

    Returns (amount, place, explanation, datetime_or_none).
    """
    raw = text.strip()
    parts = [part.strip() for part in raw.split("|")]

    if len(parts) == 1:
        match = re.fullmatch(r"([+-]\d+)\s+(.+)", raw)
        if not match:
            raise ValueError(
                "Use a signed amount, e.g. `-15000 coffee` or "
                "`-20000 | Korzinka | bread`."
            )
        amount = int(match.group(1))
        place = match.group(2).strip()
        explanation = ""
        tx_date = None
    else:
        if len(parts) not in (3, 4):
            raise ValueError(
                "Format: `-amount | place | explanation` "
                "or `-amount | place | explanation | YYYY-MM-DD`."
            )
        if not re.fullmatch(r"[+-]\d+", parts[0]):
            raise ValueError("Amount must start with + or -, e.g. -15000.")
        amount = int(parts[0])
        place = parts[1]
        explanation = parts[2]
        tx_date = parse_date(parts[3]) if len(parts) == 4 and parts[3] else None

    if amount == 0:
        raise ValueError("Amount cannot be zero.")
    if not place:
        raise ValueError("Person/place cannot be empty.")
    if len(place) > 120:
        raise ValueError("Person/place must be 120 characters or fewer.")
    if len(explanation) > 500:
        raise ValueError("Explanation must be 500 characters or fewer.")
    return amount, place, explanation, tx_date


def parse_edit_text(text: str, old_row):
    """
    Edit syntax:
      -15000 | Korzinka | bread | 2026-12-10
    Date is optional; if omitted, preserve the old transaction date.
    """
    parts = [p.strip() for p in text.split("|")]
    if len(parts) not in (3, 4) or not re.fullmatch(r"[+-]\d+", parts[0]):
        raise ValueError(
            "Use: `-15000 | Korzinka | bread` "
            "or add `| YYYY-MM-DD` at the end."
        )
    amount = int(parts[0])
    if amount == 0:
        raise ValueError("Amount cannot be zero.")
    place = parts[1]
    explanation = parts[2]
    if not place:
        raise ValueError("Person/place cannot be empty.")
    tx_date = (
        parse_date(parts[3]) if len(parts) == 4 and parts[3]
        else old_row["transaction_date"].astimezone(TZ)
    )
    return amount, place, explanation, tx_date


def fmt_date(value: datetime) -> str:
    return value.astimezone(TZ).strftime("%d.%m.%Y %H:%M")


def period_caption(start: datetime, end: datetime) -> str:
    return f"{start:%d.%m.%Y} – {(end - timedelta(seconds=1)):%d.%m.%Y}"


def transaction_line(row) -> str:
    sign = "🟢" if row["amount"] > 0 else "🔴"
    desc = f" — {row['explanation']}" if row["explanation"] else ""
    return (
        f"{sign} <b>{signed_money(row['amount'])}</b> · "
        f"{row['place']}{desc}\n"
        f"   <i>{fmt_date(row['transaction_date'])}</i> · ID {row['id']}"
    )


def summary_text(title: str, row, start=None, end=None) -> str:
    count = row["count"]
    income = int(row["income"])
    expenses = int(row["expenses"])
    balance = int(row["balance"])
    lines = [f"<b>{title}</b>"]
    if start and end:
        lines.append(f"<i>{period_caption(start, end)}</i>")
    lines.extend([
        "",
        f"🟢 Income: <b>{money(income)}</b>",
        f"🔴 Expenses: <b>{money(expenses)}</b>",
        f"💰 Net balance: <b>{money(balance) if balance >= 0 else '-' + money(abs(balance))}</b>",
        f"🧾 Transactions: <b>{count}</b>",
    ])
    if count:
        lines.append(f"📉 Average expense: <b>{money(row['avg_expense'])}</b>")
    return "\n".join(lines)


def is_authorized(update: Update) -> bool:
    user = update.effective_user
    return bool(user and ALLOWED_USER_ID and user.id == ALLOWED_USER_ID)


async def deny(update: Update) -> None:
    message = update.effective_message
    if message:
        await message.reply_text("⛔ This is a private bot. You are not authorized to use it.")


# ---------------------------------------------------------------------------
# Keyboards
# ---------------------------------------------------------------------------

async def build_main_keyboard(user_id: int) -> ReplyKeyboardMarkup:
    places = await get_frequent_places(user_id)
    rows = []
    place_buttons = [r["place"] for r in places]
    for i in range(0, len(place_buttons), 2):
        rows.append(place_buttons[i:i + 2])
    rows.extend([
        ["➕ Add transaction", "📊 Reports"],
        ["📅 Daily", "🗓 Weekly", "📆 Monthly"],
        ["🧾 Recent transactions", "❓ Help"],
    ])
    return ReplyKeyboardMarkup(
        rows, resize_keyboard=True, is_persistent=True
    )


def tx_actions_keyboard(transaction_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✏️ Edit", callback_data=f"tx:edit:{transaction_id}"),
            InlineKeyboardButton("🗑 Delete", callback_data=f"tx:delete:{transaction_id}"),
        ]
    ])


# ---------------------------------------------------------------------------
# Commands and message handlers
# ---------------------------------------------------------------------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return await deny(update)
    await register_user(update.effective_user)
    keyboard = await build_main_keyboard(update.effective_user.id)
    await update.effective_message.reply_text(
        "Welcome to your Personal Expense Tracker.\n\n"
        "Quick entry examples:\n"
        "<code>-15000 coffee</code> — expense\n"
        "<code>+1500000 | Mine | salary</code> — income\n"
        "<code>-20000 | Korzinka | bread</code> — expense with explanation\n\n"
        "Remember: negative = expense, positive = income.",
        parse_mode=ParseMode.HTML,
        reply_markup=keyboard,
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return await deny(update)
    await update.effective_message.reply_text(
        "<b>How to use the bot</b>\n\n"
        "<b>Quick entry</b>\n"
        "<code>-15000 coffee</code>\n"
        "<code>-20000 | Korzinka | bread</code>\n"
        "<code>+1500000 | Mine | salary</code>\n"
        "<code>-30000 | Behruz | lunch | 2026-12-10</code>\n\n"
        "The optional fourth field sets the transaction date. "
        "Without it, the current date/time is used.\n\n"
        "<b>Commands</b>\n"
        "/add — guided transaction entry\n"
        "/report — overall summary\n"
        "/daily — today's report\n"
        "/weekly — this week's report\n"
        "/monthly — this month's report and six-month history\n"
        "/custom — report for a custom date range\n"
        "/top — top spending places\n"
        "/biggest — biggest expenses\n"
        "/transactions — recent transactions (edit/delete)\n"
        "/cancel — cancel the current action\n\n"
        "<b>Excel logic:</b> negative amounts are expenses; positive amounts are income.",
        parse_mode=ParseMode.HTML,
        reply_markup=await build_main_keyboard(update.effective_user.id),
    )


async def add_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return await deny(update)
    context.user_data["flow"] = "add_line"
    await update.effective_message.reply_text(
        "Send one transaction in this format:\n\n"
        "<code>-15000 | Korzinka | bread</code>\n\n"
        "Optional date:\n"
        "<code>-15000 | Korzinka | bread | 2026-12-10</code>\n\n"
        "Use + for income and - for expenses. /cancel to stop.",
        parse_mode=ParseMode.HTML,
        reply_markup=ReplyKeyboardRemove(),
    )


async def report_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return await deny(update)
    row = await summary_for_period(update.effective_user.id)
    await update.effective_message.reply_text(
        summary_text("📊 Overall financial summary", row),
        parse_mode=ParseMode.HTML,
        reply_markup=await build_main_keyboard(update.effective_user.id),
    )


async def send_period_report(update: Update, context: ContextTypes.DEFAULT_TYPE,
                             period: str):
    now = local_now()
    today = now.date()
    if period == "daily":
        start, end = local_day_bounds(today)
        title = "📅 Today's report"
    elif period == "weekly":
        monday = today - timedelta(days=today.weekday())
        start = datetime.combine(monday, time.min, TZ)
        end = start + timedelta(days=7)
        title = "🗓 This week's report"
    else:
        first = today.replace(day=1)
        start = datetime.combine(first, time.min, TZ)
        if first.month == 12:
            next_month = date(first.year + 1, 1, 1)
        else:
            next_month = date(first.year, first.month + 1, 1)
        end = datetime.combine(next_month, time.min, TZ)
        title = "📆 This month's report"

    row = await summary_for_period(update.effective_user.id, start, end)
    lines = [summary_text(title, row, start, end)]
    txs = await period_transactions(update.effective_user.id, start, end, 10)
    if txs:
        lines.append("\n<b>Transactions</b>")
        lines.extend(transaction_line(tx) for tx in txs)
    else:
        lines.append("\nNo transactions in this period.")
    await update.effective_message.reply_text(
        "\n\n".join(lines),
        parse_mode=ParseMode.HTML,
        reply_markup=await build_main_keyboard(update.effective_user.id),
    )


async def daily_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return await deny(update)
    await send_period_report(update, context, "daily")


async def weekly_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return await deny(update)
    await send_period_report(update, context, "weekly")


async def monthly_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return await deny(update)
    await send_period_report(update, context, "monthly")
    rows = await monthly_breakdown(update.effective_user.id, 6)
    if rows:
        lines = ["<b>Last six months</b>"]
        for row in rows:
            month_name = row["month"].strftime("%b %Y")
            lines.append(
                f"{month_name}: +{money(row['income'])} / "
                f"-{money(row['expenses'])} / "
                f"Net {money(row['net']) if row['net'] >= 0 else '-' + money(abs(row['net']))}"
            )
        await update.effective_message.reply_text(
            "\n".join(lines), parse_mode=ParseMode.HTML
        )


async def top_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return await deny(update)
    rows = await top_places(update.effective_user.id, 10)
    if not rows:
        text = "No expenses recorded yet."
    else:
        lines = ["<b>🏆 Top spending places</b>"]
        for i, row in enumerate(rows, 1):
            lines.append(f"{i}. <b>{row['place']}</b> — {money(row['spent'])} ({row['tx_count']} transactions)")
        text = "\n".join(lines)
    await update.effective_message.reply_text(
        text, parse_mode=ParseMode.HTML,
        reply_markup=await build_main_keyboard(update.effective_user.id),
    )


async def biggest_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return await deny(update)
    rows = await biggest_expenses(update.effective_user.id, 5)
    if not rows:
        text = "No expenses recorded yet."
    else:
        lines = ["<b>💸 Five biggest expenses</b>"]
        for i, row in enumerate(rows, 1):
            desc = f" — {row['explanation']}" if row["explanation"] else ""
            lines.append(
                f"{i}. <b>{money(row['spent'])}</b> · {row['place']}{desc}\n"
                f"   {fmt_date(row['transaction_date'])} · ID {row['id']}"
            )
    await update.effective_message.reply_text(
        text, parse_mode=ParseMode.HTML,
        reply_markup=await build_main_keyboard(update.effective_user.id),
    )


async def transactions_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return await deny(update)
    rows = await get_recent_transactions(update.effective_user.id, RECENT_LIMIT)
    if not rows:
        return await update.effective_message.reply_text("No transactions yet.")
    await update.effective_message.reply_text(
        "<b>Recent transactions</b>\nChoose a transaction to edit or delete:",
        parse_mode=ParseMode.HTML,
    )
    for row in rows:
        await update.effective_message.reply_text(
            transaction_line(row),
            parse_mode=ParseMode.HTML,
            reply_markup=tx_actions_keyboard(row["id"]),
        )


async def custom_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return await deny(update)
    context.user_data["flow"] = "custom_range"
    await update.effective_message.reply_text(
        "Send the start and end dates:\n"
        "<code>2026-12-01 2026-12-16</code>\n"
        "Both dates are included. /cancel to stop.",
        parse_mode=ParseMode.HTML,
        reply_markup=ReplyKeyboardRemove(),
    )


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return await deny(update)
    context.user_data.pop("flow", None)
    context.user_data.pop("editing_id", None)
    context.user_data.pop("selected_place", None)
    await update.effective_message.reply_text(
        "Action cancelled.",
        reply_markup=await build_main_keyboard(update.effective_user.id),
    )


# ---------------------------------------------------------------------------
# Callback handling: edit, delete, quick-place selection
# ---------------------------------------------------------------------------

async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_authorized(update):
        await query.answer("Not authorized.", show_alert=True)
        return
    await query.answer()
    data = query.data or ""

    if data.startswith("tx:"):
        _, action, raw_id = data.split(":")
        tx_id = int(raw_id)
        row = await get_transaction(update.effective_user.id, tx_id)
        if not row:
            return await query.edit_message_text("Transaction not found.")

        if action == "edit":
            context.user_data["flow"] = "edit_line"
            context.user_data["editing_id"] = tx_id
            await query.message.reply_text(
                f"Editing transaction ID {tx_id}.\n"
                f"Current: {signed_money(row['amount'])} | {row['place']} | {row['explanation']}\n\n"
                "Send the replacement:\n"
                "<code>-15000 | Korzinka | bread | 2026-12-10</code>\n"
                "If you omit the date, the old date is preserved.\n"
                "/cancel to stop.",
                parse_mode=ParseMode.HTML,
            )
        elif action == "delete":
            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton("Yes, delete", callback_data=f"tx:confirm:{tx_id}"),
                InlineKeyboardButton("Cancel", callback_data=f"tx:keep:{tx_id}"),
            ]])
            await query.edit_message_reply_markup(reply_markup=keyboard)
        elif action == "confirm":
            deleted = await delete_transaction(update.effective_user.id, tx_id)
            await query.edit_message_text(
                "🗑 Transaction deleted." if deleted else "Transaction was not found."
            )
        elif action == "keep":
            await query.edit_message_text("Deletion cancelled.")
        return

    if data.startswith("place:"):
        place = data.partition(":")[2]
        context.user_data["flow"] = "quick_amount"
        context.user_data["selected_place"] = place
        await query.message.reply_text(
            f"Selected place: <b>{place}</b>\n"
            "Now send a signed amount and optional explanation:\n"
            "<code>-15000</code> or <code>-15000 | coffee</code>\n"
            "Use + for income, - for expenses. /cancel to stop.",
            parse_mode=ParseMode.HTML,
        )


# ---------------------------------------------------------------------------
# General text handling
# ---------------------------------------------------------------------------

async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return await deny(update)

    text = (update.effective_message.text or "").strip()
    user_id = update.effective_user.id
    flow = context.user_data.get("flow")

    if text in ("❓ Help",):
        return await help_command(update, context)
    if text in ("📊 Reports",):
        return await report_command(update, context)
    if text in ("📅 Daily",):
        return await daily_command(update, context)
    if text in ("🗓 Weekly",):
        return await weekly_command(update, context)
    if text in ("📆 Monthly",):
        return await monthly_command(update, context)
    if text in ("🧾 Recent transactions",):
        return await transactions_command(update, context)
    if text in ("➕ Add transaction",):
        return await add_command(update, context)

    if flow == "custom_range":
        try:
            bits = text.split()
            if len(bits) != 2:
                raise ValueError
            start_day = date.fromisoformat(bits[0])
            end_day = date.fromisoformat(bits[1])
            if end_day < start_day:
                raise ValueError
            start = datetime.combine(start_day, time.min, TZ)
            end = datetime.combine(end_day + timedelta(days=1), time.min, TZ)
        except ValueError:
            return await update.effective_message.reply_text(
                "Invalid dates. Use `YYYY-MM-DD YYYY-MM-DD`, for example:\n"
                "`2026-12-01 2026-12-16`.",
                parse_mode=ParseMode.MARKDOWN,
            )
        row = await summary_for_period(user_id, start, end)
        txs = await period_transactions(user_id, start, end, 20)
        lines = [summary_text("📊 Custom period report", row, start, end)]
        if txs:
            lines.append("\n<b>Transactions (up to 20)</b>")
            lines.extend(transaction_line(tx) for tx in txs)
        else:
            lines.append("\nNo transactions in this period.")
        context.user_data.pop("flow", None)
        await update.effective_message.reply_text(
            "\n\n".join(lines), parse_mode=ParseMode.HTML,
            reply_markup=await build_main_keyboard(user_id),
        )
        return

    if flow == "add_line":
        try:
            amount, place, explanation, tx_date = parse_transaction_text(text)
            tx_id = await add_transaction(user_id, amount, place, explanation, tx_date)
        except (ValueError, OverflowError) as exc:
            return await update.effective_message.reply_text(f"⚠️ {exc}")
        context.user_data.pop("flow", None)
        await update.effective_message.reply_text(
            f"✅ Transaction saved. ID: <b>{tx_id}</b>\n"
            f"Place: {place}\n"
            f"Explanation: {explanation or '—'}\n"
            f"Amount: <b>{signed_money(amount)}</b>\n"
            f"Date: {fmt_date(tx_date or local_now())}",
            parse_mode=ParseMode.HTML,
            reply_markup=await build_main_keyboard(user_id),
        )
        return

    if flow == "edit_line":
        tx_id = context.user_data.get("editing_id")
        old_row = await get_transaction(user_id, tx_id) if tx_id else None
        if not old_row:
            context.user_data.pop("flow", None)
            context.user_data.pop("editing_id", None)
            return await update.effective_message.reply_text("Transaction not found.")
        try:
            amount, place, explanation, tx_date = parse_edit_text(text, old_row)
            await update_transaction(user_id, tx_id, amount, place, explanation, tx_date)
        except ValueError as exc:
            return await update.effective_message.reply_text(f"⚠️ {exc}")
        context.user_data.pop("flow", None)
        context.user_data.pop("editing_id", None)
        await update.effective_message.reply_text(
            f"✅ Transaction {tx_id} updated.",
            reply_markup=await build_main_keyboard(user_id),
        )
        return

    if flow == "quick_amount":
        place = context.user_data.get("selected_place")
        try:
            parts = [p.strip() for p in text.split("|")]
            if len(parts) not in (1, 2) or not re.fullmatch(r"[+-]\d+", parts[0]):
                raise ValueError("Send a signed amount, e.g. `-15000` or `-15000 | coffee`.")
            amount = int(parts[0])
            if amount == 0:
                raise ValueError("Amount cannot be zero.")
            explanation = parts[1] if len(parts) == 2 else ""
            if not place:
                raise ValueError("Place selection expired. Please select it again.")
            tx_id = await add_transaction(user_id, amount, place, explanation)
        except ValueError as exc:
            return await update.effective_message.reply_text(str(exc))
        context.user_data.pop("flow", None)
        context.user_data.pop("selected_place", None)
        await update.effective_message.reply_text(
            f"✅ Saved ID {tx_id}: <b>{signed_money(amount)}</b> · {place}"
            + (f" — {explanation}" if explanation else ""),
            parse_mode=ParseMode.HTML,
            reply_markup=await build_main_keyboard(user_id),
        )
        return

    # Selecting a frequent-place reply-keyboard button starts quick entry.
    places = await get_frequent_places(user_id)
    matching_place = next(
        (row["place"] for row in places if row["place"].casefold() == text.casefold()),
        None,
    )
    if matching_place:
        context.user_data["flow"] = "quick_amount"
        context.user_data["selected_place"] = matching_place
        return await update.effective_message.reply_text(
            f"Selected place: <b>{matching_place}</b>\n"
            "Send a signed amount, optionally followed by `| explanation`.\n"
            "Example: <code>-15000 | bread</code>",
            parse_mode=ParseMode.HTML,
        )

    # Direct quick entry from any message, outside a wizard.
    if re.match(r"^[+-]\d+\s+", text) or "|" in text:
        try:
            amount, place, explanation, tx_date = parse_transaction_text(text)
            tx_id = await add_transaction(user_id, amount, place, explanation, tx_date)
        except ValueError as exc:
            return await update.effective_message.reply_text(f"⚠️ {exc}")
        return await update.effective_message.reply_text(
            f"✅ Saved ID <b>{tx_id}</b>: {signed_money(amount)} · {place}"
            + (f" — {explanation}" if explanation else ""),
            parse_mode=ParseMode.HTML,
            reply_markup=await build_main_keyboard(user_id),
        )

    await update.effective_message.reply_text(
        "I couldn't understand that message.\n"
        "Try `-15000 coffee` or `/help`.",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=await build_main_keyboard(user_id),
    )


# ---------------------------------------------------------------------------
# Error handling and application lifecycle
# ---------------------------------------------------------------------------

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.exception("Unhandled exception while processing update:", exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(
                "Something went wrong. Your request may not have been completed. "
                "Please try again."
            )
        except Exception:
            logger.exception("Could not send error message.")


async def post_init(application: Application):
    await init_db()


async def post_shutdown(application: Application):
    await close_db()


def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing. Set it in your .env file.")
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is missing. Set it in your .env file.")
    if ALLOWED_USER_ID <= 0:
        raise RuntimeError("Set ALLOWED_USER_ID to your Telegram numeric user ID.")

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("add", add_command))
    application.add_handler(CommandHandler("report", report_command))
    application.add_handler(CommandHandler("daily", daily_command))
    application.add_handler(CommandHandler("weekly", weekly_command))
    application.add_handler(CommandHandler("monthly", monthly_command))
    application.add_handler(CommandHandler("custom", custom_command))
    application.add_handler(CommandHandler("top", top_command))
    application.add_handler(CommandHandler("biggest", biggest_command))
    application.add_handler(CommandHandler("transactions", transactions_command))
    application.add_handler(CommandHandler("cancel", cancel_command))

    application.add_handler(CallbackQueryHandler(callback_handler))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))
    application.add_error_handler(error_handler)

    logger.info("Starting Personal Expense Tracker bot...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
