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

JOB_KINDS: dict[str, JobKind] = {k.key: k for k in [
    JobKind("foodyas", "Scrape Foodyas", ["scrape", "foodyas"],
            "Discover listings and scrape their detail pages.",
            [Option("phase", "Phase", "choice", default="details",
                    choices=("details", "discover", "all"),
                    help="details = scrape pages not yet scraped; discover = find new listings"),
             CITY, LIMIT,
             Option("refresh", "Re-walk city index", "bool",
                    help="Find restaurants added since the last discovery")]),
    JobKind("websites", "Crawl websites", ["scrape", "websites"],
            "Find emails/phones on restaurants' own websites.",
            [LIMIT, CITY,
             Option("workers", "Parallel sites", "int", default=4),
             Option("max_pages", "Max pages per site", "int", default=15),
             Option("delay", "Delay between pages (s)", "float", default=0),
             Option("retry_failed", "Retry sites that found nothing", "bool"),
             Option("fill_phones", "Target rows missing a phone instead", "bool")]),
    JobKind("facebook", "Scrape Facebook", ["scrape", "facebook"],
            "Read emails from Facebook About pages. Opens a browser window on this machine.",
            [LIMIT, CITY,
             Option("delay", "Delay between pages (s)", "float", default=5),
             Option("retry_failed", "Retry pages that had no email", "bool"),
             Option("use_chrome", "Use my Chrome profile (closes Chrome first!)", "bool")]),
    JobKind("verify", "Verify emails", ["verify"],
            "MX + SMTP handshake check. Needs outbound port 25.",
            [LIMIT, Option("retry_errors", "Retry previous errors", "bool")]),
    JobKind("send", "Send batch", ["send"],
            "Send the outreach email to the next batch of eligible addresses.",
            [Option("batch", "Batch size", "int", default=50),
             Option("delay", "Delay between sends (s)", "float", default=2),
             Option("filter_email", "Only addresses containing"),
             CITY,
             Option("include_invalid", "Include addresses that failed verification", "bool"),
             Option("dry_run", "Dry run (send nothing)", "bool", default=True)],
            confirm="This sends real email unless Dry run is ticked. Continue?"),
    JobKind("send-test", "Send test email", ["send-test"],
            "Send one copy of the template to yourself. Not recorded.",
            [Option("address", "To address", required=True)], positional="address"),
]}

# Kinds that must never run twice at once.
EXCLUSIVE = {"send", "foodyas", "facebook", "websites", "verify"}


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
