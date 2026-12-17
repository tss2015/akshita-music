from __future__ import annotations

import random
import time
from dataclasses import asdict, dataclass, field, fields


@dataclass
class Track:
    title: str
    url: str
    duration: float = 0
    artist: str = ""
    thumbnail: str = ""
    source: str = "youtube"
    requester_id: int = 0
    requester_name: str = ""
    media_type: str = "audio"
    stream_url: str = ""
    requested_at: float = 0
    media_id: str = ""
    is_live: bool = False
    audio_url: str = ""
    file_path: str = ""
    http_headers: dict[str, str] = field(default_factory=dict)
    stream_expires_at: float = 0

    def __post_init__(self):
        self.requested_at = self.requested_at or time.time()
        if self.http_headers is None:
            self.http_headers = {}

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict):
        valid = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in valid})


class TrackQueue:
    def __init__(self, limit: int = 100):
        self.items: list[Track] = []
        self.limit = limit
        self.repeat = "off"
        self.shuffle = False

    def add(self, t: Track):
        if len(self.items) >= self.limit:
            raise ValueError("Queue limit reached")
        self.items.append(t)

    def pop(self) -> Track | None:
        return self.items.pop(0) if self.items else None

    def clear(self):
        self.items.clear()

    def shuffle_queue(self):
        random.shuffle(self.items)

    def __len__(self) -> int:
        return len(self.items)

    def to_dict(self) -> dict:
        return {
            "items": [x.to_dict() for x in self.items],
            "repeat": self.repeat,
            "shuffle": self.shuffle,
        }

    @classmethod
    def from_dict(cls, d: dict, limit: int = 100) -> "TrackQueue":
        q = cls(limit)
        q.items = [Track.from_dict(x) for x in d.get("items", [])]
        q.repeat = d.get("repeat", "off")
        q.shuffle = d.get("shuffle", False)
        return q
