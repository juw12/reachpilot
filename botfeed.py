"""Feeds the ReachPilot Telegram bot: what this computer did each day, how each lane stands, what is not done.

The bot lives in a Cloudflare Worker and only reports. This computer is where the work happens, and it sleeps,
so every half hour that it is awake it hands the bot one small JSON: the figures of the last days, the state of
each scheduled lane, the things that are still open, and what the chats finished.

    python botfeed.py            collect and send (quiet when the Worker is not ready yet)
    python botfeed.py show       collect and print, send nothing
    python botfeed.py hash       the SHA-256 of the feed key; this, not the key, goes to the Worker
    python botfeed.py install    the launchd task (every 30 minutes)
    python botfeed.py selftest   offline checks of the collecting

The feed also carries what this computer wants to know from me (ask.py): the bot asks it with buttons, and the
button I tapped comes back in the Worker's answer to the next feed.

The bot also says the days ahead (its /ahead, and by itself on Sunday evening and at the end of a month). For that
each lane carries the times it is set to run at, read from its launchd plist, and the feed carries the things that
are set for one day: modules/botfeed/dates.json, kept by hand or by an agent, [{"day": "YYYY-MM-DD", "text": "..."}]
(a day without an episode, a check that runs once, a renewal). A day that is past is left out by itself.

The feed is signed with a key made here on first use (modules/botfeed/key.json, mode 600, never committed). The
Worker holds only the key's SHA-256, so nothing that leaves this computer can be used to feed the bot.

Everything personal is in modules/botfeed/ (git-ignored): config.json says where the Worker is, where the Cairn
brain is, which lanes outside ReachPilot to report and what the lanes are called; open.json is the list of
things that are not done yet, kept by hand or by an agent: [{"text", "since": "YYYY-MM-DD", "you": true}].
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import platform
import plistlib
import re
import secrets
import sqlite3
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
PRIVATE = CODE_DIR / "modules" / "botfeed"
KEY_FILE = PRIVATE / "key.json"
CONFIG_FILE = PRIVATE / "config.json"
OPEN_FILE = PRIVATE / "open.json"
DATES_FILE = PRIVATE / "dates.json"
LAST_FILE = PRIVATE / "last_feed.json"
LOG_FILE = CODE_DIR / "botfeed.log"
AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
LABEL_PREFIX = "io.github.reachpilot."
TASK_NAME = "bot-feed"
TASK_NOTES = CODE_DIR / "data" / "tasks"

FIGURES = ("applied", "needsYou", "emails", "followUps", "posts", "shorts", "episodes", "roles", "chatsDone", "chatsPartial")
DAYS_SENT = 7           # the bot adds up a week
DID_DAYS = 2            # what the chats finished: today and yesterday (the morning report is about yesterday)
PARTIAL_DAYS = 2        # a chat that ended partial stays on the open list this long
PARTIAL_MOST = 5        # ... and only the newest of them are named
LATE_GRACE = timedelta(minutes=60)   # a lane is late when its time passed this long ago without a run
AWAKE_FIRST = timedelta(minutes=15)  # ... and the computer has been awake long enough to have run it
TIMED_OUT = 124
TEXT_MOST = 72
PLAN_MOST = 8           # the times of one lane the bot keeps
DATES_MOST = 40         # the things set for a day the bot keeps
ANSWER_MOST = 400000    # bytes read of what the Worker says: the answers to this computer's questions (ask.py) and the messages I passed on (inbox.py)
CONFIG_DEFAULTS = {
    "worker": "",          # https://bots.<name>.workers.dev
    "computer": "",        # how the bot calls this computer; the host name when empty
    "brain": "",           # the folder of the Cairn brain; its sessions/ are the chats
    "machines": [],        # chats of these machines only (the "machine:" line of a session); all when empty
    "lane_names": {},      # {"auto-apply": "Job auto-apply"}
    "extra_lanes": [],     # launchd agents outside ReachPilot: [{"label": "...", "name": "...", "proof": "a file each run writes"}]
    "off_lanes": [],       # lanes that exist but do not run on this computer: ["Inbox"]
    "email_sent_logs": [], # sent_log.json files of an e-mail lane: {"emails": [{"date", "subject"}]}
    "shorts_states": ["data/shorts/*/state.json"],  # the state of each shorts channel; a * is filled in
    "dates_files": [],     # more lists like modules/botfeed/dates.json, which another program writes: [{"day", "text"}]
    "linkedin_drafts": {},  # opt in locally: enabled, first_name, ranked roles [{titles: [...], proof, question}]
    "todo_asks": True,     # the buttons of the To do page come to the bot as questions (todoask.py); false takes them back
}

EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
SECRET_LIKE = re.compile(r"\b(?=[A-Za-z0-9_\-]*\d)(?=[A-Za-z0-9_\-]*[A-Za-z])[A-Za-z0-9_\-]{28,}\b")
PATH_LIKE = re.compile(r"(?:~/|/Users/|/home/|\b[A-Za-z]:\\)[^\s,;)\"]*")


# ---------------------------------------------------------------- small things

def tidy(text: object, most: int = TEXT_MOST) -> str:
    """One line that is safe to send: no e-mail address, no path, nothing that looks like a key."""
    line = re.sub(r"\s+", " ", str(text or "")).strip()
    line = EMAIL.sub("(e-mail)", line)
    line = PATH_LIKE.sub("(path)", line)
    line = SECRET_LIKE.sub("(hidden)", line)
    return line if len(line) <= most else line[: most - 1].rstrip() + "\u2026"


def read_json(path: Path, fallback):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return fallback


def load_config() -> dict:
    found = read_json(CONFIG_FILE, {})
    return {**CONFIG_DEFAULTS, **(found if isinstance(found, dict) else {})}


def local_iso(moment: datetime) -> str:
    """A naive local time as ISO with this computer's offset, which is what the bot reads."""
    return moment.astimezone().isoformat(timespec="seconds")


def parse_time(text: object) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(text).strip().replace(" ", "T"))
    except ValueError:
        return None
    return moment.astimezone().replace(tzinfo=None) if moment.tzinfo else moment


def day_of(text: object) -> str:
    """The local day of a time written as text; "" when it is no time."""
    moment = parse_time(text)
    return moment.date().isoformat() if moment else ""


def last_days(today: date, count: int) -> list[str]:
    return [(today - timedelta(days=back)).isoformat() for back in range(count)]


# ---------------------------------------------------------------- the figures of each day

def count_by_day(days: list[str], stamps) -> dict[str, int]:
    counts = dict.fromkeys(days, 0)
    for stamp in stamps:
        day = day_of(stamp) if len(str(stamp)) > 10 else str(stamp)
        if day in counts:
            counts[day] += 1
    return counts


def application_figures(days: list[str], state: dict) -> tuple[dict, dict]:
    """Job applications by the day they were last touched: sent, and stopped at a question only the owner can answer."""
    entries = [entry for entry in state.values() if isinstance(entry, dict)] if isinstance(state, dict) else []
    applied = count_by_day(days, [entry.get("date", "") for entry in entries if entry.get("status") == "applied"])
    needs = count_by_day(days, [entry.get("date", "") for entry in entries if entry.get("status") == "needs_you"])
    return applied, needs


BOARD_SITES = {"linkedin": "LinkedIn", "jobstreet": "JobStreet", "indeed": "Indeed"}


def company_site_figures(days: list[str], jobs: dict) -> dict[str, int]:
    """Applications made on company sites, by day. The digest's state alone misses those that only the tracker
    has (Greenhouse, Lever, SmartRecruiters: 29 Dec 2026, 10 were made and the bot said 2), so both are read, as
    applog.py reads them: each application once."""
    import applog  # here, not at the top: applog.py reads the paths through this file

    made, _ = applog.portal_applications(jobs, [], applog.read_tracker(applog.JOBS_DIR / "jobs_tracker.xlsx"))
    counted, known = count_by_day(days, [one["day"] for one in made]), application_figures(days, jobs)[0]
    return {day: max(counted[day], known[day]) for day in days}


def site_figures(days: list[str], company_sites: dict[str, int], state: dict) -> dict:
    """What went out today and yesterday on each site, {day: {site: count}}. LinkedIn, JobStreet and the company
    sites are named with a 0 too: a site that stopped is what the owner has to see. {} without a boards lane."""
    jobs = state.get("jobs") if isinstance(state, dict) else None
    if not isinstance(jobs, dict):
        return {}
    found = {day: {"LinkedIn": 0, "JobStreet": 0, "Company sites": company_sites.get(day, 0)} for day in days[:2]}
    for entry in jobs.values():
        day = day_of(entry.get("at", "")) if isinstance(entry, dict) and entry.get("status") == "applied" else ""
        if day in found:
            name = BOARD_SITES.get(str(entry.get("site", "")), tidy(entry.get("site") or "board", 20))
            found[day][name] = found[day].get(name, 0) + 1
    return found


BOARD_LOW = 5       # fewer than this from a job board in a day: the report says why
BOARD_RUN = re.compile(r"^Board apply (\d{4}-\d{2}-\d{2}) \d{2}:\d{2}(.*)$")
BOARD_STOP = re.compile(r"not signed in|signed out|signed in as|security check|captcha|did not load|daily limit reached|takes no more today"
                        r"|asks for a sign-in|search stopped|nothing is sent from it", re.I)
BOARD_TRY = re.compile(r"^  (\S.*?)\s+(LinkedIn|JobStreet) - .*?: ([^:]*(?:: .*)?)$")


def board_reasons(days: list[str], sites: dict, log_text: str) -> dict:
    """Why a job board sent next to nothing today or yesterday, {day: {site: words}}, from the boards lane's own log:
    what stopped it (signed out, a check, a page that did not load), else what most of its tries ended with, else
    that it found no job or did not run. Only for a site under BOARD_LOW; {} without a log."""
    if not log_text:
        return {}
    runs: dict[str, list[str]] = {}
    day = ""
    for line in log_text.splitlines():
        head = BOARD_RUN.match(line)
        if head:
            day = "" if "dry run" in head.group(2) else head.group(1)
            if day:
                runs.setdefault(day, [])
        elif day and line.strip():
            runs[day].append(line)
    found: dict[str, dict[str, str]] = {}
    for one in days[:2]:
        for site in ("LinkedIn", "JobStreet"):
            if one not in sites or sites[one].get(site, 0) >= BOARD_LOW:
                continue
            lines = runs.get(one)
            if lines is None:
                if one != days[0]:
                    found.setdefault(one, {})[site] = "no run that day"
                continue
            own = [line.strip()[len(site):].strip() for line in lines if line.strip().startswith(site + " ") and " - " not in line[:30]]
            stops = [words for words in own if BOARD_STOP.search(words)]
            tries = [(match.group(1), match.group(3)) for match in map(BOARD_TRY.match, lines)
                     if match and match.group(2) == site and match.group(1) != "trying" and match.group(1) != "APPLIED"]
            whole = [line.strip() for line in lines if re.match(r"  (?:not started|time is up|the browser closed|.*the browser closed a second)", line)]
            if stops:
                words = stops[-1]
            elif tries:
                ends = [end[:60] for _, end in tries]
                common = max(set(ends), key=ends.count)
                words = f"{len(tries)} tried, mostly: {common}"
            elif whole:
                words = whole[-1]
            else:
                looked = [words for words in own if "to look at" in words]
                words = looked[-1] if looked else "nothing in its log"
            found.setdefault(one, {})[site] = tidy(words, 90)
    return found


def tail_of(path: Path, most: int = 400000) -> str:
    try:
        with open(path, "rb") as handle:
            handle.seek(0, 2)
            handle.seek(max(0, handle.tell() - most))
            return handle.read().decode("utf-8", "replace")
    except OSError:
        return ""


APPLIED_MOST = 240      # the applications of today and yesterday that are named in the feed


def applied_rows(days: list[str], jobs: dict, state: dict, mail_rows: list[dict]) -> tuple[list[list[str]], dict[str, int]]:
    """(each application of today and yesterday as [day, site, company, position, place], the newest day first;
    how many went out on each site in all). By e-mail it is the bot's own applications that count, so that total is
    not here."""
    import applog

    made, _ = applog.portal_applications(jobs, [], applog.read_tracker(applog.JOBS_DIR / "jobs_tracker.xlsx"))
    boards = state.get("jobs") if isinstance(state, dict) else None
    boards = [one for one in boards.values() if isinstance(one, dict) and one.get("status") == "applied"] if isinstance(boards, dict) else []
    every = [(day_of(one.get("at", "")), BOARD_SITES.get(str(one.get("site", "")), tidy(one.get("site") or "board", 20)),
              one.get("company"), one.get("title"), one.get("location")) for one in boards]
    every += [(one["day"], "Company sites", one["company"], one["position"], one.get("place") or one.get("where")) for one in made]
    totals: dict[str, int] = {}
    for row in every:
        totals[row[1]] = totals.get(row[1], 0) + 1
    every += [(day_of(row.get("at", "")), "E-mail", row.get("company"), row.get("title"), row.get("region")) for row in mail_rows]
    rows = [[day, site, tidy(company or "", 40), tidy(position or "", 60), tidy(place or "", 28)]
            for day, site, company, position, place in every if day in days[:2]]
    return sorted(rows, key=lambda row: (days.index(row[0]), row[1], row[2]))[:APPLIED_MOST], totals


def board_figures(days: list[str], state: dict) -> dict:
    """The job boards lane (modules/jobs/board_apply_state.json: LinkedIn Easy Apply, JobStreet Quick Apply, Indeed
    Apply): sent and stopped at a question only the owner can answer, by day, and today's sends by site."""
    jobs = state.get("jobs") if isinstance(state, dict) else None
    entries = [entry for entry in jobs.values() if isinstance(entry, dict)] if isinstance(jobs, dict) else []
    applied = count_by_day(days, [entry.get("at", "") for entry in entries if entry.get("status") == "applied"])
    needs = count_by_day(days, [entry.get("at", "") for entry in entries if entry.get("status") == "needs_you"])
    sites: dict[str, int] = {}
    for entry in entries:
        if entry.get("status") == "applied" and day_of(entry.get("at", "")) == days[0]:
            name = BOARD_SITES.get(str(entry.get("site", "")), str(entry.get("site", "")) or "board")
            sites[name] = sites.get(name, 0) + 1
    waiting = {f"board:{key}": {"status": "needs_you", "date": str(entry.get("at", ""))[:10],
                                "company": entry.get("company", "")}
               for key, entry in (jobs.items() if isinstance(jobs, dict) else []) if isinstance(entry, dict)
               and entry.get("status") == "needs_you"}
    return {"applied": applied, "needsYou": needs, "sites": sites, "waiting": waiting}


# Drafts for the owner's existing morning report, never for a messaging API. Personal
# evidence and role preferences stay in the untracked local configuration. No page fetch,
# poster lookup, employer DMs, questions, approvals, or changes to application state.
DRAFT_BLOCKED = re.compile(
    r"[\x00-\x1f\x7f@<>\ud800-\udfff\u200b-\u200f\u202a-\u202e\u2066-\u2069]|://|\bwww\.|"
    r"\b\w+\.[A-Za-z]{2,}\b|\d{7,}|\b(?:ignore previous|do not contact|no outreach)\b", re.I)


def draft_field(value, limit: int) -> str:
    """No untrusted links, personal contact details, control characters or shortened claims."""
    if not isinstance(value, str) or len(value) > limit or DRAFT_BLOCKED.search(value):
        return ""
    line = " ".join(value.split())
    return line if tidy(line, limit) == line else ""


def linkedin_drafts(state: dict, config: dict, now: datetime) -> list[dict]:
    """Up to three confirmed roles per day for today and yesterday. Selection is stable across
    repeated feeds. One per company, with distinct role families first; the bot shows only
    yesterday's in its existing once-per-day report to the private owner."""
    jobs = state.get("jobs") if isinstance(state, dict) else None
    rules = config.get("roles") if isinstance(config, dict) else None
    if not isinstance(jobs, dict) or not isinstance(rules, list) or config.get("enabled") is not True:
        return []
    signer = draft_field(config.get("first_name"), 25)
    if not signer:
        return []
    profiles = []
    for rule in rules[:30]:
        if not isinstance(rule, dict) or not isinstance(rule.get("titles"), list):
            continue
        phrases = [re.escape(term.strip()) for term in rule["titles"][:25]
                   if isinstance(term, str) and term.strip() and len(term) <= 60]
        proof = draft_field(rule.get("proof"), 140)
        question = draft_field(rule.get("question"), 110)
        if phrases and proof and question:
            match = re.compile(r"(?<!\w)(?:" + "|".join(phrases) + r")(?!\w)", re.I)
            profiles.append((match, proof, question))
    if not profiles:
        return []
    by_day = {day: [] for day in last_days(now.date(), 2)}
    for uid, row in jobs.items():
        key = re.fullmatch(r"linkedin:([1-9][0-9]{5,14})", str(uid))
        if not key or not isinstance(row, dict) or row.get("site") != "linkedin":
            continue
        if row.get("status") != "applied" or row.get("detail") != "confirmation seen" or row.get("rehearsal"):
            continue
        job = key.group(1)
        url = str(row.get("url") or "").split("?", 1)[0].rstrip("/")
        if url not in (f"https://www.linkedin.com/jobs/view/{job}", f"https://linkedin.com/jobs/view/{job}"):
            continue
        stamp = row.get("at")
        if not isinstance(stamp, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d\d:\d\d:\d\d", stamp):
            continue
        when = parse_time(stamp)
        if not when or when > now or stamp[:10] not in by_day:
            continue
        title = draft_field(row.get("title"), 90)
        company = draft_field(row.get("company"), 70)
        employer = re.sub(r"[\W_]+", "", company.casefold())
        if not title or not employer or employer in {"confidential", "unknown", "privateadvertiser"}:
            continue
        for rank, (pattern, proof, question) in enumerate(profiles):
            if pattern.search(title):
                text = f"Hi, I applied for the {title} role at {company}. {proof} {question} Thanks, {signer}"
                if len(text.encode("utf-16-le")) <= 720:
                    by_day[stamp[:10]].append((rank, employer, job, text))
                break
    result = []
    for day, ranked in by_day.items():
        companies = set()
        categories = set()
        ranked.sort()
        while ranked and len(companies) < 3:
            best = next((index for index, entry in enumerate(ranked) if entry[0] not in categories), 0)
            category, employer, job, text = ranked.pop(best)
            if employer in companies:
                continue
            categories.add(category)
            companies.add(employer)
            result.append({"day": day, "job": job, "text": text})
    return result


def email_figures(days: list[str], log_rows: list[dict], sent_logs: list[dict]) -> tuple[dict, dict]:
    """E-mails sent with an application, and the follow-ups among those the e-mail lane sent."""
    stamps = [row.get("at", "") for row in log_rows]
    follow_ups = []
    for log in sent_logs:
        for mail in (log.get("emails") or []) if isinstance(log, dict) else []:
            subject = str(mail.get("subject", "")).lower()
            (follow_ups if subject.startswith(("follow", "re:")) else stamps).append(str(mail.get("date", "")))
    return count_by_day(days, stamps), count_by_day(days, follow_ups)


def post_figures(days: list[str], database: Path) -> dict:
    """Posts that went out: LinkedIn, and each other channel a post reached."""
    stamps = []
    try:
        connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=5)
        try:
            for table in ("posts", "channel_posts"):
                try:
                    stamps += [row[0] for row in connection.execute(f"SELECT posted_at FROM {table} WHERE status = 'posted' AND posted_at IS NOT NULL")]
                except sqlite3.Error:
                    pass
        finally:
            connection.close()
    except sqlite3.Error:
        pass
    return count_by_day(days, stamps)


def shorts_figures(days: list[str], states: list[dict]) -> dict:
    stamps = []
    for state in states:
        for episode in (state.get("episodes") or {}).values() if isinstance(state, dict) else []:
            if isinstance(episode, dict) and episode.get("sent_at"):
                stamps.append(episode["sent_at"])
    return count_by_day(days, stamps)


def episode_figures(days: list[str], names: list[str]) -> dict:
    """Podcast episodes by the day in their folder's name (2026-11-30-ep014)."""
    return count_by_day(days, [name[:10] for name in names if re.match(r"\d{4}-\d{2}-\d{2}-ep\d+$", name)])


def read_sessions(brain: Path, days: list[str], machines: list[str]) -> list[dict]:
    """The chats of those days from the Cairn brain: {"title", "status", "day", "at"}; work-pool pieces left out."""
    sessions = []
    folder = Path(brain) / "sessions"
    for day in days:
        for path in sorted(folder.glob(f"{day}-*.md")):
            if "-work-pool-" in path.name:
                continue
            try:
                head = path.read_text(encoding="utf-8", errors="replace")[:1500]
            except OSError:
                continue
            fields = dict(re.findall(r"^(\w+):\s*(.*)$", head.split("\n---", 1)[0], flags=re.M))
            if machines and fields.get("machine", "") not in machines:
                continue
            ended = parse_time(fields.get("ended") or fields.get("turn_at") or fields.get("started") or day)
            title = fields.get("title", path.stem[11:]).strip().strip("\"'").strip()
            if not title or "goal not named yet" in title:
                continue
            sessions.append({"title": title, "status": fields.get("status", ""),
                             "day": ended.date().isoformat() if ended else day, "at": ended})
    return sessions


def chat_figures(days: list[str], sessions: list[dict]) -> tuple[dict, dict]:
    done = count_by_day(days, [one["day"] for one in sessions if one["status"] in ("shipped", "done")])
    partial = count_by_day(days, [one["day"] for one in sessions if one["status"] == "partial"])
    return done, partial


# ---------------------------------------------------------------- the lanes

def previous_and_next(agent: dict, started: datetime | None, now: datetime) -> tuple[datetime | None, datetime | None]:
    """When the lane should last have run, and when it runs next."""
    calendar = agent.get("StartCalendarInterval")
    if calendar:
        entries = calendar if isinstance(calendar, list) else [calendar]
        times = []
        for back in range(-8, 9):
            day = now + timedelta(days=back)
            for entry in entries:
                weekday = entry.get("Weekday")
                if weekday is not None and (int(weekday) + 6) % 7 != day.weekday():  # launchd counts from Sunday
                    continue
                times.append(day.replace(hour=int(entry.get("Hour", 0)), minute=int(entry.get("Minute", 0)), second=0, microsecond=0))
        before = [moment for moment in times if moment <= now]
        after = [moment for moment in times if moment > now]
        return (max(before) if before else None, min(after) if after else None)
    interval = int(agent.get("StartInterval") or 0)
    if interval:
        return (now - timedelta(seconds=interval), (started + timedelta(seconds=interval)) if started else None)
    return (None, None)


def plan_of(agent: dict) -> list[dict]:
    """The times a lane is set to run at, as the bot keeps them: [{"at": "06:30", "days": [1, 2]}], the days counted
    from Sunday (0) and [] for every day, or [{"every": 30}] in minutes. What does not come round week by week
    (a day of the month, a month, no hour) is not claimed: the bot would count runs that do not happen."""
    calendar = agent.get("StartCalendarInterval")
    if calendar:
        days_at: dict[str, set] = {}
        for entry in calendar if isinstance(calendar, list) else [calendar]:
            if not isinstance(entry, dict) or "Hour" not in entry or "Day" in entry or "Month" in entry:
                continue
            try:
                hour, minute = int(entry["Hour"]), int(entry.get("Minute", 0))
                weekday = int(entry["Weekday"]) if "Weekday" in entry else None
            except (TypeError, ValueError):
                continue
            if not (0 <= hour <= 23 and 0 <= minute <= 59) or (weekday is not None and not 0 <= weekday <= 7):
                continue
            # launchd counts from Sunday, and takes 7 for Sunday too; no weekday is every day
            days_at.setdefault(f"{hour:02d}:{minute:02d}", set()).add(None if weekday is None else weekday % 7)
        plan = []
        for at in sorted(days_at):
            every_day = None in days_at[at] or len(days_at[at]) == 7
            plan.append({"at": at, "days": [] if every_day else sorted(days_at[at])})
        return plan[:PLAN_MOST]
    try:
        minutes = round(int(agent.get("StartInterval") or 0) / 60)
    except (TypeError, ValueError):
        return []
    return [{"every": minutes}] if 1 <= minutes <= 1440 else []


def lane_state(installed: bool, started: datetime | None, running: bool, exit_code: int | None, due: datetime | None,
               now: datetime, awake_since: datetime | None, interval: int = 0) -> str:
    """ok, failed, late, off or never, as the bot shows a lane."""
    if not installed:
        return "off"
    if started is None:
        return "never"
    if running:
        return "ok"
    if exit_code not in (None, 0):
        return "failed"
    awake_enough = awake_since is None or now - awake_since >= AWAKE_FIRST
    grace = max(LATE_GRACE, timedelta(seconds=3 * interval))
    if due is not None and started < due and now - due > grace and awake_enough:
        return "late"
    return "ok"


def launchd_facts(label: str) -> dict:
    """What launchd says of an agent: {"loaded", "runs", "exit", "running"}."""
    try:
        shown = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{label}"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return {"loaded": False, "runs": 0, "exit": None, "running": False}
    if shown.returncode != 0:
        return {"loaded": False, "runs": 0, "exit": None, "running": False}
    runs = re.search(r"^\s*runs = (\d+)", shown.stdout, flags=re.M)
    code = re.search(r"^\s*last exit code = (-?\d+)", shown.stdout, flags=re.M)
    state = re.search(r"^\s*state = (\w+)", shown.stdout, flags=re.M)
    return {"loaded": True, "runs": int(runs.group(1)) if runs else 0, "exit": int(code.group(1)) if code else None,
            "running": bool(state) and state.group(1) == "running"}


def awake_since() -> datetime | None:
    """When this computer last woke (or started), so a lane is not called late for sleeping through its time."""
    moments = []
    for name in ("kern.waketime", "kern.boottime"):
        try:
            shown = subprocess.run(["sysctl", "-n", name], capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        found = re.search(r"sec = (\d+)", shown)
        if found and int(found.group(1)) > 0:
            moments.append(datetime.fromtimestamp(int(found.group(1))))
    return max(moments) if moments else None


def exit_words(code: int | None) -> str:
    if code in (None, 0):
        return ""
    return "stopped at its time limit" if code == TIMED_OUT else f"ended with exit {code}"


def clock_words(moment: datetime | None, now: datetime) -> str:
    if moment is None:
        return ""
    return moment.strftime("%H:%M") if moment.date() == now.date() else moment.strftime("%a %H:%M")


def read_lane(label: str, name: str, now: datetime, woke: datetime | None, result: str = "", proof: str = "") -> dict:
    """One launchd agent as a lane of the feed. proof: a file each run writes, for a lane that leaves no note."""
    slug = label[len(LABEL_PREFIX):] if label.startswith(LABEL_PREFIX) else label.rsplit(".", 1)[-1]
    path = AGENTS_DIR / f"{label}.plist"
    try:
        agent = plistlib.loads(path.read_bytes())
    except Exception:
        return {"id": slug, "name": name, "state": "off", "last": "", "next": "", "note": "not installed on this computer"}
    facts = launchd_facts(label)
    note = read_json(TASK_NOTES / f"{slug}.json", {})
    started = parse_time(note.get("started")) if note.get("started") else None
    running = bool(started) and "ended" not in note
    code = note.get("exit") if "exit" in note else None
    if started is None:  # a lane that does not run through machine.py leaves no note: its output file says when
        out = Path(proof).expanduser() if proof else Path(agent.get("StandardOutPath") or "")
        if out.is_file():
            started = datetime.fromtimestamp(out.stat().st_mtime)
        code = facts["exit"]
        running = facts["running"]
    due, upcoming = previous_and_next(agent, started, now)
    state = lane_state(facts["loaded"], started, running, code, due, now, woke, int(agent.get("StartInterval") or 0))
    words = "running now" if running and state == "ok" else exit_words(code) if state == "failed" else \
        "did not run at its time" if state == "late" else "not loaded in launchd" if state == "off" else "" if state == "never" else result
    lane = {"id": slug, "name": name, "state": state, "last": local_iso(started) if started else "",
            "next": clock_words(upcoming, now), "note": tidy(words, 44)}
    plan = plan_of(agent)
    return {**lane, "plan": plan} if plan else lane


def lane_name(slug: str, names: dict) -> str:
    return str(names.get(slug) or slug.replace("-", " ").capitalize())


def many(count: int, one: str, more: str = "") -> str:
    return f"{count} {one if count == 1 else (more or one + 's')}"


def lane_results(today: dict, own_emails: int = 0, boards: dict | None = None) -> dict:
    """What came of a lane today, in a few words, for the lanes whose figures say it. The day's applications are
    both lanes'; boards (today's sends and stops of the job boards lane) are said on that lane's line."""
    results = {}
    boards = boards or {}
    board_sent, board_needs = int(boards.get("applied", 0)), int(boards.get("needsYou", 0))
    own_sent, own_needs = today["applied"] - board_sent, today["needsYou"] - board_needs
    if own_sent or own_needs:
        results["auto-apply"] = f"{own_sent} sent, {many(own_needs, 'needs you', 'need you')} today"
    if board_sent or board_needs:
        sites = ", ".join(f"{name} {count}" for name, count in sorted((boards.get("sites") or {}).items()))
        results["board-apply"] = (f"{board_sent} sent" + (f" ({sites})" if sites else "")
                                  + f", {many(board_needs, 'needs you', 'need you')} today")
    if own_emails:
        results["email-applications"] = f"{many(own_emails, 'e-mail')} sent today"
    if today["roles"]:
        results["big-tech-watch"] = f"{many(today['roles'], 'new role')} today"
    if today["posts"]:
        results["linkedin-posts"] = f"{many(today['posts'], 'post')} out today"
    if today["episodes"]:
        results["podcast-daily"] = "today's episode is out"
    if today["shorts"]:
        results["shorts"] = f"{many(today['shorts'], 'short')} out today"
    return results


def read_lanes(config: dict, now: datetime, today: dict, own_emails: int = 0, boards: dict | None = None) -> list[dict]:
    woke = awake_since()
    results = lane_results(today, own_emails, boards)
    lanes = []
    for path in sorted(AGENTS_DIR.glob(f"{LABEL_PREFIX}*.plist")):
        slug = path.stem[len(LABEL_PREFIX):]
        if slug != TASK_NAME:
            lanes.append(read_lane(path.stem, lane_name(slug, config["lane_names"]), now, woke, results.get(slug, "")))
    for extra in config["extra_lanes"]:
        if isinstance(extra, dict) and extra.get("label"):
            lanes.append(read_lane(extra["label"], tidy(extra.get("name") or extra["label"], 28), now, woke, proof=str(extra.get("proof") or "")))
    for name in config["off_lanes"]:
        lanes.append({"id": re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-"), "name": tidy(name, 28), "state": "off",
                      "last": "", "next": "", "note": "not on this computer"})
    return lanes


# ---------------------------------------------------------------- what is open, and what was done

def open_items(listed: list, state: dict, sessions: list[dict], today: date) -> list[dict]:
    """The list kept in open.json, the applications that wait for an answer, and the chats that ended partial."""
    items = []
    for item in listed if isinstance(listed, list) else []:
        if isinstance(item, dict) and str(item.get("text", "")).strip() and not item.get("done"):
            items.append({"text": tidy(item["text"]), "since": str(item.get("since", ""))[:10], "you": bool(item.get("you"))})
    waiting = [entry for entry in state.values() if isinstance(entry, dict) and entry.get("status") == "needs_you"] if isinstance(state, dict) else []
    if waiting:
        oldest = min((str(entry.get("date", "")) for entry in waiting if entry.get("date")), default="")
        companies = sorted({str(entry.get("company", "")).strip() for entry in waiting if entry.get("company")})
        named = ", ".join(companies[:3]) + (" +" + str(len(companies) - 3) if len(companies) > 3 else "")
        items.append({"text": tidy(f"{len(waiting)} applications wait for your answer ({named})"), "since": oldest[:10], "you": True})
    first = (today - timedelta(days=PARTIAL_DAYS - 1)).isoformat()
    partial = [one for one in sessions if one["status"] == "partial" and one["day"] >= first and one["at"]]
    for one in sorted(partial, key=lambda one: one["at"], reverse=True)[:PARTIAL_MOST]:
        items.append({"text": tidy("Chat partial: " + one["title"]), "since": one["day"], "you": False})
    return items[:30]


def dated_items(listed: list, today: date) -> list[dict]:
    """The things set for one day (dates.json): from yesterday on, the earliest first; what is done or no day is left out."""
    first = (today - timedelta(days=1)).isoformat()
    items = []
    for item in listed if isinstance(listed, list) else []:
        if not isinstance(item, dict) or item.get("done"):
            continue
        day = str(item.get("day", "")).strip()
        try:
            date.fromisoformat(day)
        except ValueError:
            continue
        text = tidy(item.get("text", ""))
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) and day >= first and text:
            items.append({"day": day, "text": text})
    return sorted(items, key=lambda item: item["day"])[:DATES_MOST]


def did_items(sessions: list[dict], today: date) -> list[dict]:
    """What the chats finished today and yesterday, the oldest first."""
    first = (today - timedelta(days=DID_DAYS - 1)).isoformat()
    finished = [one for one in sessions if one["status"] in ("shipped", "done", "partial") and one["day"] >= first and one["at"]]
    finished.sort(key=lambda one: one["at"])
    return [{"at": local_iso(one["at"]), "text": tidy(("Partial: " if one["status"] == "partial" else "") + one["title"])} for one in finished][-40:]


# ---------------------------------------------------------------- the feed

def collect(now: datetime | None = None) -> dict:
    now = now or datetime.now()
    config = load_config()
    days = last_days(now.date(), DAYS_SENT)
    jobs = read_json(CODE_DIR / "modules" / "jobs" / "digest_apply_state.json", {})
    _, needs = application_figures(days, jobs)
    applied = company_site_figures(days, jobs)
    board_state = read_json(CODE_DIR / "modules" / "jobs" / "board_apply_state.json", {})
    boards = board_figures(days, board_state)
    drafts = linkedin_drafts(board_state, config.get("linkedin_drafts"), now)
    sites = site_figures(days, applied, board_state)
    reasons = board_reasons(days, sites, tail_of(CODE_DIR / "modules" / "jobs" / "logs" / "board_apply.log"))
    applied = {day: applied[day] + boards["applied"][day] for day in days}
    needs = {day: needs[day] + boards["needsYou"][day] for day in days}
    rows = []
    try:
        with open(CODE_DIR / "modules" / "email_apply" / "applications_log.csv", newline="", encoding="utf-8-sig", errors="replace") as handle:
            rows = list(csv.DictReader(handle))
    except OSError:
        pass
    applied_list, totals = applied_rows(days, jobs, board_state, rows)
    emails, follow_ups = email_figures(days, rows, [read_json(Path(path).expanduser(), {}) for path in config["email_sent_logs"]])
    roles = []
    try:
        with open(CODE_DIR / "modules" / "email_apply" / "bigtech_jobs.csv", newline="", encoding="utf-8-sig", errors="replace") as handle:
            roles = [row.get("found", "") for row in csv.DictReader(handle)]
    except OSError:
        pass
    episodes_dir = CODE_DIR / "modules" / "podcast" / "episodes"
    episodes = [path.name for path in episodes_dir.iterdir()] if episodes_dir.is_dir() else []
    sessions = read_sessions(Path(config["brain"]).expanduser(), days, config["machines"]) if config["brain"] else []
    done, partial = chat_figures(days, sessions)
    figures = {
        "applied": applied, "needsYou": needs, "emails": emails, "followUps": follow_ups,
        "posts": post_figures(days, CODE_DIR / "state.db"),
        "shorts": shorts_figures(days, [read_json(path, {}) for pattern in config["shorts_states"] for path in sorted(CODE_DIR.glob(str(pattern)))]),
        "episodes": episode_figures(days, episodes), "roles": count_by_day(days, roles),
        "chatsDone": done, "chatsPartial": partial,
    }
    by_day = {day: {name: figures[name][day] for name in FIGURES} for day in days}
    listed = []
    for path in [DATES_FILE, *[Path(str(path)).expanduser() for path in config["dates_files"]]]:
        found = read_json(path, [])
        listed += found if isinstance(found, list) else []
    dates = dated_items(listed, now.date())
    return {
        "computer": tidy(config["computer"] or platform.node().split(".")[0] or "computer", 24),
        "days": by_day,
        **({"linkedinDrafts": drafts} if drafts else {}),
        **({"sites": sites} if sites else {}),
        **({"siteNotes": reasons} if reasons else {}),
        **({"applied": applied_list} if applied_list else {}),
        **({"totals": totals} if totals else {}),
        "lanes": read_lanes(config, now, by_day[days[0]], count_by_day(days, [row.get("at", "") for row in rows])[days[0]],
                            {"applied": boards["applied"][days[0]], "needsYou": boards["needsYou"][days[0]],
                             "sites": boards["sites"]}),
        "open": open_items(read_json(OPEN_FILE, []), {**(jobs if isinstance(jobs, dict) else {}), **boards["waiting"]},
                           sessions, now.date()),
        "did": did_items(sessions, now.date()),
        **({"dates": dates} if dates else {}),  # only when there are any: a bot before 0.82.0 does not know them
    }


def feed_key() -> str:
    """The key this computer signs its feed with; made on first use, readable by this user only."""
    found = read_json(KEY_FILE, {})
    if isinstance(found, dict) and len(str(found.get("key", ""))) >= 32:
        return str(found["key"])
    PRIVATE.mkdir(parents=True, exist_ok=True)
    key = secrets.token_urlsafe(48)
    KEY_FILE.touch(mode=0o600, exist_ok=True)
    os.chmod(KEY_FILE, 0o600)
    KEY_FILE.write_text(json.dumps({"key": key}), encoding="utf-8")
    return key


def key_hash() -> str:
    return hashlib.sha256(feed_key().encode("utf-8")).hexdigest()


def certificates() -> ssl.SSLContext:
    """A Python from python.org on a Mac has no certificates of its own until its installer's step is run."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        pass
    for bundle in (os.environ.get("SSL_CERT_FILE", ""), "/etc/ssl/cert.pem"):
        if bundle and Path(bundle).is_file():
            return ssl.create_default_context(cafile=bundle)
    return ssl.create_default_context()


LOCAL_PROXY = "http://localhost:3128"


def answers(proxy: str, address: str = "https://api.github.com/") -> bool:
    """Something answers there, with the given proxy or, with "", directly."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}),
                                         urllib.request.HTTPSHandler(context=certificates()))
    try:
        opener.open(urllib.request.Request(address, headers={"User-Agent": "reachpilot-botfeed"}), timeout=10).close()
        return True
    except urllib.error.HTTPError as error:
        return error.code != 407    # an answer of the site, unless it is the proxy that asks for a sign-in
    except (urllib.error.URLError, OSError, ValueError):
        return False


def find_way_out(environment=None, reached=answers) -> str:
    """Names the office proxy for this run when the internet cannot be reached without it. -> the proxy, or "".

    A scheduled task starts without the HTTPS_PROXY of a terminal. In the office gh and Python then reach nothing:
    the applications feed failed every hour from 19 to 30 Dec 2026. At home the direct way works and is kept."""
    environment = os.environ if environment is None else environment
    if environment.get("HTTPS_PROXY") or environment.get("https_proxy") or reached("") or not reached(LOCAL_PROXY):
        return ""
    environment["HTTPS_PROXY"] = environment["HTTP_PROXY"] = LOCAL_PROXY
    return LOCAL_PROXY


def send(feed: dict, worker: str) -> tuple[int, str]:
    """POSTs the feed. -> (status, what the Worker said); status 0 when it could not be reached."""
    request = urllib.request.Request(worker.rstrip("/") + "/reachpilot/feed", data=json.dumps(feed).encode("utf-8"), method="POST",
                                     headers={"Content-Type": "application/json", "X-Feed-Key": feed_key(), "User-Agent": "reachpilot-botfeed"})
    try:
        with urllib.request.urlopen(request, timeout=25, context=certificates()) as answer:
            return answer.status, answer.read(ANSWER_MOST).decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read(600).decode("utf-8", "replace")
    except (urllib.error.URLError, OSError, ValueError) as error:
        return 0, type(error).__name__


def log(line: str) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    try:
        kept = LOG_FILE.read_text(encoding="utf-8").splitlines()[-400:] if LOG_FILE.exists() else []
        LOG_FILE.write_text("\n".join([*kept, f"{stamp} {line}"]) + "\n", encoding="utf-8")
    except OSError:
        pass
    print(f"{stamp} {line}")


def run() -> int:
    config = load_config()
    worker = str(config["worker"]).strip()
    if not re.match(r"https://[\w.-]+/?$", worker):
        log("no Worker address in modules/botfeed/config.json (\"worker\": \"https://...\"); nothing sent")
        return 0
    feed = collect()
    PRIVATE.mkdir(parents=True, exist_ok=True)
    LAST_FILE.write_text(json.dumps(feed, ensure_ascii=False, indent=1), encoding="utf-8")
    import ask  # here, not at the top: ask.py reads the key and the address through this file
    # The feed takes this computer's open questions along, and what I tapped in Telegram comes back with it.
    status, said = ask.with_feed(feed, worker)
    today = next(iter(feed["days"].values()))
    summary = f"{len(feed['lanes'])} lanes, {len(feed['open'])} open, {len(feed['did'])} done, today {today['applied']} applied"
    if status == 200:
        log(f"fed the bot: {summary}")
        import todoask  # here, not at the top: it reads this file, and the To do page with all its modules

        todoask.after_feed()  # what I tapped on a To do question is run now, and what is new there is asked
        return 0
    reasons = {0: "the Worker could not be reached", 404: "the Worker has no feed address yet (not deployed)",
               503: "the Worker does not hold this feed's hash yet (python botfeed.py hash)", 403: "the Worker holds another hash than this key's"}
    log(f"not fed ({status}): {reasons.get(status, tidy(said, 120))}; {summary}")
    return 0 if status in (0, 404, 503) else 1


# ---------------------------------------------------------------- offline checks

def selftest() -> int:
    failures = []

    def check(name: str, got, wanted) -> None:
        if got != wanted:
            failures.append(f"{name}: got {got!r}, wanted {wanted!r}")

    days = ["2026-12-01", "2026-11-30"]
    jobs = {"a": {"status": "applied", "date": "2026-12-01"}, "b": {"status": "applied", "date": "2026-11-30"},
            "c": {"status": "needs_you", "date": "2026-11-30", "company": "Intel"}, "d": {"status": "queued", "date": "2026-12-01"},
            "e": {"status": "needs_you", "date": "2026-11-20", "company": "Micron"}, "f": "broken"}
    check("applications", application_figures(days, jobs), ({"2026-12-01": 1, "2026-11-30": 1}, {"2026-12-01": 0, "2026-11-30": 1}))
    check("applications of a broken file", application_figures(days, []), ({"2026-12-01": 0, "2026-11-30": 0},) * 2)
    mails = email_figures(days, [{"at": "2026-12-01T04:18:59"}, {"at": "2026-11-29T04:18:59"}, {"at": ""}],
                          [{"emails": [{"date": "2026-12-01", "subject": "Application: Engineer"}, {"date": "2026-12-01", "subject": "Follow-up: Engineer"}]}, "broken"])
    check("e-mails", mails, ({"2026-12-01": 2, "2026-11-30": 0}, {"2026-12-01": 1, "2026-11-30": 0}))
    check("episodes", episode_figures(days, ["2026-12-01-ep015", "2026-11-30-ep014", "_archive_pilot_v1", "2026-12-01-notes"]), {"2026-12-01": 1, "2026-11-30": 1})
    check("shorts", shorts_figures(days, [{"episodes": {"k1": {"sent_at": "2026-11-30 20:41"}, "k2": {"status": "waiting"}}}, {}]), {"2026-12-01": 0, "2026-11-30": 1})
    check("a day of text", [day_of("2026-11-30 08:18"), day_of("2026-11-30T08:18:00"), day_of("soon"), day_of("")], ["2026-11-30", "2026-11-30", "", ""])
    check("tidy hides an address, a path and a key",
          tidy("mail ken@example.com.sg from /Users/someone/secret/file.txt with tok_A1b2C3d4E5f6G7h8I9j0K1l2M3n4 inside"),
          "mail (e-mail) from (path) with (hidden) inside")
    check("tidy cuts", [len(tidy("word " * 40)) <= TEXT_MOST, tidy("word " * 40).endswith("\u2026"), tidy("a\n b\t c")], [True, True, "a b c"])

    now = datetime(2026, 12, 1, 9, 0)  # a Tuesday
    # Fictitious inputs only: no live documents, websites, messages or application state writes.
    profile = {"enabled": True, "first_name": "Sam", "roles": [
        {"titles": ["design engineer"], "proof": "I prototype parts.", "question": "What will I design?"},
        {"titles": ["test engineer"], "proof": "I verify assemblies.", "question": "What will I test?"}]}
    def sample(number, **edits):
        return {"site": "linkedin", "status": "applied", "detail": "confirmation seen",
                "at": "2026-12-01T08:10:00", "company": "Model Works", "title": "Design Engineer",
                "url": f"https://www.linkedin.com/jobs/view/{number}/?source=private", **edits}

    sample_rows = {"jobs": {"linkedin:710001": sample(710001), "linkedin:710002": sample(710002, company="Model-Works"),
                            "linkedin:710003": sample(710003, company="Test Lab", title="Test Engineer"),
                            "linkedin:710004": sample(710004, company="Parts", at="2026-11-30T21:44:00")}}
    before = json.dumps(sample_rows)
    made = linkedin_drafts(sample_rows, profile, now)
    check("only one per company and day; distinct proofs", [(r["day"], r["job"]) for r in made],
          [(days[0], "710001"), (days[0], "710003"), (days[1], "710004")])
    check("uses position and private proof only", [entry["text"] for entry in made[:2]], [
        "Hi, I applied for the Design Engineer role at Model Works. I prototype parts. What will I design? Thanks, Sam",
        "Hi, I applied for the Test Engineer role at Test Lab. I verify assemblies. What will I test? Thanks, Sam"])
    check("repeated feeds stable and read-only", [linkedin_drafts(sample_rows, profile, now), json.dumps(sample_rows)], [made, before])
    check("off when not configured", [linkedin_drafts(sample_rows, setting, now)
                                      for setting in (None, {}, {**profile, "enabled": False}, {**profile, "roles": []})], [[]] * 4)
    for changes in ({"status": "needs_you"}, {"status": "already"}, {"status": "later"}, {"detail": "no confirmation"},
                    {"rehearsal": True}, {"site": "jobstreet"}, {"at": "2026-12-01T20:15:00"}, {"at": "2026-11-29T10:04:00"},
                    {"at": "broken"}, {"url": "https://www.linkedin.com/jobs/view/1234567/"},
                    {"url": "https://example.org/jobs/view/710001/"}, {"company": "a@invalid.org"}, {"company": "https://example.org"},
                    {"company": "Line\nfeed"}, {"title": "Accountant"}, {"title": "Design Engineer\u202etest"},
                    {"company": "Unknown"}, {"company": 54}, {"title": "Design Engineer " + "a" * 80}):
        check("reject bad or unconfirmed record " + repr(changes),
              linkedin_drafts({"jobs": {"linkedin:710001": sample(710001, **changes)}}, profile, now), [])
    pile = {"linkedin:" + str(n): sample(n, company=f"Company {n}") for n in range(720000, 720008)}
    check("three strong matches, no more", len(linkedin_drafts({"jobs": pile}, profile, now)), 3)
    check("malformed state never produces a draft", [linkedin_drafts(row, profile, now) for row in
          (None, [], {"jobs": []}, {"jobs": {"linkedin:710001": "bad"}})], [[], [], [], []])

    daily = {"StartCalendarInterval": {"Hour": 21, "Minute": 10}}
    check("a daily lane", previous_and_next(daily, None, now), (datetime(2026, 11, 30, 21, 10), datetime(2026, 12, 1, 21, 10)))
    weekly = {"StartCalendarInterval": [{"Hour": 21, "Minute": 50, "Weekday": 1}, {"Hour": 21, "Minute": 50, "Weekday": 4}]}
    check("a Monday and Thursday lane", previous_and_next(weekly, None, now), (datetime(2026, 11, 30, 21, 50), datetime(2026, 12, 3, 21, 50)))
    sunday = {"StartCalendarInterval": [{"Hour": 9, "Minute": 0, "Weekday": 0}]}
    check("a Sunday lane", previous_and_next(sunday, None, now), (datetime(2026, 11, 29, 9, 0), datetime(2026, 12, 6, 9, 0)))
    check("an interval lane", previous_and_next({"StartInterval": 1800}, datetime(2026, 12, 1, 8, 50), now), (datetime(2026, 12, 1, 8, 30), datetime(2026, 12, 1, 9, 20)))
    check("the times of a daily lane", plan_of(daily), [{"at": "21:10", "days": []}])
    check("the times of a Monday and Thursday lane", plan_of(weekly), [{"at": "21:50", "days": [1, 4]}])
    check("the times of a Sunday lane, written as 0 or as 7", [plan_of(sunday), plan_of({"StartCalendarInterval": {"Hour": 6, "Minute": 30, "Weekday": 7}})],
          [[{"at": "09:00", "days": [0]}], [{"at": "06:30", "days": [0]}]])
    weekdays = {"StartCalendarInterval": [{"Hour": 6, "Minute": 30, "Weekday": day} for day in (5, 1, 3, 2, 4)] + [{"Hour": 9, "Minute": 0, "Weekday": 0}]}
    check("two times in a week, each with its days", plan_of(weekdays), [{"at": "06:30", "days": [1, 2, 3, 4, 5]}, {"at": "09:00", "days": [0]}])
    check("all seven days, or one entry without a weekday, is every day",
          [plan_of({"StartCalendarInterval": [{"Hour": 7, "Minute": 5, "Weekday": day} for day in range(7)]}),
           plan_of({"StartCalendarInterval": [{"Hour": 7, "Minute": 5, "Weekday": 2}, {"Hour": 7, "Minute": 5}]})],
          [[{"at": "07:05", "days": []}]] * 2)
    check("the times of an interval lane, in minutes", [plan_of({"StartInterval": 1800}), plan_of({"StartInterval": 7200}), plan_of({"StartInterval": 10})],
          [[{"every": 30}], [{"every": 120}], []])
    check("what does not come round week by week is not claimed",
          [plan_of({"StartCalendarInterval": {"Minute": 15}}), plan_of({"StartCalendarInterval": {"Hour": 9, "Minute": 0, "Day": 1}}),
           plan_of({"StartCalendarInterval": [{"Hour": 25, "Minute": 0}, {"Hour": 9, "Minute": 0, "Weekday": 9}, "broken", {"Hour": "nine"}]}),
           plan_of({"RunAtLoad": True}), plan_of({"StartInterval": "often"})], [[], [], [], [], []])
    check("a lane keeps eight times at most", len(plan_of({"StartCalendarInterval": [{"Hour": hour, "Minute": 0} for hour in range(12)]})), PLAN_MOST)
    due = datetime(2026, 11, 30, 21, 10)
    long_awake = datetime(2026, 12, 1, 7, 0)
    check("ran after its time", lane_state(True, datetime(2026, 11, 30, 21, 10, 5), False, 0, due, now, long_awake), "ok")
    check("did not run at its time", lane_state(True, datetime(2026, 11, 29, 21, 10), False, 0, due, now, long_awake), "late")
    check("just woke: not late yet", lane_state(True, datetime(2026, 11, 29, 21, 10), False, 0, due, now, datetime(2026, 12, 1, 8, 55)), "ok")
    check("its time was a moment ago", lane_state(True, datetime(2026, 11, 29, 21, 10), False, 0, datetime(2026, 12, 1, 8, 40), now, long_awake), "ok")
    check("ended badly", lane_state(True, datetime(2026, 11, 30, 21, 10), False, 1, due, now, long_awake), "failed")
    check("running", lane_state(True, datetime(2026, 12, 1, 8, 59), True, None, due, now, long_awake), "ok")
    check("never ran", lane_state(True, None, False, None, due, now, long_awake), "never")
    check("not loaded", lane_state(False, datetime(2026, 11, 30, 21, 10), False, 0, due, now, long_awake), "off")
    check("an interval lane waits three rounds", lane_state(True, datetime(2026, 12, 1, 7, 20), False, 0, datetime(2026, 12, 1, 8, 30), now, long_awake, 1800), "ok")
    check("exit words", [exit_words(0), exit_words(None), exit_words(124), exit_words(1)], ["", "", "stopped at its time limit", "ended with exit 1"])
    check("lane names", [lane_name("auto-apply", {}), lane_name("auto-apply", {"auto-apply": "Jobs"})], ["Auto apply", "Jobs"])

    sessions = [
        {"title": "Port the keeper", "status": "shipped", "day": "2026-11-30", "at": datetime(2026, 11, 30, 20, 0)},
        {"title": "Fix the lane for someone@example.com", "status": "partial", "day": "2026-12-01", "at": datetime(2026, 12, 1, 8, 0)},
        {"title": "Old partial", "status": "partial", "day": "2026-11-28", "at": datetime(2026, 11, 28, 8, 0)},
        {"title": "Still going", "status": "live", "day": "2026-12-01", "at": datetime(2026, 12, 1, 8, 30)},
    ]
    check("chats", chat_figures(days, sessions), ({"2026-12-01": 0, "2026-11-30": 1}, {"2026-12-01": 1, "2026-11-30": 0}))
    listed = [{"text": "Answer question 11d", "since": "2026-11-30", "you": True}, {"text": "Finished thing", "done": True}, {"text": "  "}, "broken"]
    check("what is open", open_items(listed, jobs, sessions, date(2026, 12, 1)), [
        {"text": "Answer question 11d", "since": "2026-11-30", "you": True},
        {"text": "2 applications wait for your answer (Intel, Micron)", "since": "2026-11-20", "you": True},
        {"text": "Chat partial: Fix the lane for (e-mail)", "since": "2026-12-01", "you": False},
    ])
    crowd = [{"title": f"Partial {index}", "status": "partial", "day": "2026-12-01", "at": datetime(2026, 12, 1, 8, index)} for index in range(9)]
    check("only the newest partial chats are named", [item["text"] for item in open_items([], {}, crowd, date(2026, 12, 1))],
          [f"Chat partial: Partial {index}" for index in (8, 7, 6, 5, 4)])
    check("what came of a lane", lane_results({**dict.fromkeys(FIGURES, 0), "applied": 9, "needsYou": 1, "roles": 1, "posts": 2}, 1),
          {"auto-apply": "9 sent, 1 needs you today", "email-applications": "1 e-mail sent today", "big-tech-watch": "1 new role today",
           "linkedin-posts": "2 posts out today"})
    board_state = {"jobs": {"linkedin:1": {"site": "linkedin", "status": "applied", "at": "2026-12-01T21:50:00", "company": "A"},
                            "linkedin:2": {"site": "linkedin", "status": "applied", "at": "2026-12-01T21:52:00", "company": "B"},
                            "jobstreet:3": {"site": "jobstreet", "status": "applied", "at": "2026-12-01T21:55:00", "company": "C"},
                            "jobstreet:4": {"site": "jobstreet", "status": "needs_you", "at": "2026-12-01T21:58:00", "company": "D"},
                            "indeed:5": {"site": "indeed", "status": "later", "at": "2026-12-01T22:00:00"},
                            "linkedin:6": {"site": "linkedin", "status": "applied", "at": "2026-11-30T21:50:00"}}}
    boards = board_figures(days, board_state)
    check("the job boards by day", (boards["applied"], boards["needsYou"]),
          ({"2026-12-01": 3, "2026-11-30": 1}, {"2026-12-01": 1, "2026-11-30": 0}))
    check("the job boards by site today", boards["sites"], {"LinkedIn": 2, "JobStreet": 1})
    check("each site by day, a site with nothing is a 0", site_figures(days, {"2026-12-01": 4}, board_state),
          {"2026-12-01": {"LinkedIn": 2, "JobStreet": 1, "Company sites": 4}, "2026-11-30": {"LinkedIn": 1, "JobStreet": 0, "Company sites": 0}})
    counts = {"2026-12-01": {"LinkedIn": 0, "JobStreet": 0}, "2026-11-30": {"LinkedIn": 2, "JobStreet": 9}}
    board_log = "\n".join(["Board apply 2026-11-30 10:15", "  LinkedIn   3 job(s) to look at; 0 sent today, limit 35",
        "  trying        LinkedIn - A - Engineer (Batam)", "  later         LinkedIn - A - Engineer: TimeoutError: slow", "  later         LinkedIn - B - Engineer: TimeoutError: slow",
        "  needs_you     LinkedIn - C - Engineer: a question", "", "Board apply 2026-12-01 09:00 (dry run: nothing is sent)", "  JobStreet  did not load: Error", "",
        "Board apply 2026-12-01 10:15", "  LinkedIn   not signed in: run 'python board_apply.py --login' once", "  JobStreet  0 job(s) to look at; 0 sent today, limit 30"])
    check("why a job board sent next to nothing", board_reasons(days, counts, board_log),
          {"2026-12-01": {"LinkedIn": "not signed in: run 'python board_apply.py --login' once", "JobStreet": "0 job(s) to look at; 0 sent today, limit 30"},
           "2026-11-30": {"LinkedIn": "3 tried, mostly: TimeoutError: slow"}})
    check("a day without a run, and no log", [board_reasons(days, counts, "Board apply 2026-12-01 10:15\n")["2026-11-30"], board_reasons(days, counts, "")],
          [{"LinkedIn": "no run that day"}, {}])
    named = applied_rows(days, {"workday:acme:R12345": {"status": "applied", "date": "2026-12-01", "company": "Acme", "title": "Engineer", "url": ""}},
                         {"jobs": {"linkedin:1": {"site": "linkedin", "status": "applied", "at": "2026-11-30T10:00:00", "company": "Bee", "title": "Tester", "location": "Batam"},
                                   "linkedin:2": {"site": "linkedin", "status": "applied", "at": "2026-10-01T10:00:00", "company": "Old"},
                                   "linkedin:3": {"site": "linkedin", "status": "later", "at": "2026-12-01T10:00:00", "company": "Not sent"}}},
                         [{"at": "2026-12-01T22:00:00", "company": "Mail Co", "title": "Designer", "region": "Johor"}])
    check("every application of two days by name", [row for row in named[0] if row[2] in ("Acme", "Bee", "Mail Co", "Old", "Not sent")],
          [["2026-12-01", "Company sites", "Acme", "Engineer", ""], ["2026-12-01", "E-mail", "Mail Co", "Designer", "Johor"],
           ["2026-11-30", "LinkedIn", "Bee", "Tester", "Batam"]])
    check("and the total of a board", named[1]["LinkedIn"], 2)
    check("no boards lane, no sites", site_figures(days, {}, {}), {})
    check("the job boards wait for him", list(boards["waiting"]), ["board:jobstreet:4"])
    check("a broken boards file", board_figures(days, {"jobs": "x"})["applied"], {"2026-12-01": 0, "2026-11-30": 0})
    check("both job lanes on their own lines",
          lane_results({**dict.fromkeys(FIGURES, 0), "applied": 5, "needsYou": 2}, 0,
                       {"applied": 3, "needsYou": 1, "sites": boards["sites"]}),
          {"auto-apply": "2 sent, 1 needs you today", "board-apply": "3 sent (JobStreet 1, LinkedIn 2), 1 needs you today"})
    ways = []
    for direct, local, named in ((True, True, ""), (False, True, ""), (False, False, ""), (False, True, "http://mine:1")):
        given = {"HTTPS_PROXY": named} if named else {}
        ways.append((find_way_out(given, lambda proxy: local if proxy else direct), given.get("HTTPS_PROXY", "")))
    check("the way out: direct, the office proxy, none, the one that is named", ways,
          [("", ""), (LOCAL_PROXY, LOCAL_PROXY), ("", ""), ("", "http://mine:1")])
    done = did_items(sessions, date(2026, 12, 1))
    check("what was done", [one["text"] for one in done], ["Port the keeper", "Partial: Fix the lane for (e-mail)"])
    check("a time carries its offset", bool(re.match(r"2026-11-30T20:00:00[+-]\d\d:\d\d$", done[0]["at"])), True)

    set_days = [{"day": "2026-12-05", "text": "Seklik: channel review"}, {"day": "2026-11-30", "text": "Yesterday's check"},
                {"day": "2026-11-29", "text": "Long past"}, {"day": "2026-12-01", "text": "Renewal for someone@example.com"},
                {"day": "2026-12-03", "text": "Finished", "done": True}, {"day": "2026-13-45", "text": "No day"}, {"day": "soon", "text": "No day"},
                {"day": "2026-12-02", "text": "  "}, {"text": "No day at all"}, "broken", {"day": "2026-12-02T09:00", "text": "A time, not a day"}]
    check("what is set for a day", dated_items(set_days, date(2026, 12, 1)), [
        {"day": "2026-11-30", "text": "Yesterday's check"}, {"day": "2026-12-01", "text": "Renewal for (e-mail)"},
        {"day": "2026-12-05", "text": "Seklik: channel review"}])
    check("a list of dates that is no list", [dated_items(None, date(2026, 12, 1)), dated_items({"day": "2026-12-05"}, date(2026, 12, 1))], [[], []])
    crowded = [{"day": (date(2026, 12, 1) + timedelta(days=index % 60)).isoformat(), "text": f"date {index}"} for index in range(90)]
    check("the earliest forty dates are sent", [len(dated_items(crowded, date(2026, 12, 1))), dated_items(crowded, date(2026, 12, 1))[-1]["day"]], [DATES_MOST, "2026-12-20"])

    feed = collect()
    text = json.dumps(feed, ensure_ascii=False)
    check("the five required parts, plus only optional dates and confirmed drafts",
          sorted(set(feed) - {"dates", "linkedinDrafts", "sites", "siteNotes", "applied", "totals"}), ["computer", "days", "did", "lanes", "open"])
    if "linkedinDrafts" in feed:
        batch = feed["linkedinDrafts"]
        opt_in = load_config().get("linkedin_drafts")
        check("a draft batch requires an explicit opt-in", isinstance(opt_in, dict) and opt_in.get("enabled") is True, True)
        check("only the job number, date and short message can leave in a draft", isinstance(batch, list)
              and 0 < len(batch) <= 6 and all(isinstance(item, dict) and set(item) == {"job", "day", "text"}
              and re.fullmatch(r"[1-9][0-9]{5,14}", item["job"]) and item["day"] in list(feed["days"])[:2]
              and len(item["text"].encode("utf-16-le")) <= 720 and item["text"].startswith("Hi, I applied for the ")
              and not DRAFT_BLOCKED.search(item["text"]) for item in batch), True)
        check("unique jobs in the feed", len({item["job"] for item in batch}), len(batch))
        check("at most three drafts per day", all(sum(item["day"] == day for item in batch) <= 3 for day in feed["days"]), True)
    check("a lane's times are times the bot keeps", all(
        isinstance(lane.get("plan", []), list) and 0 < len(lane.get("plan", [{}])) <= PLAN_MOST and all(
            (set(one) == {"at", "days"} and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", one["at"]) and all(day in range(7) for day in one["days"]))
            or (set(one) == {"every"} and 1 <= one["every"] <= 1440) for one in lane.get("plan", []))
        for lane in feed["lanes"]), True)
    check("the dates are days with a text that fits the bot", all(
        re.fullmatch(r"\d{4}-\d{2}-\d{2}", item["day"]) and 0 < len(item["text"]) <= TEXT_MOST for item in feed.get("dates", [])), True)
    check("seven days, each with every figure", [len(feed["days"]), all(sorted(day) == sorted(FIGURES) for day in feed["days"].values())], [DAYS_SENT, True])
    check("no e-mail address in the feed", EMAIL.findall(text), [])
    check("no path in the feed", [found for found in PATH_LIKE.findall(text)], [])
    check("the key is not in the feed", KEY_FILE.exists() and feed_key() in text, False)
    check("every lane has a name, an id and a state", all(lane["id"] and lane["name"] and lane["state"] in ("ok", "failed", "late", "off", "never") for lane in feed["lanes"]), True)
    check("texts fit the bot", all(len(item["text"]) <= TEXT_MOST for item in feed["open"] + feed["did"]), True)
    check("small enough", len(text) < 100000, True)
    if KEY_FILE.exists():
        check("the key is this user's alone", oct(KEY_FILE.stat().st_mode & 0o777), "0o600")
    for failure in failures:
        print("FAILED " + failure)
    print("botfeed selftest: " + ("all checks passed" if not failures else f"{len(failures)} failed"))
    return 1 if failures else 0


def install() -> int:
    import machine
    print(machine.install_task(TASK_NAME, [sys.executable, str(CODE_DIR / "botfeed.py")], CODE_DIR, every_minutes=30, limit_minutes=5))
    return 0


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "show":
        print(json.dumps(collect(), ensure_ascii=False, indent=1))
        sys.exit(0)
    if command == "hash":
        print(key_hash())
        sys.exit(0)
    if command == "install":
        sys.exit(install())
    if command == "selftest":
        sys.exit(selftest())
    if command:
        print(__doc__)
        sys.exit(2)
    sys.exit(run())
