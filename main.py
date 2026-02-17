import os
import json
import time
import sqlite3
from typing import Optional, Dict, Any

from dotenv import load_dotenv
from flask import Flask, request, abort

import stripe
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

# =========================
# CONFIG
# =========================
load_dotenv()

BOT_NAME = "Crypto Facinni IA"

TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "7978221347:AAGJ3GM1iDrF_-8N1EBHyaXGhEpw546_nSE").strip()
if not TG_BOT_TOKEN:
    raise RuntimeError("Defina TG_BOT_TOKEN")

# Grupo VIP (o bot precisa ser ADMIN do grupo para criar link de convite)
VIP_GROUP_ID = os.getenv("VIP_GROUP_ID", "-5120450650").strip()
if not VIP_GROUP_ID:
    raise RuntimeError("Defina VIP_GROUP_ID (ex: -1001234567890)")

# Stripe
STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", "").strip()
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", "").strip()
if not STRIPE_SECRET_KEY or not STRIPE_WEBHOOK_SECRET:
    raise RuntimeError("Defina STRIPE_SECRET_KEY e STRIPE_WEBHOOK_SECRET")

# Crie 2 Prices no Stripe (modo pagamento único ou assinatura – aqui: pagamento único)
PRICE_97_ID = os.getenv("PRICE_97_ID", "").strip()
PRICE_197_ID = os.getenv("PRICE_197_ID", "").strip()
if not PRICE_97_ID or not PRICE_197_ID:
    raise RuntimeError("Defina PRICE_97_ID e PRICE_197_ID (Stripe Price IDs)")

PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").strip()
if not PUBLIC_BASE_URL:
    raise RuntimeError("Defina PUBLIC_BASE_URL (URL pública do deploy)")

SUCCESS_URL = os.getenv("SUCCESS_URL", f"{PUBLIC_BASE_URL}/success").strip()
CANCEL_URL = os.getenv("CANCEL_URL", f"{PUBLIC_BASE_URL}/cancel").strip()

TG_ADMIN_CHAT_ID = os.getenv("TG_ADMIN_CHAT_ID", "").strip()  # opcional
DB_PATH = os.getenv("DB_PATH", "bot.db").strip()

HTTP_HOST = os.getenv("HTTP_HOST", "0.0.0.0").strip()
HTTP_PORT = int(os.getenv("PORT", os.getenv("HTTP_PORT", "8080")))

stripe.api_key = STRIPE_SECRET_KEY
app = Flask(__name__)

# =========================
# DB
# =========================
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with db() as conn:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS customers (
            tg_user_id INTEGER PRIMARY KEY,
            tg_username TEXT,
            email TEXT,
            plan TEXT,
            status TEXT,
            last_invite_link TEXT,
            updated_at INTEGER
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tg_user_id INTEGER,
            stripe_session_id TEXT UNIQUE,
            plan TEXT,
            status TEXT,
            created_at INTEGER
        )
        """)
        conn.commit()

def upsert_customer(tg_user_id: int, tg_username: str, email: Optional[str],
                    plan: str, status: str, invite_link: Optional[str] = None):
    now = int(time.time())
    with db() as conn:
        conn.execute("""
        INSERT INTO customers (tg_user_id, tg_username, email, plan, status, last_invite_link, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(tg_user_id) DO UPDATE SET
            tg_username=excluded.tg_username,
            email=COALESCE(excluded.email, customers.email),
            plan=excluded.plan,
            status=excluded.status,
            last_invite_link=COALESCE(excluded.last_invite_link, customers.last_invite_link),
            updated_at=excluded.updated_at
        """, (tg_user_id, tg_username, email, plan, status, invite_link, now))
        conn.commit()

def get_customer(tg_user_id: int):
    with db() as conn:
        cur = conn.execute("SELECT * FROM customers WHERE tg_user_id=?", (tg_user_id,))
        return cur.fetchone()

def add_session(tg_user_id: int, stripe_session_id: str, plan: str, status: str):
    now = int(time.time())
    with db() as conn:
        conn.execute("""
        INSERT INTO sessions (tg_user_id, stripe_session_id, plan, status, created_at)
        VALUES (?, ?, ?, ?, ?)
        """, (tg_user_id, stripe_session_id, plan, status, now))
        conn.commit()

def mark_session_paid(stripe_session_id: str):
    with db() as conn:
        conn.execute("UPDATE sessions SET status='paid' WHERE stripe_session_id=?", (stripe_session_id,))
        conn.commit()

# =========================
# Telegram UI
# =========================
def menu_home() -> InlineKeyboardMarkup:
    kb = [
        [InlineKeyboardButton("💎 Planos", callback_data="menu_plans")],
        [InlineKeyboardButton("🧾 Meu acesso", callback_data="menu_status")],
        [InlineKeyboardButton("📩 Suporte", callback_data="menu_support")],
    ]
    return InlineKeyboardMarkup(kb)

def menu_plans() -> InlineKeyboardMarkup:
    kb = [
        [InlineKeyboardButton("✅ PRO R$ 97", callback_data="buy_97")],
        [InlineKeyboardButton("🚀 PRO+ R$ 197", callback_data="buy_197")],
        [InlineKeyboardButton("⬅️ Voltar", callback_data="menu_home")],
    ]
    return InlineKeyboardMarkup(kb)

def plan_text() -> str:
    # Texto honesto e seguro: sem promessas/insider/manipulação
    return (
        f"💎 <b>{BOT_NAME} — Planos Pro</b>\n\n"
        "Você recebe:\n"
        "• Alertas automáticos de tokens/memecoins (Solana)\n"
        "• Leitura de volume, liquidez e momentum\n"
        "• Lista horária de maiores crescimentos\n"
        "• Conteúdo educativo (DYOR)\n\n"
        "⚠️ Alto risco. Não há garantias de lucro."
    )

# =========================
# Stripe checkout (pagamento único)
# =========================
def create_checkout_session(tg_user_id: int, tg_username: str, plan_code: str) -> str:
    if plan_code == "pro_97":
        price_id = PRICE_97_ID
        display = "PRO R$ 97"
    elif plan_code == "pro_197":
        price_id = PRICE_197_ID
        display = "PRO+ R$ 197"
    else:
        raise ValueError("Plano inválido")

    session = stripe.checkout.Session.create(
        mode="payment",
        line_items=[{"price": price_id, "quantity": 1}],
        success_url=SUCCESS_URL + "?session_id={CHECKOUT_SESSION_ID}",
        cancel_url=CANCEL_URL,
        metadata={
            "tg_user_id": str(tg_user_id),
            "tg_username": tg_username or "",
            "plan": plan_code,
            "plan_display": display,
        },
    )
    add_session(tg_user_id, session.id, plan_code, "created")
    return session.url

# =========================
# VIP Invite link (1 uso)
# =========================
async def create_one_time_invite(app_tg: Application) -> str:
    # expira em 24h, 1 uso
    expire_date = int(time.time()) + 24 * 3600
    link = await app_tg.bot.create_chat_invite_link(
        chat_id=int(VIP_GROUP_ID),
        member_limit=1,
        expire_date=expire_date
    )
    return link.invite_link

# =========================
# Telegram handlers
# =========================
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = (
        f"👋 Bem-vindo ao <b>{BOT_NAME}</b>\n\n"
        "Aqui você pode assinar o plano Pro para entrar no nosso grupo VIP.\n"
        "Após o pagamento, você recebe automaticamente um convite de 1 uso.\n\n"
        "⚠️ Conteúdo educativo. Cripto é alto risco e não há garantias."
    )
    await update.message.reply_text(msg, reply_markup=menu_home(), parse_mode="HTML")

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data
    user = q.from_user
    tg_user_id = user.id
    tg_username = user.username or user.full_name

    if data == "menu_home":
        await q.edit_message_text("Selecione uma opção:", reply_markup=menu_home())
        return

    if data == "menu_plans":
        await q.edit_message_text(plan_text(), reply_markup=menu_plans(), parse_mode="HTML")
        return

    if data == "menu_status":
        row = get_customer(tg_user_id)
        if not row:
            msg = "🧾 Você ainda não tem acesso ativo. Vá em <b>Planos</b> para comprar."
        else:
            msg = (
                "🧾 <b>Seu acesso</b>\n\n"
                f"Plano: <b>{row['plan']}</b>\n"
                f"Status: <b>{row['status']}</b>\n"
                f"Atualizado: {time.strftime('%d/%m %H:%M', time.localtime(row['updated_at']))}\n\n"
                "Se você pagou e não recebeu o convite, peça um novo em /invite"
            )
        await q.edit_message_text(msg, reply_markup=menu_home(), parse_mode="HTML")
        return

    if data == "menu_support":
        msg = (
            "📩 <b>Suporte</b>\n\n"
            "Responda aqui com sua dúvida.\n"
            "Se pagou agora, aguarde alguns segundos e use /invite para receber o link."
        )
        await q.edit_message_text(msg, reply_markup=menu_home(), parse_mode="HTML")
        return

    if data in ("buy_97", "buy_197"):
        plan_code = "pro_97" if data == "buy_97" else "pro_197"
        url = create_checkout_session(tg_user_id, tg_username, plan_code)
        msg = (
            "✅ Pedido criado.\n\n"
            "Clique em <b>Pagar agora</b>.\n"
            "Depois do pagamento confirmado, você receberá automaticamente o convite do grupo VIP.\n\n"
            "⚠️ Alto risco. Conteúdo educativo (DYOR)."
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("💳 Pagar agora", url=url)],
            [InlineKeyboardButton("⬅️ Voltar", callback_data="menu_plans")]
        ])
        await q.edit_message_text(msg, reply_markup=kb, parse_mode="HTML")
        return

async def cmd_invite(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    row = get_customer(user.id)
    if not row or row["status"] != "active":
        await update.message.reply_text(
            "Você ainda não tem acesso ativo. Clique em <b>Planos</b> para comprar.",
            parse_mode="HTML",
            reply_markup=menu_home()
        )
        return

    invite = await create_one_time_invite(context.application)
    upsert_customer(user.id, user.username or user.full_name, row["email"], row["plan"], "active", invite_link=invite)

    await update.message.reply_text(
        "✅ <b>Acesso liberado!</b>\n\n"
        "Aqui está seu convite (1 uso, expira em 24h):\n"
        f"{invite}\n\n"
        "Se der erro, peça outro com /invite.",
        parse_mode="HTML"
    )

# =========================
# Stripe Webhook
# =========================
@app.route("/stripe/webhook", methods=["POST"])
def stripe_webhook():
    payload = request.data
    sig_header = request.headers.get("Stripe-Signature", "")

    try:
        event = stripe.Webhook.construct_event(payload, sig_header, STRIPE_WEBHOOK_SECRET)
    except Exception:
        abort(400)

    if event["type"] == "checkout.session.completed":
        session = event["data"]["object"]
        meta = session.get("metadata", {}) or {}
        tg_user_id = int(meta.get("tg_user_id", "0") or 0)
        tg_username = meta.get("tg_username", "") or ""
        plan = meta.get("plan", "pro_97") or "pro_97"

        customer_details = session.get("customer_details") or {}
        email = customer_details.get("email")

        mark_session_paid(session["id"])
        upsert_customer(tg_user_id, tg_username, email, plan, "active")

        # enqueue simples
        with open("event_queue.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"tg_user_id": tg_user_id, "type": "paid", "plan": plan}, ensure_ascii=False) + "\n")

    return {"ok": True}

@app.route("/success", methods=["GET"])
def success_page():
    return "Pagamento confirmado. Volte ao Telegram e use /invite para receber o link do grupo VIP."

@app.route("/cancel", methods=["GET"])
def cancel_page():
    return "Pagamento cancelado. Volte ao Telegram para escolher um plano."

@app.route("/", methods=["GET"])
def health():
    return "ok"

# =========================
# Event queue worker (notifica e manda link)
# =========================
def drain_event_queue(tg_app: Application):
    path = "event_queue.jsonl"
    if not os.path.exists(path):
        return

    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
        os.remove(path)
    except Exception:
        return

    async def _send_all():
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except Exception:
                continue

            tg_user_id = evt.get("tg_user_id")
            plan = evt.get("plan", "pro_97")

            # cria link 1 uso e envia
            try:
                invite = await create_one_time_invite(tg_app)
                upsert_customer(int(tg_user_id), "", None, plan, "active", invite_link=invite)

                await tg_app.bot.send_message(
                    chat_id=int(tg_user_id),
                    text=(
                        "✅ <b>Pagamento confirmado!</b>\n\n"
                        "Seu acesso VIP foi liberado.\n"
                        "Convite (1 uso, expira em 24h):\n"
                        f"{invite}\n\n"
                        "Se precisar de outro, use /invite.\n\n"
                        "⚠️ Alto risco. Conteúdo educativo (DYOR)."
                    ),
                    parse_mode="HTML"
                )
            except Exception:
                # fallback: manda instrução
                try:
                    await tg_app.bot.send_message(
                        chat_id=int(tg_user_id),
                        text="Pagamento confirmado! Use /invite para receber o link do grupo VIP.",
                    )
                except Exception:
                    pass

            if TG_ADMIN_CHAT_ID:
                try:
                    await tg_app.bot.send_message(
                        chat_id=int(TG_ADMIN_CHAT_ID),
                        text=f"💰 Nova compra confirmada: user={tg_user_id} plano={plan}"
                    )
                except Exception:
                    pass

    tg_app.create_task(_send_all())

async def periodic_queue_job(context: ContextTypes.DEFAULT_TYPE):
    drain_event_queue(context.application)

# =========================
# Runner
# =========================
def run_flask():
    app.run(host=HTTP_HOST, port=HTTP_PORT)

def main():
    init_db()

    tg_app = Application.builder().token(TG_BOT_TOKEN).build()
    tg_app.add_handler(CommandHandler("start", cmd_start))
    tg_app.add_handler(CommandHandler("invite", cmd_invite))
    tg_app.add_handler(CallbackQueryHandler(on_callback))
    tg_app.job_queue.run_repeating(periodic_queue_job, interval=5, first=5)

    import threading
    threading.Thread(target=run_flask, daemon=True).start()

    print("[OK] Crypto Facinni IA rodando.")
    tg_app.run_polling()

if __name__ == "__main__":
    main()