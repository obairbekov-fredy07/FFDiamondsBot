# FFDiamondsBot

Telegram bot for coin-based Free Fire Diamond rewards, referrals, weekly Lite requests,
promo codes, mandatory subscriptions, applications, and administration.

## Features

- User balance and referral link
- 10 coins for each valid referral
- Mandatory channel subscriptions
- Automatic referral coin rollback if a referred user leaves a required channel
- Diamond and weekly/card redemption applications
- Promo-code wheel (configurable codes)
- Admin balance add/deduct, block/unblock, channel management, and statistics
- Inline Telegram Premium-style buttons

## Quick start

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env, then:
python bot.py
```

## Environment variables

| Variable | Description |
|---|---|
| `BOT_TOKEN` | Token from @BotFather |
| `ADMIN_IDS` | Comma-separated numeric Telegram admin IDs |
| `REQUIRED_CHANNELS` | Comma-separated usernames or numeric IDs |
| `PAYMENT_CHANNEL` | Channel username for redemption/payment notifications |
| `DATABASE_PATH` | SQLite file path (default: `bot.db`) |
| `APP_URL` | Public URL when using webhook mode (optional) |
Telegram bot for coin-based Free Fire diamonds reward and referral management
