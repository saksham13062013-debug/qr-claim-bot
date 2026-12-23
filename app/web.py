"""FastAPI web admin: JWT cookie + CSRF, RBAC, paginated lists, CSV export.
Dashboard stats is a single lightweight aggregate call (no skeleton hang:
frontend uses timeout + retry and shows an error state)."""
import csv, html, io, logging, os, secrets
from datetime import datetime, timezone
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from .config import get_settings
from .db import SessionLocal, get_session
from .defaults import has_permission
from .models import (AdminUser, AuditLog, Broadcast, ButtonLabel, Channel, Claim,
                     GroupConfig, QRTask, Setting, Template, Ticket, User, Withdrawal)
from . import services as svc
from .security import decode_jwt, hash_password, make_csrf, make_jwt, valid_csrf, verify_password

log = logging.getLogger("web")
app = FastAPI(title="QR Claim Admin", docs_url=None, redoc_url=None)
STATIC = os.path.join(os.path.dirname(__file__), "static")
_bot = None


def set_bot(bot):
    global _bot
    _bot = bot


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/")
async def index():
    return FileResponse(os.path.join(STATIC, "admin.html"),
                        headers={"Cache-Control": "no-cache"})


# ---------- auth ----------
class LoginIn(BaseModel):
    username: str
    password: str


async def current_admin(request: Request, s=Depends(get_session)) -> AdminUser:
    token = request.cookies.get("admin_token", "")
    if not token:
        raise HTTPException(401, "Login required")
    try:
        payload = decode_jwt(token)
    except Exception:
        raise HTTPException(401, "Session expired")
    admin = await s.get(AdminUser, int(payload["sub"]))
    if not admin or not admin.is_active:
        raise HTTPException(401, "Account disabled")
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        if not valid_csrf(admin.id, request.headers.get("x-csrf-token", "")):
            raise HTTPException(403, "CSRF check failed — refresh and retry")
    return admin


def require(perm):
    async def dep(admin: AdminUser = Depends(current_admin)):
        if not has_permission(admin.role, admin.permissions, perm):
            raise HTTPException(403, f"Missing permission: {perm}")
        return admin
    return dep


@app.post("/api/auth/login")
async def login(body: LoginIn, s=Depends(get_session)):
    admin = await s.scalar(select(AdminUser).where(AdminUser.username == body.username))
    if not admin or not admin.is_active or not verify_password(body.password, admin.password_hash):
        raise HTTPException(401, "Invalid username or password")
    resp = JSONResponse({"username": admin.username, "role": admin.role,
                         "csrf": make_csrf(admin.id)})
    secure = get_settings().public_base_url.startswith("https")
    resp.set_cookie("admin_token", make_jwt(admin.id, admin.username, admin.role),
                    httponly=True, samesite="lax", secure=secure, max_age=12 * 3600, path="/")
    return resp


@app.post("/api/auth/logout")
async def logout(admin: AdminUser = Depends(current_admin)):
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("admin_token", path="/")
    return resp


@app.get("/api/auth/me")
async def me(admin: AdminUser = Depends(current_admin)):
    return {"username": admin.username, "role": admin.role, "csrf": make_csrf(admin.id)}


@app.get("/api/dashboard")
async def dashboard(admin=Depends(require("dashboard")), s=Depends(get_session)):
    return await svc.dashboard_stats(s)


# ---------- generic paginated lists ----------
def page_params(request: Request):
    page = max(1, int(request.query_params.get("page", 1)))
    size = min(100, max(1, int(request.query_params.get("size", 25))))
    return page, size


async def paginate(s, stmt, model, page, size, serialize):
    total = await s.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = (await s.scalars(stmt.order_by(model.id.desc())
                            .offset((page - 1) * size).limit(size))).all()
    return {"total": total, "page": page, "size": size,
            "items": [serialize(r) for r in rows]}


def user_dict(u): return {"id": u.id, "telegram_id": u.telegram_id, "username": u.username,
    "first_name": u.first_name, "balance_cents": u.balance_cents, "balance": svc.usd(u.balance_cents),
    "status": u.status, "is_admin": u.is_admin, "created_at": str(u.created_at)}
def qr_dict(q): return {"id": q.id, "code": q.code, "app_name": q.app_name,
    "reward_cents": q.reward_cents, "reward": svc.usd(q.reward_cents), "status": q.status,
    "campaign": q.campaign, "payment_link": q.payment_link, "claimed_by_id": q.claimed_by_id,
    "expires_at": str(q.expires_at or ""), "created_at": str(q.created_at)}
def claim_dict(c): return {"id": c.id, "qr_id": c.qr_id, "user_id": c.user_id, "status": c.status,
    "reward": svc.usd(c.reward_cents), "proof_text": c.proof_text, "created_at": str(c.created_at)}
def wd_dict(w): return {"id": w.id, "user_id": w.user_id, "amount": svc.usd(w.amount_cents),
    "amount_cents": w.amount_cents, "method": w.method, "destination": w.destination,
    "status": w.status, "created_at": str(w.created_at)}
def ticket_dict(t): return {"id": t.id, "user_id": t.user_id, "message": t.message,
    "status": t.status, "reply": t.reply, "created_at": str(t.created_at)}
def audit_dict(a): return {"id": a.id, "actor": a.actor, "action": a.action,
    "detail": a.detail, "created_at": str(a.created_at)}


@app.get("/api/users")
async def users(request: Request, admin=Depends(require("users")), s=Depends(get_session)):
    q = request.query_params.get("q", "").strip()
    stmt = select(User)
    if q:
        stmt = stmt.where(or_(User.username.ilike(f"%{q}%"), User.first_name.ilike(f"%{q}%"),
                              User.telegram_id == int(q) if q.isdigit() else False))
    if request.query_params.get("status"):
        stmt = stmt.where(User.status == request.query_params["status"])
    page, size = page_params(request)
    return await paginate(s, stmt, User, page, size, user_dict)


class UserPatch(BaseModel):
    status: str | None = None
    is_admin: bool | None = None
    adjust_cents: int | None = None


@app.patch("/api/users/{uid}")
async def patch_user(uid: int, body: UserPatch, admin=Depends(require("users")), s=Depends(get_session)):
    u = await s.get(User, uid)
    if not u:
        raise HTTPException(404, "User not found")
    if body.status in ("active", "banned"):
        u.status = body.status
    if body.is_admin is not None:
        u.is_admin = body.is_admin
    if body.adjust_cents:
        from .models import WalletTx
        u.balance_cents += body.adjust_cents
        s.add(WalletTx(user_id=u.id, amount_cents=body.adjust_cents, kind="admin_adjust",
                       ref_type="admin", ref_id=secrets.randbelow(2_000_000_000)))
    await s.commit()
    await svc.audit(s, admin.username, "user_patch", f"#{uid} {body.model_dump(exclude_none=True)}")
    return user_dict(u)


@app.get("/api/qr")
async def qr_list(request: Request, admin=Depends(require("qr")), s=Depends(get_session)):
    stmt = select(QRTask)
    if request.query_params.get("status"):
        stmt = stmt.where(QRTask.status == request.query_params["status"])
    if request.query_params.get("q"):
        q = request.query_params["q"]
        stmt = stmt.where(or_(QRTask.app_name.ilike(f"%{q}%"), QRTask.code.ilike(f"%{q}%"),
                              QRTask.campaign.ilike(f"%{q}%")))
    page, size = page_params(request)
    return await paginate(s, stmt, QRTask, page, size, qr_dict)


class QRIn(BaseModel):
    app_name: str = ""
    reward_usd: str
    expiry_minutes: int = 60
    payment_link: str = ""
    campaign: str = ""
    description: str = ""
    scheduled_at: str | None = None
    notify: bool = False
    notify_telegram_id: int | None = None


@app.post("/api/qr")
async def qr_create(body: QRIn, admin=Depends(require("qr")), s=Depends(get_session)):
    try:
        cents = svc.parse_usd_to_cents(body.reward_usd)
        scheduled = datetime.fromisoformat(body.scheduled_at) if body.scheduled_at else None
        if scheduled and scheduled.tzinfo is None:
            scheduled = scheduled.replace(tzinfo=timezone.utc)
        qr = await svc.create_qr(s, app_name=body.app_name, reward_cents=cents,
                                 expiry_minutes=body.expiry_minutes, payment_link=body.payment_link,
                                 campaign=body.campaign, description=body.description,
                                 created_by=admin.username, scheduled_at=scheduled)
    except ValueError as e:
        raise HTTPException(400, str(e))
    await svc.audit(s, admin.username, "qr_create", f"#{qr.id}")
    result = qr_dict(qr)
    if body.notify and _bot and qr.status == "available":
        from .bot import notify_qr
        sent, failed = await notify_qr(_bot, qr.id, body.notify_telegram_id)
        result.update({"notified": sent, "notify_failed": failed})
    return result


@app.post("/api/qr/{qid}/image")
async def qr_image(qid: int, file: UploadFile = File(...),
                   admin=Depends(require("qr")), s=Depends(get_session)):
    qr = await s.get(QRTask, qid)
    if not qr:
        raise HTTPException(404, "QR not found")
    if file.content_type not in ("image/png", "image/jpeg", "image/webp"):
        raise HTTPException(400, "Upload a PNG/JPG/WebP image")
    data = await file.read()
    if len(data) > 10 * 1024 * 1024:
        raise HTTPException(400, "Image too large (max 10 MB)")
    os.makedirs(get_settings().upload_dir, exist_ok=True)
    ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}[file.content_type]
    path = os.path.join(get_settings().upload_dir, f"qr_{qid}{ext}")
    with open(path, "wb") as f:
        f.write(data)
    qr.image_path = path
    await s.commit()
    return {"ok": True, "image_path": path}


@app.post("/api/qr/{qid}/clone")
async def qr_clone(qid: int, admin=Depends(require("qr")), s=Depends(get_session)):
    old = await s.get(QRTask, qid)
    if not old:
        raise HTTPException(404, "QR not found")
    qr = await svc.create_qr(s, app_name=old.app_name, reward_cents=old.reward_cents,
                             expiry_minutes=60, payment_link=old.payment_link,
                             campaign=old.campaign, description=old.description,
                             image_file_id=old.image_file_id, image_path=old.image_path,
                             created_by=admin.username)
    return qr_dict(qr)


@app.post("/api/qr/{qid}/notify")
async def qr_notify(qid: int, body: dict = {}, admin=Depends(require("qr")), s=Depends(get_session)):
    if not _bot:
        raise HTTPException(503, "Bot is not running in this process")
    from .bot import notify_qr
    sent, failed = await notify_qr(_bot, qid, body.get("telegram_id"))
    await svc.audit(s, admin.username, "qr_notify", f"#{qid} sent={sent}")
    return {"sent": sent, "failed": failed}


@app.post("/api/qr/{qid}/disable")
async def qr_disable(qid: int, admin=Depends(require("qr")), s=Depends(get_session)):
    qr = await s.get(QRTask, qid)
    if not qr:
        raise HTTPException(404, "QR not found")
    if qr.status == "available":
        qr.status = "disabled"; await s.commit()
    return qr_dict(qr)


@app.get("/api/claims")
async def claims(request: Request, admin=Depends(require("claims")), s=Depends(get_session)):
    stmt = select(Claim)
    if request.query_params.get("status"):
        stmt = stmt.where(Claim.status == request.query_params["status"])
    page, size = page_params(request)
    return await paginate(s, stmt, Claim, page, size, claim_dict)


@app.post("/api/claims/{cid}/decide")
async def claim_decide(cid: int, body: dict, admin=Depends(require("claims")), s=Depends(get_session)):
    try:
        claim = await svc.decide_claim(s, cid, body.get("decision", ""), body.get("note", ""))
    except ValueError as e:
        raise HTTPException(400, str(e))
    await svc.audit(s, admin.username, f"claim_{body.get('decision')}", f"#{cid}")
    if _bot:
        user = await s.get(User, claim.user_id)
        key = {"approved": "claim_approved", "rejected": "claim_rejected",
               "hold": "claim_hold"}[claim.status]
        note = f"\nNote: {html.escape(claim.admin_note)}" if claim.admin_note else ""
        text = await svc.get_template(s, key, id=claim.qr_id, reward=svc.usd(claim.reward_cents),
                                      balance=svc.usd(user.balance_cents), note=note)
        try:
            await _bot.send_message(user.telegram_id, text, parse_mode="HTML")
        except Exception:
            pass
    return claim_dict(claim)


@app.get("/api/withdrawals")
async def withdrawals(request: Request, admin=Depends(require("withdrawals")), s=Depends(get_session)):
    stmt = select(Withdrawal)
    if request.query_params.get("status"):
        stmt = stmt.where(Withdrawal.status == request.query_params["status"])
    page, size = page_params(request)
    return await paginate(s, stmt, Withdrawal, page, size, wd_dict)


@app.post("/api/withdrawals/{wid}/decide")
async def wd_decide(wid: int, body: dict, admin=Depends(require("withdrawals")), s=Depends(get_session)):
    try:
        w = await svc.decide_withdrawal(s, wid, body.get("decision", ""), body.get("note", ""))
    except ValueError as e:
        raise HTTPException(400, str(e))
    await svc.audit(s, admin.username, f"withdrawal_{body.get('decision')}", f"#{wid}")
    if _bot:
        user = await s.get(User, w.user_id)
        key = "withdraw_paid" if w.status == "paid" else "withdraw_rejected"
        text = await svc.get_template(s, key, id=w.id, amount=svc.usd(w.amount_cents))
        try:
            await _bot.send_message(user.telegram_id, text, parse_mode="HTML")
        except Exception:
            pass
    return wd_dict(w)


@app.get("/api/tickets")
async def tickets(request: Request, admin=Depends(require("tickets")), s=Depends(get_session)):
    stmt = select(Ticket)
    if request.query_params.get("status"):
        stmt = stmt.where(Ticket.status == request.query_params["status"])
    page, size = page_params(request)
    return await paginate(s, stmt, Ticket, page, size, ticket_dict)


@app.post("/api/tickets/{tid}/reply")
async def ticket_reply(tid: int, body: dict, admin=Depends(require("tickets")), s=Depends(get_session)):
    t = await s.get(Ticket, tid)
    if not t:
        raise HTTPException(404, "Ticket not found")
    t.reply, t.status = body.get("reply", ""), "closed"
    user = await s.get(User, t.user_id)
    await s.commit()
    if _bot and user:
        try:
            await _bot.send_message(user.telegram_id,
                f"🆘 <b>Support reply</b> (#{t.id})\n{html.escape(t.reply)}", parse_mode="HTML")
        except Exception:
            pass
    return ticket_dict(t)


@app.get("/api/channels")
async def channels(admin=Depends(require("channels")), s=Depends(get_session)):
    rows = (await s.scalars(select(Channel))).all()
    return [{"id": c.id, "chat_id": c.chat_id, "title": c.title, "invite_link": c.invite_link,
             "scope": c.scope, "is_active": c.is_active} for c in rows]


@app.post("/api/channels")
async def channel_create(body: dict, admin=Depends(require("channels")), s=Depends(get_session)):
    c = Channel(chat_id=int(body["chat_id"]), title=body.get("title", ""),
                invite_link=body.get("invite_link", ""),
                scope=body.get("scope", "bot") if body.get("scope") in ("bot", "group") else "bot")
    s.add(c); await s.commit(); await s.refresh(c)
    return {"id": c.id}


@app.delete("/api/channels/{cid}")
async def channel_delete(cid: int, admin=Depends(require("channels")), s=Depends(get_session)):
    c = await s.get(Channel, cid)
    if c:
        await s.delete(c); await s.commit()
    return {"ok": True}


@app.get("/api/settings")
async def settings_get(admin=Depends(require("settings")), s=Depends(get_session)):
    return await svc.get_settings_map(s)


@app.put("/api/settings")
async def settings_put(body: dict, admin=Depends(require("settings")), s=Depends(get_session)):
    for k, v in body.items():
        row = await s.get(Setting, k)
        if row:
            row.value = str(v)
        else:
            s.add(Setting(key=k, value=str(v)))
    await s.commit()
    await svc.audit(s, admin.username, "settings_update", ",".join(body.keys()))
    return await svc.get_settings_map(s)


@app.get("/api/buttons")
async def buttons_get(admin=Depends(require("buttons")), s=Depends(get_session)):
    return await svc.get_buttons(s)


@app.put("/api/buttons/{key}")
async def button_put(key: str, body: dict, admin=Depends(require("buttons")), s=Depends(get_session)):
    row = await s.get(ButtonLabel, key)
    if not row:
        row = ButtonLabel(key=key, label=body.get("label", key)); s.add(row)
    row.label = body.get("label", row.label)
    if body.get("style") in ("primary", "success", "danger", ""):
        row.style = body["style"]
    if "premium_emoji_id" in body:
        row.premium_emoji_id = str(body["premium_emoji_id"] or "")
    await s.commit()
    await svc.audit(s, admin.username, "button_update", key)
    return {"key": key, "label": row.label, "style": row.style,
            "premium_emoji_id": row.premium_emoji_id}


@app.get("/api/templates")
async def templates_get(admin=Depends(require("templates")), s=Depends(get_session)):
    rows = (await s.scalars(select(Template))).all()
    return {t.key: t.text for t in rows}


@app.put("/api/templates/{key}")
async def template_put(key: str, body: dict, admin=Depends(require("templates")), s=Depends(get_session)):
    row = await s.get(Template, key)
    if row:
        row.text = body.get("text", "")
    else:
        s.add(Template(key=key, text=body.get("text", "")))
    await s.commit()
    return {"ok": True}


class BroadcastIn(BaseModel):
    kind: str = "text"
    text: str = ""
    file_id: str = ""
    buttons: list = []


@app.post("/api/broadcast")
async def broadcast(body: BroadcastIn, admin=Depends(require("broadcast"))):
    if not _bot:
        raise HTTPException(503, "Bot is not running in this process")
    if body.kind not in ("text", "photo", "video"):
        raise HTTPException(400, "kind must be text/photo/video")
    if body.kind == "text" and not body.text.strip():
        raise HTTPException(400, "Text is required")
    if body.kind in ("photo", "video") and not body.file_id:
        raise HTTPException(400, "file_id is required for media broadcast (send media to bot admin to get one, or use Telegram panel)")
    from .bot import run_broadcast
    # long-running send: run in background so the HTTP request never client-times-out
    import asyncio
    async def job():
        try:
            await run_broadcast(_bot, body.kind, body.text, body.file_id, body.buttons, admin.username)
        except Exception:
            log.exception("broadcast failed")
    asyncio.create_task(job())
    return {"queued": True, "note": "Broadcast running in background; check Audit/Broadcasts for counts."}


@app.post("/api/broadcast/delete-last")
async def broadcast_delete(admin=Depends(require("broadcast"))):
    if not _bot:
        raise HTTPException(503, "Bot is not running in this process")
    from .bot import delete_last_broadcast
    return {"deleted": await delete_last_broadcast(_bot)}


@app.get("/api/broadcasts")
async def broadcasts(request: Request, admin=Depends(require("broadcast")), s=Depends(get_session)):
    page, size = page_params(request)
    return await paginate(s, select(Broadcast), Broadcast, page, size,
                          lambda b: {"id": b.id, "kind": b.kind, "sent": b.sent_count,
                                     "failed": b.failed_count, "created_at": str(b.created_at)})


@app.get("/api/groups")
async def groups(admin=Depends(require("groups")), s=Depends(get_session)):
    rows = (await s.scalars(select(GroupConfig))).all()
    return [{"chat_id": g.chat_id, "title": g.title, "welcome": g.welcome, "rules": g.rules,
             "antilink": g.antilink, "antiflood": g.antiflood} for g in rows]


@app.put("/api/groups/{chat_id}")
async def group_put(chat_id: int, body: dict, admin=Depends(require("groups")), s=Depends(get_session)):
    g = await s.get(GroupConfig, chat_id)
    if not g:
        g = GroupConfig(chat_id=chat_id); s.add(g)
    for field in ("title", "welcome", "goodbye", "rules"):
        if field in body:
            setattr(g, field, body[field])
    for field in ("antilink", "antiflood"):
        if field in body:
            setattr(g, field, bool(body[field]))
    await s.commit()
    return {"ok": True}


@app.get("/api/admins")
async def admins(admin=Depends(require("admins")), s=Depends(get_session)):
    rows = (await s.scalars(select(AdminUser))).all()
    return [{"id": a.id, "username": a.username, "role": a.role,
             "telegram_id": a.telegram_id, "is_active": a.is_active} for a in rows]


@app.post("/api/admins")
async def admin_create(body: dict, admin=Depends(require("admins")), s=Depends(get_session)):
    if body.get("role") not in ("owner", "admin", "manager", "viewer"):
        raise HTTPException(400, "Bad role")
    a = AdminUser(username=body["username"], password_hash=hash_password(body["password"]),
                  role=body["role"], telegram_id=body.get("telegram_id") or None)
    s.add(a)
    try:
        await s.commit()
    except Exception:
        await s.rollback(); raise HTTPException(400, "Username already exists")
    await svc.audit(s, admin.username, "admin_create", a.username)
    return {"id": a.id}


@app.patch("/api/admins/{aid}")
async def admin_patch(aid: int, body: dict, admin=Depends(require("admins")), s=Depends(get_session)):
    a = await s.get(AdminUser, aid)
    if not a:
        raise HTTPException(404, "Admin not found")
    if a.role == "owner" and admin.role != "owner":
        raise HTTPException(403, "Only owner can edit owner")
    if "role" in body:
        a.role = body["role"]
    if "is_active" in body:
        a.is_active = bool(body["is_active"])
    if "telegram_id" in body:
        a.telegram_id = body["telegram_id"] or None
    if body.get("password"):
        a.password_hash = hash_password(body["password"])
    await s.commit()
    return {"ok": True}


@app.get("/api/audit")
async def audit_list(request: Request, admin=Depends(require("audit")), s=Depends(get_session)):
    page, size = page_params(request)
    return await paginate(s, select(AuditLog), AuditLog, page, size, audit_dict)


@app.post("/api/owner/reset-stats")
async def owner_reset(admin=Depends(require("owner_only")), s=Depends(get_session)):
    # dangerous: owner-only; clears audit log only (never money/users)
    from sqlalchemy import delete
    await s.execute(delete(AuditLog))
    await s.commit()
    return {"ok": True}


EXPORTS = {"users": (User, user_dict), "claims": (Claim, claim_dict),
           "withdrawals": (Withdrawal, wd_dict), "qr": (QRTask, qr_dict),
           "audit": (AuditLog, audit_dict)}


@app.get("/api/export/{kind}.csv")
async def export_csv(kind: str, admin=Depends(require("export")), s=Depends(get_session)):
    if kind not in EXPORTS:
        raise HTTPException(404, "Unknown export")
    model, serialize = EXPORTS[kind]
    rows = (await s.scalars(select(model).order_by(model.id.desc()).limit(10000))).all()
    buf = io.StringIO()
    if rows:
        data = [serialize(r) for r in rows]
        writer = csv.DictWriter(buf, fieldnames=list(data[0].keys()))
        writer.writeheader(); writer.writerows(data)
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f"attachment; filename={kind}.csv"})


app.mount("/static", StaticFiles(directory=STATIC), name="static")
