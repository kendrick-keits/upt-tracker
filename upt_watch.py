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
    <article class="card job{' soon' if v['soon'] else ''}" data-comp="{v['comp']}">
      <div class="tags"><span class="tag">{v['component']}</span>{NEW_TAG if v['new'] else ''}</div>
      <h3><a href="{v['squadron_url']}" target="_blank" rel="noopener">{v['squadron']}</a></h3>
      <p class="meta">&#9992; {v['aircraft']} &nbsp;&middot;&nbsp; &#128205; {v['location']}</p>
      <p class="deadline">Application deadline: <span class="dl">{when}</span></p>
      <a class="view" href="{v['url']}" target="_blank" rel="noopener" aria-label="View job: {v['aircraft']}, {v['squadron']}">View job &rarr;</a>
    </article>"""


def _row(v: dict) -> str:
    return f"""
      <article class="row job{' soon' if v['soon'] else ''}" data-comp="{v['comp']}">
        <div class="days"><span class="num{'' if v['unit'] else ' word'}">{v['num']}</span> {v['unit']}</div>
        <div class="aircraft">{v['aircraft']}</div>
        <div><h3><a href="{v['squadron_url']}" target="_blank" rel="noopener">{v['squadron']}</a></h3><p class="meta">{v['location']}</p></div>
        <div class="tags"><span class="tag">{v['comp']}</span>{NEW_TAG if v['new'] else ''}</div>
        <div>{v['date']}</div>
        <a class="view" href="{v['url']}" target="_blank" rel="noopener" aria-label="View job: {v['aircraft']}, {v['squadron']}">View job &rarr;</a>
      </article>"""


CSS = """
  :root { --bg:#0d1b2a; --panel:#1b263b; --line:#33415c; --ink:#e0e1dd; --mute:#9aa5b1; --accent:#f4a261; --ok:#2a9d8f; --warn:#e76f51; }
  * { box-sizing:border-box; }
  [hidden] { display:none !important; }
  body { margin:0; font-family:system-ui,-apple-system,"Segoe UI",sans-serif; background:var(--bg); color:var(--ink); line-height:1.5; }
  header, main, footer { max-width:960px; margin:auto; padding:0 1.25rem; }
  header { padding-top:2.5rem; padding-bottom:1.25rem; }
  header h1 { margin:0; font-size:2rem; }
  header p { margin:.35rem 0 0; color:var(--mute); }
  a:focus-visible, button:focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
  .stats { display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:1rem; margin-bottom:1.25rem; }
  .stat { background:var(--panel); border-radius:10px; padding:.9rem 1.2rem; }
  .stat b { display:block; font-size:1.8rem; color:var(--accent); }
  .stat span { color:var(--mute); font-size:.9rem; }
  .filters { display:flex; gap:.5rem; margin-bottom:.6rem; flex-wrap:wrap; align-items:center; }
  .filters small { color:var(--mute); width:4.5rem; }
  .btn { background:var(--panel); color:var(--ink); border:1px solid var(--line); border-radius:999px; padding:.3rem .85rem; cursor:pointer; font:inherit; font-size:.85rem; text-decoration:none; }
  .btn.on { background:var(--accent); color:#1b263b; border-color:var(--accent); font-weight:600; }
  .tags { display:flex; gap:.35rem; flex-wrap:wrap; align-items:center; }
  .tag { font-size:.7rem; font-weight:700; padding:.12rem .5rem; border-radius:4px; background:rgba(154,165,177,.15); color:var(--mute); }
  .tag.new { background:var(--ok); color:#fff; }
  .job h3 { margin:0; font-size:1.1rem; }
  .job h3 a { color:var(--ink); text-decoration:none; }
  .job h3 a:hover { color:var(--accent); }
  .meta { margin:.15rem 0 0; color:var(--mute); font-size:.9rem; }
  .view { color:var(--accent); text-decoration:none; font-weight:600; font-size:.9rem; white-space:nowrap; }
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
  .card .view { margin-top:auto; padding-top:.6rem; }

  .list h2 { margin:1.5rem 0 .6rem; }
  .rows { display:flex; flex-direction:column; gap:2px; border-radius:12px; overflow:hidden; }
  .row { display:grid; grid-template-columns:100px 85px minmax(0,1fr) 125px 105px 85px; align-items:center; column-gap:1rem; padding:.7rem 1.15rem; background:var(--panel); font-size:.9rem; }
  .row .days { color:var(--mute); }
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
  @media (max-width:820px) {
    .row { grid-template-columns:84px minmax(0,1fr) auto; column-gap:.75rem; row-gap:2px; padding:.8rem 1rem; }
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


def _page(view: str, content: str, views: list[dict], closed_html: str, now: dt.datetime, n_squadrons: int) -> str:
    counts = {short: sum(v["comp"] == short for v in views) for short in SHORT_COMPONENT.values()}
    names = {"": "All", **{short: full for full, short in SHORT_COMPONENT.items()}}
    filters = "".join(
        f'<button type="button" class="btn{"" if key else " on"}" data-filter="{key}" '
        f'aria-pressed="{"false" if key else "true"}">{name}</button>' for key, name in names.items())
    switch = "".join(
        f'<a class="btn{" on" if name == view else ""}" href="{href}" data-page="{href}"'
        f'{" aria-current=" + chr(34) + "page" + chr(34) if name == view else ""}>{name}</a>'
        for name, href in (("Cards", "./"), ("List", "list.html")))
    n_hiring = len({v["squadron_url"] for v in views})
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>UPT Job Tracker{' - List' if view == 'List' else ''}</title>
<style>{CSS}</style>
</head>
<body>
<header>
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
  <nav class="filters" aria-label="View"><small>View</small>{switch}</nav>
  <div class="filters" role="group" aria-label="Filter by component"><small>Component</small>{filters}</div>
  {content or '<p class="empty">No open postings right now.</p>'}
  <h2>Recently removed UPT postings</h2>
  <ul class="past">{closed_html}</ul>
</main>
<footer>Data from the public <a href="{SQUADRONS_URL}">MilRecruiter squadron pages</a> &middot; {n_squadrons} squadrons tracked</footer>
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
        f'\n    <section><h2>{name}</h2><div class="rows">'
        f'{"".join(map(_row, vs))}\n    </div></section>' for name, vs in groups.items())
    rows = f'<div class="list">{rows}\n  </div>' if views else ""

    common = (views, closed_html, now, len(state["squadrons"]))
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
