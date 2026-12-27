import asyncio
import json
import os
import unittest
from unittest.mock import AsyncMock, patch

import fakeredis.aioredis
import httpx

with patch.dict(os.environ, {
    "BOT_TOKEN": "test-token",
    "WEBHOOK_SECRET": "test-secret",
    "GEMINI_API_KEY": "test-key",
    "KV_REST_API_URL": "https://redis.invalid",
    "KV_REST_API_TOKEN": "test-key",
}):
    import app as bot


def message(text, uid=123):
    return {"chat": {"type": "private", "id": uid}, "from": {"id": uid}, "date": 123, "text": text}


class BotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = fakeredis.aioredis.FakeRedis(decode_responses=True)
        self.addAsyncCleanup(self.db.aclose)
        self.sent = []

        async def telegram(method, data, files=None):
            self.sent.append((method, data))
            return {"ok": True}

        self.telegram = AsyncMock(side_effect=telegram)
        for name, stub in (("redis", self.db.execute_command), ("tg", self.telegram)):
            replace = patch.object(bot, name, stub)
            replace.start()
            self.addCleanup(replace.stop)

    def messages(self):
        return [data for method, data in self.sent if method == "sendMessage"]

    async def test_daily_menu_command_and_callback_share_one_claim_per_utc_day(self):
        await bot.on_message(message("/start"))
        self.assertIn([bot.DAILY_BUTTON, "👤 Profile"], self.messages()[0]["reply_markup"]["keyboard"])
        with patch.object(bot, "day_number", return_value=20000):
            callback = {"update_id": 5, "callback_query": {
                "id": "button", "from": {"id": 123}, "message": message(""), "data": "daily",
            }}
            await asyncio.gather(
                bot.on_message(message(bot.DAILY_BUTTON)),
                bot.on_message(message("/daily@NovaBot")),
                bot.handle_update(callback),
            )
            self.assertEqual(await self.db.get("ai:cr:123"), "2000")
            self.assertEqual(sum("daily credits claimed" in m["text"] for m in self.messages()), 1)
            await bot.on_message(message("/profile"))
            self.assertIn("Credit balance:</b> 2,000", self.messages()[-1]["text"])
        with patch.object(bot, "day_number", return_value=20001):
            await bot.on_message(message("🎁 Daily Bonus"))
        self.assertEqual(await self.db.get("ai:cr:123"), "3000")

    async def test_existing_daily_claim_is_respected_and_banned_callbacks_are_ignored(self):
        await self.db.set("ai:daily:123:20000", 1, ex=172800)
        await self.db.set("ai:cr:123", 75)
        with patch.object(bot, "day_number", return_value=20000):
            await bot.claim_daily(123)
        self.assertEqual(await self.db.get("ai:cr:123"), "75")
        await self.db.sadd("ai:banned", 123)
        await bot.handle_update({"update_id": 6, "callback_query": {
            "id": "button", "from": {"id": 123}, "message": message(""), "data": "daily",
        }})
        self.assertEqual(await self.db.get("ai:cr:123"), "75")

    async def test_webhook_acks_before_model_call_and_retries_do_not_charge_twice(self):
        update = {"update_id": 42, "message": message("hello")}
        responded = asyncio.Event()
        called = asyncio.Event()
        finish = asyncio.Event()

        async def gemini(*args, **kwargs):
            self.assertTrue(responded.is_set())
            called.set()
            await finish.wait()
            return [{"text": "Hello from Nova"}]

        async def receive():
            return {"type": "http.request", "body": json.dumps(update).encode(), "more_body": False}

        async def send(event):
            if event["type"] == "http.response.start":
                self.assertEqual(event["status"], 200)
            if event["type"] == "http.response.body":
                responded.set()

        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
                 "scheme": "https", "path": "/webhook", "root_path": "", "query_string": b"",
                 "headers": [(b"x-telegram-bot-api-secret-token", bot.SECRET.encode())]}
        with patch.object(bot, "gemini", side_effect=gemini) as ai:
            task = asyncio.create_task(bot.app(scope, receive, send))
            try:
                await asyncio.wait_for(called.wait(), 2)
                await bot.handle_update(update)
            finally:
                finish.set()
                await task
        ai.assert_awaited_once()
        self.assertEqual(await self.db.get("ai:cr:123"), "990")
        [reply] = self.messages()
        self.assertIn("Hello from Nova", reply["text"])
        self.assertNotIn("credits", reply["text"])

    async def test_timeout_refunds_charge_and_sends_a_reply(self):
        await self.db.set("ai:cr:123", 100)
        with patch.object(bot, "gemini", side_effect=TimeoutError):
            await bot.chat_ai(123, [{"text": "hi"}], 0, "hi")
        self.assertEqual(await self.db.get("ai:cr:123"), "100")
        self.assertIn("Your credits were returned", self.messages()[-1]["text"])

    async def test_delivery_failure_refunds_and_does_not_store_history(self):
        await self.db.set("ai:cr:123", 100)
        telegram = self.telegram.side_effect

        async def fail_answer(method, data, files=None):
            if method == "sendMessage" and "Some answer" in data["text"]:
                return {"ok": False, "error_code": 400}
            return await telegram(method, data, files)

        self.telegram.side_effect = fail_answer
        with patch.object(bot, "gemini", return_value=[{"text": "Some answer"}]):
            await bot.chat_ai(123, [{"text": "hi"}], 0, "hi")
        self.assertEqual(await self.db.get("ai:cr:123"), "100")
        self.assertFalse(await self.db.exists("ai:hist:123"))
        self.assertIn("Your credits were returned", self.messages()[-1]["text"])

    async def test_history_write_failure_does_not_hide_or_refund_delivered_reply(self):
        await self.db.set("ai:cr:123", 100)

        async def redis(*cmd):
            if cmd[:2] == ("SET", "ai:hist:123"):
                raise RuntimeError("synthetic Redis write failure")
            return await self.db.execute_command(*cmd)

        with patch.object(bot, "redis", redis), patch.object(bot, "gemini", return_value=[{"text": "Visible reply"}]):
            await bot.chat_ai(123, [{"text": "hi"}], 0, "hi")
        self.assertEqual(await self.db.get("ai:cr:123"), "90")
        [reply] = self.messages()
        self.assertIn("Visible reply", reply["text"])

    async def test_image_limit_is_shared_and_failed_image_releases_reservation(self):
        await self.db.set("ai:cr:123", 500)
        await self.db.set("ai:cr:456", 500)
        with patch.object(bot, "day_number", return_value=20000), patch.object(bot, "IMAGE_LIMIT", 1):
            with patch.object(bot, "gemini", side_effect=TimeoutError):
                await bot.image(123, "a mountain")
            self.assertEqual(await self.db.get("ai:cr:123"), "500")
            self.assertEqual(await self.db.get("ai:img:20000"), "0")
            with patch.object(bot, "gemini", return_value=[{"inlineData": {"data": "dGVzdA=="}}]) as ai:
                await asyncio.gather(bot.image(123, "a mountain"), bot.image(456, "a river"))
            ai.assert_awaited_once()
            balances = [await self.db.get(f"ai:cr:{uid}") for uid in (123, 456)]
            self.assertCountEqual(balances, ["300", "500"])
            self.assertEqual(sum(method == "sendPhoto" for method, _ in self.sent), 1)

    async def test_webhook_rejects_wrong_secret(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=bot.app), base_url="https://testserver") as client:
            response = await client.post("/webhook", json={"update_id": 1, "message": message("/daily")})
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(await self.db.get("ai:cr:123"))
