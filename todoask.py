"""The To do page asks me through the bot: what has a button there comes to Telegram with that button, and my tap runs it.

ReachPilot's To do page lists what waits for me, most of it with a button (Send, Skip, It was me, Run again).
This file hands each of those to the ReachPilot bot as a question (ask.py), so I can settle it from Telegram
with one tap and type nothing. The tap comes back to this computer, the button's own action runs here once
(as a button pressed on the phone does: phone_action.py), and what came of it is added to the message.

    python todoask.py            one round: runs what I tapped, asks what is new on the To do page
    python todoask.py show       what it would ask now; nothing is kept, sent or run
    python todoask.py install    a task of its own, every 10 minutes
    python todoask.py try        asks one question that changes nothing, to see the whole way work: tap "Try it"
                                 (it comes with the bot's next round, see below)
    python todoask.py selftest   offline checks

Without the task of its own a round runs after each feed (botfeed.py, appfeed.py), so a tap is acted on at the
next feed; with it, within 10 minutes. "todo_asks": false in modules/botfeed/config.json switches it off and
takes its questions back.

When they reach my phone is the bot's part (0.64.0 and later). It does not ring for each question as it is
handed in: the questions of a To do page go out in three rounds a day, at 07:30, 12:30 and 18:30 Jakarta time,
each open for an hour, three at most in a round over all my computers together. The first of a round rings,
the others come without a sound, and the same question goes out once a day. What has no room waits for a
later round. A question an agent asks by itself (ask.py, any other id) still comes at once.

What comes, and what does not:

- Only a button that needs nothing on this computer's screen (hub.phone_allowed). One that opens a window, a
  file or a sign-in stays in the app.
- A button that wants my own words (Write my own) comes too: I tap it and type the answer in the chat, or type
  it as an answer to the question's message, and it runs here with those words. Without it a message nobody
  suggested an answer for came with "Skip" and "Ask me tomorrow" alone, and there was nothing to answer it with.
- Where the item has an address (the comment on Dev.to, the message on Bluesky), a button opens it.
- The words of a mail that waits for a Gmail answer never leave this computer.
- A direct message to me, and what a mail in the inbox is about, are another person's private words. They come
  only after I said so, once, to a question the bot asks when the first of them waits. A public comment and
  the answer suggested for it come as they are: I have to read them to decide.
- A question whose words do not fit whole (600 characters) stays in the app when it shows another person's
  words: who taps Send has to have read all of what is sent.
- At most 6 of these questions are open at a time, the urgent ones first; the next come as I answer.

Every question has one more button, "Ask me tomorrow": it runs nothing, and the question comes again a day
later if the item is still there. So does any question whose item is still on the To do page a day after my
tap. An item that left the page takes its question back. A button that did not work is handed in again at
once, one time, with the reason above it; the bot sends it in a round of the next day.

A tap never runs twice: the action is written down before it starts (modules/botfeed/todo_asks.json,
git-ignored). If this computer went down in the middle, the message says that it may not have gone through,
and nothing is tried again by itself.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

import ask
import botfeed

STATE_FILE = botfeed.PRIVATE / "todo_asks.json"
LOCK_FILE = botfeed.PRIVATE / "todo_asks.lock"
OPEN_MOST = 6                           # of the 12 questions a computer may have open; the rest is for agents and lanes
LATER = "Ask me tomorrow"
WRITE = "Write my own"                  # the word on the button for my own words, when the item's own cannot stand there
NO_WORDS = "No words came with it. Nothing was done."
AGAIN_AFTER = timedelta(hours=20)       # "tomorrow": the question comes again when its item is still there
LOOK_EVERY = timedelta(minutes=30)      # the task of its own reads the To do page this often; a tap is acted on at every round
FEED_GAP = timedelta(minutes=9)         # a feed starts no round when one ran this short a time ago
GONE_ROUNDS = 2                         # an item has to be off the page for this many rounds before its question is taken back
LOCK_OLD = 600                          # seconds after which a round that never ended no longer holds the lock
REASON_MOST = 160
TASK_NAME = "To do by the bot"          # Windows; on a Mac the launchd agent is "todo-asks"
TASK_PATH = "\\ReachPilot\\"
MAC_TASK = "todo-asks"
MINUTES = 10

WORDS_ID = "todo-private-words"
WORDS_YES, WORDS_NO = "Yes, show them here", "No, keep them in the app"
WORDS_TEXT = ("Some To do items show another person's private words: a direct message to you, or what a mail in your inbox is about. "
              "To settle them with a button you have to read them here, in Telegram.\n\n"
              "May those come here too? Public comments come anyway. The words of a mail that waits for a Gmail answer never come.")
TRY_FILE = botfeed.PRIVATE / "todo_try.json"   # there while the try is asked for; my tap on "Try it" takes it away
TRY_ACTION = "todoask:try"
TRY_ITEM = {"priority": 0, "module": "ReachPilot", "title": "A try of the To do buttons",
            "detail": "Tap \"Try it\": this computer answers under this message at its next round (10 minutes at most with the task of its own), and changes nothing.",
            "action": TRY_ACTION, "action_label": "Try it", "links": []}
TRY_DONE = "It works: your tap came back to this computer and ran. Nothing was changed."
UNSURE = "This computer stopped while it ran this. It may not have gone through: look in ReachPilot before you do it again."
NOT_NEEDED = "Action no longer offered. Nothing ran; check the item in ReachPilot."


# ---------------------------------------------------------------- the questions of a To do page

def ident(names: list[str]) -> str:
    """The id of a question, made of the names of its buttons: the title of an item changes with every count
    ("3 comments wait", then "4"), and a new id would ask again and ring my phone each time."""
    return "t-" + hashlib.sha256("\n".join(sorted(names)).encode("utf-8")).hexdigest()[:16]


def buttons_of(pairs: list[tuple[str, str]]) -> tuple[list[str], dict, list[str]]:
    """[(label, name)] -> the words on the buttons, {word: name}, and lines for the question.
    Labels that are too long for a button, or twice the same, become numbers explained in the question."""
    labels = [ask.clean_choice(label) or "Do it" for label, _ in pairs]
    lowered = [label.lower() for label in labels]
    plain = all(ask.units(label) <= ask.CHOICE_MOST for label in labels) and len(set(lowered)) == len(lowered) and LATER.lower() not in lowered
    choices = labels if plain else [str(number + 1) for number in range(len(labels))]
    lines = [] if plain else [f"{number + 1} = {label}" for number, label in enumerate(labels)]
    names = {choice: name for choice, (_, name) in zip(choices, pairs)}
    return (choices + [LATER] if len(choices) < ask.CHOICES_MOST else choices), names, lines


def wants_words(button: dict) -> bool:
    """A button that asks for my own words: its name ends in | and the words follow it (replies:say:<key>|<words>),
    as the dashboard sends them."""
    most = button.get("most")
    return bool(button.get("ask")) and button["name"].endswith("|") and isinstance(most, int) and not isinstance(most, bool) and most >= 1


def write_of(button: dict, at: int, choices: list[str]) -> dict | None:
    """What the bot is told of that button (ask.py: write). None when it cannot have a word of its own."""
    taken = [choice.lower() for choice in choices]
    for label in (ask.clean_choice(button.get("label")), WRITE):
        if label and ask.units(label) <= ask.CHOICE_MOST and label.lower() not in taken:
            return {"label": label, "ask": str(button.get("ask") or ""), "most": min(button["most"], ask.WRITE_MOST), "at": min(at, len(choices))}
    return None


def open_of(url: object) -> dict | None:
    """A button that opens the item where it is: the word on it names the site. None for what is no https address."""
    address = str(url or "").strip()
    if not address.startswith("https://"):
        return None
    host = address[8:].split("/")[0].split("?")[0].removeprefix("www.")
    label = f"Open {host}"
    return {"label": label if host and ask.units(label) <= ask.CHOICE_MOST else "Open it", "url": address}


def questions(todo: list, allowed) -> list[dict]:
    """What the To do page can ask through the bot, the urgent first:
    [{"id", "text", "choices", "names": {word on a button: the action it runs}, "about", "private"}], and where
    the item has them "write" (the button for my own words, as ask.py takes it) with "typed" ({"word": the word
    on that button, "name": the action my words are added to}), and "open" (a button that opens the item)."""
    found, seen = [], set()

    def add(pairs, head, body, private, must_fit, words=None, url=None):
        pairs = [(label, name) for label, name in pairs][: ask.CHOICES_MOST]
        choices, names, lines = buttons_of(pairs)
        text = "\n\n".join(part for part in (head, body, "\n".join(lines)) if part)
        at, button = words or (0, None)
        write = write_of(button, at, choices) if button else None
        if not pairs and not write:
            return
        name = ident([action for _, action in pairs] + ([button["name"]] if write else []))
        if name in seen or (must_fit and not ask.whole(text)):
            return
        made = None
        # An address the bot would not take (something in it stays here) costs the button that opens it, not the question.
        for link in (open_of(url), None):
            try:
                made = ask.made(text, choices, name, write, link)
                break
            except ValueError:
                continue
        if made is None:
            return
        seen.add(name)
        found.append({"id": made["id"], "text": made["text"], "choices": made["choices"], "names": names,
                      "about": botfeed.tidy(head, 90), "private": private, **ask.extras(made),
                      **({"typed": {"word": made["write"]["label"], "name": button["name"]}} if write else {})})

    items = [item for item in todo or [] if isinstance(item, dict)]
    for item in sorted(items, key=lambda item: item.get("priority") if isinstance(item.get("priority"), int) else 9):
        module, title = str(item.get("module") or "To do"), str(item.get("title") or "")
        action = item.get("action")
        if isinstance(action, str) and allowed(action):
            # ReachPilot's own sentences: they may be cut, the button says what it does.
            add([(str(item.get("action_label") or "Do it"), action)], f"{module} \u00b7 {title}", str(item.get("detail") or ""), False, False)
        for link in item.get("links") or []:
            if not isinstance(link, dict) or link.get("mail"):  # the words of a mail stay on this computer
                continue
            buttons = [button for button in link.get("actions") or []
                       if isinstance(button, dict) and isinstance(button.get("name"), str) and allowed(button["name"])]
            pairs = [(str(button.get("label") or ""), button["name"]) for button in buttons if not button.get("ask")]
            # The first button that wants my own words, and how many of the others stand before it.
            words = next(((sum(1 for before in buttons[:place] if not before.get("ask")), button)
                          for place, button in enumerate(buttons) if wants_words(button)), None)
            if pairs or words:
                add(pairs, f"{module} \u00b7 {link.get('label') or title}", str(link.get("note") or "").replace(" \u00b7 ", "\n"),
                    bool(link.get("private")), True, words, link.get("url"))
    return found


def with_try(todo: list, allowed, run, file: Path = TRY_FILE) -> tuple[list, object, object]:
    """The page, the list of buttons and what runs one, with the try on top while it is asked for
    (python todoask.py try). The tap on "Try it" ends the try and runs nothing else."""
    if not file.exists():
        return todo, allowed, run

    def do(arguments: list[str]) -> tuple[int, str]:
        if arguments == [TRY_ACTION]:
            try:
                file.unlink()
            except OSError:
                pass
            return 0, TRY_DONE
        return run(arguments)

    return [TRY_ITEM, *(todo or [])], (lambda name: name == TRY_ACTION or allowed(name)), do


# ---------------------------------------------------------------- what is kept on this computer

def load(file: Path = STATE_FILE) -> dict:
    """{"round": when the last round ran, "looked": when the To do page was last read, "private_words": "yes" or "no",
    "asks": {id: {"names", "about", "ran": None or {"at", "name", "code", "line"}, "failed", "missing", "again"}}}."""
    found = botfeed.read_json(file, {})
    state = found if isinstance(found, dict) else {}
    asks = state.get("asks")
    state["asks"] = {name: entry for name, entry in asks.items() if isinstance(entry, dict) and isinstance(entry.get("names"), dict)} if isinstance(asks, dict) else {}
    return state


def save(state: dict, file: Path = STATE_FILE) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=str(file.parent), prefix="todo-", suffix=".tmp")
    with os.fdopen(handle, "w", encoding="utf-8") as written:
        written.write(json.dumps(state, ensure_ascii=False, indent=1) + "\n")
    os.replace(temporary, file)


@contextlib.contextmanager
def locked(file: Path = LOCK_FILE, old: float = LOCK_OLD):
    """One round at a time, so a tap cannot be acted on by two of them. -> whether this round has the turn."""
    file.parent.mkdir(parents=True, exist_ok=True)
    try:
        if time.time() - file.stat().st_mtime > old:
            file.unlink()
    except OSError:
        pass
    try:
        os.close(os.open(str(file), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        yield False
        return
    try:
        yield True
    finally:
        try:
            file.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------- a round

def waiting_taps(state: dict, asks_file: Path = ask.ASKS_FILE) -> bool:
    """Whether I tapped something that has not been acted on yet."""
    return any(not entry.get("ran") and ask.answer_of(name, asks_file) is not None for name, entry in state["asks"].items())


def act(state: dict, offered: set, run, now: datetime, asks_file: Path, keep_state, log) -> bool:
    """Runs the button of every tap that came, once. -> whether anything changed."""
    changed = False
    stamp = botfeed.local_iso(now)
    for name, entry in state["asks"].items():
        ran = entry.get("ran")
        if ran:
            if ran.get("code") is None:  # written down as started, and never as ended
                ran.update({"code": 1, "line": UNSURE})
                ask.tell(name, UNSURE, asks_file, now)
                log(f"to do by the bot: {entry.get('about', name)}: started at {ran.get('at', '?')} and never ended; not tried again")
                changed = True
            continue
        word = ask.answer_of(name, asks_file)
        if word is None:
            continue
        changed = True
        action = entry["names"].get(word)
        typed = entry.get("typed") if isinstance(entry.get("typed"), dict) else {}
        said = ""
        if typed and word == typed.get("word") and action is None:  # my own words: they are added to the button's name
            action, said = str(typed.get("name") or ""), ask.words_of(name, asks_file) or ""
            if not said:
                entry["ran"] = {"at": stamp, "name": action, "code": 1, "line": NO_WORDS}
                ask.tell(name, NO_WORDS, asks_file, now)
                continue
        if action is None and word != LATER:
            line = "Choice no longer matches. Nothing ran; open the current To do item."
            entry["ran"] = {"at": stamp, "name": "", "code": 1, "line": line}
            ask.tell(name, line, asks_file, now)
            continue
        if action is None:  # "Ask me tomorrow"
            entry["ran"] = {"at": stamp, "name": "", "code": 0, "line": ""}
            ask.tell(name, "Deferred until tomorrow; nothing ran.", asks_file, now)
            continue
        if action not in offered:
            entry["ran"] = {"at": stamp, "name": action, "code": 0, "line": NOT_NEEDED}
            ask.tell(name, NOT_NEEDED, asks_file, now)
            log(f"to do by the bot: {entry.get('about', name)}: {word}: no longer on the To do page, nothing was run")
            continue
        entry["ran"] = {"at": stamp, "name": action, "code": None, "line": ""}
        keep_state()  # before the action: whatever happens now, this tap does not run a second time
        try:
            code, line = run([action + said])  # what was typed is kept with the answer (asks.json), not here
        except Exception as problem:  # phone_action.main catches what the action raises; this is for anything else
            code, line = 1, f"{type(problem).__name__}: {problem}"
        line = " ".join(str(line or "").split())
        entry["ran"].update({"code": int(code), "line": botfeed.tidy(line, ask.TOLD_MOST)})
        if code != 0:
            entry["failed"] = int(entry.get("failed") or 0) + 1
            if entry["failed"] == 1:
                entry["again"] = botfeed.tidy(line, REASON_MOST) or "no reason given"
            ask.tell(name, "That did not work: " + (line or "no reason given"), asks_file, now)
        else:
            ask.tell(name, line or "Done.", asks_file, now)
        keep_state()
        log(f"to do by the bot: {entry.get('about', name)}: {word}: {'done' if code == 0 else 'did not work'}: {botfeed.tidy(line, 120)}")
    return changed


def private_words(state: dict, needed: bool, now: datetime, asks_file: Path) -> tuple[str, bool]:
    """Whether another person's private words may go to the bot: ("yes", "no" or "" while I did not say), and
    whether anything changed. Asked once, when the first such item waits; the answer is kept for good."""
    said = state.get("private_words")
    if said in ("yes", "no"):
        return said, False
    word = ask.answer_of(WORDS_ID, asks_file)
    if word is not None:
        state["private_words"] = "yes" if word == WORDS_YES else "no"
        state["private_words_at"] = botfeed.local_iso(now)
        ask.drop(WORDS_ID, asks_file, now)
        return state["private_words"], True
    if needed and not any(one["id"] == WORDS_ID for one in ask.read(asks_file)):
        try:
            ask.ask(WORDS_TEXT, [WORDS_YES, WORDS_NO], WORDS_ID, asks_file, now)
            return "", True
        except ValueError:
            pass
    return "", False


def a_round(todo: list, allowed, run, sync, now: datetime | None = None, state_file: Path = STATE_FILE,
            asks_file: Path = ask.ASKS_FILE, log=None) -> dict:
    """One round over a To do page. -> {"ran": how many taps were acted on, "asked", "back": taken back, "held": private
    ones that wait for my word, "left": more than fit now}. sync() hands the bot the questions and takes the taps."""
    now = now or datetime.now()
    log = log or botfeed.log
    state = load(state_file)
    sync()  # the taps that came since the last feed
    wanted = questions(todo, allowed)
    offered = {action for question in wanted for action in [*question["names"].values(), *([question["typed"]["name"]] if question.get("typed") else [])]}
    before = sum(1 for entry in state["asks"].values() if entry.get("ran"))
    changed = act(state, offered, run, now, asks_file, lambda: save(state, state_file), log)
    result = {"ran": sum(1 for entry in state["asks"].values() if entry.get("ran")) - before, "asked": 0, "back": 0, "held": 0, "left": 0}

    said, spoke = private_words(state, any(question["private"] for question in wanted), now, asks_file)
    changed = changed or spoke
    result["held"] = sum(1 for question in wanted if question["private"]) if said != "yes" else 0
    by_id = {question["id"]: question for question in wanted if said == "yes" or not question["private"]}

    kept = {one["id"]: one for one in ask.read(asks_file)}
    for name in list(state["asks"]):
        entry = state["asks"][name]
        record = kept.get(name)
        if name not in by_id:
            entry["missing"] = int(entry.get("missing") or 0) + 1
            if entry["missing"] >= GONE_ROUNDS or record is None:  # off the page: the question is taken back
                if ask.drop(name, asks_file, now) and not (record or {}).get("answer"):
                    result["back"] += 1
                del state["asks"][name]
                changed = True
            continue
        entry["missing"] = 0
        got = botfeed.parse_time(((record or {}).get("answer") or {}).get("got", ""))
        if record is None or (got is not None and now - got >= AGAIN_AFTER and not entry.get("again")):
            ask.drop(name, asks_file, now)  # forgotten, or answered a day ago and still on the page: asked anew below
            del state["asks"][name]
            changed = True

    # A question of the To do page that this file knows nothing of (todo_asks.json was lost): whether its tap
    # ran is not known, so it is taken back, and asked anew in the next round, when the bot has let go of it.
    kept = {one["id"]: one for one in ask.read(asks_file)}
    lost = {name for name, record in kept.items() if name.startswith("t-") and record.get("tells") and name not in state["asks"]}
    for name in lost:
        ask.drop(name, asks_file, now)
        del kept[name]
        changed = True

    waiting = sum(1 for name in state["asks"] if name in kept and not kept[name].get("answer"))
    for question in by_id.values():
        entry = state["asks"].get(question["id"])
        if (entry and not entry.get("again")) or question["id"] in lost:
            continue
        text = question["text"]
        if entry:  # the button did not work: handed in once more, at once, with the reason above it (the bot sends it in a later round)
            text = f"That did not work: {entry.pop('again')}\n\n{text}"
            changed = True
            if not ask.whole(text):
                continue
        if waiting >= OPEN_MOST:
            result["left"] += 1
            continue
        try:
            ask.ask(text, question["choices"], question["id"], asks_file, now, tells=True, write=question.get("write"), open=question.get("open"))
        except ValueError:  # 12 questions of this computer are open already
            result["left"] += 1
            continue
        state["asks"][question["id"]] = {"names": question["names"], "about": question["about"], "ran": None,
                                         "failed": int((entry or {}).get("failed") or 0), "missing": 0,
                                         **({"typed": question["typed"]} if question.get("typed") else {})}
        waiting += 1
        result["asked"] += 1
        changed = True

    state["round"] = state["looked"] = botfeed.local_iso(now)
    save(state, state_file)
    if changed:
        sync()  # the new questions are asked now, and the messages of the taps say what came of them
    return result


def withdraw(state_file: Path = STATE_FILE, asks_file: Path = ask.ASKS_FILE, now: datetime | None = None) -> int:
    """Switched off: every question of the To do page is taken back. -> how many."""
    state = load(state_file)
    names = [*state["asks"], WORDS_ID]
    count = sum(1 for name in names if ask.drop(name, asks_file, now))
    if state["asks"]:
        state["asks"] = {}
        save(state, state_file)
    return count


def checked_runner(run, refresh, allowed):
    """Run exactly once. Re-read the To do list before reporting success, never infer delivery."""
    def checked(arguments):
        code, message = run(arguments)
        if code:
            return code, message
        action = arguments[0]
        try:
            latest = refresh()
            if not isinstance(latest, list):
                raise ValueError("No task list")
            remaining = questions(latest, allowed)
            still_open = any(
                action in item["names"].values() or
                (item.get("typed") and action.startswith(item["typed"]["name"]))
                for item in remaining
            )
        except Exception:
            return 0, "Ran once; could not verify. Check ReachPilot before trying again."
        detail = str(message or "").strip()
        if detail.lower() in ("done", "done.", "ok", "ok."):
            detail = ""
        if still_open:
            return 0, ("Still open after one run. Review To do in ReachPilot before retrying. " + detail).strip()
        return 0, ("No longer offered in To do. " + detail).strip()
    return checked


def run(look_every: timedelta | None = None, now: datetime | None = None) -> int:
    """A round on this computer's own To do page. look_every: read the page only when it was not read for this
    long, or when a tap waits (the task of its own, every 10 minutes); None reads it every time."""
    config = botfeed.load_config()
    if config.get("todo_asks") is False:
        if withdraw():
            ask.sync()
            botfeed.log("to do by the bot: switched off (\"todo_asks\": false); its questions are taken back")
        return 0
    if not str(config.get("worker") or "").strip():
        return 0  # no bot to ask through
    now = now or datetime.now()
    with locked() as mine:
        if not mine:
            return 0  # another round is at work
        state = load()
        if look_every is not None:
            if ask.listed() or ask.to_tell():  # nothing asked and nothing to say: the bot is not called for it
                ask.sync()
            looked = botfeed.parse_time(state.get("looked", ""))
            if looked is not None and now - looked < look_every and not waiting_taps(state):
                state["round"] = botfeed.local_iso(now)
                save(state)
                return 0
        import dashboard  # here, not at the top: it loads the private modules and the local database
        import hub
        import phone_action

        try:
            todo = dashboard.build_data()["hub"]["todo"]
        except Exception as problem:  # a page that cannot be read takes no question back and asks none
            botfeed.log(f"to do by the bot: the To do page could not be read: {type(problem).__name__}: {botfeed.tidy(problem, 160)}")
            return 1
        checked = checked_runner(phone_action.main, lambda: dashboard.build_data()["hub"]["todo"], hub.phone_allowed)
        result = a_round(*with_try(todo, hub.phone_allowed, checked), ask.sync, now)
    if result["ran"] or result["asked"] or result["back"]:
        botfeed.log(f"to do by the bot: {result['ran']} tap(s) acted on, {result['asked']} asked, {result['back']} taken back"
                    + (f", {result['held']} wait for my word on private words" if result["held"] else "")
                    + (f", {result['left']} more come as I answer" if result["left"] else ""))
    return 0


def after_feed() -> None:
    """What botfeed.py and appfeed.py call when they have sent: a round, unless one ran a moment ago (the task of
    its own). Whatever goes wrong here is written to the log and never stops a feed."""
    try:
        last = botfeed.parse_time(load().get("round", ""))
        if last is None or datetime.now() - last >= FEED_GAP:
            run()
    except Exception as problem:
        botfeed.log(f"to do by the bot: the round failed: {type(problem).__name__}: {botfeed.tidy(problem, 160)}")


def try_it() -> int:
    """One question that changes nothing, asked now: the whole way from the To do page to my tap and back."""
    config = botfeed.load_config()
    if config.get("todo_asks") is False or not str(config.get("worker") or "").strip():
        print("not asked: the To do questions are switched off (\"todo_asks\": false), or there is no Worker address in modules/botfeed/config.json")
        return 1
    TRY_FILE.parent.mkdir(parents=True, exist_ok=True)
    TRY_FILE.write_text(json.dumps({"asked": botfeed.local_iso(datetime.now())}) + "\n", encoding="utf-8")
    code = run()
    name = ident([TRY_ACTION])
    kept = next((one for one in ask.read() if one["id"] == name), None)
    if code != 0 or kept is None:
        print("not asked: the round did not go through (another one may be at work); it is asked by the next round. See botfeed.log")
        return 1
    print("asked: \"A try of the To do buttons\" is with the bot. It comes with the bot's next round of To do questions"
          " (07:30, 12:30 or 18:30 Jakarta time, each open for an hour; at once when one is open and has room). Tap \"Try it\" in Telegram:"
          " the next round answers under the message"
          + ("." if installed() else "; without the task of its own (python todoask.py install) that is the next feed."))
    return 0


def installed() -> bool:
    """Whether the task of its own is there (a guess is enough: it only words a sentence)."""
    import machine

    if not machine.IS_WINDOWS:
        try:
            return machine.task_plist_path(MAC_TASK).exists()
        except Exception:
            return False
    done = subprocess.run(["schtasks", "/Query", "/TN", TASK_PATH + TASK_NAME], capture_output=True, text=True,
                          creationflags=machine.NO_WINDOW)
    return done.returncode == 0


def show() -> int:
    import dashboard
    import hub

    todo = dashboard.build_data()["hub"]["todo"]
    wanted = questions(todo, hub.phone_allowed)
    said = load().get("private_words") or "not asked yet"
    print(f"{len(todo)} items on the To do page, {len(wanted)} can be asked through the bot (private words: {said})")
    for question in wanted:
        buttons = list(question["choices"])
        if question.get("write"):
            buttons.insert(question["write"]["at"], question["write"]["label"] + " (typed)")
        if question.get("open"):
            buttons.append(question["open"]["label"] + " (a link)")
        print(f"\n{question['id']}  [{' | '.join(buttons)}]{'  (private words)' if question['private'] else ''}")
        print("    " + question["text"].replace("\n", "\n    "))
    return 0


def install() -> int:
    """Every 10 minutes, hidden: Task Scheduler on Windows, launchd on a Mac."""
    import machine

    script = botfeed.CODE_DIR / "todoask.py"
    if not machine.IS_WINDOWS:
        print(machine.install_task(MAC_TASK, [sys.executable, str(script), "task"], botfeed.CODE_DIR, every_minutes=MINUTES, limit_minutes=5))
        return 0
    order = f"""
$action = New-ScheduledTaskAction -Execute '{machine.hidden_python()}' -Argument '"{script}" task' -WorkingDirectory '{botfeed.CODE_DIR}'
$often = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes {MINUTES})
$settings = New-ScheduledTaskSettingsSet -Priority 6 -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskPath '{TASK_PATH}' -TaskName '{TASK_NAME}' -Action $action -Trigger $often -Settings $settings `
    -Description 'ReachPilot bot: the buttons of the To do page as questions in Telegram, and the taps that came back.' -Force | Out-Null
Get-ScheduledTask -TaskPath '{TASK_PATH}' -TaskName '{TASK_NAME}' | Select-Object TaskName, State
"""
    done = subprocess.run(["powershell", "-NoProfile", "-Command", order], capture_output=True, text=True)
    print((done.stdout or done.stderr).strip())
    return done.returncode


# ---------------------------------------------------------------- offline checks

def selftest() -> int:
    failures = []

    def check(name: str, got, wanted) -> None:
        if got != wanted:
            failures.append(f"{name}: got {got!r}, wanted {wanted!r}")

    phone = {"jobs_search_now", "linkedin_toggle_pause"}

    def allowed(name: str) -> bool:
        return name in phone or name.split(":")[0] in ("replies", "inbox") and name.split(":")[1] in ("send", "skip", "answer", "say")

    def comment(key: str, private: bool = False, draft: str = "Thank you, that helps.") -> dict:
        return {"label": f"Bluesky {'message' if private else 'comment'} from @ana", "url": "https://example.com/" + key, "private": private,
                "note": f"How do I install it? \u00b7 Suggested answer: {draft}",
                "actions": [{"name": f"replies:send:{key}", "label": "Send"},
                            {"name": f"replies:say:{key}|", "label": "Write my own", "ask": "Your answer", "most": 300},
                            {"name": f"replies:skip:{key}", "label": "Skip"}]}

    def of_comment(key: str) -> str:
        return ident([f"replies:send:{key}", f"replies:say:{key}|", f"replies:skip:{key}"])

    def page(*links, count: int = 3, paused: bool = True, extra: list | None = None) -> list:
        items = [
            {"priority": 3, "module": "Platforms", "title": "Connect Bluesky", "detail": "About 2 minutes.", "action": "channels_setup", "action_label": "Connect platforms", "links": []},
            {"priority": 2, "module": "Replies", "title": f"{count} comment(s) or message(s) wait for an answer", "detail": "Nothing is sent until you choose.",
             "action": None, "action_label": None, "links": list(links)},
            {"priority": 2, "module": "Gmail", "title": "1 mail waits for your answer", "detail": "", "action": None, "action_label": None,
             "links": [{"label": "Ken: An offer", "url": "", "note": "The salary is ...", "mail": True, "actions": [{"name": "replies:send:mail", "label": "Send"}]}]},
        ]
        if paused:
            items.append({"priority": 1, "module": "LinkedIn", "title": "LinkedIn posting is paused", "detail": "No posts go out while the PAUSE switch is on.",
                          "action": "linkedin_toggle_pause", "action_label": "Resume posting", "links": []})
        return items + (extra or [])

    asked = questions(page(comment("k1"), comment("k2", private=True)), allowed)
    check("a button that needs the screen and a mail do not come",
          [(one["about"], one["choices"], one["private"]) for one in asked],
          [("LinkedIn \u00b7 LinkedIn posting is paused", ["Resume posting", LATER], False),
           ("Replies \u00b7 Bluesky comment from @ana", ["Send", "Skip", LATER], False),
           ("Replies \u00b7 Bluesky message from @ana", ["Send", "Skip", LATER], True)])
    check("the words of a question", asked[1]["text"], "Replies \u00b7 Bluesky comment from @ana\n\nHow do I install it?\nSuggested answer: Thank you, that helps.")
    check("each button knows its action", [asked[0]["names"], asked[1]["names"]],
          [{"Resume posting": "linkedin_toggle_pause"}, {"Send": "replies:send:k1", "Skip": "replies:skip:k1"}])
    check("the button for my own words comes as one that takes typed words, at its place, and the item can be opened",
          [asked[1].get("write"), asked[1].get("typed"), asked[1].get("open"), "write" in asked[0], "open" in asked[0]],
          [{"label": "Write my own", "ask": "Your answer", "most": 300, "at": 1}, {"word": "Write my own", "name": "replies:say:k1|"},
           {"label": "Open example.com", "url": "https://example.com/k1"}, False, False])

    def direct(*actions, url: str = "https://www.bsky.app/messages/abc", mail: bool = False) -> list:
        return [{"priority": 2, "module": "Replies", "title": "1 message waits", "detail": "", "action": None, "links": [
            {"label": "Bluesky message from @ana", "url": url, "note": "Hello there \u00b7 Needs your own words: Write my own sends them, Skip leaves it unanswered",
             "mail": mail, "actions": list(actions)}]}]

    say = {"name": "replies:say:k4|", "label": "Write my own", "ask": "Your answer to @ana on Bluesky (up to 500 characters)", "most": 500}
    skip = {"name": "replies:skip:k4", "label": "Skip"}
    bare = questions(direct(say, skip), allowed)[0]
    check("a message nobody suggested an answer for can be answered: my own words, or Skip",
          [bare["choices"], bare["write"], bare["names"], bare["typed"], bare["open"], bare["text"].splitlines()[-1], bare["id"] == ident(["replies:say:k4|", "replies:skip:k4"])],
          [["Skip", LATER], {"label": "Write my own", "ask": say["ask"], "most": 500, "at": 0}, {"Skip": "replies:skip:k4"}, {"word": "Write my own", "name": "replies:say:k4|"},
           {"label": "Open bsky.app", "url": "https://www.bsky.app/messages/abc"}, "Needs your own words: Write my own sends them, Skip leaves it unanswered", True])
    alone = questions(direct(say), allowed)[0]
    check("a button for my own words alone is a question too", [alone["choices"], alone["write"]["at"], alone["names"]], [[LATER], 0, {}])
    check("what it cannot be", [
        [one.get("write") for one in questions(direct({**say, "name": "gmail:say:k4|"}, skip), allowed)],            # not a button for the phone
        [one.get("write") for one in questions(direct({**say, "name": "replies:say:k4"}, skip), allowed)],             # its name takes no words
        [one.get("write") for one in questions(direct({**say, "most": 0}, skip), allowed)],                            # no number of characters
        questions(direct({**say, "name": "gmail:say:k4|"}), allowed), questions(direct(say, skip, mail=True), allowed)],  # nothing left to ask; a mail
        [[None], [None], [None], [], []])
    check("a word that is taken, or too long for a button, becomes Write my own; six other buttons leave it its place",
          [questions(direct({**say, "label": "skip"}, skip), allowed)[0]["write"]["label"], questions(direct({**say, "label": "Write an answer of my own to this person"}, skip), allowed)[0]["write"]["label"],
           questions(direct({**say, "label": LATER}, skip), allowed)[0]["write"]["label"], questions(direct({**say, "most": 5000}, skip), allowed)[0]["write"]["most"],
           questions(direct(*[{"name": f"inbox:answer:k:{number}", "label": f"Choice {number}"} for number in range(6)], say), allowed)[0]["write"]["at"]],
          [WRITE, WRITE, WRITE, ask.WRITE_MOST, 6])
    check("an address that is none, or holds what stays here, costs the button that opens it and not the question",
          [[one.get("open") for one in questions(direct(say, skip, url=url), allowed)] for url in ("", "http://example.com/a", "https://mail.example.com/?from=ken@example.com", "https://" + "a" * 40 + ".example.com/x")],
          [[None], [None], [None], [{"label": "Open it", "url": "https://" + "a" * 40 + ".example.com/x"}]])
    check("the id is made of the buttons, not of the title", [questions(page(comment("k1"), count=4), allowed)[1]["id"] == asked[1]["id"], asked[1]["id"] == of_comment("k1"),
                                                              asked[1]["id"] != asked[2]["id"], len(asked[1]["id"]) <= ask.ID_MOST], [True, True, True, True])
    check("another person's words that do not fit whole stay in the app", [one["about"] for one in questions(page(comment("k1", draft="word " * 130), paused=False), allowed)], [])
    long_own = questions(page(paused=False, extra=[{"priority": 1, "module": "Jobs", "title": "Today's job search failed", "detail": "It retries. " * 80,
                                                    "action": "jobs_search_now", "action_label": "Search now", "links": []}]), allowed)
    check("ReachPilot's own sentences may be cut", [len(long_own), long_own[0]["text"].endswith("\u2026"), long_own[0]["choices"]], [1, True, ["Search now", LATER]])
    numbered = questions([{"priority": 1, "module": "Launch", "title": "Lelet: no answer came", "detail": "Seven days.", "links": [],
                           "action": "jobs_search_now", "action_label": "No answer: send the follow-up now"}], allowed)[0]
    check("a label too long for a button becomes a number", [numbered["choices"], numbered["names"], numbered["text"].splitlines()[-1]],
          [["1", LATER], {"1": "jobs_search_now"}, "1 = No answer: send the follow-up now"])
    twice = questions(page(comment("k1"), comment("k1"), paused=False), allowed)
    check("the same buttons twice are one question, and a broken page asks nothing", [len(twice), questions(None, allowed), questions(["x", {"links": "y"}], allowed)], [1, [], []])
    six = questions([{"priority": 1, "module": "Email", "title": "Inbox", "detail": "", "action": None, "links": [
        {"label": "Six", "note": "", "actions": [{"name": f"inbox:answer:k:{number}", "label": f"Choice {number}"} for number in range(7)]}]}], allowed)[0]
    check("six buttons at most, and then none to put it off", [len(six["choices"]), LATER in six["choices"]], [6, False])

    noon = datetime(2026, 12, 8, 12, 0)
    with tempfile.TemporaryDirectory() as folder:
        state_file, asks_file = Path(folder) / "todo_asks.json", Path(folder) / "asks.json"
        ran, logged, taps, synced = [], [], [], []
        outcome = {"code": 0, "line": "Reply sent."}
        clock = {"now": noon}

        def do(arguments):
            ran.append(arguments[0])
            return outcome["code"], outcome["line"]

        def sync():
            """The Worker: hands back the taps made since, as ask.took reads them. A tap is on one message: it is
            handed back once here, and is not there for a question that is asked anew under the same id."""
            synced.append({"asks": [one["id"] for one in ask.listed(asks_file)], "told": ask.to_tell(asks_file)})
            answers = []
            for tap in list(taps):
                name, word, said = (*tap, "")[:3]  # (id, the word on the button), and what I typed when it is the one for my words
                found = next((one for one in ask.read(asks_file) if one["id"] == name), None)
                if found and word in found["choices"]:
                    answers.append({"id": name, "choice": found["choices"].index(word)})
                elif found and said and (found.get("write") or {}).get("label") == word:
                    answers.append({"id": name, "choice": len(found["choices"]), "text": word, "said": said})
                taps.remove(tap)
            ask.took(200, json.dumps({"asks": 0, "asked": 0, "answers": answers, "told": len(synced[-1]["told"])}), asks_file, clock["now"])

        def go(todo, when=noon):
            clock["now"] = when
            return a_round(todo, allowed, do, sync, when, state_file, asks_file, logged.append)

        first = go(page(comment("k1"), comment("k2", private=True)))
        reply, pause = of_comment("k1"), ident(["linkedin_toggle_pause"])
        check("the first round asks, and holds the private one until I said so",
              [first, sorted(one["id"] for one in ask.read(asks_file)) == sorted([reply, pause, WORDS_ID]), ran],
              [{"ran": 0, "asked": 2, "back": 0, "held": 1, "left": 0}, True, []])
        check("the bot is handed them in the same round", [len(synced), sorted(synced[-1]["asks"]) == sorted([reply, pause, WORDS_ID])], [2, True])
        check("the same page again asks nothing, also when a title counts on", [go(page(comment("k1"), comment("k2", private=True), count=7)), len(synced)],
              [{"ran": 0, "asked": 0, "back": 0, "held": 1, "left": 0}, 3])
        taps.append((reply, "Send"))
        acted = go(page(comment("k1"), comment("k2", private=True)))
        check("a tap runs its button once", [acted["ran"], ran, ask.to_tell(asks_file), synced[-1]["told"]], [1, ["replies:send:k1"], [], [{"id": reply, "text": "Reply sent."}]])
        check("the action was written down", [load(state_file)["asks"][reply]["ran"]["name"], load(state_file)["asks"][reply]["ran"]["code"], logged[-1]],
              ["replies:send:k1", 0, "to do by the bot: Replies \u00b7 Bluesky comment from @ana: Send: done: Reply sent."])
        go(page(comment("k1"), comment("k2", private=True)))
        check("the next rounds do not run it again", ran, ["replies:send:k1"])
        go(page(comment("k2", private=True)))
        check("an item that left the page keeps its question for one more round", reply in load(state_file)["asks"], True)
        go(page(comment("k2", private=True)))
        check("then it is forgotten", [reply in load(state_file)["asks"], ask.answer_of(reply, asks_file)], [False, None])

        taps.append((WORDS_ID, WORDS_YES))
        yes = go(page(comment("k2", private=True)))
        message = of_comment("k2")
        check("after my yes the private one is asked, and the yes is kept for good",
              [yes["asked"], yes["held"], load(state_file)["private_words"], ask.answer_of(WORDS_ID, asks_file), message in load(state_file)["asks"]], [1, 0, "yes", None, True])

        taps.append((pause, LATER))
        go(page(comment("k2", private=True)))
        check("Ask me tomorrow runs nothing", [ran, load(state_file)["asks"][pause]["ran"]["name"], ask.listed(asks_file) == [one for one in ask.listed(asks_file) if one["id"] != pause]],
              [["replies:send:k1"], "", True])
        go(page(comment("k2", private=True)), noon + timedelta(hours=19))
        check("not asked again the same day", ask.answer_of(pause, asks_file), LATER)
        again = go(page(comment("k2", private=True)), noon + timedelta(hours=21))
        check("asked again a day later", [again["asked"], ask.answer_of(pause, asks_file), load(state_file)["asks"][pause]["ran"]], [1, None, None])

        outcome.update({"code": 1, "line": "Bluesky is not connected."})
        taps.append((message, "Send"))
        failed = go(page(comment("k2", private=True)), noon + timedelta(hours=22))
        record = next(one for one in ask.read(asks_file) if one["id"] == message)
        check("a button that did not work is handed in again at once, with the reason",
              [failed["ran"], failed["asked"], ran[-1], record["answer"], record["text"].splitlines()[0], synced[-1]["told"]],
              [1, 1, "replies:send:k2", None, "That did not work: Bluesky is not connected.", [{"id": message, "text": "That did not work: Bluesky is not connected."}]])
        check("the line for the old message is handed over once", [ask.to_tell(asks_file), load(state_file)["asks"][message]["failed"]], [[], 1])
        quiet = go(page(comment("k2", private=True)), noon + timedelta(hours=22))
        check("the tap on the old message is not taken for the new one", [quiet["ran"], quiet["asked"], ran.count("replies:send:k2")], [0, 0, 1])
        taps.append((message, "Send"))
        failed_twice = go(page(comment("k2", private=True)), noon + timedelta(hours=23))
        check("a second failure is not handed in a third time at once",
              [failed_twice["ran"], failed_twice["asked"], ran.count("replies:send:k2"), load(state_file)["asks"][message]["failed"], ask.answer_of(message, asks_file),
               synced[-1]["told"]],
              [1, 0, 2, 2, "Send", [{"id": message, "text": "That did not work: Bluesky is not connected."}]])

        outcome.update({"code": 0, "line": "Left unanswered."})
        go(page(comment("k3")), noon + timedelta(hours=24))
        gone = of_comment("k3")
        taps.append((gone, "Skip"))
        late = go(page(), noon + timedelta(hours=24))
        check("a tap for something that is settled already runs nothing", [late["ran"], "replies:skip:k3" in ran, load(state_file)["asks"][gone]["ran"]["line"]], [1, False, NOT_NEEDED])

        # My own words: typed in Telegram, they run the button that takes them, and are kept nowhere but with the answer.
        outcome.update({"code": 0, "line": "Sent on Bluesky."})
        go(direct(say, skip), noon + timedelta(hours=25))
        own = ident(["replies:say:k4|", "replies:skip:k4"])
        check("the bot is handed the button for my own words and the address", [(one.get("write"), one.get("open")) for one in ask.listed(asks_file) if one["id"] == own],
              [({"label": "Write my own", "ask": say["ask"], "most": 500, "at": 0}, {"label": "Open bsky.app", "url": "https://www.bsky.app/messages/abc"})])
        taps.append((own, "Write my own", " Hi Ana,\n thanks for writing! "))
        wrote = go(direct(say, skip), noon + timedelta(hours=25))
        kept = load(state_file)["asks"][own]
        check("what I typed runs the button with my words, once",
              [wrote["ran"], ran[-1], ran.count("replies:say:k4|Hi Ana, thanks for writing!"), synced[-1]["told"], kept["ran"]["name"], kept["ran"]["code"]],
              [1, "replies:say:k4|Hi Ana, thanks for writing!", 1, [{"id": own, "text": "Sent on Bluesky."}], "replies:say:k4|", 0])
        check("my words are in no log and not in what is kept of the tap", ["thanks for writing" in "\n".join(logged), "thanks for writing" in state_file.read_text(encoding="utf-8"), logged[-1]],
              [False, False, "to do by the bot: Replies \u00b7 Bluesky message from @ana: Write my own: done: Sent on Bluesky."])
        go(direct(say, skip), noon + timedelta(hours=25))
        check("and not a second time", ran.count("replies:say:k4|Hi Ana, thanks for writing!"), 1)
        outcome.update({"code": 1, "line": "That answer has 600 characters; Bluesky takes 500 here. Nothing was sent."})
        go(direct({**say, "name": "replies:say:k5|"}, {**skip, "name": "replies:skip:k5"}), noon + timedelta(hours=26))
        long = ident(["replies:say:k5|", "replies:skip:k5"])
        taps.append((long, "Write my own", "word " * 120))
        refused = go(direct({**say, "name": "replies:say:k5|"}, {**skip, "name": "replies:skip:k5"}), noon + timedelta(hours=26))
        again = next(one for one in ask.read(asks_file) if one["id"] == long)
        check("words the platform does not take are not sent: handed in again at once, with the reason, and with the button for my words",
              [refused["ran"], refused["asked"], again["answer"], again["text"].splitlines()[0], again["write"]["label"]],
              [1, 1, None, "That did not work: That answer has 600 characters; Bluesky takes 500 here. Nothing was sent.", "Write my own"])
        outcome.update({"code": 0, "line": "Left unanswered."})
        go(direct({**say, "name": "replies:say:k6|"}, {**skip, "name": "replies:skip:k6"}), noon + timedelta(hours=27))
        wordless = ident(["replies:say:k6|", "replies:skip:k6"])
        records = ask.read(asks_file)
        next(one for one in records if one["id"] == wordless)["answer"] = {"choice": 1, "text": "Write my own", "at": "", "got": botfeed.local_iso(noon + timedelta(hours=27))}
        ask.keep(records, asks_file, noon + timedelta(hours=27))
        before = len(ran)
        go(direct({**say, "name": "replies:say:k6|"}, {**skip, "name": "replies:skip:k6"}), noon + timedelta(hours=27))
        check("an answer in my own words that came without words runs nothing", [len(ran) - before, load(state_file)["asks"][wordless]["ran"]["line"]], [0, NO_WORDS])

        state = load(state_file)
        state["asks"]["t-crashed"] = {"names": {"Send": "replies:send:k9"}, "about": "Replies", "ran": {"at": "2026-12-09T10:00:00+07:00", "name": "replies:send:k9", "code": None, "line": ""}}
        save(state, state_file)
        go(page(), noon + timedelta(hours=24))
        check("an action that was started and never ended is not tried again", ["replies:send:k9" in ran, any("never ended" in line for line in logged)], [False, True])
        check("no file is left half written", sorted(path.name for path in Path(folder).iterdir()), ["asks.json", "todo_asks.json"])

    with tempfile.TemporaryDirectory() as folder:
        state_file, asks_file = Path(folder) / "todo_asks.json", Path(folder) / "asks.json"
        many = page(*[comment(f"m{number}") for number in range(9)], paused=False)
        full = a_round(many, allowed, lambda arguments: (0, "Done."), lambda: None, noon, state_file, asks_file, lambda line: None)
        check("six at a time", [full["asked"], full["left"], ask.open_count(asks_file)], [OPEN_MOST, 3, OPEN_MOST])
        ask.took(200, json.dumps({"asks": 6, "asked": 0, "answers": [{"id": of_comment("m0"), "choice": 1}]}), asks_file, noon)
        more = a_round(many, allowed, lambda arguments: (0, "Left unanswered."), lambda: None, noon, state_file, asks_file, lambda line: None)
        check("the next comes as I answer", [more["ran"], more["asked"], more["left"]], [1, 1, 2])
        check("waiting taps are seen without reading the page", waiting_taps(load(state_file), asks_file), False)
        ask.took(200, json.dumps({"asks": 6, "asked": 0, "answers": [{"id": of_comment("m1"), "choice": 0}]}), asks_file, noon)
        check("and a new tap is", waiting_taps(load(state_file), asks_file), True)
        state_file.unlink()
        ask.took(200, json.dumps({"asks": 6, "asked": 0, "answers": [{"id": of_comment("m2"), "choice": 0}]}), asks_file, noon)
        acts = []
        lost = a_round(many, allowed, lambda arguments: (acts.append(arguments[0]), (0, "Done."))[1], lambda: None, noon, state_file, asks_file, lambda line: None)
        untouched = [of_comment(f"m{number}") for number in (7, 8)]
        check("what is kept was lost: no tap is run on a guess, its questions are taken back, and only what was never asked is asked",
              [acts, lost["ran"], lost["asked"], sorted(one["id"] for one in ask.read(asks_file)) == sorted(untouched)], [[], 0, 2, True])
        anew = a_round(many, allowed, lambda arguments: (acts.append(arguments[0]), (0, "Done."))[1], lambda: None, noon, state_file, asks_file, lambda line: None)
        check("and asked anew in the next round", [anew["asked"], anew["left"], acts, ask.open_count(asks_file)], [OPEN_MOST - 2, 3, [], OPEN_MOST])
        check("switched off: all taken back", [withdraw(state_file, asks_file, noon) >= OPEN_MOST, load(state_file)["asks"], ask.open_count(asks_file)], [True, {}, 0])
        no = a_round(page(comment("p1", private=True), paused=False), allowed, lambda arguments: (0, ""), lambda: None, noon, state_file, asks_file, lambda line: None)
        ask.took(200, json.dumps({"asks": 1, "asked": 0, "answers": [{"id": WORDS_ID, "choice": 1}]}), asks_file, noon)
        kept_out = a_round(page(comment("p1", private=True), paused=False), allowed, lambda arguments: (0, ""), lambda: None, noon, state_file, asks_file, lambda line: None)
        check("after my no the private ones stay in the app, and I am not asked again",
              [no["held"], kept_out["held"], kept_out["asked"], load(state_file)["private_words"], ask.read(asks_file)], [1, 1, 0, "no", []])
        with locked(Path(folder) / "lock") as mine, locked(Path(folder) / "lock") as other:
            check("one round at a time", [mine, other], [True, False])
        with locked(Path(folder) / "lock") as free:
            check("the turn is free again afterwards", free, True)
        (Path(folder) / "lock").write_text("", encoding="utf-8")
        os.utime(Path(folder) / "lock", (time.time() - LOCK_OLD - 5, time.time() - LOCK_OLD - 5))
        with locked(Path(folder) / "lock") as stale:
            check("a round that never ended does not hold the turn for ever", stale, True)

    with tempfile.TemporaryDirectory() as folder:
        state_file, asks_file, try_file = Path(folder) / "todo_asks.json", Path(folder) / "asks.json", Path(folder) / "todo_try.json"
        ran = []
        plain = with_try(page(paused=False), allowed, lambda arguments: (ran.append(arguments[0]), (0, "Done."))[1], try_file)
        check("no try asked for: the page as it is", [len(plain[0]), plain[1](TRY_ACTION)], [3, False])
        try_file.write_text("{}", encoding="utf-8")
        tried = a_round(*with_try(page(paused=False), allowed, lambda arguments: (ran.append(arguments[0]), (0, "Done."))[1], try_file),
                        lambda: None, noon, state_file, asks_file, lambda line: None)
        name = ident([TRY_ACTION])
        check("the try is one question with one button and a way to put it off", [tried["asked"], [(one["id"], one["choices"]) for one in ask.read(asks_file)]], [1, [(name, ["Try it", LATER])]])
        ask.took(200, json.dumps({"asks": 1, "asked": 0, "answers": [{"id": name, "choice": 0}]}), asks_file, noon)
        a_round(*with_try(page(paused=False), allowed, lambda arguments: (ran.append(arguments[0]), (0, "Done."))[1], try_file),
                lambda: None, noon, state_file, asks_file, lambda line: None)
        check("my tap on it runs nothing of ReachPilot, says that it works, and ends the try",
              [ran, ask.to_tell(asks_file), try_file.exists(), ask.whole(TRY_ITEM["detail"])], [[], [{"id": name, "text": TRY_DONE}], False, True])

    check("the private question fits the bot", [ask.made(WORDS_TEXT, [WORDS_YES, WORDS_NO], WORDS_ID)["id"], ask.whole(WORDS_TEXT)], [WORDS_ID, True])
    for failure in failures:
        print("FAILED " + failure)
    executions = []
    def once(args):
        executions.append(args[0])
        return 0, "Done."

    pending = [{"title": "Review", "action": "review:one"}]
    for snapshot, label in [(pending, "Still open"), ([], "No longer offered"), (None, "Ran once")]:
        checked = checked_runner(once, lambda: snapshot, lambda name: True)
        code, reason = checked(["review:one"])
        check("receipt: " + label, [code, reason.startswith(label), "Done." in reason], [0, True, False])
    check("verification never retries a request", len(executions), 3)
    failed = checked_runner(lambda args: (1, "Unavailable"), lambda: [], lambda name: True)
    check("errors are not converted to success", failed(["review:one"]), (1, "Unavailable"))
    print("todoask selftest: " + ("all checks passed" if not failures else f"{len(failures)} failed"))
    return 1 if failures else 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "selftest":
        sys.exit(selftest())
    if command == "show":
        sys.exit(show())
    if command == "install":
        sys.exit(install())
    if command == "task":
        sys.exit(run(LOOK_EVERY))
    if command == "try":
        sys.exit(try_it())
    if command:
        print(__doc__)
        sys.exit(2)
    sys.exit(run())
