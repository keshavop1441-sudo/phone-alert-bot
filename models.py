from dataclasses import dataclass
from datetime import date, datetime


@dataclass(frozen=True)
class Candidate:
    title: str
    url: str
    source: str
    kind: str
    published_at: datetime | None = None
    summary: str = ""
    entity: str = ""
    external_id: str = ""
    account: str = ""
    verified: bool = False
    # Direct X timeline posts only: who is speaking ("official", "staff", "bench", "tracker", "analyst")
    # and how much attention the post has, so the editor can weigh a post like a reader would.
    role: str = ""
    likes: int = 0


@dataclass(frozen=True)
class EarningsEvent:
    ticker: str
    entity: str
    date: date
    timing: str = ""
    starts_at: datetime | None = None
    url: str = ""
    source: str = ""
    period: str = ""


@dataclass(frozen=True)
class Alert:
    title: str
    url: str
    entity: str
    category: str
    urgency: str
    source: str
    keys: tuple[str, ...]
    published_at: datetime | None = None
    summary: str = ""
    editorial: bool = False
    superseded_by: tuple[str, ...] = ()
    covered_releases: tuple[str, ...] = ()
