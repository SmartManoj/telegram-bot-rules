#!/usr/bin/env python3
"""teambot_ptb.py - one program that does the fixed steps of the sheet "Telegram rules for a team bot".

Built on the python-telegram-bot library. Install it first:  python3 -m pip install python-telegram-bot
Needs Python 3.10 or newer. The typing status needs macOS or Linux.

Token: put a line TELEGRAM_BOT_TOKEN=... in a file named .env (in the folder where you run the
program, or next to the program), or pass --env FILE, or set the environment variable.
The program never prints the token.

  teambot_ptb.py setup [CHAT]              check the Telegram setup (sheet section 5)
  teambot_ptb.py selftest CHAT             send, edit and delete one silent test message
  teambot_ptb.py listen [--once]           get messages: log, eyes reaction, typing status, one JSON line each
  teambot_ptb.py pending                   messages that still wait for an answer, oldest first
  teambot_ptb.py check FILE [--kind K]     check a draft against the sheet; nothing is sent
  teambot_ptb.py send CHAT FILE [--to ID ...] [--kind K] [--quote ID] [--silent] [--force] [--dry-run]
  teambot_ptb.py edit CHAT ID FILE --what TEXT [--kind K] [--caption] [--force] [--dry-run]
  teambot_ptb.py react CHAT ID [EMOJI]     for a message that needs no reply (default: thumbs-up)
  teambot_ptb.py delete CHAT ID --leak     delete a post that shows a key or a password
  teambot_ptb.py link CHAT ID              HTML for "my 19:49 message" with the time as a link
  teambot_ptb.py mention USER_ID NAME      HTML for a name link

A draft FILE holds Telegram HTML (<b>, <i>, <code>, <a href="...">). Use - to read it from standard input.
Kinds of post (--kind):
  reply   (default) 1 or 2 sentences, plus a list when there are 2 or more items
  status  a list with one item for each part, and the clock time of the next update
  long    first line = title; the rest goes into one collapsible quote

send --to ID says which message the post answers. The program then quotes that message only when it
is not the newest one, takes the eyes off it, and refuses a second answer to the same message.

Chat command /sync: `listen` handles it. The program runs git pull in its own folder (the newest rules
and program) and posts the result. It works only in a private chat with an admin: put the admin's
Telegram user id in .env as TEAMBOT_ADMIN_ID=... (`listen` shows the id of a sender as from_id).

Options for every command: --env FILE, --state DIR (log and other state), --tz ZONE (for example Asia/Kolkata).
"""
import argparse, asyncio, datetime, html, json, logging, os, re, signal, subprocess, sys, time

if sys.version_info < (3, 10):
    sys.exit("This program needs Python 3.10 or newer. The newest python-telegram-bot needs it too.")

try:
    import telegram
    from telegram import Bot, LinkPreviewOptions, ReactionTypeEmoji, ReplyParameters
    from telegram.constants import ChatAction
    from telegram.error import BadRequest, Conflict, Forbidden, InvalidToken, RetryAfter, TelegramError
    from telegram.ext import ApplicationBuilder, MessageHandler, filters
    from telegram.request import HTTPXRequest
except ImportError:
    sys.exit("This program needs the python-telegram-bot library. Install it:  python3 -m pip install python-telegram-bot")

for _name in ("httpx", "httpcore", "telegram"):      # these loggers can print the address of a call, and it holds the token
    logging.getLogger(_name).setLevel(logging.CRITICAL)

EYES, THUMB = "\U0001F440", "\U0001F44D"
TYPING_EVERY, TYPING_MAX = 4, 1200       # seconds; Telegram clears the typing status after 5 seconds
ANSWER_WITHIN = 5 * 60                   # sheet: answer a teammate's question within 5 minutes
MAX_WORDS, MAX_REPLY_SENTENCES = 25, 2   # sheet: at most 25 words in a sentence; a reply has 1 or 2 sentences
MIN_GAP = 3                              # seconds between two posts in one chat (loop guard)
BOT_REPLY_MAX, BOT_REPLY_WINDOW = 5, 600 # at most 5 replies to other bots in 10 minutes (loop guard)
LIMIT, CAPTION_LIMIT = 4096, 1024        # Telegram limits, counted after the formatting marks are removed
CFG = {}


# ---------------------------------------------------------------- basics

def load_env(path):
    here = os.path.dirname(os.path.abspath(__file__))
    if path is None:
        path = next((p for p in (".env", os.path.join(here, ".env")) if os.path.exists(p)), None)
    env = dict(os.environ)
    if path:
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env, path


def chat_ref(chat):
    """A chat id as a number when it is one, else as given (@name)."""
    s = str(chat)
    return int(s) if re.fullmatch(r"-?\d+", s) else s


def new_request():
    return HTTPXRequest(connect_timeout=15, read_timeout=30, write_timeout=30, pool_timeout=10)


def clean(e):
    """Error text without the token (the library puts the token into some error messages)."""
    return ("%s: %s" % (type(e).__name__, e)).replace(CFG.get("token") or "\0", "[token]")


def call(fn):
    """Run Bot API calls through python-telegram-bot. fn gets the Bot and returns an awaitable.
    Returns (ok, result or error text). Never raises and never shows the token."""
    if not CFG.get("token"):
        return False, "no TELEGRAM_BOT_TOKEN found (put it in .env, pass --env FILE, or set the environment variable)"

    async def go():
        async with Bot(CFG["token"], request=new_request()) as bot:
            return await fn(bot)
    try:
        return True, asyncio.run(go())
    except TelegramError as e:
        return False, clean(e)
    except Exception as e:
        return False, type(e).__name__


def clock(ts=None):
    """(HH:MM, zone name) in the team's time zone, for now or for a Unix time. Always read from the computer's clock."""
    tz = CFG.get("tz")
    if ts is None:
        d = datetime.datetime.now(tz) if tz else datetime.datetime.now().astimezone()
    else:
        d = datetime.datetime.fromtimestamp(ts, tz) if tz else datetime.datetime.fromtimestamp(ts).astimezone()
    return d.strftime("%H:%M"), (d.tzname() or "")


def state(name):
    return os.path.join(CFG["state"], name)


def read_small(path, default=""):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return default


def log_add(entry):
    entry.setdefault("logged", int(time.time()))
    with open(state("log.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def log_read():
    out = []
    try:
        with open(state("log.jsonl"), encoding="utf-8") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        pass
    return out


def same_chat(e, chat):
    return str(e.get("chat_id")) == str(chat)


def esc(s):
    return html.escape(str(s), quote=False)


def read_draft(path):
    text = sys.stdin.read() if path == "-" else open(path, encoding="utf-8").read()
    return text.strip()


def formats(msg):
    kinds = {}
    for e in (getattr(msg, "entities", None) or getattr(msg, "caption_entities", None) or ()):
        k = str(getattr(e.type, "value", e.type))
        kinds[k] = kinds.get(k, 0) + 1
    return ", ".join("%s x%d" % kv for kv in sorted(kinds.items())) or "none"


# ---------------------------------------------------------------- typing status

def _pidfile(chat):
    return state("typing_%s.pid" % re.sub(r"[^0-9A-Za-z_-]", "_", str(chat)))


def _typing_pid(chat):
    """pid of the live typing loop for this chat, or None."""
    try:
        pid = int(read_small(_pidfile(chat)).split()[0])
        cmd = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=5).stdout
        return pid if "_typing" in cmd else None
    except Exception:
        return None


def typing_start(chat, max_secs=TYPING_MAX):
    """Start a separate small process that sends the typing status every 4 seconds. True when it runs."""
    if _typing_pid(chat):
        return True
    try:
        cmd = [sys.executable, os.path.abspath(__file__), "_typing", str(chat), str(max_secs), "--state", CFG["state"]]
        if CFG.get("env_path"):
            cmd += ["--env", os.path.abspath(CFG["env_path"])]
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, close_fds=True)
        return True
    except Exception:
        return False


def typing_stop(chat):
    pid = _typing_pid(chat)
    try:
        os.remove(_pidfile(chat))      # the loop also stops by itself when its pid file is gone
    except OSError:
        pass
    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        for _ in range(30):            # wait up to 3 s, so that no typing status shows after the post
            if _typing_pid(chat) != pid and not _alive(pid):
                break
            time.sleep(0.1)
    return bool(pid)


def _alive(pid):
    try:
        cmd = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=5).stdout
        return "_typing" in cmd
    except Exception:
        return False


def typing_run(chat, max_secs):
    me = os.getpid()
    with open(_pidfile(chat), "w") as f:
        f.write("%d\n" % me)

    async def loop():
        end = time.time() + max_secs
        async with Bot(CFG["token"], request=new_request()) as bot:
            while time.time() < end and read_small(_pidfile(chat)).split()[:1] == [str(me)]:
                pause = TYPING_EVERY
                try:
                    await bot.send_chat_action(chat_id=chat_ref(chat), action=ChatAction.TYPING)
                except RetryAfter:
                    pause = 30              # Telegram asked the bot to slow down
                except (BadRequest, Forbidden, InvalidToken):
                    break                   # chat or token not usable: give up quietly
                except TelegramError:
                    pass                    # a failed status must never block the answer
                await asyncio.sleep(pause)
    try:
        if CFG.get("token"):
            asyncio.run(loop())
    except Exception:
        pass
    if read_small(_pidfile(chat)).split()[:1] == [str(me)]:
        try:
            os.remove(_pidfile(chat))
        except OSError:
            pass


# ---------------------------------------------------------------- checks of a draft

ALLOWED_TAGS = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "span", "tg-spoiler", "a", "code", "pre",
                "blockquote", "tg-emoji", "tg-time"}
TAG_RE = re.compile(r"<(/?)([A-Za-z][A-Za-z0-9-]*)((?:\s[^<>]*)?)>")
CODE_RE = re.compile(r"(?is)<pre\b[^>]*>.*?</pre>|<code\b[^>]*>.*?</code>")
ITEM_RE = re.compile(r"^\s*(?:[\u2022\u25E6\u2023*\-\u2013]|\d{1,2}[.)])\s+")
ABBR_RE = re.compile(r"\b(?:e\.g|i\.e|etc|vs|a\.m|p\.m|No|Mr|Mrs|Ms|Dr)\.", re.I)
TIME_RE = re.compile(r"(?<![\d:])([01]?\d|2[0-3]):[0-5]\d(?![\d:])")
SECRETS = [
    ("a Telegram bot token", r"\b\d{6,12}:[A-Za-z0-9_-]{30,}"),
    ("an API key", r"\b(?:sk|pk|rk)[-_][A-Za-z0-9_-]{20,}|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{30,}"
                   r"|\bxox[abprs]-[A-Za-z0-9-]{10,}|\bAIza[0-9A-Za-z_-]{30,}"),
    ("a private key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    ("a password or a key", r"(?i)\b(?:password|passwd|pwd|passphrase|secret|api[ _-]?key|access[ _-]?key|token)\b\s*[:=]\s*(?=\S*\d)\S{6,}"),
]
PERSONAL = [
    ("an email address", r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}"),
    ("a phone number", r"(?<![\w.])\+\d[\d\s().-]{7,18}\d\b"),
    ("a long number (a phone number or an account number?)", r"(?<![\w.,:/=+-])\d{10,19}(?!\w)"),
]


def visible(t, code_as=None):
    """The text a reader sees: tags removed. With code_as, each code part is replaced by that word."""
    if code_as is not None:
        t = CODE_RE.sub(code_as, t)
    return html.unescape(TAG_RE.sub("", t))


def utf16(s):
    return len(s.encode("utf-16-le")) // 2


def html_problems(t):
    probs, stack = [], []
    for m in TAG_RE.finditer(t):
        close, name = m.group(1), m.group(2).lower()
        if name not in ALLOWED_TAGS:
            probs.append("Telegram does not support the tag <%s>" % name)
        elif not close:
            stack.append(name)
        elif not stack or stack[-1] != name:
            probs.append("the tag </%s> closes nothing, or the tags are in the wrong order" % name)
        else:
            stack.pop()
    if stack:
        probs.append("tag not closed: <%s>" % stack[-1])
    if "<" in TAG_RE.sub("", t):
        probs.append('a "<" outside a tag: write it as &lt;')
    return probs


def split_sentences(text):
    """(sentences outside lists, sentences inside list items, number of list items).
    A sentence ends at . ! ? or at the end of a line."""
    sents, item_sents, n_items = [], [], 0
    for line in text.split("\n"):
        if not re.search(r"\w", line):
            continue
        is_item = bool(ITEM_RE.match(line))
        body = ABBR_RE.sub(lambda m: m.group(0).replace(".", "\u2024"), ITEM_RE.sub("", line).strip())
        parts = [p.strip().replace("\u2024", ".") for p in re.split(r"(?<=[.!?])\s+", body) if re.search(r"\w", p)]
        if is_item:
            n_items += 1
            item_sents += parts
        else:
            sents += parts
    return sents, item_sents, n_items


def words(s):
    return len(re.findall(r"\S*\w\S*", s))


def analyse(text, kind, limit=LIMIT, last_status=None):
    """Check a draft against the rules that a program can check. Returns must-fix items, look-again items and counts."""
    must, look = [], []
    must += html_problems(text)
    for name, rx in SECRETS:                       # in the whole draft, link targets included
        if re.search(rx, text):
            must.append("the draft shows %s: never post it" % name)
    seen = visible(text)
    for name, rx in PERSONAL:                      # in the text that a reader sees
        if re.search(rx, seen):
            must.append("the draft shows %s: never post it" % name)
    plain = visible(text, code_as=" CODE ")
    slash = sorted(set(re.findall(r"(?<![\w/:.])/[A-Za-z0-9_]{1,32}", plain)))
    if slash:
        must.append("%s can show as a bot command, and one tap sends it: put paths and commands in <code>" % ", ".join(slash))
    if "\u2014" in plain:
        must.append("the draft has an em dash: use a period, a comma, a colon or parentheses")
    sents, item_sents, n_items = split_sentences(plain)
    longest = 0
    for s in sents + item_sents:
        n = words(s)
        longest = max(longest, n)
        if n > MAX_WORDS:
            must.append('a sentence has %d words (at most %d): "%s ..."' % (n, MAX_WORDS, s[:60]))
    final = visible(build(text, kind))
    if utf16(final) > limit:
        must.append("the post has %d characters; Telegram takes at most %d" % (utf16(final), limit))
    times = sorted(set(m.group(0) for m in TIME_RE.finditer(seen)))
    if kind == "reply" and len(sents) > MAX_REPLY_SENTENCES:
        must.append("a reply has 1 or 2 sentences besides its list (this has %d): shorten it, or send it with --kind long"
                    % len(sents))
    if kind == "status":
        if n_items < 2:
            must.append("a status is a list with one item for each part: main numbers, what changed, what comes next, next update")
        if not times:
            must.append("a status gives the clock time of the next update")
        norm = lambda t: re.sub(r"\s+", " ", TIME_RE.sub("", t)).strip().lower()
        if last_status is not None and norm(last_status) == norm(seen):
            must.append('same as the last status: if nothing changed, say so in one line and give the time of the next update')
    if kind == "long":
        if "\n" not in text.strip():
            must.append("a long post needs a title line and then the text")
        if re.search(r"(?i)<blockquote", text):
            must.append("a long post goes into one collapsible quote, so the draft itself must not hold a quote")
    if n_items == 1:
        look.append("a list has 2 or more items; write a single item as a sentence")
    if kind == "reply":
        nums = re.findall(r"(?<![\w:.,])\d[\d.,]*(?![\w:])", " ".join(sents))
        if len(nums) > 1:
            look.append("a reply carries one key number (this has %d outside its list)" % len(nums))
    if re.search(r"(?i)\b(?:can|could)\s+(?:you|u)\b", plain):
        look.append('write a request as "would you ...", not "can you ..." or "could you ..."')
    if (re.search(r"(?i)\b(?:it(?:['\u2019]| i)s worth noting|generally speaking|happy to help|i(?:['\u2019]d| would) be happy to)\b", plain)
            or re.match(r"(?i)\s*let me\b", plain)):
        look.append('leave out hedges ("It\'s worth noting that") and filler openers ("Let me ...", "I\'d be happy to help")')
    if re.match(r"(?i)\s*(hi|hello|hey|thanks|thank you|good (morning|afternoon|evening))\b", plain):
        look.append("start with the point: no greeting and no thanks first")
    if re.search(r"(?<![\w.@])@[A-Za-z]\w{3,}", plain):
        look.append("call people by their real name; when a person must act, use a name link (teambot_ptb.py mention)")
    if not times and re.search(r"(?i)\b(soon|shortly|later|in a bit|in a moment|in a few minutes|asap|tomorrow|tonight|next week)\b", plain):
        look.append('give the follow-up a clock time ("next update at 05:00")')
    if re.search(r"\b[\w-]+\.(?:py|js|json|csv|txt|md|sh|log|pdf|xlsx|ya?ml)\b|\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b", plain):
        look.append("leave out internal names (file names, hashes, job numbers), unless the reader asked for them")
    if re.search(r"&(?!(?:lt|gt|amp|quot|#\d+|#x[0-9a-fA-F]+);)", TAG_RE.sub("", text)):
        look.append('write "&" as &amp;')
    must = list(dict.fromkeys(must))               # the same finding only once
    return {"must": must, "look": look, "times": times,
            "stats": (len(sents), n_items, longest, utf16(final), limit)}


def report(rep, kind):
    hhmm, tz = clock()
    print("clock: %s %s | kind: %s | %d sentence(s) and %d list item(s) | longest sentence: %d words | %d of %d characters"
          % ((hhmm, tz, kind) + rep["stats"]))
    if rep["times"]:
        print("times in the draft: %s (compare them with the clock)" % ", ".join(rep["times"]))
    for m in rep["must"]:
        print("MUST FIX    " + m)
    for m in rep["look"]:
        print("look again  " + m)
    if not rep["must"] and not rep["look"]:
        print("OK: no rule broken that a program can check.")
    print('Not checked by a program: answer first, active voice, idioms, grammar, the comma before "and", "but" or "so", '
          "the exact source, each number at its source.")


def build(text, kind, edit_line=None):
    """The final HTML of a post. A long post becomes a bold title and one collapsible quote.
    The edit line stays outside the quote, so that a reader sees it while the quote is closed."""
    if kind == "long":
        head, _, rest = text.strip().partition("\n")
        if not re.search(r"(?i)<(b|strong)>", head):
            head = "<b>%s</b>" % head.strip()
        out = head + "\n<blockquote expandable>" + rest.strip() + "</blockquote>"
    else:
        out = text.strip()
    if edit_line:
        out += ("\n" if kind == "long" else "\n\n") + "<i>%s</i>" % esc(edit_line)
    return out


# ---------------------------------------------------------------- reading messages

def rich_text(t):
    if t is None:
        return ""
    if isinstance(t, str):
        return t
    if isinstance(t, list):
        return "".join(rich_text(x) for x in t)
    if isinstance(t, dict):
        return rich_text(t.get("text") if "text" in t else t.get("texts"))
    return str(t)


def rich_lines(blocks, depth=0):
    """Plain text of a rich message (headings, lists, quotes, collapsible blocks), one line for each block."""
    out, pad = [], "  " * depth
    for b in blocks or []:
        if not isinstance(b, dict):
            continue
        if b.get("summary") is not None:
            out.append(pad + rich_text(b["summary"]))
        if b.get("text") is not None:
            out.append(pad + rich_text(b["text"]))
        for it in b.get("items") or []:
            sub = rich_lines((it or {}).get("blocks"), depth + 1)
            if sub:
                sub[0] = pad + "\u2022 " + sub[0].strip()
            out += sub
        out += rich_lines(b.get("blocks"), depth + 1)
    return out


SERVICE = ("new_chat_members", "left_chat_member", "new_chat_title", "new_chat_photo", "delete_chat_photo",
           "group_chat_created", "supergroup_chat_created", "channel_chat_created", "pinned_message",
           "message_auto_delete_timer_changed", "migrate_to_chat_id", "migrate_from_chat_id", "forum_topic_created",
           "forum_topic_edited", "forum_topic_closed", "forum_topic_reopened", "video_chat_scheduled",
           "video_chat_started", "video_chat_ended", "video_chat_participants_invited", "boost_added", "chat_background_set")
MEDIA = ("photo", "document", "voice", "audio", "video", "video_note", "animation", "sticker", "location", "contact", "poll")
BASE = ("message_id", "from", "chat", "date", "edit_date", "reply_to_message", "sender_chat", "message_thread_id",
        "text", "caption", "entities", "caption_entities", "quote", "forward_origin", "link_preview_options")


def forward_from(origin):
    """Who sent a forwarded message first. The sheet says: log the original sender of every forwarded message."""
    if not origin:
        return None
    user, chat = origin.get("sender_user") or {}, origin.get("sender_chat") or origin.get("chat") or {}
    name = (" ".join(x for x in (user.get("first_name"), user.get("last_name")) if x)
            or origin.get("sender_user_name") or chat.get("title") or origin.get("author_signature"))
    return {"type": origin.get("type"), "name": name or None, "id": user.get("id") or chat.get("id"),
            "username": user.get("username") or chat.get("username"), "is_bot": bool(user.get("is_bot")),
            "date": origin.get("date")}


def normalise(u, m):
    """One log entry for an incoming message, or None for a service event (a join, a rename, a pin ...)."""
    if any(m.get(k) for k in SERVICE):
        return None
    chat, frm, rep = m.get("chat") or {}, m.get("from") or {}, m.get("reply_to_message") or {}
    text = m.get("text") or m.get("caption")
    other = {k: v for k, v in m.items()                               # kinds this program does not know: keep, never drop
             if k not in BASE and k not in MEDIA and k not in SERVICE and v not in (None, False, [], {})}
    if not text and isinstance(m.get("rich_message"), dict):
        text = "\n".join(rich_lines(m["rich_message"].get("blocks"))) or None
    return {"dir": "in", "update_id": u.get("update_id"), "edited": "edited_message" in u, "date": m.get("date"),
            "chat_id": chat.get("id"), "chat_type": chat.get("type"), "chat_title": chat.get("title"),
            "from_id": frm.get("id"), "from_name": " ".join(x for x in (frm.get("first_name"), frm.get("last_name")) if x),
            "from_username": frm.get("username"), "from_is_bot": bool(frm.get("is_bot")),
            "message_id": m.get("message_id"), "text": text, "attachments": [k for k in MEDIA if m.get(k)],
            "reply_to_message_id": rep.get("message_id"), "quote": (m.get("quote") or {}).get("text"),
            "forwarded": bool(m.get("forward_origin")), "forward_from": forward_from(m.get("forward_origin")),
            "entities": [{k: e.get(k) for k in ("type", "offset", "length", "url") if e.get(k) is not None}
                         for e in (m.get("entities") or m.get("caption_entities") or [])],
            "other": other or None}


# ---------------------------------------------------------------- the chat command /sync

SYNC_RE = re.compile(r"(?i)/sync(?:@(\w+))?(?:\s|$)")
RULES, PROGRAM = "TELEGRAM-RULES.md", os.path.basename(__file__)
SYNC_ERRORS = (
    (r"would be overwritten|commit your changes or stash", "local changes block the update"),
    (r"not possible to fast-forward|diverg", "the local copy has commits of its own"),
    (r"could not resolve host|unable to access|failed to connect|could not read from remote|no tracking information"
     r"|does not appear to be a git repository|connection (?:timed out|refused|reset)", "git cannot reach the source of the rules"),
)


def sync_request(o, bot_username):
    """None when the message is not the command /sync for this bot. Else "run", or the reason why the program refuses."""
    m = SYNC_RE.match((o.get("text") or "").strip())
    if not m or (m.group(1) and m.group(1).lower() != (bot_username or "").lower()):
        return None
    if o.get("edited"):
        return "an edited message does not start a sync"
    if not CFG.get("admins"):
        return "no admin is set: put TEAMBOT_ADMIN_ID=<user id> in .env"
    if o.get("chat_type") != "private" or o.get("from_id") not in CFG["admins"]:
        return "the command works only in a private chat with the admin"
    return "run"


def git(args, folder, timeout=60):
    """(exit code, output) of one git command. Git cannot ask for a password here, and the output shows none.
    The exit code is None when git did not run to its end. The output then says why, in words for the chat."""
    try:
        p = subprocess.run(["git"] + args, cwd=folder, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
                           stdin=subprocess.DEVNULL, env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    except FileNotFoundError:
        return None, "git is not installed"
    except subprocess.TimeoutExpired:
        return None, "git did not answer in %d seconds" % timeout
    except OSError:
        return None, "git did not start"
    return p.returncode, re.sub(r"(://)[^/@\s]+@", r"\1", (p.stdout + "\n" + p.stderr).strip())


def sync_now(folder):
    """Get the newest rules and program: git pull in the folder of the program. It only moves forward (no merge).
    Returns ok, changed (the files), and after a failure: detail (the reason, in words for the chat) and git (what git said)."""
    code, old = git(["rev-parse", "HEAD"], folder)
    if code != 0:
        return {"ok": False, "changed": [], "git": old[:300],
                "detail": old if code is None else "the folder of the program is not a copy from git"}
    code, out = git(["pull", "--ff-only", "--no-rebase"], folder)
    if code != 0:
        why = out if code is None else next((w for rx, w in SYNC_ERRORS if re.search(rx, out, re.I)), "git pull gave an error")
        return {"ok": False, "changed": [], "git": out[:300], "detail": why}
    new = git(["rev-parse", "HEAD"], folder)[1]
    changed = [] if new == old else [f for f in git(["diff", "--name-only", old, new], folder)[1].split("\n") if f]
    return {"ok": True, "changed": changed, "from": old[:7], "to": new[:7]}


def sync_reply(res):
    """The post for the admin: short, and with no file names."""
    if not res["ok"]:
        return "Sync failed: %s." % res["detail"]
    names = [os.path.basename(f) for f in res["changed"]]
    if not names:
        return "Sync done: no change."
    what = " and ".join(w for w, f in (("the rules", RULES), ("the program", PROGRAM)) if f in names) or "other files"
    return "Sync done: %s changed.%s" % (what, " The new program runs after the next start of the listener." if PROGRAM in names else "")


async def sync_answer(o, bot, folder=None):
    """The program answers /sync itself: it runs the sync and posts the result. Adds "sync" and "note" to the entry o."""
    try:
        await bot.send_chat_action(chat_id=o["chat_id"], action=ChatAction.TYPING)
    except TelegramError:
        pass                                              # a failed status must never block the answer
    res = await asyncio.to_thread(sync_now, folder or os.path.dirname(os.path.abspath(__file__)))
    text = sync_reply(res)
    try:
        sent = await bot.send_message(chat_id=o["chat_id"], text=text)
        log_add({"dir": "out", "chat_id": o["chat_id"], "chat_type": o["chat_type"], "message_id": sent.message_id,
                 "date": int(sent.date.timestamp()), "text": text, "kind": "reply", "answers": [o["message_id"]], "to_bot": False})
        res["posted"] = text
    except TelegramError as e:
        res["posted"], res["post_error"] = None, clean(e)
    names = [os.path.basename(f) for f in res["changed"]]
    o["sync"] = res
    o["note"] = (("the program answered this message itself: do not answer it." if res["posted"]
                  else "the program could not post the result of the sync: tell the admin.")
                 + (" The rules changed: read %s again." % RULES if RULES in names else "")
                 + (" The program changed: start `listen` again to use it." if PROGRAM in names else ""))


# ---------------------------------------------------------------- commands

def cmd_listen(a):
    if hasattr(signal, "SIGCHLD"):
        signal.signal(signal.SIGCHLD, signal.SIG_IGN)     # typing loops started here leave no dead processes
    emit = lambda o: print(json.dumps(o, ensure_ascii=False), flush=True)
    if not CFG.get("token"):
        emit({"listener": "stopped", "reason": "bot token missing"})
        sys.exit(2)
    last_poll = float(read_small(state("last_poll"), "0") or 0)
    if last_poll and time.time() - last_poll > 24 * 3600:
        emit({"note": "offline for %d hours. Telegram keeps messages for a bot for 24 hours, so some may be lost: say so."
                      % ((time.time() - last_poll) // 3600)})
    stopped = {}

    def touch():
        with open(state("last_poll"), "w") as f:
            f.write(str(time.time()))

    async def on_message(update, context):
        m = update.effective_message
        o = normalise(update.to_dict(), m.to_dict()) if m else None
        touch()
        if o is None:
            return
        log_add(dict(o))
        want = sync_request(o, context.bot.username)
        if want == "run":
            await sync_answer(o, context.bot)             # /sync from the admin in a private chat: the program answers itself
        elif want:
            o["sync"] = {"ok": False, "detail": want}     # refused: the message goes on as a normal message
        if want != "run" and not o["from_is_bot"]:
            try:
                await context.bot.set_message_reaction(chat_id=o["chat_id"], message_id=o["message_id"],
                                                       reaction=[ReactionTypeEmoji(EYES)])
                o["reacted"] = True
            except TelegramError:
                o["reacted"] = False
            o["typing"] = typing_start(o["chat_id"])
        if want != "run" and o.get("date") and time.time() - o["date"] > ANSWER_WITHIN:
            o["late"] = "this message waited while the bot was offline: say so in one line, then answer the oldest question first"
        emit(o)
        if a.once:
            context.application.stop_running()            # messages already fetched are still handled before the exit

    async def on_error(update, context):
        if isinstance(context.error, (Conflict, InvalidToken, Forbidden)):
            stopped["reason"] = ("another program reads this bot, or a webhook is set" if isinstance(context.error, Conflict)
                                 else clean(context.error))
            context.application.stop_running()

    async def post_init(app):
        touch()
        loop = asyncio.get_running_loop()

        async def beat():
            while True:
                await asyncio.sleep(60)
                touch()
        app.bot_data["beat"] = loop.create_task(beat())
        if a.max_seconds:
            loop.call_later(a.max_seconds, app.stop_running)

    async def post_stop(app):
        if app.bot_data.get("beat"):
            app.bot_data["beat"].cancel()
        touch()

    try:
        app = (ApplicationBuilder().token(CFG["token"]).request(new_request()).get_updates_request(new_request())
               .post_init(post_init).post_stop(post_stop).build())
        app.add_handler(MessageHandler(filters.UpdateType.MESSAGES, on_message))
        app.add_error_handler(on_error)
        app.run_polling(timeout=30)                        # the listener of python-telegram-bot; Ctrl+C stops it cleanly
    except TelegramError as e:
        stopped["reason"] = clean(e)
    if stopped:
        emit({"listener": "stopped", "reason": stopped["reason"]})
        sys.exit(2)


def cmd_pending(a):
    log, done, rows = log_read(), set(), {}
    for e in log:
        if e.get("dir") == "out":
            done |= {(str(e.get("chat_id")), i) for i in e.get("answers") or []}
        elif e.get("dir") == "react":
            done.add((str(e.get("chat_id")), e.get("message_id")))
    for e in log:
        if e.get("dir") != "in" or e.get("from_is_bot"):
            continue
        key = (str(e.get("chat_id")), e.get("message_id"))
        if key in rows:
            rows[key]["text"] = e.get("text")          # an edited message: keep the first time, show the new text
        elif key not in done:
            rows[key] = dict(e)
    rows = sorted((r for k, r in rows.items() if k not in done), key=lambda r: r.get("date") or 0)
    if not rows:
        print("Nothing waits for an answer.")
        return
    print("%d message(s) wait for an answer, oldest first (limit: %d minutes):" % (len(rows), ANSWER_WITHIN // 60))
    for r in rows:
        mins = int((time.time() - (r.get("date") or time.time())) // 60)
        first = (r.get("forward_from") or {}).get("name")       # a forward: show who sent the message first
        text = ("[forward from %s] " % first if first else "") + (r.get("text") or "(no text)")
        print("%s chat %s | message %s | %s | %s | waiting %d min | %s"
              % ("LATE" if mins * 60 > ANSWER_WITHIN else "    ", r.get("chat_id"), r.get("message_id"), clock(r.get("date"))[0],
                 r.get("from_name") or r.get("from_id"), mins, text.replace("\n", " ")[:70]))


def last_status_text(log, chat):
    for e in reversed(log):
        if e.get("dir") == "out" and e.get("kind") == "status" and same_chat(e, chat):
            return e.get("text")
    return None


def cmd_check(a):
    rep = analyse(read_draft(a.file), a.kind)
    report(rep, a.kind)
    sys.exit(2 if rep["must"] else 0)


def cmd_send(a):
    text, log = read_draft(a.file), log_read()
    rep = analyse(text, a.kind, last_status=last_status_text(log, a.chat) if a.kind == "status" else None)
    report(rep, a.kind)
    if rep["must"] and not a.force:
        sys.exit("NOT SENT: fix the MUST FIX items (or pass --force).")
    to = a.to or []
    chat_log = [e for e in log if same_chat(e, a.chat)]
    answered = {i for e in chat_log if e.get("dir") == "out" for i in e.get("answers") or []}
    twice = [i for i in to if i in answered]
    if twice and not a.force:
        sys.exit("NOT SENT: message %s already has an answer. Do not answer the same message twice (or pass --force)." % twice[0])
    incoming = {e.get("message_id"): e for e in chat_log if e.get("dir") == "in"}
    to_bot = any((incoming.get(i) or {}).get("from_is_bot") for i in to)
    if to_bot and not a.force:
        recent = [e for e in log if e.get("dir") == "out" and e.get("to_bot") and time.time() - (e.get("date") or 0) < BOT_REPLY_WINDOW]
        if len(recent) >= BOT_REPLY_MAX:
            sys.exit("NOT SENT: %d replies to bots in the last %d minutes. This looks like a reply loop between bots."
                     % (len(recent), BOT_REPLY_WINDOW // 60))
    newest = max([e.get("message_id") or 0 for e in chat_log if e.get("dir") in ("in", "out")] or [0])
    quote = a.quote or (max(to) if to and max(to) < newest else None)   # quote only a message that is not the newest one
    body = build(text, a.kind)
    shown = {"chat_id": a.chat, "text": body, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}
    kw = dict(chat_id=chat_ref(a.chat), text=body, parse_mode="HTML", link_preview_options=LinkPreviewOptions(is_disabled=True))
    if quote:
        shown["reply_parameters"] = {"message_id": quote, "allow_sending_without_reply": True}
        kw["reply_parameters"] = ReplyParameters(message_id=quote, allow_sending_without_reply=True)
    if a.silent:
        shown["disable_notification"] = kw["disable_notification"] = True
    if a.dry_run:
        print("DRY RUN, nothing sent. send_message would get:")
        print(json.dumps(shown, ensure_ascii=False, indent=1))
        return
    last_out = max([e.get("date") or 0 for e in chat_log if e.get("dir") == "out"] or [0])
    if 0 < MIN_GAP - (time.time() - last_out) <= MIN_GAP:
        time.sleep(MIN_GAP - (time.time() - last_out))
    typing_stop(a.chat)                               # before the post, so that no typing status shows after it
    ok, res = call(lambda bot: bot.send_message(**kw))
    if not ok:
        if to:
            typing_start(a.chat)
        sys.exit("NOT SENT: %s" % res)
    log_add({"dir": "out", "chat_id": res.chat.id, "chat_type": str(getattr(res.chat.type, "value", res.chat.type)),
             "message_id": res.message_id, "date": int(res.date.timestamp()), "text": visible(body), "kind": a.kind,
             "answers": to, "to_bot": to_bot})
    print("sent | message %s | %s | formatting: %s"
          % (res.message_id, ("as a reply to message %s" % quote) if quote else "as a normal post", formats(res)))

    async def eyes_off(bot):
        rows = []
        for i in to:
            try:
                await bot.set_message_reaction(chat_id=chat_ref(a.chat), message_id=i, reaction=[])
                rows.append((i, "ok"))
            except TelegramError as e:
                rows.append((i, clean(e)))
        return rows
    if to:
        ok, rows = call(eyes_off)
        for i, r in (rows if ok else [(i, rows) for i in to]):
            print("eyes off message %s: %s" % (i, r))


def cmd_edit(a):
    lines = read_draft(a.file).split("\n")
    if len(lines) > 1 and re.match(r"\s*Edited \d{1,2}:\d{2}\b", visible(lines[-1])):
        lines = lines[:-1]                            # an old edit line: only the last edit is shown
    text = "\n".join(lines).strip()
    rep = analyse(text, a.kind, limit=CAPTION_LIMIT if a.caption else LIMIT)
    report(rep, a.kind)
    hard = [m for m in rep["must"] if "1 or 2 sentences" not in m]   # an edit keeps the length that the post had
    if hard and not a.force:
        sys.exit("NOT EDITED: fix the MUST FIX items (or pass --force).")
    hhmm, tz = clock()                                # the clock is read here, never typed by hand
    what = a.what.strip().rstrip(".")
    body = build(text, a.kind, edit_line="Edited %s%s: %s." % (hhmm, (" " + tz) if tz else "", what))
    chat = chat_ref(a.chat)
    if a.caption:
        method, shown = "edit_message_caption", {"chat_id": a.chat, "message_id": a.id, "caption": body, "parse_mode": "HTML"}
        fn = lambda bot: bot.edit_message_caption(chat_id=chat, message_id=a.id, caption=body, parse_mode="HTML")
    else:
        method, shown = "edit_message_text", {"chat_id": a.chat, "message_id": a.id, "text": body, "parse_mode": "HTML",
                                              "link_preview_options": {"is_disabled": True}}
        fn = lambda bot: bot.edit_message_text(text=body, chat_id=chat, message_id=a.id, parse_mode="HTML",
                                               link_preview_options=LinkPreviewOptions(is_disabled=True))
    if a.dry_run:
        print("DRY RUN, nothing edited. %s would get:" % method)
        print(json.dumps(shown, ensure_ascii=False, indent=1))
        return
    ok, res = call(fn)
    if not ok:
        sys.exit("NOT EDITED: %s" % res)
    log_add({"dir": "edit", "chat_id": a.chat, "message_id": a.id, "date": int(time.time()), "text": visible(body), "what": what})
    print("edited message %s | last line: Edited %s%s: %s. | formatting: %s"
          % (a.id, hhmm, (" " + tz) if tz else "", what, formats(res)))


def cmd_react(a):
    emoji = "" if a.clear else (a.emoji or THUMB)
    typing_stop(a.chat)
    ok, res = call(lambda bot: bot.set_message_reaction(chat_id=chat_ref(a.chat), message_id=a.id,
                                                        reaction=[ReactionTypeEmoji(emoji)] if emoji else []))
    if not ok:
        sys.exit("reaction failed: %s" % res)
    if emoji:
        log_add({"dir": "react", "chat_id": a.chat, "message_id": a.id, "date": int(time.time()), "emoji": emoji})
    print("reaction %s on message %s" % ("set" if emoji else "removed", a.id))


def cmd_delete(a):
    if not (a.leak or a.unseen):
        sys.exit("refused: do not delete a message that someone may have seen. Edit a small mistake, or send a correction.\n"
                 "Two cases are allowed: --leak (the post shows a key or a password) and --unseen (nobody can have seen it).")
    ok, res = call(lambda bot: bot.delete_message(chat_id=chat_ref(a.chat), message_id=a.id))
    if not ok:
        sys.exit("NOT DELETED: %s (a bot can delete a message only in the first 48 hours)" % res)
    log_add({"dir": "delete", "chat_id": a.chat, "message_id": a.id, "date": int(time.time()), "why": "leak" if a.leak else "unseen"})
    print("deleted message %s" % a.id)
    if a.leak:
        print("Now change the key or the password. The old one is not safe any more.")


def cmd_link(a):
    e = next((e for e in reversed(log_read()) if same_chat(e, a.chat) and e.get("message_id") == a.id
              and e.get("dir") in ("in", "out")), None)
    if not e:
        sys.exit("message %s of chat %s is not in the log, so its time is not known" % (a.id, a.chat))
    hhmm = clock(e.get("date"))[0]
    who = "my" if e["dir"] == "out" else "the"
    tail = "message" if e["dir"] == "out" else "message from %s" % esc(e.get("from_name") or "a teammate")
    chat = str(a.chat)
    if chat.startswith("-100"):                        # supergroups and channels: the only chats with message links
        print('%s <a href="https://t.me/c/%s/%d">%s</a> %s' % (who, chat[4:], a.id, hhmm, tail))
    else:
        print("%s %s %s" % (who, hhmm, tail))
        print("(This kind of chat has no message links. Send the post as a reply to it:  send %s FILE --quote %d)" % (chat, a.id),
              file=sys.stderr)


def cmd_mention(a):
    print('<a href="tg://user?id=%d">%s</a>' % (a.user_id, esc(" ".join(a.name))))


def cmd_setup(a):
    async def look(bot):
        me = await bot.get_me()
        info = {"me": me, "webhook": (await bot.get_webhook_info()).url, "chat": None, "chat_error": None, "member": None}
        if a.chat:
            try:
                info["chat"] = await bot.get_chat(chat_ref(a.chat))
                if info["chat"].type in ("group", "supergroup"):
                    info["member"] = await bot.get_chat_member(chat_ref(a.chat), me.id)
            except TelegramError as e:
                info["chat_error"] = clean(e)
        return info
    ok, info = call(look)
    if not ok:
        sys.exit("PROBLEM  the bot token does not work: %s" % info)
    me = info["me"]
    print("ok       bot: %s (@%s), id %s" % (me.first_name, me.username, me.id))
    print("ok       library: python-telegram-bot %s (Bot API %s)" % (telegram.__version__, telegram.__bot_api_version__))
    privacy_off = bool(me.can_read_all_group_messages)
    print("         privacy mode: %s" % ("off" if privacy_off else "on"))
    if info["webhook"]:
        print("PROBLEM  a webhook is set, so `listen` gets nothing. Remove the webhook first.")
    if a.chat and info["chat_error"]:
        print("PROBLEM  the bot cannot see chat %s: %s" % (a.chat, info["chat_error"]))
    elif a.chat:
        ch = info["chat"]
        kind = str(getattr(ch.type, "value", ch.type))
        print("ok       chat: %s (%s)" % (ch.title or ch.first_name or a.chat, kind))
        if kind in ("group", "supergroup"):
            admin = bool(info["member"]) and info["member"].status in ("administrator", "creator")
            if admin or privacy_off:
                print("ok       the bot gets normal group messages (%s)" % ("it is an admin" if admin else "privacy mode is off"))
            else:
                print("PROBLEM  the bot does not get normal group messages. Make it an admin of the group,")
                print("         or switch its privacy mode off in BotFather and add the bot to the group again.")
        print("%s message links: %s" % (("ok      ", "yes") if kind in ("supergroup", "channel")
                                      else ("note    ", "none in this kind of chat; reply to an older message instead")))
    n = len(log_read())
    print("%s log: %s (%d entries)%s" % ("ok      " if n else "note    ", state("log.jsonl"), n,
                                        "" if n else " - run `listen`; a bot cannot read old messages in Telegram"))
    print("         clock: %s %s%s" % (clock() + ("" if CFG.get("tz") else " (the computer's zone; pass --tz ZONE for the team's zone)",)))
    admins = len(CFG.get("admins") or ())
    print("%s chat command /sync: %s" % (("ok      ", "on for %d admin id(s), in a private chat only" % admins) if admins
                                         else ("note    ", "off. Put TEAMBOT_ADMIN_ID=<user id> in .env (`listen` shows an id as from_id)")))
    print("by hand  Bot-to-Bot Communication Mode: a program cannot see it. With 2 or more bots, switch it on in BotFather.")


def cmd_selftest(a):
    base = "teambot_ptb.py self-test. This message deletes itself."
    hhmm, tz = clock()

    async def steps(bot):
        chat, rows = chat_ref(a.chat), []
        try:
            m = await bot.send_message(chat_id=chat, text=base, disable_notification=True)
            rows.append(("send", "ok"))
        except TelegramError as e:
            return rows + [("send", clean(e))]
        for name, fn in (("edit", lambda: bot.edit_message_text(chat_id=chat, message_id=m.message_id, parse_mode="HTML",
                                                                text="%s\n\n<i>Edited %s%s: self-test.</i>" % (base, hhmm, (" " + tz) if tz else ""))),
                         ("delete", lambda: bot.delete_message(chat_id=chat, message_id=m.message_id))):
            try:
                await fn()
                rows.append((name, "ok"))
            except TelegramError as e:
                rows.append((name, clean(e)))
        return rows
    ok, rows = call(steps)
    if not ok:
        sys.exit("self-test failed: %s" % rows)
    for name, r in rows:
        print("%-7s %s" % (name + ":", r))
    sys.exit(0 if len(rows) == 3 and all(r == "ok" for _, r in rows) else 1)


def main():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--env", help="file with the line TELEGRAM_BOT_TOKEN=...")
    common.add_argument("--state", help="folder for the log and other state (default: teambot_state next to the program)")
    common.add_argument("--tz", help="the team's time zone, for example Asia/Kolkata (default: the computer's zone)")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd")
    kinds = dict(choices=("reply", "status", "long"), default="reply")

    s = sub.add_parser("setup", parents=[common]); s.add_argument("chat", nargs="?"); s.set_defaults(fn=cmd_setup)
    s = sub.add_parser("selftest", parents=[common]); s.add_argument("chat"); s.set_defaults(fn=cmd_selftest)
    s = sub.add_parser("listen", parents=[common]); s.add_argument("--once", action="store_true")
    s.add_argument("--max-seconds", type=int, default=0); s.set_defaults(fn=cmd_listen)
    s = sub.add_parser("pending", parents=[common]); s.set_defaults(fn=cmd_pending)
    s = sub.add_parser("check", parents=[common]); s.add_argument("file"); s.add_argument("--kind", **kinds); s.set_defaults(fn=cmd_check)
    s = sub.add_parser("send", parents=[common]); s.add_argument("chat"); s.add_argument("file")
    s.add_argument("--to", type=int, nargs="+"); s.add_argument("--kind", **kinds); s.add_argument("--quote", type=int)
    for flag in ("--silent", "--force", "--dry-run"):
        s.add_argument(flag, action="store_true")
    s.set_defaults(fn=cmd_send)
    s = sub.add_parser("edit", parents=[common]); s.add_argument("chat"); s.add_argument("id", type=int); s.add_argument("file")
    s.add_argument("--what", required=True); s.add_argument("--kind", **kinds)
    for flag in ("--caption", "--force", "--dry-run"):
        s.add_argument(flag, action="store_true")
    s.set_defaults(fn=cmd_edit)
    s = sub.add_parser("react", parents=[common]); s.add_argument("chat"); s.add_argument("id", type=int)
    s.add_argument("emoji", nargs="?"); s.add_argument("--clear", action="store_true"); s.set_defaults(fn=cmd_react)
    s = sub.add_parser("delete", parents=[common]); s.add_argument("chat"); s.add_argument("id", type=int)
    s.add_argument("--leak", action="store_true"); s.add_argument("--unseen", action="store_true"); s.set_defaults(fn=cmd_delete)
    s = sub.add_parser("link", parents=[common]); s.add_argument("chat"); s.add_argument("id", type=int); s.set_defaults(fn=cmd_link)
    s = sub.add_parser("mention", parents=[common]); s.add_argument("user_id", type=int); s.add_argument("name", nargs="+")
    s.set_defaults(fn=cmd_mention)
    s = sub.add_parser("_typing", parents=[common]); s.add_argument("chat"); s.add_argument("max_secs", type=int)
    s.set_defaults(fn=lambda a: typing_run(a.chat, a.max_secs))

    a = p.parse_args()
    if not a.cmd:
        p.print_help()
        return
    env, env_path = load_env(a.env)
    CFG["token"], CFG["env_path"] = env.get("TELEGRAM_BOT_TOKEN"), env_path
    CFG["state"] = os.path.abspath(a.state or os.path.join(os.path.dirname(os.path.abspath(__file__)), "teambot_state"))
    os.makedirs(CFG["state"], exist_ok=True)
    CFG["admins"] = {int(x) for x in re.findall(r"\d+", env.get("TEAMBOT_ADMIN_ID") or "")}   # who may send /sync
    zone = a.tz or env.get("TEAMBOT_TZ")
    if zone:
        import zoneinfo
        CFG["tz"] = zoneinfo.ZoneInfo(zone)
    a.fn(a)


if __name__ == "__main__":
    main()
