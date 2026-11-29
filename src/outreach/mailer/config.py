"""SMTP settings and the email body template."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from outreach.settings import Settings

log = logging.getLogger("outreach.mailer")

REQUIRED_KEYS = ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASS", "FROM_EMAIL", "SUBJECT")

CONFIG_TEMPLATE = """\
# SMTP configuration — fill in your details and save. This file is gitignored.
SMTP_HOST=mail.yourdomain.com
SMTP_PORT=587
# SMTP_SECURITY: tls = STARTTLS on port 587 (most common), ssl = SSL/TLS on port 465
SMTP_SECURITY=tls
SMTP_USER=you@yourdomain.com
SMTP_PASS=yourpassword
FROM_NAME=Your Name
FROM_EMAIL=you@yourdomain.com
SUBJECT=Your subject line here
# Address for the List-Unsubscribe header (defaults to FROM_EMAIL)
UNSUBSCRIBE_EMAIL=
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

    @property
    def unsubscribe_email(self) -> str:
        return self.get("UNSUBSCRIBE_EMAIL") or self.values["FROM_EMAIL"]

    def public(self) -> dict:
        """Settings safe to show in the UI (no password)."""
        return {k: ("••••••" if k == "SMTP_PASS" and v else v) for k, v in self.values.items()}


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
            raise ConfigError(f"SMTP config not found — created a template at {path}. "
                              "Fill it in and re-run.")
        raise ConfigError(f"SMTP config not found at {path}.")
    values = parse_config(path.read_text(encoding="utf-8"))
    missing = [k for k in REQUIRED_KEYS if not values.get(k)]
    if missing:
        raise ConfigError(f"Missing keys in {path}: {', '.join(missing)}")
    security = values.get("SMTP_SECURITY", "tls").lower()
    if security not in ("tls", "ssl"):
        raise ConfigError(f"SMTP_SECURITY must be 'tls' or 'ssl', got '{security}'")
    return SmtpConfig(values=values, path=path)


def load_body(settings: Settings) -> tuple[str, str]:
    """Return (html_body, plain_text_body). Plain text comes from email_plain.txt
    if present, otherwise it is stripped from the HTML."""
    p = settings.template_html
    if not p.exists():
        raise ConfigError(f"Email template not found at {p}.")
    html = p.read_text(encoding="utf-8").strip()
    if not html:
        raise ConfigError(f"{p} is empty.")
    tp = settings.template_plain
    if tp.exists():
        plain = tp.read_text(encoding="utf-8").strip()
    else:
        plain = html_to_text(html)
    return html, plain


def html_to_text(html: str) -> str:
    text = re.sub(r"(?is)<(style|script|head)[^>]*>.*?</\1>", "", html)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|li|h\d|tr)>", "\n\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n\s*(\n\s*)+", "\n\n", text)
    return text.strip()
