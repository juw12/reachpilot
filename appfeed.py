"""Feeds the ReachPilot Telegram bot the job applications and what was answered to them.

It runs on the computer where the mail is read, which need not be the one that applies: the applications that
went out by e-mail are in the sent log of the e-mail lane, and what the companies answered is in the inbox.
From both it makes one row for each application (when, where, which company, which position, and the answer:
yes, no, another reply, or none yet) and hands the rows to the bot, which draws them (/jobs) and shows them in
its app.

    python appfeed.py            collect and send (quiet when the Worker is not ready yet)
    python appfeed.py show       collect and print the figures, send nothing
    python appfeed.py rows       collect and print every row, send nothing
    python appfeed.py hash       the SHA-256 of this computer's feed key; this, not the key, goes to the Worker
    python appfeed.py install    the scheduled task (every 60 minutes; Task Scheduler on Windows, launchd on a Mac)
    python appfeed.py selftest   offline checks of the reading

The key, the address of the Worker and the log are botfeed.py's (modules/botfeed/, git-ignored). What is read is
named in modules/botfeed/config.json under "applications":

    "sent_log"           the e-mail lane's sent log: {"emails": [{"date", "recipient", "subject", "titles", "urls", "replied"}]}
    "jobs_index"         what each address in it is: {"<url>": {"company", "title", "region"}}
    "open_applications"  the open applications: [{"company", "email", "region"}]
    "mail_seen"          the rows of the inbox as the mail reader saw them: {"seen": {"<sender , subject , first words>": <unix time>}}
    "places"             optional: {"<company>|<job number or position>": "<place>"} for applications whose mail names no place

Each is a file, or "github:<owner>/<repo>/<path>" (read with gh, which must be logged in). A source that is not
named or cannot be read is left out and said so; with no source at all nothing is sent.

What the mail says is read by rule, not by a model: a confirmation of an applicant system is an application, "we
regret", "not to move forward" and the like are a no, a request for an interview, a call or a next step is a
yes. Every other reply to an e-mail application counts as a reply that is neither.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

import botfeed

ANSWERS = ("yes", "no", "reply")
ROWS_MOST = 1200
TASK_PATH = "\\ReachPilot\\"
TASK_NAME = "Applications feed"
# A row as it is sent, in this order: the bot reads it by place.
ROW = ("day", "lane", "company", "position", "place", "answer", "answered")
SOURCE_DEFAULTS = {"sent_log": "", "jobs_index": "", "open_applications": "", "mail_seen": "", "places": ""}

# What a refusal says, and what an invitation says. A mail that says both is a refusal.
NO = re.compile(r"regret to inform|not (?:to )?mov(?:e|ing) forward|not (?:been )?selected|unsuccessful|will not be (?:proceeding|moving|progressing)"
                r"|other candidates|position has been filled|unable to (?:offer|proceed)|not be able to offer|decided not to", re.I)
YES = re.compile(r"\binterview\b|schedul(?:e|ing) (?:a |an )?(?:call|chat|time|link|interview)|speak(?:ing)? with you|next step|phone screen"
                 r"|available (?:for|to) (?:a )?(?:call|chat|discussion|interview)|would like to (?:invite|arrange|discuss)|have a chat|call you", re.I)
# Mail that is about no application at all, though it may use the same words.
NOT_ABOUT_JOBS = re.compile(r"\[[\w.-]+/[\w.-]+\]|run failed|pull request|delivery (?:status|has failed)|undeliverable|postmaster", re.I)
RECEIVED = re.compile(r"received your application|has been received|thank you for applying|taking the time to apply|direct submission or referral"
                      r"|application received|your recent application|successfully received your application", re.I)
JOB_NUMBER = re.compile(r"\b(?:JR[- ]?\d{4,}|R-?\d{5,})\b", re.I)
# An application that went out by e-mail, as its subject names it: "Application: <position> - <name>".
SUBJECT = re.compile(r"(?:(?:Re|RE|Fw|FW|Fwd|Tr\u1ea3 l\u1eddi|Automatic reply): ?)*(?:Open )?[Aa]pplication(?: for|:)\s+(.+?)\s+[\u2013-]\s+[A-Z][a-z]+ [A-Z][a-z]+")
# Where a mail of an applicant system names the position, and the job number when it has one.
POSITION_RULES = (
    re.compile(r"application for the (?P<ref>JR\d+) (?P<position>.+?) role has been received"),
    re.compile(r"not to move forward for the (?P<ref>JR\d+) (?P<position>.+?)(?: role\b|\.?$)"),
    re.compile(r"Application Status Update for (?P<position>.+?)-(?P<ref>JR\d+)"),
    re.compile(r"Position: (?P<position>.+?)(?: Job Number: (?P<ref>JR\d+)| Job Number:| Application Date|\.?$)"),
    re.compile(r"application for the position of (?P<position>.+?) and are thrilled"),
    re.compile(r"your recent application to (?P<ref>R-?\d+) (?P<position>.+?) ,"),
    re.compile(r"following position: (?P<ref>R-?\d+) - (?P<position>.+?)\.?$"),
    re.compile(r"(?:applying for|interest in) the (?:role|position) of (?P<position>.+?)\s?\.(?: |$)"),
    re.compile(r"about our (?P<ref>JR\d+) (?P<position>.+?) opportunity"),
    re.compile(r"application for the (?P<position>[A-Z][^.,]{2,60}?) (?:role|position)\b"),
)
# Which company a mail is from, where its words say so.
COMPANY_RULES = (
    re.compile(r"(?:applying to|like to join|interest in working at|career at|position at|role at|a Job at|time to apply to|interest in|working with) (?P<company>[A-Z][\w&]*(?: [A-Z][\w&]*){0,3})"),
    re.compile(r"^(?P<company>[A-Z][\w&]*(?: [A-Z][\w&]*){0,2}) (?:- )?(?:Workday|HR|Careers|Accounts)\b"),
    re.compile(r", (?P<company>[A-Z][\w&]+) - (?:JR\d+|Your recent application)"),
)
REGIONS = ("Singapore", "Batam", "Johor", "Penang", "Malaysia", "Indonesia", "Vietnam", "Thailand", "Taiwan", "Japan", "China")


# ---------------------------------------------------------------- reading the sources

def read_source(where: str):
    """What a named source holds, as JSON; None when it is not named or cannot be read."""
    where = str(where or "").strip()
    if not where:
        return None
    if where.startswith("github:"):
        owner, repo, path = (where[len("github:"):].split("/", 2) + ["", ""])[:3]
        try:
            done = subprocess.run(["gh", "api", f"repos/{owner}/{repo}/contents/{path}", "-H", "Accept: application/vnd.github.raw"],
                                  capture_output=True, timeout=90)
        except (OSError, subprocess.SubprocessError):
            return None
        if done.returncode != 0:
            return None
        try:
            return json.loads(done.stdout.decode("utf-8-sig"))
        except ValueError:
            return None
    return botfeed.read_json(Path(where).expanduser(), None)


def squeezed(text: object) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def plain(text: object) -> str:
    """A position or a company as it is compared: small letters, and only letters and digits."""
    return re.sub(r"[^a-z0-9]+", " ", squeezed(text).lower()).strip()


def day_of_stamp(stamp: object) -> str:
    try:
        return datetime.fromtimestamp(float(stamp)).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def region_of(text: object) -> str:
    """"Singapore D22 Jurong" -> "Singapore": the places are counted by region."""
    words = squeezed(text)
    for region in REGIONS:
        if region.lower() in words.lower():
            return region
    return words


# ---------------------------------------------------------------- what a mail is

def position_in(text: str) -> tuple[str, str]:
    """(position, job number) as a mail of an applicant system names them; ("", "") when it names none."""
    for rule in POSITION_RULES:
        found = rule.search(text)
        if found:
            named = found.groupdict()
            position = re.sub(r"\s+Job$", "", squeezed(named.get("position")).rstrip(".,- "))  # "NPI Engineer Job", as one system writes it
            return position, squeezed(named.get("ref") or "").upper().replace(" ", "")
    return "", ""


def company_in(text: str) -> str:
    for rule in COMPANY_RULES:
        found = rule.search(text)
        if found:
            company = squeezed(found.group("company"))
            company = re.sub(r"\s+(?:We|Our|Dear|At|Thank|and|is)$", "", company)
            if company and company.lower() not in ("the", "a", "our", "your", "this"):
                return company
    return ""


def read_mail(text: str) -> dict | None:
    """What one row of the inbox says about an application.

    -> {"kind": "sent" | "yes" | "no", "company", "position", "ref", "subject"} or None when it says nothing.
    subject: the position of an e-mail application that this mail answers ("" for a mail of an applicant system).
    """
    text = squeezed(text)
    if not text or NOT_ABOUT_JOBS.search(text):
        return None
    refused = bool(NO.search(text))
    invited = not refused and bool(YES.search(text))
    received = not refused and not invited and bool(RECEIVED.search(text))
    if not (refused or invited or received):
        return None
    position, ref = position_in(text)
    answered = SUBJECT.search(text)
    subject = squeezed(answered.group(1)) if answered else ""
    if received and (subject or not position):
        # An automatic reply to an e-mail application, or a receipt that names no position: no application of its own.
        return None
    if not ref:
        number = JOB_NUMBER.search(text)
        ref = number.group(0).upper().replace(" ", "").replace("-", "") if number and position else ""
    return {"kind": "no" if refused else "yes" if invited else "sent", "company": company_in(text), "position": position or subject,
            "ref": ref, "subject": subject}


# ---------------------------------------------------------------- the rows

def email_rows(sent_log, jobs_index, open_applications) -> list[dict]:
    """One row for each position an e-mail applied for; an open application is one row."""
    index = jobs_index if isinstance(jobs_index, dict) else {}
    opened = {str(one.get("email", "")).lower(): one for one in (open_applications if isinstance(open_applications, list) else []) if isinstance(one, dict)}
    rows = []
    seen = set()
    for number, mail in enumerate((sent_log or {}).get("emails", []) if isinstance(sent_log, dict) else []):
        if not isinstance(mail, dict) or not re.match(r"\d{4}-\d{2}-\d{2}$", str(mail.get("date", ""))):
            continue
        answer = "reply" if mail.get("replied") else ""
        subject = SUBJECT.search(str(mail.get("subject", "")))
        titles = [squeezed(title) for title in mail.get("titles", []) if squeezed(title)]
        urls = [str(url) for url in mail.get("urls", []) if url]
        shared = {"day": mail["date"], "lane": "email", "answer": answer, "answered": "", "sent": number,
                  "mail": plain(subject.group(1)) if subject else plain(mail.get("subject"))}
        if not urls:
            company = opened.get(str(mail.get("recipient", "")).lower(), {})
            place = re.search(r"\(([^()]+)\)\s*$", str(mail.get("subject", "")))
            rows.append({**shared, "company": squeezed(company.get("company")), "position": "Open application",
                         "place": region_of(company.get("region") or (place.group(1) if place else ""))})
            continue
        for at, url in enumerate(urls):
            if url in seen:
                continue
            seen.add(url)
            known = index.get(url) if isinstance(index.get(url), dict) else {}
            rows.append({**shared, "company": squeezed(known.get("company")), "position": squeezed(known.get("title")) or (titles[at] if at < len(titles) else ""),
                         "place": region_of(known.get("region"))})
    return rows


def same_position(one: str, other: str) -> bool:
    """A position the inbox cut short is the one it begins."""
    one, other = plain(one), plain(other)
    if not one or not other:
        return False
    short, long = sorted((one, other), key=len)
    return long == short or (len(short) >= 10 and long.startswith(short))


def find_row(rows: list[dict], company: str, position: str, ref: str) -> dict | None:
    for row in rows:
        if plain(row["company"]) != plain(company):
            continue
        if ref and ref in row["refs"]:
            return row
        if same_position(row["position"], position) and not (ref and row["refs"] and row["answer"]):
            return row
    return None


def portal_rows(mails: list[dict]) -> list[dict]:
    """The applications the applicant systems confirmed or answered, one row each. mails: oldest first."""
    rows: list[dict] = []
    for mail in mails:
        read = mail["read"]
        if read["subject"] or not read["position"]:
            continue
        row = find_row(rows, read["company"], read["position"], read["ref"])
        if row is None:
            row = {"day": mail["day"], "lane": "portal", "company": read["company"], "position": read["position"], "place": "",
                   "answer": "", "answered": "", "refs": set(), "mail": ""}
            rows.append(row)
        if len(read["position"]) > len(row["position"]):
            row["position"] = read["position"]
        if read["ref"]:
            row["refs"].add(read["ref"])
        if read["kind"] in ("yes", "no"):
            row["answer"], row["answered"] = read["kind"], mail["day"]
    return rows


def answer_emails(rows: list[dict], mails: list[dict]) -> list[dict]:
    """Puts what was answered to an e-mail application on its rows. -> the answers that fit no row, as rows.

    Many applications go out under the same subject, and the inbox does not say which of them a reply answers. So
    one reply answers one mail: of the mails with that subject that had gone out by then, one that is known to be
    replied to and has no yes or no yet, and of those the newest.
    """
    more = []
    for mail in mails:
        read = mail["read"]
        if not read["subject"] or read["kind"] not in ("yes", "no"):
            continue
        wanted = plain(read["subject"])
        fits = [row for row in rows if row["lane"] == "email" and row["mail"] and row["day"] <= mail["day"]
                and (row["mail"] == wanted or row["mail"].startswith(wanted) or wanted.startswith(row["mail"]))]
        hit = []
        if fits:
            best = max(fits, key=lambda row: (row["answer"] not in ("yes", "no"), row["answer"] == "reply", row["day"], row["sent"]))
            hit = [row for row in fits if row["sent"] == best["sent"]]
        if not hit:
            hit = [row for row in more if row["mail"] == wanted]
        if not hit:
            hit = [{"day": mail["day"], "lane": "email", "company": read["company"], "position": read["subject"], "place": "", "answer": "", "answered": "",
                    "mail": wanted, "sent": -1}]
            more.append(hit[0])
        for row in hit:
            row["answer"], row["answered"] = read["kind"], mail["day"]
    return more


def put_places(rows: list[dict], places) -> None:
    known = {plain(key.split("|", 1)[0]) + "|" + plain(key.split("|", 1)[-1]): squeezed(place) for key, place in (places if isinstance(places, dict) else {}).items() if "|" in str(key)}
    for row in rows:
        if row["place"] or not known:
            continue
        for name in [*sorted(row.get("refs", ())), row["position"]]:
            place = known.get(plain(row["company"]) + "|" + plain(name))
            if place:
                row["place"] = place
                break


def collect(sources: dict | None = None, today: date | None = None) -> dict:
    """The feed: {"computer", "applications": [...]} and, under "missing", the sources that could not be read."""
    config = botfeed.load_config()
    named = {**SOURCE_DEFAULTS, **(config.get("applications") if isinstance(config.get("applications"), dict) else {})}
    read = sources if sources is not None else {name: read_source(where) for name, where in named.items()}
    missing = [name for name in ("sent_log", "mail_seen") if read.get(name) is None]
    seen = read.get("mail_seen") if isinstance(read.get("mail_seen"), dict) else {}
    seen = seen.get("seen") if isinstance(seen.get("seen"), dict) else {}
    mails = []
    for text, stamp in sorted(seen.items(), key=lambda item: (float(item[1]) if isinstance(item[1], (int, float)) else 0, item[0])):
        found = read_mail(text)
        if found and day_of_stamp(stamp):
            mails.append({"day": day_of_stamp(stamp), "read": found})
    rows = email_rows(read.get("sent_log"), read.get("jobs_index"), read.get("open_applications"))
    rows += answer_emails(rows, mails)
    rows += portal_rows(mails)
    put_places(rows, read.get("places"))
    last = (today or date.today()).isoformat()
    sent = []
    for row in sorted(rows, key=lambda one: one["day"]):
        if not row["day"] or row["day"] > last:
            continue
        sent.append({"day": row["day"], "lane": row["lane"], "company": botfeed.tidy(row["company"], 40), "position": botfeed.tidy(row["position"], 70),
                     "place": botfeed.tidy(row["place"], 28), "answer": row["answer"] if row["answer"] in ANSWERS else "", "answered": row["answered"]})
    return {"computer": botfeed.tidy(config.get("computer"), 24) or botfeed.platform.node().split(".")[0] or "computer", "applications": sent[-ROWS_MOST:], "missing": missing}


def packed(feed: dict) -> dict:
    """The feed as it is sent: a row as a list in the order of ROW, which is little more than half the
    characters of a row with its names (the Worker takes a feed of 200,000 characters at most)."""
    return {**feed, "applications": [[row[name] for name in ROW] for row in feed["applications"]]}


def figures(feed: dict) -> str:
    rows = feed["applications"]
    count = lambda test: sum(1 for row in rows if test(row))
    places: dict[str, int] = {}
    for row in rows:
        places[row["place"] or "place not known"] = places.get(row["place"] or "place not known", 0) + 1
    by_place = ", ".join(f"{name} {much}" for name, much in sorted(places.items(), key=lambda item: -item[1])[:6])
    return (f"{len(rows)} applications ({count(lambda row: row['lane'] == 'email')} by e-mail, {count(lambda row: row['lane'] == 'portal')} on company sites): "
            f"{count(lambda row: row['answer'] == 'yes')} yes, {count(lambda row: row['answer'] == 'no')} no, {count(lambda row: row['answer'] == 'reply')} other replies, "
            f"{count(lambda row: not row['answer'])} no answer; {by_place}")


def run() -> int:
    config = botfeed.load_config()
    worker = str(config["worker"]).strip()
    if not re.match(r"https://[\w.-]+/?$", worker):
        botfeed.log("applications: no Worker address in modules/botfeed/config.json (\"worker\": \"https://...\"); nothing sent")
        return 0
    feed = collect()
    missing = feed.pop("missing")
    if missing:
        botfeed.log("applications: could not read " + ", ".join(missing))
    if not feed["applications"]:
        botfeed.log("applications: no row to send; nothing sent")
        return 0 if len(missing) < 2 else 1
    status, said = botfeed.send(packed(feed), worker)
    if status == 200:
        botfeed.log("fed the bot: " + figures(feed))
        return 0
    reasons = {0: "the Worker could not be reached", 404: "the Worker has no feed address yet (not deployed)",
               503: "the Worker does not hold this feed's hash yet (python appfeed.py hash)", 403: "the Worker holds another hash than this key's"}
    botfeed.log(f"applications not fed ({status}): {reasons.get(status, botfeed.tidy(said, 120))}")
    return 0 if status in (0, 404, 503) else 1


# ---------------------------------------------------------------- offline checks

def selftest() -> int:
    failures = []

    def check(name: str, got, want) -> None:
        if got != want:
            failures.append(f"{name}: got {got!r}, want {want!r}")

    received = "Acme HR 3 , Thank you for your interest in Acme , Dear Sam Lee - We want to confirm that your application for the JR2000001 Senior Product Engineer role has been received. We are always"
    refused = "Acme HR 2 , Thank you from Acme , Dear Sam Lee - Thank you for your interest in working at Acme. We have reviewed your application and have decided not to move forward for the JR2000001 Senior Product Engineer."
    check("a receipt of an applicant system", read_mail(received), {"kind": "sent", "company": "Acme", "position": "Senior Product Engineer", "ref": "JR2000001", "subject": ""})
    check("its refusal", read_mail(refused), {"kind": "no", "company": "Acme", "position": "Senior Product Engineer", "ref": "JR2000001", "subject": ""})
    thrilled = "Thank you for applying to Borealis , has attachment , Dear Sam, We have received your application for the position of Engineer, Yield Enhancement and are thrilled that you'd like to join Borealis! We are"
    check("a receipt without a job number", read_mail(thrilled), {"kind": "sent", "company": "Borealis", "position": "Engineer, Yield Enhancement", "ref": "", "subject": ""})
    update = "borealis , Application Status Update for HBM PROCESS ENGINEER-JR116290 - , has attachment , Dear Sam, Thank you very much for applying for HBM PROCESS ENGINEER role at Borealis. At this time, we regret to inform you"
    check("a status update that refuses", read_mail(update), {"kind": "no", "company": "Borealis", "position": "HBM PROCESS ENGINEER", "ref": "JR116290", "subject": ""})
    listed = "corvid , Thank You for Applying for a Job at Corvid , has attachment , Dear Sam , Thank you very much for taking the time to apply for the following position at Corvid: Position: Senior NPI Engineer Job Number: JR0289322 Application Date: 2026 Nov 18 We"
    check("a receipt that lists the position", read_mail(listed), {"kind": "sent", "company": "Corvid", "position": "Senior NPI Engineer", "ref": "JR0289322", "subject": ""})
    cut = "corvid , Thank you for your interest in Corvid , has attachment , Dear Sam , Thank you very much for your interest in a career at Corvid! We have received your direct submission or referral for the following position: Position: Senior NPI."
    check("a receipt the inbox cut short", read_mail(cut), {"kind": "sent", "company": "Corvid", "position": "Senior NPI", "ref": "", "subject": ""})
    invited = "dana , Acme - JR2000002 Senior Interconnect Engineer - Manufacturing , Hi Sam, I hope you are well! Our team is interested in speaking with you about our JR2000002 Senior Interconnect Engineer - Manufacturing opportunity. To make"
    check("an invitation of a recruiter", read_mail(invited), {"kind": "yes", "company": "Acme", "position": "Senior Interconnect Engineer - Manufacturing", "ref": "JR2000002", "subject": ""})
    chat = "me , Re: Application for MAINTENANCE ENGINEER (AWS plus bonuses) \u2013 Sam Lee , HI Sam Are you able to have a chat tmr 3pm? Regards, Eli"
    check("an invitation that answers an e-mail", read_mail(chat), {"kind": "yes", "company": "", "position": "MAINTENANCE ENGINEER (AWS plus bonuses)", "ref": "", "subject": "MAINTENANCE ENGINEER (AWS plus bonuses)"})
    step = "hiring , Next Step \u2014 Software Engineer Application , Dear Sam, Thank you for your interest in Dune AI and for sharing your application for the Software Engineer role. We reviewed your background and would like to invite you to"
    check("an invitation that names no job number", read_mail(step), {"kind": "yes", "company": "Dune AI", "position": "Software Engineer", "ref": "", "subject": ""})
    sorry = "me , Re: Application: 2 Mechanical roles - Sam Lee (R&D Mechanical Engineer) , Dear Sam, Thank you for writing to us. Unfortunately, our client does not offer work pass sponsorship, so we are unable to proceed further"
    check("a refusal that answers an e-mail", read_mail(sorry)["kind"] + "|" + read_mail(sorry)["subject"], "no|2 Mechanical roles")
    check("an automatic reply is no application", read_mail("Careers , Automatic reply: Application for AI Engineer \u2013 Sam Lee , Dear Applicant, Thank you for your interest. We have successfully received your application."), None)
    check("a failed build is no refusal", read_mail("Sam Lee , [sam/repo] Run failed: tests - main (abc1234) , the interview step was unsuccessful"), None)
    check("a newsletter says nothing", read_mail("The Buffer Team , Your weekly report , Here is how your posts did"), None)

    sent_log = {"emails": [
        {"recipient": "a@agency.example", "date": "2026-11-02", "subject": "Application: 2 Mechanical roles - Sam Lee (R&D Mechanical Engineer)", "titles": ["Mechanical Engineer", "Design Engineer"],
         "urls": ["https://jobs.example/1", "https://jobs.example/2"], "replied": True},
        {"recipient": "d@agency.example", "date": "2026-11-01", "subject": "Application: 2 Mechanical roles - Sam Lee (R&D Mechanical Engineer)", "titles": ["Tooling Engineer", "CAD Engineer"],
         "urls": ["https://jobs.example/7", "https://jobs.example/8"]},
        {"recipient": "b@agency.example", "date": "2026-11-03", "subject": "Application: NPI Engineer - Sam Lee (R&D Mechanical Engineer)", "titles": ["NPI Engineer"], "urls": ["https://jobs.example/3"]},
        {"recipient": "c@agency.example", "date": "2026-11-04", "subject": "Application: NPI Engineer - Sam Lee (R&D Mechanical Engineer)", "titles": ["NPI Engineer"], "urls": ["https://jobs.example/3"], "replied": True},
        {"recipient": "hr@plant.example", "date": "2026-11-05", "subject": "Open application: R&D Mechanical / NPI Engineer - Sam Lee (Batam)", "titles": [], "urls": []},
        {"recipient": "x@agency.example", "date": "not a day", "subject": "Application: X - Sam Lee", "titles": ["X"], "urls": ["https://jobs.example/9"]}]}
    index = {"https://jobs.example/1": {"company": "Agency One", "title": "Mechanical Engineer", "region": "Singapore"},
             "https://jobs.example/2": {"company": "Agency One", "title": "Design Engineer (Tooling)", "region": "Singapore"}}
    seen = {received: 1794900000, refused: 1795300000, thrilled: 1794900100, "borealis 2 , " + thrilled: 1794900200, listed: 1794900300, cut: 1794950000,
            invited: 1796600000, chat: 1796000000, step: 1796100000, sorry: 1795500000, update: 1795600000, "The Buffer Team , Your weekly report , Here is how your posts did": 1795000000}
    feed = collect({"sent_log": sent_log, "jobs_index": index, "open_applications": [{"company": "Plant Ltd", "email": "hr@plant.example", "region": "Batam"}],
                    "mail_seen": {"seen": seen}, "places": {"Acme|JR2000002": "Shenzhen"}}, today=date(2026, 12, 7))
    rows = feed["applications"]
    brief = sorted(f"{row['lane']}|{row['company']}|{row['position']}|{row['place']}|{row['answer']}" for row in rows)
    check("the rows", brief, sorted([
        "email|Agency One|Mechanical Engineer|Singapore|no", "email|Agency One|Design Engineer (Tooling)|Singapore|no", "email||NPI Engineer||",
        "email||Tooling Engineer||", "email||CAD Engineer||", "portal|Dune AI|Software Engineer||yes", "email|Plant Ltd|Open application|Batam|",
        "email||MAINTENANCE ENGINEER (AWS plus bonuses)||yes", "portal|Acme|Senior Product Engineer||no", "portal|Borealis|Engineer, Yield Enhancement||",
        "portal|Corvid|Senior NPI Engineer||", "portal|Acme|Senior Interconnect Engineer - Manufacturing|Shenzhen|yes", "portal|Borealis|HBM PROCESS ENGINEER||no"]))
    check("nothing is missing", feed["missing"], [])
    sent = packed(feed)
    check("a row is sent as a list, in the order of ROW", [sent["computer"] == feed["computer"], len(sent["applications"]), [len(row) for row in sent["applications"]] == [len(ROW)] * len(rows),
                                                           sent["applications"][0] == [rows[0][name] for name in ROW]], [True, len(rows), True, True])
    check("a day to come is left out", len(collect({"sent_log": sent_log, "mail_seen": {"seen": {}}}, today=date(2026, 11, 3))["applications"]), 5)
    check("a source that cannot be read is named", collect({"sent_log": None, "mail_seen": None}, today=date(2026, 12, 7))["missing"], ["sent_log", "mail_seen"])
    check("no e-mail address leaves", [row for row in rows if "@" in json.dumps(row)], [])
    check("the figures", figures(feed).split(":")[1].split(";")[0].strip(), "3 yes, 4 no, 0 other replies, 6 no answer")
    check("regions", [region_of("Singapore D22 Jurong, Tuas"), region_of("Johor"), region_of("Senai"), region_of("")], ["Singapore", "Johor", "Senai", ""])
    for failure in failures:
        print("FAILED", failure)
    print("ALL PASSED" if not failures else f"{len(failures)} FAILED")
    return 1 if failures else 0


def install() -> int:
    """Every 60 minutes, hidden, catching up when the computer was off: Task Scheduler on Windows, launchd on a Mac."""
    import machine
    script = botfeed.CODE_DIR / "appfeed.py"
    if not machine.IS_WINDOWS:
        print(machine.install_task(TASK_NAME, [sys.executable, str(script)], botfeed.CODE_DIR, every_minutes=60, limit_minutes=5))
        return 0
    order = f"""
$action = New-ScheduledTaskAction -Execute '{machine.hidden_python()}' -Argument '"{script}"' -WorkingDirectory '{botfeed.CODE_DIR}'
$hourly = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 60)
$settings = New-ScheduledTaskSettingsSet -Priority 6 -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskPath '{TASK_PATH}' -TaskName '{TASK_NAME}' -Action $action -Trigger $hourly -Settings $settings `
    -Description 'ReachPilot bot: the job applications and what was answered to them, read from the sent log and the inbox.' -Force | Out-Null
Get-ScheduledTask -TaskPath '{TASK_PATH}' -TaskName '{TASK_NAME}' | Select-Object TaskName, State
"""
    done = subprocess.run(["powershell", "-NoProfile", "-Command", order], capture_output=True, text=True)
    print((done.stdout or done.stderr).strip())
    return done.returncode


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command in ("show", "rows"):
        made = collect()
        print(figures(made))
        if made["missing"]:
            print("could not read: " + ", ".join(made["missing"]))
        if command == "rows":
            print(json.dumps(made["applications"], ensure_ascii=False, indent=1))
        sys.exit(0)
    if command == "hash":
        print(botfeed.key_hash())
        sys.exit(0)
    if command == "install":
        sys.exit(install())
    if command == "selftest":
        sys.exit(selftest())
    if command:
        print(__doc__)
        sys.exit(2)
    sys.exit(run())
