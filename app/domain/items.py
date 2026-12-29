from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime


@dataclass(frozen=True)
class Item:
    id: int
    author_id: int
    title: str
    place: str
    storage: str | None
    version: int
    status: str = "draft"
    stage: str = "storage"
    has_uploads: bool = False
    album: bool = False
    features: dict[str, str] = field(default_factory=dict)
    storage_info: dict[str, str] = field(default_factory=dict)
    storage_flow: dict[str, str] = field(default_factory=dict)
    photo_count: int = 0
    photo_positions: Sequence[int] = ()
    photo_state: str = ""
    published_at: datetime | None = None
    found_on: date | None = None
    inventoried_on: date | None = None
    kind: str = "found"
    private_note: str = ""
    resolution: str = ""
    staff_confirmed: bool = False
    needs_check: bool = False
    merged_into_id: int | None = None
