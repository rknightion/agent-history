"""Timestamp bounds for one parser batch."""

from dataclasses import dataclass
from datetime import datetime


@dataclass(slots=True)
class TimeBounds:
    first: datetime | None = None
    last: datetime | None = None

    def include(self, ts: datetime) -> None:
        if self.first is None or ts < self.first:
            self.first = ts
        if self.last is None or ts > self.last:
            self.last = ts
