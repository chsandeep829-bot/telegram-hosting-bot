# Telegram Hosting Manager

A Telegram bot for managing user plans and storing uploaded project files. Includes Free, ₹1 Trial (10 minutes), Basic, Premium, Pro and Ultra tiers.

> **Important:** This initial version is a file-storage and subscription manager. It deliberately does not execute customer-uploaded Python/JavaScript/archive files. Running untrusted code inside the bot process would expose the bot token, database and hosting server. Add a separately isolated worker/container service before offering actual code execution.

## Plans

| Plan | Price | Duration | Storage | Project slots |
|---|---:|---|---:|---:|
| Free | ₹0 | Ongoing | 50 MB | 1 |
| Trial | ₹1 | 10 minutes | 100 MB | 1 |
| Basic | ₹29 | 30 days | 250 MB | 3 |
| Premium | ₹79 | 30 days | 1 GB | 10 |
| Pro | ₹149 | 30 days | 3 GB | 25 |
| Ultra | ₹299 | 30 days | 10 GB | 50 |

Prices are configuration defaults and can be changed in `hosting.py` before launch.

## Setup

Use Python 3.10 or newer.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Set environment variables (never commit your bot token):

```bash
export BOT_TOKEN="YOUR_TELEGRAM_BOT_TOKEN"
export OWNER_ID="YOUR_NUMERIC_TELEGRAM_USER_ID"
export PORT="8080"
export PAYMENT_INSTRUCTIONS="Contact @your_support_account for payment instructions"
python hosting.py
```

On Windows PowerShell use `$env:BOT_TOKEN="..."` and `$env:OWNER_ID="..."`.

Persistent storage is written to `data/`. Mount a persistent disk/volume at that location when deploying to a hosting provider.

## Bot commands

- `/start`, `/help` — welcome and help
- `/id` — show your Telegram numeric ID
- `/plans` — list plans
- `/myplan` — show current plan and quota usage
- `/buy PLAN` — create a payment request (`trial`, `basic`, `premium`, `pro`, `ultra`)
- `/myfiles` — list stored uploads
- `/deletefile FILE_ID` — delete your upload
- Owner: `/approve USER_ID PLAN` — activate only after independently verifying payment
- Owner: `/setplan USER_ID PLAN` — manually set or reset a plan

## Payment verification

This release uses manual owner approval. A request or payment screenshot is not proof of settlement. Verify the transaction in your bank/payment-provider dashboard before using `/approve`. Do not activate plans based only on a user-provided message. A verified payment-provider webhook can be integrated in a later release.

## Security notes

- Keep `BOT_TOKEN` and any payment credentials in environment secrets.
- Do not expose the SQLite database or upload directory publicly.
- Use persistent storage and regular backups.
- Uploaded files are stored with generated server-side names and are not executed.
- For real hosting execution, use dedicated isolated containers/VMs with CPU, RAM, disk, process, network and time limits; never run customer code as the bot process user.

## Health endpoints

- `GET /` — service status JSON
- `GET /health` — health check
