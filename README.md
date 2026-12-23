# UPT Job Watcher

MilRecruiter has no public API, so this reads its public pages every 3 hours (its robots.txt allows these pages):
- **https://app.milrecruiter.com/squadrons** shows about 170 ANG and Reserve squadrons and whether each one is accepting UPT applications.
- **Each squadron accepting UPT** has a page listing its open jobs with aircraft, application deadline and a link. Rated postings are ignored.

The watcher does four things:
1. Tracks every open UPT posting by its job ID.
2. Sends a **push notification to your phone** for each new UPT posting or deadline change. It can also send email.
3. Sends a **reminder** 14, 7 and 2 days before each deadline. Set `REMIND_DAYS` to change this, or to `off` to stop it.
4. Builds two **web pages** of all open UPT postings, soonest deadline first: cards (`index.html`) and a one-line-per-posting list (`list.html`).

On either page you can star a posting to keep it at the top. Stars are saved only in your browser and are never sent to the server.

## Running it
It runs on a home server from a systemd timer, and a web server serves the `site/` folder. Settings are environment variables, listed at the top of `upt_watch.py`. Keep `NTFY_TOPIC` and `SMTP_PASSWORD` out of this repo.

To update the server:
```bash
runuser -u upt -- git -C /opt/upt-tracker pull && systemctl start upt-tracker.service
```

The job history is in `data/state.json` on the server. The copy in this repo is only a starting point.

## Tests
```bash
python3 -m unittest discover tests
```
