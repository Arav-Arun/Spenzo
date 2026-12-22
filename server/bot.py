"""The server: WhatsApp webhook + dashboard API.

Run with: uvicorn server.bot:app
"""
import asyncio
import json
import logging
import re
import time
from weakref import WeakValueDictionary

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse

from server import api, brand, db, whatsapp
from server.conversation import Incoming, respond
from server.core import env
from server.replies import Reply

logging.basicConfig(level=env("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("spenzo")

app = FastAPI(title=brand.NAME)
app.add_middleware(CORSMiddleware, allow_origins=[brand.WEB_URL, "http://localhost:5173"],
                   allow_methods=["GET", "POST", "DELETE"], allow_headers=["Authorization", "Content-Type"])
app.include_router(api.router)

_background: set[asyncio.Task] = set()
_seen: dict[str, float] = {}   # Meta can deliver a webhook twice; answer each message once
# One message at a time per person, in order: "undo" must see the spend before it, and a PDF's
# password must find the PDF already waiting rather than go to the AI. Unused locks clean themselves up.
_turns: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
# "chai 20", "uber 260": often answered with just a ✅ reaction, so no typing dots for these.
QUICK_SPEND = re.compile(r"^\s*[^\d\s][^\d]{0,30}\s\d[\d,.]*\s*k?\s*$|^\s*\d[\d,.]*\s*k?\s+[^\d]{1,30}$", re.I)
SEEN_SECONDS = 3600


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


def _first_time(message_id: str) -> bool:
    now = time.time()
    for k in [k for k, t in _seen.items() if now - t > SEEN_SECONDS]:
        del _seen[k]
    if message_id in _seen:
        return False
    _seen[message_id] = now
    return True


async def handle(m: dict) -> None:
    async with _turns.setdefault(m["phone"], asyncio.Lock()):
        await _handle(m)


async def _handle(m: dict) -> None:
    try:
        _spawn(whatsapp.typing(m["id"], show=not QUICK_SPEND.match(m["text"]) or m["type"] != "text"))
        msg = Incoming(phone=m["phone"], name=m["name"], text=m["text"], button_id=m["button_id"],
                       forwarded=m["forwarded"])
        timeout = 60
        if m["type"] == "image" or (m["type"] == "document" and m["mime"].startswith("image/")):
            msg.image = await whatsapp.download(m["media_id"])
        elif m["type"] == "document" and m["mime"] == "application/pdf":
            data, _ = await whatsapp.download(m["media_id"])
            msg.pdf = (data, m["filename"])
            timeout = 180   # a long statement takes a while to read
            await whatsapp.send(m["phone"], Reply("📄 Got it, reading that now…"))
        elif m["type"] == "audio":
            msg.audio = await whatsapp.download(m["media_id"])
        elif m["type"] not in ("text", "button"):
            await whatsapp.send(m["phone"], Reply("I can read text, photos, PDFs and voice notes. Try one of those!"))
            return
        for reply in await asyncio.wait_for(respond(msg), timeout=timeout):
            await whatsapp.send(m["phone"], reply, reply_to=m["id"])
    except TimeoutError:
        log.error("Timed out answering %s", m["phone"])
        await _apologise(m["phone"], "⏱️ That took too long. Please try again!")
    except Exception:
        log.exception("Failed to answer %s", m["phone"])
        await _apologise(m["phone"], "⚠️ Something went wrong on my side. Please try again!")


async def _apologise(phone: str, text: str) -> None:
    try:
        await whatsapp.send(phone, Reply(text))
    except Exception:   # WhatsApp itself is unreachable: the log is all that's left
        log.exception("Couldn't tell %s something went wrong", phone)


@app.get("/")
def health():
    """Uptime pings and Render's health check land here. It never touches the database: a ping
    every few minutes would keep Neon's free compute awake around the clock and use up its
    monthly hours, after which every reply fails. Neon wakes in about a second on the next message."""
    return {"service": brand.NAME, "ok": True}


@app.get("/health/db")
def health_db():
    """A deep check that also queries the database. For people, not uptime monitors."""
    try:
        db.value("select 1")
        database = "ok"
    except Exception as e:
        database = f"error: {type(e).__name__}"
    return {"service": brand.NAME, "database": database}


@app.get("/webhook")
def verify(request: Request):
    """Meta calls this once when you register the webhook URL."""
    q = request.query_params
    if q.get("hub.mode") == "subscribe" and q.get("hub.verify_token") == env("WHATSAPP_VERIFY_TOKEN") and env("WHATSAPP_VERIFY_TOKEN"):
        return PlainTextResponse(q.get("hub.challenge", ""))
    return Response(status_code=403)


@app.post("/webhook")
async def webhook(request: Request):
    body = await request.body()
    if not whatsapp.signature_ok(body, request.headers.get("x-hub-signature-256", "")):
        return Response(status_code=403)
    for m in whatsapp.parse(json.loads(body or b"{}")):
        if _first_time(m["id"]):
            log.info("Message from %s (%s)", m["phone"], m["type"])
            _spawn(handle(m))
    return {"ok": True}   # answer Meta at once; replies go out from the background tasks
