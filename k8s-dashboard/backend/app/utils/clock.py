"""UTC timestamps that browsers parse as UTC (the trailing Z matters)."""
from datetime import datetime, timezone
from typing import Annotated, Optional

from pydantic import PlainSerializer


def to_iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def now_iso() -> str:
    return to_iso(datetime.now(timezone.utc))


UTCDateTime = Annotated[datetime, PlainSerializer(to_iso, return_type=str)]
