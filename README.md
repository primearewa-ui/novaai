<!-- coderabbit-ai-generated:v1 -->

# Nova AI Telegram bot

## Deploy the update

Deploy this version of `app.py` using the existing FastAPI deployment and the same Redis database. Keep the existing `BOT_TOKEN`, `WEBHOOK_SECRET`, `GEMINI_API_KEY` and Redis URL/token variables. No database migration or new production settings are needed. Use Python 3.11 or newer.

Keep the Telegram webhook pointed at `/webhook`. The app acknowledges normal updates before doing the AI work. The host must let FastAPI background tasks finish after sending an HTTP response and give them enough time for model calls and reply delivery. A process shutdown can interrupt a reply; these tasks are not a durable queue.

Send `/start` to refresh the bot keyboard. The admin can run the existing `/setup` command to publish the `/daily` and `/profile` entries in Telegram's commands menu.

## Credits

Users keep their balance and the 1,000 credit starter grant. **Claim Daily Credits** or `/daily` adds 1,000 credits once per UTC date. People who already claimed the old bonus on the current UTC date can claim the new amount on the following date. The user's balance appears in **Profile** or `/profile`. Existing model prices are unchanged.

## Local checks

Run in a virtual environment:

```bash
python -m pip install -r requirements-dev.txt
python -m unittest discover -s tests -v
```

Tests exercise Redis scripts with a local fake Redis and simulate Telegram and Gemini. They do not require live credentials.
