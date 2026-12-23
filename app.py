import io, os, json, html, base64, random, asyncio, logging, time
import httpx
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse
from PIL import Image, ImageDraw, ImageFont

TOKEN, SECRET = os.environ["BOT_TOKEN"], os.environ["WEBHOOK_SECRET"]
KEY = os.environ["GEMINI_API_KEY"]
ADMIN = int(os.getenv("ADMIN_ID", "0"))
R_URL = os.getenv("KV_REST_API_URL") or os.environ["UPSTASH_REDIS_REST_URL"]
R_TOKEN = os.getenv("KV_REST_API_TOKEN") or os.environ["UPSTASH_REDIS_REST_TOKEN"]
SELL = os.getenv("SELL") == "1"  # turn on only with hosting that allows sales
NAME = "Nova AI 🤖✨"
FAST = os.getenv("FAST_MODEL", "gemini-3.1-flash-lite")
SMART = os.getenv("SMART_MODEL", "gemini-3.8-flash")
# key: label, model, cost, premium only, memory, extra instruction
MODELS = {"fast": ("⚡ Fast", FAST, 10, False, 8, ""),
          "smart": ("🧠 Smart", SMART, 30, False, 8, ""),
          "turbo": ("🚀 Turbo", FAST, 8, True, 8, "Answer in at most 60 words."),
          "deep": ("💎 Deep", SMART, 50, True, 20, "Think carefully and give a thorough, well organised answer.")}
STYLES = {"helper": ("🤖 Assistant", False, ""), "teacher": ("🎓 Teacher", False, "Teach step by step."),
          "business": ("💼 Business Coach", True, "Give practical business advice."),
          "writer": ("✍️ Writer", True, "Be a skilled creative writer and editor."),
          "coder": ("👨‍💻 Coder", True, "Be a careful programming expert.")}
PACKS = {"s": (50, 1000), "m": (100, 2500), "l": (250, 7000)}  # Stars, credits
DAILY, GROUP = 100, "https://t.me/ReceiptGenOfficial"
LINE = "━━━━━━━━━━━━"
IMAGE_MODEL = os.getenv("IMAGE_MODEL", "gemini-nano-banana-2.1")
IMAGE_LIMIT = int(os.getenv("IMAGE_DAILY_LIMIT", "20"))  # all users together: protects your bill
START, VOICE, PHOTO, IMAGE = 1000, 20, 30, 200
FX = ["5046509860389126442", "5104841245755180586", "5159385139981059251", "5107584321108051014"]
KEYS = [["💬 New Chat", "🧠 Models"], ["🎨 Create Image", "👤 Profile"], ["⚡ Get Credits", "🎁 Invite"], ["🎭 Styles", "🎁 Daily Bonus"], ["💎 Premium", "📢 Group"], ["❓ Help"]]

app = FastAPI()
http = httpx.AsyncClient(timeout=55)

async def redis(*cmd):
    r = await http.post(R_URL, json=[str(c) for c in cmd], headers={"Authorization": f"Bearer {R_TOKEN}"})
    r.raise_for_status()
    return r.json()["result"]

async def tg(method, data, files=None):
    kw = {"data": data, "files": files} if files else {"json": data}
    r = (await http.post(f"https://api.telegram.org/bot{TOKEN}/{method}", **kw)).json()
    if not r.get("ok"):
        logging.warning("%s: %s", method, r.get("description"))
    return r

async def say(chat, text, rows=None, keys=None, plain=False):
    for i in range(0, len(text), 4000):
        d = {"chat_id": chat, "text": text[i:i + 4000], "message_effect_id": random.choice(FX)}
        if not plain:
            d["parse_mode"] = "HTML"
        if rows:
            d["reply_markup"] = {"inline_keyboard": rows}
        if keys:
            d["reply_markup"] = {"keyboard": keys, "resize_keyboard": True}
        if not (await tg("sendMessage", d))["ok"]:
            del d["message_effect_id"]
            await tg("sendMessage", d)

def btn(text, data):
    return {"text": text, "callback_data": data}

async def gemini(model, contents, config=None, extra=""):
    body = {"contents": contents, "systemInstruction": {"parts": [{"text":
            "You are Nova AI, a helpful, friendly assistant. Reply in the user's language. "
            "Use plain text without Markdown, with a few fitting emojis. " + extra}]}}
    if config:
        body = {"contents": contents, "generationConfig": config}
    r = await http.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                        json=body, headers={"x-goog-api-key": KEY})
    if r.status_code != 200:
        raise RuntimeError(f"{r.status_code}: {r.text[:300]}")
    return r.json()["candidates"][0]["content"]["parts"]

async def file_part(file_id, mime):
    info = (await tg("getFile", {"file_id": file_id}))["result"]
    raw = (await http.get(f"https://api.telegram.org/file/bot{TOKEN}/{info['file_path']}")).content
    return {"inlineData": {"mimeType": mime, "data": base64.b64encode(raw).decode()}}

async def spend(uid, cost):
    if await redis("DECRBY", f"ai:cr:{uid}", cost) >= 0:
        return True
    await redis("INCRBY", f"ai:cr:{uid}", cost)
    await say(uid, "⚡ <b>Not enough credits.</b>\nInvite friends to earn more.", [[btn("⚡ Get Credits", "shop")]])
    return False

async def fail(uid, cost, error):
    logging.error("AI error: %s", error)
    await redis("INCRBY", f"ai:cr:{uid}", cost)
    busy = str(error).startswith("429")
    await say(uid, "⏳ This feature has reached its limit. Please try later. No credits were taken." if busy
                   else "😔 That didn't work. No credits were taken.")
    if uid == ADMIN:
        await say(uid, f"Admin detail: {error}"[:900], plain=True)

async def is_pro(uid):
    return uid == ADMIN or await redis("EXISTS", f"ai:pro:{uid}")

async def current(uid):
    key = await redis("GET", f"ai:model:{uid}") or "fast"
    style = await redis("GET", f"ai:style:{uid}") or "helper"
    pro = await is_pro(uid)
    if key not in MODELS or (MODELS[key][3] and not pro):
        key = "fast"
    if style not in STYLES or (STYLES[style][1] and not pro):
        style = "helper"
    return MODELS[key], STYLES[style]

async def chat_ai(uid, parts, extra_cost, label):
    (name, model, cost, _, memory, hint), style = await current(uid)
    cost = max(cost, extra_cost)
    if not await spend(uid, cost):
        return
    await tg("sendChatAction", {"chat_id": uid, "action": "typing"})
    history = json.loads(await redis("GET", f"ai:hist:{uid}") or "[]")
    try:
        out = await gemini(model, history[-memory:] + [{"role": "user", "parts": parts}], extra=f"{style[2]} {hint}")
        answer = "".join(p.get("text", "") for p in out if not p.get("thought")) or "🤔"
    except Exception as e:
        return await fail(uid, cost, e)
    answer = answer.replace("**", "")
    history += [{"role": "user", "parts": [{"text": label[:1000]}]}, {"role": "model", "parts": [{"text": answer[:2000]}]}]
    await redis("SET", f"ai:hist:{uid}", json.dumps(history[-20:]), "EX", 86400)
    await redis("INCR", "ai:messages")
    left = await redis("GET", f"ai:cr:{uid}")
    await say(uid, f"{style[0]}  •  {name}\n{LINE}\n{answer}\n{LINE}\n⚡ -{cost}  •  {left} credits left", plain=True)

async def image(uid, prompt):
    day = f"ai:img:{int(time.time()) // 86400}"
    if uid != ADMIN and int(await redis("GET", day) or 0) >= IMAGE_LIMIT:
        return await say(uid, "🎨 Today's image limit is reached. Try again tomorrow.")
    if not await spend(uid, IMAGE):
        return
    await say(uid, "🎨 Painting your idea… 💫")
    try:
        out = await gemini(IMAGE_MODEL, [{"role": "user", "parts": [{"text": prompt[:1500]}]}],
                           {"responseModalities": ["TEXT", "IMAGE"]})
        data = base64.b64decode(next(p["inlineData"]["data"] for p in out if "inlineData" in p))
    except Exception as e:
        return await fail(uid, IMAGE, e)
    await redis("INCR", day)
    await redis("EXPIRE", day, 200000)
    await tg("sendPhoto", {"chat_id": uid, "caption": "🥳 Your image is ready 📸",
             "message_effect_id": random.choice(FX)}, {"photo": ("image.png", data)})

def logo():
    img = Image.new("RGB", (640, 640), (49, 16, 110))
    d = ImageDraw.Draw(img)
    d.ellipse((90, 90, 550, 550), outline=(236, 72, 153), width=18)
    d.text((320, 320), "AI", font=ImageFont.load_default(230), fill="white", anchor="mm")
    out = io.BytesIO()
    img.save(out, "JPEG", quality=95)
    return out.getvalue()

async def setup():
    await tg("setMyName", {"name": NAME})
    await tg("setMyShortDescription", {"short_description": "Smart AI chat, voice, photos and images ✨"})
    await tg("setMyDescription", {"description": "🤖 Nova AI\n\n💬 Ask anything\n🎙 Send voice notes\n📸 Ask about photos\n🎨 Create images\n\n🎁 1000 free credits"})
    await tg("setMyCommands", {"commands": [{"command": c, "description": d} for c, d in
             (("start", "Menu"), ("terms", "Privacy and terms"), ("paysupport", "Payment help"))]})
    r = await tg("setMyProfilePhoto", {"photo": json.dumps({"type": "static", "photo": "attach://p"})},
                 {"p": ("logo.jpg", logo(), "image/jpeg")})
    await say(ADMIN, "✅ Branding updated 🎉" if r["ok"] else f"Photo not set: {html.escape(r.get('description', ''))}")

async def panel():
    await say(ADMIN, f"🛠 <b>ADMIN PANEL</b>\n\n👥 Users: {await redis('SCARD', 'ai:users')}\n💬 Replies: {await redis('GET', 'ai:messages') or 0}\n\n"
              "<code>/add ID 500</code> · <code>/ban ID</code> · <code>/unban ID</code>\n<code>/addall 500</code> · <code>/group LINK</code>\nReply with /broadcast",
              [[btn("➕ 100 to all", "all:100"), btn("➕ 500 to all", "all:500")], [btn("👥 Pick a user", "users:0")]])

async def users(page):
    ids = await redis("ZREVRANGE", "ai:seen", page * 8, page * 8 + 7)
    if not ids:
        return await say(ADMIN, "No more users.")
    names = await redis("HMGET", "ai:names", *ids)
    rows = [[btn(f"{n or '?'} · {i}", f"u:{i}")] for i, n in zip(ids, names)]
    await say(ADMIN, "👥 Pick a user", rows + [[btn("Next ▶️", f"users:{page + 1}")]])

async def on_button(c):
    uid, data = c["from"]["id"], c["data"]
    kind, _, value = data.partition(":")
    if kind == "model" and value in MODELS and MODELS[value][3] and not await is_pro(uid):
        return await shop(uid)
    if kind == "style" and value in STYLES:
        if STYLES[value][1] and not await is_pro(uid):
            return await shop(uid)
        await redis("SET", f"ai:style:{uid}", value)
        return await say(uid, f"✅ {STYLES[value][0]} style selected 🪅")
    if kind == "pro" and uid == ADMIN:
        await redis("SET", f"ai:pro:{value}", 1, "EX", 2592000)
        await say(int(value), "💎 You now have <b>30 days of Premium</b>! 🥳")
        return await say(uid, "✅ Premium given")
    if kind == "model" and value in MODELS:
        await redis("SET", f"ai:model:{uid}", value)
        return await say(uid, f"✅ {MODELS[value][0]} selected")
    if kind == "shop":
        return await shop(uid)
    if uid != ADMIN:
        return
    if kind == "users":
        await users(int(value))
    elif kind == "u":
        await say(uid, f"👤 <code>{value}</code>\n⚡ {await redis('GET', f'ai:cr:{value}') or 0} credits",
                  [[btn(f"➕ {n}", f"give:{value}:{n}") for n in (100, 500, 1000)], [btn("💎 30 days Premium", f"pro:{value}"), btn("🚫 Ban", f"ban:{value}")]])
    elif kind == "give":
        target, n = value.split(":")
        await redis("INCRBY", f"ai:cr:{target}", int(n))
        await say(int(target), f"🎁 You received <b>{n} credits</b>! 🎉")
        await say(uid, "✅ Added")
    elif kind == "ban":
        await redis("SADD", "ai:banned", value)
        await say(uid, "🚫 Banned")
    elif kind == "all":
        await say(uid, f"Add {value} credits to every user?", [[btn("✅ Confirm", f"doall:{value}")]])
    elif kind == "doall":
        n = await redis("EVAL", "local u=redis.call('SMEMBERS',KEYS[1]) for _,i in ipairs(u) do "
                        "redis.call('INCRBY','ai:cr:'..i,ARGV[1]) end return #u", 1, "ai:users", int(value))
        await say(uid, f"✅ Added {value} credits to {n} users 🪅")
    elif kind == "bc":
        msg_id, cursor = value.split(":")
        cursor, ids = await redis("SSCAN", "ai:users", cursor, "COUNT", 100)
        for i in ids:
            await tg("copyMessage", {"chat_id": i, "from_chat_id": ADMIN, "message_id": int(msg_id)})
            await asyncio.sleep(0.05)
        done = str(cursor) == "0"
        await say(uid, "✅ Finished" if done else "Batch sent",
                  None if done else [[btn("▶️ Next batch", f"bc:{msg_id}:{cursor}")]])

async def shop(uid):
    text = f"💎 <b>CREDIT STORE</b>\n{LINE}\nEvery pack includes <b>30 days of Premium</b>\n"
    rows = []
    for k, (stars, credits) in PACKS.items():
        text += f"\n⚡ {credits:,} credits  •  {stars} ⭐"
        if SELL:
            r = await tg("createInvoiceLink", {"title": f"{credits} credits", "description": "AI credits and 30 days Premium",
                         "payload": k, "currency": "XTR", "prices": [{"label": "Credits", "amount": stars}]})
            rows.append([{"text": f"Buy {credits:,} · {stars} ⭐", "url": r["result"]}])
    if not SELL:
        text += f"\n\n🔜 Buying opens soon. Claim your free {DAILY} daily credits!"
    await say(uid, text, rows or None)

async def on_message(m):
    uid, u = m["chat"]["id"], m["from"]
    text = (m.get("text") or "").strip()
    if await redis("SISMEMBER", "ai:banned", uid):
        return
    new = await redis("SADD", "ai:users", uid)
    await redis("ZADD", "ai:seen", m["date"], uid)
    await redis("HSET", "ai:names", uid, "@" + u["username"] if u.get("username") else u.get("first_name", "?"))
    if await redis("SET", f"ai:welcome:{uid}", 1, "NX"):
        await redis("INCRBY", f"ai:cr:{uid}", START)
    parts = text.split()
    cmd = parts[0] if parts else ""
    if new and cmd == "/start" and len(parts) > 1 and parts[1].isdigit() and int(parts[1]) != uid:
        ref = parts[1]
        if await redis("SISMEMBER", "ai:users", ref) and await redis("INCR", f"ai:refs:{ref}") <= 20:
            await redis("INCRBY", f"ai:cr:{ref}", 200)
            await say(int(ref), "🎁 A friend joined. <b>+200 credits</b> 🥳")
    if uid == ADMIN:
        if cmd == "/group" and len(parts) == 2 and parts[1].startswith("https://t.me/"):
            await redis("SET", "ai:group", parts[1])
            return await say(uid, "✅ Group updated")
        if cmd == "/admin":
            return await panel()
        if cmd == "/setup":
            return await setup()
        if cmd == "/add" and len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            return await on_button({"from": u, "data": f"give:{parts[1]}:{parts[2]}"})
        if cmd == "/addall" and len(parts) == 2 and parts[1].isdigit():
            return await on_button({"from": u, "data": f"all:{parts[1]}"})
        if cmd in ("/ban", "/unban") and len(parts) == 2:
            await redis("SADD" if cmd == "/ban" else "SREM", "ai:banned", parts[1])
            return await say(uid, "✅ Done")
        if cmd == "/broadcast" and m.get("reply_to_message"):
            return await say(uid, "Send to everyone?", [[btn("✅ Send", f"bc:{m['reply_to_message']['message_id']}:0")]])
    state = f"ai:state:{uid}"
    if voice := m.get("voice"):
        if voice.get("duration", 0) > 60:
            return await say(uid, "🎙 Please keep voice notes under 1 minute.")
        return await chat_ai(uid, [await file_part(voice["file_id"], "audio/ogg"), {"text": "Answer this voice note."}], VOICE, "(voice note)")
    if photo := m.get("photo"):
        q = m.get("caption") or "Describe this photo."
        return await chat_ai(uid, [await file_part(photo[-1]["file_id"], "image/jpeg"), {"text": q}], PHOTO, "(photo) " + q)
    if cmd == "/start" or not text:
        await redis("DEL", state)
        return await say(uid, f"🤖💫 <b>Welcome to Nova AI</b>\n\n💬 Ask anything\n🎙 Send a voice note\n📸 Send a photo with a question\n🎨 Create images\n\n⚡ You start with {START} credits 🎉", keys=KEYS)
    if text == "💬 New Chat":
        await redis("DEL", f"ai:hist:{uid}", state)
        await say(uid, "✨ Fresh chat started. Ask me anything!")
    elif text == "🧠 Models":
        await say(uid, "🧠 <b>Choose a model</b>\n💎 = Premium",
                  [[btn(f"{v[0]} · {v[2]} credits" + (" 💎" if v[3] else ""), f"model:{k}")] for k, v in MODELS.items()])
    elif text == "🎭 Styles":
        await say(uid, "🎭 <b>Choose a chat style</b>",
                  [[btn(v[0] + (" 💎" if v[1] else ""), f"style:{k}")] for k, v in STYLES.items()])
    elif text == "🎁 Daily Bonus":
        if await redis("SET", f"ai:daily:{uid}:{int(time.time()) // 86400}", 1, "NX", "EX", 172800):
            await redis("INCRBY", f"ai:cr:{uid}", DAILY)
            await say(uid, f"🎉 <b>+{DAILY} credits!</b> Come back tomorrow 🥳")
        else:
            await say(uid, "⏳ Already claimed today. Come back tomorrow.")
    elif text == "💎 Premium":
        state_text = "✅ Active" if await is_pro(uid) else "Not active"
        await say(uid, f"💎 <b>PREMIUM</b>: {state_text}\n{LINE}\n🚀 Turbo and 💎 Deep models\n🎭 Business, Writer and Coder styles\n🧠 Longer memory on Deep",
                  [[btn("⚡ Credit Store", "shop")]])
    elif text == "📢 Group":
        await say(uid, "📢 News and new features", [[{"text": "✨ Join", "url": await redis("GET", "ai:group") or GROUP}]])
    elif text == "🎨 Create Image":
        await redis("SET", state, "image", "EX", 600)
        await say(uid, f"🎨 Describe your picture. Cost: {IMAGE} credits.")
    elif text == "👤 Profile":
        await say(uid, f"👤 <b>Profile</b>\n⚡ Credits: {await redis('GET', f'ai:cr:{uid}') or 0}\n🎁 Invites: {await redis('GET', f'ai:refs:{uid}') or 0}")
    elif text == "⚡ Get Credits":
        await shop(uid)
    elif text == "🎁 Invite":
        me = (await tg("getMe", {}))["result"]["username"]
        await say(uid, f"🎁 Earn 200 credits per new friend:\nhttps://t.me/{me}?start={uid}")
    elif text in ("❓ Help", "/terms"):
        await say(uid, f"💬 Text from 8 · 🎙 Voice {VOICE} · 📸 Photo {PHOTO} · 🎨 Image {IMAGE} credits.\n\nYour messages go to Google's AI, which may use them to improve its products. Don't send private information. AI can be wrong.")
    elif text == "/paysupport":
        await say(uid, f"Payment help: {os.getenv('SUPPORT_CONTACT', 'the bot owner')}")
    elif await redis("GET", state) == "image":
        await redis("DEL", state)
        await image(uid, text)
    else:
        await chat_ai(uid, [{"text": text[:4000]}], 0, text)

PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Nova AI</title><style>
body{margin:0;min-height:100vh;display:grid;place-items:center;text-align:center;color:#fff;font-family:system-ui;
background:linear-gradient(135deg,#12062e,#31106e,#9d1f7a,#12062e);background-size:300% 300%;animation:g 12s ease infinite}
@keyframes g{50%{background-position:100% 100%}}main{padding:24px;margin:16px;border-radius:28px;background:#ffffff14}
h1{font-size:48px;margin:8px}a{display:inline-block;margin-top:16px;padding:14px 32px;border-radius:40px;background:#fff;color:#31106e;font-weight:700;text-decoration:none}
</style><main><h1>🤖✨ Nova AI</h1><p>💬 Chat · 🎙 Voice · 📸 Photos · 🎨 Images</p><p>1,000 free credits to start</p>
<a href="https://t.me/BOTNAME">Open in Telegram</a></main>"""

@app.get("/", response_class=HTMLResponse)
async def home():
    me = await tg("getMe", {})
    return PAGE.replace("BOTNAME", me["result"]["username"])

@app.post("/webhook")
async def webhook(req: Request):
    if req.headers.get("x-telegram-bot-api-secret-token") != SECRET:
        raise HTTPException(403)
    u = await req.json()
    if q := u.get("pre_checkout_query"):
        await tg("answerPreCheckoutQuery", {"pre_checkout_query_id": q["id"], "ok": True})
        return {}
    m = u.get("message")
    if m and (p := m.get("successful_payment")):
        if await redis("SET", f"ai:pay:{p['telegram_payment_charge_id']}", 1, "NX"):
            await redis("INCRBY", f"ai:cr:{m['from']['id']}", PACKS[p["invoice_payload"]][1])
            await redis("SET", f"ai:pro:{m['from']['id']}", 1, "EX", 2592000)
        await say(m["chat"]["id"], "✅ Credits added 🎉")
        return {}
    if not await redis("SET", f"ai:upd:{u['update_id']}", 1, "NX", "EX", 86400):
        return {}
    try:
        if c := u.get("callback_query"):
            await tg("answerCallbackQuery", {"callback_query_id": c["id"]})
            await on_button(c)
        elif m and m["chat"]["type"] == "private":
            await on_message(m)
    except Exception:
        logging.exception("update failed")
    return {}
