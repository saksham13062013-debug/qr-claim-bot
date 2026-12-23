# Telegram QR Claim & Rewards Bot

Production-ready QR reward tasks: admin posts a QR task, users get a DM with a
**CLAIM** button only (QR/link never leaks before claim), exactly **one** user
wins each QR (atomic DB update + unique constraint), winner submits proof,
admin approves → wallet credited in **USD integer cents**, users withdraw via
UPI or Binance ID (manual payout). Includes a secure web admin panel, a manual
in-Telegram admin panel, force-join, broadcast, logs channel and group help.

Stack: Python 3.12 · FastAPI · aiogram 3 (long polling, 1 instance) ·
SQLAlchemy 2 async + asyncpg · PostgreSQL · JWT cookie + CSRF · Docker/Railway.

## Deploy on Railway

1. Create a Railway project → **Add PostgreSQL** plugin.
2. Add this repo as a service (Dockerfile is auto-detected). **Keep replicas = 1**
   (long polling; two instances would double-handle updates).
3. Set variables (see `.env.example`):
   `BOT_TOKEN`, `DATABASE_URL` (reference the Postgres plugin variable),
   `SECRET_KEY` (long random), `OWNER_TELEGRAM_ID`, `ADMIN_USERNAME`,
   `ADMIN_PASSWORD`, `LOG_CHANNEL_ID` (optional), `PUBLIC_BASE_URL`
   (your Railway domain, `https://…`).
4. Generate a public domain for the service — that domain is the web admin panel.
5. Optional: attach a Volume at `/data` so uploaded QR images survive redeploys.
6. Deploy. Tables + default settings/buttons/templates + owner admin are created
   automatically on first boot (idempotent).

## First setup

- Web admin: open your domain, login with `ADMIN_USERNAME` / `ADMIN_PASSWORD`.
- Telegram admin: DM the bot `/admin` (or `/panel`) from `OWNER_TELEGRAM_ID`.
  Add more admins in web panel → Admins (set their Telegram ID for `/admin` access).
- Force join: add the bot as **admin** in each channel, then web panel →
  Channels (chat ID like `-100…`, title, invite link, scope `bot` or `group`).
  Toggle in Settings (`force_join_enabled`, `group_force_join_enabled`).
- QR quick defaults: Settings → `qr_default_*`, then in bot DM send `/qrpost`
  and a QR photo — task is created and DMed to all active users.
- Or create QR in web panel (app, reward, expiry, link, campaign, image upload,
  schedule, clone, notify all / one user).

## How claiming works (lock rules)

- Notify DM contains only task info + CLAIM button. No QR image, no payment link.
- First tap wins via one atomic `UPDATE … WHERE status='available'`; everyone
  else sees “already claimed” with the claimer's name (tap opens their profile).
- Winner receives QR image / payment link + Submit Proof.
- Approve credits wallet exactly once (status transition + unique wallet ref).
  Reject/hold **never re-opens** the QR to everyone; the claimer can resubmit proof.
- Withdrawals debit atomically (insufficient balance is blocked), min/max come
  from Settings; reject refunds exactly once.

## Customisation

- Buttons: web panel → Buttons (label, colour `primary`=blue / `success`=green /
  `danger`=red, premium emoji ID). Edits persist and apply on next `/start`.
  Get an emoji ID with `/eid` in bot DM (send a premium emoji).
- Templates: web panel → Templates. Premium emoji markup: `[[emoji:ID:🔥]]`.
  Placeholders like `{reward}`, `{balance}`, `{claimer}` are substituted.
- Premium emoji rendering requires Telegram Premium on the account that created
  the bot in BotFather — no code can bypass that; normal emoji show otherwise.

## Broadcast

Telegram `/admin` → Broadcast: send text/photo/video (large video uses a long
timeout), optional URL buttons. Web panel broadcast runs in the background so
the request never client-times-out. Message IDs are tracked; “Delete Last
Broadcast” removes them where Telegram allows. DM users only.

## Group help

Add bot as group admin. Commands: `/rules /notes #name /info /id /report /afk`,
admins (real Telegram rights checked): `/warn /unwarn /mute /unmute /ban /unban
/kick /tban /pin /unpin /purge /del /lock /unlock /setwelcome /setrules /note
/filter /blacklist /antilink /antiflood`. Action replies carry reverse buttons
(e.g. Mute → Unmute). The user reward menu never runs inside groups.

## Security notes

- Secrets only via environment variables; never commit `.env` or the bot token.
- Web admin: PBKDF2 password hashing, JWT in HttpOnly cookie, CSRF token on
  every mutation, RBAC roles owner/admin/manager/viewer, owner-only dangerous
  actions, audit log + CSV exports.
- Money is integer cents everywhere; no floats in the database.
- One bad Telegram update never crashes the bot (global error handler + logs).

## Local development / tests

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt pytest pytest-asyncio aiosqlite
.venv/bin/python -m pytest tests -q
```

Tests cover registration, QR uniqueness/expiry, a 10-way simultaneous claim race
(exactly one winner), duplicate claim, approve-credits-once, reject-keeps-lock,
withdraw min/insufficient/refund, auth + CSRF + RBAC, button persistence.

## Troubleshooting

- **Dashboard stuck**: stats is one lightweight call with frontend timeout+retry;
  check `/health` and Railway logs; verify `DATABASE_URL` points at Postgres.
- **Force join not checking**: bot must be admin in the channel; check chat ID
  format `-100…` and that `force_join_enabled=1`.
- **Premium emoji not showing**: confirm Premium on the BotFather creator
  account, ID saved in Buttons, then `/start` again.
- **Broadcast video slow**: normal for large files; it runs in background and
  counts appear in Broadcasts/Audit.
- **Two bot instances**: set Railway replicas to 1.
