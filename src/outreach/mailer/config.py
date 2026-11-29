"""Mailbox credentials (config/smtp.txt, gitignored): SMTP for sending, IMAP for replies/bounces."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from outreach.settings import Settings

log = logging.getLogger("outreach.mailer")

REQUIRED_KEYS = ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASS")

CONFIG_TEMPLATE = """\
# Mailbox settings — fill in and save. This file is gitignored.
# Send from your real mailbox (not a bulk-mail tool), with SPF, DKIM and DMARC passing.
SMTP_HOST=smtp.yourprovider.com
SMTP_PORT=587
# SMTP_SECURITY: tls = STARTTLS on port 587 (most common), ssl = SSL/TLS on port 465
SMTP_SECURITY=tls
SMTP_USER=alex@allergenie.co.uk
SMTP_PASS=yourpassword
# Optional — default to the [sender] in config/outreach.toml
FROM_NAME=
FROM_EMAIL=
UNSUBSCRIBE_EMAIL=
# IMAP, for `outreach inbox` (replies, bounces, opt-outs). User/password default to SMTP's.
IMAP_HOST=imap.yourprovider.com
IMAP_PORT=993
IMAP_USER=
IMAP_PASS=
IMAP_FOLDER=INBOX
"""


class ConfigError(Exception):
    pass


@dataclass
class SmtpConfig:
    values: dict
    path: Path

    def __getitem__(self, key: str) -> str:
        return self.values[key]

    def get(self, key: str, default: str = "") -> str:
        return self.values.get(key) or default

    def from_email(self, cfg) -> str:
        return self.get("FROM_EMAIL") or cfg.sender.email or self.values["SMTP_USER"]

    def unsubscribe_email(self, cfg) -> str:
        return self.get("UNSUBSCRIBE_EMAIL") or self.from_email(cfg)

    @property
    def imap(self) -> dict:
        return {
            "host": self.get("IMAP_HOST"),
            "port": int(self.get("IMAP_PORT", "993")),
            "user": self.get("IMAP_USER") or self.get("SMTP_USER"),
            "password": self.get("IMAP_PASS") or self.get("SMTP_PASS"),
            "folder": self.get("IMAP_FOLDER", "INBOX"),
        }

    def public(self) -> dict:
        """Settings safe to show in the UI (no passwords)."""
        return {k: ("••••••" if k.endswith("_PASS") and v else v) for k, v in self.values.items()}


def config_path(settings: Settings) -> Path:
    """config/smtp.txt, falling back to the pre-package location email/config.txt."""
    if not settings.smtp_config.exists() and settings.legacy_smtp_config.exists():
        log.warning(f"Using legacy SMTP config {settings.legacy_smtp_config} — "
                    f"move it to {settings.smtp_config}.")
        return settings.legacy_smtp_config
    return settings.smtp_config


def parse_config(text: str) -> dict:
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        values[k.strip()] = v.strip()
    return values


def load_config(settings: Settings, create: bool = True) -> SmtpConfig:
    path = config_path(settings)
    if not path.exists():
        if create:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(CONFIG_TEMPLATE, encoding="utf-8")
            raise ConfigError(f"Mailbox config not found — created a template at {path}. Fill it in and re-run.")
        raise ConfigError(f"Mailbox config not found at {path}.")
    values = parse_config(path.read_text(encoding="utf-8"))
    missing = [k for k in REQUIRED_KEYS if not values.get(k)]
    if missing:
        raise ConfigError(f"Missing keys in {path}: {', '.join(missing)}")
    security = values.get("SMTP_SECURITY", "tls").lower()
    if security not in ("tls", "ssl"):
        raise ConfigError(f"SMTP_SECURITY must be 'tls' or 'ssl', got '{security}'")
    return SmtpConfig(values=values, path=path)
