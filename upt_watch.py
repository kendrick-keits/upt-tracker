#!/usr/bin/env python3
"""
UPT Job Watcher for MilRecruiter

MilRecruiter has no public API, so this reads its public pages (robots.txt
allows these):
  1. https://app.milrecruiter.com/squadrons  - every squadron and whether it is
     "Currently Accepting Applications" for UPT
  2. /squadrons/<name> for each squadron accepting UPT - its open jobs with
     aircraft, application deadline and job link

Sends a phone alert for each new UPT posting, reminds you before deadlines, and
rebuilds two web pages of all open UPT postings: index.html (cards) and
list.html (one line per posting). Rated postings are ignored.

Standard library only - no pip installs needed.

Usage:
  python upt_watch.py                 # fetch live, alert, build page
  python upt_watch.py --no-notify     # skip push and email alerts
  python upt_watch.py --test-alert    # send a test push and email, nothing else
  python upt_watch.py --squadrons-html F --pages-dir D   # offline test
                                      # (D holds <squadron-slug>.html files)

Environment variables (all optional):
  NTFY_TOPIC    ntfy.sh topic for phone push alerts (keep it private: anyone who knows it can read them)
  NTFY_SERVER   defaults to https://ntfy.sh
  EMAIL_TO      address that gets email alerts (needs the two SMTP_ settings below)
  SMTP_USER     sending account, e.g. a Gmail address
  SMTP_PASSWORD its app password, never the normal account password
  SMTP_HOST     defaults to smtp.gmail.com
  SMTP_PORT     defaults to 465 (any other port uses STARTTLS)
  SITE_URL      link opened when you tap an alert
  SITE_DOMAIN   custom domain for GitHub Pages, e.g. jobs.peanutsandalmonds.com
  SITE_TZ       time zone for dates on the pages (default America/Denver)
  REMIND_DAYS   days before a deadline to send a reminder (default 14,7,2; "off" for none)
  DELAY         seconds between squadron page requests (default 1.5)
"""

import argparse
import datetime as dt
import html
import json
import os
import re
import shutil
import smtplib
import ssl
import sys
import time
import urllib.request
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

BASE_URL = "https://app.milrecruiter.com"
SQUADRONS_URL = BASE_URL + "/squadrons"
ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "data" / "state.json"
SITE_DIR = ROOT / "site"
USER_AGENT = "Mozilla/5.0 (personal UPT job watcher; checks every few hours)"
JOB_TYPE = "UPT"
VERSION = "1.3"
ASSETS_DIR = ROOT / "assets"


# --------------------------------------------------------------------------
# Fetching & parsing
# --------------------------------------------------------------------------

def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _text(fragment: str) -> str:
    no_tags = re.sub(r"<[^>]+>", " ", fragment)
    return re.sub(r"\s+", " ", html.unescape(no_tags)).strip()


def _chunks(page: str, start_pattern: str, end_marker: str | None = None) -> list[str]:
    starts = [m.start() for m in re.finditer(start_pattern, page)]
    out = []
    for s, e in zip(starts, starts[1:] + [len(page)]):
        chunk = page[s:e]
        if end_marker and end_marker in chunk:
            chunk = chunk[: chunk.index(end_marker) + len(end_marker)]
        out.append(chunk)
    return out


def parse_squadrons(page: str) -> list[dict]:
    """Every squadron on the directory page, with its hiring status."""
    squadrons = []
    for li in _chunks(page, r"<li[^>]*data-squadron-id=", "</li>"):
        sid = re.search(r'data-squadron-id="(\d+)"', li).group(1)
        name = re.search(r'<h2[^>]*>\s*<a[^>]*href="/squadrons/([^"]+)"[^>]*>(.*?)</a>', li, re.S)
        wing_comp = re.search(r'data-test="wing-and-component"[^>]*>(.*?)</p>', li, re.S)
        wing, _, component = _text(wing_comp.group(1)).rpartition(" | ") if wing_comp else ("", "", "")
        info = li.split('data-test="follow-toggle"')[0]
        paras = [_text(p) for p in re.findall(r"<p(?![^>]*data-test)[^>]*>(.*?)</p>", info, re.S)]
        aircraft = next((p.split(":", 1)[1].strip() for p in paras if p.startswith("Aircraft:")), "")
        location = next((p for p in paras if not p.startswith("Aircraft:")), "")

        def accepting(kind: str) -> bool:
            block = re.search(rf'id="{kind}-positions-{sid}"(.*?)</div>\s*<span', li, re.S)
            return bool(block and "Currently Accepting" in block.group(1))

        slug = name.group(1) if name else ""
        squadrons.append({
            "id": sid,
            "slug": slug,
            "name": _text(name.group(2)) if name else f"Squadron {sid}",
            "wing": wing,
            "component": component,
            "location": location,
            "aircraft": aircraft,
            "UPT": accepting("upt"),
            "RATED": accepting("rated"),
            "url": f"{SQUADRONS_URL}/{slug}" if slug else SQUADRONS_URL,
        })
    return squadrons


def parse_squadron_jobs(page: str) -> list[dict]:
    """Open jobs listed on one squadron's page."""
    section = page.split('id="squadron_job_postings"', 1)
    if len(section) < 2:
        return []
    jobs = []
    for card in _chunks(section[1], r'<div id="job_posting_\d+"'):
        jid = re.search(r'id="job_posting_(\d+)"', card).group(1)

        def field(label: str) -> str:
            m = re.search(rf">\s*{label}\s*</p>\s*<p[^>]*>(.*?)</p>", card, re.S)
            return _text(m.group(1)) if m else ""

        link = re.search(r'href="(/squadrons/[^"]+/job_postings/\d+)"', card)
        jobs.append({
            "id": jid,
            "type": field("Type").split(" ")[0].upper(),
            "aircraft": field("Aircraft"),
            "deadline": field("Application Deadline"),
            "url": BASE_URL + link.group(1) if link else "",
        })
    return jobs


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------

def load_state() -> dict:
    if STATE_FILE.exists():
        state = json.loads(STATE_FILE.read_text())
        state.setdefault("jobs", {})
        state.setdefault("squadrons", {})
        return state
    return {"squadrons": {}, "jobs": {}, "last_checked": None}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True))


def _reminders_due(job: dict, today: dt.date) -> list[int]:
    """Reminder points (e.g. 14, 7) this posting's deadline has already reached."""
    deadline = _deadline(job)
    if not deadline or deadline < today:
        return []
    points = map(int, re.findall(r"\d+", os.environ.get("REMIND_DAYS", "").strip() or "14,7,2"))
    return sorted(n for n in points if (deadline - today).days <= n)


def deadline_reminders(state: dict, now: str) -> list[str]:
    """One alert each time a posting reaches a reminder point. Waits for daytime."""
    local = dt.datetime.fromisoformat(now).astimezone(_local_tz())
    if local.hour < REMIND_FROM_HOUR:
        return []
    alerts = []
    dated = [j for j in state["jobs"].values() if j.get("active") and _deadline(j)]
    for job in sorted(dated, key=_deadline):
        due = _reminders_due(job, local.date())
        if not due or due[0] in job.get("reminded", []):
            continue
        job["reminded"] = due
        days = (_deadline(job) - local.date()).days
        when = {0: "CLOSES TODAY", 1: "CLOSES TOMORROW"}.get(days, f"CLOSES IN {days} DAYS")
        alerts.append(f"{when}: {job['aircraft']} - {job['squadron']} ({job['component']}), "
                      f"{job['location']}. Apply by {_nice_date(_deadline(job))}. {job['url']}")
    return alerts


def update_state(state, squadrons, jobs_by_slug, failed_slugs, now) -> list[str]:
    alerts = []
    first_run = state["last_checked"] is None
    seen_ids = set()
    today = dt.datetime.fromisoformat(now).astimezone(_local_tz()).date()

    for sq in squadrons:
        old_sq = state["squadrons"].get(sq["id"], {})
        sq_jobs = [j for j in jobs_by_slug.get(sq["slug"], []) if j["type"] == JOB_TYPE]

        for job in sq_jobs:
            seen_ids.add(job["id"])
            rec = state["jobs"].get(job["id"])
            info = {**job, "squadron": sq["name"], "squadron_url": sq["url"], "slug": sq["slug"],
                    "component": sq["component"], "location": sq["location"], "wing": sq["wing"]}
            if rec is None:
                state["jobs"][job["id"]] = {**info, "first_seen": now, "last_seen": now, "active": True}
                if not first_run:
                    # This alert already gives the deadline, so don't also send a reminder now.
                    state["jobs"][job["id"]]["reminded"] = _reminders_due(job, today)
                    alerts.append(
                        f"NEW {job['type']}: {job['aircraft']} - {sq['name']} ({sq['component']}), "
                        f"{sq['location']}. Deadline {job['deadline'] or 'not listed'}. {job['url']}"
                    )
            else:
                if rec.get("deadline") != job["deadline"]:
                    rec["reminded"] = _reminders_due(job, today) if rec.get("active") else []
                if rec.get("deadline") != job["deadline"] and rec.get("active"):
                    alerts.append(
                        f"DEADLINE CHANGED {job['type']}: {sq['name']} "
                        f"{rec.get('deadline')} -> {job['deadline']}. {job['url']}"
                    )
                rec.update({**info, "last_seen": now, "active": True})
                rec.pop("closed_on", None)

        # Fallback: squadron says it's accepting UPT but no UPT posting was listed.
        if sq["UPT"] and not old_sq.get("UPT") and not first_run \
                and sq["slug"] not in failed_slugs and not sq_jobs:
            alerts.append(f"UPT OPEN: {sq['name']} ({sq['component']}), {sq['location']} - "
                          f"{sq['aircraft']}. {sq['url']}")
        state["squadrons"][sq["id"]] = {**sq, "last_seen": now}

    # Postings that disappeared (skip squadrons whose page failed to load this run).
    for rec in state["jobs"].values():
        if rec.get("type") != JOB_TYPE:
            rec["active"] = False  # drop any non-UPT records from older versions
        elif rec.get("active") and rec["id"] not in seen_ids and rec.get("slug") not in failed_slugs:
            rec["active"] = False
            rec["closed_on"] = now

    state["last_checked"] = now
    return alerts


# --------------------------------------------------------------------------
# Notifications
# --------------------------------------------------------------------------

def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def _title(alerts: list[str]) -> str:
    if all(a.startswith("CLOSES") for a in alerts):
        return f"UPT deadline reminder ({len(alerts)})"
    return f"MilRecruiter: {len(alerts)} UPT update(s)"


def send_push(alerts: list[str]) -> None:
    server = _env("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    req = urllib.request.Request(
        f"{server}/{_env('NTFY_TOPIC')}", data="\n\n".join(alerts).encode("utf-8"), method="POST",
        headers={
            "Title": _title(alerts),
            "Tags": "airplane",
            "Click": _env("SITE_URL", SQUADRONS_URL),
            "User-Agent": USER_AGENT,
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        print(f"Push sent ({resp.status})")


def send_email(alerts: list[str]) -> None:
    msg = EmailMessage()
    msg["Subject"] = _title(alerts)
    msg["From"] = f"UPT Tracker <{_env('SMTP_USER')}>"
    msg["To"] = _env("EMAIL_TO")
    msg.set_content("\n\n".join(alerts) + f"\n\nAll open postings: {_env('SITE_URL', SQUADRONS_URL)}\n")
    host, port, tls = _env("SMTP_HOST", "smtp.gmail.com"), int(_env("SMTP_PORT", "465")), ssl.create_default_context()
    if port == 465:
        smtp = smtplib.SMTP_SSL(host, port, timeout=30, context=tls)
    else:
        smtp = smtplib.SMTP(host, port, timeout=30)
    with smtp:
        if port != 465:
            smtp.starttls(context=tls)
        smtp.login(_env("SMTP_USER"), _env("SMTP_PASSWORD").replace(" ", ""))
        smtp.send_message(msg)
    print("Email sent")


# Each way of sending alerts, with the settings it needs.
CHANNELS = {
    "push": (send_push, ("NTFY_TOPIC",)),
    "email": (send_email, ("EMAIL_TO", "SMTP_USER", "SMTP_PASSWORD")),
}


def notify(alerts: list[str], queue) -> dict[str, list[str]]:
    """Send alerts every way that is set up. Returns what failed, to retry next run."""
    if isinstance(queue, list):  # saved by version 1.2 or older
        queue = {"push": queue}
    failed = {}
    for name, (send, needs) in CHANNELS.items():
        missing = [n for n in needs if not _env(n)]
        pending = queue.get(name, []) + alerts
        if missing:
            if len(missing) < len(needs):
                print(f"({name} alerts are off: {', '.join(missing)} not set)")
            continue
        if not pending:
            continue
        try:
            send(pending)
        except (OSError, ValueError) as exc:
            print(f"ERROR: {name} failed, will retry next run: {exc}", file=sys.stderr)
            failed[name] = pending
    return failed


# --------------------------------------------------------------------------
# Web pages: index.html (cards) and list.html (one line per posting)
# --------------------------------------------------------------------------

SOON_DAYS = 14
BAR_DAYS = 90            # the days left bar starts filling this many days out
REMIND_FROM_HOUR = 8     # no reminders in the middle of the night
SHORT_COMPONENT = {"Air National Guard": "Guard", "Air Force Reserve": "Reserve"}


# Aircraft groups by designation, in button order. The first match wins.
AIRCRAFT_GROUPS = [
    ("heavy", "Heavies", r"[A-Z]*C-|[BEP]-"),           # airlift, tankers, bombers, command and control
    ("fighter", "Fighter / attack", r"(F|A|EA|OA)-"),
    ("helo", "Helicopters", r"[A-Z]*H-|[A-Z]*V-22"),
    ("drone", "Drones", r"[MR]Q-"),
    ("trainer", "Trainers", r"T-"),
    ("other", "Other", r""),
]


def _aircraft_group(aircraft: str) -> str:
    return next(key for key, _, pattern in AIRCRAFT_GROUPS if re.match(pattern, aircraft.strip().upper()))


def _local_tz() -> dt.tzinfo:
    try:
        return ZoneInfo(os.environ.get("SITE_TZ", "").strip() or "America/Denver")
    except (ZoneInfoNotFoundError, ValueError):
        return dt.timezone.utc


def _deadline(job: dict) -> dt.date | None:
    try:
        return dt.datetime.strptime(job.get("deadline", ""), "%b %d, %Y").date()
    except ValueError:
        return None


def _date(iso: str | None) -> dt.date | None:
    try:
        return dt.datetime.fromisoformat(iso).date()
    except (TypeError, ValueError):
        return None


def _nice_date(d: dt.date) -> str:
    return f"{d:%b} {d.day}, {d.year}"


def _view(job: dict, today: dt.date, baseline: dt.date) -> dict:
    """Everything the two pages show about one posting, already HTML-escaped."""
    e = html.escape
    d = _deadline(job)
    days = (d - today).days if d else None
    raw = (job.get("deadline") or "").strip()

    if days is None:
        until_filled = raw.lower() == "open until filled"
        left = "Open until filled" if until_filled else (raw or "Deadline not listed")
        by = "No set deadline" if until_filled else "Check the posting"
        num, unit, date = "Open", "", "Until filled" if until_filled else (raw or "Not listed")
        group = "Open until filled" if until_filled else "Other deadlines"
    elif days < 0:
        left, by, group = "Deadline passed", f"Was {_nice_date(d)}", "Deadline passed"
        num, unit, date = "Passed", "", _nice_date(d)
    else:
        left = "Closes today" if days == 0 else f"{days} day{'' if days == 1 else 's'} left"
        by, date = f"Apply by {_nice_date(d)}", _nice_date(d)
        num, unit = ("Today", "") if days == 0 else (str(days), "day" if days == 1 else "days")
        group = ("Closing within 2 weeks" if days <= SOON_DAYS
                 else "Next 90 days" if days <= 90 else "Later")

    first = _date(job.get("first_seen"))
    comp = job.get("component", "")
    fill = max(6, round(100 * (1 - days / BAR_DAYS))) if days is not None and 0 <= days <= BAR_DAYS else 0
    level = "close" if days is not None and days <= SOON_DAYS else "mid" if days is not None and days <= 45 else ""
    bar = (f'<div class="bar {level}" aria-hidden="true"><i style="width:{fill}%"></i></div>'
           if days is not None and days >= 0 else "")
    return {
        "id": e(job["id"]), "bar": bar, "type": _aircraft_group(job["aircraft"]),
        "aircraft": e(job["aircraft"]), "squadron": e(job["squadron"]), "location": e(job["location"]),
        "url": e(job["url"]), "squadron_url": e(job["squadron_url"]),
        "comp": e(SHORT_COMPONENT.get(comp, comp)), "component": e(comp),
        "left": e(left), "by": e(by), "num": e(num), "unit": unit, "date": e(date), "group": group,
        "dated": days is not None,
        "soon": days is not None and 0 <= days <= SOON_DAYS,
        "new": bool(first and first > baseline and (today - first).days <= 3),
    }


NEW_TAG = '<span class="tag new">NEW</span>'


def _card(v: dict) -> str:
    when = f"<b>{v['date']}</b> &middot; {v['left']}" if v["dated"] else f"<b>{v['left']}</b>"
    return f"""
    <article class="card job{' soon' if v['soon'] else ''}" data-id="{v['id']}" data-comp="{v['comp']}" data-type="{v['type']}">
      <div class="tags"><span class="tag">{v['component']}</span>{NEW_TAG if v['new'] else ''}</div>
      <h3><a href="{v['squadron_url']}" target="_blank" rel="noopener">{v['squadron']}</a></h3>
      <p class="meta">&#9992; {v['aircraft']} &nbsp;&middot;&nbsp; &#128205; {v['location']}</p>
      <p class="deadline">Deadline: <span class="dl">{when}</span></p>
      {v['bar']}
      <div class="foot"><a class="view" href="{v['url']}" target="_blank" rel="noopener" aria-label="View job: {v['aircraft']}, {v['squadron']}">View job &rarr;</a><span class="star-slot"></span></div>
    </article>"""


def _row(v: dict) -> str:
    return f"""
      <article class="row job{' soon' if v['soon'] else ''}" data-id="{v['id']}" data-comp="{v['comp']}" data-type="{v['type']}">
        <div class="days"><span class="num{'' if v['unit'] else ' word'}">{v['num']}</span> {v['unit']}{v['bar']}</div>
        <div class="aircraft">{v['aircraft']}</div>
        <div><h3><a href="{v['squadron_url']}" target="_blank" rel="noopener">{v['squadron']}</a></h3><p class="meta">{v['location']}</p></div>
        <div class="tags"><span class="tag">{v['comp']}</span>{NEW_TAG if v['new'] else ''}</div>
        <div>{v['date']}</div>
        <a class="view" href="{v['url']}" target="_blank" rel="noopener" aria-label="View job: {v['aircraft']}, {v['squadron']}">View job &rarr;</a>
        <span class="star-slot"></span>
      </article>"""


# Dark is the main look. Light is the same navy, orange and teal, darkened where text needs it.
LIGHT = ("color-scheme:light; --bg:#eef2f6; --panel:#ffffff; --line:#c3ced9; --ink:#14213a; --mute:#52606f; "
         "--accent:#e08a47; --link:#a84e10; --ok:#1f7f74; --warn:#bf3f17; --track:#dde5ec; --far:#5c7f9f; --tag:#e8edf2;")

STAR_PATH = "M12 3l2.7 5.6 6.1.8-4.5 4.3 1.1 6.1L12 16.9l-5.4 2.9 1.1-6.1L3.2 9.4l6.1-.8z"

CSS = """
  :root { color-scheme:dark; --bg:#0d1b2a; --panel:#1b263b; --line:#33415c; --ink:#e0e1dd; --mute:#9aa5b1; --accent:#f4a261; --link:#f4a261; --ok:#2a9d8f; --warn:#e76f51; --track:#0d1b2a; --far:#6f8fae; --tag:rgba(154,165,177,.15); }
  :root[data-theme="light"] { LIGHT }
  @media (prefers-color-scheme:light) { :root:not([data-theme="dark"]) { LIGHT } }
  * { box-sizing:border-box; }
  [hidden] { display:none !important; }
  body { margin:0; font-family:system-ui,-apple-system,"Segoe UI",sans-serif; background:var(--bg); color:var(--ink); line-height:1.5; }
  header, main, footer { max-width:1080px; margin:auto; padding:0 1.25rem; }
  header { padding-top:2.5rem; padding-bottom:1.25rem; }
  .theme { display:none; float:right; margin:.35rem 0 .5rem 1rem; }
  .js .theme { display:inline-flex; }
  header h1 { margin:0; font-size:2rem; }
  header p { margin:.35rem 0 0; color:var(--mute); }
  a:focus-visible, button:focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
  .stats { display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:1rem; margin-bottom:1.25rem; }
  .stat { background:var(--panel); border-radius:10px; padding:.9rem 1.2rem; }
  .stat b { display:block; font-size:1.8rem; color:var(--link); }
  .stat span { color:var(--mute); font-size:.9rem; }
  .toolbar, .group, .filters, .active { display:flex; flex-wrap:wrap; align-items:center; gap:.5rem; }
  .toolbar .btn { min-height:38px; }
  .toolbar .group { margin-right:auto; }
  .btn svg { width:16px; height:16px; fill:none; stroke:currentColor; stroke-width:2; stroke-linecap:round; stroke-linejoin:round; }
  .btn b:empty { display:none; }
  .panel { margin-top:.75rem; padding:1rem 1.15rem; background:var(--panel); border-radius:12px; }
  .panel .btn:not(.on) { background:var(--bg); }
  .filters + .filters { margin-top:.75rem; }
  .filters small { color:var(--mute); width:5rem; }
  .active { margin-top:.75rem; color:var(--mute); font-size:.88rem; }
  .chip svg { width:12px; height:12px; }
  .btn { display:inline-flex; align-items:center; gap:.4rem; background:var(--panel); color:var(--ink); border:1px solid var(--line); border-radius:999px; padding:.3rem .85rem; cursor:pointer; font:inherit; font-size:.85rem; text-decoration:none; }
  .btn.on { background:var(--accent); color:#1b263b; border-color:var(--accent); font-weight:600; }
  .tags { display:flex; gap:.35rem; flex-wrap:wrap; align-items:center; }
  .tag { font-size:.7rem; font-weight:700; padding:.12rem .5rem; border-radius:4px; background:var(--tag); color:var(--mute); }
  .tag.new { background:var(--ok); color:#fff; }
  .job h3 { margin:0; font-size:1.1rem; }
  .job h3 a { color:var(--ink); text-decoration:none; }
  .job h3 a:hover { color:var(--link); }
  .meta { margin:.15rem 0 0; color:var(--mute); font-size:.9rem; }
  .view { color:var(--link); text-decoration:none; font-weight:600; font-size:.9rem; white-space:nowrap; }
  .view:hover { text-decoration:underline; }
  h2 { font-size:1rem; color:var(--mute); text-transform:uppercase; letter-spacing:.08em; margin:2.25rem 0 1rem; }
  .empty { color:var(--mute); }

  .cards { display:grid; grid-template-columns:repeat(auto-fill,minmax(280px,1fr)); gap:1rem; margin-top:1rem; }
  .card { background:var(--panel); border-radius:12px; padding:1rem 1.15rem; border-top:3px solid var(--accent); display:flex; flex-direction:column; }
  .card[data-comp="Reserve"] { border-top-color:var(--ok); }
  .card h3 { margin-top:.55rem; }
  .card .deadline { margin:.55rem 0 0; font-size:.88rem; color:var(--mute); }
  .card .dl b { color:var(--ink); }
  .card.soon .dl b { color:var(--warn); }
  .card .bar { margin-top:.6rem; }
  .card .foot { display:flex; align-items:center; justify-content:space-between; gap:.5rem; margin-top:auto; padding-top:.7rem; }

  .bar { height:6px; border-radius:3px; background:var(--track); overflow:hidden; }
  .bar i { display:block; height:100%; border-radius:3px; background:var(--far); }
  .bar.mid i { background:var(--accent); }
  .bar.close i { background:var(--warn); }
  .star { display:grid; place-items:center; width:36px; height:36px; padding:0; border:1px solid var(--line); border-radius:8px; background:transparent; color:var(--mute); cursor:pointer; }
  .star:hover { color:var(--ink); border-color:var(--mute); }
  .star svg { width:18px; height:18px; fill:none; stroke:currentColor; stroke-width:2; stroke-linejoin:round; }
  .star.on { background:var(--accent); border-color:var(--accent); color:#0d1b2a; }
  .star.on svg { fill:currentColor; }
  .mine p { margin:0 0 .75rem; color:var(--mute); font-size:.88rem; }

  .list h2 { margin:1.5rem 0 .6rem; }
  .rows { display:flex; flex-direction:column; gap:2px; border-radius:12px; overflow:hidden; }
  .row { display:grid; grid-template-columns:90px 80px minmax(0,1fr) 115px 100px 80px 36px; align-items:center; column-gap:1rem; padding:.7rem 1.15rem; background:var(--panel); font-size:.9rem; }
  .row .days { color:var(--mute); }
  .row .bar { margin-top:.2rem; height:4px; }
  .row .num { font-size:1.4rem; font-weight:700; color:var(--ink); }
  .row .num.word { font-size:1.1rem; }
  .row.soon .num { color:var(--warn); }
  .row .aircraft { font-size:1.1rem; font-weight:700; }
  .row h3 { font-size:1rem; line-height:1.35; }
  .row .meta { margin:0; }

  ul.past { color:var(--mute); padding-left:1.1rem; font-size:.88rem; }
  ul.past li { margin-bottom:.25rem; }
  footer { text-align:center; color:var(--mute); font-size:.8rem; padding-top:2rem; padding-bottom:2rem; }
  footer a { color:var(--mute); }
  @media (max-width:560px) {
    header h1 { font-size:1.7rem; line-height:42px; }
    .theme { width:42px; height:42px; padding:0; justify-content:center; margin-top:.1rem; }
    .theme span, #starred span { display:none; }
    .filters small { width:100%; }
  }
  @media (max-width:820px) {
    .row { grid-template-columns:84px minmax(0,1fr) auto; column-gap:.75rem; row-gap:2px; padding:.8rem 1rem; }
    .row > :nth-child(4) { grid-area:1 / 3; }
    .row > :nth-child(3) { grid-area:2 / 2 / auto / span 2; }
    .row > :nth-child(5) { grid-area:3 / 2; }
    .row > .view { grid-area:3 / 3; }
    .row > .star-slot { grid-area:2 / 1 / auto / auto; align-self:start; margin-top:.35rem; }
    .star { width:42px; height:42px; }
  }
""".replace("LIGHT", LIGHT)

# Filters postings, and carries the choice over when switching between the two pages.
# Runs in <head> so a saved choice applies before anything is drawn.
THEME_JS = """
  document.documentElement.classList.add("js");
  try { const t = localStorage.getItem("upt-theme"); if (t === "light" || t === "dark") document.documentElement.dataset.theme = t; } catch { }
"""

# Stars live only in the visitor's browser: nothing is sent anywhere.
JS = """
  const $ = (q, el = document) => [...el.querySelectorAll(q)];
  const KEY = "upt-stars";
  const ICON = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="STAR_PATH"/></svg>';
  const CLOSE = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 5l14 14M19 5L5 19"/></svg>';
  const starredButton = document.querySelector("#starred"), filterButton = document.querySelector("#filter-button"), panel = document.querySelector("#filters");
  const clean = list => (Array.isArray(list) ? list : []).filter(id => typeof id === "string" && /^[0-9]+$/.test(id));
  let stars = new Set();
  const load = () => { try { stars = new Set(clean(JSON.parse(localStorage.getItem(KEY)))); } catch { } };
  const save = () => { try { localStorage.setItem(KEY, JSON.stringify([...stars])); } catch { } };
  const pick = { comp: "", type: "", show: "" };

  function press(b, on) { b.classList.toggle("on", on); b.setAttribute("aria-pressed", on); }
  function draw() {
    $(".job").forEach(j => {
      const on = stars.has(j.dataset.id);
      j.hidden = (!!pick.comp && j.dataset.comp !== pick.comp) || (!!pick.type && j.dataset.type !== pick.type) || (pick.show === "starred" && !on);
      press(j.querySelector(".star"), on);
    });
    $(".list section").forEach(s => s.hidden = !s.querySelector(".job:not([hidden])"));
    const none = document.querySelector("#none");
    none.hidden = !$(".job").length || !!document.querySelector(".job:not([hidden])");
    none.textContent = pick.show && !stars.size ? "No starred postings yet. Tap the star on a posting to add it here." : "No postings match these filters.";
    $("[data-comp-pick]").forEach(b => press(b, b.dataset.compPick === pick.comp));
    $("[data-type-pick]").forEach(b => press(b, b.dataset.typePick === pick.type));
    press(starredButton, pick.show === "starred");
    drawActive();
    const n = $(".job").filter(j => stars.has(j.dataset.id)).length;
    document.querySelector("#n-starred").textContent = n;
    starredButton.setAttribute("aria-label", "Starred, " + n);
    $("[data-gone]").forEach(li => li.querySelector("b").textContent = stars.has(li.dataset.gone) ? "Starred: " : "");
    const hash = new URLSearchParams(Object.entries(pick).filter(([, v]) => v)).toString();
    $("[data-page]").forEach(a => a.href = a.dataset.page + (hash && "#" + hash));
    history.replaceState(null, "", hash ? "#" + hash : location.pathname + location.search);
  }

  // How many postings are showing, plus a button to remove each filter that is on.
  function drawActive() {
    const all = $(".job"), on = [["comp", "compPick"], ["type", "typePick"]].filter(([k]) => pick[k]);
    document.querySelector("#n-filters").textContent = on.length || "";
    filterButton.classList.toggle("on", !!on.length);
    document.querySelector("#active").hidden = !on.length && !pick.show;
    document.querySelector("#shown").textContent = "Showing " + all.filter(j => !j.hidden).length + " of " + all.length;
    document.querySelector("#chips").replaceChildren(...on.map(([k, attr]) => {
      const name = $("#filters button").find(b => b.dataset[attr] === pick[k]).textContent, b = document.createElement("button");
      b.type = "button"; b.className = "btn chip"; b.innerHTML = "<span></span>" + CLOSE;
      b.firstChild.textContent = name; b.setAttribute("aria-label", "Remove filter: " + name);
      b.onclick = () => { pick[k] = ""; draw(); filterButton.focus(); };
      return b;
    }));
  }
  function openPanel(open) { panel.hidden = !open; filterButton.setAttribute("aria-expanded", open); }

  // Starred postings go first. Only on load, so nothing jumps as you tap.
  function arrange() {
    const starred = $(".job").filter(j => stars.has(j.dataset.id));
    const cards = document.querySelector(".cards"), list = document.querySelector(".list");
    if (cards) cards.prepend(...starred);
    if (list && starred.length) {
      const top = document.createElement("section");
      top.innerHTML = '<h2>Starred</h2><div class="rows"></div>';
      top.lastChild.append(...starred);
      list.prepend(top);
    }
  }

  $(".job").forEach(j => {
    const b = document.createElement("button");
    b.type = "button"; b.className = "star"; b.title = "Star"; b.innerHTML = ICON;
    b.setAttribute("aria-label", "Star: " + j.querySelector("h3").textContent);
    b.onclick = () => {
      load();
      if (!stars.delete(j.dataset.id)) stars.add(j.dataset.id);
      save(); draw();
    };
    j.querySelector(".star-slot").append(b);
  });
  $("[data-comp-pick]").forEach(b => b.onclick = () => { pick.comp = b.dataset.compPick; draw(); });
  $("[data-type-pick]").forEach(b => b.onclick = () => { pick.type = b.dataset.typePick; draw(); });
  starredButton.onclick = () => { pick.show = pick.show ? "" : "starred"; draw(); };
  starredButton.title = "Starred";
  filterButton.onclick = () => openPanel(panel.hidden);
  addEventListener("keydown", e => { if (e.key === "Escape" && !panel.hidden) { openPanel(false); filterButton.focus(); } });
  $("[data-needs-js]").forEach(el => el.hidden = false);

  document.querySelector("#export").onclick = () => {
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([JSON.stringify([...stars])], { type: "application/json" }));
    a.download = "upt-stars.json"; a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  };
  const file = document.querySelector("#file"), note = document.querySelector("#note");
  document.querySelector("#import").onclick = () => file.click();
  file.onchange = async () => {
    try {
      const got = clean(JSON.parse(await file.files[0].text()));
      load(); got.forEach(id => stars.add(id)); save(); draw();
      note.textContent = got.length ? "Loaded " + got.length + (got.length === 1 ? " star." : " stars.") : "No stars in that file.";
    } catch { note.textContent = "That file isn't a saved star list."; }
    file.value = "";
  };
  addEventListener("storage", e => { if (e.key === KEY) { load(); draw(); } });

  // Light or dark: follows the device until you use the switch, and again once both agree.
  const root = document.documentElement, device = matchMedia("(prefers-color-scheme: light)");
  const themeButton = document.querySelector("#theme");
  const isLight = () => root.dataset.theme ? root.dataset.theme === "light" : device.matches;
  function drawTheme() {
    const light = isLight();
    const label = light ? "Dark mode" : "Light mode";
    themeButton.lastChild.textContent = themeButton.title = label;
    themeButton.setAttribute("aria-label", label);
    themeButton.querySelector("path").setAttribute("d", light
      ? "M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5z"
      : "M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8M12 2v2M12 20v2M2 12h2M20 12h2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4");
    document.querySelector("meta[name=theme-color]").content = getComputedStyle(root).getPropertyValue("--bg").trim();
  }
  themeButton.onclick = () => {
    const want = isLight() ? "dark" : "light";
    if (want === (device.matches ? "light" : "dark")) delete root.dataset.theme; else root.dataset.theme = want;
    try { if (root.dataset.theme) localStorage.setItem("upt-theme", want); else localStorage.removeItem("upt-theme"); } catch { }
    drawTheme();
  };
  device.addEventListener("change", drawTheme);
  drawTheme();

  const start = new URLSearchParams(location.hash.slice(1));
  for (const [k, attr] of [["comp", "compPick"], ["type", "typePick"]]) {
    const v = start.get(k) || "";
    if ($("button").some(b => b.dataset[attr] === v)) pick[k] = v;
  }
  if (start.get("show") === "starred") pick.show = "starred";
  load(); arrange(); draw();
""".replace("STAR_PATH", STAR_PATH)


def _page(view: str, content: str, views: list[dict], closed_html: str, now: dt.datetime, n_squadrons: int) -> str:
    counts = {short: sum(v["comp"] == short for v in views) for short in SHORT_COMPONENT.values()}
    names = {"": "All", **{short: full for full, short in SHORT_COMPONENT.items()}}
    filters = "".join(
        f'<button type="button" class="btn{"" if key else " on"}" data-comp-pick="{key}" '
        f'aria-pressed="{"false" if key else "true"}">{name}</button>' for key, name in names.items())
    switch = "".join(
        f'<a class="btn{" on" if name == view else ""}" href="{href}" data-page="{href}"'
        f'{" aria-current=" + chr(34) + "page" + chr(34) if name == view else ""}>{name}</a>'
        for name, href in (("Cards", "./"), ("List", "list.html")))
    # Only groups with an open posting get a button.
    present = {v["type"] for v in views}
    types = "".join(
        f'<button type="button" class="btn{"" if key else " on"}" data-type-pick="{key}">{name}</button>'
        for key, name in [("", "All"), *((k, n) for k, n, _ in AIRCRAFT_GROUPS if k in present)])
    n_hiring = len({v["squadron_url"] for v in views})
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>UPT Job Tracker{' - List' if view == 'List' else ''}</title>
<meta name="theme-color" content="#0d1b2a">
<meta name="apple-mobile-web-app-title" content="UPT Tracker">
<link rel="icon" href="icon.svg" type="image/svg+xml">
<link rel="apple-touch-icon" href="icon-180.png">
<link rel="manifest" href="manifest.json">
<style>{CSS}</style>
<script>{THEME_JS}</script>
</head>
<body>
<header>
  <button type="button" class="btn theme" id="theme"><svg viewBox="0 0 24 24" aria-hidden="true"><path d=""/></svg><span></span></button>
  <h1>&#9992; UPT Job Tracker</h1>
  <p>Open Undergraduate Pilot Training postings from Guard and Reserve squadrons on MilRecruiter.</p>
</header>
<main>
  <div class="stats">
    <div class="stat"><b>{len(views)}</b><span>UPT postings ({n_hiring} squadrons)</span></div>
    <div class="stat"><b>{counts["Guard"]}</b><span>Air National Guard</span></div>
    <div class="stat"><b>{counts["Reserve"]}</b><span>Air Force Reserve</span></div>
    <div class="stat"><b>{now:%b} {now.day}</b><span>last checked {now.hour % 12 or 12}:{now:%M %p %Z}</span></div>
  </div>
  <div class="toolbar">
    <nav class="group" aria-label="View">{switch}</nav>
    <button type="button" class="btn" id="filter-button" aria-expanded="false" aria-controls="filters" data-needs-js hidden><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M7 12h10M10 17h4"/></svg>Filters<b id="n-filters"></b></button>
    <button type="button" class="btn" id="starred" aria-pressed="false" data-needs-js hidden><svg viewBox="0 0 24 24" aria-hidden="true"><path d="{STAR_PATH}"/></svg><span>Starred</span><b id="n-starred"></b></button>
  </div>
  <div class="panel" id="filters" hidden>
    <div class="filters" role="group" aria-label="Filter by component"><small>Component</small>{filters}</div>
    <div class="filters" role="group" aria-label="Filter by aircraft"><small>Aircraft</small>{types}</div>
  </div>
  <div class="active" id="active" hidden><span id="shown" role="status"></span><span class="group" id="chips"></span></div>
  <p class="empty" id="none" hidden>No postings match these filters.</p>
  {content or '<p class="empty">No open postings right now.</p>'}
  <h2>Recently removed UPT postings</h2>
  <ul class="past">{closed_html}</ul>
  <section class="mine" data-needs-js hidden>
    <h2>Your stars</h2>
    <p>Stars are saved only in this browser, and nobody else can see them. Save a copy to back them up or move them to another device.</p>
    <button type="button" class="btn" id="export">Save a copy</button>
    <button type="button" class="btn" id="import">Load a copy</button>
    <input type="file" id="file" accept=".json,application/json" aria-label="Saved stars" hidden>
    <p id="note" role="status" style="margin-top:.75rem"></p>
  </section>
</main>
<footer>Data from the public <a href="{SQUADRONS_URL}">MilRecruiter squadron pages</a> &middot; {n_squadrons} squadrons tracked &middot; v{VERSION}</footer>
<script>{JS}</script>
</body>
</html>
"""


def build_site(state: dict) -> None:
    SITE_DIR.mkdir(parents=True, exist_ok=True)
    e = html.escape
    now = dt.datetime.fromisoformat(state["last_checked"]).astimezone(_local_tz())
    today = now.date()
    jobs = list(state["jobs"].values())
    baseline = min((d for j in jobs if (d := _date(j.get("first_seen")))), default=today)

    def order(job: dict):
        d = _deadline(job)
        return (d is None, bool(d and d < today), d or dt.date.max, job["squadron"])

    active = sorted([j for j in jobs if j.get("active")], key=order)
    closed = sorted([j for j in jobs if not j.get("active")],
                    key=lambda j: j.get("closed_on", ""), reverse=True)[:25]
    closed_html = "".join(
        f"<li data-gone=\"{e(j['id'])}\"><b></b>{e(j['squadron'])} ({e(j['aircraft'])}, {e(j['location'])}), deadline "
        f"{e(_nice_date(_deadline(j)) if _deadline(j) else j.get('deadline') or 'not listed')}"
        + (f", removed {c:%b} {c.day}" if (c := _date(j.get("closed_on"))) else "") + "</li>"
        for j in closed) or "<li>None yet.</li>"

    views = [_view(j, today, baseline) for j in active]
    groups: dict[str, list[dict]] = {}
    for v in views:
        groups.setdefault(v["group"], []).append(v)

    cards = f'<div class="cards">{"".join(map(_card, views))}\n  </div>' if views else ""
    rows = "".join(
        f'\n    <section><h2>{name}</h2><div class="rows">'
        f'{"".join(map(_row, vs))}\n    </div></section>' for name, vs in groups.items())
    rows = f'<div class="list">{rows}\n  </div>' if views else ""

    common = (views, closed_html, now, len(state["squadrons"]))
    (SITE_DIR / "index.html").write_text(_page("Cards", cards, *common), encoding="utf-8")
    (SITE_DIR / "list.html").write_text(_page("List", rows, *common), encoding="utf-8")
    (SITE_DIR / "jobs.json").write_text(json.dumps(
        {"last_checked": state["last_checked"], "open": active, "recently_removed": closed}, indent=2))
    (SITE_DIR / "manifest.json").write_text(json.dumps({
        "name": "UPT Job Tracker", "short_name": "UPT Tracker", "start_url": "./", "display": "standalone",
        "background_color": "#0d1b2a", "theme_color": "#0d1b2a",
        "icons": [{"src": f"icon-{n}.png", "sizes": f"{n}x{n}", "type": "image/png", "purpose": purpose}
                  for n in (192, 512) for purpose in ("any", "maskable")]}, indent=2))
    for icon in ASSETS_DIR.glob("icon*"):
        shutil.copyfile(icon, SITE_DIR / icon.name)
    domain = os.environ.get("SITE_DOMAIN", "").strip()
    if domain:
        (SITE_DIR / "CNAME").write_text(domain + "\n")


# --------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--squadrons-html", help="saved squadrons directory page (offline test)")
    ap.add_argument("--pages-dir", help="folder of saved squadron pages named <slug>.html (offline test)")
    ap.add_argument("--no-notify", action="store_true")
    ap.add_argument("--test-alert", action="store_true", help="send a test push and email, then stop")
    args = ap.parse_args()

    if args.test_alert:
        for name, (_, needs) in CHANNELS.items():
            if not all(map(_env, needs)):
                print(f"{name}: not set up")
        return 1 if notify(["TEST: UPT tracker alerts are working."], {}) else 0

    delay = float(os.environ.get("DELAY", "1.5"))
    offline = bool(args.squadrons_html)

    squadrons = parse_squadrons(Path(args.squadrons_html).read_text() if offline else fetch(SQUADRONS_URL))
    if not squadrons:
        print("ERROR: no squadrons found - the site layout may have changed.", file=sys.stderr)
        return 1

    hiring = [s for s in squadrons if s["UPT"]]
    jobs_by_slug, failed = {}, set()
    for i, sq in enumerate(hiring):
        try:
            if offline:
                p = Path(args.pages_dir or ".") / f"{sq['slug']}.html"
                page = p.read_text() if p.exists() else ""
            else:
                if i:
                    time.sleep(delay)
                page = fetch(sq["url"])
            jobs_by_slug[sq["slug"]] = parse_squadron_jobs(page)
        except Exception as exc:  # noqa: BLE001 - one bad page shouldn't sink the run
            failed.add(sq["slug"])
            print(f"(could not read {sq['url']}: {exc})")

    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
    state = load_state()
    first_run = state["last_checked"] is None
    alerts = update_state(state, squadrons, jobs_by_slug, failed, now)
    if not first_run:
        alerts += deadline_reminders(state, now)
    save_state(state)
    build_site(state)

    active = [j for j in state["jobs"].values() if j.get("active")]
    print(f"{len(squadrons)} squadrons, {len(hiring)} accepting UPT; {len(active)} open UPT postings")
    if first_run:
        print("First run: saved current postings as the baseline (no alerts sent).")
    for a in alerts:
        print(" -", a)
    if not args.no_notify:
        state["unsent"] = notify(alerts, state.get("unsent", {}))
        save_state(state)
        return 1 if state["unsent"] else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
