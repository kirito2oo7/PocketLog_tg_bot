# Personal Expense Tracker Telegram Bot

A private expense tracker built with `python-telegram-bot` 21.x, `asyncpg`, and PostgreSQL.

## Financial convention (matches the Excel workbook)

- Negative amount = expense: `-15000`
- Positive amount = income: `+1500000`
- Net balance = sum of all signed amounts.
- Loans can be tracked with the same convention: money lent is negative; money repaid to you is positive.

## Features

- Quick text entry and guided entry
- Frequent person/place buttons, generated from transaction history
- Automatic Tashkent date/time and manual date option
- Overall, daily, weekly, monthly, and custom-period reports
- Top spending places and biggest expenses
- Recent transactions with edit/delete actions
- PostgreSQL persistence
- Single-account authorization

## 1. Requirements

- Python 3.10+
- A Telegram bot token from [@BotFather](https://t.me/BotFather)
- An AlwaysData PostgreSQL database
- Your numeric Telegram user ID

## 2. Install

```bash
python -m venv venv
```

Windows:
```powershell
venv\Scripts\activate
```

Linux / AlwaysData:
```bash
source venv/bin/activate
```

Install packages:
```bash
pip install -r requirements.txt
```

## 3. Configure environment

Copy `.env.example` to `.env` and fill in:

```env
BOT_TOKEN=your_bot_token
DATABASE_URL=postgresql://USER:PASSWORD@HOST:PORT/DATABASE
ALLOWED_USER_ID=your_numeric_telegram_id
TIMEZONE=Asia/Tashkent
```

Use the exact PostgreSQL host, port, database name, username, and password shown in your AlwaysData control panel. Do not guess the hostname or port.

Keep `.env` private. Never commit it to GitHub.

## 4. Run locally

```bash
python bot.py
```

The bot creates the `users` and `transactions` tables and indexes automatically on startup.

## 5. AlwaysData deployment

1. Create/enable a PostgreSQL database in your AlwaysData account.
2. Copy its connection details from the AlwaysData control panel.
3. Upload `bot.py`, `requirements.txt`, and your environment configuration to your AlwaysData account.
4. Create a virtual environment and install requirements.
5. Configure the environment variables in the way supported by your AlwaysData hosting setup.
6. Start `python bot.py` using an AlwaysData-supported persistent process/worker.
7. Check the process logs after startup.

Important:
- A Telegram polling bot must remain running. A short-lived web request or scheduled task is not an appropriate process manager.
- Use only one running polling instance for this bot token. Two simultaneous polling instances can conflict.
- If your AlwaysData plan does not permit a persistent process, you will need a hosting plan/service that does.
- Do not expose your database to the public internet unnecessarily. Use the connection settings and network access rules provided by AlwaysData.

## 6. Commands

| Command | Purpose |
|---|---|
| `/start` | Start bot and show keyboard |
| `/help` | Usage guide |
| `/add` | Guided transaction entry |
| `/report` | Overall summary |
| `/daily` | Today's report |
| `/weekly` | Current Monday–Sunday week |
| `/monthly` | Current month + six-month breakdown |
| `/custom` | Custom date range |
| `/top` | Top 10 spending places |
| `/biggest` | Five biggest expenses |
| `/transactions` | Recent transactions; edit/delete |
| `/cancel` | Cancel current guided action |

## 7. Transaction formats

Simple:
```text
-15000 coffee
```
The whole text after the amount is treated as the person/place.

Separate place and explanation:
```text
-20000 | Korzinka | bread
```

Income:
```text
+1500000 | Mine | salary
```

Backdated transaction:
```text
-30000 | Behruz | lunch | 2026-12-10
```

The fourth field is an ISO date (`YYYY-MM-DD`). It is interpreted as midnight in `Asia/Tashkent`. Without a date, the current timestamp is used.

## 8. Edit and delete

Use `/transactions`, then tap Edit or Delete under a record.

Edit format:
```text
-15000 | Korzinka | bread
```
Optional date:
```text
-15000 | Korzinka | bread | 2026-12-10
```
When editing without a date, the old transaction date is preserved.

## 9. Database backup

Back up PostgreSQL regularly. Example using `pg_dump` from a machine with network access:

```bash
pg_dump "postgresql://USER:PASSWORD@HOST:PORT/DATABASE" > expense_backup.sql
```

Protect the backup because it contains personal financial information.

## 10. Security notes

- The bot checks `ALLOWED_USER_ID` for every command, callback, and text message.
- Every transaction query is scoped to that Telegram user ID.
- Keep the bot token and database credentials out of source control.
- Use a strong database password.
