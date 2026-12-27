import io, os, json, html, base64, asyncio, logging, time, re, uuid
import httpx
from fastapi import BackgroundTasks, FastAPI, Request, HTTPException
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
# key: label, model, cost, premium only, memory, extra instruction
MODELS = {
    "fast": ("⚡ Fast", FAST, 10, False, 8, ""),
    "coder": ("👨‍💻 Coder", FAST, 10, False, 8,
              "Write practical code and shell commands in fenced code blocks, with the language specified where useful. "
              "Explain briefly. Do not claim you have run commands or accessed files."),
}
STYLES = {"helper": ("🤖 Assistant", False, ""), "teacher": ("🎓 Teacher", False, "Teach step by step."),
          "business": ("💼 Business Coach", True, "Give practical business advice."),
          "writer": ("✍️ Writer", True, "Be a skilled creative writer and editor."),
          "coder": ("👨‍💻 Coder", True, "Be a careful programming expert.")}
PACKS = {"s": (50, 1000), "m": (100, 2500), "l": (250, 7000)}  # Stars, credits
DAILY, GROUP = 1000, "https://t.me/ReceiptGenOfficial"
LINE = "━━━━━━━━━━━━"
IMAGE_MODEL = os.getenv("IMAGE_MODEL", "gemini-nano-banana-2.1")
IMAGE_LIMIT = int(os.getenv("IMAGE_DAILY_LIMIT", "20"))  # all users together: protects your bill
START, VOICE, PHOTO, IMAGE = 1000, 20, 30, 200
DAILY_BUTTON = "🎁 Claim Daily Credits"
KEYS = [
    [DAILY_BUTTON, "👤 Profile"],
    ["💬 New Chat", "🧠 Models"],
    ["🎨 Create Image", "🎭 Styles"],
    ["⚡ Get Credits", "💎 Premium"],
    ["🎁 Invite", "📢 Group", "❓ Help"],
]
AI_TIMEOUT = 32
CLAIM_DAILY = """
if redis.call('EXISTS', KEYS[1]) == 1 then return 0 end
redis.call('INCRBY', KEYS[2], ARGV[1])
redis.call('SET', KEYS[1], 1, 'EX', 172800)
return 1
"""
REGISTER_USER = """
if redis.call('SISMEMBER', KEYS[1], ARGV[1]) == 1 then return -1 end
if redis.call('EXISTS', KEYS[5]) == 0 then
    redis.call('INCRBY', KEYS[6], ARGV[4])
    redis.call('SET', KEYS[5], 1)
end
local new = redis.call('SADD', KEYS[2], ARGV[1])
redis.call('ZADD', KEYS[3], ARGV[2], ARGV[1])
redis.call('HSET', KEYS[4], ARGV[1], ARGV[3])
return new
"""
SPEND = """
local balance = tonumber(redis.call('GET', KEYS[1]) or '0')
if balance < tonumber(ARGV[1]) then return 0 end
redis.call('DECRBY', KEYS[1], ARGV[1])
return 1
"""

RESERVE_IMAGE = """
local count = tonumber(redis.call('GET', KEYS[2]) or '0')
if ARGV[3] == '0' and count >= tonumber(ARGV[2]) then return -1 end
local balance = tonumber(redis.call('GET', KEYS[1]) or '0')
if balance < tonumber(ARGV[1]) then return 0 end
redis.call('DECRBY', KEYS[1], ARGV[1])
redis.call('INCR', KEYS[2])
redis.call('EXPIRE', KEYS[2], 200000)
return 1
"""
REFUND_IMAGE = """
redis.call('INCRBY', KEYS[1], ARGV[1])
if tonumber(redis.call('GET', KEYS[2]) or '0') > 0 then
    redis.call('DECR', KEYS[2])
end
return 1
"""

app = FastAPI()
http = httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=4.0))
for logger_name in ("httpx", "httpcore"):
    logging.getLogger(logger_name).setLevel(logging.WARNING)


class ProviderError(RuntimeError):
    def __init__(self, provider, status):
        self.status = status
        super().__init__(f"{provider} status {status}")


async def redis(*cmd):
    r = await http.post(R_URL, json=[str(c) for c in cmd], headers={"Authorization": f"Bearer {R_TOKEN}"})
    r.raise_for_status()
    result = r.json()
    if "error" in result:
        raise RuntimeError("Redis command failed")
    return result["result"]

async def tg(method, data, files=None):
    kw = {"data": data, "files": files} if files else {"json": data}
    response = await http.post(f"https://api.telegram.org/bot{TOKEN}/{method}", **kw)
    result = response.json()
    if not result.get("ok"):
        logging.warning("Telegram %s failed (code %s)", method, result.get("error_code", response.status_code))
    return result


async def deliver(method, data, files=None):
    result = await tg(method, data, files)
    wait = result.get("parameters", {}).get("retry_after", 0)
    if result.get("error_code") == 429 and isinstance(wait, int) and 0 < wait <= 3:
        await asyncio.sleep(wait)
        result = await tg(method, data, files)
    if not result.get("ok"):
        if method == "editMessageText" and "message is not modified" in result.get("description", "").lower():
            return
        raise ProviderError("Telegram", result.get("error_code", 502))


def split_text(text, limit=4000):
    size = start = 0
    for end, char in enumerate(text):
        width = 2 if ord(char) > 0xFFFF else 1
        if size + width > limit:
            yield text[start:end]
            start, size = end, 0
        size += width
    if text:
        yield text[start:]


async def say(chat, text, rows=None, keys=None, plain=False):
    chunks = list(split_text(text)) if plain else [text]
    for index, chunk in enumerate(chunks):
        d = {"chat_id": chat, "text": chunk}
        if not plain:
            d["parse_mode"] = "HTML"
        if index == len(chunks) - 1:
            if rows:
                d["reply_markup"] = {"inline_keyboard": rows}
            if keys:
                d["reply_markup"] = {"keyboard": keys, "resize_keyboard": True}
        await deliver("sendMessage", d)

def btn(text, data):
    return {"text": text, "callback_data": data}

def ai_body(contents, extra="", code_mode=False):
    instruction = ("You are Nova AI, a helpful, friendly assistant. Reply in the user's language. "
                   + ("Use fenced code blocks for code and commands. " if code_mode
                      else "Use plain text without Markdown, with a few fitting emojis. ")
                   + extra)
    return {"contents": contents, "systemInstruction": {"parts": [{"text": instruction}]}}


async def gemini(model, contents, config=None, extra=""):
    body = ai_body(contents, extra)
    if config:
        body = {"contents": contents, "generationConfig": config}
    async with asyncio.timeout(AI_TIMEOUT):
        r = await http.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                            json=body, headers={"x-goog-api-key": KEY}, timeout=httpx.Timeout(28.0, connect=4.0))
        if r.status_code != 200:
            raise ProviderError("Gemini", r.status_code)
        candidates = r.json().get("candidates") or []
        if not candidates:
            raise ProviderError("Gemini returned no answer", 422)
        parts = candidates[0].get("content", {}).get("parts") or []
        if not parts:
            raise ProviderError("Gemini returned no answer", 422)
        return parts


async def gemini_stream(model, contents, extra="", code_mode=False):
    """Yield text from Gemini server-sent events without logging provider payloads."""
    body = ai_body(contents, extra, code_mode)
    finished = False
    async with http.stream(
        "POST", f"https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent",
        params={"alt": "sse"}, json=body, headers={"x-goog-api-key": KEY},
        timeout=httpx.Timeout(28.0, connect=4.0),
    ) as response:
        if response.status_code != 200:
            raise ProviderError("Gemini", response.status_code)
        data = []
        async for line in response.aiter_lines():
            if line.startswith("data:"):
                data.append(line[5:].lstrip())
            elif not line and data:
                event = "\n".join(data)
                data.clear()
                if event == "[DONE]":
                    break
                parts, complete = stream_event(event)
                finished = finished or complete
                for text in parts:
                    yield text
        if data:
            event = "\n".join(data)
            if event != "[DONE]":
                parts, complete = stream_event(event)
                finished = finished or complete
                for text in parts:
                    yield text
    if not finished:
        raise ProviderError("Gemini stream ended early", 502)


def stream_event(data):
    payload = json.loads(data)
    if payload.get("error"):
        raise ProviderError("Gemini stream", 502)
    candidates = payload.get("candidates") or []
    if not candidates:
        return [], False
    candidate = candidates[0]
    reason = candidate.get("finishReason")
    if reason and reason not in ("STOP", "MAX_TOKENS"):
        raise ProviderError("Gemini blocked the reply", 422)
    parts = [part["text"] for part in (candidate.get("content") or {}).get("parts", []) or []
             if not part.get("thought") and isinstance(part.get("text"), str)]
    return parts, bool(reason)


async def file_part(file_id, mime):
    result = await tg("getFile", {"file_id": file_id})
    if not result.get("ok"):
        raise ProviderError("Telegram file", result.get("error_code", 502))
    raw = await http.get(f"https://api.telegram.org/file/bot{TOKEN}/{result['result']['file_path']}")
    raw.raise_for_status()
    return {"inlineData": {"mimeType": mime, "data": base64.b64encode(raw.content).decode()}}


async def spend(uid, cost):
    if await redis("EVAL", SPEND, 1, f"ai:cr:{uid}", cost):
        return True
    await not_enough_credits(uid)
    return False


async def not_enough_credits(uid):
    await say(uid, "⚡ <b>Not enough credits.</b>\nClaim your daily credits or open the credit store.",
              [[btn(DAILY_BUTTON, "daily")], [btn("⚡ Get Credits", "shop")]])


def day_number():
    return int(time.time()) // 86400


async def claim_daily(uid):
    if await redis("EVAL", CLAIM_DAILY, 2, f"ai:daily:{uid}:{day_number()}", f"ai:cr:{uid}", DAILY):
        await say(uid, f"🎁 <b>{DAILY:,} daily credits claimed!</b>\nOpen Profile to see your balance.")
    else:
        await say(uid, "✓ <b>Today's credits are already claimed.</b>\nYour next claim opens at 00:00 UTC.")


async def fail(uid, cost, error, image_day=None):
    logging.warning("AI request failed: %s (status %s)", type(error).__name__, getattr(error, "status", None))
    try:
        if image_day is None:
            await redis("INCRBY", f"ai:cr:{uid}", cost)
        else:
            await redis("EVAL", REFUND_IMAGE, 2, f"ai:cr:{uid}", image_day, cost)
    except Exception as refund_error:
        logging.error("Could not confirm an AI credit refund: %s", type(refund_error).__name__)
        return await say(uid, "Sorry, I couldn't finish this request or confirm the refund. Check Profile before retrying.")
    busy = isinstance(error, (TimeoutError, httpx.TimeoutException)) or getattr(error, "status", None) in (429, 503)
    await say(uid, "⏳ Nova AI took too long or is busy. Try again shortly. Your credits were returned." if busy
                   else "Sorry, I couldn't finish that request. Your credits were returned.")

async def is_pro(uid):
    return uid == ADMIN or await redis("EXISTS", f"ai:pro:{uid}")

async def current(uid):
    key, style, premium = await redis("MGET", f"ai:model:{uid}", f"ai:style:{uid}", f"ai:pro:{uid}")
    key, style = key or "fast", style or "helper"
    # Old model buttons or saved selections can survive a deployment.
    if key in ("smart", "turbo", "deep"):
        key = "fast"
    pro = uid == ADMIN or premium is not None
    if key not in MODELS or (MODELS[key][3] and not pro):
        key = "fast"
    if style not in STYLES or (STYLES[style][1] and not pro):
        style = "helper"
    return MODELS[key], STYLES[style]

async def typing(uid):
    while True:
        try:
            await tg("sendChatAction", {"chat_id": uid, "action": "typing"})
        except (httpx.HTTPError, ValueError):
            pass
        await asyncio.sleep(4)


def preview_clock():
    return time.monotonic()


class ReplyPreview:
    """Use Telegram drafts when available; fall back to editing a placeholder."""
    def __init__(self, uid):
        self.uid = uid
        self.draft_id = uuid.uuid4().int % 2147483647 + 1
        self.message_id = None
        self.drafts = True
        self.last_update = 0.0
        self.last_text = ""

    async def update(self, answer, force=False):
        text = next(split_text(answer), "")
        now = preview_clock()
        if not text or text == self.last_text or (not force and now - self.last_update < 1.2):
            return
        self.last_update = now
        try:
            if self.drafts:
                result = await tg("sendMessageDraft", {
                    "chat_id": self.uid, "draft_id": self.draft_id, "text": text
                })
                if result.get("ok"):
                    self.last_text = text
                    return
                if result.get("error_code") == 429:
                    return
                self.drafts = False
            if self.message_id is None:
                result = await tg("sendMessage", {"chat_id": self.uid, "text": text})
                if result.get("ok"):
                    self.message_id = result.get("result", {}).get("message_id")
            else:
                result = await tg("editMessageText", {
                    "chat_id": self.uid, "message_id": self.message_id, "text": text
                })
            if result.get("ok"):
                self.last_text = text
        except (httpx.HTTPError, ValueError):
            logging.warning("Could not update reply preview")

    async def finish(self, answer, code_mode):
        chunks = format_code_reply(answer) if code_mode else [
            {"text": chunk} for chunk in split_text(answer)
        ]
        for index, chunk in enumerate(chunks):
            data = {"chat_id": self.uid, **chunk}
            if index == 0 and self.message_id is not None:
                data["message_id"] = self.message_id
                await deliver("editMessageText", data)
            else:
                await deliver("sendMessage", data)

    async def discard(self):
        if self.message_id is not None:
            try:
                await tg("deleteMessage", {"chat_id": self.uid, "message_id": self.message_id})
            except (httpx.HTTPError, ValueError):
                pass


def format_code_reply(answer):
    """Escape generated text and turn fenced code into Telegram copyable blocks."""
    fragments = []
    start = 0
    for match in re.finditer(r"```[^\n`]*\n([\s\S]*?)```", answer):
        if match.start() > start:
            fragments.append((False, answer[start:match.start()]))
        fragments.append((True, match.group(1)))
        start = match.end()
    if start < len(answer):
        fragments.append((False, answer[start:]))
    chunks = []
    body, length = "", 0
    for code, fragment in fragments:
        for part in split_text(fragment, 3500):
            size = len(part.encode("utf-16-le")) // 2
            if length + size > 3900 and body:
                chunks.append({"text": body, "parse_mode": "HTML"})
                body, length = "", 0
            escaped = html.escape(part)
            body += f"<pre>{escaped}</pre>" if code else escaped
            length += size
    if body:
        chunks.append({"text": body, "parse_mode": "HTML"})
    if not chunks:
        chunks = [{"text": html.escape(part), "parse_mode": "HTML"} for part in split_text(answer)]
    return chunks


async def chat_ai(uid, parts, extra_cost, label):
    (name, model, cost, _, memory, hint), style = await current(uid)
    cost = max(cost, extra_cost)
    if not await spend(uid, cost):
        return
    indicator = asyncio.create_task(typing(uid))
    preview = ReplyPreview(uid)
    answer = ""
    code_mode = name == MODELS["coder"][0] or style == STYLES["coder"]
    try:
        try:
            history = json.loads(await redis("GET", f"ai:hist:{uid}") or "[]")
        except (httpx.HTTPError, RuntimeError, ValueError):
            logging.warning("Could not load conversation history")
            history = []
        if not isinstance(history, list):
            history = []
        async with asyncio.timeout(AI_TIMEOUT):
            async for text in gemini_stream(model, history[-memory:] + [{"role": "user", "parts": parts}],
                                            extra=f"{style[2]} {hint}", code_mode=code_mode):
                answer += text
                if len(answer) > 40000:
                    raise ProviderError("Gemini response too long", 422)
                await preview.update(answer)
        answer = answer.strip()
        if not answer:
            raise ProviderError("Gemini returned no text", 422)
        if not code_mode:
            answer = answer.replace("**", "")
        await preview.finish(answer, code_mode)
    except Exception as error:
        await preview.discard()
        return await fail(uid, cost, error)
    finally:
        indicator.cancel()
        await asyncio.gather(indicator, return_exceptions=True)
    history += [{"role": "user", "parts": [{"text": label[:1000]}]}, {"role": "model", "parts": [{"text": answer[:2000]}]}]
    try:
        await redis("SET", f"ai:hist:{uid}", json.dumps(history[-20:]), "EX", 86400)
        await redis("INCR", "ai:messages")
    except Exception as error:
        logging.warning("Could not save AI history or metrics: %s", type(error).__name__)


async def image(uid, prompt):
    day = f"ai:img:{day_number()}"
    reserved = await redis("EVAL", RESERVE_IMAGE, 2, f"ai:cr:{uid}", day, IMAGE, IMAGE_LIMIT, int(uid == ADMIN))
    if reserved == -1:
        return await say(uid, "🎨 Today's image limit is reached. Try again tomorrow.")
    if reserved == 0:
        return await not_enough_credits(uid)
    try:
        await say(uid, "🎨 Painting your idea… 💫")
        out = await gemini(IMAGE_MODEL, [{"role": "user", "parts": [{"text": prompt[:1500]}]}],
                           {"responseModalities": ["TEXT", "IMAGE"]})
        data = base64.b64decode(next(p["inlineData"]["data"] for p in out if "inlineData" in p))
        await deliver("sendPhoto", {"chat_id": uid, "caption": "🎨 Your image is ready."},
                      {"photo": ("image.png", data)})
    except Exception as error:
        await fail(uid, IMAGE, error, image_day=day)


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
    await tg("setMyDescription", {"description": "🤖 Nova AI\n\n💬 Ask anything\n🎙 Send voice notes\n📸 Ask about photos\n🎨 Create images\n\n🎁 1,000 free credits to start + 1,000 to claim daily"})
    await tg("setMyCommands", {"commands": [{"command": c, "description": d} for c, d in
             (("start", "Open the menu"), ("daily", "Claim 1,000 daily credits"), ("profile", "View your credit balance"),
              ("terms", "Privacy and terms"), ("paysupport", "Payment help"))]})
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
    if kind == "model":
        if value not in MODELS:
            return await say(uid, "That model is no longer available. Choose Fast or Coder from the Models menu.")
        await redis("SET", f"ai:model:{uid}", value)
        return await say(uid, f"✅ {MODELS[value][0]} selected")
    if kind == "daily":
        return await claim_daily(uid)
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
        text += f"\n\n🔜 Buying opens soon. Claim your free {DAILY:,} daily credits!"
    await say(uid, text, rows or None)

async def on_message(m):
    uid, u = m["chat"]["id"], m["from"]
    text = (m.get("text") or "").strip()
    nickname = "@" + u["username"] if u.get("username") else u.get("first_name", "?")
    new = await redis("EVAL", REGISTER_USER, 6, "ai:banned", "ai:users", "ai:seen", "ai:names",
                      f"ai:welcome:{uid}", f"ai:cr:{uid}", uid, m["date"], nickname, START)
    if new == -1:
        return
    parts = text.split()
    cmd = parts[0].partition("@")[0] if parts else ""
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
        return await say(uid, f"🤖💫 <b>Welcome to Nova AI</b>\n\n💬 Ask anything\n🎙 Send a voice note\n📸 Send a photo with a question\n🎨 Create images\n\n🎁 Claim {DAILY:,} credits every day.\n👤 Open Profile to check your balance.", keys=KEYS)
    if text == "💬 New Chat":
        await redis("DEL", f"ai:hist:{uid}", state)
        await say(uid, "✨ Fresh chat started. Ask me anything!")
    elif text == "🧠 Models":
        await say(uid, "🧠 <b>Choose your mode</b>\nFast for everyday questions · Coder for code and commands",
                  [[btn(f"{v[0]} · {v[2]} credits" + (" 💎" if v[3] else ""), f"model:{k}")] for k, v in MODELS.items()])
    elif text == "🎭 Styles":
        await say(uid, "🎭 <b>Choose a chat style</b>",
                  [[btn(v[0] + (" 💎" if v[1] else ""), f"style:{k}")] for k, v in STYLES.items()])
    elif text in (DAILY_BUTTON, "🎁 Daily Bonus") or cmd == "/daily":
        await claim_daily(uid)
    elif text == "💎 Premium":
        state_text = "✅ Active" if await is_pro(uid) else "Not active"
        await say(uid, f"💎 <b>PREMIUM</b>: {state_text}\n{LINE}\n🎭 Business, Writer and Coder styles\n✨ Extra ways to personalize your replies",
                  [[btn("⚡ Credit Store", "shop")]])
    elif text == "📢 Group":
        await say(uid, "📢 News and new features", [[{"text": "✨ Join", "url": await redis("GET", "ai:group") or GROUP}]])
    elif text == "🎨 Create Image":
        await redis("SET", state, "image", "EX", 600)
        await say(uid, f"🎨 Describe your picture. Cost: {IMAGE} credits.")
    elif text == "👤 Profile" or cmd == "/profile":
        balance = int(await redis("GET", f"ai:cr:{uid}") or 0)
        invites = int(await redis("GET", f"ai:refs:{uid}") or 0)
        tier = "Premium" if await is_pro(uid) else "Free"
        claimed = await redis("EXISTS", f"ai:daily:{uid}:{day_number()}")
        daily = "Claimed · resets at 00:00 UTC" if claimed else f"Available · {DAILY:,} credits"
        await say(uid, f"👤 <b>Nova AI Profile</b>\n{LINE}\n⚡ <b>Credit balance:</b> {balance:,}\n"
                       f"💎 <b>Plan:</b> {tier}\n🎁 <b>Daily claim:</b> {daily}\n"
                       f"👥 <b>Invites:</b> {invites:,}",
                  None if claimed else [[btn(DAILY_BUTTON, "daily")]])
    elif text == "⚡ Get Credits":
        await shop(uid)
    elif text == "🎁 Invite":
        me = (await tg("getMe", {}))["result"]["username"]
        await say(uid, f"🎁 Earn 200 credits per new friend:\nhttps://t.me/{me}?start={uid}")
    elif text in ("❓ Help", "/terms"):
        await say(uid, f"💬 Text from 10 · 🎙 Voice {VOICE} · 📸 Photo {PHOTO} · 🎨 Image {IMAGE} credits.\n\nYour messages go to Google's AI, which may use them to improve its products. Don't send private information. AI can be wrong.")
    elif text == "/paysupport":
        await say(uid, f"Payment help: {os.getenv('SUPPORT_CONTACT', 'the bot owner')}", plain=True)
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
</style><main><h1>🤖✨ Nova AI</h1><p>💬 Chat · 🎙 Voice · 📸 Photos · 🎨 Images</p><p>1,000 free credits to start · Claim 1,000 more daily</p>
<a href="https://t.me/BOTNAME">Open in Telegram</a></main>"""

@app.get("/", response_class=HTMLResponse)
async def home():
    me = await tg("getMe", {})
    return PAGE.replace("BOTNAME", me["result"]["username"])

async def handle_update(update):
    message = update.get("message")
    callback = update.get("callback_query")
    private = message and message.get("chat", {}).get("type") == "private" and message.get("from")
    private_callback = (callback and callback.get("message", {}).get("chat", {}).get("type") == "private"
                        and callback["message"]["chat"]["id"] == callback["from"]["id"])
    if not private and not callback:
        return
    uid = message["chat"]["id"] if private else callback["from"]["id"] if private_callback else None
    try:
        if not await redis("SET", f"ai:upd:{update['update_id']}", 1, "NX", "EX", 86400):
            return
        if callback:
            try:
                await tg("answerCallbackQuery", {"callback_query_id": callback["id"]})
            except (httpx.HTTPError, ValueError):
                logging.warning("Could not acknowledge Telegram button")
            if private_callback and callback.get("data") and not await redis("SISMEMBER", "ai:banned", uid):
                await on_button(callback)
        elif private:
            await on_message(message)
    except Exception as error:
        logging.error("Telegram update failed (%s): %s", update.get("update_id"), type(error).__name__)
        if uid is not None:
            try:
                await say(uid, "Sorry, I couldn't complete that request. Please try again shortly.")
            except Exception as delivery_error:
                logging.warning("Could not deliver failure reply: %s", type(delivery_error).__name__)


@app.post("/webhook")
async def webhook(req: Request, background: BackgroundTasks):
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
    background.add_task(handle_update, u)
    return {}
