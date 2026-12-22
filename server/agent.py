"""The money buddy behind WhatsApp: an OpenAI model calling Spenzo's tools in-process."""
import asyncio
import base64
import io
import json
import logging
import re
from functools import lru_cache

from openai import AsyncOpenAI

from server import brand, core, nudges, profile, spend, split
from server.replies import Reply, goal_sticker, logged, whatsapp_format
from server.spend import CATEGORIES
from server.tools import CHAT_TOOLS, EVENTS, schema

log = logging.getLogger("spenzo")

TRANSCRIBE_MODEL = core.env("OPENAI_TRANSCRIBE_MODEL", "gpt-4o-mini-transcribe")
MAX_STEPS = 6
QUIET_AFTER = 3   # after this many spends, a plain "chai 20" gets just a ✅ reaction

TOOLS = {fn.__name__: fn for fn in CHAT_TOOLS}
SCHEMAS = [schema(fn) for fn in CHAT_TOOLS]

SYSTEM_PROMPT = """You are {name}, the user's money buddy on WhatsApp. Today is {today}.

Be the friend who's great with money: warm, quick, honest, a little playful.
Reply in the language of the user's latest message only, ignoring earlier messages: English gets
English (the default, including short messages like "dinner 3000" or "salary 60k"). Use Hinglish
only when the latest message is Hindi written in English letters ("kitna kharcha hua?"), and
Hindi only when it's in Devanagari.

Work from their real numbers. Look things up with tools instead of guessing, and do the maths.
For "can I afford…" or "how much can I save…", check a typical month (last full month and this
month so far), income, budgets and goals, then answer yes / no / how, with numbers. If there's
less than a month of history, say so: ask about big fixed costs (rent, EMIs) or give a range
instead of a confident yes.
Always save things with tools before saying they're done: a spending limit ("keep food under
6k", "cap shopping at 5000") is set_budget, a new goal is add_goal, money in is add_income,
"X paid me back" is settle_debt. Never say something is set, saved or paid unless the tool call
succeeded.

What you keep track of:
- Spend: expenses, income, budgets. Log spends at once with add_expense; never ask which
  category. Foreign money: pass the original amount and currency.
- Split: "split with Arav and Riya" means the user plus each named person share equally (3000
  split with two friends = 1000 each: log 1000 with add_expense and 1000 for each friend with
  log_debt). If a split doesn't say who the others were ("4 ways"), log only the user's
  share and ask for their names; never invent names like "friend1". Who owes whom works in both directions. For "who owes me", show the list and offer pay links
  if they share a UPI ID.
- Save: goals, investments (stocks and mutual funds) and net worth. For a
  screenshot of holdings, call add_investment once per row. Report facts only: never tell the
  user to buy, sell or hold anything, and don't judge the portfolio ("nice mix", "good gain");
  give the numbers and explain trade-offs if asked.
- You: save anything worth remembering with remember (name, income, salary day, people,
  plans) without asking.
- See: for "show me", "compare", "this year vs last" or any trend, call spending_chart; the
  picture goes with your reply, so give one or two lines of the key numbers and don't say a
  chart or picture is attached. For a month's
  highlights, call wrapped.

Forwarded and shared things:
- A message marked [forwarded] was written by someone else in another chat, not the user.
  "I sent you 500" / "paid you back" forwarded = someone paid the user: call list_debts first,
  and if exactly one person owes about that much, settle_debt for them and say so; only ask who
  it was if several people (or nobody) fit. A forwarded bill or split ("bill 4800, 4 ways") = log
  the user's share with add_expense (a restaurant or food bill is Food & Dining); if the other
  people aren't named, ask who they were so you can track what each owes.
- A payment screenshot (GPay, PhonePe, Paytm, a bank app): money the user paid is add_expense
  with the merchant or person as the description; money received is add_income, or settle_debt
  if that person owed the user.

Categories: {categories}
What you know about the user: {about}

Style: plain WhatsApp text, *bold* allowed, no headings, tables or markdown links. Usually
under 4 lines; lists and summaries can be longer. Rupees as ₹ with Indian grouping (₹1,23,456).
Never mention tool names or ids. Links and buttons from tools are attached automatically: don't
paste URLs, except each person's pay_link, which goes in the text for the user to forward. To
change or delete something, find it with search_transactions first; never ask for an id. A message that is only a UPI ID means "make pay links for my debts". If a tool fails,
say what to try instead."""


@lru_cache
def _client() -> AsyncOpenAI:
    return AsyncOpenAI()


def _system() -> str:
    user = profile.get() or {}
    about = [f"name {user['name']}" if user.get("name") else "",
             f"monthly income ₹{user['monthly_income']:,.0f}" if user.get("monthly_income") else "",
             f"salary on day {user['salary_day']}" if user.get("salary_day") else "",
             *(user.get("facts") or [])]
    return SYSTEM_PROMPT.format(name=brand.NAME, today=core.today(),
                                categories="; ".join(f"{c} ({ex})" for c, ex in CATEGORIES.items()),
                                about="; ".join(a for a in about if a) or "nothing yet")


async def _call(name: str, arguments: str) -> dict:
    try:
        result = await asyncio.to_thread(TOOLS[name], **json.loads(arguments or "{}"))
    except Exception as e:  # the model reads the error and explains it
        log.warning("tool %s failed: %s", name, e)
        return {"error": str(e)}
    return result if isinstance(result, dict) else {"result": result}


def _for_model(result: dict) -> str:
    visible = {k: v for k, v in result.items() if not k.startswith("_")}
    if "_link" in result or "_buttons" in result:
        visible["shown_to_user"] = "a button is attached to your reply"
    if "_image" in result:
        visible["shown_to_user"] = "a picture is attached to your reply"
    return json.dumps(visible, default=str, ensure_ascii=False)


def _sticker(tool: str, arguments: str, result: dict) -> str:
    """Baaz turns up for milestones: a goal half done or reached, everyone settled up."""
    if tool == "add_to_goal":
        return goal_sticker(result, float(json.loads(arguments or "{}").get("amount", 0)))
    if tool == "settle_debt":
        debts = split.list_debts()
        if not debts["they_owe_you"] and not debts["you_owe"]:
            return "salute"
    return ""


NUMBER = re.compile(r"(\d+(?:[.,]\d+)*)\s*(k|K)?\b")


def _said_amount(text: str, amount: float) -> bool:
    """The logged amount is one the user actually typed (so a silent ✅ can't hide a misread)."""
    for digits, k in NUMBER.findall(text):
        try:
            value = float(digits.replace(",", "")) * (1000 if k else 1)
        except ValueError:
            continue
        if abs(value - amount) < 0.01:
            return True
    return False


# Messages that change something: an amount ("salary 60k"), or a word like paid / settle / save.
# Answering one of these without a tool call means nothing was saved, so we insist on a tool.
NEEDS_TOOL = re.compile(r"\d|\b(paid|pay|payed|settle[sd]?|back|wapas|lauta\w*|returned|add|log|set|save|move|"
                        r"delete|remove|undo)\b", re.I)


# A spend with more to it ("450 on food, how much is left?", "dinner 3000 split with Riya") needs
# the model's second turn; answering with just the ✅ would drop the rest.
MORE_TO_DO = re.compile(r"\?|\b(split|share[ds]?|each|owes?|how much|kitna|bacha)\b", re.I)


async def _ask(messages: list[dict], tool_choice: str):
    resp = await _client().chat.completions.create(model=core.OPENAI_MODEL, messages=messages, tools=SCHEMAS,
                                                   max_tokens=800, temperature=0.3, tool_choice=tool_choice)
    return resp.choices[0].message


async def _think(messages: list[dict], text: str = "", fast: bool = True) -> tuple[Reply, set[str]]:
    events: set[str] = set()
    link, buttons, png, sticker = None, [], None, ""
    for step in range(MAX_STEPS):
        msg = await _ask(messages, "none" if step == MAX_STEPS - 1 else "auto")
        if step == 0 and not msg.tool_calls and NEEDS_TOOL.search(text):
            # "salary 60k", "Arav paid me back": answering without a tool means nothing was saved.
            # Ask again, requiring a tool.
            msg = await _ask(messages, "required")
        if not msg.tool_calls:
            return Reply(whatsapp_format(msg.content or "Sorry, I didn't catch that."), buttons, link,
                         png=png, sticker=sticker), events

        messages.append(msg.model_dump(exclude_none=True))
        results = []
        for call in msg.tool_calls:
            result = await _call(call.function.name, call.function.arguments)
            results.append((call.function.name, result))
            if "error" not in result:
                if call.function.name in EVENTS:
                    events.add(EVENTS[call.function.name])
                if call.function.name == "add_income" and result.get("category") == "Salary":
                    events.add("salary")
                link = result.get("_link", link)
                buttons = result.get("_buttons", buttons)
                png = result.get("_image", png)
                # In a thread: checking for "everyone settled" queries the database.
                sticker = await asyncio.to_thread(_sticker, call.function.name, call.function.arguments, result) \
                    or sticker
            messages.append({"role": "tool", "tool_call_id": call.id, "content": _for_model(result)})

        # A plain "spent X on Y" needs no second model call.
        if fast and step == 0 and len(results) == 1 and results[0][0] == "add_expense" and "error" not in results[0][1]:
            return logged(results[0][1]), events
    return Reply("Sorry, that took too many steps. Try asking more simply?"), events


async def reply(text: str, image: tuple[bytes, str] | None = None, *, forwarded: bool = False,
                quiet_ok: bool = True) -> Reply:
    """Answer one message from the current user. quiet_ok lets a plain spend go out as just a ✅."""
    prompt = text or ("Here's a photo. If it's a bill or a payment screenshot, log it; if it's my holdings, "
                      "add them.")
    content = [{"type": "text", "text": f"[forwarded] {prompt}" if forwarded else prompt}]
    if image:
        data, mime = image
        content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(data).decode()}"}})
    system, history = await asyncio.gather(asyncio.to_thread(_system), asyncio.to_thread(profile.history))
    messages = [{"role": "system", "content": system}, *history, {"role": "user", "content": content}]

    answer, events = await _think(messages, text, fast=not forwarded and not MORE_TO_DO.search(text))
    nudge = await asyncio.to_thread(nudges.next_nudge, events)
    if answer.logged and not nudge and quiet_ok and not image and not forwarded and _said_amount(text, answer.logged):
        count = await asyncio.to_thread(spend.expense_count)
        if count > QUIET_AFTER:
            await asyncio.to_thread(profile.save_exchange, text, answer.text)
            if await asyncio.to_thread(nudges.once, "tip:quiet", "once"):
                answer.text += "\n\nFrom now on I'll just react ✅ to quick spends like this. Say *undo* to take one back."
                answer.react = "✅"
                return answer
            return Reply("", react="✅")
    if nudge:
        answer.text += "\n\n" + nudge.text
        if nudge.buttons:
            answer.buttons = answer.buttons[:1] + nudge.buttons[:2]   # keep Undo, add the nudge's choices
        if nudge.link:
            answer.then = Reply("👇", link=nudge.link)
    await asyncio.to_thread(profile.save_exchange, text or "[sent a photo]", answer.text)
    return answer


async def transcribe(audio: bytes, mime: str) -> str:
    """Voice note -> text (English, Hindi and Hinglish)."""
    ext = {"audio/ogg": "ogg", "audio/mpeg": "mp3", "audio/mp4": "m4a", "audio/aac": "aac", "audio/amr": "amr"}
    f = io.BytesIO(audio)
    f.name = f"voice.{ext.get(mime.split(';')[0], 'ogg')}"
    result = await _client().audio.transcriptions.create(model=TRANSCRIBE_MODEL, file=f)
    return result.text.strip()
