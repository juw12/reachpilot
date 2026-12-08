"""Asks me a question through the ReachPilot Telegram bot, with buttons: I answer with a tap, and type nothing.

A lane or an agent that cannot go on without my word hands the question to the bot, which asks it in my chat
with one button for each choice. The button I tap comes back with the next feed.

    python ask.py "Send the reply to Example Fab?" --choice Send --choice Skip
    python ask.py "..." --choice Yes --choice No --id reply-example-fab --wait 600
    python ask.py list           the questions kept here, and the answers that came
    python ask.py answer <id>    prints the word on the button I tapped (exit 3 when I did not tap yet)
    python ask.py drop <id>      takes a question back, or forgets one that is answered
    python ask.py sync           hands the bot the open questions now and takes the answers
    python ask.py selftest       offline checks

In a program:

    import ask
    name = ask.ask("Send the reply to Example Fab?", ["Send", "Skip"], id="reply-example-fab")
    ask.sync()                    # now; else botfeed.py and appfeed.py carry it with their next feed
    word = ask.answer_of(name)    # None until I tapped, then "Send" or "Skip"

A program that acts on my tap can say what came of it: ask.ask(..., tells=True), and after the tap
ask.tell(name, "Reply sent."). The line is added to the question's message in Telegram, without a sound
(todoask.py does this for the buttons of the To do page).

A question has one to six buttons, each of at most 28 characters; its words keep their lines and are cut after
600 characters. An e-mail address, a path and anything that looks like a key are hidden before it leaves this
computer, as in the feed. Twelve questions can be open at a time. Asking the same question again (same id, same
words, same buttons) asks nothing new and keeps the answer that came; an id with other words is a new question.
Without --id the id is made of the words, so the same words are the same question.

The bot asks at once when the question is handed in (python ask.py ..., or ask.sync()), only in my own chat
with it, and not between 22:00 and 06:00 Jakarta time: then the first feed of the morning asks. Until this
computer has read the answer I can change it in Telegram; after that the message says this computer has it.

The questions and their answers are kept in modules/botfeed/asks.json (git-ignored); the key and the address
of the Worker are botfeed.py's. An answer is kept 30 days, or until it is dropped.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

import botfeed

ASKS_FILE = botfeed.PRIVATE / "asks.json"
# The bot's own limits (ASKS in src/bots/reachpilot-asks.js of the bots repository): what is over them it leaves out.
OPEN_MOST = 12
CHOICES_MOST = 6
TEXT_MOST = 600
CHOICE_MOST = 28
ID_MOST = 24
TOLD_MOST = 200         # what came of a tap, in one line
KEPT_DAYS = 30          # an answer that nobody dropped is forgotten after this long
WAIT_STEP = 20          # --wait asks the Worker this often, in seconds
NO_ANSWER_YET = 3       # the exit code of "answer" and of --wait when I did not tap
COMMANDS = ("list", "answer", "drop", "sync", "selftest")


# ---------------------------------------------------------------- a question, made safe to send

def units(text: str) -> int:
    """The length as the bot counts it (JavaScript: an emoji is two)."""
    return len(text.encode("utf-16-le")) // 2


def cut(text: str, most: int) -> str:
    while units(text) > most:
        text = text[:-1]
    return text.rstrip()


def hidden(line: str) -> str:
    """What botfeed.tidy hides: an e-mail address, a path, anything that looks like a key."""
    line = botfeed.EMAIL.sub("(e-mail)", line)
    line = botfeed.PATH_LIKE.sub("(path)", line)
    return botfeed.SECRET_LIKE.sub("(hidden)", line)


def tidy_text(text: object) -> str:
    """The words of a question before any cut: its lines kept, an empty line between two stays one."""
    typed = re.sub(r"\r\n?", "\n", str(text or ""))
    lines = [hidden(re.sub(r"\s+", " ", re.sub(r"[\x00-\x09\x0b-\x1f\x7f]+", " ", line)).strip()) for line in typed.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def clean_text(text: object) -> str:
    """The words of a question as they are sent: cut after TEXT_MOST."""
    joined = tidy_text(text)
    return joined if units(joined) <= TEXT_MOST else cut(joined, TEXT_MOST - 1) + "\u2026"


def whole(text: object) -> bool:
    """Whether the words go out uncut: who taps Send has to have read all of what is sent."""
    return units(tidy_text(text)) <= TEXT_MOST


def clean_choice(choice: object) -> str:
    return hidden(re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f]+", " ", str(choice or ""))).strip())


def clean_id(name: object) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")[:ID_MOST].rstrip("-")


def made(text: object, choices, id: object = None) -> dict:
    """A question as it is kept and sent: {"id", "text", "choices"}. ValueError says what is wrong with it."""
    words = clean_text(text)
    if not words:
        raise ValueError("a question needs words")
    if isinstance(choices, str) or not isinstance(choices, (list, tuple)):
        raise ValueError("the choices are a list of words, one for each button")
    typed = [clean_choice(choice) for choice in choices]
    typed = [choice for choice in typed if choice]
    buttons = [choice for index, choice in enumerate(typed) if [other.lower() for other in typed].index(choice.lower()) == index]
    if not buttons:
        raise ValueError("a question needs at least one button (--choice)")
    if len(buttons) > CHOICES_MOST:
        raise ValueError(f"a question has at most {CHOICES_MOST} buttons, this one has {len(buttons)}: put the choices in the words and number the buttons")
    for button in buttons:
        if units(button) > CHOICE_MOST:
            raise ValueError(f"the button \"{button}\" is longer than {CHOICE_MOST} characters: put it in the words and give the button a short name")
    if id is None or str(id).strip() == "":
        name = "q-" + hashlib.sha256("\n".join([words, *buttons]).encode("utf-8")).hexdigest()[:10]
    else:
        name = clean_id(id)
        if not name:
            raise ValueError("an id is made of letters, digits and -")
    return {"id": name, "text": words, "choices": buttons}


# ---------------------------------------------------------------- what is kept on this computer

def read(file: Path = ASKS_FILE) -> list[dict]:
    """The questions kept here: [{"id", "text", "choices", "asked", "answer": None or {"choice", "text", "at", "got"}}]."""
    found = botfeed.read_json(file, {})
    asks = found.get("asks") if isinstance(found, dict) else None
    return [one for one in asks if isinstance(one, dict) and one.get("id") and one.get("text") and isinstance(one.get("choices"), list)] if isinstance(asks, list) else []


def keep(asks: list[dict], file: Path = ASKS_FILE, now: datetime | None = None) -> None:
    """Writes the list whole (another program may read it at this moment); an old answer is forgotten."""
    oldest = (now or datetime.now()) - timedelta(days=KEPT_DAYS)
    fresh = []
    for one in asks:
        got = botfeed.parse_time((one.get("answer") or {}).get("got", "")) if one.get("answer") else None
        if not one.get("answer") or got is None or got >= oldest:
            fresh.append(one)
    file.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=str(file.parent), prefix="asks-", suffix=".tmp")
    with os.fdopen(handle, "w", encoding="utf-8") as written:
        written.write(json.dumps({"asks": fresh}, ensure_ascii=False, indent=1) + "\n")
    os.replace(temporary, file)


def listed(file: Path = ASKS_FILE) -> list[dict]:
    """What the bot is handed: the questions without an answer. One that is answered here is not named any
    more, which tells the bot that this computer has the answer for good. A question that tells what came of
    the tap (tells=True) is named until tell() was called, so the bot still knows the message to add the line to."""
    return [{"id": one["id"], "text": one["text"], "choices": one["choices"]} for one in read(file)
            if not one.get("answer") or (one.get("tells") and "told" not in one)]


def open_count(file: Path = ASKS_FILE) -> int:
    """How many questions still wait for my tap."""
    return sum(1 for one in read(file) if not one.get("answer"))


def ask(text: object, choices, id: object = None, file: Path = ASKS_FILE, now: datetime | None = None, tells: bool = False) -> str:
    """Keeps a question for the bot. -> its id. Nothing is sent: sync() does that, or the next feed.
    The same question again (id, words, buttons) changes nothing, and its answer stays.
    tells: the program will say what came of my tap with tell(); it has to, also when there is nothing to say."""
    wanted = made(text, choices, id)
    asks = read(file)
    same = next((one for one in asks if one["id"] == wanted["id"]), None)
    if same and same["text"] == wanted["text"] and same["choices"] == wanted["choices"]:
        return same["id"]
    rest = [one for one in asks if one["id"] != wanted["id"]]
    if sum(1 for one in rest if not one.get("answer")) >= OPEN_MOST:
        raise ValueError(f"{OPEN_MOST} questions are open already: the bot keeps no more (python ask.py list)")
    # Asked anew before the bot was handed what came of the last tap: the line still goes to the old message.
    before = (same.get("before") or (same.get("told") if not same.get("handed") else "")) if same else ""
    keep([*rest, {**wanted, "asked": botfeed.local_iso(now or datetime.now()), "answer": None, **({"tells": True} if tells else {}),
                  **({"before": before} if before else {})}], file, now)
    return wanted["id"]


def answer_of(id: object, file: Path = ASKS_FILE) -> str | None:
    """The word on the button I tapped; None when I did not tap yet, or when no such question is kept."""
    name = clean_id(id)
    found = next((one for one in read(file) if one["id"] == name), None)
    return str(found["answer"]["text"]) if found and found.get("answer") else None


def tell(id: object, text: object = "", file: Path = ASKS_FILE, now: datetime | None = None) -> bool:
    """What came of my tap, in one line ("Reply sent."): the bot adds it to the question's message with the next
    feed, without a sound. "" when there is nothing to say. -> whether such an answered question is kept."""
    name = clean_id(id)
    asks = read(file)
    found = next((one for one in asks if one["id"] == name and one.get("answer")), None)
    if found is None:
        return False
    line = clean_choice(text)
    found["told"] = line if units(line) <= TOLD_MOST else cut(line, TOLD_MOST - 1) + "\u2026"
    found["handed"] = not found["told"]  # nothing to say: nothing to hand to the bot
    keep(asks, file, now)
    return True


def to_tell(file: Path = ASKS_FILE) -> list[dict]:
    """The lines the bot has not been handed yet: [{"id", "text"}], one for a question at most.
    "before" is the line of the message this question had before it was asked anew: that one goes first."""
    lines = []
    for one in read(file):
        if one.get("before"):
            lines.append({"id": one["id"], "text": one["before"]})
        elif one.get("told") and not one.get("handed"):
            lines.append({"id": one["id"], "text": one["told"]})
    return lines


def drop(id: object, file: Path = ASKS_FILE, now: datetime | None = None) -> bool:
    """Takes a question back (the bot says so at the next feed), or forgets an answered one. -> whether it was kept."""
    name = clean_id(id)
    asks = read(file)
    rest = [one for one in asks if one["id"] != name]
    if len(rest) == len(asks):
        return False
    keep(rest, file, now)
    return True


# ---------------------------------------------------------------- with a feed, and on its own

def computer_name(config: dict) -> str:
    """How the bot calls this computer: as botfeed.py and appfeed.py name it, so its questions are one list."""
    return botfeed.tidy(config.get("computer"), 24) or platform.node().split(".")[0] or "computer"


def carried(feed: dict, file: Path = ASKS_FILE) -> dict:
    """A feed with this computer's open questions, and what came of the taps it acted on.
    A computer that never asked sends its feed as it was."""
    if not file.exists():
        return feed
    lines = to_tell(file)
    return {**feed, "asks": listed(file), **({"told": lines} if lines else {})}


def took(status: int, said: str, file: Path = ASKS_FILE, now: datetime | None = None) -> dict:
    """Keeps the answers the Worker handed back. -> {"heard": whether it spoke of questions at all,
    "asked": how many it sent to Telegram now, "new": [{"id", "text"}] the answers that were not here yet}."""
    result = {"heard": False, "asked": 0, "new": []}
    if status != 200:
        return result
    try:
        answer = json.loads(said)
    except ValueError:
        return result
    if not isinstance(answer, dict) or "asks" not in answer:
        return result
    result["heard"] = True
    result["asked"] = int(answer.get("asked") or 0) if isinstance(answer.get("asked"), (int, float)) else 0
    given = answer.get("answers") if isinstance(answer.get("answers"), list) else []
    asks = read(file)
    changed = False
    if "told" in answer:  # a Worker that knows the lines (bots 0.54.0) has them now; an older one is handed them again
        for one in asks:
            if one.get("before"):
                del one["before"]
                changed = True
            elif one.get("told") and not one.get("handed"):
                one["handed"] = changed = True
    for one in given:
        if not isinstance(one, dict):
            continue
        kept = next((ask_ for ask_ in asks if ask_["id"] == one.get("id") and not ask_.get("answer")), None)
        choice = one.get("choice")
        if kept is None or not isinstance(choice, int) or isinstance(choice, bool) or not 0 <= choice < len(kept["choices"]):
            continue
        kept["answer"] = {"choice": choice, "text": kept["choices"][choice], "at": str(one.get("at") or "")[:40],
                          "got": botfeed.local_iso(now or datetime.now())}
        result["new"].append({"id": kept["id"], "text": kept["choices"][choice]})
    if result["new"] or changed:
        keep(asks, file, now)
    return result


def sync(file: Path = ASKS_FILE, post=None, config: dict | None = None, now: datetime | None = None) -> dict:
    """Hands the bot the open questions now and takes the answers.
    -> {"ok", "open": how many still wait for my tap, "asked", "new": [{"id", "text"}], "problem": "" or why it did not work}."""
    config = botfeed.load_config() if config is None else config
    worker = str(config.get("worker") or "").strip()
    result = {"ok": False, "open": open_count(file), "asked": 0, "new": [], "problem": ""}
    if not re.match(r"https://[\w.-]+/?$", worker):
        return {**result, "problem": "no Worker address in modules/botfeed/config.json (\"worker\": \"https://...\")"}
    lines = to_tell(file)
    status, said = (post or botfeed.send)({"computer": computer_name(config), "asks": listed(file), **({"told": lines} if lines else {})}, worker)
    heard = took(status, said, file, now)
    result["open"] = open_count(file)  # after the answers that came just now
    if status != 200:
        reasons = {0: "the Worker could not be reached", 404: "the Worker has no feed address yet (not deployed)",
                   503: "the Worker does not hold this feed's hash yet (python botfeed.py hash)", 403: "the Worker holds another hash than this key's",
                   400: "the Worker did not take the questions (older than bots 0.53.0?)"}
        return {**result, "problem": f"{reasons.get(status, botfeed.tidy(said, 120))} ({status})"}
    if not heard["heard"]:
        return {**result, "problem": "the Worker does not know questions yet (older than bots 0.53.0)"}
    return {**result, "ok": True, "asked": heard["asked"], "new": heard["new"]}


def with_feed(feed: dict, worker: str, file: Path = ASKS_FILE, post=None) -> tuple[int, str]:
    """Sends a feed with the open questions and keeps the answers that come back. -> as botfeed.send.
    This is how botfeed.py and appfeed.py send: an answer arrives with the next feed, nobody has to ask for it."""
    status, said = (post or botfeed.send)(carried(feed, file), worker)
    for one in took(status, said, file)["new"]:
        botfeed.log(f"an answer came by the bot: {one['id']} = {one['text']}")
    return status, said


# ---------------------------------------------------------------- the command line

def show(file: Path = ASKS_FILE) -> str:
    asks = read(file)
    if not asks:
        return "no question is kept"
    lines = []
    for one in asks:
        answer = one.get("answer")
        state = f"answered: {answer['text']} ({str(answer.get('got', ''))[:16].replace('T', ' ')})" if answer else "open since " + str(one.get("asked", ""))[:16].replace("T", " ")
        lines.append(f"{one['id']}  [{' | '.join(one['choices'])}]  {state}\n    " + one["text"].replace("\n", "\n    "))
    return "\n".join(lines)


def said_of(result: dict) -> str:
    if not result["ok"]:
        return "not handed to the bot: " + result["problem"]
    parts = [f"{result['open']} still open with the bot", f"{result['asked']} asked in Telegram now"]
    parts += [f"answer to {one['id']}: {one['text']}" for one in result["new"]]
    return ", ".join(parts)


def main(words: list[str]) -> int:
    if not words or words[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0 if words else 2
    command = words[0]
    if command == "selftest":
        return selftest()
    if command == "list":
        print(show())
        return 0
    if command == "sync":
        result = sync()
        print(said_of(result))
        return 0 if result["ok"] else 1
    if command in ("answer", "drop"):
        if len(words) != 2:
            print(f"python ask.py {command} <id>")
            return 2
        if command == "drop":
            dropped = drop(words[1])
            print("dropped" if dropped else "no such question is kept")
            if dropped:
                print(said_of(sync()))
            return 0 if dropped else 1
        if answer_of(words[1]) is None:
            sync()
        word = answer_of(words[1])
        if word is None:
            return NO_ANSWER_YET
        print(word)
        return 0
    choices, name, wait, text = [], None, 0, []
    rest = list(words)
    while rest:
        word = rest.pop(0)
        if word in ("--choice", "--id", "--wait"):
            if not rest:
                print(f"{word} needs a value")
                return 2
            value = rest.pop(0)
            if word == "--choice":
                choices.append(value)
            elif word == "--id":
                name = value
            elif not value.isdigit():
                print("--wait needs a number of seconds")
                return 2
            else:
                wait = int(value)
        elif word.startswith("--"):
            print(f"{word} is not known (--choice, --id, --wait)")
            return 2
        else:
            text.append(word)
    try:
        name = ask(" ".join(text), choices, name)
    except ValueError as problem:
        print(f"not asked: {problem}")
        return 2
    until = time.monotonic() + wait
    result = sync() if answer_of(name) is None else {"ok": True, "open": len(listed()), "asked": 0, "new": [], "problem": ""}
    print(f"{name}: " + said_of(result))
    while answer_of(name) is None and time.monotonic() < until:
        time.sleep(min(WAIT_STEP, max(1, until - time.monotonic())))
        result = sync()
    word = answer_of(name)
    if word is not None:
        print(word)
        return 0
    if not result["ok"]:
        return 1
    return NO_ANSWER_YET if wait else 0


# ---------------------------------------------------------------- offline checks

def selftest() -> int:
    failures = []

    def check(name: str, got, wanted) -> None:
        if got != wanted:
            failures.append(f"{name}: got {got!r}, wanted {wanted!r}")

    def refused(*given) -> str:
        try:
            made(*given)
        except ValueError as problem:
            return str(problem)[:24]
        return ""

    check("the words keep their lines", clean_text("  Send  the\treply?\r\n\r\n\r\n\r\nTo   Example Fab \n"), "Send the reply?\n\nTo Example Fab")
    check("an address, a path and a key are hidden",
          clean_text("Reply to ken@example.com.sg\nfrom /Users/someone/secret/file.txt\nwith tok_A1b2C3d4E5f6G7h8I9j0K1l2M3n4?"),
          "Reply to (e-mail)\nfrom (path)\nwith (hidden)?")
    long_words = clean_text("word " * 200)
    check("long words are cut where the bot cuts", [units(long_words) <= TEXT_MOST, long_words.endswith("\u2026")], [True, True])
    check("an emoji counts as two, as the bot counts", [units("\U0001f4e8"), units(clean_text("\U0001f4e8" * 400)) <= TEXT_MOST], [2, True])
    check("cleaning twice changes nothing", clean_text(clean_text(" a  b \n\n\n c ")), clean_text(" a  b \n\n\n c "))
    check("whether the words go out uncut", [whole("a" * TEXT_MOST), whole("a" * (TEXT_MOST + 1)), whole("  " + "a" * TEXT_MOST + " \n")], [True, False, True])
    one = made("Send the reply to Example Fab?", ["Send", " Skip ", "send", ""], "Reply: Example Fab!")
    check("a question", one, {"id": "reply-example-fab", "text": "Send the reply to Example Fab?", "choices": ["Send", "Skip"]})
    check("an id of its own, the same for the same words",
          [bool(re.match(r"q-[0-9a-f]{10}$", made("A?", ["Yes"])["id"])), made("A?", ["Yes"])["id"] == made(" A? ", ["Yes"])["id"], made("A?", ["Yes"])["id"] == made("A?", ["No"])["id"]],
          [True, True, False])
    check("a long id is cut, with no - at its end", made("A?", ["Yes"], "a" * 23 + "-b-c")["id"], "a" * 23)
    check("what is refused", [refused("", ["Yes"]), refused("A?", []), refused("A?", ["1", "2", "3", "4", "5", "6", "7"]), refused("A?", ["x" * 29]),
                              refused("A?", "Yes"), refused("A?", ["Yes"], "!!!"), refused("A?", ["1", "2", "3", "4", "5", "6"]), refused("A?", ["x" * 28])],
          ["a question needs words", "a question needs at leas", "a question has at most 6", "the button \"xxxxxxxxxxxx", "the choices are a list o", "an id is made of letters", "", ""])

    noon = datetime(2026, 12, 8, 12, 0)
    with tempfile.TemporaryDirectory() as folder:
        file = Path(folder) / "private" / "asks.json"
        feed = {"computer": "PC", "days": {}}
        check("a computer that never asked sends its feed as it was", carried(feed, file), feed)
        check("nothing kept, nothing listed", [read(file), listed(file), answer_of("send", file), drop("send", file)], [[], [], None, False])
        name = ask("Send the reply?", ["Send", "Skip"], "send", file, noon)
        check("asked", [name, listed(file)], ["send", [{"id": "send", "text": "Send the reply?", "choices": ["Send", "Skip"]}]])
        check("asked again: one question still", [ask("Send the reply?", ["Send", "Skip"], "send", file, noon), len(read(file))], ["send", 1])
        check("the feed carries it", carried(feed, file), {**feed, "asks": listed(file)})
        ask("Apply to the second role too?", ["Yes", "No", "Later"], None, file, noon)
        check("nothing came: nothing kept", [took(0, "URLError", file), took(200, "not JSON", file), took(200, '{"ok": true, "days": 7}', file), took(403, '{"asks": 2, "answers": [{"id": "send", "choice": 0}]}', file)],
              [{"heard": False, "asked": 0, "new": []}] * 4)
        check("an answer that fits no question is left", took(200, json.dumps({"asks": 2, "asked": 2, "answers": [
            {"id": "other", "choice": 0}, {"id": "send", "choice": 2}, {"id": "send", "choice": "0"}, {"id": "send", "choice": True}, "broken"]}), file, noon),
              {"heard": True, "asked": 2, "new": []})
        got = took(200, json.dumps({"ok": True, "asks": 2, "asked": 0, "answers": [{"id": "send", "choice": 1, "text": "Something else", "at": "2026-12-08T05:10:00.000Z"}]}), file, noon)
        check("an answer is kept with the word of its own button", [got, answer_of("send", file), answer_of("Send!", file)], [{"heard": True, "asked": 0, "new": [{"id": "send", "text": "Skip"}]}, "Skip", "Skip"])
        check("an answered question is not named to the bot any more", [one["text"] for one in listed(file)], ["Apply to the second role too?"])
        check("the same answer again is not new", took(200, json.dumps({"asks": 1, "asked": 0, "answers": [{"id": "send", "choice": 0}]}), file, noon)["new"], [])
        check("asked again after its answer: the answer stays, nothing is asked", [ask("Send the reply?", ["Send", "Skip"], "send", file, noon), answer_of("send", file), len(listed(file))], ["send", "Skip", 1])
        check("the same id with other words is a new question", [ask("Send the second reply?", ["Send", "Skip"], "send", file, noon), answer_of("send", file), len(listed(file))], ["send", None, 2])
        sent = []

        def post(body, worker):
            sent.append((body, worker))
            return 200, json.dumps({"ok": True, "days": 0, "lanes": 0, "open": 0, "did": 0, "asks": len(body["asks"]), "asked": 2, "answers": [{"id": "send", "choice": 0, "text": "Send", "at": ""}]})

        config = {"worker": "https://bots.example.workers.dev", "computer": "PC of ken@example.com"}
        check("handed in on its own: what still waits is counted after the answer that came", sync(file, post, config, noon),
              {"ok": True, "open": 1, "asked": 2, "new": [{"id": "send", "text": "Send"}], "problem": ""})
        check("said in words", said_of({"ok": True, "open": 1, "asked": 2, "new": [{"id": "send", "text": "Send"}], "problem": ""}),
              "1 still open with the bot, 2 asked in Telegram now, answer to send: Send")
        check("only the name and the questions are sent", [sorted(sent[0][0]), sent[0][0]["computer"], len(sent[0][0]["asks"]), sent[0][1]], [["asks", "computer"], "PC of (e-mail)", 2, config["worker"]])
        check("no Worker, nothing sent", [sync(file, post, {"worker": ""}, noon)["ok"], len(sent)], [False, 1])
        check("an older Worker says so", [sync(file, lambda body, worker: (200, '{"ok": true}'), config, noon)["problem"][:38], sync(file, lambda body, worker: (0, "URLError"), config, noon)["problem"]],
              ["the Worker does not know questions yet", "the Worker could not be reached (0)"])
        fed = with_feed(feed, config["worker"], file, lambda body, worker: (200, json.dumps({"asks": len(body["asks"]), "asked": 0, "answers": []}) if "asks" in body and "days" in body else "{}"))
        check("a feed goes out with the questions", fed[1], '{"asks": 1, "asked": 0, "answers": []}')
        check("dropped", [drop("send", file, noon), answer_of("send", file), drop("send", file, noon)], [True, None, False])
        for index in range(OPEN_MOST - 1):
            ask(f"Question {index}?", ["Yes", "No"], f"q{index}", file, noon)
        try:
            ask("One too many?", ["Yes"], "extra", file, noon)
            full = ""
        except ValueError as problem:
            full = str(problem)[:30]
        check("the thirteenth open question is refused", [len(listed(file)), full], [OPEN_MOST, "12 questions are open already:"])
        took(200, json.dumps({"asks": 12, "asked": 0, "answers": [{"id": "q0", "choice": 0}]}), file, noon)
        check("an answered one makes room", [ask("One more?", ["Yes"], "extra", file, noon), len(listed(file))], ["extra", OPEN_MOST])
        keep(read(file), file, noon + timedelta(days=KEPT_DAYS + 1))
        check("an old answer is forgotten, an open question is not", [answer_of("q0", file), len(listed(file))], [None, OPEN_MOST])
        check("no file is left half written", sorted(path.name for path in file.parent.iterdir()), ["asks.json"])
        text = file.read_text(encoding="utf-8")
        check("the key is not kept with the questions", botfeed.KEY_FILE.exists() and botfeed.feed_key() in text, False)
    # What came of a tap (tells=True, tell): the line goes to the bot once, and the question is named until then.
    with tempfile.TemporaryDirectory() as folder:
        file = Path(folder) / "asks.json"
        ask("Send it?", ["Send", "Skip"], "say", file, noon, tells=True)
        check("nothing to tell before the tap", [tell("say", "Sent.", file, noon), to_tell(file)], [False, []])
        tapped = json.dumps({"asks": 1, "asked": 0, "answers": [{"id": "say", "choice": 0}]})
        took(200, tapped, file, noon)
        check("answered, and still named until it told", [answer_of("say", file), [one["id"] for one in listed(file)], open_count(file)], ["Send", ["say"], 0])
        check("the answer that comes again is not new", took(200, tapped, file, noon)["new"], [])
        check("told", [tell("say", " Reply sent to\nken@example.com ", file, noon), to_tell(file), listed(file)],
              [True, [{"id": "say", "text": "Reply sent to (e-mail)"}], []])
        check("the feed carries the line", carried({"days": {}}, file), {"days": {}, "asks": [], "told": [{"id": "say", "text": "Reply sent to (e-mail)"}]})
        sent = []
        sync(file, lambda body, worker: (sent.append(body), (200, '{"asks": 0, "asked": 0, "answers": []}'))[1], {"worker": "https://bots.example.workers.dev", "computer": "PC"}, noon)
        check("handed in on its own too, and an older Worker is handed it again", [sent[0].get("told"), len(to_tell(file))], [[{"id": "say", "text": "Reply sent to (e-mail)"}], 1])
        took(200, '{"asks": 0, "asked": 0, "answers": [], "told": 1}', file, noon)
        check("handed over once", [to_tell(file), "told" in carried({}, file)], [[], False])
        ask("Resume posting?", ["Resume", "Ask me tomorrow"], "quiet", file, noon, tells=True)
        took(200, json.dumps({"asks": 1, "asked": 0, "answers": [{"id": "quiet", "choice": 1}]}), file, noon)
        check("nothing to say frees the question too", [tell("quiet", "", file, noon), listed(file), to_tell(file)], [True, [], []])
        tell("say", "x" * 300, file, noon)
        check("a long line is cut", [units(to_tell(file)[0]["text"]), to_tell(file)[0]["text"].endswith("\u2026")], [TOLD_MOST, True])
        ask("Plain?", ["Yes"], "plain", file, noon)
        took(200, json.dumps({"asks": 1, "asked": 0, "answers": [{"id": "plain", "choice": 0}]}), file, noon)
        check("a question that tells nothing is not named after its answer", listed(file), [])
        ask("Send it? (once more)", ["Send", "Skip"], "say", file, noon, tells=True)
        check("asked anew before its line was handed over: the line still goes, for the message before",
              [to_tell(file), [one["id"] for one in listed(file)], answer_of("say", file)], [[{"id": "say", "text": "x" * (TOLD_MOST - 1) + "\u2026"}], ["say"], None])
        took(200, json.dumps({"asks": 1, "asked": 1, "answers": [{"id": "say", "choice": 1}], "told": 1}), file, noon)
        tell("say", "Left unanswered.", file, noon)
        check("and the new one tells its own line after it", to_tell(file), [{"id": "say", "text": "Left unanswered."}])
        ask("Send it? (a third time)", ["Send", "Skip"], "say", file, noon, tells=True)
        ask("Send it? (a fourth time)", ["Send", "Skip"], "say", file, noon, tells=True)
        check("asked anew twice: the line is not lost", to_tell(file), [{"id": "say", "text": "Left unanswered."}])
    for failure in failures:
        print("FAILED " + failure)
    print("ask selftest: " + ("all checks passed" if not failures else f"{len(failures)} failed"))
    return 1 if failures else 0


if __name__ == "__main__":
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main(sys.argv[1:]))
