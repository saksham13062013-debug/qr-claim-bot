"""Telegram bot: user flow, manual admin panel (/admin, /panel, /qrpost, /eid),
group help/moderation. Private-chat user menu never runs inside groups."""
import asyncio, html, logging, re, time
from collections import defaultdict, deque
from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (CallbackQuery, ChatMemberAdministrator, ChatMemberOwner,
                           InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton,
                           Message, ReplyKeyboardMarkup)
from sqlalchemy import func, select
from .config import get_settings
from .db import SessionLocal
from .models import (AdminUser, Afk, Blacklist, Broadcast, Channel, Claim, GroupConfig,
                     GroupFilter, Note, QRTask, Ticket, User, WalletTx, Warn, Withdrawal)
from . import services as svc

log = logging.getLogger("bot")
user_router, admin_router, group_router = Router(name="user"), Router(name="admin"), Router(name="group")
PRIVATE = F.chat.type == ChatType.PRIVATE
GROUP = F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP})


class WithdrawFSM(StatesGroup):
    method = State(); destination = State(); amount = State()


class SupportFSM(StatesGroup):
    message = State()


class ProofFSM(StatesGroup):
    proof = State()


class AdminFSM(StatesGroup):
    qr_app = State(); qr_reward = State(); qr_link = State(); qr_expiry = State(); qr_image = State()
    broadcast_text = State(); broadcast_media = State(); broadcast_buttons = State()
    channel_add = State(); setting_value = State(); button_label = State(); template_text = State()
    user_search = State(); ticket_reply = State(); note_decision = State(); defaults_value = State()


class QRPostFSM(StatesGroup):
    photo = State()


# ---------- helpers ----------
def btn(buttons, key, callback=None, url=None, label=None, style=None):
    cfg = buttons.get(key, {"label": label or key, "style": "", "premium_emoji_id": ""})
    text = label or cfg["label"]
    kw = {}
    st = style if style is not None else cfg.get("style", "")
    if st in ("primary", "success", "danger"):
        kw["style"] = st
    if cfg.get("premium_emoji_id"):
        kw["icon_custom_emoji_id"] = str(cfg["premium_emoji_id"])
        text = re.sub(r"^\S+\s+", "", text) if not label else text  # icon replaces leading emoji
    if url:
        return InlineKeyboardButton(text=text, url=url, **kw)
    return InlineKeyboardButton(text=text, callback_data=callback or key, **kw)


def ikb(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def main_keyboard(s):
    b = await svc.get_buttons(s)
    keys = [["balance", "my_claims"], ["withdraw", "history"],
            ["how_to_claim", "support"], ["help"]]
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=b[k]["label"]) for k in row] for row in keys],
        resize_keyboard=True)


def mention(user: User) -> str:
    name = html.escape(user.first_name or user.username or "user")
    return f'<a href="tg://user?id={user.telegram_id}">{name}</a>'


async def is_admin(s, telegram_id: int) -> bool:
    if telegram_id and telegram_id == get_settings().owner_telegram_id:
        return True
    u = await s.scalar(select(User).where(User.telegram_id == telegram_id))
    if u and u.is_admin:
        return True
    a = await s.scalar(select(AdminUser).where(
        AdminUser.telegram_id == telegram_id, AdminUser.is_active.is_(True)))
    return a is not None


async def log_event(bot: Bot, text: str):
    try:
        async with SessionLocal() as s:
            cid = int(await svc.get_setting(s, "log_channel_id", "0") or 0) or get_settings().log_channel_id
        if cid:
            await bot.send_message(cid, text, parse_mode="HTML")
    except Exception:
        log.exception("log channel send failed")


async def missing_channels(bot: Bot, s, telegram_id: int, scope="bot"):
    settings = await svc.get_settings_map(s)
    flag = "force_join_enabled" if scope == "bot" else "group_force_join_enabled"
    if settings.get(flag) != "1":
        return []
    channels = (await s.scalars(select(Channel).where(
        Channel.scope == scope, Channel.is_active.is_(True)))).all()
    missing = []
    for ch in channels:
        try:
            m = await bot.get_chat_member(ch.chat_id, telegram_id)
            if m.status in ("left", "kicked"):
                missing.append(ch)
        except Exception:
            log.warning("force-join soft-check failed for %s (bot admin?)", ch.chat_id)
    return missing


async def force_join_gate(bot, message_or_cb, s, user) -> bool:
    """True if user may proceed."""
    missing = await missing_channels(bot, s, user.telegram_id)
    if not missing:
        return True
    b = await svc.get_buttons(s)
    rows = [[btn(b, "join_channel", url=ch.invite_link or f"https://t.me/c/{str(ch.chat_id)[4:]}",
                 label=f"📢 {ch.title or 'Join channel'}")] for ch in missing]
    rows.append([btn(b, "joined", callback="check_join")])
    text = await svc.get_template(s, "force_join")
    if isinstance(message_or_cb, CallbackQuery):
        await message_or_cb.message.answer(text, reply_markup=ikb(rows), parse_mode="HTML")
    else:
        await message_or_cb.answer(text, reply_markup=ikb(rows), parse_mode="HTML")
    return False


async def guard(bot, obj, s, user) -> bool:
    settings = await svc.get_settings_map(s)
    if user.status == "banned":
        await _reply(obj, await svc.get_template(s, "banned")); return False
    if settings.get("maintenance") == "1" and not await is_admin(s, user.telegram_id):
        await _reply(obj, await svc.get_template(s, "maintenance", **settings)); return False
    return await force_join_gate(bot, obj, s, user)


async def _reply(obj, text, **kw):
    kw.setdefault("parse_mode", "HTML")
    try:
        if isinstance(obj, CallbackQuery):
            await obj.message.answer(text, **kw)
        else:
            await obj.answer(text, **kw)
    except Exception:
        kw.pop("parse_mode", None)
        plain = re.sub(r"<[^>]+>", "", text)
        if isinstance(obj, CallbackQuery):
            await obj.message.answer(plain, **kw)
        else:
            await obj.answer(plain, **kw)


async def show_home(bot, obj, s, user):
    settings = await svc.get_settings_map(s)
    text = await svc.get_template(s, "welcome", balance=svc.usd(user.balance_cents), **settings)
    await _reply(obj, text, reply_markup=await main_keyboard(s))


# ---------- user flow ----------
@user_router.message(Command("start"), PRIVATE)
async def cmd_start(message: Message, bot: Bot, state: FSMContext):
    await state.clear()
    async with SessionLocal() as s:
        user = await svc.register_user(s, message.from_user.id, message.from_user.username,
                                       message.from_user.first_name or "")
        await log_event(bot, f"👤 User started: {mention(user)} (<code>{user.telegram_id}</code>)")
        if await guard(bot, message, s, user):
            await show_home(bot, message, s, user)


@user_router.callback_query(F.data == "check_join")
async def check_join(cb: CallbackQuery, bot: Bot):
    async with SessionLocal() as s:
        user = await svc.register_user(s, cb.from_user.id, cb.from_user.username, cb.from_user.first_name or "")
        if await guard(bot, cb, s, user):
            await cb.answer("✅ Verified")
            await show_home(bot, cb, s, user)
        else:
            await cb.answer("Please join first", show_alert=True)


@user_router.callback_query(F.data.startswith("claim:"))
async def on_claim(cb: CallbackQuery, bot: Bot):
    qr_id = int(cb.data.split(":")[1])
    async with SessionLocal() as s:
        user = await svc.register_user(s, cb.from_user.id, cb.from_user.username, cb.from_user.first_name or "")
        if not await guard(bot, cb, s, user):
            await cb.answer(); return
        result = await svc.claim_qr(s, qr_id, user)
        b = await svc.get_buttons(s)
        if result.ok:
            qr = result.qr
            await cb.answer("🎉 Claimed!")
            text = await svc.get_template(s, "claim_won", id=qr.id, app=html.escape(qr.app_name),
                                          reward=svc.usd(qr.reward_cents))
            rows = []
            if qr.payment_link:
                rows.append([btn(b, "open_link", url=qr.payment_link)])
            rows.append([btn(b, "submit_proof", callback=f"proof:{result.claim.id}")])
            rows.append([btn(b, "my_claims", callback="menu:my_claims")])
            if qr.image_file_id:
                await bot.send_photo(cb.from_user.id, qr.image_file_id, caption=text,
                                     reply_markup=ikb(rows), parse_mode="HTML")
            elif qr.image_path:
                from aiogram.types import FSInputFile
                await bot.send_photo(cb.from_user.id, FSInputFile(qr.image_path), caption=text,
                                     reply_markup=ikb(rows), parse_mode="HTML")
            else:
                await cb.message.answer(text, reply_markup=ikb(rows), parse_mode="HTML")
            await log_event(bot, f"⚡ Claim won: task #{qr.id} by {mention(user)}")
        elif result.reason == "already_claimed" and result.claimer:
            if result.claimer.id == user.id:
                await cb.answer("You already claimed this QR", show_alert=True)
            else:
                await cb.answer("Already claimed", show_alert=True)
                text = await svc.get_template(s, "already_claimed", claimer=mention(result.claimer))
                await cb.message.answer(text, parse_mode="HTML",
                                        reply_markup=ikb([[btn(b, "already_claimed",
                                                                url=f"tg://user?id={result.claimer.telegram_id}",
                                                                label=f"🔒 Claimed by {result.claimer.first_name or 'user'}")]]))
            await log_event(bot, f"🔒 Claim attempt on taken task #{qr_id} by {mention(user)}")
        elif result.reason == "expired":
            await cb.answer("Expired", show_alert=True)
            await _reply(cb, await svc.get_template(s, "expired"))
        else:
            await cb.answer("Not available", show_alert=True)


@user_router.callback_query(F.data.startswith("proof:"))
async def proof_start(cb: CallbackQuery, state: FSMContext):
    await state.set_state(ProofFSM.proof)
    await state.update_data(claim_id=int(cb.data.split(":")[1]))
    async with SessionLocal() as s:
        b = await svc.get_buttons(s)
    await cb.message.answer("📤 Send proof now — a screenshot/photo or a text note (UTR / transaction ID).",
                            reply_markup=ikb([[btn(b, "cancel", callback="cancel")]]))
    await cb.answer()


@user_router.message(ProofFSM.proof, PRIVATE)
async def proof_submit(message: Message, bot: Bot, state: FSMContext):
    data = await state.get_data(); await state.clear()
    async with SessionLocal() as s:
        user = await svc.register_user(s, message.from_user.id, message.from_user.username, message.from_user.first_name or "")
        file_id = message.photo[-1].file_id if message.photo else (
            message.document.file_id if message.document else "")
        try:
            claim = await svc.submit_proof(s, data["claim_id"], user.id,
                                           message.caption or message.text or "", file_id)
        except ValueError as e:
            await message.answer(f"⚠️ {e}"); return
        b = await svc.get_buttons(s)
        await message.answer(await svc.get_template(s, "proof_received", id=claim.qr_id),
                             parse_mode="HTML",
                             reply_markup=ikb([[btn(b, "my_claims", callback="menu:my_claims")]]))
        await log_event(bot, f"📤 Proof submitted: claim #{claim.id} task #{claim.qr_id} by {mention(user)}")
        await notify_admins(bot, s, f"📤 <b>New proof</b> claim #{claim.id} · {svc.usd(claim.reward_cents)}",
                            [[InlineKeyboardButton(text="✅ Approve", callback_data=f"adm:claim:approved:{claim.id}", style="success"),
                              InlineKeyboardButton(text="⏸ Hold", callback_data=f"adm:claim:hold:{claim.id}", style="primary"),
                              InlineKeyboardButton(text="❌ Reject", callback_data=f"adm:claim:rejected:{claim.id}", style="danger")]])


async def notify_admins(bot, s, text, rows=None):
    ids = set()
    if get_settings().owner_telegram_id:
        ids.add(get_settings().owner_telegram_id)
    for u in (await s.scalars(select(User).where(User.is_admin.is_(True)))).all():
        ids.add(u.telegram_id)
    for a in (await s.scalars(select(AdminUser).where(AdminUser.telegram_id.is_not(None)))).all():
        ids.add(a.telegram_id)
    for tid in ids:
        try:
            await bot.send_message(tid, text, parse_mode="HTML",
                                   reply_markup=ikb(rows) if rows else None)
        except Exception:
            pass


@user_router.callback_query(F.data == "cancel")
async def cancel_cb(cb: CallbackQuery, state: FSMContext, bot: Bot):
    await state.clear()
    await cb.answer("Cancelled")
    async with SessionLocal() as s:
        user = await svc.register_user(s, cb.from_user.id, cb.from_user.username, cb.from_user.first_name or "")
        await show_home(bot, cb, s, user)


async def menu_action(bot, obj, s, user, key, state):
    b = await svc.get_buttons(s)
    settings = await svc.get_settings_map(s)
    if key == "balance":
        await _reply(obj, await svc.get_template(
            s, "balance", balance=svc.usd(user.balance_cents),
            min_withdraw=svc.usd(int(settings["min_withdraw_cents"]))),
            reply_markup=ikb([[btn(b, "withdraw", callback="menu:withdraw")]]))
    elif key == "my_claims":
        claims = (await s.scalars(select(Claim).where(Claim.user_id == user.id)
                                  .order_by(Claim.id.desc()).limit(10))).all()
        if not claims:
            await _reply(obj, "🎯 No claims yet. New tasks arrive here in DM."); return
        lines, rows = ["🎯 <b>My Claims</b>"], []
        for c in claims:
            lines.append(f"#{c.qr_id} · {svc.usd(c.reward_cents)} · <b>{c.status}</b>")
            if c.status in ("reserved", "hold", "rejected"):
                rows.append([btn(b, "submit_proof", callback=f"proof:{c.id}",
                                 label=f"📤 Submit proof #{c.qr_id}")])
        await _reply(obj, "\n".join(lines), reply_markup=ikb(rows) if rows else None)
    elif key == "history":
        txs = (await s.scalars(select(WalletTx).where(WalletTx.user_id == user.id)
                               .order_by(WalletTx.id.desc()).limit(15))).all()
        ws = (await s.scalars(select(Withdrawal).where(Withdrawal.user_id == user.id)
                              .order_by(Withdrawal.id.desc()).limit(5))).all()
        lines = ["🧾 <b>History</b>"] + [f"{'+' if t.amount_cents >= 0 else ''}{svc.usd(t.amount_cents)} · {t.kind}" for t in txs]
        lines += [f"💸 Withdrawal #{w.id} {svc.usd(w.amount_cents)} · {w.status}" for w in ws]
        await _reply(obj, "\n".join(lines) if len(lines) > 1 else "🧾 No history yet.")
    elif key == "withdraw":
        await state.set_state(WithdrawFSM.method)
        await _reply(obj, f"💸 <b>Withdraw</b>\nBalance: <b>{svc.usd(user.balance_cents)}</b>\n"
                          f"Min {svc.usd(int(settings['min_withdraw_cents']))} · Max {svc.usd(int(settings['max_withdraw_cents']))}\nChoose method:",
                     reply_markup=ikb([[btn(b, "upi", callback="wd:upi"), btn(b, "binance", callback="wd:binance")],
                                       [btn(b, "cancel", callback="cancel")]]))
    elif key == "support":
        await state.set_state(SupportFSM.message)
        await _reply(obj, "🆘 " + settings.get("support_text", "Send your issue."),
                     reply_markup=ikb([[btn(b, "cancel", callback="cancel")]]))
    elif key in ("help", "how_to_claim"):
        await _reply(obj, "📖 <b>How to Claim</b>\n" + html.escape(settings.get("how_to_claim", "")),
                     reply_markup=ikb([[btn(b, "balance", callback="menu:balance"),
                                        btn(b, "support", callback="menu:support")]]))


@user_router.callback_query(F.data.startswith("menu:"))
async def menu_cb(cb: CallbackQuery, bot: Bot, state: FSMContext):
    async with SessionLocal() as s:
        user = await svc.register_user(s, cb.from_user.id, cb.from_user.username, cb.from_user.first_name or "")
        if await guard(bot, cb, s, user):
            await menu_action(bot, cb, s, user, cb.data.split(":")[1], state)
    await cb.answer()


@user_router.callback_query(F.data.startswith("wd:"))
async def wd_method(cb: CallbackQuery, state: FSMContext):
    method = cb.data.split(":")[1]
    await state.set_state(WithdrawFSM.destination)
    await state.update_data(method=method)
    async with SessionLocal() as s:
        b = await svc.get_buttons(s)
        user = await svc.register_user(s, cb.from_user.id, cb.from_user.username, cb.from_user.first_name or "")
        saved = user.upi_id if method == "upi" else user.binance_id
    prompt = "Send your UPI ID (e.g. name@okhdfcbank):" if method == "upi" else "Send your Binance ID:"
    if saved:
        prompt += f"\nSaved: <code>{html.escape(saved)}</code> — send it again to reuse."
    await cb.message.answer(prompt, parse_mode="HTML",
                            reply_markup=ikb([[btn(b, "cancel", callback="cancel")]]))
    await cb.answer()


@user_router.message(WithdrawFSM.destination, PRIVATE)
async def wd_destination(message: Message, state: FSMContext):
    dest = (message.text or "").strip()
    data = await state.get_data()
    if data.get("method") == "upi" and "@" not in dest:
        await message.answer("⚠️ That does not look like a UPI ID. Try again or Cancel."); return
    if len(dest) < 3:
        await message.answer("⚠️ Destination too short."); return
    await state.update_data(destination=dest)
    await state.set_state(WithdrawFSM.amount)
    async with SessionLocal() as s:
        b = await svc.get_buttons(s)
        settings = await svc.get_settings_map(s)
        user = await svc.register_user(s, message.from_user.id, message.from_user.username, message.from_user.first_name or "")
    await message.answer(f"Amount in USD? Balance <b>{svc.usd(user.balance_cents)}</b>, "
                         f"min {svc.usd(int(settings['min_withdraw_cents']))}. Example: 1.50",
                         parse_mode="HTML", reply_markup=ikb([[btn(b, "cancel", callback="cancel")]]))


@user_router.message(WithdrawFSM.amount, PRIVATE)
async def wd_amount(message: Message, bot: Bot, state: FSMContext):
    data = await state.get_data()
    try:
        cents = svc.parse_usd_to_cents(message.text or "")
    except ValueError as e:
        await message.answer(f"⚠️ {e}"); return
    async with SessionLocal() as s:
        user = await svc.register_user(s, message.from_user.id, message.from_user.username, message.from_user.first_name or "")
        try:
            w = await svc.create_withdrawal(s, user, cents, data["method"], data["destination"])
        except ValueError as e:
            await message.answer(f"⚠️ {e}"); return
        if data["method"] == "upi":
            user.upi_id = data["destination"]
        else:
            user.binance_id = data["destination"]
        await s.commit(); await state.clear()
        await message.answer(await svc.get_template(s, "withdraw_created", id=w.id,
                             amount=svc.usd(cents), method=data["method"]), parse_mode="HTML")
        await log_event(bot, f"💸 Withdrawal #{w.id} {svc.usd(cents)} via {w.method} by {mention(user)}")
        await notify_admins(bot, s, f"💸 <b>Withdrawal #{w.id}</b> {svc.usd(cents)} via {w.method}\n<code>{html.escape(w.destination)}</code>",
                            [[InlineKeyboardButton(text="✅ Paid", callback_data=f"adm:wd:paid:{w.id}", style="success"),
                              InlineKeyboardButton(text="❌ Reject + Refund", callback_data=f"adm:wd:rejected:{w.id}", style="danger")]])


@user_router.message(SupportFSM.message, PRIVATE)
async def support_submit(message: Message, bot: Bot, state: FSMContext):
    await state.clear()
    async with SessionLocal() as s:
        user = await svc.register_user(s, message.from_user.id, message.from_user.username, message.from_user.first_name or "")
        t = Ticket(user_id=user.id, message=message.text or message.caption or "(media)")
        s.add(t); await s.commit(); await s.refresh(t)
        await message.answer(f"✅ Support ticket #{t.id} created. We will reply here.")
        await notify_admins(bot, s, f"🆘 <b>Ticket #{t.id}</b> from {mention(user)}\n{html.escape(t.message[:500])}")


@user_router.message(PRIVATE, F.text)
async def private_text(message: Message, bot: Bot, state: FSMContext):
    """Reply-keyboard taps (labels are editable, so match against DB labels)."""
    if (message.text or "").startswith("/"):
        return
    async with SessionLocal() as s:
        buttons = await svc.get_buttons(s)
        key = next((k for k, v in buttons.items() if v["label"] == message.text), None)
        if not key:
            # premium emoji id helper for admins sending an emoji
            if await is_admin(s, message.from_user.id):
                ids = [e.custom_emoji_id for e in (message.entities or []) if e.type == "custom_emoji"]
                if ids:
                    await message.answer("Premium emoji ID: " + ", ".join(f"<code>{i}</code>" for i in ids),
                                         parse_mode="HTML"); return
            return
        user = await svc.register_user(s, message.from_user.id, message.from_user.username, message.from_user.first_name or "")
        if await guard(bot, message, s, user):
            await menu_action(bot, message, s, user, key, state)


# ---------- notify / broadcast ----------
async def notify_qr(bot: Bot, qr_id: int, only_telegram_id: int | None = None) -> tuple[int, int]:
    """DM CLAIM button only — QR image/link never leaks before claim."""
    async with SessionLocal() as s:
        qr = await s.get(QRTask, qr_id)
        if not qr or qr.status not in ("available",):
            return (0, 0)
        b = await svc.get_buttons(s)
        text = await svc.get_template(
            s, "new_task", id=qr.id, app=html.escape(qr.app_name or "Task"),
            reward=svc.usd(qr.reward_cents),
            expires=qr.expires_at.strftime("%d %b %H:%M UTC") if qr.expires_at else "—")
        if qr.description:
            text += f"\n{html.escape(qr.description)}"
        markup = ikb([[btn(b, "claim", callback=f"claim:{qr.id}")]])
        if only_telegram_id:
            targets = [only_telegram_id]
        else:
            targets = list((await s.scalars(select(User.telegram_id).where(
                User.status == "active"))).all())
        qr.notified_at = svc.now(); await s.commit()
    sem = asyncio.Semaphore(20)
    sent = failed = 0

    async def send(tid):
        nonlocal sent, failed
        async with sem:
            try:
                await bot.send_message(tid, text, reply_markup=markup, parse_mode="HTML")
                sent += 1
            except Exception:
                failed += 1
            await asyncio.sleep(0.05)
    await asyncio.gather(*(send(t) for t in targets))
    await log_event(bot, f"📣 Task #{qr_id} notified: {sent} sent, {failed} failed")
    return sent, failed


async def run_broadcast(bot: Bot, kind: str, text: str, file_id: str,
                        buttons: list, created_by: str) -> Broadcast:
    async with SessionLocal() as s:
        targets = list((await s.scalars(select(User.telegram_id).where(
            User.status == "active"))).all())
    rows = [[InlineKeyboardButton(text=b["text"], url=b["url"])] for b in buttons if b.get("url")]
    markup = ikb(rows) if rows else None
    sem = asyncio.Semaphore(15)
    ids, failed = [], 0

    async def send(tid):
        nonlocal failed
        async with sem:
            try:
                if kind == "photo":
                    m = await bot.send_photo(tid, file_id, caption=text or None,
                                             reply_markup=markup, parse_mode="HTML", request_timeout=120)
                elif kind == "video":
                    m = await bot.send_video(tid, file_id, caption=text or None,
                                             reply_markup=markup, parse_mode="HTML", request_timeout=300)
                else:
                    m = await bot.send_message(tid, text, reply_markup=markup, parse_mode="HTML")
                ids.append([tid, m.message_id])
            except Exception:
                failed += 1
            await asyncio.sleep(0.05)
    await asyncio.gather(*(send(t) for t in targets))
    async with SessionLocal() as s:
        bc = Broadcast(kind=kind, text=text, file_id=file_id, buttons_json=buttons,
                       sent_count=len(ids), failed_count=failed, message_ids=ids,
                       created_by=created_by)
        s.add(bc); await s.commit(); await s.refresh(bc)
        await svc.audit(s, created_by, "broadcast", f"#{bc.id} sent={len(ids)} failed={failed}")
    await log_event(bot, f"📢 Broadcast #{bc.id}: {len(ids)} sent, {failed} failed")
    return bc


async def delete_last_broadcast(bot: Bot) -> int:
    async with SessionLocal() as s:
        bc = await s.scalar(select(Broadcast).order_by(Broadcast.id.desc()))
        if not bc:
            return 0
        pairs = list(bc.message_ids or [])
    deleted = 0
    sem = asyncio.Semaphore(20)

    async def delete(chat_id, message_id):
        nonlocal deleted
        async with sem:
            try:
                await bot.delete_message(chat_id, message_id); deleted += 1
            except Exception:
                pass
    await asyncio.gather(*(delete(c, m) for c, m in pairs))
    return deleted


# ---------- manual Telegram admin panel ----------
def admin_home_kb():
    rows = [
        [InlineKeyboardButton(text="📊 Dashboard", callback_data="adm:dashboard", style="primary"),
         InlineKeyboardButton(text="🎯 Claims", callback_data="adm:claims", style="primary")],
        [InlineKeyboardButton(text="💸 Withdrawals", callback_data="adm:withdrawals", style="success"),
         InlineKeyboardButton(text="🔳 QR Tasks", callback_data="adm:qr", style="primary")],
        [InlineKeyboardButton(text="➕ Create QR", callback_data="adm:qr_create", style="success"),
         InlineKeyboardButton(text="📷 Upload QR (/qrpost)", callback_data="adm:qrpost", style="success")],
        [InlineKeyboardButton(text="👥 Users", callback_data="adm:users"),
         InlineKeyboardButton(text="🆘 Tickets", callback_data="adm:tickets")],
        [InlineKeyboardButton(text="📢 Broadcast", callback_data="adm:broadcast", style="primary"),
         InlineKeyboardButton(text="🗑 Delete Last Broadcast", callback_data="adm:del_broadcast", style="danger")],
        [InlineKeyboardButton(text="📺 Channels", callback_data="adm:channels"),
         InlineKeyboardButton(text="⚙️ Settings", callback_data="adm:settings")],
        [InlineKeyboardButton(text="🔘 Button Labels", callback_data="adm:buttons"),
         InlineKeyboardButton(text="📝 Templates", callback_data="adm:templates")],
        [InlineKeyboardButton(text="🎛 QR Quick Defaults", callback_data="adm:defaults"),
         InlineKeyboardButton(text="❌ Close", callback_data="cancel", style="danger")],
    ]
    return ikb(rows)


async def require_admin(obj) -> bool:
    async with SessionLocal() as s:
        ok = await is_admin(s, obj.from_user.id)
    if not ok:
        if isinstance(obj, CallbackQuery):
            await obj.answer("Admins only", show_alert=True)
        else:
            await obj.answer("🚫 Admins only.")
    return ok


@admin_router.message(Command("admin", "panel"), PRIVATE)
async def cmd_admin(message: Message):
    if not await require_admin(message):
        return
    await message.answer("🛠 <b>Admin Panel</b>", parse_mode="HTML", reply_markup=admin_home_kb())


@admin_router.message(Command("eid"), PRIVATE)
async def cmd_eid(message: Message):
    if not await require_admin(message):
        return
    await message.answer("Send any premium emoji here and I will reply with its ID.\n"
                         "Use it in web admin → Buttons → premium emoji ID, or in templates as "
                         "<code>[[emoji:ID:🔥]]</code>.", parse_mode="HTML")


@admin_router.message(Command("qrpost"), PRIVATE)
async def cmd_qrpost(message: Message, state: FSMContext):
    if not await require_admin(message):
        return
    await state.set_state(QRPostFSM.photo)
    async with SessionLocal() as s:
        st = await svc.get_settings_map(s)
    await message.answer(
        f"📷 Send the QR photo now.\nDefaults: app <b>{html.escape(st['qr_default_app'] or '—')}</b> · "
        f"reward <b>{svc.usd(int(st['qr_default_reward_cents']))}</b> · "
        f"expiry <b>{st['qr_default_expiry_minutes']} min</b>\n"
        "It will be created and DMed to all active users with a CLAIM button.",
        parse_mode="HTML")


@admin_router.message(QRPostFSM.photo, PRIVATE, F.photo)
async def qrpost_photo(message: Message, bot: Bot, state: FSMContext):
    await state.clear()
    if not await require_admin(message):
        return
    async with SessionLocal() as s:
        st = await svc.get_settings_map(s)
        qr = await svc.create_qr(
            s, app_name=st["qr_default_app"], reward_cents=int(st["qr_default_reward_cents"]),
            expiry_minutes=int(st["qr_default_expiry_minutes"]), payment_link=st["qr_default_link"],
            campaign=st["qr_default_campaign"], description=st["qr_default_description"],
            image_file_id=message.photo[-1].file_id, created_by=str(message.from_user.id))
        await svc.audit(s, str(message.from_user.id), "qr_create_qrpost", f"#{qr.id}")
    await message.answer(f"✅ Task #{qr.id} created. Notifying users…")
    sent, failed = await notify_qr(bot, qr.id)
    await message.answer(f"📣 Notified {sent} users ({failed} failed).")


@admin_router.callback_query(F.data == "adm:home")
async def adm_home(cb: CallbackQuery):
    if await require_admin(cb):
        await cb.message.answer("🛠 <b>Admin Panel</b>", parse_mode="HTML", reply_markup=admin_home_kb())
    await cb.answer()


@admin_router.callback_query(F.data == "adm:dashboard")
async def adm_dashboard(cb: CallbackQuery):
    if not await require_admin(cb):
        return
    async with SessionLocal() as s:
        st = await svc.dashboard_stats(s)
    await cb.message.answer(
        f"📊 <b>Dashboard</b>\nUsers: {st['users']} (today {st['users_today']})\n"
        f"QR available/total: {st['qr_available']}/{st['qr_total']}\n"
        f"Pending claims: {st['claims_pending']} · Pending withdrawals: {st['withdrawals_pending']}\n"
        f"Open tickets: {st['tickets_open']}\nCredited: {svc.usd(st['credited_cents'])} · "
        f"Paid out: {svc.usd(st['paid_cents'])} · Wallet liability: {svc.usd(st['wallet_cents'])}",
        parse_mode="HTML", reply_markup=admin_home_kb())
    await cb.answer()


@admin_router.callback_query(F.data.in_({"adm:claims", "adm:withdrawals", "adm:qr", "adm:users", "adm:tickets"}))
async def adm_lists(cb: CallbackQuery):
    if not await require_admin(cb):
        return
    kind = cb.data.split(":")[1]
    async with SessionLocal() as s:
        if kind == "claims":
            rows = (await s.scalars(select(Claim).order_by(Claim.id.desc()).limit(10))).all()
            lines = ["🎯 <b>Recent claims</b>"] + [
                f"#{c.id} task {c.qr_id} user {c.user_id} {svc.usd(c.reward_cents)} · {c.status}" for c in rows]
            kb_rows = [[InlineKeyboardButton(text=f"✅ #{c.id}", callback_data=f"adm:claim:approved:{c.id}", style="success"),
                        InlineKeyboardButton(text=f"⏸ #{c.id}", callback_data=f"adm:claim:hold:{c.id}"),
                        InlineKeyboardButton(text=f"❌ #{c.id}", callback_data=f"adm:claim:rejected:{c.id}", style="danger")]
                       for c in rows if c.status in ("submitted", "hold")]
        elif kind == "withdrawals":
            rows = (await s.scalars(select(Withdrawal).order_by(Withdrawal.id.desc()).limit(10))).all()
            lines = ["💸 <b>Recent withdrawals</b>"] + [
                f"#{w.id} user {w.user_id} {svc.usd(w.amount_cents)} {w.method} <code>{html.escape(w.destination)}</code> · {w.status}" for w in rows]
            kb_rows = [[InlineKeyboardButton(text=f"✅ Paid #{w.id}", callback_data=f"adm:wd:paid:{w.id}", style="success"),
                        InlineKeyboardButton(text=f"❌ Refund #{w.id}", callback_data=f"adm:wd:rejected:{w.id}", style="danger")]
                       for w in rows if w.status == "pending"]
        elif kind == "qr":
            rows = (await s.scalars(select(QRTask).order_by(QRTask.id.desc()).limit(10))).all()
            lines = ["🔳 <b>Recent QR tasks</b>"] + [
                f"#{q.id} {html.escape(q.app_name)} {svc.usd(q.reward_cents)} · {q.status}" for q in rows]
            kb_rows = [[InlineKeyboardButton(text=f"📣 Notify #{q.id}", callback_data=f"adm:qr_notify:{q.id}", style="primary"),
                        InlineKeyboardButton(text=f"🚫 Disable #{q.id}", callback_data=f"adm:qr_disable:{q.id}", style="danger")]
                       for q in rows if q.status == "available"]
        elif kind == "users":
            rows = (await s.scalars(select(User).order_by(User.id.desc()).limit(10))).all()
            total = await s.scalar(select(func.count()).select_from(User))
            lines = [f"👥 <b>Users ({total})</b>"] + [
                f"{mention(u)} <code>{u.telegram_id}</code> {svc.usd(u.balance_cents)} · {u.status}" for u in rows]
            kb_rows = []
        else:
            rows = (await s.scalars(select(Ticket).order_by(Ticket.id.desc()).limit(10))).all()
            lines = ["🆘 <b>Tickets</b>"] + [f"#{t.id} user {t.user_id} · {t.status} · {html.escape(t.message[:80])}" for t in rows]
            kb_rows = [[InlineKeyboardButton(text=f"↩️ Reply #{t.id}", callback_data=f"adm:ticket_reply:{t.id}", style="primary")]
                       for t in rows if t.status == "open"]
    kb_rows.append([InlineKeyboardButton(text="⬅️ Admin Home", callback_data="adm:home")])
    await cb.message.answer("\n".join(lines) or "Empty", parse_mode="HTML", reply_markup=ikb(kb_rows))
    await cb.answer()


@admin_router.callback_query(F.data.startswith("adm:claim:"))
async def adm_claim_decide(cb: CallbackQuery, bot: Bot):
    if not await require_admin(cb):
        return
    _, _, decision, cid = cb.data.split(":")
    async with SessionLocal() as s:
        claim = await svc.decide_claim(s, int(cid), decision)
        user = await s.get(User, claim.user_id)
        await svc.audit(s, str(cb.from_user.id), f"claim_{decision}", f"#{cid}")
        key = {"approved": "claim_approved", "rejected": "claim_rejected", "hold": "claim_hold"}[decision]
        text = await svc.get_template(s, key, id=claim.qr_id, reward=svc.usd(claim.reward_cents),
                                      balance=svc.usd(user.balance_cents), note="")
    try:
        await bot.send_message(user.telegram_id, text, parse_mode="HTML")
    except Exception:
        pass
    await log_event(bot, f"🎯 Claim #{cid} {decision} by admin {cb.from_user.id}")
    await cb.answer(f"Claim {decision}")
    await cb.message.answer(f"✅ Claim #{cid} → {decision}", reply_markup=admin_home_kb())


@admin_router.callback_query(F.data.startswith("adm:wd:"))
async def adm_wd_decide(cb: CallbackQuery, bot: Bot):
    if not await require_admin(cb):
        return
    _, _, decision, wid = cb.data.split(":")
    async with SessionLocal() as s:
        w = await svc.decide_withdrawal(s, int(wid), decision)
        user = await s.get(User, w.user_id)
        await svc.audit(s, str(cb.from_user.id), f"withdrawal_{decision}", f"#{wid}")
        key = "withdraw_paid" if decision == "paid" else "withdraw_rejected"
        text = await svc.get_template(s, key, id=w.id, amount=svc.usd(w.amount_cents))
    try:
        await bot.send_message(user.telegram_id, text, parse_mode="HTML")
    except Exception:
        pass
    await log_event(bot, f"💸 Withdrawal #{wid} {decision} by admin {cb.from_user.id}")
    await cb.answer(f"Withdrawal {decision}")
    await cb.message.answer(f"✅ Withdrawal #{wid} → {decision}", reply_markup=admin_home_kb())


@admin_router.callback_query(F.data.startswith("adm:qr_notify:"))
async def adm_qr_notify(cb: CallbackQuery, bot: Bot):
    if not await require_admin(cb):
        return
    await cb.answer("Notifying…")
    sent, failed = await notify_qr(bot, int(cb.data.split(":")[2]))
    await cb.message.answer(f"📣 Sent {sent}, failed {failed}", reply_markup=admin_home_kb())


@admin_router.callback_query(F.data.startswith("adm:qr_disable:"))
async def adm_qr_disable(cb: CallbackQuery):
    if not await require_admin(cb):
        return
    async with SessionLocal() as s:
        qr = await s.get(QRTask, int(cb.data.split(":")[2]))
        if qr and qr.status == "available":
            qr.status = "disabled"; await s.commit()
    await cb.answer("Disabled")
    await cb.message.answer("🚫 QR disabled.", reply_markup=admin_home_kb())


@admin_router.callback_query(F.data == "adm:qrpost")
async def adm_qrpost_btn(cb: CallbackQuery, state: FSMContext):
    if not await require_admin(cb):
        return
    await state.set_state(QRPostFSM.photo)
    await cb.message.answer("📷 Send the QR photo now (saved defaults will be used).")
    await cb.answer()


@admin_router.callback_query(F.data == "adm:qr_create")
async def adm_qr_create(cb: CallbackQuery, state: FSMContext):
    if not await require_admin(cb):
        return
    await state.set_state(AdminFSM.qr_app)
    await cb.message.answer("App name? (e.g. Paytm) — send - to skip")
    await cb.answer()


@admin_router.message(AdminFSM.qr_app, PRIVATE)
async def adm_qr_app(message: Message, state: FSMContext):
    await state.update_data(app="" if message.text.strip() == "-" else message.text.strip())
    await state.set_state(AdminFSM.qr_reward)
    await message.answer("Reward in USD? Example: 0.50")


@admin_router.message(AdminFSM.qr_reward, PRIVATE)
async def adm_qr_reward(message: Message, state: FSMContext):
    try:
        cents = svc.parse_usd_to_cents(message.text or "")
    except ValueError as e:
        await message.answer(f"⚠️ {e}"); return
    await state.update_data(reward_cents=cents)
    await state.set_state(AdminFSM.qr_link)
    await message.answer("Payment link? Send - for none")


@admin_router.message(AdminFSM.qr_link, PRIVATE)
async def adm_qr_link(message: Message, state: FSMContext):
    await state.update_data(link="" if message.text.strip() == "-" else message.text.strip())
    await state.set_state(AdminFSM.qr_expiry)
    await message.answer("Expiry in minutes? Example: 60")


@admin_router.message(AdminFSM.qr_expiry, PRIVATE)
async def adm_qr_expiry(message: Message, state: FSMContext):
    if not (message.text or "").strip().isdigit():
        await message.answer("⚠️ Send minutes as a number."); return
    await state.update_data(expiry=int(message.text.strip()))
    await state.set_state(AdminFSM.qr_image)
    await message.answer("Send QR photo, or send - to create without image.")


@admin_router.message(AdminFSM.qr_image, PRIVATE)
async def adm_qr_image(message: Message, bot: Bot, state: FSMContext):
    data = await state.get_data(); await state.clear()
    file_id = message.photo[-1].file_id if message.photo else ""
    async with SessionLocal() as s:
        qr = await svc.create_qr(s, app_name=data["app"], reward_cents=data["reward_cents"],
                                 expiry_minutes=data["expiry"], payment_link=data["link"],
                                 image_file_id=file_id, created_by=str(message.from_user.id))
    await message.answer(f"✅ Task #{qr.id} created.",
                         reply_markup=ikb([[InlineKeyboardButton(text="📣 Notify All", callback_data=f"adm:qr_notify:{qr.id}", style="success")],
                                           [InlineKeyboardButton(text="⬅️ Admin Home", callback_data="adm:home")]]))


@admin_router.callback_query(F.data == "adm:broadcast")
async def adm_broadcast(cb: CallbackQuery, state: FSMContext):
    if not await require_admin(cb):
        return
    await state.set_state(AdminFSM.broadcast_media)
    await cb.message.answer("📢 Send broadcast text, photo or video (caption = text).")
    await cb.answer()


@admin_router.message(AdminFSM.broadcast_media, PRIVATE)
async def adm_broadcast_media(message: Message, state: FSMContext):
    kind = "photo" if message.photo else "video" if message.video else "text"
    file_id = (message.photo[-1].file_id if message.photo else
               message.video.file_id if message.video else "")
    await state.update_data(kind=kind, file_id=file_id,
                            text=message.caption or message.text or "")
    await state.set_state(AdminFSM.broadcast_buttons)
    await message.answer("Optional URL buttons: one per line as <code>Label | https://…</code>\nSend - for none.",
                         parse_mode="HTML")


@admin_router.message(AdminFSM.broadcast_buttons, PRIVATE)
async def adm_broadcast_go(message: Message, bot: Bot, state: FSMContext):
    data = await state.get_data(); await state.clear()
    buttons = []
    if (message.text or "").strip() != "-":
        for line in (message.text or "").splitlines():
            if "|" in line:
                label, url = [p.strip() for p in line.split("|", 1)]
                if url.startswith("http"):
                    buttons.append({"text": label, "url": url})
    await message.answer("📢 Broadcasting… large videos may take a while.")
    bc = await run_broadcast(bot, data["kind"], data["text"], data["file_id"], buttons,
                             str(message.from_user.id))
    await message.answer(f"✅ Broadcast #{bc.id}: {bc.sent_count} sent, {bc.failed_count} failed.",
                         reply_markup=admin_home_kb())


@admin_router.callback_query(F.data == "adm:del_broadcast")
async def adm_del_broadcast(cb: CallbackQuery, bot: Bot):
    if not await require_admin(cb):
        return
    await cb.answer("Deleting…")
    n = await delete_last_broadcast(bot)
    await cb.message.answer(f"🗑 Deleted {n} messages from last broadcast.", reply_markup=admin_home_kb())


@admin_router.callback_query(F.data.in_({"adm:channels", "adm:settings", "adm:buttons", "adm:templates", "adm:defaults"}))
async def adm_config_lists(cb: CallbackQuery, state: FSMContext):
    if not await require_admin(cb):
        return
    kind = cb.data.split(":")[1]
    async with SessionLocal() as s:
        if kind == "channels":
            rows = (await s.scalars(select(Channel))).all()
            lines = ["📺 <b>Force-join channels</b>"] + [
                f"#{c.id} {html.escape(c.title)} <code>{c.chat_id}</code> [{c.scope}] {'on' if c.is_active else 'off'}" for c in rows]
            kb = [[InlineKeyboardButton(text="➕ Add Channel", callback_data="adm:channel_add", style="success")]]
            kb += [[InlineKeyboardButton(text=f"🗑 #{c.id}", callback_data=f"adm:channel_del:{c.id}", style="danger")] for c in rows]
        elif kind == "settings":
            st = await svc.get_settings_map(s)
            lines = ["⚙️ <b>Settings</b> (tap to edit)"]
            kb = [[InlineKeyboardButton(text=f"{k} = {str(v)[:24]}", callback_data=f"adm:setting:{k}")]
                  for k, v in st.items()]
        elif kind == "defaults":
            st = await svc.get_settings_map(s)
            keys = [k for k in st if k.startswith("qr_default_")]
            lines = ["🎛 <b>QR quick defaults</b> (tap to edit)"]
            kb = [[InlineKeyboardButton(text=f"{k} = {str(st[k])[:24]}", callback_data=f"adm:setting:{k}")]
                  for k in keys]
        elif kind == "buttons":
            b = await svc.get_buttons(s)
            lines = ["🔘 <b>Button labels</b> (tap, then send new label; edits apply on next /start)"]
            kb = [[InlineKeyboardButton(text=f"{k}: {v['label']}", callback_data=f"adm:button:{k}")]
                  for k, v in b.items()]
        else:
            from .models import Template
            rows = (await s.scalars(select(Template))).all()
            lines = ["📝 <b>Templates</b> (tap, then send new text)"]
            kb = [[InlineKeyboardButton(text=t.key, callback_data=f"adm:template:{t.key}")] for t in rows]
    kb.append([InlineKeyboardButton(text="⬅️ Admin Home", callback_data="adm:home")])
    await cb.message.answer("\n".join(lines), parse_mode="HTML", reply_markup=ikb(kb))
    await cb.answer()


@admin_router.callback_query(F.data == "adm:channel_add")
async def adm_channel_add(cb: CallbackQuery, state: FSMContext):
    if not await require_admin(cb):
        return
    await state.set_state(AdminFSM.channel_add)
    await cb.message.answer("Send: <code>chat_id | Title | https://t.me/… | bot</code>\n"
                            "Last field: bot or group. Bot must be admin in that channel.",
                            parse_mode="HTML")
    await cb.answer()


@admin_router.message(AdminFSM.channel_add, PRIVATE)
async def adm_channel_save(message: Message, state: FSMContext):
    await state.clear()
    parts = [p.strip() for p in (message.text or "").split("|")]
    if len(parts) < 3 or not parts[0].lstrip("-").isdigit():
        await message.answer("⚠️ Format: chat_id | Title | invite link | bot"); return
    async with SessionLocal() as s:
        s.add(Channel(chat_id=int(parts[0]), title=parts[1], invite_link=parts[2],
                      scope=parts[3] if len(parts) > 3 and parts[3] in ("bot", "group") else "bot"))
        await s.commit()
    await message.answer("✅ Channel added.", reply_markup=admin_home_kb())


@admin_router.callback_query(F.data.startswith("adm:channel_del:"))
async def adm_channel_del(cb: CallbackQuery):
    if not await require_admin(cb):
        return
    async with SessionLocal() as s:
        ch = await s.get(Channel, int(cb.data.split(":")[2]))
        if ch:
            await s.delete(ch); await s.commit()
    await cb.answer("Deleted")


@admin_router.callback_query(F.data.startswith("adm:setting:"))
async def adm_setting_edit(cb: CallbackQuery, state: FSMContext):
    if not await require_admin(cb):
        return
    key = cb.data.split(":", 2)[2]
    await state.set_state(AdminFSM.setting_value)
    await state.update_data(setting_key=key)
    await cb.message.answer(f"Send new value for <code>{key}</code>:", parse_mode="HTML")
    await cb.answer()


@admin_router.message(AdminFSM.setting_value, PRIVATE)
async def adm_setting_save(message: Message, state: FSMContext):
    data = await state.get_data(); await state.clear()
    async with SessionLocal() as s:
        await svc.set_setting(s, data["setting_key"], message.text or "")
    await message.answer("✅ Saved.", reply_markup=admin_home_kb())


@admin_router.callback_query(F.data.startswith("adm:button:"))
async def adm_button_edit(cb: CallbackQuery, state: FSMContext):
    if not await require_admin(cb):
        return
    await state.set_state(AdminFSM.button_label)
    await state.update_data(button_key=cb.data.split(":", 2)[2])
    await cb.message.answer("Send new label. Optional suffix: <code>| primary</code> / <code>| success</code> / "
                            "<code>| danger</code> and premium emoji as <code>| emoji:ID</code>.",
                            parse_mode="HTML")
    await cb.answer()


@admin_router.message(AdminFSM.button_label, PRIVATE)
async def adm_button_save(message: Message, state: FSMContext):
    from .models import ButtonLabel
    data = await state.get_data(); await state.clear()
    parts = [p.strip() for p in (message.text or "").split("|")]
    async with SessionLocal() as s:
        row = await s.get(ButtonLabel, data["button_key"])
        if not row:
            row = ButtonLabel(key=data["button_key"], label=parts[0]); s.add(row)
        row.label = parts[0]
        for p in parts[1:]:
            if p in ("primary", "success", "danger", ""):
                row.style = p
            elif p.startswith("emoji:"):
                row.premium_emoji_id = p.split(":", 1)[1]
        await s.commit()
    await message.answer("✅ Button saved. It applies on next /start.", reply_markup=admin_home_kb())


@admin_router.callback_query(F.data.startswith("adm:template:"))
async def adm_template_edit(cb: CallbackQuery, state: FSMContext):
    if not await require_admin(cb):
        return
    await state.set_state(AdminFSM.template_text)
    await state.update_data(template_key=cb.data.split(":", 2)[2])
    await cb.message.answer("Send new template text. Placeholders like {reward} stay as-is. "
                            "Premium emoji: <code>[[emoji:ID:🔥]]</code>", parse_mode="HTML")
    await cb.answer()


@admin_router.message(AdminFSM.template_text, PRIVATE)
async def adm_template_save(message: Message, state: FSMContext):
    from .models import Template
    data = await state.get_data(); await state.clear()
    async with SessionLocal() as s:
        row = await s.get(Template, data["template_key"])
        if row:
            row.text = message.text or ""
        else:
            s.add(Template(key=data["template_key"], text=message.text or ""))
        await s.commit()
    await message.answer("✅ Template saved.", reply_markup=admin_home_kb())


@admin_router.callback_query(F.data.startswith("adm:ticket_reply:"))
async def adm_ticket_reply(cb: CallbackQuery, state: FSMContext):
    if not await require_admin(cb):
        return
    await state.set_state(AdminFSM.ticket_reply)
    await state.update_data(ticket_id=int(cb.data.split(":")[2]))
    await cb.message.answer("Send reply to user:")
    await cb.answer()


@admin_router.message(AdminFSM.ticket_reply, PRIVATE)
async def adm_ticket_save(message: Message, bot: Bot, state: FSMContext):
    data = await state.get_data(); await state.clear()
    async with SessionLocal() as s:
        t = await s.get(Ticket, data["ticket_id"])
        if not t:
            await message.answer("Ticket not found."); return
        t.reply, t.status = message.text or "", "closed"
        user = await s.get(User, t.user_id)
        await s.commit()
    try:
        await bot.send_message(user.telegram_id, f"🆘 <b>Support reply</b> (#{t.id})\n{html.escape(t.reply)}",
                               parse_mode="HTML")
    except Exception:
        pass
    await message.answer("✅ Reply sent, ticket closed.", reply_markup=admin_home_kb())


# ---------- group help / moderation ----------
_flood: dict = defaultdict(deque)


async def group_cfg(s, chat_id, title=""):
    cfg = await s.get(GroupConfig, chat_id)
    if not cfg:
        cfg = GroupConfig(chat_id=chat_id, title=title)
        s.add(cfg); await s.commit(); await s.refresh(cfg)
    return cfg


async def chat_admin_rights(bot, chat_id, user_id):
    try:
        m = await bot.get_chat_member(chat_id, user_id)
    except Exception:
        return None
    if isinstance(m, ChatMemberOwner):
        return {"owner": True, "can_restrict_members": True, "can_delete_messages": True,
                "can_pin_messages": True}
    if isinstance(m, ChatMemberAdministrator):
        return {"owner": False, "can_restrict_members": bool(m.can_restrict_members),
                "can_delete_messages": bool(m.can_delete_messages),
                "can_pin_messages": bool(m.can_pin_messages)}
    return None


def target_id(message: Message, command: CommandObject):
    if message.reply_to_message and message.reply_to_message.from_user:
        return message.reply_to_message.from_user.id
    args = (command.args or "").split()
    for a in args:
        if a.lstrip("-").isdigit():
            return int(a)
    return None


async def need_right(message, bot, right):
    rights = await chat_admin_rights(bot, message.chat.id, message.from_user.id)
    if not rights:
        await message.reply("🚫 Group admins only."); return False
    if not rights.get(right):
        await message.reply(f"🚫 You don't have the Telegram right: {right}."); return False
    return True


def reverse_kb(action, user_id):
    labels = {"unmute": "🔊 Unmute", "unban": "✅ Unban", "unwarn": "↩️ Remove Warn"}
    return ikb([[InlineKeyboardButton(text=labels[action],
                                      callback_data=f"grp:{action}:{user_id}", style="success")]])


@group_router.message(Command("help", "start"), GROUP)
async def group_help(message: Message):
    await message.reply("🤖 <b>Group Help</b>\n/rules /notes /info /id /report /afk\n"
                        "Admins: /warn /mute /unmute /ban /unban /kick /tban /pin /unpin "
                        "/purge /del /lock /unlock /setwelcome /setrules /note /filter /blacklist",
                        parse_mode="HTML")


@group_router.message(Command("id"), GROUP)
async def group_id(message: Message):
    tid = message.reply_to_message.from_user.id if message.reply_to_message else message.from_user.id
    await message.reply(f"Chat ID: <code>{message.chat.id}</code>\nUser ID: <code>{tid}</code>",
                        parse_mode="HTML")


@group_router.message(Command("info"), GROUP)
async def group_info(message: Message):
    u = message.reply_to_message.from_user if message.reply_to_message else message.from_user
    async with SessionLocal() as s:
        warns = await s.scalar(select(func.count()).select_from(Warn).where(
            Warn.chat_id == message.chat.id, Warn.telegram_id == u.id)) or 0
    await message.reply(f"👤 {html.escape(u.full_name)}\nID: <code>{u.id}</code>\n"
                        f"Username: @{u.username or '—'}\nWarns: {warns}", parse_mode="HTML")


@group_router.message(Command("rules"), GROUP)
async def group_rules(message: Message):
    async with SessionLocal() as s:
        cfg = await group_cfg(s, message.chat.id, message.chat.title or "")
    await message.reply("📜 <b>Rules</b>\n" + html.escape(cfg.rules or "No rules set yet."),
                        parse_mode="HTML")


@group_router.message(Command("setrules", "setwelcome", "setgoodbye"), GROUP)
async def group_set_text(message: Message, bot: Bot, command: CommandObject):
    if not await need_right(message, bot, "can_delete_messages"):
        return
    async with SessionLocal() as s:
        cfg = await group_cfg(s, message.chat.id, message.chat.title or "")
        field = {"setrules": "rules", "setwelcome": "welcome", "setgoodbye": "goodbye"}[command.command]
        setattr(cfg, field, command.args or "")
        await s.commit()
    await message.reply("✅ Saved.")


@group_router.message(Command("warn", "unwarn", "mute", "unmute", "ban", "unban", "kick", "tban"), GROUP)
async def group_moderate(message: Message, bot: Bot, command: CommandObject):
    if not await need_right(message, bot, "can_restrict_members"):
        return
    tid = target_id(message, command)
    if not tid:
        await message.reply("Reply to the user's message or pass their numeric ID."); return
    cmd = command.command
    try:
        if cmd == "warn":
            async with SessionLocal() as s:
                s.add(Warn(chat_id=message.chat.id, telegram_id=tid, reason=command.args or ""))
                await s.commit()
                count = await s.scalar(select(func.count()).select_from(Warn).where(
                    Warn.chat_id == message.chat.id, Warn.telegram_id == tid))
            await message.reply(f"⚠️ Warned <code>{tid}</code> ({count}/3)", parse_mode="HTML",
                                reply_markup=reverse_kb("unwarn", tid))
            if count >= 3:
                await bot.ban_chat_member(message.chat.id, tid)
                await message.reply("🚫 3 warns — banned.")
        elif cmd == "unwarn":
            async with SessionLocal() as s:
                w = await s.scalar(select(Warn).where(Warn.chat_id == message.chat.id,
                                   Warn.telegram_id == tid).order_by(Warn.id.desc()))
                if w:
                    await s.delete(w); await s.commit()
            await message.reply("↩️ Warn removed.")
        elif cmd == "mute":
            from aiogram.types import ChatPermissions
            await bot.restrict_chat_member(message.chat.id, tid,
                                           ChatPermissions(can_send_messages=False))
            await message.reply(f"🔇 Muted <code>{tid}</code>", parse_mode="HTML",
                                reply_markup=reverse_kb("unmute", tid))
        elif cmd == "unmute":
            from aiogram.types import ChatPermissions
            await bot.restrict_chat_member(message.chat.id, tid, ChatPermissions(
                can_send_messages=True, can_send_photos=True, can_send_videos=True,
                can_send_documents=True, can_send_other_messages=True,
                can_add_web_page_previews=True))
            await message.reply("🔊 Unmuted.")
        elif cmd in ("ban", "tban"):
            until = None
            if cmd == "tban":
                mins = next((int(a) for a in (command.args or "").split() if a.isdigit()), 60)
                until = int(time.time()) + mins * 60
            await bot.ban_chat_member(message.chat.id, tid, until_date=until)
            await message.reply(f"🚫 Banned <code>{tid}</code>" + (" (temporary)" if until else ""),
                                parse_mode="HTML", reply_markup=reverse_kb("unban", tid))
        elif cmd == "unban":
            await bot.unban_chat_member(message.chat.id, tid, only_if_banned=True)
            await message.reply("✅ Unbanned.")
        elif cmd == "kick":
            await bot.ban_chat_member(message.chat.id, tid)
            await bot.unban_chat_member(message.chat.id, tid, only_if_banned=True)
            await message.reply("👢 Kicked.")
    except Exception as e:
        await message.reply(f"⚠️ Failed: {html.escape(str(e))[:200]}")
    await log_event(bot, f"🛡 Group {message.chat.id}: /{cmd} {tid} by {message.from_user.id}")


@group_router.callback_query(F.data.startswith("grp:"))
async def group_reverse(cb: CallbackQuery, bot: Bot):
    _, action, tid = cb.data.split(":")
    rights = await chat_admin_rights(bot, cb.message.chat.id, cb.from_user.id)
    if not rights or not rights.get("can_restrict_members"):
        await cb.answer("You need restrict-members right", show_alert=True); return
    try:
        if action == "unmute":
            from aiogram.types import ChatPermissions
            await bot.restrict_chat_member(cb.message.chat.id, int(tid), ChatPermissions(
                can_send_messages=True, can_send_photos=True, can_send_videos=True,
                can_send_documents=True, can_send_other_messages=True,
                can_add_web_page_previews=True))
        elif action == "unban":
            await bot.unban_chat_member(cb.message.chat.id, int(tid), only_if_banned=True)
        elif action == "unwarn":
            async with SessionLocal() as s:
                w = await s.scalar(select(Warn).where(Warn.chat_id == cb.message.chat.id,
                                   Warn.telegram_id == int(tid)).order_by(Warn.id.desc()))
                if w:
                    await s.delete(w); await s.commit()
        await cb.answer("Done")
        await cb.message.answer(f"✅ {action} done for <code>{tid}</code>", parse_mode="HTML")
    except Exception as e:
        await cb.answer(str(e)[:150], show_alert=True)


@group_router.message(Command("pin", "unpin"), GROUP)
async def group_pin(message: Message, bot: Bot, command: CommandObject):
    if not await need_right(message, bot, "can_pin_messages"):
        return
    try:
        if command.command == "pin" and message.reply_to_message:
            await bot.pin_chat_message(message.chat.id, message.reply_to_message.message_id)
            await message.reply("📌 Pinned.")
        elif command.command == "unpin":
            await bot.unpin_chat_message(message.chat.id)
            await message.reply("📌 Unpinned.")
        else:
            await message.reply("Reply to a message to pin it.")
    except Exception as e:
        await message.reply(f"⚠️ {html.escape(str(e))[:200]}")


@group_router.message(Command("del", "purge"), GROUP)
async def group_delete(message: Message, bot: Bot, command: CommandObject):
    if not await need_right(message, bot, "can_delete_messages"):
        return
    if command.command == "del" and message.reply_to_message:
        await bot.delete_message(message.chat.id, message.reply_to_message.message_id)
        await message.delete()
        return
    n = min(int((command.args or "10").split()[0]) if (command.args or "").split() and
            (command.args or "").split()[0].isdigit() else 10, 100)
    ids = list(range(message.message_id - n, message.message_id + 1))
    try:
        await bot.delete_messages(message.chat.id, ids)
    except Exception:
        for mid in ids:
            try:
                await bot.delete_message(message.chat.id, mid)
            except Exception:
                pass


@group_router.message(Command("lock", "unlock", "antilink", "antiflood"), GROUP)
async def group_locks(message: Message, bot: Bot, command: CommandObject):
    if not await need_right(message, bot, "can_delete_messages"):
        return
    arg = (command.args or "").strip().lower()
    async with SessionLocal() as s:
        cfg = await group_cfg(s, message.chat.id, message.chat.title or "")
        if command.command == "antilink":
            cfg.antilink = arg != "off"
        elif command.command == "antiflood":
            cfg.antiflood = arg != "off"
        else:
            locks = dict(cfg.locks or {})
            locks[arg or "all"] = command.command == "lock"
            cfg.locks = locks
        await s.commit()
    await message.reply("✅ Updated.")


@group_router.message(Command("note", "notes", "filter", "blacklist"), GROUP)
async def group_notes(message: Message, bot: Bot, command: CommandObject):
    args = (command.args or "").strip()
    async with SessionLocal() as s:
        if command.command == "notes":
            rows = (await s.scalars(select(Note).where(Note.chat_id == message.chat.id))).all()
            await message.reply("🗒 Notes: " + (", ".join(f"#{n.name}" for n in rows) or "none"))
            return
        if not await need_right(message, bot, "can_delete_messages"):
            return
        if command.command == "note":
            name, _, text = args.partition(" ")
            if not name or not text:
                await message.reply("Usage: /note name text"); return
            old = await s.scalar(select(Note).where(Note.chat_id == message.chat.id, Note.name == name))
            if old:
                old.text = text
            else:
                s.add(Note(chat_id=message.chat.id, name=name, text=text))
        elif command.command == "filter":
            kw, _, text = args.partition(" ")
            if not kw or not text:
                await message.reply("Usage: /filter keyword reply text"); return
            old = await s.scalar(select(GroupFilter).where(
                GroupFilter.chat_id == message.chat.id, GroupFilter.keyword == kw.lower()))
            if old:
                old.reply = text
            else:
                s.add(GroupFilter(chat_id=message.chat.id, keyword=kw.lower(), reply=text))
        else:
            if not args:
                await message.reply("Usage: /blacklist word"); return
            s.add(Blacklist(chat_id=message.chat.id, word=args.lower()))
        await s.commit()
    await message.reply("✅ Saved.")


@group_router.message(Command("afk"), GROUP)
async def group_afk(message: Message, command: CommandObject):
    async with SessionLocal() as s:
        row = await s.get(Afk, message.from_user.id)
        if row:
            row.reason = command.args or ""
        else:
            s.add(Afk(telegram_id=message.from_user.id, reason=command.args or ""))
        await s.commit()
    await message.reply("💤 Marked AFK.")


@group_router.message(Command("report"), GROUP)
async def group_report(message: Message, bot: Bot):
    target = message.reply_to_message.from_user.id if message.reply_to_message else "—"
    await message.reply("🚨 Reported to admins.")
    await log_event(bot, f"🚨 Report in {message.chat.id} about {target} by {message.from_user.id}")


@group_router.message(GROUP, F.new_chat_members)
async def group_welcome(message: Message, bot: Bot):
    async with SessionLocal() as s:
        cfg = await group_cfg(s, message.chat.id, message.chat.title or "")
        for m in message.new_chat_members:
            missing = await missing_channels(bot, s, m.id, scope="group")
            if missing:
                rows = [[InlineKeyboardButton(text=f"📢 {c.title or 'Join'}",
                                               url=c.invite_link, style="primary")]
                        for c in missing if c.invite_link]
                await message.answer(f"👋 {html.escape(m.full_name)}, please join the required channel(s) first.",
                                     reply_markup=ikb(rows) if rows else None)
            text = (cfg.welcome or "").replace("{name}", html.escape(m.full_name))
            if text:
                await message.answer(text, parse_mode="HTML")


@group_router.message(GROUP, F.left_chat_member)
async def group_goodbye(message: Message):
    async with SessionLocal() as s:
        cfg = await group_cfg(s, message.chat.id, message.chat.title or "")
    if cfg.goodbye:
        await message.answer(cfg.goodbye.replace(
            "{name}", html.escape(message.left_chat_member.full_name)), parse_mode="HTML")


@group_router.message(GROUP)
async def group_watch(message: Message, bot: Bot):
    """Filters, notes (#name), blacklist, antilink, antiflood, locks, AFK return."""
    if message.from_user and message.from_user.is_bot:
        return
    text = message.text or message.caption or ""
    async with SessionLocal() as s:
        cfg = await group_cfg(s, message.chat.id, message.chat.title or "")
        if message.from_user:
            afk = await s.get(Afk, message.from_user.id)
            if afk:
                await s.delete(afk); await s.commit()
                await message.reply("👋 Welcome back, AFK removed.")
        if text.startswith("#") and len(text) > 1:
            note = await s.scalar(select(Note).where(
                Note.chat_id == message.chat.id, Note.name == text[1:].split()[0]))
            if note:
                await message.reply(note.text); return
        rights = await chat_admin_rights(bot, message.chat.id, message.from_user.id) \
            if message.from_user else None
        if rights:
            return  # admins bypass filters/locks
        locks = cfg.locks or {}
        locked = locks.get("all") or (locks.get("photo") and message.photo) or \
            (locks.get("video") and message.video) or (locks.get("sticker") and message.sticker) or \
            (locks.get("link") and re.search(r"https?://|t\.me/", text))
        bad = False
        if cfg.antilink and re.search(r"https?://|t\.me/|www\.", text):
            bad = True
        if not bad and text:
            words = (await s.scalars(select(Blacklist.word).where(
                Blacklist.chat_id == message.chat.id))).all()
            bad = any(w in text.lower() for w in words)
        if cfg.antiflood and message.from_user:
            dq = _flood[(message.chat.id, message.from_user.id)]
            dq.append(time.time())
            while dq and dq[0] < time.time() - 10:
                dq.popleft()
            if len(dq) > 6:
                bad = True
        if locked or bad:
            try:
                await message.delete()
            except Exception:
                pass
            return
        if text:
            f = await s.scalar(select(GroupFilter).where(
                GroupFilter.chat_id == message.chat.id,
                GroupFilter.keyword == text.strip().lower()))
            if f:
                await message.reply(f.reply)


# ---------- dispatcher ----------
def build_dispatcher() -> Dispatcher:
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_routers(admin_router, user_router, group_router)

    @dp.errors()
    async def on_error(event):
        log.exception("update error: %s", event.exception)
        return True  # one bad update must not crash the bot
    return dp


async def background_jobs(bot: Bot):
    while True:
        try:
            async with SessionLocal() as s:
                await svc.expire_qrs(s)
                due = await svc.due_scheduled(s)
            for qr in due:
                await notify_qr(bot, qr.id)
        except Exception:
            log.exception("background job failed")
        await asyncio.sleep(30)
