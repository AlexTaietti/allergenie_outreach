"""Run pipeline commands in the background from the web UI.

Each job is `python -m outreach <argv>` in a subprocess, with stdout/stderr
going to data/logs/jobs/<id>.log and a row in the `jobs` table. Stopping a job
sends SIGINT — exactly like Ctrl+C on the command line — so every stage saves
its progress and exits cleanly.

Only the job kinds in JOB_KINDS can be started, and their arguments are built
from validated form fields (never a shell string).
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from outreach import db
from outreach.settings import Settings


class JobError(Exception):
    pass


@dataclass
class Option:
    name: str
    label: str
    kind: str = "text"          # text | int | float | bool | choice
    flag: str | None = None     # CLI flag; default --<name with dashes>
    default: str | int | float | bool | None = None
    choices: tuple[str, ...] = ()
    help: str = ""
    required: bool = False

    @property
    def cli_flag(self) -> str:
        return self.flag or "--" + self.name.replace("_", "-")


@dataclass
class JobKind:
    key: str
    title: str
    base: list[str]
    description: str
    options: list[Option] = field(default_factory=list)
    positional: str | None = None   # option name passed as a positional arg
    confirm: str = ""               # ask before starting (sending email)

    def build_argv(self, form: Callable[[str], str | None]) -> list[str]:
        argv = list(self.base)
        for opt in self.options:
            raw = form(opt.name)
            raw = raw.strip() if isinstance(raw, str) else raw
            if opt.kind == "bool":
                if raw in ("on", "1", "true", True):
                    argv.append(opt.cli_flag)
                continue
            if raw in (None, ""):
                if opt.required:
                    raise JobError(f"{opt.label} is required")
                continue
            try:
                if opt.kind == "int":
                    value = str(int(raw))
                    if int(value) < 1:
                        raise ValueError
                elif opt.kind == "float":
                    value = str(float(raw))
                    if float(value) < 0:
                        raise ValueError
                elif opt.kind == "choice":
                    if raw not in opt.choices:
                        raise ValueError
                    value = raw
                else:
                    value = raw
            except ValueError:
                raise JobError(f"Invalid value for {opt.label}: {raw!r}") from None
            if value.startswith("-"):
                raise JobError(f"Invalid value for {opt.label}: {raw!r}")
            if opt.name == self.positional:
                argv.append(value)
            else:
                argv += [opt.cli_flag, value]
        return argv


CITY = Option("city", "City", help="Only this city")
LIMIT = Option("limit", "Limit", "int", help="Stop after N")
# These jobs re-score the leads at the end when they changed anything (about 15 s).
NO_RESCORE = Option("no_rescore", "Don't re-score at the end", "bool",
                    help="Run Qualify & score yourself later")

JOB_KINDS: dict[str, JobKind] = {k.key: k for k in [
    JobKind("foodyas", "Scrape Foodyas", ["scrape", "foodyas"],
            "Discover listings and scrape their detail pages.",
            [Option("phase", "Phase", "choice", default="details",
                    choices=("details", "discover", "all"),
                    help="details = scrape pages not yet scraped; discover = find new listings"),
             CITY, LIMIT,
             Option("refresh", "Re-walk city index", "bool",
                    help="Find restaurants added since the last discovery"), NO_RESCORE]),
    JobKind("websites", "Find emails on websites", ["scrape", "websites"],
            "Homepage + up to 3 contact/about pages per site; respects robots.txt. Also reads fit signals "
            "(allergen info, several sites, events, buffets, competitor tools) and whether the site has a "
            "contact form. Best leads first.",
            [LIMIT, CITY,
             Option("workers", "Parallel sites", "int", default=8),
             Option("extra_pages", "Contact pages per site", "int", default=3),
             Option("retry_failed", "Retry sites that found nothing", "bool"),
             Option("include_with_email", "Also leads that have an email (for fit signals)", "bool",
                    flag="--all"),
             Option("check_forms", "Only sites not yet checked for a contact form", "bool",
                    help="Re-crawls sites crawled before contact forms were detected, with or without an email"),
             NO_RESCORE]),
    JobKind("facebook", "Scrape Facebook", ["scrape", "facebook"],
            "Emails from Facebook About pages. Opens a browser window on this machine. Logged out, Facebook "
            "shows a login wall after ~45–50 pages, so keep runs small.",
            [Option("limit", "Pages this run", "int", default=40), CITY,
             Option("delay", "Seconds between pages", "float", default=10),
             Option("retry_failed", "Retry pages that had no email", "bool"),
             Option("activity", "Instead: check how recently A/B leads with an email posted", "bool"),
             Option("use_chrome", "Use my logged-in Chrome (closes Chrome; account may be flagged)", "bool"),
             NO_RESCORE]),
    JobKind("qualify", "Qualify & score", ["qualify"],
            "Clean junk emails, apply the disqualification rules, score fit and flag leads for review. "
            "Run after any scrape.", []),
    JobKind("verify", "Verify emails", ["verify"],
            "MX + SMTP handshake check. Needs outbound port 25. Leads with a dead address are switched "
            "to another address found for them (or cleared).",
            [LIMIT, Option("retry_errors", "Retry previous errors", "bool"), NO_RESCORE]),
    JobKind("replace-dead", "Replace dead emails", ["replace-dead-emails"],
            "Leads whose address is invalid, has no mail server or bounced get another address found for "
            "them (website, then Facebook), or have it cleared. Their drafts go back to review. First, addresses "
            "marked “no mail server” are looked up again in DNS and put back if they receive mail after all.",
            [Option("dry_run", "Dry run (show what would change)", "bool"), NO_RESCORE]),
    JobKind("companies-house", "Companies House lookup", ["companies-house"],
            "Tier A/B leads with an email and an unknown business type: is it a company (so PECR allows "
            "the email), is it still trading, who are the directors. Needs a free API key in "
            "config/companies_house.txt.",
            [Option("limit", "How many", "int", default=100), CITY,
             Option("recheck", "Also leads looked up before", "bool"), NO_RESCORE]),
    JobKind("draft", "Write drafts", ["draft"],
            "Write tailored emails for the best leads into the review queue. Sends nothing.",
            [Option("limit", "How many", "int", default=20),
             Option("min_tier", "Lowest tier", "choice", default="B", choices=("B", "A", "C")),
             CITY,
             Option("followups", "Follow-ups for emails sent 4+ days ago instead", "bool"),
             Option("forms", "Contact-form messages (no email found) instead", "bool"),
             Option("with_email", "With contact forms: leads with an email too", "bool",
                    help="Leads not yet emailed whose site has a contact form: a form message avoids spam folders")]),
    JobKind("send", "Send approved emails", ["send"],
            "Sends approved drafts only, one at a time, spread through working hours, up to the daily limit. "
            "Leave it running; Stop any time.",
            [Option("max_sends", "Stop after N", "int", flag="--max"),
             Option("dry_run", "Dry run (send nothing)", "bool", default=True),
             Option("ignore_hours", "Ignore working hours", "bool")],
            confirm="This sends real email unless Dry run is ticked. Continue?"),
    JobKind("send-test", "Send test email", ["send-test"],
            "Send a draft to yourself. Not recorded.",
            [Option("address", "To address", required=True),
             Option("draft", "Draft #", "int", help="default: newest")], positional="address"),
    JobKind("fill-form", "Fill in their form", ["fill-form"],
            "Opens a contact-form message's form in a browser window on this machine and fills it in. "
            "You check it, tick any boxes or CAPTCHA, and click Send yourself.",
            [Option("draft", "Draft #", "int", required=True)], positional="draft"),
    JobKind("inbox", "Check inbox", ["inbox"],
            "Read replies, bounces and opt-outs over IMAP (read-only). Opt-outs are suppressed immediately.",
            [Option("days", "Days back (first run)", "int", default=30), NO_RESCORE]),
]}

# Kinds that must never run twice at once.
EXCLUSIVE = {"send", "foodyas", "facebook", "websites", "verify", "replace-dead", "qualify", "draft", "inbox",
             "companies-house", "fill-form"}


class JobRunner:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._procs: dict[int, subprocess.Popen] = {}
        self._lock = threading.Lock()
        self.log_dir = settings.log_dir / "jobs"
        self.log_dir.mkdir(parents=True, exist_ok=True)

    def _conn(self) -> sqlite3.Connection:
        return db.connect(self.settings.db_path)

    def reconcile(self) -> None:
        """Mark jobs left 'running' by a previous server process as lost."""
        conn = self._conn()
        with db.transaction(conn):
            for row in conn.execute("SELECT id, pid FROM jobs WHERE status IN ('running', 'stopping')").fetchall():
                if row["id"] not in self._procs and not _pid_alive(row["pid"]):
                    conn.execute("UPDATE jobs SET status = 'lost', finished_at = ? WHERE id = ?",
                                 (db.now(), row["id"]))
        conn.close()

    def start(self, kind_key: str, form: Callable[[str], str | None]) -> int:
        kind = JOB_KINDS.get(kind_key)
        if not kind:
            raise JobError(f"Unknown job type {kind_key!r}")
        argv = kind.build_argv(form)
        with self._lock:
            self.reconcile()
            conn = self._conn()
            try:
                if kind_key in EXCLUSIVE:
                    busy = conn.execute("SELECT id FROM jobs WHERE kind = ? AND status IN ('running', 'stopping')",
                                        (kind_key,)).fetchone()
                    if busy:
                        raise JobError(f"A {kind.title} job (#{busy['id']}) is already running.")
                with db.transaction(conn):
                    cur = conn.execute(
                        "INSERT INTO jobs (kind, argv, status, log_path, started_at) "
                        "VALUES (?, ?, 'running', '', ?)", (kind_key, json.dumps(argv), db.now()))
                    job_id = cur.lastrowid
                    log_path = self.log_dir / f"{job_id}.log"
                    conn.execute("UPDATE jobs SET log_path = ? WHERE id = ?", (str(log_path), job_id))

                cmd = [sys.executable, "-m", "outreach", "--db", str(self.settings.db_path), *argv]
                log_file = open(log_path, "w", encoding="utf-8")
                log_file.write(f"$ outreach {' '.join(argv)}\n\n")
                log_file.flush()
                env = {**os.environ, "PYTHONUNBUFFERED": "1", "OUTREACH_ROOT": str(self.settings.root)}
                proc = subprocess.Popen(cmd, stdout=log_file, stderr=subprocess.STDOUT,
                                        stdin=subprocess.DEVNULL, cwd=self.settings.root, env=env)
                log_file.close()
                self._procs[job_id] = proc
                with db.transaction(conn):
                    conn.execute("UPDATE jobs SET pid = ? WHERE id = ?", (proc.pid, job_id))
            finally:
                conn.close()
        threading.Thread(target=self._wait, args=(job_id, proc), daemon=True).start()
        return job_id

    def _wait(self, job_id: int, proc: subprocess.Popen) -> None:
        code = proc.wait()
        conn = self._conn()
        with db.transaction(conn):
            current = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if current and current["status"] == "stopping":
                status = "stopped"
            else:
                status = "succeeded" if code == 0 else "failed"
            conn.execute("UPDATE jobs SET status = ?, exit_code = ?, finished_at = ? WHERE id = ?",
                         (status, code, db.now(), job_id))
        conn.close()
        with self._lock:
            self._procs.pop(job_id, None)

    def stop(self, job_id: int) -> None:
        proc = self._procs.get(job_id)
        if not proc or proc.poll() is not None:
            raise JobError("That job isn't running.")
        conn = self._conn()
        with db.transaction(conn):
            conn.execute("UPDATE jobs SET status = 'stopping' WHERE id = ?", (job_id,))
        conn.close()
        proc.send_signal(signal.SIGINT)

    @staticmethod
    def read_log(job: sqlite3.Row, offset: int = 0, max_bytes: int = 200_000) -> tuple[str, int]:
        path = Path(job["log_path"])
        if not path.exists():
            return "", offset
        with open(path, "rb") as f:
            size = f.seek(0, 2)
            if offset == 0 and size > max_bytes:
                offset = size - max_bytes  # very long logs: start near the end
            f.seek(offset)
            data = f.read(max_bytes)
        return data.decode("utf-8", errors="replace"), offset + len(data)


class InboxWatcher:
    """While the web UI runs, start a "Check inbox" job every `check_every_minutes`
    (config [inbox]; 0 = off), so replies show up without anyone remembering to look.
    It only starts when IMAP is configured, and never while another inbox job runs."""

    TICK = 60  # seconds between "is it due?" checks

    def __init__(self, runner: JobRunner, settings: Settings):
        self.runner, self.settings = runner, settings
        self._stop = threading.Event()

    def start(self) -> "InboxWatcher":
        threading.Thread(target=self._loop, daemon=True, name="inbox-watcher").start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.check()
            except Exception:  # noqa: BLE001 — never take the web UI down
                pass
            self._stop.wait(self.TICK)

    def interval_minutes(self) -> int:
        from outreach import appconfig
        return appconfig.load(self.settings.app_config_path).inbox.check_every_minutes

    def configured(self) -> bool:
        from outreach.mailer.config import ConfigError, load_config
        try:
            host = load_config(self.settings, create=False).imap["host"] or ""
        except ConfigError:
            return False
        return bool(host) and "yourprovider" not in host

    def due(self) -> bool:
        minutes = self.interval_minutes()
        if minutes <= 0 or not self.configured():
            return False
        conn = self.runner._conn()
        try:
            last = conn.execute("SELECT MAX(started_at) FROM jobs WHERE kind = 'inbox'").fetchone()[0]
            if not last:
                return True
            return conn.execute("SELECT julianday('now') - julianday(?) >= ? / 1440.0",
                                (last, minutes)).fetchone()[0] == 1
        finally:
            conn.close()

    def check(self) -> int | None:
        """Start an inbox job if one is due. Returns its id, or None."""
        if not self.due():
            return None
        try:
            return self.runner.start("inbox", lambda name: None)
        except JobError:   # one is already running
            return None


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
