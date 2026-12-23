DEFAULT_SETTINGS = {
    "min_withdraw_cents": "100", "max_withdraw_cents": "100000",
    "force_join_enabled": "1", "group_force_join_enabled": "0",
    "maintenance": "0", "maintenance_text": "Bot is under maintenance. Please try again shortly.",
    "welcome_text": "Welcome to QR Rewards!\nClaim QR tasks, submit proof, earn USD in your wallet.",
    "log_channel_id": "0",
    "qr_default_app": "", "qr_default_reward_cents": "50", "qr_default_expiry_minutes": "60",
    "qr_default_link": "", "qr_default_campaign": "", "qr_default_description": "",
    "support_text": "Send your issue here and our team will reply.",
    "how_to_claim": "1. Wait for a new task DM.\n2. Tap CLAIM first — only one user wins each QR.\n3. Open the payment link / scan the QR.\n4. Submit proof.\n5. After admin approval, reward is credited to your wallet.",
}

# key: (label, style)  style: primary=blue success=green danger=red
DEFAULT_BUTTONS = {
    "balance": ("💰 Balance", "primary"), "my_claims": ("🎯 My Claims", "primary"),
    "withdraw": ("💸 Withdraw", "success"), "history": ("🧾 History", ""),
    "support": ("🆘 Support", ""), "help": ("❓ Help", ""), "how_to_claim": ("📖 How to Claim", ""),
    "claim": ("⚡ CLAIM", "success"), "already_claimed": ("🔒 Already Claimed", "danger"),
    "open_link": ("🔗 Open Payment Link", "primary"), "submit_proof": ("📤 Submit Proof", "success"),
    "cancel": ("❌ Cancel", "danger"), "back": ("⬅️ Back", ""), "joined": ("✅ I Joined", "success"),
    "join_channel": ("📢 Join", "primary"), "upi": ("🇮🇳 UPI", "primary"),
    "binance": ("🟡 Binance ID", "primary"), "confirm": ("✅ Confirm", "success"),
    "admin_panel": ("🛠 Admin Panel", "primary"),
}

DEFAULT_TEMPLATES = {
    "welcome": "{welcome_text}\n\nBalance: <b>{balance}</b>",
    "force_join": "📢 <b>Join required</b>\nPlease join the channel(s) below, then tap <b>I Joined</b>.",
    "new_task": "🆕 <b>New task #{id}</b> · {app}\n💰 Your reward: <b>{reward}</b>\n⏳ Expires: {expires}\n\nClaim before opening the payment link. Only one user can claim this QR.",
    "claim_won": "🎉 <b>You claimed task #{id}</b> · {app}\nReward: <b>{reward}</b>\nOpen the link / scan the QR, complete it, then submit proof.",
    "already_claimed": "🔒 This QR was already claimed by {claimer}.",
    "expired": "⌛ This task has expired.",
    "proof_received": "📤 Proof received for task #{id}. Admin will review it soon.",
    "claim_approved": "✅ <b>Approved!</b> {reward} credited to your wallet.\nNew balance: <b>{balance}</b>",
    "claim_rejected": "❌ Your proof for task #{id} was rejected.{note}",
    "claim_hold": "⏸ Your claim for task #{id} is on hold.{note}",
    "withdraw_created": "💸 Withdrawal #{id} of <b>{amount}</b> via {method} is pending admin payout.",
    "withdraw_paid": "✅ Withdrawal #{id} of <b>{amount}</b> has been paid.",
    "withdraw_rejected": "❌ Withdrawal #{id} was rejected and <b>{amount}</b> was refunded to your wallet.",
    "balance": "💰 <b>Wallet</b>\nBalance: <b>{balance}</b>\nMin withdraw: {min_withdraw}",
    "maintenance": "{maintenance_text}",
    "banned": "🚫 Your account is restricted. Contact support.",
}

ROLE_PERMISSIONS = {
    "owner": {"*"},
    "admin": {"dashboard", "users", "qr", "claims", "withdrawals", "channels", "broadcast",
              "tickets", "settings", "buttons", "templates", "audit", "export", "groups"},
    "manager": {"dashboard", "users", "qr", "claims", "withdrawals", "tickets", "broadcast", "export"},
    "viewer": {"dashboard"},
}


def has_permission(role: str, permissions: dict | None, perm: str) -> bool:
    granted = ROLE_PERMISSIONS.get(role, set())
    if "*" in granted or perm in granted:
        return True
    return bool((permissions or {}).get(perm))
