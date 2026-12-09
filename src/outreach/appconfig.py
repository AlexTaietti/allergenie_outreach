"""Business settings from config/outreach.toml (product, sender, sending limits, rules)."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path


@dataclass(frozen=True)
class Product:
    name: str = "Allergenie"
    site: str = "allergenie.co.uk"
    demo_url: str = "https://allergenie.co.uk/menu/guest/14"
    monthly_price: str = ""
    plan_limits: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Sender:
    name: str = "Alex Taietti"
    title: str = "Founder, Allergenie"
    email: str = "alex@allergenie.co.uk"


@dataclass(frozen=True)
class Sending:
    daily_limit: int = 8
    timezone: str = "Europe/London"
    working_days: tuple[int, ...] = (1, 2, 3, 4, 5)
    working_hours: tuple[str, str] = ("09:30", "17:00")
    min_gap_minutes: float = 12
    max_gap_minutes: float = 35
    max_bounce_rate: float = 0.025
    min_sends_for_bounce_check: int = 40
    followup_after_days: tuple[int, int] = (4, 7)
    # A List-Unsubscribe header marks mail as bulk/marketing. Gmail/Yahoo require it
    # only from ~5,000 emails a day; one-to-one outreach relies on the opt-out line.
    list_unsubscribe_header: bool = False


@dataclass(frozen=True)
class Drafts:
    short_share: float = 0.5        # share of first emails written in the short version (A/B test)
    vary_text: bool = True          # rotate hand-written versions of the fixed paragraphs
    first_email_link: bool = False  # demo link in the first email (otherwise it goes in the follow-up)


@dataclass(frozen=True)
class Inbox:
    check_every_minutes: int = 30   # while the web UI runs; 0 = only when you start it


@dataclass(frozen=True)
class Qualify:
    # Small chains are good leads (one fixed price, no per-site fee); a business with more
    # sites than this on Foodyas is a large chain (a venue listed twice counts once).
    large_chain_listings: int = 10
    # A business email domain on more than this many listings with unrelated names is an
    # agency/ordering-platform address (cleared, not a chain).
    shared_domain_rows: int = 5
    known_chains: tuple[str, ...] = ()
    competitor_markers: tuple[str, ...] = ()


@dataclass(frozen=True)
class AppConfig:
    product: Product = field(default_factory=Product)
    sender: Sender = field(default_factory=Sender)
    sending: Sending = field(default_factory=Sending)
    qualify: Qualify = field(default_factory=Qualify)
    drafts: Drafts = field(default_factory=Drafts)
    inbox: Inbox = field(default_factory=Inbox)
    tiers: dict = field(default_factory=lambda: {"A": 9, "B": 6})
    replies: dict = field(default_factory=dict)   # snippet title → text (overrides the built-in ones)

    def tier(self, score: int | None) -> str:
        if score is None:
            return ""
        if score >= self.tiers.get("A", 9):
            return "A"
        if score >= self.tiers.get("B", 6):
            return "B"
        return "C"


def _section(cls, data: dict):
    known = {f for f in cls.__dataclass_fields__}
    kwargs = {}
    for k, v in data.items():
        if k in known:
            kwargs[k] = tuple(v) if isinstance(v, list) else v
    return cls(**kwargs)


def parse(data: dict) -> AppConfig:
    return AppConfig(
        product=_section(Product, data.get("product", {})),
        sender=_section(Sender, data.get("sender", {})),
        sending=_section(Sending, data.get("sending", {})),
        qualify=_section(Qualify, data.get("qualify", {})),
        drafts=_section(Drafts, data.get("drafts", {})),
        inbox=_section(Inbox, data.get("inbox", {})),
        tiers=data.get("tiers", {"A": 9, "B": 6}),
        replies={str(k): str(v) for k, v in data.get("replies", {}).items()},
    )


@lru_cache(maxsize=8)
def _load(path: str, mtime: float) -> AppConfig:
    with open(path, "rb") as f:
        return parse(tomllib.load(f))


def load(path: Path) -> AppConfig:
    """Load (and cache until the file changes). Missing file → defaults."""
    if not path.exists():
        return AppConfig()
    return _load(str(path), path.stat().st_mtime)
