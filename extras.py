"""Read-only helpers around the gateway: firmware feed, schedules.

Everything here only READS (HTTP GET); nothing is ever written to a device.
Facts from Duotecno Studio (dt-gateway-api, firmware notes), 2026-12-02.
"""

from __future__ import annotations

import datetime as _dt
import re
from typing import Any

# Duotecno's public firmware feed (what Studio's Updates tab reads live).
FIRMWARE_FEED_URL = "http://www.duotecno-cloud.be/data/varia/firmwareUpdate.json"

# Schedule action codes (Studio schedule_read.py / firmware moods-sched-0).
SCHEDULE_ACTIONS = {
    "puls": "Pulse",
    "pton": "Program on",
    "ptoff": "Program off",
    "ton": "Timer on",
    "toff": "Timer off",
    "sun": "Comfort (sun)",
    "half_sun": "Day / eco (half sun)",
    "moon": "Night (moon)",
    "half_moon": "Away (half moon)",
    "off": "Off",
    "clock": "Alarm clock",
}
# "week" is a time regime the installer switches between, not a calendar week.
SCHEDULE_WEEKS = {"week1": "Normal", "week2": "Week 2", "week3": "Week 3", "holiday": "Holiday"}
_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def version_tuple(version: str | None) -> tuple[int, ...]:
    """Duotecno versions ("V66.14.12"): strip V, every field is HEX (as the
    old updater and Studio compare them)."""
    if not version:
        return ()
    fields = re.findall(r"[0-9A-Fa-f]+", str(version).lstrip("vV"))
    return tuple(int(f, 16) for f in fields)


def version_newer(latest: str | None, installed: str | None) -> bool:
    a, b = version_tuple(latest), version_tuple(installed)
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)) > b + (0,) * (width - len(b))


def platform_from_info(info: dict[str, Any]) -> str:
    """Studio fwPlatformFromHw: BCM2711 -> cm4s, BCM2837 -> cm3, BCM2835 ->
    cm3 when Qt 5.11, else rpi1; anything else cm3."""
    hw = str(info.get("hardware", ""))
    qt = str(info.get("qtVersion", ""))
    if "2711" in hw:
        return "cm4s"
    if "2837" in hw:
        return "cm3"
    if "2835" in hw:
        return "cm3" if qt.startswith("5.11") else "rpi1"
    return "cm3"


def pick_firmware(feed: dict[str, Any], info: dict[str, Any], beta: bool = False) -> dict[str, Any] | None:
    """Newest feed entry for this device's product, platform and channel."""
    product = str(info.get("productName", "")).strip().casefold()
    platform = platform_from_info(info)
    entries = [
        v for v in (feed.get("versions") or [])
        if str(v.get("productName", "")).strip().casefold() == product
        and bool(v.get("release")) == (not beta)
    ]
    exact = [v for v in entries if v.get("platform") == platform]
    pool = exact or [v for v in entries if not v.get("platform")]
    if not pool:
        return None
    return max(pool, key=lambda v: version_tuple(v.get("softwareVersion")))


def schedule_occurrences(
    items: list[dict[str, Any]],
    start: _dt.datetime,
    end: _dt.datetime,
    week: str = "week1",
) -> list[dict[str, Any]]:
    """Expand enabled schedule items of one regime into dated events.

    start/end are naive or aware local datetimes; results use start's tzinfo.
    """
    out: list[dict[str, Any]] = []
    day = start.date()
    while _dt.datetime.combine(day, _dt.time(), start.tzinfo) <= end:
        weekday = _DAYS[day.weekday()]
        for item in items:
            if not item.get("stateOnOff", True) or item.get("empty"):
                continue
            for ev in item.get("events") or []:
                if ev.get("week") != week or ev.get("day") != weekday:
                    continue
                try:
                    hh, mm = (int(x) for x in str(ev.get("time", "")).split(":")[:2])
                except ValueError:
                    continue
                when = _dt.datetime.combine(day, _dt.time(hh % 24, mm % 60), start.tzinfo)
                if start <= when < end:
                    out.append(
                        {
                            "start": when,
                            "unit": str(item.get("name", "")).strip(),
                            "node": item.get("nodeAddress"),
                            "unit_address": item.get("unitAddress"),
                            "type": item.get("type"),
                            "action": ev.get("action"),
                            "action_name": SCHEDULE_ACTIONS.get(ev.get("action"), str(ev.get("action"))),
                        }
                    )
        day += _dt.timedelta(days=1)
    return sorted(out, key=lambda e: e["start"])
