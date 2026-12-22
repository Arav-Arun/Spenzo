"""One incoming message in, the replies out. Used by WhatsApp (bot.py) and the local simulator (chat.py)."""
import asyncio
import logging
from dataclasses import dataclass

from server import agent, auth, core, insights, profile, replies, statements
from server.replies import Reply

log = logging.getLogger("spenzo")
HELP_WORDS = {"help", "menu", "?", "options", "features"}
GREETINGS = {"hi", "hii", "hiii", "hello", "helo", "hey", "hey there", "start", "namaste", "yo", "sup", "hola"}
LOGIN_WORDS = {"login", "log in", "dashboard", "open dashboard", "sign in"}
UNDO_WORDS = {"undo", "undo that", "undo it", "delete that", "remove that", "cancel that", "galat", "galti"}
WRAPPED_WORDS = {"wrapped", "my wrapped", "month wrapped", "monthly wrapped"}
COMMANDS = HELP_WORDS | GREETINGS | LOGIN_WORDS | UNDO_WORDS | WRAPPED_WORDS   # never mistaken for a PDF password


def _word(text: str) -> str:
    """The message as a command: "Undo!" -> "undo". A lone "?" stays "?"."""
    return text.lower().strip("!.,? ") or text.strip()


@dataclass
class Incoming:
    phone: str
    name: str = ""
    text: str = ""
    button_id: str = ""
    image: tuple[bytes, str] | None = None   # (bytes, mime)
    audio: tuple[bytes, str] | None = None
    pdf: tuple[bytes, str] | None = None     # (bytes, file name)
    forwarded: bool = False                  # forwarded from another chat


async def respond(msg: Incoming) -> list[Reply]:
    core.set_user(msg.phone)
    if not await asyncio.to_thread(profile.register, msg.name):
        return await _answer(msg)
    welcome = replies.welcome(msg.name)
    just_hi = not (msg.image or msg.audio or msg.pdf) and (not msg.text.strip() or _word(msg.text) in GREETINGS)
    return [welcome] if just_hi else [welcome, *await _answer(msg)]


async def _answer(msg: Incoming) -> list[Reply]:
    if msg.pdf:
        return [await asyncio.to_thread(statements.from_pdf, *msg.pdf)]

    if msg.button_id:
        try:
            reply = await asyncio.to_thread(replies.press, msg.button_id)
            if msg.button_id.partition(":")[0] in replies.CHANGES:
                await asyncio.to_thread(profile.save_exchange, msg.text or msg.button_id, reply.text)
            return [reply]
        except ValueError as e:   # an old button: the spend or goal it points at is gone
            return [Reply(f"{e} Just tell me what you need.")]

    text = msg.text.strip()
    if (text and not msg.image and " " not in text and len(text) <= 64 and _word(text) not in COMMANDS
            and await asyncio.to_thread(statements.waiting_for_password)):
        # A locked PDF is waiting: this is its password. It never reaches the AI or the chat history.
        return [await asyncio.to_thread(statements.with_password, text)]
    heard = ""
    if msg.audio:
        text = await agent.transcribe(*msg.audio)
        if not text:
            return [Reply("🎙️ I couldn't hear anything in that. Try again?")]
        heard = f"🎙️ _\"{text}\"_\n" if len(text) <= 120 else "🎙️ "

    word = _word(text)
    if word in HELP_WORDS:
        return [replies.help_menu()]
    if word in UNDO_WORDS:
        reply = await asyncio.to_thread(replies.undo_last)
        await asyncio.to_thread(profile.save_exchange, text, reply.text)
        return [reply]
    if word in WRAPPED_WORDS:
        return [await asyncio.to_thread(insights.wrapped_reply)]
    if word in LOGIN_WORDS:
        return [Reply("Here's your dashboard. The link works for 15 minutes, then you stay signed in.",
                      link=("📊 Open dashboard", await asyncio.to_thread(auth.dashboard_url)))]

    answer = await agent.reply(text, msg.image, forwarded=msg.forwarded, quiet_ok=not msg.audio)
    answer.text = heard + answer.text
    return [answer, answer.then] if answer.then else [answer]
