"""Says what the computer that applies knows about the applications it made, for the applications graph of the bot.

The graph is fed by appfeed.py on the computer that reads the mail, which need not be the one that applies. What a
mail does not say, only the applying computer knows: the place and the advert of an application that went out by
e-mail ("Application for <position> - <name>" names neither), the applications made on company sites that no
confirmation mail tells of, and the place of each job. This writes those three things where appfeed.py reads them:

    email_applications.json    {"applications": {"<Message-ID>": {"message_id", "to", "company", "position", "place",
                               "where", "url", "day", "source"}}, "not_in_mailbox": [the same, without an id]}
                               one entry for each mail of the "Email applications" task, under the Message-ID the
                               mailbox has for it ("mid" in the replies file). A mail the mailbox was not read for
                               yet stands under "not_in_mailbox" and is found by its address, day and position.
    portal_applications.json   {"applications": [{"day", "company", "position", "ref", "place", "where", "url"}]}
                               the applications made on company sites, from the state of the digest lane and from
                               the job tracker.
    places.json                {"<company>|<job number or position>": "<place>"} for every job the digest lane or
                               the tracker has listed, applied to or not.

"place" is the group the graph counts by: Singapore, Johor, Batam, Penang, else the country. "where" is the place
as it was written. A place that fits no group is kept as it was written.

    python applog.py            collect and write (quiet when nothing changed)
    python applog.py show       collect and print the counts, write nothing
    python applog.py install    the scheduled task (once a day, after the evening's applications; launchd on a Mac)
    python applog.py selftest   offline checks

Where it writes is named in modules/botfeed/config.json under "applications":

    "publish"    a folder, or "github:<owner>/<repo>" (written with gh, which must be logged in; a file is only
                 written when what it says changed, one commit for each)
    "replies"    optional: the replies file of the e-mail lane, for the Message-IDs; when it is not named and
                 "publish" is a repository, replies.json of that repository

It reads modules/email_apply/applications_log.csv and bigtech_jobs.csv, modules/jobs/digest_apply_state.json and
jobs_tracker.xlsx. What is not there is left out. It only reads them. The log says counts, never an address.
"""
from __future__ import annotations

import csv
import json
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import botfeed

TASK_NAME = "applications-log"
DAILY_AT = "22:50"                          # after "Email applications" (22:05, a quarter of an hour)
EMAIL_DIR = botfeed.CODE_DIR / "modules" / "email_apply"
JOBS_DIR = botfeed.CODE_DIR / "modules" / "jobs"
FILES = ("email_applications.json", "portal_applications.json", "places.json")
LOG_CLOCK = timezone(timedelta(hours=7))    # a time in the applications log without a zone: the applicant's clock (UTC+7)
NEAR_SECONDS = 15 * 60                      # the log's time and the mailbox's time of one mail differ by seconds
WORKDAY_URL = re.compile(r"https?://([a-z0-9-]+)\.wd\d+\.myworkdayjobs\.com/[^?#]*_([A-Za-z0-9-]+)/?(?:[?#].*)?$", re.I)
WORKDAY_PLACE = re.compile(r"/job/([^/]+)/")
SOME_LOCATIONS = re.compile(r"^\d+ Locations$", re.I)
DAY = re.compile(r"\d{4}-\d{2}-\d{2}$")
APPLIED = ("Applied", "Interview", "Offer", "Rejected")   # the tracker's words for an application that was made

# The group a place is counted in, first fit. The places that go first and Penang stand before their countries, so
# "Johor Bahru, Malaysia" is Johor. Names are whole words in any case. After the names come a country's letters
# and the two-letter states of the United States, which are told from words by their capitals ("Shenzhen, CN",
# "Sparks, NV"); the states that are also a country's letters (ID, IL, CO, IN) are left out.
GROUPS = (
    ("Singapore", r"singapore|tuas|jurong|woodlands|yishun|changi"),
    ("Johor", r"johor|pasir gudang|muar|senai|kulai|iskandar puteri|batu pahat|kluang"),
    ("Batam", r"batam\w*"),
    ("Penang", r"penang|pulau pinang|batu kawan|bayan lepas"),
    ("Malaysia", r"malaysia|kuala lumpur|selangor|melaka|negeri sembilan|kedah|kulim|perak"),
    ("Indonesia", r"indonesia|jakarta|semarang|tangerang|bogor|karawang|purwakarta|bekasi|cikarang|surabaya|bandung"),
    ("Vietnam", r"viet ?nam|hanoi|ho chi minh|hai ?phong|da ?nang|bac ?ninh"),
    ("Thailand", r"thailand|bangkok|chonburi|rayong|ayutthaya|samut prakan|pathum ?thani"),
    ("Philippines", r"philippines|manila|cebu|laguna|cavite|batangas"),
    ("Taiwan", r"taiwan|taipei|hsinchu|taichung|tainan|taoyuan|miaoli|kaohsiung"),
    ("Japan", r"japan|tokyo|hiroshima|osaka|yokohama"),
    ("Korea", r"korea|seoul"),
    ("China", r"china|shenzhen|shanghai|beijing|suzhou|xiamen|qingdao|guangzhou|dongguan|wuxi|chengdu"),
    ("India", r"india|bangalore|bengaluru|hyderabad|pune|chennai|noida|gurgaon|gurugram"),
    ("Israel", r"israel|yokneam|tel aviv|haifa|kiryat|hadera|petah|jerusalem|herzliya"),
    ("Canada", r"canada|toronto|vancouver|british columbia|ontario"),
    ("Germany", r"germany|munich|dresden|berlin"),
    ("Poland", r"poland|gdansk"),
    ("Ireland", r"ireland|leixlip|dublin"),
    ("Switzerland", r"switzerland|zurich"),
    ("Mexico", r"mexico|guadalajara"),
    ("Costa Rica", r"costa rica"),
    ("United Kingdom", r"united kingdom|england|scotland|london"),
    ("Australia", r"australia|sydney|melbourne"),
    ("Spain", r"spain|madrid|barcelona"),
    ("France", r"france|paris"),
    ("Netherlands", r"netherlands|eindhoven"),
    ("Denmark", r"denmark"),
    ("Brazil", r"brazil|sao paulo"),
    ("Saudi Arabia", r"saudi arabia|riyadh"),
    ("United States", r"united states|santa clara|boise|idaho|hillsboro|phoenix|austin|richardson|manassas|longmont|chicago"),
)
LETTERS = {"SG": "Singapore", "SGP": "Singapore", "MYS": "Malaysia", "IDN": "Indonesia", "VNM": "Vietnam", "THA": "Thailand", "PHL": "Philippines",
           "TWN": "Taiwan", "JPN": "Japan", "KOR": "Korea", "CN": "China", "CHN": "China", "PRC": "China", "IND": "India", "ISR": "Israel",
           "CAN": "Canada", "DEU": "Germany", "POL": "Poland", "IRL": "Ireland", "CHE": "Switzerland", "MEX": "Mexico", "GBR": "United Kingdom",
           "UK": "United Kingdom", "AUS": "Australia", "ESP": "Spain", "FRA": "France", "NLD": "Netherlands", "DNK": "Denmark", "BRA": "Brazil",
           "US": "United States", "USA": "United States"}
US_STATES = ("AL", "AZ", "CA", "FL", "GA", "MA", "MI", "MN", "NC", "NJ", "NM", "NV", "NY", "OH", "OR", "PA", "TX", "UT", "VA", "WA")
NAME_RULES = tuple((group, re.compile(rf"\b(?:{rule})\b", re.I)) for group, rule in GROUPS)
LETTER_RULE = re.compile(r"\b(" + "|".join(sorted([*LETTERS, *US_STATES], key=len, reverse=True)) + r")\b")


def squeezed(text: object) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def plain(text: object) -> str:
    """A company or a position as it is compared (as in appfeed.py): small letters, and only letters and digits."""
    return re.sub(r"[^a-z0-9]+", " ", squeezed(text).lower()).strip()


# ---------------------------------------------------------------- the place

def group_of(where: object) -> str:
    """"Fab 10A, Singapore" -> "Singapore"; "" when the words name no group."""
    words = squeezed(where).replace("_", " ")
    for group, rule in NAME_RULES:
        if rule.search(words):
            return group
    letters = LETTER_RULE.search(words)
    return LETTERS.get(letters.group(1), "United States") if letters else ""


def place_of(where: object, url: object = "") -> tuple[str, str]:
    """(the group the place is counted in, the place as it was written).

    "3 Locations" says nothing: the place a Workday address names is taken then ("/job/Taiwan-Hsinchu/...").
    A place that fits no group is its own group, so it is not lost.
    """
    written = squeezed(where)
    named = WORKDAY_PLACE.search(str(url or ""))
    in_address = squeezed(named.group(1).replace("---", ", ").replace("-", " ")) if named else ""
    if not written or SOME_LOCATIONS.match(written):
        written = in_address or written
    group = group_of(written) or group_of(in_address)
    return (group or ("" if SOME_LOCATIONS.match(written) else written)), written


def stamp_of(written: object) -> float:
    """Unix seconds of a time the applications log wrote ("2026-12-05T22:43:13"); 0 when it cannot be read."""
    try:
        moment = datetime.fromisoformat(squeezed(written))
    except ValueError:
        return 0
    return (moment if moment.tzinfo else moment.replace(tzinfo=LOG_CLOCK)).timestamp()


# ---------------------------------------------------------------- the applications sent by e-mail

def email_applications(log_rows: list[dict], replies) -> dict:
    """{"applications": {Message-ID: entry}, "not_in_mailbox": [entry]} from the rows of applications_log.csv and
    the mailbox as the replies file has it.

    A row of the log is the mail to the same address whose time is nearest, within a quarter of an hour; each
    mail is one row's. A row whose mail the mailbox does not have (not read yet, or deleted) is kept without an id.
    """
    records = replies.get("applications") if isinstance(replies, dict) else None
    mails: dict[str, list[dict]] = {}
    for record in (records.values() if isinstance(records, dict) else ()):
        if isinstance(record, dict) and record.get("mid") and not record.get("log"):
            mails.setdefault(squeezed(record.get("to")).lower(), []).append(record)
    found, missing, taken = {}, [], set()
    for row in sorted(log_rows, key=lambda one: squeezed(one.get("at"))):
        to = squeezed(row.get("to")).lower()
        at = stamp_of(row.get("at"))
        if not to or not at:
            continue
        group, where = place_of(row.get("region"))
        entry = {"to": to, "company": squeezed(row.get("company")), "position": squeezed(row.get("title")), "place": group,
                 "where": where, "url": squeezed(row.get("url")), "day": squeezed(row.get("at"))[:10], "source": squeezed(row.get("source"))}
        near = [record for record in mails.get(to, []) if record["mid"] not in taken
                and isinstance(record.get("at"), (int, float)) and abs(record["at"] - at) <= NEAR_SECONDS]
        if not near:
            missing.append(entry)
            continue
        mail = min(near, key=lambda record: abs(record["at"] - at))
        taken.add(mail["mid"])
        found[mail["mid"]] = {"message_id": mail["mid"], **entry, "day": squeezed(mail.get("day")) or entry["day"]}
    return {"applications": dict(sorted(found.items(), key=lambda item: (item[1]["day"], item[0]))), "not_in_mailbox": missing}


# ---------------------------------------------------------------- the applications made on company sites

def job_ref(key_or_url: object) -> str:
    """The job number of a state key ("workday:acme:jr117641") or of a Workday address, in capitals; "" if none."""
    text = squeezed(key_or_url)
    match = WORKDAY_URL.match(text)
    ref = match.group(2) if match else text.rsplit(":", 1)[-1] if ":" in text and "//" not in text else ""
    return re.sub(r"-\d$", "", ref.upper())      # Workday's "-1" of a posting that was put up again


def portal_applications(digest_state, digest_rows: list[dict], tracker_rows: list[dict]) -> tuple[list[dict], dict]:
    """(the applications made on company sites, oldest first; {"company|job number or position": place} of every job).

    digest_state: {key: {"status", "date", "company", "title", "url"}}, an application is status "applied".
    digest_rows: the jobs the digest listed ({"company", "title", "location", "url"}).
    tracker_rows: the Jobs sheet of the tracker ({"Key", "Status", "Company", "Title", "Location", "Applied on"}).
    """
    places: dict[str, str] = {}
    listed: dict[tuple[str, str], tuple[str, str]] = {}

    def note(company: object, ref: str, position: object, group: str) -> None:
        if not squeezed(company) or not group:
            return
        for name in (ref, position):
            if squeezed(name):
                places.setdefault(f"{squeezed(company)}|{squeezed(name)}", group)

    for row in digest_rows:
        ref = job_ref(row.get("url"))
        group, where = place_of(row.get("location"), row.get("url"))
        if ref:
            listed[(plain(row.get("company")), ref)] = (group, where)
        note(row.get("company"), ref, row.get("title"), group)
    made: dict[tuple[str, str], dict] = {}
    for row in tracker_rows:
        ref = job_ref(row.get("Key"))
        group, where = place_of(row.get("Location"))
        note(row.get("Company"), ref, row.get("Title"), group)
        day = squeezed(row.get("Applied on"))[:10]
        if squeezed(row.get("Status")) in APPLIED and DAY.match(day):
            made[(plain(row.get("Company")), ref or plain(row.get("Title")))] = {
                "day": day, "company": squeezed(row.get("Company")), "position": squeezed(row.get("Title")), "ref": ref,
                "place": group, "where": where, "url": ""}
    for key, entry in (digest_state.items() if isinstance(digest_state, dict) else ()):
        if not isinstance(entry, dict) or entry.get("status") != "applied" or not DAY.match(squeezed(entry.get("date"))):
            continue
        ref = job_ref(key)
        company = squeezed(entry.get("company"))
        group, where = listed.get((plain(company), ref)) or place_of("", entry.get("url"))
        note(company, ref, entry.get("title"), group)
        made[(plain(company), ref or plain(entry.get("title")))] = {
            "day": squeezed(entry["date"]), "company": company, "position": squeezed(entry.get("title")), "ref": ref,
            "place": group, "where": where, "url": squeezed(entry.get("url"))}
    applications = sorted(made.values(), key=lambda one: (one["day"], one["company"], one["position"]))
    return applications, dict(sorted(places.items()))


# ---------------------------------------------------------------- reading

def read_csv(path: Path) -> list[dict]:
    try:
        with open(path, encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle))
    except OSError:
        return []


def read_tracker(path: Path) -> list[dict]:
    """The rows of the tracker's Jobs sheet; [] when it is not there or openpyxl is not installed."""
    try:
        from openpyxl import load_workbook

        workbook = load_workbook(path, read_only=True)
        rows = workbook["Jobs"].iter_rows(values_only=True)
        headers = list(next(rows))
        table = [dict(zip(headers, values)) for values in rows]
        workbook.close()
        return [row for row in table if row.get("Key")]
    except Exception:  # no file, no openpyxl, the sheet is open in Excel, another layout: the tracker is left out
        return []


def collect(replies=None, email_dir: Path = EMAIL_DIR, jobs_dir: Path = JOBS_DIR) -> dict:
    """{file name: what it says} for what this computer has; {} on a computer that does not apply."""
    out = {}
    log_rows = read_csv(email_dir / "applications_log.csv")
    if log_rows:
        out["email_applications.json"] = email_applications(log_rows, replies)
    digest_state = botfeed.read_json(jobs_dir / "digest_apply_state.json", {})
    tracker_rows = read_tracker(jobs_dir / "jobs_tracker.xlsx")
    if digest_state or tracker_rows:
        applications, places = portal_applications(digest_state, read_csv(email_dir / "bigtech_jobs.csv"), tracker_rows)
        out["portal_applications.json"] = {"applications": applications}
        out["places.json"] = places
    return out


def figures(found: dict) -> str:
    said = []
    if "email_applications.json" in found:
        mail = found["email_applications.json"]
        with_place = sum(1 for entry in mail["applications"].values() if entry["place"])
        said.append(f"{len(mail['applications'])} e-mail applications ({with_place} with a place, {len(mail['not_in_mailbox'])} not in the mailbox yet)")
    if "portal_applications.json" in found:
        portal = found["portal_applications.json"]["applications"]
        said.append(f"{len(portal)} site applications ({sum(1 for one in portal if one['place'])} with a place)")
        said.append(f"{len(found['places.json'])} places of jobs")
    return ", ".join(said) or "nothing to say: this computer has no applications log, digest state or tracker"


# ---------------------------------------------------------------- writing

def as_text(data) -> str:
    return json.dumps(data, ensure_ascii=False, indent=1) + "\n"


def publish(found: dict, where: str, today: str = "") -> tuple[list[str], list[str]]:
    """Writes each file whose words changed (appfeed.write_source). -> (the files written, the ones that could not be)."""
    import appfeed
    written, failed = [], []
    today = today or datetime.now().strftime("%Y-%m-%d")
    for name in FILES:
        if name not in found:
            continue
        place = f"{where.rstrip('/')}/{name}" if where.startswith("github:") else str(Path(where).expanduser() / name)
        wrote = appfeed.write_source(place, as_text(found[name]), f"Applications as the applying computer knows them: {name} ({today})")
        if wrote is not None:
            (written if wrote else failed).append(name)
    return written, failed


def sources() -> tuple[str, str]:
    """(where to write, where the replies file is), from modules/botfeed/config.json."""
    named = botfeed.load_config().get("applications")
    named = named if isinstance(named, dict) else {}
    where = squeezed(named.get("publish"))
    replies = squeezed(named.get("replies")) or (f"{where}/replies.json" if where.startswith("github:") else "")
    return where, replies


def read_replies(where: str):
    import appfeed
    return appfeed.read_source(where)


def run() -> int:
    where, replies_at = sources()
    if not where:
        botfeed.log("applications log: no place to write in modules/botfeed/config.json (\"applications\": {\"publish\": \"github:<owner>/<repo>\"}); nothing written")
        return 0
    replies = read_replies(replies_at)
    found = collect(replies)
    if not found:
        botfeed.log("applications log: " + figures(found))
        return 0
    if "email_applications.json" in found and replies is None:
        botfeed.log("applications log: the replies file could not be read, so the e-mail applications are left as they are")
        found.pop("email_applications.json")
    written, failed = publish(found, where)
    if written or failed:
        botfeed.log("applications log: " + figures(found) + "; written: " + (", ".join(written) or "none")
                    + ("; could not be written: " + ", ".join(failed) if failed else ""))
    return 1 if failed else 0


# ---------------------------------------------------------------- offline checks

def selftest() -> int:
    failures = []

    def check(name: str, got, want) -> None:
        if got != want:
            failures.append(f"{name}: got {got!r}, want {want!r}")

    group = lambda where, url="": place_of(where, url)[0]
    check("Singapore by its name and by its letters", [group("Fab 10A, Singapore"), group("SGP"), group("SG; AU"), group("Singapore,SGP")], ["Singapore"] * 4)
    check("a town of Johor is Johor, not Malaysia", [group("Johor Bahru, Johor, Malaysia"), group("Muar, Malaysia"), group("Pasir Gudang, Pasir Gudang, Malaysia")], ["Johor"] * 3)
    check("Batam and Penang before their countries", [group("Batam, Riau Islands, Indonesia"), group("Batamindo Industrial Park"), group("Batu Kawan, Pulau Pinang (Penang), Malaysia")], ["Batam", "Batam", "Penang"])
    check("a region of the e-mail lane is its country", [group("Kedah / Kulim"), group("Metro Manila"), group("Chonburi"), group("Semarang"), group("Hsinchu")],
          ["Malaysia", "Philippines", "Thailand", "Indonesia", "Taiwan"])
    check("a country by its letters, a state by its capitals", [group("Asia/CHN/Qingdao - NEQC"), group("Vietnam, Ho_Chi_Minh_City"), group("Boise, ID - Main Site"), group("Sparks, NV")],
          ["China", "Vietnam", "United States", "United States"])
    check("a place that fits no group is kept as written", place_of("Lagos, Nigeria"), ("Lagos, Nigeria", "Lagos, Nigeria"))
    check("whole words only, and letters only in capitals", [group("Indiana"), group("Tebrau Ind. Park"), group("Can Tho, Vietnam"), group("Shenzhen, CN")],
          ["Indiana", "Tebrau Ind. Park", "Vietnam", "China"])
    workday = "https://{site}.wd1.myworkdayjobs.com/en-US/External/job/{place}/{title}_{ref}"
    thermal = workday.format(site="acme", place="Taiwan-Hsinchu", title="Thermal-Engineer", ref="JR2029574")
    check("'3 Locations' says nothing: the address does", [place_of("3 Locations", thermal), place_of("3 Locations", "")], [("Taiwan", "Taiwan Hsinchu"), ("", "3 Locations")])

    t0 = 1_796_000_000                     # 2026-11-30 07:53:20 at UTC+7
    check("the log's clock is the applicant's, whatever this computer's is", [stamp_of("2026-11-30T07:53:20"), stamp_of("2026-11-30T00:53:20+00:00"), stamp_of("no time")], [t0, t0, 0])
    mailed = lambda mid, to, at, log="": {"mid": mid, "to": to, "at": at, "day": "2026-11-30", "log": log, "replies": []}
    logged = lambda at, to, title, company, region: {"at": at, "to": to, "title": title, "company": company, "region": region, "source": "JobStreet", "url": "https://jobs.example/1"}
    mailbox = {"applications": {
        "a": mailed("<1@mail>", "hr@acme.example", t0 + 4),
        "b": mailed("<2@mail>", "hr@acme.example", t0 + 86400 + 2),                       # a second application to the same address
        "c": mailed("<3@mail>", "jobs@other.example", t0 + 30, log="<in-the-sent-log@mail>"),   # a mail of the other lane
        "d": mailed("<4@mail>", "jobs@other.example", t0 + 3600)}}                        # an hour off: another mail
    rows = [logged("2026-11-30T07:53:20", "HR@acme.example", "Process Engineer", "Acme Pte Ltd", "Johor"),
            logged("2026-12-01T07:53:20", "hr@acme.example", "QC Engineer", "Acme Pte Ltd", "Singapore"),
            logged("2026-11-30T07:53:20", "jobs@other.example", "NPI Engineer", "Other Sdn Bhd", "Kuala Lumpur"),
            logged("", "", "", "", "")]
    made = email_applications(rows, mailbox)
    check("each row of the log gets the mail to its address that is nearest in time", list(made["applications"]), ["<1@mail>", "<2@mail>"])
    check("an entry says what the mail does not", made["applications"]["<1@mail>"],
          {"message_id": "<1@mail>", "to": "hr@acme.example", "company": "Acme Pte Ltd", "position": "Process Engineer", "place": "Johor",
           "where": "Johor", "url": "https://jobs.example/1", "day": "2026-11-30", "source": "JobStreet"})
    check("a row whose mail is not in the mailbox is kept without an id", [(one["company"], one["place"], one["where"]) for one in made["not_in_mailbox"]], [("Other Sdn Bhd", "Malaysia", "Kuala Lumpur")])
    check("a mailbox that was not read keeps every row without an id", [len(email_applications(rows, box)["not_in_mailbox"]) for box in ({}, None, {"applications": []})], [3, 3, 3])

    yield_job = workday.format(site="borealis", place="Fab-10NX-Singapore", title="Engineer--Yield-Enhancement", ref="JR117641")
    state = {"workday:borealis:jr117641": {"status": "applied", "date": "2026-11-18", "company": "Borealis", "title": "Engineer, Yield Enhancement", "url": yield_job},
             "workday:acme:jr2029574-1": {"status": "applied", "date": "2026-11-21", "company": "Acme", "title": "Thermal Engineer", "url": thermal},
             "workday:corvid:jr1": {"status": "queued", "date": "2026-11-21", "company": "Corvid", "title": "Not applied to yet", "url": ""}}
    digest = [{"company": "Borealis", "title": "Engineer, Yield Enhancement", "location": "Fab 10N/X, Singapore", "url": yield_job},
              {"company": "Acme", "title": "Thermal Engineer", "location": "3 Locations", "url": thermal},
              {"company": "Borealis", "title": "Senior Thin Films Equipment Engineer", "location": "Muar, Malaysia",
               "url": workday.format(site="borealis", place="Muar-Malaysia", title="Senior-Thin-Films", ref="JR200")}]
    tracker = [{"Key": "workday:acme:JR2029574", "Status": "Applied", "Company": "Acme", "Title": "Thermal Engineer", "Location": "Taiwan, Hsinchu", "Applied on": "2026-11-21 00:00:00"},
               {"Key": "workday:dune:R2854", "Status": "Applied", "Company": "Dune", "Title": "Mechanical Engineer", "Location": "Shenzhen, CN", "Applied on": "2026-11-08 00:00:00"},
               {"Key": "workday:eider:3168846", "Status": "New", "Company": "Eider", "Title": "Mechanical Engineer", "Location": "Johor Bahru, Johor, Malaysia", "Applied on": None}]
    applications, places = portal_applications(state, digest, tracker)
    check("a site application is one row, from the digest state or the tracker", [(one["day"], one["company"], one["ref"], one["place"]) for one in applications],
          [("2026-11-08", "Dune", "R2854", "China"), ("2026-11-18", "Borealis", "JR117641", "Singapore"), ("2026-11-21", "Acme", "JR2029574", "Taiwan")])
    check("it keeps the place as written and the advert", (applications[1]["where"], applications[1]["url"]), ("Fab 10N/X, Singapore", yield_job))
    check("every listed job has its place, by its number and by its position",
          [places.get(key) for key in ("Borealis|JR117641", "Borealis|Engineer, Yield Enhancement", "Borealis|Senior Thin Films Equipment Engineer", "Borealis|JR200", "Eider|3168846", "Acme|JR2029574", "Corvid|JR1")],
          ["Singapore", "Singapore", "Johor", "Johor", "Johor", "Taiwan", None])

    with tempfile.TemporaryDirectory() as folder:
        nowhere = Path(folder) / "none"
        check("a computer that does not apply has nothing to say", collect(None, nowhere, nowhere), {})
        first = publish({"places.json": {"Acme|JR1": "Singapore"}}, folder)
        again = publish({"places.json": {"Acme|JR1": "Singapore"}}, folder)
        changed = publish({"places.json": {"Acme|JR1": "Johor"}}, folder)
        check("a file is written only when what it says changed", [first, again, changed], [(["places.json"], []), ([], []), (["places.json"], [])])
        check("and it says the new words", botfeed.read_json(Path(folder) / "places.json", None), {"Acme|JR1": "Johor"})

    for failure in failures:
        print("FAILED", failure)
    print("ALL PASSED" if not failures else f"{len(failures)} FAILED")
    return 1 if failures else 0


def install() -> int:
    """Once a day after the evening's applications, catching up when the computer slept: launchd on a Mac."""
    import machine
    if not machine.IS_MAC:
        print(f"The applications log is written by the computer that applies. Schedule it there once a day: {sys.executable} {botfeed.CODE_DIR / 'applog.py'}")
        return 0
    print(machine.install_task(TASK_NAME, [sys.executable, str(botfeed.CODE_DIR / "applog.py")], botfeed.CODE_DIR, daily_at=DAILY_AT, limit_minutes=10))
    return 0


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "show":
        print(figures(collect(read_replies(sources()[1]))))
        sys.exit(0)
    if command == "install":
        sys.exit(install())
    if command == "selftest":
        sys.exit(selftest())
    if command:
        print(__doc__)
        sys.exit(2)
    sys.exit(run())
