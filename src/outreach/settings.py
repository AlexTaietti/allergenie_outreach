"""Filesystem locations and logging setup.

Everything lives under the project root by default:

    data/outreach.db          the SQLite database (all pipeline state)
    data/logs/                per-command log files and web-job logs
    config/smtp.txt           SMTP credentials (gitignored)
    config/email_template.html

Override with environment variables:
    OUTREACH_ROOT   project root (default: the checkout this package lives in)
    OUTREACH_DB     database path (default: <root>/data/outreach.db)
"""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path

# src/outreach/settings.py → project root is two levels above the package dir.
_DEFAULT_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Settings:
    root: Path
    db_path: Path

    @property
    def data_dir(self) -> Path:
        return self.root / "data"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def config_dir(self) -> Path:
        return self.root / "config"

    @property
    def smtp_config(self) -> Path:
        return self.config_dir / "smtp.txt"

    @property
    def legacy_smtp_config(self) -> Path:
        """Where the old `email/sender.py` kept its config."""
        return self.root / "email" / "config.txt"

    @property
    def template_html(self) -> Path:
        return self.config_dir / "email_template.html"

    @property
    def template_plain(self) -> Path:
        return self.config_dir / "email_plain.txt"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.config_dir.mkdir(parents=True, exist_ok=True)


def get_settings(db_path: str | os.PathLike | None = None) -> Settings:
    root = Path(os.environ.get("OUTREACH_ROOT", _DEFAULT_ROOT)).resolve()
    db = db_path or os.environ.get("OUTREACH_DB") or root / "data" / "outreach.db"
    return Settings(root=root, db_path=Path(db).resolve())


def setup_logging(settings: Settings, name: str, verbose: bool = False) -> logging.Logger:
    """Log to stdout and to data/logs/<name>.log. Returns the package logger."""
    settings.ensure_dirs()
    logger = logging.getLogger("outreach")
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s  %(message)s", datefmt="%H:%M:%S")
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    logger.addHandler(stream)
    file_handler = logging.FileHandler(settings.log_dir / f"{name}.log", encoding="utf-8")
    file_handler.setFormatter(logging.Formatter("%(asctime)s  %(message)s"))
    logger.addHandler(file_handler)
    logger.propagate = False
    return logger
