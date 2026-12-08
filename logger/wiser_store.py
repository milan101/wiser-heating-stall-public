"""Long-term storage of what the Wiser hub and the local network report (used by stall_logger.py).

Designed for a Raspberry Pi's SD card:

* Only changes are stored. A reading (a room's temperature, a valve's signal
  strength) is written when it differs from the last stored value, so a stable
  house costs almost nothing however often it is polled.
* Everything is buffered in RAM and written in one transaction every
  `flush_seconds` (or sooner if `max_buffered_rows` is reached), and on close.
  A power cut loses at most that window; the card sees a few hundred small
  writes a day instead of one per poll.
* WAL journal with synchronous=NORMAL: one sequential append per flush, and
  the database can be read (sqlite3 CLI, notebooks) while the monitor runs.

Standard library only.
"""

from __future__ import annotations

import json
import sqlite3
import zlib
from dataclasses import dataclass, field
from typing import Optional, Union

SCHEMA_VERSION = "1"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;

-- Anything that has readings: the hub itself, a room, a device (thermostat,
-- valve, underfloor controller), a heating channel, a host on the LAN.
CREATE TABLE IF NOT EXISTS entity (
    id         INTEGER PRIMARY KEY,
    kind       TEXT NOT NULL,      -- 'System', 'Room', 'Device', 'HeatingChannel', 'lan_host', ...
    key        TEXT NOT NULL,      -- the hub's id for it, or a MAC address
    name       TEXT,               -- latest name seen
    first_seen INTEGER NOT NULL,   -- unix seconds, UTC
    last_seen  INTEGER NOT NULL,
    UNIQUE (kind, key)
);

CREATE TABLE IF NOT EXISTS metric (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE      -- the hub's field path, e.g. 'CalculatedTemperature', 'ReceptionOfController.Rssi'
);

-- One row each time a reading changes. NULL means the field disappeared.
-- The value as of time T is the latest row with ts <= T.
CREATE TABLE IF NOT EXISTS value_change (
    entity_id INTEGER NOT NULL REFERENCES entity (id),
    metric_id INTEGER NOT NULL REFERENCES metric (id),
    ts        INTEGER NOT NULL,
    value,                         -- integer, real or text, as the hub sent it
    PRIMARY KEY (entity_id, metric_id, ts)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS value_change_ts ON value_change (ts);

-- Every poll attempt: whether the target answered and how fast.
-- This is what shows when something "fell over".
CREATE TABLE IF NOT EXISTS poll (
    target     TEXT NOT NULL,      -- 'hub', 'hub_network', 'internet', ...
    ts         INTEGER NOT NULL,
    ok         INTEGER NOT NULL,   -- 1 answered, 0 failed
    latency_ms INTEGER,
    error      TEXT,
    PRIMARY KEY (target, ts)
) WITHOUT ROWID;

-- Things that happened rather than readings: the monitor starting or
-- stopping, a target going down or coming back, a device vanishing from the
-- hub's list, the hub rebooting.
CREATE TABLE IF NOT EXISTS event (
    id        INTEGER PRIMARY KEY,
    ts        INTEGER NOT NULL,
    kind      TEXT NOT NULL,
    entity_id INTEGER REFERENCES entity (id),
    detail    TEXT
);
CREATE INDEX IF NOT EXISTS event_ts ON event (ts);

-- Occasional full answers from the hub, zlib-compressed, so anything not
-- extracted today can still be looked at later.
CREATE TABLE IF NOT EXISTS snapshot (
    endpoint TEXT NOT NULL,
    ts       INTEGER NOT NULL,
    body     BLOB NOT NULL,
    PRIMARY KEY (endpoint, ts)
) WITHOUT ROWID;

CREATE VIEW IF NOT EXISTS reading AS
SELECT v.ts, e.kind, e.key, e.name, m.name AS metric, v.value
FROM value_change v
JOIN entity e ON e.id = v.entity_id
JOIN metric m ON m.id = v.metric_id;

CREATE VIEW IF NOT EXISTS event_named AS
SELECT ev.ts, ev.kind, e.kind AS entity_kind, e.key, e.name, ev.detail
FROM event ev
LEFT JOIN entity e ON e.id = ev.entity_id;
"""

Scalar = Optional[Union[int, float, str]]  # typing forms: the Mac's launchd Python is 3.9
EntityRef = tuple[str, str]  # (kind, key)


def flatten(obj: dict, prefix: str = "") -> dict[str, Scalar]:
    """Turn one object from the hub into {field path: scalar}.

    Nested objects become dotted paths; booleans become 0/1; lists of
    scalars are kept as compact JSON text; a list of objects (a UFH
    controller's Relays) becomes one path per object, by its id:
    'Relays[1].DemandPercentage'.
    """
    out: dict[str, Scalar] = {}
    for name, value in obj.items():
        path = f"{prefix}{name}"
        if isinstance(value, dict):
            out.update(flatten(value, f"{path}."))
        elif isinstance(value, list):
            if all(not isinstance(item, (dict, list)) for item in value):
                out[path] = json.dumps(value, separators=(",", ":"))
            else:
                for index, item in enumerate(value):
                    if isinstance(item, dict):
                        fields = {k: v for k, v in item.items() if k != "id"}  # the id is in the path
                        out.update(flatten(fields, f"{path}[{item.get('id', index)}]."))
        elif isinstance(value, bool):
            out[path] = int(value)
        else:
            out[path] = value
    return out


@dataclass
class _Buffer:
    seen: dict[EntityRef, tuple[str | None, int, int]] = field(default_factory=dict)  # name, first, last
    values: list[tuple[EntityRef, str, int, Scalar]] = field(default_factory=list)
    polls: list[tuple[str, int, int, int | None, str | None]] = field(default_factory=list)
    events: list[tuple[int, str, EntityRef | None, str | None]] = field(default_factory=list)
    snapshots: list[tuple[str, int, bytes]] = field(default_factory=list)

    def rows(self) -> int:
        return len(self.values) + len(self.polls) + len(self.events) + len(self.snapshots)


class Store:
    def __init__(self, path: str, flush_seconds: int, max_buffered_rows: int, now: int):
        self.flush_seconds = flush_seconds
        self.max_buffered_rows = max_buffered_rows
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA temp_store=MEMORY")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        self.db.execute(
            "INSERT INTO meta (key, value) VALUES ('schema_version', ?) ON CONFLICT DO NOTHING",
            (SCHEMA_VERSION,),
        )
        self._entity_ids: dict[EntityRef, int] = {
            (kind, key): eid for eid, kind, key in self.db.execute("SELECT id, kind, key FROM entity")
        }
        self._metric_ids: dict[str, int] = {
            name: mid for mid, name in self.db.execute("SELECT id, name FROM metric")
        }
        # Last stored value of every (entity, metric), so unchanged readings are never written.
        self._last: dict[EntityRef, dict[str, Scalar]] = {}
        latest = self.db.execute(
            """SELECT e.kind, e.key, m.name, v.value, max(v.ts)
               FROM value_change v JOIN entity e ON e.id = v.entity_id JOIN metric m ON m.id = v.metric_id
               GROUP BY v.entity_id, v.metric_id"""
        )
        for kind, key, metric, value, _ in latest:
            self._last.setdefault((kind, key), {})[metric] = value
        self._present: dict[str, set[str]] = {}
        self._buffer = _Buffer()
        self._last_flush = now

    # Recording: all in RAM until the next flush.

    def record_values(self, ts: int, kind: str, key: str, name: str | None, values: dict[str, Scalar]) -> None:
        """Store an entity's readings; only those that changed are kept."""
        ref = (kind, str(key))
        name_, first, _ = self._buffer.seen.get(ref, (name, ts, ts))
        self._buffer.seen[ref] = (name if name is not None else name_, first, ts)
        last = self._last.setdefault(ref, {})
        for metric, value in values.items():
            if metric not in last or last[metric] != value:
                last[metric] = value
                self._buffer.values.append((ref, metric, ts, value))
        for metric in [m for m, v in last.items() if v is not None and m not in values]:
            last[metric] = None
            self._buffer.values.append((ref, metric, ts, None))

    def record_present(self, ts: int, kind: str, keys: set[str]) -> None:
        """Note which entities of a kind the hub listed; events when one vanishes or returns.

        The first call after start only takes note: the 'monitor_start' event marks the gap.
        """
        keys = {str(k) for k in keys}
        before = self._present.get(kind)
        self._present[kind] = keys
        if before is None:
            return
        for key in sorted(before - keys):
            self.record_event(ts, "entity_gone", (kind, key), None)
        for key in sorted(keys - before):
            known = (kind, key) in self._entity_ids or (kind, key) in self._buffer.seen
            self.record_event(ts, "entity_back" if known else "entity_new", (kind, key), None)

    def record_poll(self, ts: int, target: str, ok: bool, latency_ms: int | None, error: str | None) -> None:
        self._buffer.polls.append((target, ts, int(ok), latency_ms, error))

    def record_event(self, ts: int, kind: str, entity: EntityRef | None, detail: str | None) -> None:
        if entity is not None:
            entity = (entity[0], str(entity[1]))
            if entity not in self._buffer.seen and entity not in self._entity_ids:
                self._buffer.seen[entity] = (None, ts, ts)
        self._buffer.events.append((ts, kind, entity, detail))

    def record_snapshot(self, ts: int, endpoint: str, body: bytes) -> None:
        self._buffer.snapshots.append((endpoint, ts, zlib.compress(body, 9)))

    # Writing.

    def buffered_rows(self) -> int:
        return self._buffer.rows()

    def maybe_flush(self, now: int) -> bool:
        if now - self._last_flush >= self.flush_seconds or self._buffer.rows() >= self.max_buffered_rows:
            self.flush(now)
            return True
        return False

    def flush(self, now: int) -> None:
        """Write everything buffered in one transaction."""
        buf, self._buffer = self._buffer, _Buffer()
        self._last_flush = now
        if not buf.rows() and not buf.seen:
            return
        db = self.db
        db.execute("BEGIN")
        try:
            for ref, (name, first, last) in buf.seen.items():
                db.execute(
                    """INSERT INTO entity (kind, key, name, first_seen, last_seen) VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT (kind, key) DO UPDATE SET
                           name = coalesce(excluded.name, entity.name),
                           last_seen = max(entity.last_seen, excluded.last_seen)""",
                    (ref[0], ref[1], name, first, last),
                )
                if ref not in self._entity_ids:
                    self._entity_ids[ref] = db.execute(
                        "SELECT id FROM entity WHERE kind = ? AND key = ?", ref
                    ).fetchone()[0]
            for metric in {m for _, m, _, _ in buf.values} - self._metric_ids.keys():
                db.execute("INSERT INTO metric (name) VALUES (?)", (metric,))
                self._metric_ids[metric] = db.execute("SELECT id FROM metric WHERE name = ?", (metric,)).fetchone()[0]
            db.executemany(
                "INSERT OR REPLACE INTO value_change (entity_id, metric_id, ts, value) VALUES (?, ?, ?, ?)",
                [(self._entity_ids[ref], self._metric_ids[m], ts, v) for ref, m, ts, v in buf.values],
            )
            db.executemany("INSERT OR REPLACE INTO poll VALUES (?, ?, ?, ?, ?)", buf.polls)
            db.executemany(
                "INSERT INTO event (ts, kind, entity_id, detail) VALUES (?, ?, ?, ?)",
                [(ts, kind, self._entity_ids[ref] if ref else None, detail) for ts, kind, ref, detail in buf.events],
            )
            db.executemany("INSERT OR REPLACE INTO snapshot VALUES (?, ?, ?)", buf.snapshots)
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            self._buffer = buf  # keep the data in RAM and try again at the next flush
            raise

    def close(self, now: int) -> None:
        self.flush(now)
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.db.close()


def read_snapshot(body: bytes) -> dict:
    return json.loads(zlib.decompress(body))
