"""Feeds the ReachPilot Telegram bot the job applications and what was answered to them.

It runs on the computer where the mail is read, which need not be the one that applies: the applications that
went out by e-mail are in the sent log of the e-mail lane, and what the companies answered is in the inbox.
From both it makes one row for each application (when, where, which company, which position, and the answer:
yes, no, a reply of a person with no decision in it, not delivered, or none yet) and hands the rows to the bot, which draws them (/jobs) and shows them in
its app.

    python appfeed.py            collect and send (quiet when the Worker is not ready yet)
    python appfeed.py show       collect and print the figures, send nothing
    python appfeed.py rows       collect and print every row, send nothing
    python appfeed.py answers    every mail that came back to an application and how it was read, to check by eye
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
    "email_applications" optional: what the computer that applies knows of each mail of its "Email applications" task, which
                         names no place: {"applications": {"<Message-ID>": {"company", "position", "place"}}, "not_in_mailbox":
                         [{"to", "day", "company", "position", "place"}]} (applog.py writes it)
    "portal_applications" optional: the applications that computer made on company sites: {"applications": [{"day", "company",
                         "position", "ref", "place"}]} (applog.py). One that no mail told of is a row of its own.
    "replies"            optional: what came back to each e-mail application, read from the mailbox itself by its
                         conversation (job-digest's reply_reader.py, once a day): {"read": <unix time>, "applications":
                         {"<id>": {"log", "at", "day", "to", "subject", "said", "replies": [{"at", "from", "subject",
                         "words", "auto", "bounce", "failed", "how"}]}}}

Each is a file, or "github:<owner>/<repo>/<path>" (read with gh, which must be logged in). A source that is not
named or cannot be read is left out and said so; with no source at all nothing is sent. The last three are looked
for beside "replies" when they are not named (places.json, email_applications.json, portal_applications.json in
the same folder or repository): the applying computer writes them where the mailbox is written.

The rows it hands the bot are also kept for the dashboard's card "What came back": on this computer
(modules/botfeed/applications.json) and, so that a computer which does not read the mail shows the same figures
as the bot, as "feed_copy" (a file or "github:<owner>/<repo>/<path>"; applications_feed.json beside "replies"
when it is not named). The copy is written only when the rows changed.

What the mail says is read by rule, not by a model: a confirmation of an applicant system is an application, "we
regret", "not to move forward" and the like are a no, a request for an interview, a call or a next step is a
yes. What else comes back to an e-mail application is read too: a mail that could not be delivered is "bounced",
an automatic reply (out of office, "we have received your application") is no answer, and only what a person
wrote without a yes or a no in it is a "reply". The sent log's "replied" is not an answer: it only says that
some mail came from the recipient's domain, and for an address at gmail.com that is any mail at all.

A row also says what waits for me ("waits": "answer" when the last mail of a person asks for a call, a form or
an answer to a question; "site" when it asks for an application on their site) and what was asked ("asked",
one sentence). It waits until a mail of mine replies to that mail (the mailbox reader says so: "mine"), or until
it is 30 days old. For an invitation an applicant system sent, the inbox cannot say whether I answered: it waits
until it is old, or until it is marked as done in the bot (/done).

Where an application is for: the applying computer says it ("places", "email_applications",
"portal_applications"). Where it says nothing: the legal form of the company, a town or a district in its title
("Pte Ltd", "Sdn Bhd", "| East |"), else the country its address ends with. These are guesses, and only countries.

With "replies", an answer is exact: it is on the application whose conversation it is in, a machine's mail is
known by its headers and not by its words, and a bounce names the address. The applications of another program
that sent from the same mailbox are rows too. The inbox is then only read for what came after the mailbox was
last read (the feed is hourly, the mailbox is read once a day), so no answer is counted twice.
"""
from __future__ import annotations

import os
import platform
import base64
import json
import re
import subprocess
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

import ask
import botfeed

ANSWERS = ("yes", "no", "reply", "bounced")
# The task runs this without a console (pythonw). A console program it starts would open a window of
# its own on the screen for as long as it runs, unless it is started with this flag.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # 0x08000000 on Windows; refused on a Mac unless 0
ROWS_MOST = 3000            # what the Worker keeps (ROWS_MOST in its reachpilot-jobs.js)
CHARACTERS_MOST = 380000    # the Worker refuses a feed of more than 400,000 characters
TASK_PATH = "\\ReachPilot\\"
TASK_NAME = "Applications feed"
# A row as it is sent, in this order: the bot reads it by place.
ROW = ("day", "lane", "company", "position", "place", "answer", "answered", "waits", "asked")
WAITS_DAYS = 30             # what a person asked for longer ago than this is not said to wait any more
ASKED_MOST = 140
SOURCE_DEFAULTS = {"sent_log": "", "jobs_index": "", "open_applications": "", "mail_seen": "", "places": "", "replies": "",
                   "email_applications": "", "portal_applications": ""}
NOT_READ = ("feed_copy", "publish", "inbox_start")   # named beside the sources: where this computer's feed and applog.py write
BESIDE_REPLIES = ("places", "email_applications", "portal_applications")   # written where the replies file is
FEED_FILE = botfeed.PRIVATE / "applications.json"   # the rows as they were last collected, or last fetched from the copy
FEED_COPY_NAME = "applications_feed.json"
FEED_STALE_MINUTES = 90     # a computer that does not collect asks for the copy again after this long
FEED_RETRY_MINUTES = 10     # ... and after this long when the copy could not be read
FEED_COLLECTS_MINUTES = 180 # a computer that collects every hour asks for the copy only when it stopped collecting
CARD_ROWS = 8               # places and kinds of position the dashboard's card lists
# The kinds of position, as the bot groups them (FAMILIES in the Worker), first fit.
FAMILIES = (
    ("Open application", r"^open application$"),
    ("NPI / Product", r"\bnpi\b|\bnpd\b|new product|product (development|engineer)|\bpde\b"),
    ("AI / Software", r"\bai\b|\bml\b|machine learning|deep learning|software|data scien|mlops|developer|solutions? architect|research scientist|libraries|\bhpc\b|vlsi|\bsoc\b|chip design|\bit\b"),
    ("Mechanical / Design", r"mechanical|thermal|design engineer|tooling|\bcad\b|packaging|hardware design|robotics|materials"),
    ("Quality / Supplier", r"quality|reliab|\bqa\b|\bqc\b|inspection|failure analysis|supplier|supply"),
    ("Test / Validation", r"\btest|validation|verification|characteri[sz]ation|\bate\b"),
    ("Process", r"process|yield|integration|photo|etch|thin films|\bcmp\b|\bwet\b|\beuv\b|litho"),
    ("Manufacturing / Equipment", r"equipment|maintenance|manufactur|industrial|production|planning|operations|facilit|shift"),
    ("R&D", r"r ?& ?d\b|research|development"),
    ("Management", r"manager|\blead\b|\bhead\b|director|supervisor"),
)
FAMILY_RULES = tuple((name, re.compile(rule)) for name, rule in FAMILIES)

# What a refusal says, and what an invitation says. A mail that says both is a refusal.
NO = re.compile(r"regret to inform|not (?:to )?mov(?:e|ing) forward|not (?:been )?selected|unsuccessful|will not be (?:proceeding|moving|progressing)"
                r"|other candidates|(?:proceed|move forward) with other (?:profiles|applicants)|consider(?:s|ing)? (?:only )?singaporeans?|position has been filled|unable to (?:offer|proceed)|not be able to offer|decided not to"
                r"|unfortunate|sad to inform|not suitable|will not proceed|only open (?:for|to)|need singaporean|singapore citizens|citizens and (?:permanent|prs?\b)"
                r"|priority (?:is|will be|shall be)?\s?(?:given )?to\b[^.]{0,60}\b(?:locals?|citizens?|nationals?|malaysians?|singaporeans?|indonesians?|thais?|vietnamese|filipinos?)\b"
                r"|\b(?:only|must be|require) (?:for |to )?(?:an? )?(?:local |native )?(?:malaysians?|singaporeans?|thais?|vietnamese|citizens?|locals)\b"
                r"|preference[^.]{0,40}\b(?:locals?|malaysians?|singaporeans?|citizens?)\b"
                r"|not (?:fully |quite |closely |currently )?(?:match|meet|fit|align with)\b"
                r"|wish(?:ing)? you (?:all the best|every (?:\w+ and \w+ )?success|the (?:very )?best|success|good luck)\b[^.]{0,40}\b(?:search|finding|endeavou?rs|career|future)", re.I)
# "We take applications on our site only": the mail was not looked at, which is no refusal of the applicant.
SITE = re.compile(r"(?:only|solely) (?:accept|process|consider)\w* applications?|accept only applications|applications? (?:must|should|need to|have to) be submitted (?:through|via|on)"
                  r"|(?:unable to|not able to|cannot|can ?not|do not|don['\u2019]t) (?:consider|accept|process) applications? (?:sent |received |submitted )?(?:by|via|through) e-?mail", re.I)
# What only a person writes: an answer to a reminder. Such a mail is a reply even when it only says "wait".
PERSONAL = re.compile(r"thank(?:s| you)(?: very much)? for (?:[\w ,]{0,40}?\bfor )?(?:actively )?(?:following up|your follow[- ]?up|checking in|reaching out|writing|contacting me|your patience)"
                      r"|(?:sorry|apologi[sz]e) for the (?:delay|late)", re.I)
YES = re.compile(r"\binterview\b|schedul(?:e|ing) (?:a |an )?(?:call|chat|time|link|interview)|speak(?:ing)? with you|next step|phone screen"
                 r"|available (?:for|to) (?:a )?(?:call|chat|discussion|interview)|would like to (?:invite|arrange|discuss)|have a chat|call you"
                 r"|free (?:for|to have) (?:a )?(?:quick |short |brief )?(?:call|chat|discussion)|(?:quick|short|brief) (?:call|chat|discussion)|your availability", re.I)
# What a person asks for as the next round: this is a step forward even when the same mail says "shortlisted applicants will ...".
STEP = re.compile(r"(?:initial|first|next|preliminary) (?:screening|round|stage)|(?:online|technical|aptitude|written) (?:assessment|test)"
                  r"|complete (?:the|this|our|an?) [^.]{0,60}\b(?:form|assessment|test|questionnaire)\b", re.I)
# What comes back to an e-mail application and is no answer: the mail did not arrive, or a machine answered it.
# "If you are shortlisted we will call you for an interview" is such a mail, not an invitation.
BOUNCED = re.compile(r"address not found|wasn['\u2019]?t delivered|could ?n[o'\u2019]t be delivered|message blocked|delivery has failed"
                     r"|undeliverable|delivery status notification|recipient address rejected|mailbox (?:is )?full", re.I)
AUTOMATIC = re.compile(r"automatic reply|auto[- ]?reply|auto[- ]generated|out of (?:the )?office|\bon (?:annual |medical |maternity )?leave\b|do not reply"
                       r"|if you are shortlisted|only shortlisted|shortlisted (?:candidates?|applicants?) will|will be reviewed|will review (?:all|your)"
                       r"|should your (?:qualifications?|profile|experience|background|application)|if your (?:profile|application|experience|qualifications?) (?:is|are|fits?|match(?:es)?|meets?)"
                       r"|only (?:those|candidates|applicants) (?:who|that|whose)|if (?:you are|you're) (?:selected|successful|suitable)"
                       r"|delivery incomplete|temporary problem (?:while )?delivering", re.I)
# Mail that is about no application at all, though it may use the same words.
NOT_ABOUT_JOBS = re.compile(r"\[[\w.-]+/[\w.-]+\]|run failed|pull request|delivery (?:status|has failed)|undeliverable|postmaster", re.I)
RECEIVED = re.compile(r"received your application|has been received|thank you for applying|taking the time to apply|direct submission or referral"
                      r"|application received|your recent application|successfully received your application", re.I)
JOB_NUMBER = re.compile(r"\b(?:JR[- ]?\d{4,}|R-?\d{5,})\b", re.I)
# An application that went out by e-mail, as its subject names it: "Application: <position> - <name>".
# It begins a part of the row (sender , subject , first words), after "Re:" and the like: "we have received your
# application for the position of Engineer - Area Manufacturing" in the words of a receipt is no such subject.
SUBJECT = re.compile(r"(?:^| , )(?:[^,]{0,80}?: ?)?(?:Open [Aa]|A)pplication(?: for|:)\s+(.+?)\s+[\u2013-]\s+[A-Z][a-z]+ [A-Z][a-z]+")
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
REGIONS = ("Singapore", "Batam", "Johor", "Penang", "Malaysia", "Indonesia", "Vietnam", "Thailand", "Taiwan", "Japan", "China", "Philippines", "Hong Kong")
# What a person asks me for: a question, or a request. With it, the application waits for me.
ASK = re.compile(r"\?(?=\s|$)|\b(?:could|can|would|will) you\b|\bplease (?:share|send|provide|let|confirm|advise|reply|fill|complete|indicate|revert|submit|apply|find|sign)"
                 r"|\bkindly\b|let (?:me|us) know|are you (?:able|available|free|open|keen|interested)|your (?:availability|expected salary|notice period|earliest)", re.I)
# "Please apply online": what waits for me is an application on their site, not an answer by mail.
APPLY_THERE = re.compile(r"\bapply (?:online|via|through|on|at|here|directly)\b|\b(?:submit|complete) (?:your|an|the) application\b", re.I)
# The country a company's name or a title gives away when the mail names no place: the legal form of the
# company, a town, a district as an agency writes it ("| East |", "(Chemical/West)"), another script. A guess.
PLACE_HINTS = (
    ("Batam", re.compile(r"\bbatam\b|batamindo|\bmuka kuning\b|\btanjung uncang\b", re.I)),
    ("Johor", re.compile(r"\bjohor\b|\biskandar\b|\bsenai\b|pasir gudang|\bkulai\b", re.I)),
    ("Penang", re.compile(r"\bpenang\b|bayan lepas|batu kawan|\bprai\b|bukit mertajam", re.I)),
    ("Singapore", re.compile(r"\bpte\.? ?ltd\b|\b(?:tuas|jurong|woodlands|changi|ang mo kio|tampines|pasir ris|yishun|kallang|bedok|sgd)\b"
                             r"|[(/] ?(?:west|east|north|north[- ]?east|central)\)|\| ?(?:west|east|north|north[- ]?east|central) ?\|", re.I)),
    ("Malaysia", re.compile(r"\bsdn\.? ?bhd\b|\bberhad\b|kuala lumpur|\bselangor\b|shah alam|\bseremban\b|\bmelaka\b|\bmalacca\b|\bklang\b|\bkulim\b|\bkedah\b|\bmyr\b", re.I)),
    ("Indonesia", re.compile(r"^pt\.? |\bjakarta\b|\bcikarang\b|\bkarawang\b|\bsurabaya\b|\bbekasi\b|\btangerang\b", re.I)),
    ("Vietnam", re.compile(r"\bhanoi\b|\bha noi\b|ho chi minh|\bhcmc\b|bac ninh|hai phong|da nang|binh duong|dong nai|phu tho", re.I)),
    ("Thailand", re.compile(r"\bpcl\b|\bbangkok\b|\bchonburi\b|\brayong\b|\bayutthaya\b|pathum thani|samut prakan|bang khun tien|[\u0e00-\u0e7f]", re.I)),
    ("Taiwan", re.compile(r"\btaipei\b|\bhsinchu\b|\btaichung\b|\btainan\b|\bkaohsiung\b|\btaoyuan\b", re.I)),
    ("Philippines", re.compile(r"\bcebu\b|\bmanila\b|\blaguna\b|\bcavite\b|\bmakati\b", re.I)),
    ("China", re.compile(r"\bshenzhen\b|\bshanghai\b|\bsuzhou\b|\bdongguan\b|\bbeijing\b", re.I)),
)
COUNTRY_CODES = {"US": "United States", "UK": "United Kingdom", "IN": "India", "IL": "Israel", "DE": "Germany", "KR": "Korea", "JP": "Japan", "CN": "China"}
# A mail that only says its writer is away. It often has a machine's header, but not always.
AWAY = re.compile(r"automatic reply|auto[- ]?reply|out of (?:the )?office|on (?:annual |medical |maternity |paternity )?leave|limited access to (?:e-?mail|my)"
                  r"|no longer (?:with|work)|has left the company", re.I)
# The country an address ends with, for an application whose mail names no place. It is where the company's
# mail is registered, which is most often where the job is: a guess, and only the country.
ADDRESS_ENDS = {"sg": "Singapore", "my": "Malaysia", "id": "Indonesia", "vn": "Vietnam", "th": "Thailand", "tw": "Taiwan", "jp": "Japan", "cn": "China",
                "ph": "Philippines", "hk": "Hong Kong", "au": "Australia", "kr": "Korea", "in": "India", "de": "Germany"}
# Mail addresses anyone can have: the part after the @ says nothing about a company.
FREE_MAIL = re.compile(r"^(?:gmail|googlemail|yahoo|ymail|hotmail|outlook|live|icloud|me|proton|protonmail|qq|163|126|singnet|aol|msn)\.", re.I)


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
                                  capture_output=True, timeout=90, creationflags=NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            return None
        if done.returncode != 0:
            return None
        try:
            return json.loads(done.stdout.decode("utf-8-sig"))
        except ValueError:
            return None
    return botfeed.read_json(Path(where).expanduser(), None)


def named_sources(config: dict) -> dict:
    """Where each source is: as the configuration names it, and what the applying computer writes beside "replies"."""
    named = {**SOURCE_DEFAULTS, **(config.get("applications") if isinstance(config.get("applications"), dict) else {})}
    replies = str(named.get("replies") or "").strip()
    if "/" in replies.replace("\\", "/"):
        folder = replies.replace("\\", "/").rsplit("/", 1)[0]
        for name in BESIDE_REPLIES:
            if not str(named.get(name) or "").strip():
                named[name] = f"{folder}/{name}.json"
        if not str(named.get("feed_copy") or "").strip():
            named["feed_copy"] = f"{folder}/{FEED_COPY_NAME}"
    return named


def write_source(where: str, text: str, message: str) -> bool | None:
    """Writes a file where a source is named (a path, or "github:<owner>/<repo>/<path>", with gh), only when its
    words changed. -> True when it was written, None when it already said this, False when it could not be written."""
    where = str(where or "").strip()
    if not where:
        return False
    if not where.startswith("github:"):
        path = Path(where).expanduser()
        try:
            if path.read_text(encoding="utf-8") == text:
                return None
        except OSError:
            pass
        try:
            path.write_text(text, encoding="utf-8")
            return True
        except OSError:
            return False
    owner, repo, name = (where[len("github:"):].split("/", 2) + ["", ""])[:3]
    address = f"repos/{owner}/{repo}/contents/{name}"
    try:
        asked = subprocess.run(["gh", "api", address], capture_output=True, timeout=90, creationflags=NO_WINDOW)
        sha = ""
        if asked.returncode == 0:
            found = json.loads(asked.stdout.decode("utf-8"))
            sha = str(found.get("sha") or "")
            had = base64.b64decode(found.get("content") or "")
            if had and had.decode("utf-8") == text:
                return None
            if not had and sha:     # too large for this answer: ask for the words themselves
                whole = subprocess.run(["gh", "api", address, "-H", "Accept: application/vnd.github.raw"], capture_output=True, timeout=90,
                                       creationflags=NO_WINDOW)
                if whole.returncode == 0 and whole.stdout.decode("utf-8") == text:
                    return None
        body = {"message": message, "content": base64.b64encode(text.encode("utf-8")).decode("ascii"), **({"sha": sha} if sha else {})}
        with tempfile.TemporaryDirectory() as folder:
            order = Path(folder) / "order.json"
            order.write_text(json.dumps(body), encoding="utf-8")
            done = subprocess.run(["gh", "api", "-X", "PUT", address, "--input", str(order)], capture_output=True, timeout=180,
                                  creationflags=NO_WINDOW)
        return done.returncode == 0
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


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


def hinted_place(*words: object) -> str:
    """The country a company's name or a title gives away (PLACE_HINTS); "" when it gives none away."""
    for text in words:
        for place, rule in PLACE_HINTS:
            if rule.search(squeezed(text)):
                return place
    return ""


def asked_in(words: object) -> str:
    """Of what a person wrote, the sentence that asks for something, short enough to be said in a line."""
    sentences = [sentence.strip() for sentence in re.split(r"(?<=[.?!])\s+", squeezed(words)) if sentence.strip()]
    asks = lambda sentence: SITE.search(sentence) or APPLY_THERE.search(sentence) or STEP.search(sentence) or ASK.search(sentence)
    for fits in (asks, YES.search):          # what is asked for comes before "an interview" that is only spoken of
        for sentence in sentences:
            if fits(sentence):
                return sentence if len(sentence) <= ASKED_MOST else sentence[:ASKED_MOST - 1].rstrip() + "\u2026"
    return ""


def inbox_words(text: object) -> str:
    """Of a row of the inbox (sender , subject , first words), the words of the mail."""
    parts = squeezed(text).split(" , ", 2)
    return re.sub(r"^has attachment , ", "", parts[-1]) if len(parts) == 3 else squeezed(text)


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

    -> {"kind", "company", "position", "ref", "subject"} or None when it says nothing.
    subject: the position of an e-mail application that this mail answers ("" for a mail of an applicant system).
    kind: "sent" | "yes" | "no" for a mail of an applicant system; for a mail that answers an e-mail application
    "yes" | "no" | "bounced" (it did not arrive) | "auto" (a machine answered) | "reply" (a person, with no decision).
    """
    text = squeezed(text)
    if not text:
        return None
    answered = SUBJECT.search(text)
    subject = squeezed(answered.group(1)) if answered else ""
    if subject and BOUNCED.search(text):
        return {"kind": "bounced", "company": "", "position": subject, "ref": "", "subject": subject, "words": text.lower()}
    if NOT_ABOUT_JOBS.search(text):
        return None
    refused = bool(NO.search(text))
    automatic = not refused and bool(AUTOMATIC.search(text))
    invited = not refused and not automatic and bool(YES.search(text))
    received = not refused and not invited and (automatic or bool(RECEIVED.search(text)))
    if subject and not (refused or invited):
        return {"kind": "auto" if received else "reply", "company": "", "position": subject, "ref": "", "subject": subject}
    if not (refused or invited or received):
        return None
    position, ref = position_in(text)
    if received and not position:
        return None  # a receipt that names no position: no application that could be told from another
    if not ref:
        number = JOB_NUMBER.search(text)
        ref = number.group(0).upper().replace(" ", "").replace("-", "") if number and position else ""
    return {"kind": "no" if refused else "yes" if invited else "sent", "company": company_in(text), "position": position or subject,
            "ref": ref, "subject": subject}


# ---------------------------------------------------------------- the rows

def email_rows(sent_log, jobs_index, open_applications) -> list[dict]:
    """One row for each position an e-mail applied for; an open application is one row.
    A second mail for the same advert (to another address of the company) is no second row: it is under "logs"."""
    index = jobs_index if isinstance(jobs_index, dict) else {}
    opened = {str(one.get("email", "")).lower(): one for one in (open_applications if isinstance(open_applications, list) else []) if isinstance(one, dict)}
    rows = []
    seen: dict[str, dict] = {}
    for number, mail in enumerate((sent_log or {}).get("emails", []) if isinstance(sent_log, dict) else []):
        if not isinstance(mail, dict) or not re.match(r"\d{4}-\d{2}-\d{2}$", str(mail.get("date", ""))):
            continue
        subject = SUBJECT.search(str(mail.get("subject", "")))
        titles = [squeezed(title) for title in mail.get("titles", []) if squeezed(title)]
        urls = [str(url) for url in mail.get("urls", []) if url]
        shared = {"day": mail["date"], "lane": "email", "answer": "", "answered": "", "sent": number, "flagged": bool(mail.get("replied")),
                  "to": squeezed(mail.get("recipient")).lower(), "checked": 0,
                  "mail": plain(subject.group(1)) if subject else plain(mail.get("subject"))}
        logs = [squeezed(mail.get("message_id"))] if squeezed(mail.get("message_id")) else []
        if not urls:
            company = opened.get(str(mail.get("recipient", "")).lower(), {})
            place = re.search(r"\(([^()]+)\)\s*$", str(mail.get("subject", "")))
            rows.append({**shared, "logs": logs, "company": squeezed(company.get("company")), "position": "Open application",
                         "place": region_of(company.get("region") or (place.group(1) if place else ""))})
            continue
        for at, url in enumerate(urls):
            if url in seen:
                seen[url]["logs"] += logs
                continue
            known = index.get(url) if isinstance(index.get(url), dict) else {}
            seen[url] = {**shared, "logs": list(logs), "company": squeezed(known.get("company")),
                         "position": squeezed(known.get("title")) or (titles[at] if at < len(titles) else ""), "place": region_of(known.get("region"))}
            rows.append(seen[url])
    return rows


def answer_of(record: dict) -> tuple[str, str]:
    """(answer, day) that the mails which came back to one application add up to; ("", "") for no answer.

    A refusal or an invitation in a person's words decides, the last one said. A machine's mail (its header says
    so) is no answer, except that a refusal a system sends is still a refusal; a mail that only says its writer
    is away never is. A bounce counts when it names the address the application went to.

    Read in this order: "apply on our site" (a person's: a reply without a decision, whatever else it says), a
    refusal, a machine's or an absent writer's mail (skipped), a next step a person asks for (a screening form or
    round: yes), "we have it" or "an interview only if ..." (no decision; a reply only when a person answers a
    reminder), an invitation (yes), anything else a person wrote (a reply).
    """
    to = squeezed(record.get("to")).lower()
    decided = talked = bounced = ("", "")
    replies = [reply for reply in record.get("replies") or [] if isinstance(reply, dict)]
    for reply in sorted(replies, key=lambda one: one.get("at") or 0):
        day = day_of_stamp(reply.get("at"))
        if reply.get("bounce"):
            failed = [str(address).lower() for address in reply.get("failed") or []]
            if reply["bounce"] == "failed" and (to in failed or (not failed and reply.get("how") == "thread")):
                bounced = ("bounced", day)
            continue
        said = squeezed(f"{reply.get('subject', '')} , {reply.get('words', '')}")
        away = reply.get("auto") in ("subject", "receipt", "list") or bool(AWAY.search(said))
        if SITE.search(said):
            if not reply.get("auto") and not away:
                talked = ("reply", day)
        elif NO.search(said) and not away:
            decided = ("no", day)
        elif reply.get("auto") or away:
            continue
        elif STEP.search(said):
            decided = ("yes", day)
        elif AUTOMATIC.search(said) or RECEIVED.search(said):       # "we have it", "an interview only if ...": no decision
            if PERSONAL.search(said):
                talked = ("reply", day)
        elif YES.search(said):
            decided = ("yes", day)
        else:
            talked = ("reply", day)
    return decided if decided[0] else talked if talked[0] else bounced


def waits_of(record: dict, now: float) -> tuple[str, str, str]:
    """(what waits for me, what they asked, since which day) on one application; ("", "", "") when nothing does.

    It waits when the last mail of a person asks for something (a call, a form, a question: "answer"; an
    application on their site: "site"), I have not answered that mail since ("mine", which the mailbox reader
    sets when a mail of mine replies to theirs), and it is not older than WAITS_DAYS. A refusal asks for nothing.
    """
    people = [reply for reply in record.get("replies") or [] if isinstance(reply, dict) and not reply.get("bounce") and not reply.get("auto")]
    people = [reply for reply in people if not AWAY.search(squeezed(f"{reply.get('subject', '')} , {reply.get('words', '')}"))]
    if not people:
        return "", "", ""
    last = max(people, key=lambda one: one.get("at") or 0)
    at = last.get("at") or 0
    mine = record.get("mine") if isinstance(record.get("mine"), (int, float)) else 0
    if now - at > WAITS_DAYS * 86400:
        return "", "", ""
    words = squeezed(last.get("words"))
    said = squeezed(f"{last.get('subject', '')} , {words}")
    kind = ""
    if SITE.search(said) or APPLY_THERE.search(words):
        kind = "site"
    elif NO.search(said):
        kind = ""
    elif STEP.search(said):
        kind = "answer"
    elif AUTOMATIC.search(said) or RECEIVED.search(said):
        kind = ""
    elif YES.search(said) or ASK.search(words):
        kind = "answer"
    if kind == "answer" and mine >= at:
        kind = ""               # answered by mail. An application to make on their site is not made by a mail that says "I will"
    return (kind, asked_in(words), day_of_stamp(at)) if kind else ("", "", "")


def company_of_address(address: str) -> str:
    """"hr@acme-tech.com.sg" -> "Acme Tech": the company as its mail address names it; "" for a free mail address."""
    domain = squeezed(address).lower().split("@")[-1]
    if not domain or "." not in domain or FREE_MAIL.match(domain):
        return ""
    labels = domain.split(".")
    while len(labels) > 1 and (len(labels[-1]) <= 3 or labels[-1] in ("info", "asia", "tech", "jobs", "global")):
        labels.pop()
    return " ".join(word.capitalize() for word in re.split(r"[-_]+", labels[-1]) if word)


def job_words(record: dict) -> str:
    """Of what an application says, the sentence about the job: "... apply for the X position at Y, as advertised on Z."
    What follows is about the applicant, and the place he works at is not the place of the job."""
    return re.split(r"\.+\s+(?:I|My|As|With)\b", squeezed(record.get("said")), maxsplit=1)[0]


def company_of_record(record: dict) -> str:
    """The company as the application itself names it, else as its address does."""
    named = re.search(r"\bposition (?:(?:at|with) (.{2,80}?),? as advertised\b|advertised by (.{2,80})$)", job_words(record), re.I)
    name = squeezed((named.group(1) or named.group(2)) if named else "").strip(" .,")
    return name or company_of_address(record.get("to"))


def place_of_record(record: dict) -> str:
    """Where an application of the other program is for: a region its mail names, else what its title or the
    company's name gives away, else the country its address ends with."""
    for words in (record.get("subject"), job_words(record)):
        named = region_of(words)
        if named in REGIONS:
            return named
    subject = SUBJECT.search(squeezed(record.get("subject")))
    return (hinted_place(subject.group(1) if subject else "", company_of_record(record))
            or ADDRESS_ENDS.get(squeezed(record.get("to")).lower().rsplit(".", 1)[-1], ""))


def known_application(record: dict, position: str, known) -> dict:
    """What the applying computer says of one mail of its other program: by the mail's Message-ID, else (a mail the
    mailbox was not read for when it wrote) by the address, the day and the position. {} when it says nothing."""
    if not isinstance(known, dict):
        return {}
    by_id = known.get("applications") if isinstance(known.get("applications"), dict) else {}
    found = by_id.get(squeezed(record.get("mid")))
    if isinstance(found, dict):
        return found
    to = squeezed(record.get("to")).lower()
    for entry in known.get("not_in_mailbox") if isinstance(known.get("not_in_mailbox"), list) else ():
        if (isinstance(entry, dict) and to and squeezed(entry.get("to")).lower() == to and entry.get("day") == record.get("day")
                and same_position(entry.get("position"), position)):
            return entry
    return {}


def put_exact(rows: list[dict], replies, known=None, now: float = 0) -> list[dict]:
    """Puts what the mailbox says came back on the rows of the sent log. -> the applications that are not in the
    sent log (another program sent them), as rows. Every row it knows is marked with the time the mailbox was read.
    known: what the applying computer says of those other applications (the "email_applications" source); its
    company and place stand before what the mail's own words and address let guess."""
    if not isinstance(replies, dict) or not isinstance(replies.get("applications"), dict):
        return []
    read_at = replies.get("read") if isinstance(replies.get("read"), (int, float)) else 0
    now = now or read_at
    records = [record for record in replies["applications"].values() if isinstance(record, dict)]
    logged = {squeezed(record.get("log")): record for record in records if record.get("log")}
    for row in rows:
        answers = [answer_of(logged[log]) for log in row.get("logs", ()) if log in logged]
        if not answers:
            continue
        row["checked"] = read_at
        waiting = [found for found in (waits_of(logged[log], now) for log in row["logs"] if log in logged) if found[0]]
        if waiting:
            row["waits"], row["asked"], row["since"] = max(waiting, key=lambda found: found[2])
        said = sorted((answer for answer in answers if answer[0] in ("yes", "no", "reply")), key=lambda answer: (answer[0] != "reply", answer[1]))
        if said:
            row["answer"], row["answered"] = said[-1]
        elif len(answers) == len(row["logs"]) and all(answer[0] == "bounced" for answer in answers):
            row["answer"], row["answered"] = max(answers, key=lambda answer: answer[1])   # every mail for this advert came back
    more = []
    for number, record in enumerate(records):
        subject = SUBJECT.search(squeezed(record.get("subject")))
        if record.get("log") or not subject or not re.match(r"\d{4}-\d{2}-\d{2}$", str(record.get("day", ""))):
            continue
        answer, answered = answer_of(record)
        waits, asked, since = waits_of(record, now)
        position = squeezed(subject.group(1))
        opened = squeezed(record.get("subject")).lower().startswith("open application")
        said = known_application(record, position, known)
        more.append({"day": record["day"], "lane": "email", "company": squeezed(said.get("company")) or company_of_record(record),
                     "position": "Open application" if opened else position, "place": squeezed(said.get("place")) or place_of_record(record), "answer": answer, "answered": answered,
                     "waits": waits, "asked": asked, "since": since,
                     "mail": plain(position), "sent": -2 - number, "flagged": False, "to": squeezed(record.get("to")).lower(), "logs": [], "checked": read_at})
    return more


def review(replies) -> list[str]:
    """Every application something came back to, and under it each mail with how it was read. For the eye only:
    it names addresses and quotes mail, so it is printed here and sent nowhere."""
    if not isinstance(replies, dict) or not isinstance(replies.get("applications"), dict):
        return ["no \"replies\" source is named, or it cannot be read"]
    lines = []
    for record in replies["applications"].values():
        if not isinstance(record, dict) or not record.get("replies"):
            continue
        answer, answered = answer_of(record)
        lines.append(f"{record.get('day')}  {answer or 'no answer':9}  {record.get('to')}  |  {squeezed(record.get('subject'))[:90]}")
        for reply in record["replies"]:
            alone = answer_of({**record, "replies": [reply]})[0]
            kind = reply.get("bounce") or reply.get("auto") or "person"
            guess = " (newest of several)" if reply.get("guess") else ""
            lines.append(f"      {day_of_stamp(reply.get('at'))}  {alone or '-':7}  {kind:8} {reply.get('how', ''):9}{guess} {reply.get('from')}: "
                         f"{squeezed(reply.get('subject'))[:50]} | {squeezed(reply.get('words'))[:200]}")
    return lines


def known_words(replies) -> list[str]:
    """How each mail the mailbox read begins, to know it again in a row of the inbox."""
    if not isinstance(replies, dict) or not isinstance(replies.get("applications"), dict):
        return []
    begins = {plain(reply.get("words"))[:40] for record in replies["applications"].values() if isinstance(record, dict)
              for reply in record.get("replies") or [] if isinstance(reply, dict)}
    return [begin for begin in begins if len(begin) >= 24]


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
            invited = read["kind"] == "yes"       # the inbox cannot say whether I answered: it waits until it is too old
            row["waits"], row["asked"], row["since"] = ("answer", asked_in(inbox_words(mail.get("text"))), mail["day"]) if invited else ("", "", "")
    return rows


def answer_emails(rows: list[dict], mails: list[dict]) -> list[dict]:
    """Puts what was answered to an e-mail application on its rows. -> the answers that fit no row, as rows.

    Many applications go out under the same subject, and the inbox does not say which of them a reply answers. So
    one reply answers one mail: of the mails with that subject that had gone out by then, one that has no yes or
    no yet, first one the sent log knows a mail came back for, and of those the newest.
    An application the mailbox was read for after this mail came has its answer from there, exactly; this mail is
    not put on it, and when every application it could answer is such a one, it is left out.
    A yes or a no stays: a later out-of-office or bounced follow-up does not take it away. A reply with no decision
    and a mail that did not arrive are put on a row the sent log has, and make no row of their own; for them the
    subject must be the same to the letter, and a mail that did not arrive must name the address it was sent to
    (a copy to a second address that was refused says nothing about the application).
    """
    more = []
    for mail in mails:
        read = mail["read"]
        if not read["subject"] or read["kind"] not in ANSWERS:
            continue
        decided = read["kind"] in ("yes", "no")
        wanted = plain(read["subject"])
        fits = [row for row in rows if row["lane"] == "email" and row["mail"] and row["day"] <= mail["day"]
                and (row["mail"] == wanted or row["mail"].startswith(wanted) or wanted.startswith(row["mail"]))]
        open_fits = [row for row in fits if not row.get("checked") or mail.get("stamp", 0) > row["checked"]]
        if fits and not open_fits:
            continue
        fits = open_fits
        if not decided:
            fits = [row for row in fits if row["answer"] not in ("yes", "no") and row["mail"] == wanted
                    and (read["kind"] != "bounced" or (row["to"] and row["to"] in read["words"]))]
        hit = []
        if fits:
            best = max(fits, key=lambda row: (row["answer"] not in ("yes", "no"), row["answer"] != "bounced", row["flagged"], row["day"], row["sent"]))
            hit = [row for row in fits if row["sent"] == best["sent"]]
        if not hit and not decided:
            continue
        if not hit:
            hit = [row for row in more if row["mail"] == wanted]
        if not hit:
            hit = [{"day": mail["day"], "lane": "email", "company": read["company"], "position": read["subject"], "place": "", "answer": "", "answered": "",
                    "mail": wanted, "sent": -1, "flagged": False, "to": "", "logs": [], "checked": 0}]
            more.append(hit[0])
        for row in hit:
            row["answer"], row["answered"] = read["kind"], mail["day"]
            if decided:
                invited = read["kind"] == "yes"
                row["waits"], row["asked"], row["since"] = ("answer", asked_in(inbox_words(mail.get("text"))), mail["day"]) if invited else ("", "", "")
    return more


def put_portal(rows: list[dict], portal) -> list[dict]:
    """Puts the place of each application the applying computer made on a company site on the row a mail made for
    it. -> the applications no mail told of, as rows.

    A row is the application's when the company is the same and the mail named its job number, else when the
    position is the same, else (the inbox cuts a long position short) when the one begins the other; the surer
    way is tried for every application before the next. A row is one application's: two jobs of one name at one
    company are two applications, though their mails made one row.
    """
    listed = portal.get("applications") if isinstance(portal, dict) else None
    made = [one for one in (listed if isinstance(listed, list) else ()) if isinstance(one, dict) and squeezed(one.get("company"))
            and squeezed(one.get("position")) and re.match(r"\d{4}-\d{2}-\d{2}$", str(one.get("day", "")))]
    made.sort(key=lambda one: str(one["day"]))
    ways = (lambda row, one: bool(squeezed(one.get("ref"))) and squeezed(one.get("ref")).upper() in row.get("refs", ()),
            lambda row, one: plain(row["position"]) == plain(one["position"]),
            lambda row, one: same_position(row["position"], one["position"]))
    taken, placed = set(), set()
    for way in ways:
        for number, one in enumerate(made):
            if number in placed:
                continue
            fits = [row for row in rows if row["lane"] == "portal" and id(row) not in taken and plain(row["company"]) == plain(one["company"]) and way(row, one)]
            if fits:
                taken.add(id(fits[0]))
                placed.add(number)
                fits[0]["place"] = fits[0]["place"] or squeezed(one.get("place"))
    return [{"day": one["day"], "lane": "portal", "company": squeezed(one["company"]), "position": squeezed(one["position"]), "place": squeezed(one.get("place")),
             "answer": "", "answered": "", "refs": {squeezed(one.get("ref")).upper()} - {""}, "mail": ""} for number, one in enumerate(made) if number not in placed]


def put_places(rows: list[dict], places) -> None:
    known = {plain(key.split("|", 1)[0]) + "|" + plain(key.split("|", 1)[-1]): squeezed(place) for key, place in (places if isinstance(places, dict) else {}).items() if "|" in str(key)}
    for row in rows:
        if row["place"] or not known:
            continue
        for name in [*sorted(row.get("refs", ())), row["position"]]:
            place = known.get(plain(row["company"]) + "|" + plain(name))
            if place:
                row["place"] = place_named(place)     # "Shenzhen" is counted with China, like every other row
                break


def place_named(text: object) -> str:
    """A place as a career site writes it ("China, Shenzhen", "Fab 10N/X, Singapore", "US, CA, Santa Clara"), as it is counted here."""
    words = squeezed(text)
    if not words or re.match(r"\d+ Locations?$", words, re.I):
        return ""
    region = region_of(words)
    if region in REGIONS:
        return region
    hinted = hinted_place(words)
    first = words.split(",")[0].strip()
    return hinted or COUNTRY_CODES.get(first, words)


def collect(sources: dict | None = None, today: date | None = None) -> dict:
    """The feed: {"computer", "applications": [...], "read": when the mailbox was last read (Unix seconds, 0 when
    it was not)}; under "missing" the sources that could not be read, under "left_out" how many rows the Worker
    has no room for."""
    config = botfeed.load_config()
    read = sources if sources is not None else {name: read_source(where) for name, where in named_sources(config).items() if name not in NOT_READ}
    missing = [name for name in ("sent_log", "mail_seen") if read.get(name) is None]
    if sources is None:     # what is named and could not be read: with fewer rows than before, the feed is not whole
        named = named_sources(config)
        missing += [name for name in ("replies", *BESIDE_REPLIES) if str(named.get(name) or "").strip() and read.get(name) is None]
    seen = read.get("mail_seen") if isinstance(read.get("mail_seen"), dict) else {}
    seen = seen.get("seen") if isinstance(seen.get("seen"), dict) else {}
    mails = []
    known = known_words(read.get("replies"))
    for text, stamp in sorted(seen.items(), key=lambda item: (float(item[1]) if isinstance(item[1], (int, float)) else 0, item[0])):
        found = read_mail(text)
        if found and day_of_stamp(stamp):
            if found["subject"] and any(begin in plain(text) for begin in known):
                continue  # the mailbox read this very mail: it is on its application already
            mails.append({"day": day_of_stamp(stamp), "stamp": float(stamp), "read": found, "text": text})
    day = today or date.today()
    last = day.isoformat()
    oldest_wait = (day - timedelta(days=WAITS_DAYS)).isoformat()
    replies = read.get("replies") if isinstance(read.get("replies"), dict) else {}
    rows = email_rows(read.get("sent_log"), read.get("jobs_index"), read.get("open_applications"))
    rows += put_exact(rows, replies, read.get("email_applications"), datetime(day.year, day.month, day.day, 23, 59).timestamp())
    rows += answer_emails(rows, mails)
    rows += portal_rows(mails)
    rows += put_portal(rows, read.get("portal_applications"))
    put_places(rows, read.get("places"))
    sent = []
    for row in sorted(rows, key=lambda one: one["day"]):
        if not row["day"] or row["day"] > last:
            continue
        answer = row["answer"] if row["answer"] in ANSWERS else ""
        waits = row.get("waits", "") if answer in ("yes", "reply") and row.get("since", "") >= oldest_wait else ""
        sent.append({"day": row["day"], "lane": row["lane"], "company": botfeed.tidy(row["company"], 40), "position": botfeed.tidy(row["position"], 70),
                     "place": botfeed.tidy(row["place"] or hinted_place(row["position"], row["company"]), 28), "answer": answer,
                     "answered": row.get("since") if waits else row["answered"], "waits": waits, "asked": botfeed.tidy(row.get("asked", ""), ASKED_MOST) if waits else ""})
    kept, left_out = fitted(sent)
    read_at = replies.get("read") if isinstance(replies.get("read"), (int, float)) else 0
    return {"computer": botfeed.tidy(config.get("computer"), 24) or botfeed.platform.node().split(".")[0] or "computer", "applications": kept,
            "read": int(read_at), "missing": missing, "left_out": left_out}


def fitted(rows: list[dict], most: int = ROWS_MOST, characters: int = CHARACTERS_MOST) -> tuple[list[dict], int]:
    """(the rows the Worker has room for, how many were left out). The oldest rows without an answer go first:
    an answer is not lost to make room, and what is left out is said in the log, never dropped in silence."""
    size = lambda row: len(json.dumps([row.get(name, "") for name in ROW])) + 2
    over_rows = len(rows) - most
    over_characters = sum(size(row) for row in rows) + 200 - characters
    out: set[int] = set()
    for only_unanswered in (True, False):
        for number, row in enumerate(rows):
            if over_rows <= 0 and over_characters <= 0:
                break
            if number in out or (only_unanswered and row["answer"]):
                continue
            out.add(number)
            over_rows -= 1
            over_characters -= size(row)
    return [row for number, row in enumerate(rows) if number not in out], len(out)


def packed(feed: dict) -> dict:
    """The feed as it is sent: a row as a list in the order of ROW, which is little more than half the
    characters of a row with its names."""
    return {**feed, "applications": [[row.get(name, "") for name in ROW] for row in feed["applications"]]}


def figures(feed: dict) -> str:
    rows = feed["applications"]
    count = lambda test: sum(1 for row in rows if test(row))
    places: dict[str, int] = {}
    for row in rows:
        places[row["place"] or "place not known"] = places.get(row["place"] or "place not known", 0) + 1
    by_place = ", ".join(f"{name} {much}" for name, much in sorted(places.items(), key=lambda item: -item[1])[:6])
    return (f"{len(rows)} applications ({count(lambda row: row['lane'] == 'email')} by e-mail, {count(lambda row: row['lane'] == 'portal')} on company sites): "
            f"{count(lambda row: row['answer'] == 'yes')} yes, {count(lambda row: row['answer'] == 'no')} no, {count(lambda row: row['answer'] == 'reply')} replied without a decision, "
            f"{count(lambda row: row['answer'] == 'bounced')} not delivered, {count(lambda row: not row['answer'])} no answer; "
            f"{count(lambda row: row.get('waits'))} wait for me; {by_place}")


# ---------------------------------------------------------------- the rows, kept for the dashboard's card

def feed_text(feed: dict) -> str:
    return json.dumps(feed, ensure_ascii=False, indent=1) + "\n"


def keep_feed(feed: dict, now: datetime | None = None, file: Path = FEED_FILE, copy: str | None = None) -> str:
    """Keeps the rows that were collected: on this computer for its dashboard, and as the copy another computer's
    dashboard reads. The copy is written only when the rows are not the ones kept before. -> "" or what went
    wrong, for the log."""
    kept = botfeed.read_json(file, {})
    same = isinstance(kept, dict) and bool(kept.get("collected_here")) and kept.get("applications") == feed["applications"]
    made = {"at": botfeed.local_iso(now or datetime.now()), "computer": feed.get("computer", ""), "applications": feed["applications"]}
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(feed_text({**made, "collected_here": True}), encoding="utf-8")
    except OSError:
        return "the rows could not be kept on this computer"
    copy = named_sources(botfeed.load_config()).get("feed_copy", "") if copy is None else copy
    if same or not copy:
        return ""
    wrote = write_source(copy, feed_text(made), f"Applications as the bot was fed them ({made['at'][:10]})")
    return "" if wrote is not False else "the copy of the rows for another computer's dashboard could not be written"


def fed(now: datetime | None = None, file: Path = FEED_FILE, copy: str | None = None) -> dict | None:
    """The rows as they were last collected: {"at", "computer", "applications": [...]}; None when there are none.

    A computer that collects them (appfeed.py runs here) has them in its file. A computer that does not asks for
    the copy the collecting one writes: when it has no rows, when it last asked FEED_STALE_MINUTES ago, or
    FEED_RETRY_MINUTES ago when the copy could not be read then. What it gets is kept in the same file."""
    now = now or datetime.now()
    kept = botfeed.read_json(file, None)
    kept = kept if isinstance(kept, dict) and isinstance(kept.get("applications"), list) else None
    if kept:
        here = bool(kept.get("collected_here"))
        asked = botfeed.parse_time(kept.get("asked") or kept.get("at"))
        wait = FEED_COLLECTS_MINUTES if here and not kept.get("asked") else FEED_RETRY_MINUTES if kept.get("failed") else FEED_STALE_MINUTES
        if asked and (now - asked).total_seconds() < wait * 60:
            return kept
    copy = named_sources(botfeed.load_config()).get("feed_copy", "") if copy is None else copy
    found = read_source(copy) if copy else None
    if isinstance(found, dict) and isinstance(found.get("applications"), list) and (kept is None or str(found.get("at") or "") > str(kept.get("at") or "")):
        kept = {"at": str(found.get("at") or ""), "computer": str(found.get("computer") or ""), "applications": found["applications"]}
    elif kept is None:
        return None
    else:
        kept = {**kept, "failed": not isinstance(found, dict)}
    kept = {**kept, "asked": botfeed.local_iso(now)}
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(feed_text(kept), encoding="utf-8")
    except OSError:
        pass
    return kept


def family_of(position: object) -> str:
    """The kind of a position, as the bot groups them."""
    title = squeezed(position).lower()
    return next((name for name, rule in FAMILY_RULES if rule.search(title)), "Other")


def card(rows: list[dict]) -> dict:
    """The figures of the dashboard's card: how the applications were answered, in all, by place and by kind of
    position. The places Singapore, Johor and Batam are counted together as "first" too (they are applied to first)."""
    def counted(some: list[dict]) -> dict:
        count = {"total": len(some), "yes": 0, "no": 0, "reply": 0, "bounced": 0, "none": 0}
        for row in some:
            count[row.get("answer") if row.get("answer") in ANSWERS else "none"] += 1
        return count

    def grouped(name_of) -> list[dict]:
        groups: dict[str, list[dict]] = {}
        for row in rows:
            groups.setdefault(name_of(row), []).append(row)
        ordered = sorted(groups.items(), key=lambda item: (-len(item[1]), item[0]))
        return [{"name": name, **counted(some)} for name, some in ordered[:CARD_ROWS]]

    rows = [row for row in rows if isinstance(row, dict) and re.match(r"\d{4}-\d{2}-\d{2}$", str(row.get("day", "")))]
    days = sorted(row["day"] for row in rows)
    return {**counted(rows), "email": sum(1 for row in rows if row.get("lane") == "email"), "portal": sum(1 for row in rows if row.get("lane") == "portal"),
            "since": days[0] if days else "", "until": days[-1] if days else "",
            "first": counted([row for row in rows if row.get("place") in ("Singapore", "Johor", "Batam")]),
            "places": grouped(lambda row: squeezed(row.get("place")) or "Place not known"), "families": grouped(lambda row: family_of(row.get("position"))),
            "answered": sorted(({"day": row.get("answered") or row["day"], "company": row.get("company", ""), "position": row.get("position", ""),
                                 "place": row.get("place", ""), "answer": row["answer"]} for row in rows if row.get("answer") in ("yes", "reply")),
                               key=lambda one: one["day"], reverse=True)[:CARD_ROWS]}


STAGES_FILE = botfeed.PRIVATE / "stages.json"


def stages(file: Path = STAGES_FILE) -> list[dict]:
    """Where an application stands that no mail tells of ("interview done, dropped by me"), from a list kept by
    hand: [{"company", "text", "closed": true when nothing waits there any more}]."""
    listed = botfeed.read_json(file, [])
    return [{"company": botfeed.tidy(one.get("company") or "", 40), "text": botfeed.tidy(one.get("text") or "", 70), "closed": bool(one.get("closed"))}
            for one in (listed if isinstance(listed, list) else [])[:40] if isinstance(one, dict) and one.get("company") and one.get("text")]


INBOX_LATE_S = 3600         # the mail reader looks every ten minutes: silent for this long, it is started again


def inbox_of(state) -> dict:
    """What the mail reader (Titip Autopilot: the file named "mail_seen") left unread for me: {"on", "at": when it
    last looked, "unread": how many, "mails": [[sender, subject, day]]}; {} where it does not say."""
    if not isinstance(state, dict) or not isinstance(state.get("unread"), list):
        return {}
    mails = []
    for text in state["unread"]:
        parts = [part.strip() for part in re.sub(r"^unread, ", "", str(text)).replace("has attachment, ", "").split(" , ")]
        if len(parts) >= 3:
            mails.append([botfeed.tidy(parts[0], 30), botfeed.tidy(parts[1], 60), botfeed.tidy(parts[2], 12)])
    looked = state.get("lastCheck")
    return {"on": bool(state.get("on")), "at": int(looked) if isinstance(looked, (int, float)) else 0, "unread": len(state["unread"]), "mails": mails[:12]}


def wake_reader(state, start: str, now: float, launch=None) -> bool:
    """Starts the mail reader again when it is switched on and has not looked for an hour. start: the program or
    link named as "inbox_start"; one that runs already takes a second start for nothing."""
    looked = state.get("lastCheck") if isinstance(state, dict) else None
    if not start or not isinstance(looked, (int, float)) or not state.get("on") or now - looked < INBOX_LATE_S:
        return False
    try:
        (launch or os.startfile)(start)
        return True
    except (OSError, AttributeError):
        return False


def with_stages(rows: list[dict], known: list[dict]) -> list[dict]:
    """The rows, where one at a company that is closed waits for nobody any more."""
    closed = {one["company"].lower() for one in known if one["closed"]}
    return [{**row, "waits": "", "asked": ""} if row.get("waits") and row["company"].lower() in closed else row for row in rows]


def shrunk(feed: dict, missing: list[str], file: Path = FEED_FILE) -> int:
    """How many rows the feed lost because a source could not be read; 0 when it may replace the one before."""
    kept = botfeed.read_json(file, {})
    had = len(kept.get("applications") or []) if isinstance(kept, dict) else 0
    return max(0, had - len(feed["applications"])) if missing else 0


def run() -> int:
    way = botfeed.find_way_out()
    if way:
        botfeed.log("applications: the internet is reached through the office proxy")
    config = botfeed.load_config()
    worker = str(config["worker"]).strip()
    if not re.match(r"https://[\w.-]+/?$", worker):
        botfeed.log("applications: no Worker address in modules/botfeed/config.json (\"worker\": \"https://...\"); nothing sent")
        return 0
    feed = collect()
    missing = feed.pop("missing")
    left_out = feed.pop("left_out")
    if missing:
        botfeed.log("applications: could not read " + ", ".join(missing))
    if left_out:
        botfeed.log(f"applications: {left_out} of the oldest rows left out, the Worker keeps {ROWS_MOST} rows or {CHARACTERS_MOST} characters")
    lost = shrunk(feed, missing)
    if lost:
        botfeed.log(f"applications: {lost} rows fewer than before because of that; the last good ones stay, nothing sent")
        return 1
    if not feed["applications"]:
        botfeed.log("applications: no row to send; nothing sent")
        return 0 if len(missing) < 2 else 1
    known = stages()
    feed["applications"] = with_stages(feed["applications"], known)
    problem = keep_feed(feed)
    sources = named_sources(config)
    reader = read_source(sources["mail_seen"])
    inbox = inbox_of(reader)
    if inbox:
        feed["inbox"] = inbox
    if wake_reader(reader, str(sources.get("inbox_start") or ""), datetime.now().timestamp()):
        botfeed.log("applications: the mail reader had been silent for an hour and was started again")
    if known:
        feed["stages"] = known
    if problem:
        botfeed.log("applications: " + problem)
    # How this computer's ReachPilot tasks stand, for the bot's one report of the day (17 Dec 2026).
    feed["tasks"] = scheduled_tasks()
    # With this computer's open questions (ask.py); what I tapped in Telegram comes back with the answer.
    status, said = ask.with_feed(packed(feed), worker)
    if status == 200:
        botfeed.log("fed the bot: " + figures(feed))
        import todoask  # here, not at the top: it reads the To do page with all its modules

        todoask.after_feed()  # what I tapped on a To do question is run now, and what is new there is asked
        return 0
    reasons = {0: "the Worker could not be reached", 404: "the Worker has no feed address yet (not deployed)",
               503: "the Worker does not hold this feed's hash yet (python appfeed.py hash)", 403: "the Worker holds another hash than this key's"}
    botfeed.log(f"applications not fed ({status}): {reasons.get(status, botfeed.tidy(said, 120))}")
    return 0 if status in (404, 503) else 1     # not reached is a failure: the task says so


# ---------------------------------------------------------------- this computer's tasks, for the bot

TASK_FOLDER = "\\ReachPilot\\"
TASKS_MOST = 20
# What Task Scheduler says when a task has not run yet, and while it runs (SCHED_S_TASK_HAS_NOT_RUN, _RUNNING).
NOT_RUN_YET = 267011
RUNNING = 267009
LIST_TASKS = ("Get-ScheduledTask -TaskPath '\\ReachPilot\\' -ErrorAction SilentlyContinue | ForEach-Object { "
              "$i = $_ | Get-ScheduledTaskInfo; [pscustomobject]@{ name = $_.TaskName; state = [string]$_.State; "
              "result = [int64]$i.LastTaskResult; last = $i.LastRunTime.ToUniversalTime().ToString('o') } } | ConvertTo-Json -Compress")


def task_rows(found) -> list[dict]:
    """The tasks as the bot reads them: [{"name", "state": ok | failed | never | off, "last", "note"}]."""
    if isinstance(found, dict):
        found = [found]
    rows = []
    for task in found if isinstance(found, list) else []:
        if not isinstance(task, dict) or not str(task.get("name", "")).strip():
            continue
        result = task.get("result")
        last = str(task.get("last") or "")
        never = result == NOT_RUN_YET or not last or last.startswith(("0001", "1899", "1999"))
        if str(task.get("state", "")).lower() == "disabled":
            state, note = "off", ""
        elif never:
            state, note, last = "never", "", ""
        elif result in (0, RUNNING):
            state, note = "ok", ""
        else:
            code = result if isinstance(result, int) else 0
            state, note = "failed", f"exit 0x{code & 0xFFFFFFFF:X}"
        rows.append({"name": botfeed.tidy(task["name"], 40), "state": state, "last": last[:19] + "Z" if last else "", "note": note})
    return rows[:TASKS_MOST]


def scheduled_tasks(runner=None) -> list[dict]:
    """This computer's tasks under \\ReachPilot\\ in Task Scheduler; [] off Windows or when they cannot be read."""
    if runner is None and platform.system() != "Windows":
        return []
    try:
        if runner is None:
            done = subprocess.run(["powershell", "-NoProfile", "-Command", LIST_TASKS], capture_output=True, text=True, timeout=60,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            text = done.stdout
        else:
            text = runner()
        return task_rows(json.loads(text)) if text.strip() else []
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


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
    kind_of = lambda text: (read_mail(text) or {}).get("kind")
    check("an automatic reply is no answer", kind_of("Careers , Automatic reply: Application for AI Engineer \u2013 Sam Lee , Dear Applicant, Thank you for your interest. We have successfully received your application."), "auto")
    check("a shortlist that may lead to an interview is no invitation", kind_of("Careers , Re: Application for AI Engineer \u2013 Sam Lee , Dear Applicant, our team will review all applications. If you are shortlisted, we will contact you for an interview."), "auto")
    check("out of office", kind_of("Eli Tan , Out of Office Re: Application for Process Engineer \u2013 Sam Lee , Dear sender, I will be out of the office from 30 November and"), "auto")
    away = "Eve Lim , Automatic reply: Application: NPI Engineer - Sam Lee (R&D Mechanical Engineer) , Hi, I am currently on leave and will be back on 8 December."
    check("on leave", kind_of(away), "auto")
    gone = "me , Re: Application: NPI Engineer - Sam Lee (R&D Mechanical Engineer) , Address not found Your message wasn't delivered to b@agency.example because the domain couldn't be found."
    check("a mail that did not arrive", kind_of(gone), "bounced")
    check("a mail that was blocked", kind_of("me , Application for QC Engineer \u2013 Sam Lee , Message blocked Your message to k@agency.example has been blocked. See technical details below"), "bounced")
    check("a failed delivery of a postmaster", kind_of("me , postmaster 2 , Re: Application: NPI Engineer - Sam Lee (R&D Mechanical Engineer) , Delivery has failed to these recipients or groups: a@agency.example"), "bounced")
    held = "me , Re: Application: 2 Mechanical roles - Sam Lee (R&D Mechanical Engineer) , Dear Sam, Thank you for checking in. Your profile is currently under review for our requirements. I will get in touch"
    check("a person who has not decided", kind_of(held), "reply")
    check("citizens only is a no", kind_of("me , Re: Application for Yield Engineer \u2013 Sam Lee , has attachment , Hi Sam, We need Singaporean for this role Best Regards"), "no")
    check("locals only is a no", kind_of("me , Re: Application for Automation Manager \u2013 Sam Lee , Hi Sam, Sad to inform that we will not proceed your application as all the roles advertised are only open for Malaysia local"), "no")
    check("not suitable is a no", kind_of("me , Re: Application: 3 Mechanical roles - Sam Lee (R&D Mechanical Engineer) , Hi Sam, we have reviewed your resume, unfortunately, we find its not suitable for our client's requirements"), "no")
    dashed = "Thank you for applying to Borealis , has attachment , Dear Sam, We have received your application for the position of Senior Engineer - Area Manufacturing (Dry Etch) and are thrilled that you'd like to join Borealis! We are"
    check("a position with a dash in a receipt is no subject of an e-mail", read_mail(dashed), {"kind": "sent", "company": "Borealis", "position": "Senior Engineer - Area Manufacturing (Dry Etch)", "ref": "", "subject": ""})
    check("a failed build is no refusal", read_mail("Sam Lee , [sam/repo] Run failed: tests - main (abc1234) , the interview step was unsuccessful"), None)
    check("a newsletter says nothing", read_mail("The Buffer Team , Your weekly report , Here is how your posts did"), None)

    sent_log = {"emails": [
        {"recipient": "a@agency.example", "date": "2026-11-02", "subject": "Application: 2 Mechanical roles - Sam Lee (R&D Mechanical Engineer)", "titles": ["Mechanical Engineer", "Design Engineer"],
         "urls": ["https://jobs.example/1", "https://jobs.example/2"], "replied": True, "message_id": "<1@mail.example>"},
        {"recipient": "d@agency.example", "date": "2026-11-01", "subject": "Application: 2 Mechanical roles - Sam Lee (R&D Mechanical Engineer)", "titles": ["Tooling Engineer", "CAD Engineer"],
         "urls": ["https://jobs.example/7", "https://jobs.example/8"], "message_id": "<2@mail.example>"},
        {"recipient": "b@agency.example", "date": "2026-11-03", "subject": "Application: NPI Engineer - Sam Lee (R&D Mechanical Engineer)", "titles": ["NPI Engineer"], "urls": ["https://jobs.example/3"], "message_id": "<3@mail.example>"},
        {"recipient": "c@agency.example", "date": "2026-11-04", "subject": "Application: NPI Engineer - Sam Lee (R&D Mechanical Engineer)", "titles": ["NPI Engineer"], "urls": ["https://jobs.example/3"], "replied": True, "message_id": "<4@mail.example>"},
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
        "portal|Corvid|Senior NPI Engineer||", "portal|Acme|Senior Interconnect Engineer - Manufacturing|China|yes", "portal|Borealis|HBM PROCESS ENGINEER||no"]))
    check("nothing is missing", feed["missing"], [])
    sent = packed(feed)
    check("a row is sent as a list, in the order of ROW", [sent["computer"] == feed["computer"], len(sent["applications"]), [len(row) for row in sent["applications"]] == [len(ROW)] * len(rows),
                                                           sent["applications"][0] == [rows[0][name] for name in ROW]], [True, len(rows), True, True])
    check("a day to come is left out", len(collect({"sent_log": sent_log, "mail_seen": {"seen": {}}}, today=date(2026, 11, 3))["applications"]), 5)
    check("a source that cannot be read is named", collect({"sent_log": None, "mail_seen": None}, today=date(2026, 12, 7))["missing"], ["sent_log", "mail_seen"])
    check("no e-mail address leaves", [row for row in rows if "@" in json.dumps(row)], [])
    check("the figures", figures(feed).split(":")[1].split(";")[0].strip(), "3 yes, 4 no, 0 replied without a decision, 0 not delivered, 6 no answer")
    # What the sent log calls replied is no answer; what came back is read: the NPI mail to b@ did not arrive (the mail names the address), the refused mail keeps its no.
    check("a delay is no bounce", kind_of("me , Re: Application: NPI Engineer - Sam Lee (R&D Mechanical Engineer) , Delivery incomplete There was a temporary problem while delivering your message to b@agency.example. Gmail will retry"), "auto")
    more = collect({"sent_log": sent_log, "jobs_index": index, "mail_seen": {"seen": {gone: 1795400000, away: 1795450000, sorry: 1795500000}}}, today=date(2026, 12, 7))["applications"]
    check("replies that are no yes and no no", sorted(f"{row['position']}|{row['answer']}" for row in more if row["answer"]),
          ["Design Engineer (Tooling)|no", "Mechanical Engineer|no", "NPI Engineer|bounced"])
    waiting = collect({"sent_log": sent_log, "jobs_index": index, "mail_seen": {"seen": {held: 1795700000}}}, today=date(2026, 12, 7))["applications"]
    check("a person's reply with no decision", sorted(f"{row['position']}|{row['answer']}" for row in waiting if row["answer"]), ["Design Engineer (Tooling)|reply", "Mechanical Engineer|reply"])
    check("replied in the sent log alone is no answer", [row["answer"] for row in collect({"sent_log": sent_log, "mail_seen": {"seen": {}}}, today=date(2026, 12, 7))["applications"]], [""] * 6)
    check("regions", [region_of("Singapore D22 Jurong, Tuas"), region_of("Johor"), region_of("Senai"), region_of("")], ["Singapore", "Johor", "Senai", ""])

    # What the mailbox itself says came back (the "replies" source): an answer is on the application whose
    # conversation it is in. a@ and d@ got the same subject; only a@ was refused. The inbox would have put the
    # refusal on a@ too, by luck of the sent log's flag; without the flag it could not know.
    def back(at, words, **more):
        return {"id": str(at), "at": at, "from": "x@agency.example", "subject": "Re: Application", "words": words, "auto": "", "bounce": "", "failed": [], "how": "thread", **more}
    two = "Application: 2 Mechanical roles - Sam Lee (R&D Mechanical Engineer)"
    npi = "Application: NPI Engineer - Sam Lee (R&D Mechanical Engineer)"
    mailbox = {"read": 1796000000, "applications": {
        "g1": {"log": "<1@mail.example>", "day": "2026-11-02", "to": "a@agency.example", "subject": two, "replies": [
            back(1795500000, "Dear Sam, Thank you for writing to us. Unfortunately, our client does not offer work pass sponsorship, so we are unable to proceed further")]},
        "g2": {"log": "<2@mail.example>", "day": "2026-11-01", "to": "d@agency.example", "subject": two, "replies": [
            back(1795100000, "I am away until Monday and will call you when I am back.", auto="header"),
            back(1795200000, "", bounce="delayed", auto="header")]},
        "g3": {"log": "<3@mail.example>", "day": "2026-11-03", "to": "b@agency.example", "subject": npi, "replies": [
            back(1795400000, "Address not found", bounce="failed", failed=["b@agency.example"], auto="header")]},
        "g4": {"log": "<4@mail.example>", "day": "2026-11-04", "to": "c@agency.example", "subject": npi, "replies": [
            back(1795450000, "Message blocked", bounce="failed", failed=["copy@elsewhere.example"], auto="header"),
            back(1795600000, "Hi Sam, your profile is under review, I will get in touch."),
            back(1795700000, "Hi Sam, are you available for a call on Thursday?")]},
        "g5": {"log": "", "day": "2026-11-06", "to": "hr@acme-tech.com.sg", "subject": "Application for Process Engineer \u2013 Sam Lee", "said": "Dear Hiring Team", "replies": [
            back(1795800000, "Thank you. We regret to inform you that the position has been filled.", auto="header")]},
        "g6": {"log": "", "day": "2026-11-07", "to": "someone@gmail.com", "subject": "Application for QC Engineer \u2013 Sam Lee", "said": "I can start in Johor at once", "replies": []}}}
    exact = collect({"sent_log": sent_log, "jobs_index": index, "replies": mailbox, "mail_seen": {"seen": {}}}, today=date(2026, 12, 7))["applications"]
    told = lambda rows: sorted(f"{row['company']}|{row['position']}|{row['place']}|{row['answer']}|{row['answered']}" for row in rows if row["answer"] or row["company"] in ("Acme Tech", "") and row["place"])
    check("answers read from the mailbox", told(exact), sorted([
        "Agency One|Mechanical Engineer|Singapore|no|" + day_of_stamp(1795500000), "Agency One|Design Engineer (Tooling)|Singapore|no|" + day_of_stamp(1795500000),
        "|NPI Engineer||yes|" + day_of_stamp(1795700000), "Acme Tech|Process Engineer|Singapore|no|" + day_of_stamp(1795800000), "|QC Engineer|Johor||", "|Open application|Batam||"]))
    check("a row for each application, also the other program's", len(exact), 8)
    check("two mails went out for the NPI advert; one came back, the other was answered: the advert was answered", [row["answer"] for row in exact if row["position"] == "NPI Engineer"], ["yes"])
    only = {**mailbox, "applications": {key: record for key, record in mailbox["applications"].items() if key != "g4"}}
    half = collect({"sent_log": sent_log, "jobs_index": index, "replies": only, "mail_seen": {"seen": {}}}, today=date(2026, 12, 7))["applications"]
    check("an advert is not delivered only when every mail for it came back", [row["answer"] for row in half if row["position"] == "NPI Engineer"], [""])
    # The inbox knows the same refusal. It came before the mailbox was read, so it is not counted again on d@'s rows.
    both = collect({"sent_log": sent_log, "jobs_index": index, "replies": mailbox, "mail_seen": {"seen": {sorry: 1795500000, gone: 1795400000}}}, today=date(2026, 12, 7))["applications"]
    check("the inbox adds nothing the mailbox has read", told(both), told(exact))
    # A row of the inbox the computer saw late, after the mailbox was read: it is known by how it begins.
    late = collect({"sent_log": sent_log, "jobs_index": index, "replies": mailbox, "mail_seen": {"seen": {sorry: 1796050000}}}, today=date(2026, 12, 7))["applications"]
    check("a mail the mailbox read is known again", told(late), told(exact))
    # What came after the mailbox was read is taken from the inbox, until the mailbox is read again.
    fresh = "me , Re: Application: 2 Mechanical roles - Sam Lee (R&D Mechanical Engineer) , Hi Sam, can we schedule a call tomorrow morning?"
    newer = collect({"sent_log": sent_log, "jobs_index": index, "replies": mailbox, "mail_seen": {"seen": {fresh: 1796050000}}}, today=date(2026, 12, 7))["applications"]
    check("a newer mail in the inbox still counts", sorted(f"{row['position']}|{row['answer']}" for row in newer if row["answer"] == "yes"),
          ["CAD Engineer|yes", "NPI Engineer|yes", "Tooling Engineer|yes"])
    check("no e-mail address leaves with the mailbox's rows", [row for row in exact if "@" in json.dumps(row)], [])
    check("the company an address names", [company_of_address("hr@acme-tech.com.sg"), company_of_address("a@careers.borealis.com"), company_of_address("x@gmail.com"), company_of_address("")],
          ["Acme Tech", "Borealis", "", ""])
    check("a refusal a system sends is a refusal, an absence is none", [answer_of({"to": "a@b.example", "replies": [back(1, "We regret to inform you", auto="header")]})[0],
          answer_of({"to": "a@b.example", "replies": [back(1, "I am out of the office, unfortunately", auto="header")]})[0],
          answer_of({"to": "a@b.example", "replies": [back(1, "Thank you, we have received your application and will review it", auto="")]})[0]], ["no", "", ""])
    check("a bounce for another address is none", answer_of(mailbox["applications"]["g4"] | {"replies": mailbox["applications"]["g4"]["replies"][:1]}), ("", ""))
    said_by = lambda words, **more: answer_of({"to": "a@b.example", "replies": [back(1, words, **more)]})[0]
    check("locals first is a refusal; local experience asked for is none", [
        said_by("Thank you for following up. However, our current recruitment priority is to source and consider Malaysian candidates for this position. We will keep your application on record."),
        said_by("We require local experience for this role. Could you tell me more about yours?")], ["no", "reply"])
    step = "Shortlisted applicants will be invited for an interview at our office. As part of our initial screening, kindly complete the form below."
    check("a person asking for the next round is a yes; a system saying the same, or an interview only if, is no answer", [
        said_by(step), said_by(step, auto="header"),
        said_by("We confirm your profile is recorded. Should your qualifications meet our requirements, we will contact you for an interview."),
        said_by("Hi Sam, are you free for a quick call tomorrow?")], ["yes", "", "", "yes"])
    check("more refusals in a person's words", [
        said_by("After reviewing your profile, we feel that your qualifications may not fully match our current requirements. We wish you all the best in finding a suitable opportunity."),
        said_by("Thank you for following up. However, the client's preference for this role are only local Malaysians."),
        said_by("We will contact you if your qualifications match the requirements of the position.")], ["no", "no", ""])
    only_site = "Please note that all applications must be submitted through our online system. We are unfortunately unable to consider applications sent by email."
    check("'apply on our site' refuses the mail, not the applicant", [said_by(only_site), said_by(only_site, auto="header"),
          said_by("We regret to inform you that you were not selected. You are welcome to apply for other roles on our careers page.")], ["reply", "", "no"])
    check("a person who answers a reminder with 'wait' has replied; a system saying the same has not", [
        said_by("Thank you for actively following up. Only shortlisted candidates will be contacted for an interview."),
        said_by("Dear Applicant, this confirms that we have received your application. Only shortlisted candidates will be contacted for an interview."),
        said_by("Sorry for the delay. Ms Tan will reach out to arrange an initial conversation, and to schedule a call.")], ["reply", "", "yes"])
    wrote = lambda said, to="hr@borealis-works.com": {"to": to, "subject": "Application for QC Engineer \u2013 Sam Lee", "said": said}
    at_one = wrote("Dear Hiring Manager, I would like to apply for the QC Engineer position at Borealis Works Pte. Ltd., as advertised on JobStreet. I am an engineer at Acme in Batam, Indonesia, where I lead")
    by_one = wrote("Dear Hiring Team, I would like to apply for the QC Engineer position advertised by Zenith Parts (S) Pte Ltd.. I am an engineer at Acme in Batam", "jobs@zenith.com.sg")
    check("the company is the one the application names, else the one its address names",
          [company_of_record(at_one), company_of_record(by_one), company_of_record(wrote("Dear Sir, please find my CV."))], ["Borealis Works Pte. Ltd", "Zenith Parts (S) Pte Ltd", "Borealis Works"])
    check("where the applicant works is not where the job is", [place_of_record(at_one), place_of_record(by_one),
          place_of_record(wrote("I would like to apply for the QC Engineer position at Borealis Vietnam, as advertised on LinkedIn. I am an engineer in Batam")),
          place_of_record(wrote("I would like to apply for the QC Engineer position at Borealis Works, as advertised on LinkedIn. I am an engineer in Batam, Indonesia"))],
          ["Singapore", "Singapore", "Vietnam", ""])
    check("a company's legal form, a town or a district gives the country away; a bare name gives nothing", [
        hinted_place("Process Engineer | Up to $5,000 | East | Electronics"), hinted_place("EHS Executive (Chemical/West)"), hinted_place("Production Engineer", "Corvid Manufacturing Sdn. Bhd"),
        hinted_place("QC Supervisor (\u0e2b\u0e31\u0e27\u0e2b\u0e19\u0e49\u0e32)"), hinted_place("Fresh graduate", "Dune Group PCL"), hinted_place("R&D Executive", "PT Corvid Automotive"),
        hinted_place("Process Engineer (Senai)"), hinted_place("Equipment Engineer", "Acme"), hinted_place("Northeast Asia Sales Engineer")],
        ["Singapore", "Singapore", "Malaysia", "Thailand", "Thailand", "Indonesia", "Johor", "", ""])

    # What waits for me: the last mail of a person asks for something, and I have not answered that mail.
    asks = lambda words, at=1796000000, **more: {"to": "a@b.example", "replies": [back(1, "x")] and [{"at": at, "from": "a@b.example", "subject": "Re: Application", "words": words, "auto": "", "bounce": "", "failed": [], "how": "thread"}], **more}
    now = 1796000000 + 3 * 86400
    check("a call asked for waits for me, with what was asked", waits_of(asks("Hi Sam. Are you able to have a chat tomorrow 3pm? Regards, Eli"), now)[:2], ("answer", "Are you able to have a chat tomorrow 3pm?"))
    check("it waits no more once I answered that mail, or when it is old", [
        waits_of(asks("Are you able to have a chat tomorrow 3pm?", mine=1796000000 + 3600), now)[0],
        waits_of(asks("Are you able to have a chat tomorrow 3pm?", mine=1796000000 - 3600), now)[0],
        waits_of(asks("Are you able to have a chat tomorrow 3pm?"), now + (WAITS_DAYS + 1) * 86400)[0]], ["", "answer", ""])
    check("a form to complete and a question wait; a refusal, 'we will contact you' and 'under review' do not", [
        waits_of(asks(step), now)[0], waits_of(asks("Ms Tan will reach out. In the meantime, could you share what drew you to this role?"), now)[0],
        waits_of(asks("Unfortunately we are unable to proceed. Do you have other profiles in mind?"), now)[0],
        waits_of(asks("Thank you for contacting me. I will have the consultant in charge contact you."), now)[0],
        waits_of(asks("Thank you for checking in. Your profile is currently under review. I will get in touch with you."), now)[0]], ["answer", "answer", "", "", ""])
    check("'apply on our site' waits as an application to make there, also after I wrote that I will", [
        waits_of(asks(only_site), now)[0], waits_of(asks(only_site, mine=1796000000 + 3600), now)[0], waits_of(asks("Thanks for your interest Sam, Please apply online for your application to be considered."), now)[:2]],
        ["site", "site", ("site", "Thanks for your interest Sam, Please apply online for your application to be considered.")])
    asked_box = {"read": 1796000000 + 86400, "applications": {
        "w1": {"log": "<1@mail.example>", "at": 1795000000, "day": "2026-11-02", "to": "a@agency.example", "subject": "x", "replies": asks("Hi Sam, are you free for a quick call tomorrow?")["replies"]},
        "w2": {"log": "", "at": 1795000000, "day": "2026-11-20", "to": "hr@borealis-works.com", "subject": "Application for QC Engineer \u2013 Sam Lee",
               "said": "I would like to apply for the QC Engineer position at Borealis Works, as advertised on LinkedIn.", "mine": 1796000000 + 60,
               "replies": asks("Hi Sam, are you free for a quick call tomorrow?")["replies"]}}}
    waiting_feed = collect({"sent_log": sent_log, "jobs_index": index, "replies": asked_box, "mail_seen": {"seen": {invited: 1796050000}}}, today=date(2026, 12, 7))
    check("the rows say what waits, and since when", sorted((row["company"], row["answer"], row["waits"], row["answered"], row["asked"]) for row in waiting_feed["applications"] if row["waits"] or row["position"] == "QC Engineer"), [
        ("Acme", "yes", "answer", "2026-11-30", "Our team is interested in speaking with you about our JR2000002 Senior Interconnect Engineer - Manufacturing opportunity."),
        ("Agency One", "yes", "answer", "2026-11-30", "Hi Sam, are you free for a quick call tomorrow?"),
        ("Agency One", "yes", "answer", "2026-11-30", "Hi Sam, are you free for a quick call tomorrow?"),
        ("Borealis Works", "yes", "", "2026-11-30", "")])
    check("the feed says when the mailbox was read, and a row is sent with its nine fields", [waiting_feed["read"], len(packed(waiting_feed)["applications"][0]), len(ROW)], [1796000000 + 86400, 9, 9])
    check("an invitation of weeks ago waits no more", [row["waits"] for row in collect({"sent_log": sent_log, "mail_seen": {"seen": {invited: 1796050000}}}, today=date(2027, 1, 20))["applications"] if row["company"] == "Acme"], [""])

    check("what is asked for is said before an interview that is only spoken of", asked_in("The position is in Cebu. " + step), "As part of our initial screening, kindly complete the form below.")
    check("a place as a career site writes it", [place_named("China, Shenzhen"), place_named("US, CA, Santa Clara"), place_named("2 Locations"), place_named("Penang, Malaysia"), place_named("Taichung - Fab 16, Taiwan")],
          ["China", "United States", "", "Penang", "Taiwan"])
    portal_only = lambda number, position: (f"acme , Thank You for Applying for a Job at Borealis , Dear Sam , Thank you very much for taking the time to apply for the following position at Borealis: Position: {position} Job Number: Application Date: 2026 Nov 1{number} We", 1795000000 + number)
    seen_rows = dict([portal_only(1, "Process Engineer"), portal_only(2, "Yield Engineer"), portal_only(3, "Test Engineer")])
    check("a town in the places file is counted by its country", [row["place"] for row in collect({"sent_log": {"emails": []}, "mail_seen": {"seen": seen_rows}, "places": {"Borealis|Test Engineer": "Shenzhen"}}, today=date(2026, 12, 7))["applications"] if row["position"] == "Test Engineer"], ["China"])
    check("the review names what was read", len(review(mailbox)), 5 + 8)
    # What the applying computer says (applog.py): the company and the place of a mail of its other program, by
    # the mail's Message-ID, or by address, day and position while the mailbox was not read for it yet.
    posted = {**mailbox, "applications": {**mailbox["applications"],
              "g6": {**mailbox["applications"]["g6"], "mid": "<6@mail.example>"},
              "g7": {"log": "", "mid": "<7@mail.example>", "day": "2026-11-08", "to": "talent@gmail.com", "subject": "Application for Tooling Engineer \u2013 Sam Lee", "said": "Dear Sir", "replies": []}}}
    says = {"applications": {"<6@mail.example>": {"message_id": "<6@mail.example>", "to": "someone@gmail.com", "company": "Zenith Parts", "position": "QC Engineer", "place": "Penang"}},
            "not_in_mailbox": [{"to": "talent@gmail.com", "day": "2026-11-08", "company": "Eider Works", "position": "Tooling Engineer", "place": "Johor"},
                               {"to": "talent@gmail.com", "day": "2026-11-09", "company": "Another Day", "position": "Tooling Engineer", "place": "Vietnam"}]}
    placed = collect({"sent_log": sent_log, "jobs_index": index, "replies": posted, "email_applications": says, "mail_seen": {"seen": {}}}, today=date(2026, 12, 7))["applications"]
    check("the applying computer names the company and the place of its own mails",
          sorted(f"{row['company']}|{row['position']}|{row['place']}" for row in placed if row["position"] in ("QC Engineer", "Tooling Engineer") and row["day"] >= "2026-11-07"),
          ["Eider Works|Tooling Engineer|Johor", "Zenith Parts|QC Engineer|Penang"])
    check("what it does not know stays as the mail lets guess", [f"{row['company']}|{row['place']}" for row in placed if row["position"] == "Process Engineer"], ["Acme Tech|Singapore"])
    check("a file of another shape changes nothing", told(collect({"sent_log": sent_log, "jobs_index": index, "replies": mailbox, "email_applications": ["no"], "portal_applications": "no",
                                                                   "mail_seen": {"seen": {}}}, today=date(2026, 12, 7))["applications"]), told(exact))
    # The applications it made on company sites: the place goes on the row a mail made, by the job number or the
    # position; an application no mail told of is a row of its own; two jobs of one name are two applications.
    sites = {"applications": [
        {"day": "2026-11-10", "company": "ACME", "position": "Sr Product Eng.", "ref": "JR2000001", "place": "Taiwan"},          # the mail named this number
        {"day": "2026-11-12", "company": "Borealis", "position": "Engineer, Yield Enhancement", "ref": "JR300", "place": "Singapore"},   # no number in the mail: by position
        {"day": "2026-11-13", "company": "Borealis", "position": "Engineer, Yield Enhancement", "ref": "JR301", "place": "Johor"},       # the same name, another job
        {"day": "2026-11-05", "company": "Dune AI", "position": "Thermal Engineer", "ref": "", "place": "Batam"},                     # no mail told of it
        {"day": "2027-01-01", "company": "Corvid", "position": "A day to come", "ref": "JR9", "place": "Japan"},
        {"day": "", "company": "Corvid", "position": "No day", "ref": "JR8", "place": "Japan"}, "not a row"]}
    with_sites = collect({"sent_log": sent_log, "jobs_index": index, "mail_seen": {"seen": seen}, "portal_applications": sites,
                          "places": {"Corvid|Senior NPI Engineer": "Penang"}}, today=date(2026, 12, 7))["applications"]
    portal = sorted(f"{row['day']}|{row['company']}|{row['position']}|{row['place']}|{row['answer']}" for row in with_sites if row["lane"] == "portal")
    check("site applications: the place on the mail's row, and a row for what no mail told of", portal, sorted([
        day_of_stamp(1794900000) + "|Acme|Senior Product Engineer|Taiwan|no", day_of_stamp(1794900100) + "|Borealis|Engineer, Yield Enhancement|Singapore|",
        "2026-11-13|Borealis|Engineer, Yield Enhancement|Johor|", "2026-11-05|Dune AI|Thermal Engineer|Batam|", day_of_stamp(1796100000) + "|Dune AI|Software Engineer||yes",
        day_of_stamp(1794900300) + "|Corvid|Senior NPI Engineer|Penang|", day_of_stamp(1796600000) + "|Acme|Senior Interconnect Engineer - Manufacturing||yes",
        day_of_stamp(1795600000) + "|Borealis|HBM PROCESS ENGINEER||no"]))
    # The rows are kept for the dashboard's card: on the computer that collects them, and as a copy for another.
    with tempfile.TemporaryDirectory() as folder:
        here, copy, other = Path(folder) / "here" / "applications.json", str(Path(folder) / "applications_feed.json"), Path(folder) / "other" / "applications.json"
        noon = datetime(2026, 12, 7, 12, 0, 0)
        check("the first rows are kept and copied", [keep_feed(feed, noon, here, copy), botfeed.read_json(Path(copy), {}).get("applications") == rows,
              "collected_here" in botfeed.read_json(Path(copy), {}), botfeed.read_json(here, {}).get("collected_here")], ["", True, False, True])
        Path(copy).write_text("changed by hand", encoding="utf-8")
        check("the same rows are not copied again", [keep_feed(feed, noon.replace(hour=13), here, copy), Path(copy).read_text(encoding="utf-8"),
              botfeed.parse_time(botfeed.read_json(here, {})["at"]).hour], ["", "changed by hand", 13])
        fewer = {**feed, "applications": rows[:-1]}
        check("other rows are", [keep_feed(fewer, noon.replace(hour=14), here, copy), len(botfeed.read_json(Path(copy), {})["applications"])], ["", len(rows) - 1])
        check("a copy that cannot be written is said", keep_feed(feed, noon.replace(hour=14, minute=30), here, str(Path(folder) / "no" / "such" / "folder.json")),
              "the copy of the rows for another computer's dashboard could not be written")
        check("the collecting computer reads its own rows", [len(fed(noon.replace(hour=15), here, copy)["applications"]), fed(noon, Path(folder) / "none.json", "")], [len(rows), None])
        got = fed(noon.replace(hour=15), other, copy)
        check("another computer fetches the copy and keeps it", [len(got["applications"]), got["computer"], botfeed.read_json(other, {}).get("collected_here")], [len(rows) - 1, feed["computer"], None])
        Path(copy).write_text(feed_text({"at": botfeed.local_iso(noon.replace(hour=16)), "computer": "PC", "applications": rows[:2]}), encoding="utf-8")
        check("it asks again only after a while", [len(fed(noon.replace(hour=15, minute=30), other, copy)["applications"]), len(fed(noon.replace(hour=17), other, copy)["applications"])], [len(rows) - 1, 2])
        Path(copy).unlink()
        check("a copy that is gone leaves the rows it had", len(fed(noon.replace(hour=20), other, copy)["applications"]), 2)
        check("a file is written only when its words changed", [write_source(copy, "a", "m"), write_source(copy, "a", "m"), write_source(copy, "b", "m"), write_source("", "b", "m")], [True, None, True, False])
    check("the kinds of position, as the bot groups them", [family_of("Senior NPI Engineer"), family_of("Open application"), family_of("ENGINEER, THIN FILMS EQUIPMENT"),
          family_of("Thermal Design Engineer"), family_of("Section Supervisor"), family_of("Accountant")],
          ["NPI / Product", "Open application", "Process", "Mechanical / Design", "Management", "Other"])
    shown = card(with_sites)
    check("the card: every application is counted once, by its answer", [shown["total"], shown["yes"] + shown["no"] + shown["reply"] + shown["bounced"] + shown["none"], shown["email"] + shown["portal"]],
          [len(with_sites)] * 3)
    check("the card: the places that go first", [shown["first"]["total"], [place["name"] for place in shown["places"]][0], sum(place["total"] for place in shown["places"])],
          [sum(1 for row in with_sites if row["place"] in ("Singapore", "Johor", "Batam")), "Place not known", len(with_sites)])
    check("the card: who said yes, newest first", [(one["company"], one["answer"]) for one in shown["answered"]][:2], [("Acme", "yes"), ("Dune AI", "yes")])
    check("the card of no rows", [card([])["total"], card([])["places"], card([{"day": "?"}])["total"]], [0, [], 0])
    check("where the sources are: beside the replies file when they are not named", [
        named_sources({"applications": {"replies": "github:sam/mail/replies.json"}})["email_applications"],
        named_sources({"applications": {"replies": "github:sam/mail/replies.json", "places": "C:/mine/places.json"}})["places"],
        named_sources({"applications": {"replies": "/home/sam/mail/replies.json"}})["portal_applications"],
        named_sources({"applications": {}})["places"], named_sources({})["email_applications"]],
        ["github:sam/mail/email_applications.json", "C:/mine/places.json", "/home/sam/mail/portal_applications.json", "", ""])
    check("thanks for more than the reminder is still an answer to it",
          said_by("Thank you for your time, effort, and for following up on your application. Should your profile be shortlisted, a consultant will contact you."), "reply")
    many = [{"day": f"2026-11-{number + 1:02d}", "lane": "email", "company": "Plant Ltd", "position": "NPI Engineer", "place": "Batam",
             "answer": "no" if number in (0, 3) else "", "answered": ""} for number in range(8)]
    room, left = fitted(many, most=5)
    check("with no room, the oldest rows without an answer are left out and counted",
          [[row["day"][-2:] for row in room], left], [["01", "04", "06", "07", "08"], 3])
    one_row = len(json.dumps([many[1].get(name, "") for name in ROW])) + 2
    check("a feed too long for the Worker is cut the same way", [len(fitted(many, characters=200 + 6 * one_row + 4)[0]), fitted(many)[1]], [6, 0])     # + 4: the two rows that say "no"
    check("with answers only, the oldest go", [row["day"][-2:] for row in fitted([{**row, "answer": "no"} for row in many], most=6)[0]], ["03", "04", "05", "06", "07", "08"])
    found = [{"name": "Applications feed", "state": "Ready", "result": 0, "last": "2026-12-17T09:00:00.0000000Z"},
             {"name": "To do by the bot", "state": "Running", "result": RUNNING, "last": "2026-12-17T09:10:00.0000000Z"},
             {"name": "AAVSO forum follow-up", "state": "Ready", "result": NOT_RUN_YET, "last": "1999-11-30T00:00:00.0000000Z"},
             {"name": "Old lane", "state": "Disabled", "result": 0, "last": "2026-12-01T00:00:00.0000000Z"},
             {"name": "Broken lane", "state": "Ready", "result": -2147024894, "last": "2026-12-17T08:00:00.0000000Z"},
             {"name": "  ", "state": "Ready"}, "broken"]
    check("this computer's tasks as the bot reads them", task_rows(found), [
        {"name": "Applications feed", "state": "ok", "last": "2026-12-17T09:00:00Z", "note": ""},
        {"name": "To do by the bot", "state": "ok", "last": "2026-12-17T09:10:00Z", "note": ""},
        {"name": "AAVSO forum follow-up", "state": "never", "last": "", "note": ""},
        {"name": "Old lane", "state": "off", "last": "2026-12-01T00:00:00Z", "note": ""},
        {"name": "Broken lane", "state": "failed", "last": "2026-12-17T08:00:00Z", "note": "exit 0x80070002"}])
    check("one task alone (ConvertTo-Json gives no list), and nothing read", [task_rows(found[0])[0]["state"], task_rows(None), scheduled_tasks(lambda: ""), scheduled_tasks(lambda: "not json")],
          ["ok", [], [], []])
    check("twenty tasks at most", len(task_rows([{"name": f"T{n}", "result": 0, "last": "2026-12-17T09:00:00Z"} for n in range(30)])), TASKS_MOST)
    with tempfile.TemporaryDirectory() as folder:
        stage_file = Path(folder) / "stages.json"
        stage_file.write_text(json.dumps([{"company": "Acme", "text": "interview done, dropped", "closed": True}, {"company": "No text"}, "x"]), encoding="utf-8")
        check("where an application stands, by hand", [stages(stage_file), stages(Path(folder) / "none.json")],
              [[{"company": "Acme", "text": "interview done, dropped", "closed": True}], []])
        check("a closed company waits for nobody", [row["waits"] for row in with_stages([{"company": "ACME", "waits": "answer", "asked": "?"}, {"company": "Bee", "waits": "answer", "asked": "?"}], stages(stage_file))], ["", "answer"])
        kept_file = Path(folder) / "applications.json"
        kept_file.write_text(json.dumps({"applications": [{}] * 5}), encoding="utf-8")
        check("a feed that lost rows to a source it could not read does not replace the good one",
              [shrunk({"applications": [{}] * 2}, ["sent_log"], kept_file), shrunk({"applications": [{}] * 2}, [], kept_file),
               shrunk({"applications": [{}] * 6}, ["places"], kept_file), shrunk({"applications": []}, ["replies"], Path(folder) / "none.json")], [3, 0, 0, 0])
    left = {"on": True, "lastCheck": 1000, "unread": ["unread, Google , Security alert , 23 Dec , A new sign-in", "unread, Ann 3 , Re: Offer , has attachment, 16:42 , Hi", "odd"]}
    check("what is left unread", inbox_of(left), {"on": True, "at": 1000, "unread": 3, "mails": [["Google", "Security alert", "23 Dec"], ["Ann 3", "Re: Offer", "16:42"]]})
    check("no mail reader, or an older one", [inbox_of(None), inbox_of({"on": True})], [{}, {}])
    started = []
    check("a silent mail reader is started again, one that looks or is switched off is not",
          [wake_reader(left, "reader.lnk", now, started.append) for now in (1000 + INBOX_LATE_S, 1060)] + [wake_reader({**left, "on": False}, "reader.lnk", 99999, started.append), wake_reader(left, "", 99999, started.append), len(started)],
          [True, False, False, False, 1])
    check("a refusal in other words", [bool(NO.search(words)) for words in ("we have decided to proceed with other profiles that more closely align",
          "This role currently considers Singaporeans or PR only at the moment", "We would like to proceed with your application")], [True, True, False])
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
        botfeed.find_way_out()
        made = collect()
        print(figures(made))
        if made["missing"]:
            print("could not read: " + ", ".join(made["missing"]))
        if made["left_out"]:
            print(f"{made['left_out']} of the oldest rows left out: the Worker has no room for them")
        if command == "rows":
            print(json.dumps(made["applications"], ensure_ascii=False, indent=1))
        sys.exit(0)
    if command == "answers":
        botfeed.find_way_out()
        print("\n".join(review(read_source(named_sources(botfeed.load_config())["replies"]))))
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
