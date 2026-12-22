#!/usr/bin/env python3
"""
UPT Job Watcher for MilRecruiter

MilRecruiter has no public API, so this reads its public pages (robots.txt
allows these):
  1. https://app.milrecruiter.com/squadrons  - every squadron and whether it is
     "Currently Accepting Applications" for UPT
  2. /squadrons/<name> for each squadron accepting UPT - its open jobs with
     aircraft, application deadline and job link

Sends a phone alert for each new UPT posting and rebuilds two web pages of all
open UPT postings: index.html (cards) and list.html (one line per posting). Rated postings are ignored.

Standard library only - no pip installs needed.

Usage:
  python upt_watch.py                 # fetch live, alert, build page
  python upt_watch.py --no-notify     # skip push notifications
  python upt_watch.py --squadrons-html F --pages-dir D   # offline test
                                      # (D holds <squadron-slug>.html files)

Environment variables (all optional):
  NTFY_TOPIC    ntfy.sh topic for phone push alerts (e.g. kendrick-upt-7q2m9x)
  NTFY_SERVER   defaults to https://ntfy.sh
  SITE_URL      link opened when you tap an alert
  SITE_DOMAIN   custom domain for GitHub Pages, e.g. jobs.peanutsandalmonds.com
  SITE_TZ       time zone for dates on the pages (default America/Denver)
  DELAY         seconds between squadron page requests (default 1.5)
"""

import argparse
import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

BASE_URL = "https://app.milrecruiter.com"
SQUADRONS_URL = BASE_URL + "/squadrons"
ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "data" / "state.json"
SITE_DIR = ROOT / "site"
USER_AGENT = "Mozilla/5.0 (personal UPT job watcher; checks every few hours)"
JOB_TYPE = "UPT"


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


def update_state(state, squadrons, jobs_by_slug, failed_slugs, now) -> list[str]:
    alerts = []
    first_run = state["last_checked"] is None
    seen_ids = set()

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
                    alerts.append(
                        f"NEW {job['type']}: {job['aircraft']} - {sq['name']} ({sq['component']}), "
                        f"{sq['location']}. Deadline {job['deadline'] or 'not listed'}. {job['url']}"
                    )
            else:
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

def notify(alerts: list[str]) -> None:
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not alerts:
        return
    if not topic:
        print("(NTFY_TOPIC not set - alerts printed only)")
        return
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    req = urllib.request.Request(
        f"{server}/{topic}", data="\n\n".join(alerts).encode("utf-8"), method="POST",
        headers={
            "Title": f"MilRecruiter: {len(alerts)} UPT update(s)",
            "Tags": "airplane",
            "Click": os.environ.get("SITE_URL", SQUADRONS_URL),
            "User-Agent": USER_AGENT,
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        print(f"Push sent ({resp.status})")


# --------------------------------------------------------------------------
# Web pages: index.html (cards) and list.html (one line per posting)
# --------------------------------------------------------------------------

SOON_DAYS = 14
SHORT_COMPONENT = {"Air National Guard": "Guard", "Air Force Reserve": "Reserve"}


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
    return {
        "aircraft": e(job["aircraft"]), "squadron": e(job["squadron"]), "location": e(job["location"]),
        "url": e(job["url"]), "squadron_url": e(job["squadron_url"]),
        "comp": e(SHORT_COMPONENT.get(comp, comp)),
        "left": e(left), "by": e(by), "num": e(num), "unit": unit, "date": e(date), "group": group,
        "soon": days is not None and 0 <= days <= SOON_DAYS,
        "new": bool(first and first > baseline and (today - first).days <= 3),
    }


NEW_TAG = '<span class="tag new">New</span>'


def _card(v: dict) -> str:
    return f"""
    <article class="card job{' soon' if v['soon'] else ''}" data-comp="{v['comp']}">
      <div class="body">
        <div class="top">
          <span class="aircraft">{v['aircraft']}</span>
          <span class="tags">{NEW_TAG if v['new'] else ''}<span class="tag {v['comp'].lower()}">{v['comp']}</span></span>
        </div>
        <h2><a href="{v['squadron_url']}" target="_blank" rel="noopener">{v['squadron']}</a></h2>
        <p class="loc">{v['location']}</p>
      </div>
      <div class="foot">
        <div><span class="left">{v['left']}</span><span class="by">{v['by']}</span></div>
        <a class="view" href="{v['url']}" target="_blank" rel="noopener" aria-label="View job: {v['aircraft']}, {v['squadron']}">View job</a>
      </div>
    </article>"""


def _row(v: dict) -> str:
    return f"""
      <article class="row job{' soon' if v['soon'] else ''}" data-comp="{v['comp']}">
        <div class="days"><span class="num{'' if v['unit'] else ' word'}">{v['num']}</span> {v['unit']}</div>
        <div class="aircraft">{v['aircraft']}</div>
        <div><h3><a href="{v['squadron_url']}" target="_blank" rel="noopener">{v['squadron']}</a></h3><p class="loc">{v['location']}</p></div>
        <div class="tags">{v['comp']}{NEW_TAG if v['new'] else ''}</div>
        <div>{v['date']}</div>
        <a class="view" href="{v['url']}" target="_blank" rel="noopener" aria-label="View job: {v['aircraft']}, {v['squadron']}">View job</a>
      </article>"""


CSS = """
  * { box-sizing:border-box; }
  [hidden] { display:none !important; }
  body { margin:0; padding:48px 24px 64px; background:#0d1b2a; color:#fff; font-family:"Helvetica Neue",Helvetica,Arial,sans-serif; line-height:1.35; }
  .wrap { max-width:1120px; margin:0 auto; display:flex; flex-direction:column; gap:32px; }
  h1,h2,h3,p { margin:0; }
  a { color:#fff; } a:hover { color:#f4a261; }
  a:focus-visible, button:focus-visible { outline:3px solid #f4a261; outline-offset:3px; }
  header { display:flex; flex-wrap:wrap; align-items:flex-end; justify-content:space-between; gap:24px; }
  h1 { font-size:40px; line-height:1.1; letter-spacing:-.02em; }
  .sub { margin-top:8px; font-size:17px; color:#c3ccd6; }
  .controls { display:flex; flex-wrap:wrap; gap:12px 24px; }
  .group { display:flex; flex-wrap:wrap; gap:8px; }
  .btn { display:inline-flex; align-items:center; min-height:44px; padding:0 18px; border:1px solid #6b7d93; border-radius:6px; background:transparent; color:#fff; font-family:inherit; font-size:16px; font-weight:700; text-decoration:none; cursor:pointer; }
  .btn:hover { color:#fff; border-color:#fff; }
  .btn.on, .btn.on:hover { background:#fff; border-color:#fff; color:#0d1b2a; }
  .tags { display:flex; align-items:center; gap:6px; }
  .tag { padding:4px 9px; border:1px solid #dfe5ec; border-radius:4px; font-size:14px; line-height:1; font-weight:700; }
  .tag.guard { background:#dfe5ec; color:#0d1b2a; }
  .tag.new { background:#7fd8c9; border-color:#7fd8c9; color:#0d1b2a; }
  .job h2 a, .job h3 a { color:inherit; text-decoration:none; }
  .job h2 a:hover, .job h3 a:hover { text-decoration:underline; text-underline-offset:3px; }
  .loc { font-size:16px; color:#c3ccd6; }
  .view { display:inline-flex; align-items:center; min-height:44px; font-size:16px; font-weight:700; color:inherit; text-underline-offset:4px; white-space:nowrap; }
  .soon .view:hover { color:inherit; }
  .empty { font-size:17px; color:#c3ccd6; }

  .cards { display:grid; grid-template-columns:repeat(auto-fill,minmax(min(100%,320px),1fr)); gap:20px; }
  .card { display:flex; flex-direction:column; background:#1b2a41; border-radius:10px; overflow:hidden; }
  .card .body { flex:1; padding:22px 22px 20px; }
  .card .top { display:flex; align-items:center; justify-content:space-between; gap:12px; margin-bottom:14px; }
  .card .aircraft { font-size:36px; line-height:1; font-weight:700; letter-spacing:-.02em; }
  .card h2 { font-size:19px; line-height:1.25; margin-bottom:4px; }
  .card .foot { display:flex; align-items:center; justify-content:space-between; gap:12px; padding:14px 22px; background:#263850; }
  .card .left { display:block; font-size:20px; line-height:1.2; font-weight:700; }
  .card .by { display:block; margin-top:2px; font-size:15px; color:#c3ccd6; }
  .card.soon .foot { background:#f4a261; color:#0d1b2a; }
  .card.soon .by { color:#0d1b2a; }

  .list { display:flex; flex-direction:column; gap:32px; }
  .list h2 { font-size:20px; margin-bottom:10px; }
  .list .urgent h2 { color:#f4a261; }
  .rows { display:flex; flex-direction:column; gap:2px; border-radius:10px; overflow:hidden; }
  .row { display:grid; grid-template-columns:120px 110px minmax(0,1fr) 150px 130px 80px; align-items:center; column-gap:20px; min-height:72px; padding:10px 22px; background:#1b2a41; font-size:16px; }
  .row .num { font-size:28px; line-height:1.1; font-weight:700; }
  .row .num.word { font-size:20px; }
  .row .aircraft { font-size:22px; line-height:1.2; font-weight:700; }
  .row h3 { font-size:18px; line-height:1.3; }
  .row.soon { background:#f4a261; color:#0d1b2a; }
  .row.soon .loc { color:#0d1b2a; }

  .past { border-top:1px solid #33415c; padding-top:24px; }
  .past h2 { font-size:20px; margin-bottom:10px; }
  .past ul { margin:0; padding-left:20px; font-size:16px; color:#c3ccd6; }
  .past li { margin-bottom:6px; }
  footer { font-size:15px; color:#c3ccd6; }
  footer a { color:inherit; }
  @media (max-width:820px) {
    body { padding:32px 16px 48px; }
    h1 { font-size:34px; }
    .btn { padding:0 14px; }
    .row { grid-template-columns:84px minmax(0,1fr) auto; column-gap:12px; row-gap:2px; padding:14px 16px 6px; }
    .row > :nth-child(4) { grid-area:1 / 3; }
    .row > :nth-child(3) { grid-area:2 / 2 / auto / span 2; }
    .row > :nth-child(5) { grid-area:3 / 2; }
    .row > .view { grid-area:3 / 3; }
  }
"""

# Filters postings, and carries the choice over when switching between the two pages.
JS = """
  const buttons = [...document.querySelectorAll("[data-filter]")];
  function show(pick) {
    if (!buttons.some(b => b.dataset.filter === pick)) pick = "";
    buttons.forEach(b => {
      const on = b.dataset.filter === pick;
      b.classList.toggle("on", on);
      b.setAttribute("aria-pressed", on);
    });
    document.querySelectorAll(".job").forEach(j => j.hidden = !!pick && j.dataset.comp !== pick);
    document.querySelectorAll(".list section").forEach(s => s.hidden = !s.querySelector(".job:not([hidden])"));
    document.querySelectorAll("[data-page]").forEach(a => a.href = a.dataset.page + (pick ? "#" + pick : ""));
    history.replaceState(null, "", pick ? "#" + pick : location.pathname + location.search);
  }
  buttons.forEach(b => b.onclick = () => show(b.dataset.filter));
  show(decodeURIComponent(location.hash.slice(1)));
"""


def _page(view: str, content: str, views: list[dict], closed_html: str, checked: str, n_squadrons: int) -> str:
    counts = {"": len(views)}
    for short in SHORT_COMPONENT.values():
        counts[short] = sum(v["comp"] == short for v in views)
    filters = "".join(
        f'<button type="button" class="btn{"" if key else " on"}" data-filter="{key}" '
        f'aria-pressed="{"false" if key else "true"}">{key or "All"} {n}</button>' for key, n in counts.items())
    switch = "".join(
        f'<a class="btn{" on" if name == view else ""}" href="{href}" data-page="{href}"'
        f'{" aria-current=" + chr(34) + "page" + chr(34) if name == view else ""}>{name}</a>'
        for name, href in (("Cards", "./"), ("List", "list.html")))
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>UPT Job Tracker{' - List' if view == 'List' else ''}</title>
<style>{CSS}</style>
</head>
<body>
<div class="wrap">
<header>
  <div>
    <h1>UPT Job Tracker</h1>
    <p class="sub">Soonest deadline first. Last checked {checked}.</p>
  </div>
  <div class="controls">
    <nav class="group" aria-label="View">{switch}</nav>
    <div class="group" role="group" aria-label="Filter by component">{filters}</div>
  </div>
</header>
<main>{content or '<p class="empty">No open postings right now.</p>'}</main>
<section class="past">
  <h2>Recently removed</h2>
  <ul>{closed_html}</ul>
</section>
<footer>Data from the public <a href="{SQUADRONS_URL}">MilRecruiter squadron pages</a>. {n_squadrons} squadrons tracked.</footer>
</div>
<script>{JS}</script>
</body>
</html>
"""


def build_site(state: dict) -> None:
    SITE_DIR.mkdir(parents=True, exist_ok=True)
    e = html.escape
    now = dt.datetime.fromisoformat(state["last_checked"]).astimezone(_local_tz())
    today = now.date()
    checked = f"{now:%b} {now.day}, {now.hour % 12 or 12}:{now:%M %p %Z}"
    jobs = list(state["jobs"].values())
    baseline = min((d for j in jobs if (d := _date(j.get("first_seen")))), default=today)

    def order(job: dict):
        d = _deadline(job)
        return (d is None, bool(d and d < today), d or dt.date.max, job["squadron"])

    active = sorted([j for j in jobs if j.get("active")], key=order)
    closed = sorted([j for j in jobs if not j.get("active")],
                    key=lambda j: j.get("closed_on", ""), reverse=True)[:25]
    closed_html = "".join(
        f"<li>{e(j['squadron'])} ({e(j['aircraft'])}, {e(j['location'])}), deadline "
        f"{e(_nice_date(_deadline(j)) if _deadline(j) else j.get('deadline') or 'not listed')}"
        + (f", removed {c:%b} {c.day}" if (c := _date(j.get("closed_on"))) else "") + "</li>"
        for j in closed) or "<li>None yet.</li>"

    views = [_view(j, today, baseline) for j in active]
    groups: dict[str, list[dict]] = {}
    for v in views:
        groups.setdefault(v["group"], []).append(v)

    cards = f'<div class="cards">{"".join(map(_card, views))}\n  </div>' if views else ""
    rows = "".join(
        f'\n    <section{" class=urgent" if vs[0]["soon"] else ""}><h2>{name}</h2><div class="rows">'
        f'{"".join(map(_row, vs))}\n    </div></section>' for name, vs in groups.items())
    rows = f'<div class="list">{rows}\n  </div>' if views else ""

    common = (views, closed_html, checked, len(state["squadrons"]))
    (SITE_DIR / "index.html").write_text(_page("Cards", cards, *common), encoding="utf-8")
    (SITE_DIR / "list.html").write_text(_page("List", rows, *common), encoding="utf-8")
    (SITE_DIR / "jobs.json").write_text(json.dumps(
        {"last_checked": state["last_checked"], "open": active, "recently_removed": closed}, indent=2))
    domain = os.environ.get("SITE_DOMAIN", "").strip()
    if domain:
        (SITE_DIR / "CNAME").write_text(domain + "\n")


# --------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--squadrons-html", help="saved squadrons directory page (offline test)")
    ap.add_argument("--pages-dir", help="folder of saved squadron pages named <slug>.html (offline test)")
    ap.add_argument("--no-notify", action="store_true")
    args = ap.parse_args()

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
    save_state(state)
    build_site(state)

    active = [j for j in state["jobs"].values() if j.get("active")]
    print(f"{len(squadrons)} squadrons, {len(hiring)} accepting UPT; {len(active)} open UPT postings")
    if first_run:
        print("First run: saved current postings as the baseline (no alerts sent).")
    for a in alerts:
        print(" -", a)
    if not args.no_notify:
        notify(alerts)
    return 0


if __name__ == "__main__":
    sys.exit(main())
