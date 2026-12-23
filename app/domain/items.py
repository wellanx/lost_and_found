from dataclasses import dataclass, field
from datetime import datetime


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
    photo_state: str = ""
    published_at: datetime | None = None
