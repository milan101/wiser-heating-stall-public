"""1-minute Heat Hub logger for catching heating stalls and outages.

Every interval it fetches the hub's /data/v2/ domain/, network/, schedules/,
opentherm/ and status/, pings the hub, the router and the internet, and stores
everything in logs/wiser.sqlite (wiser_store.py): every field of every room,
device, channel, UFH controller, schedule and hub section when it changes,
every poll's success and latency, events, and a compressed snapshot of the
hub's full answers every 15 minutes. Writes are buffered in
RAM and flushed every FLUSH_SECONDS (at once on an alert), to spare a Pi's
SD card.

Events (also printed, so they reach the journal / launchd log):
  STALL_DETECTED / STALL_CLEARED          channel demand but boiler relay off too long
  UFH_STALL_DETECTED / UFH_STALL_CLEARED  UFH room calling but its temperature not rising
  HUB_UNREACHABLE / HUB_REACHABLE_AGAIN   the hub's API stopped / started answering
  HUB_REBOOT_DETECTED                     the hub's uptime (or since-boot TCP counter) went down
  HUB_BOOTED_AT                           when the hub last started, at the logger's first poll
  entity_gone / entity_back / entity_new  a device or room left or rejoined the hub's list

Standard library only, so it runs without the project's venv:

    python3 stall_logger.py            # run forever
    python3 stall_logger.py --once     # single poll (smoke test)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
from datetime import datetime
from pathlib import Path
from typing import Any

from wiser_store import Store, flatten

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_LOG_DIR = PROJECT_ROOT / "logs"  # WISER_LOG_DIR overrides: the Pi runs one logger per house
DB_NAME = "wiser.sqlite"
DEFAULT_ENV_FILE = PROJECT_ROOT / ".env"

# Channel stall: the hub only switches the relay on at a cycle start, so new
# demand can wait up to one full cycle. Flag only beyond a cycle plus grace.
STALL_GRACE_SECONDS = 180
MIN_STALL_SECONDS = 300

# UFH stall: there is no pump-state field. Flag a UFH room whose demand has been
# at least UFH_DEMAND_MIN % for UFH_STALL_SECONDS without its temperature
# rising by UFH_MIN_RISE tenths of a degree.
UFH_DEMAND_MIN = 50
UFH_STALL_SECONDS = 2 * 3600
UFH_MIN_RISE = 2

UNREACHABLE_ALERT_SECONDS = 300
PING_TIMEOUT_SECONDS = 2
INTERNET_PING_HOST = "1.1.1.1"

# Poll every FAST_POLL_SECONDS from FAST_POLL_BEFORE_MINUTES before to
# FAST_POLL_AFTER_MINUTES after each scheduled change of a room's target
# temperature (the 07:30 UFH failures), to see in what order the hub, the UFH
# controller and the boiler relay respond.
FAST_POLL_SECONDS = 10
FAST_POLL_BEFORE_MINUTES = 10
FAST_POLL_AFTER_MINUTES = 60

FLUSH_SECONDS = 600
MAX_BUFFERED_ROWS = 20_000
SNAPSHOT_SECONDS = 900

# The hub's endpoints. domain/ and network/ must answer or the hub counts as
# unreachable; the others are read when the hub offers them, and a failure is a
# poll row of its own ("hub_schedules", ...).
REQUIRED_ENDPOINTS = ("domain", "network")
EXTRA_ENDPOINTS = ("schedules", "opentherm", "status")
# Each top-level section of these is an entity of its own kind (schedules' "Heating" -> "Schedule.Heating").
SECTION_PREFIX = {"domain": "", "network": "", "schedules": "Schedule."}
# These are stored whole, as one entity.
WHOLE_KIND = {"opentherm": "OpenTherm", "status": "Status"}

# Clocks: they change on every poll and say nothing; storing them would write a
# row each minute. They stay in the snapshots, and reboots are events.
VOLATILE_PATHS = {
    "UnixTime", "LocalDateAndTime.Time", "TimeLastUpdated", "uptime", "WifiTotalUptime", "WifiLastUptime",
}


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    env_file = Path(os.environ.get("WISER_ENV_FILE", DEFAULT_ENV_FILE))
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                env[key.strip()] = value.strip().strip("'\"")
    env.update({k: v for k, v in os.environ.items() if k.startswith("WISER_")})
    return env


CURL = "/usr/bin/curl"


def hub_url(host: str, path: str) -> str:
    """URL of a hub endpoint; a bare IPv6 address goes in brackets."""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}/data/v2/{path}"


def fetch(host: str, secret: str, path: str, timeout: float) -> dict[str, Any]:
    """GET a hub endpoint via /usr/bin/curl.

    macOS Local Network privacy blocks LAN sockets from Python when it runs as a
    launchd agent ("No route to host"), even with Python.app allowed, while
    Apple-signed binaries like curl are let through. The secret goes to curl
    on stdin (-K -) so it never appears in the process list.
    """
    config = f'header = "SECRET: {secret}"\nheader = "Connection: close"\n'
    result = subprocess.run(
        [CURL, "-sS", "-K", "-", "-m", str(int(timeout)), "-w", "\n%{http_code}",
         hub_url(host, path)],
        input=config.encode(), capture_output=True, check=False,
    )
    if result.returncode != 0:
        raise OSError(f"curl exit {result.returncode}: {result.stderr.decode(errors='replace').strip()}")
    body, _, code = result.stdout.decode("utf-8", errors="replace").rpartition("\n")
    if code != "200":
        raise urllib.error.HTTPError(hub_url(host, path), int(code or 0), "hub error", None, None)
    return json.loads(body)


def ping(host: str) -> tuple[bool, int | None, str | None]:
    """One ICMP ping: (answered, round trip ms, error)."""
    wait = ["-t", str(PING_TIMEOUT_SECONDS)] if sys.platform == "darwin" else ["-W", str(PING_TIMEOUT_SECONDS)]
    try:
        result = subprocess.run(["ping", "-c", "1", *wait, host], capture_output=True, text=True,
                                timeout=PING_TIMEOUT_SECONDS + 3, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, None, repr(exc)
    if result.returncode != 0:
        lines = (result.stdout + result.stderr).strip().splitlines()
        return False, None, lines[-1] if lines else f"exit {result.returncode}"
    match = re.search(r"time[=<]([\d.]+) ?ms", result.stdout)
    return True, round(float(match.group(1))) if match else None, None


def notify(title: str, message: str, ntfy_topic: str | None) -> None:
    """Best-effort alert: a push to ntfy.sh/<topic> if set, and a macOS notification on a Mac. Never raises."""
    try:
        if ntfy_topic:
            subprocess.run([CURL, "-sS", "-m", "10", "-H", f"Title: {title}", "-H", "Priority: high",
                            "-d", message, f"https://ntfy.sh/{ntfy_topic}"],
                           capture_output=True, timeout=15, check=False)
        if sys.platform == "darwin":
            script = f"display notification {json.dumps(message)} with title {json.dumps(title)} sound name \"Basso\""
            subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def stored_fields(obj: dict[str, Any]) -> dict[str, Any]:
    return {path: value for path, value in flatten(obj).items() if path not in VOLATILE_PATHS}


def error_text(exc: Exception) -> str:
    return f"HTTP {exc.code}" if isinstance(exc, urllib.error.HTTPError) else repr(exc)


def record_hub(store: Store, ts: int, docs: dict[str, dict[str, Any]]) -> None:
    """Every object the hub lists becomes an entity; its fields, readings."""
    for endpoint, doc in docs.items():
        if endpoint in WHOLE_KIND:
            store.record_values(ts, WHOLE_KIND[endpoint], "hub", None, stored_fields(doc))
            continue
        for section, value in doc.items():
            kind = SECTION_PREFIX[endpoint] + section
            if isinstance(value, list):
                keys = set()
                for index, obj in enumerate(value):
                    if isinstance(obj, dict):
                        key = str(obj.get("id", index))
                        keys.add(key)
                        store.record_values(ts, kind, key, obj.get("Name"), stored_fields(obj))
                store.record_present(ts, kind, keys)
            elif isinstance(value, dict):
                store.record_values(ts, kind, "hub", None, stored_fields(value))


DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
WEEK_MINUTES = 7 * 24 * 60


def week_minute(day: str, hhmm: int) -> int:
    return DAYS.index(day) * 1440 + hhmm // 100 * 60 + hhmm % 100


def schedule_changes(schedules: dict[str, Any]) -> set[int]:
    """Minutes of the week at which some room's scheduled target temperature changes."""
    changes = set()
    for schedule in schedules.get("Heating") or []:
        points = sorted(
            (week_minute(day, hhmm), setpoint)
            for day in DAYS
            for hhmm, setpoint in zip((schedule.get(day) or {}).get("Time") or [],
                                      (schedule.get(day) or {}).get("DegreesC") or []))
        for index, (minute, setpoint) in enumerate(points):
            if setpoint != points[index - 1][1]:  # index 0 compares with the end of the week
                changes.add(minute)
    return changes


def cycle_seconds(domain: dict[str, Any]) -> int:
    rate = (domain.get("System", {}).get("BoilerSettings") or {}).get("CycleRate", "CPH_6")
    try:
        return int(3600 / int(str(rate).split("_")[-1]))
    except (ValueError, ZeroDivisionError):
        return 600


class StallLogger:
    def __init__(self, host: str, secret: str, timeout: float, ntfy_topic: str | None,
                 log_dir: Path, router: str) -> None:
        self.host, self.secret, self.timeout, self.ntfy_topic = host, secret, timeout, ntfy_topic
        log_dir.mkdir(parents=True, exist_ok=True)
        now = int(time.time())
        self.store = Store(str(log_dir / DB_NAME), FLUSH_SECONDS, MAX_BUFFERED_ROWS, now)
        # The house's own router, from its settings file: the logger may watch a house it is not in.
        self.ping_targets = [("hub_ping", host), ("router", router), ("internet", INTERNET_PING_HOST)]
        self.prev_uptime: int | None = None
        self.prev_tcp: int | None = None
        self.prev_demand = 0
        self.relay_off_since: float | None = None
        self.in_stall = False
        self.ufh_window: dict[int, tuple[float, int]] = {}  # room id -> (since, temperature at start)
        self.ufh_stalled: set[int] = set()
        self.fail_streak = 0
        self.fail_since: int | None = None
        self.alerted_unreachable = False
        self.latest_ts = 0
        self.last_snapshot: int | None = None
        self.latest: dict[str, dict[str, Any]] = {}

    def event(self, ts: int, kind: str, detail: str = "", entity: tuple[str, Any] | None = None,
              alert: tuple[str, str] | None = None) -> None:
        """Record an event. An alert also notifies, snapshots the hub and writes to disk at once."""
        print(f"{datetime.fromtimestamp(ts).isoformat(timespec='seconds')} {kind} {detail}".rstrip(), flush=True)
        self.store.record_event(ts, kind, entity, detail or None)
        if alert:
            notify(alert[0], alert[1], self.ntfy_topic)
            self.snapshot(ts)
            self.store.flush(ts)

    def snapshot(self, ts: int) -> None:
        for endpoint, doc in self.latest.items():
            self.store.record_snapshot(ts, endpoint, json.dumps(doc, separators=(",", ":")).encode())
        if self.latest:
            self.last_snapshot = ts

    def close(self) -> None:
        now = int(time.time())
        self.event(now, "LOGGER_STOP")
        self.store.close(now)

    def poll(self) -> None:
        now = time.time()
        ts = int(now)
        for target, address in self.ping_targets:
            self.store.record_poll(ts, target, *ping(address))

        started = time.monotonic()
        docs: dict[str, dict[str, Any]] = {}
        try:
            for endpoint in REQUIRED_ENDPOINTS:
                docs[endpoint] = fetch(self.host, self.secret, f"{endpoint}/", self.timeout)
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            error = error_text(exc)
            self.store.record_poll(ts, "hub", False, None, error)
            self.fail_streak += 1
            if self.fail_since is None:
                self.fail_since = ts
            alert = None
            if not self.alerted_unreachable and ts - self.fail_since >= UNREACHABLE_ALERT_SECONDS:
                self.alerted_unreachable = True
                alert = ("Wiser hub unreachable", f"No response from the hub for {(ts - self.fail_since) // 60} min.")
            self.event(ts, "HUB_UNREACHABLE", f"streak={self.fail_streak} {error}", alert=alert)
            self.store.maybe_flush(ts)
            return
        self.store.record_poll(ts, "hub", True, round((time.monotonic() - started) * 1000), None)
        for endpoint in EXTRA_ENDPOINTS:
            try:
                docs[endpoint] = fetch(self.host, self.secret, f"{endpoint}/", self.timeout)
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                self.store.record_poll(ts, f"hub_{endpoint}", False, None, error_text(exc))
        domain = docs["domain"]
        self.latest, self.latest_ts = docs, ts
        record_hub(self.store, ts, docs)
        if self.fail_streak:
            streak, down_for = self.fail_streak, ts - (self.fail_since or ts)
            alerted, self.alerted_unreachable = self.alerted_unreachable, False
            self.fail_streak, self.fail_since = 0, None
            self.event(ts, "HUB_REACHABLE_AGAIN", f"after {streak} failed polls, {down_for}s",
                       alert=("Wiser hub back", f"The hub answers again after {down_for // 60} min.")
                       if alerted else None)

        self.check_reboot(ts, docs)

        self.check_channel(now, ts, domain)
        self.check_ufh(now, ts, domain)

        if self.last_snapshot is None or ts - self.last_snapshot >= SNAPSHOT_SECONDS:
            self.snapshot(ts)
        self.store.maybe_flush(ts)

    def poll_interval(self, normal: int, now: float) -> int:
        """FAST_POLL_SECONDS around a scheduled temperature change, else the normal interval.

        Uses the hub's own clock (System.LocalDateAndTime) from the last answer, moved on by the time since.
        """
        clock = ((self.latest.get("domain") or {}).get("System") or {}).get("LocalDateAndTime") or {}
        day, hhmm = clock.get("Day"), clock.get("Time")
        if day not in DAYS or not isinstance(hhmm, int):
            return normal
        current = week_minute(day, hhmm) + int(now - self.latest_ts) // 60
        for change in schedule_changes(self.latest.get("schedules") or {}):
            offset = (current - change + WEEK_MINUTES // 2) % WEEK_MINUTES - WEEK_MINUTES // 2
            if -FAST_POLL_BEFORE_MINUTES <= offset <= FAST_POLL_AFTER_MINUTES:
                return FAST_POLL_SECONDS
        return normal

    def check_reboot(self, ts: int, docs: dict[str, dict[str, Any]]) -> None:
        """The hub's uptime (status/) going down is a reboot; without status/, its since-boot TCP counter."""
        status = docs.get("status") or {}
        uptime = status.get("uptime")
        tcp = (docs["network"].get("TcpStats_SinceBoot") or {}).get("SegmentsSent_Count")
        detail = None
        if isinstance(uptime, int):
            booted = datetime.fromtimestamp(ts - uptime).isoformat(timespec="seconds")
            if self.prev_uptime is None:
                self.event(ts, "HUB_BOOTED_AT", f"{booted} last reset reason {status.get('lastResetReason')}")
            elif uptime < self.prev_uptime:
                detail = f"uptime {self.prev_uptime}s -> {uptime}s, booted {booted}, reason {status.get('lastResetReason')}"
            self.prev_uptime = uptime
        elif tcp is not None and self.prev_tcp is not None and tcp < self.prev_tcp:
            detail = f"tcp_segments {self.prev_tcp} -> {tcp}"
        self.prev_tcp = tcp
        if detail:
            self.event(ts, "HUB_REBOOT_DETECTED", detail,
                       alert=("Wiser hub rebooted", "The hub restarted. Check whether heating resumed."))

    def check_channel(self, now: float, ts: int, domain: dict[str, Any]) -> None:
        """Channel demand but the boiler relay off for longer than cycling explains."""
        channel = (domain.get("HeatingChannel") or [{}])[0]
        demand = channel.get("PercentageDemand") or 0
        relay = channel.get("HeatingRelayState")
        if relay == "On" or demand == 0:
            if self.in_stall:
                off_for = int(now - self.relay_off_since) if self.relay_off_since is not None else 0
                self.event(ts, "STALL_CLEARED", f"relay={relay} demand={demand} after {off_for}s",
                           entity=("HeatingChannel", channel.get("id")),
                           alert=("Wiser heating stall cleared", f"Relay {relay}, demand {demand}%."))
            self.relay_off_since = None
            self.in_stall = False
        elif self.relay_off_since is None or demand > self.prev_demand:
            # Off with demand, or demand just rose: the relay may wait for the next cycle start.
            self.relay_off_since = now
        self.prev_demand = demand
        if self.in_stall or self.relay_off_since is None:
            return
        off_for = int(now - self.relay_off_since)
        threshold = max(MIN_STALL_SECONDS, cycle_seconds(domain) + STALL_GRACE_SECONDS)
        if off_for > threshold:
            self.in_stall = True
            self.event(ts, "STALL_DETECTED",
                       f"demand={demand}% relay Off for {off_for}s (threshold {threshold}s) "
                       f"DemandOnOffOutput={channel.get('DemandOnOffOutput')}",
                       entity=("HeatingChannel", channel.get("id")),
                       alert=("Wiser heating STALL",
                              f"{demand}% demand but boiler relay off for {off_for // 60} min. "
                              "Check the hub LEDs and app now, before touching anything."))

    def check_ufh(self, now: float, ts: int, domain: dict[str, Any]) -> None:
        """A UFH room calling for heat whose temperature does not rise."""
        channel = (domain.get("HeatingChannel") or [{}])[0]
        ufh = {u.get("id"): u for u in domain.get("UnderFloorHeating") or []}
        for room in domain.get("Room") or []:
            if not room.get("UnderFloorHeatingId"):
                continue
            rid, name = room.get("id"), room.get("Name")
            demand = room.get("PercentageDemand") or 0
            temp = room.get("CalculatedTemperature")
            valid = isinstance(temp, int) and temp > -1000
            window = self.ufh_window.get(rid)
            if demand < UFH_DEMAND_MIN or not valid or window is None or temp >= window[1] + UFH_MIN_RISE:
                if rid in self.ufh_stalled:
                    self.event(ts, "UFH_STALL_CLEARED", f"room={name!r} demand={demand}% temp={temp}",
                               entity=("Room", rid),
                               alert=("Wiser underfloor stall cleared",
                                      f"{name}: demand {demand}%, temperature {temp / 10 if valid else '?'} C."))
                    self.ufh_stalled.discard(rid)
                if demand >= UFH_DEMAND_MIN and valid:
                    self.ufh_window[rid] = (now, temp)
                else:
                    self.ufh_window.pop(rid, None)
                continue
            since, start_temp = window
            if rid not in self.ufh_stalled and now - since >= UFH_STALL_SECONDS:
                self.ufh_stalled.add(rid)
                controller = ufh.get(room.get("UnderFloorHeatingId")) or {}
                relays = {r.get("id"): r.get("DemandPercentage") for r in controller.get("Relays") or []}
                self.event(ts, "UFH_STALL_DETECTED",
                           f"room={name!r} demand>={UFH_DEMAND_MIN}% for {int(now - since) // 60} min, "
                           f"temp {start_temp} -> {temp} (tenths), setpoint={room.get('CurrentSetPoint')} "
                           f"ufh_relay_demand={relays} channel_relay={channel.get('HeatingRelayState')} "
                           f"interlock={controller.get('InterlockActive')}",
                           entity=("Room", rid),
                           alert=("Wiser UNDERFLOOR STALL",
                                  f"{name} has called for heat for {int(now - since) // 60} min but is not "
                                  f"warming ({temp / 10} C, target {(room.get('CurrentSetPoint') or 0) / 10} C). "
                                  "Check the UFH controller LEDs and pump before touching anything."))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--interval", type=int, default=60,
                        help="seconds between polls (FAST_POLL_SECONDS around scheduled changes)")
    parser.add_argument("--once", action="store_true", help="poll once and exit")
    args = parser.parse_args()

    env = load_env()
    host, secret, router = env.get("WISER_HOST"), env.get("WISER_SECRET"), env.get("WISER_ROUTER")
    if not host or not secret or not router:
        print("WISER_HOST, WISER_SECRET and WISER_ROUTER must be set in the settings file", file=sys.stderr)
        return 2

    log_dir = Path(env.get("WISER_LOG_DIR") or DEFAULT_LOG_DIR)
    logger = StallLogger(host, secret, float(env.get("WISER_REQUEST_TIMEOUT_SECONDS", 8)),
                         env.get("WISER_NTFY_TOPIC") or None, log_dir, router)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    logger.event(int(time.time()), "LOGGER_START",
                 f"host={host} interval={args.interval}s db={log_dir / DB_NAME} pings={logger.ping_targets}")
    try:
        while True:
            started = time.monotonic()
            try:
                logger.poll()
            except Exception as exc:  # never let one bad poll kill an overnight capture
                logger.event(int(time.time()), "LOGGER_ERROR", repr(exc))
            if args.once:
                return 0
            interval = logger.poll_interval(args.interval, time.time())
            time.sleep(max(1.0, interval - (time.monotonic() - started)))
    finally:
        logger.close()


if __name__ == "__main__":
    raise SystemExit(main())
