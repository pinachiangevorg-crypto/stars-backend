import os
import hmac
import time
import json
import base64
import hashlib
import sqlite3
from urllib.parse import parse_qsl
import httpx
from fastapi import FastAPI, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID", "").strip()
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "").strip()

if not BOT_TOKEN:
    raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

API_URL = f"https://api.telegram.org/bot{BOT_TOKEN}"

PACKS = {
    "pack_100":  {"gold": 100,  "bonus": 0,    "stars": 75,   "title": "100 Голды • GURSTEND CASES"},
    "pack_500":  {"gold": 500,  "bonus": 50,   "stars": 350,  "title": "500 + 50 Голды • GURSTEND CASES"},
    "pack_1000": {"gold": 1000, "bonus": 150,  "stars": 650,  "title": "1 000 + 150 Голды • GURSTEND CASES"},
    "pack_3000": {"gold": 3000, "bonus": 500,  "stars": 1800, "title": "3 000 + 500 Голды • GURSTEND CASES"},
    "pack_5000": {"gold": 5000, "bonus": 1000, "stars": 2800, "title": "5 000 + 1 000 Голды • GURSTEND CASES"},
}

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

db = sqlite3.connect("stars_shop.db", check_same_thread=False)
db.execute("""
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    gold INTEGER NOT NULL DEFAULT 0
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS payments (
    charge_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    pack_id TEXT NOT NULL,
    gold INTEGER NOT NULL,
    stars INTEGER NOT NULL
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS withdrawals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    username TEXT,
    skin_name TEXT NOT NULL,
    skin_price INTEGER NOT NULL,
    pattern TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
""")
try:
    db.execute("ALTER TABLE withdrawals ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'")
except Exception:
    pass
db.commit()

_last_withdraw_ts = {}


def verify_telegram_init_data(init_data: str) -> dict | None:
    if not init_data:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = pairs.pop("hash", None)
        if not received_hash:
            return None
        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
        calculated_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated_hash, received_hash):
            return None
        user_raw = pairs.get("user")
        if user_raw:
            return json.loads(user_raw)
        return {}
    except Exception:
        return None


def add_gold(user_id: int, amount: int) -> int:
    db.execute("INSERT OR IGNORE INTO users (user_id, gold) VALUES (?, 0)", (user_id,))
    db.execute("UPDATE users SET gold = gold + ? WHERE user_id = ?", (amount, user_id))
    db.commit()
    row = db.execute("SELECT gold FROM users WHERE user_id = ?", (user_id,)).fetchone()
    return row[0] if row else 0


def get_user_donated_stars(user_id: int) -> int:
    row = db.execute("SELECT COALESCE(SUM(stars), 0) FROM payments WHERE user_id = ?", (user_id,)).fetchone()
    return row[0] if row else 0


def format_status_ru(status: str) -> str:
    if status == "completed":
        return "Выкуплено"
    if status == "rejected":
        return "Отклонено"
    return "На проверке • Ожидает выкупа"


@app.post("/api/create-invoice")
async def create_invoice(req: Request):
    data = await req.json()
    pack_id = data.get("pack_id")
    user_id = int(data.get("user_id") or 0)

    if pack_id not in PACKS or user_id <= 0:
        return {"ok": False, "error": "Некорректный пакет или user_id"}

    pack = PACKS[pack_id]
    total_gold = pack["gold"] + pack["bonus"]
    bonus_txt = f" (включая подарок +{pack['bonus']} G)" if pack["bonus"] > 0 else ""
    payload = json.dumps({"user_id": user_id, "pack_id": pack_id})

    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post(
            f"{API_URL}/createInvoiceLink",
            json={
                "title": pack["title"],
                "description": f"Пополнение: +{total_gold} Голды{bonus_txt}",
                "payload": payload,
                "provider_token": "",
                "currency": "XTR",
                "prices": [{"label": f"{total_gold} Голды", "amount": pack["stars"]}],
            },
        )
        res = r.json()

    if not res.get("ok"):
        return {"ok": False, "error": res.get("description", "Ошибка создания счёта")}

    return {"ok": True, "invoice_link": res["result"]}


@app.get("/api/balance/{user_id}")
async def get_balance(user_id: int):
    row = db.execute("SELECT gold FROM users WHERE user_id = ?", (user_id,)).fetchone()
    return {"ok": True, "gold": row[0] if row else 0}


@app.post("/api/withdraw")
async def create_withdrawal(req: Request):
    init_data = req.headers.get("X-Telegram-Init-Data", "").strip()
    tg_user = None
    if init_data:
        tg_user = verify_telegram_init_data(init_data)
        if tg_user is None:
            raise HTTPException(status_code=401, detail="Неверная подпись Telegram initData")

    data = await req.json()
    user_id = int(tg_user.get("id") or 0) if (tg_user and tg_user.get("id")) else int(data.get("user_id") or 0)
    tg_nick = ""
    if tg_user:
        tg_nick = tg_user.get("username") or tg_user.get("first_name") or ""
    username = str(tg_nick or data.get("username") or "без ника").strip()[:64]
    skin_name = str(data.get("skin_name") or "").strip()[:160]
    skin_price = int(data.get("skin_price") or 0)
    pattern = str(data.get("pattern") or "не указан").strip()[:64]
    avatar_b64 = str(data.get("avatar_data") or "").strip()
    if len(avatar_b64) > 350_000:
        avatar_b64 = ""

    if not skin_name or skin_price <= 0 or skin_price > 1_000_000:
        return {"ok": False, "error": "Не указан скин или некорректная цена"}

    now_ts = time.time()
    prev_ts = _last_withdraw_ts.get(user_id, 0)
    if user_id > 0 and (now_ts - prev_ts) < 10:
        return {"ok": False, "error": "Слишком часто, подожди 10 секунд"}
    _last_withdraw_ts[user_id] = now_ts

    cur = db.execute(
        "INSERT INTO withdrawals (user_id, username, skin_name, skin_price, pattern, status) VALUES (?, ?, ?, ?, ?, 'pending')",
        (user_id, username, skin_name, skin_price, pattern),
    )
    db.commit()
    req_id = cur.lastrowid

    donated_stars = get_user_donated_stars(user_id) if user_id > 0 else 0

    caption = (
        f"🎯 ЗАЯВКА НА ВЫВОД #{req_id}\n\n"
        f"👤 Игрок: {username} (ID: {user_id})\n"
        f"⭐ Всего задонатил: {donated_stars} Stars\n"
        f"🔫 Скин: {skin_name}\n"
        f"💰 Выставлен на рынке за: {skin_price} G\n"
        f"🎨 Паттерн: {pattern}\n"
        f"📌 Статус: На проверке"
    )

    reply_markup = {
        "inline_keyboard": [
            [
                {"text": "✅ Выкупил", "callback_data": f"wd_done:{req_id}"},
                {"text": "❌ Отклонить", "callback_data": f"wd_rej:{req_id}"},
            ]
        ]
    }

    if ADMIN_CHAT_ID:
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                if avatar_b64.startswith("data:image") and "," in avatar_b64:
                    img_bytes = base64.b64decode(avatar_b64.split(",", 1)[1])
                    await client.post(
                        f"{API_URL}/sendPhoto",
                        data={
                            "chat_id": ADMIN_CHAT_ID,
                            "caption": caption,
                            "reply_markup": json.dumps(reply_markup),
                        },
                        files={"photo": ("avatar.jpg", img_bytes, "image/jpeg")},
                    )
                else:
                    await client.post(
                        f"{API_URL}/sendMessage",
                        json={
                            "chat_id": ADMIN_CHAT_ID,
                            "text": caption,
                            "reply_markup": reply_markup,
                        },
                    )
        except Exception:
            pass

    return {"ok": True, "request_id": req_id, "status": format_status_ru("pending")}


@app.get("/api/withdraw/status")
async def get_withdraw_status(ids: str = ""):
    id_list = []
    for part in ids.split(","):
        part = part.strip()
        if part.isdigit():
            id_list.append(int(part))

    if not id_list:
        return {"ok": True, "items": {}}

    placeholders = ",".join("?" for _ in id_list)
    rows = db.execute(
        f"SELECT id, status FROM withdrawals WHERE id IN ({placeholders})",
        id_list,
    ).fetchall()

    result = {}
    for row_id, st in rows:
        result[str(row_id)] = {
            "status_code": st,
            "status_text": format_status_ru(st),
        }
    return {"ok": True, "items": result}


@app.post("/webhook/telegram")
async def telegram_webhook(req: Request):
    if WEBHOOK_SECRET:
        header_secret = req.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(header_secret, WEBHOOK_SECRET):
            raise HTTPException(status_code=403, detail="Forbidden")

    update = await req.json()

    if "callback_query" in update:
        cq = update["callback_query"]
        cq_id = cq.get("id")
        data_str = str(cq.get("data") or "")
        msg = cq.get("message") or {}
        chat_id = msg.get("chat", {}).get("id")
        message_id = msg.get("message_id")

        if data_str.startswith("wd_done:") or data_str.startswith("wd_rej:"):
            action, raw_id = data_str.split(":", 1)
            if raw_id.isdigit():
                req_id = int(raw_id)
                new_status = "completed" if action == "wd_done" else "rejected"
                row = db.execute(
                    "SELECT user_id, skin_name, skin_price FROM withdrawals WHERE id = ?",
                    (req_id,),
                ).fetchone()

                if row:
                    target_user_id, skin_name, skin_price = row
                    db.execute("UPDATE withdrawals SET status = ? WHERE id = ?", (new_status, req_id))
                    db.commit()

                    status_ru = format_status_ru(new_status)
                    old_text = msg.get("caption") or msg.get("text") or f"Заявка #{req_id}"
                    if "📌 Статус:" in old_text:
                        lines = [ln for ln in old_text.splitlines() if not ln.startswith("📌 Статус:")]
                        lines.append(f"📌 Статус: {status_ru}")
                        updated_text = "\n".join(lines)
                    else:
                        updated_text = f"{old_text}\n📌 Статус: {status_ru}"

                    async with httpx.AsyncClient(timeout=10) as client:
                        if chat_id and message_id:
                            if msg.get("caption") is not None:
                                await client.post(
                                    f"{API_URL}/editMessageCaption",
                                    json={
                                        "chat_id": chat_id,
                                        "message_id": message_id,
                                        "caption": updated_text,
                                        "reply_markup": {"inline_keyboard": []},
                                    },
                                )
                            else:
                                await client.post(
                                    f"{API_URL}/editMessageText",
                                    json={
                                        "chat_id": chat_id,
                                        "message_id": message_id,
                                        "text": updated_text,
                                        "reply_markup": {"inline_keyboard": []},
                                    },
                                )

                        await client.post(
                            f"{API_URL}/answerCallbackQuery",
                            json={
                                "callback_query_id": cq_id,
                                "text": f"Статус #{req_id}: {status_ru}",
                                "show_alert": False,
                            },
                        )

                        if target_user_id and int(target_user_id) > 0:
                            user_msg = (
                                f"✅ Твой скин по заявке #{req_id} ({skin_name} за {skin_price} G) выкуплен на рынке!"
                                if new_status == "completed"
                                else f"❌ Заявка #{req_id} ({skin_name} за {skin_price} G) отклонена."
                            )
                            await client.post(
                                f"{API_URL}/sendMessage",
                                json={"chat_id": int(target_user_id), "text": user_msg},
                            )
                    return {"ok": True}

        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(
                f"{API_URL}/answerCallbackQuery",
                json={"callback_query_id": cq_id, "text": "Готово"},
            )
        return {"ok": True}

    if "pre_checkout_query" in update:
        pcq = update["pre_checkout_query"]
        query_id = pcq["id"]
        ok = False
        error_msg = "Пакет не найден"

        try:
            meta = json.loads(pcq.get("invoice_payload", "{}"))
            pack = PACKS.get(meta.get("pack_id"))
            if pack and pcq.get("currency") == "XTR" and int(pcq.get("total_amount", 0)) == pack["stars"]:
                ok = True
        except Exception:
            error_msg = "Ошибка проверки заказа"

        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(
                f"{API_URL}/answerPreCheckoutQuery",
                json={"pre_checkout_query_id": query_id, "ok": ok, "error_message": error_msg},
            )
        return {"ok": True}

    msg = update.get("message") or {}
    sp = msg.get("successful_payment")
    if sp:
        charge_id = sp.get("telegram_payment_charge_id")
        try:
            meta = json.loads(sp.get("invoice_payload", "{}"))
            user_id = int(meta.get("user_id") or msg.get("from", {}).get("id") or 0)
            pack = PACKS.get(meta.get("pack_id"))

            if charge_id and user_id > 0 and pack:
                exists = db.execute("SELECT 1 FROM payments WHERE charge_id = ?", (charge_id,)).fetchone()
                if not exists:
                    total_gold = pack["gold"] + pack["bonus"]
                    db.execute(
                        "INSERT INTO payments (charge_id, user_id, pack_id, gold, stars) VALUES (?, ?, ?, ?, ?)",
                        (charge_id, user_id, meta["pack_id"], total_gold, pack["stars"]),
                    )
                    new_gold = add_gold(user_id, total_gold)
                    bonus_line = f" (включая подарок +{pack['bonus']} G!)" if pack["bonus"] > 0 else ""
                    async with httpx.AsyncClient(timeout=10) as client:
                        await client.post(
                            f"{API_URL}/sendMessage",
                            json={
                                "chat_id": msg.get("chat", {}).get("id", user_id),
                                "text": f"✅ Оплата прошла! Начислено +{total_gold} Голды{bonus_line}. Баланс донатной голды: {new_gold} G.",
                            },
                        )
        except Exception:
            pass

    return {"ok": True}
    
