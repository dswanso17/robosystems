"""What a NetSuite sync reads, and what changed that rows alone cannot say.

NetSuite stamps every transaction with ``lastmodifieddate``, so once a sync
has a watermark it reads exactly the transactions modified since, whatever
their date: an edit to an old period arrives like any other, with no extra
date windows to plan. What a modified-since read cannot see is a deleted
transaction; those come from the ``deletedrecord`` table, and a failure to
read it is recorded on the plan rather than failing the sync. A void keeps
its row and arrives as ``voided = 'T'``; the plan lists it so the load can
retract what it loaded before.

The watermark is NetSuite's own rendering of a timestamp, in the account's
time zone, and is only ever compared with another NetSuite timestamp. It is
taken from the newest ``lastmodifieddate`` before the sync reads anything,
less ``WATERMARK_SKEW``.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from robosystems.adapters.custom_netsuite.client.suiteql import (
  PY_TIMESTAMP_FORMAT,
  parse_timestamp,
)
from robosystems.adapters.custom_netsuite.queries import Window

PLAN_FILE = "change_plan.json"

# Wide enough for a DST fall-back, when an account's local hour repeats and
# a later edit can carry an earlier stamp. Re-reading the overlap is cheap:
# the load is an upsert.
WATERMARK_SKEW = timedelta(minutes=70)

# The deletions read reaches a day further back than the watermark until the
# precision of ``deleteddate`` is observed in a sandbox. A deletion applied
# twice is a no-op.
DELETION_LOOKBACK = timedelta(days=1)


@dataclass
class ChangePlan:
  """What the extract learned, for the load to finish."""

  mode: str
  window_start: str | None = None
  # The watermark this sync read from, and the one the next sync reads from;
  # None leaves the stored watermark where it is.
  watermark: str | None = None
  next_watermark: str | None = None
  deletions_checked: bool = False
  reason: str | None = None
  # ``{"id", "type", "deleted_at"}`` per deleted record.
  deletions: list[dict[str, Any]] = field(default_factory=list)
  # ``{"id", "type", "last_modified"}`` per voided transaction.
  voids: list[dict[str, Any]] = field(default_factory=list)

  def to_dict(self) -> dict[str, Any]:
    return asdict(self)

  @classmethod
  def from_dict(cls, data: dict[str, Any]) -> ChangePlan:
    return cls(
      mode=str(data.get("mode") or ""),
      window_start=data.get("window_start"),
      watermark=data.get("watermark"),
      next_watermark=data.get("next_watermark"),
      deletions_checked=bool(data.get("deletions_checked")),
      reason=data.get("reason"),
      deletions=list(data.get("deletions") or []),
      voids=list(data.get("voids") or []),
    )


def plan_window(
  *,
  full_rebuild: bool,
  since_date: str,
  lookback_days: int,
  watermark: datetime | None,
  today: date,
) -> Window:
  """Which transactions this sync reads.

  A full rebuild reads everything and a ``since_date`` reads from that day,
  whatever the watermark. Otherwise a watermark reads what changed since it,
  and a first sync reads the lookback window by transaction date.
  """
  if full_rebuild:
    return Window("all")
  if since_date:
    return Window("trandate", since_date=date.fromisoformat(since_date))
  if watermark is not None:
    return Window("modified", modified_since=_naive(watermark))
  return Window("trandate", since_date=today - timedelta(days=lookback_days))


def next_watermark(latest: str | None) -> str | None:
  """Where the next sync reads from, given the newest ``lastmodifieddate``
  NetSuite held before this one read anything. None when it holds none."""
  if not latest:
    return None
  return (parse_timestamp(latest) - WATERMARK_SKEW).strftime(PY_TIMESTAMP_FORMAT)


def deletions_since(watermark: datetime) -> datetime:
  return _naive(watermark) - DELETION_LOOKBACK


def window_start(window: Window) -> str | None:
  if window.since_date is not None:
    return window.since_date.isoformat()
  if window.modified_since is not None:
    return window.modified_since.strftime(PY_TIMESTAMP_FORMAT)
  return None


def format_watermark(watermark: datetime | None) -> str | None:
  return None if watermark is None else _naive(watermark).strftime(PY_TIMESTAMP_FORMAT)


def _naive(value: datetime) -> datetime:
  """The stored watermark is NetSuite's wall-clock text, kept naive; a zone
  attached on the way through storage is dropped, not converted."""
  return value.replace(tzinfo=None)


def write_plan(extract_dir: Path, plan: ChangePlan) -> Path:
  extract_dir.mkdir(parents=True, exist_ok=True)
  path = extract_dir / PLAN_FILE
  path.write_text(json.dumps(plan.to_dict()))
  return path


def read_plan(extract_dir: Path) -> ChangePlan | None:
  path = extract_dir / PLAN_FILE
  if not path.exists():
    return None
  return ChangePlan.from_dict(json.loads(path.read_text()))
