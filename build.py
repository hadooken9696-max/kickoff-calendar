#!/usr/bin/env python3
"""Builds subscribable calendar feeds (.ics) of football kick-offs, with an alert at each kick-off.

Fixtures come from ESPN's free public scores feed. Run by GitHub Actions every 3 hours;
the files in docs/ are served by GitHub Pages. Standard library only.
"""
import json
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from itertools import groupby
from pathlib import Path
from zoneinfo import ZoneInfo

LEAGUES = [
    ("eng.1", "Premier League"),
    ("eng.2", "Championship"),
    ("eng.3", "League One"),
    ("eng.4", "League Two"),
    ("sco.1", "Scottish Premiership"),
    ("sco.2", "Scottish Championship"),
    ("esp.1", "La Liga"),
    ("esp.2", "La Liga 2"),
    ("ger.1", "Bundesliga"),
    ("ger.2", "2. Bundesliga"),
    ("ita.1", "Serie A"),
    ("ita.2", "Serie B"),
    ("fra.1", "Ligue 1"),
    ("por.1", "Primeira Liga"),
    ("ned.1", "Eredivisie"),
    ("bra.1", "Brasileirão Série A"),
    ("mex.1", "Liga MX"),
    ("usa.1", "MLS"),
]
NAMES = dict(LEAGUES)
DAYS_BACK, DAYS_AHEAD = 1, 14
OUT = Path(__file__).parent / "docs"
FEED = "https://site.api.espn.com/apis/site/v2/sports/soccer/{league}/scoreboard?dates={day}"


def fetch_day(league, day):
    url = FEED.format(league=league, day=day)
    # The feed briefly refuses (403/429) if asked too fast, so go gently and back off when it does.
    for wait in (0, 3, 10):
        time.sleep(wait + 0.15)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "kickoff-calendar/1.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return league, json.load(r).get("events", [])
        except Exception:
            pass
    return league, None


def parse_time(s):
    for fmt in ("%Y-%m-%dT%H:%MZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


def fetch_all():
    # The feed takes one day per request and groups games by US Eastern date.
    today = datetime.now(ZoneInfo("America/New_York")).date()
    days = [(today + timedelta(d)).strftime("%Y%m%d") for d in range(-DAYS_BACK, DAYS_AHEAD + 1)]
    jobs = [(lg, d) for lg, _ in LEAGUES for d in days]
    matches, failed = {}, set()
    with ThreadPoolExecutor(4) as pool:
        for league, events in pool.map(lambda j: fetch_day(*j), jobs):
            if events is None:
                failed.add(league)
                continue
            for e in events:
                status = e.get("status", {}).get("type", {}).get("name", "")
                if status in ("STATUS_POSTPONED", "STATUS_CANCELED", "STATUS_ABANDONED"):
                    continue
                start = parse_time(e.get("date", ""))
                if not start:
                    continue
                comp = (e.get("competitions") or [{}])[0]
                teams = {c.get("homeAway"): c.get("team", {}).get("displayName") for c in comp.get("competitors", [])}
                title = f"{teams['home']} vs {teams['away']}" if teams.get("home") and teams.get("away") else e.get("name", "Match")
                matches[e["id"]] = {
                    "id": e["id"], "league": league, "title": title, "start": start,
                    "venue": (comp.get("venue") or {}).get("fullName", ""),
                    "tbd": bool(comp.get("timeValid") is False),
                }
    return sorted(matches.values(), key=lambda m: (m["start"], m["league"])), failed


# ---- iCalendar writing ----

def esc(text):
    return text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def fold(line):
    """Lines longer than 75 bytes must be split, continuing with a space."""
    out, cur = [], b""
    for ch in line:
        b = ch.encode()
        if len(cur) + len(b) > 74:
            out.append(cur.decode())
            cur = b" "
        cur += b
    out.append(cur.decode())
    return "\r\n".join(out)


def ics_time(dt):
    return dt.strftime("%Y%m%dT%H%M%SZ")


def event(uid, start, summary, description, location=""):
    lines = [
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTAMP:{ics_time(datetime.now(timezone.utc))}",
        f"DTSTART:{ics_time(start)}",
        f"DTEND:{ics_time(start + timedelta(minutes=110))}",
        f"SUMMARY:{esc(summary)}",
        f"DESCRIPTION:{esc(description)}",
    ]
    if location:
        lines.append(f"LOCATION:{esc(location)}")
    lines += [
        "BEGIN:VALARM",
        "ACTION:DISPLAY",
        f"DESCRIPTION:{esc(summary)}",
        "TRIGGER:PT0S",
        "END:VALARM",
        "END:VEVENT",
    ]
    return lines


def calendar(name, events):
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//kickoff-calendar//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{esc(name)}",
        "X-WR-TIMEZONE:UTC",
        "REFRESH-INTERVAL;VALUE=DURATION:PT3H",
        "X-PUBLISHED-TTL:PT3H",
    ]
    for ev in events:
        lines += ev
    lines.append("END:VCALENDAR")
    return "\r\n".join(fold(l) for l in lines) + "\r\n"


def per_match(ms):
    return [event(f"espn-{m['id']}@kickoff-calendar", m["start"], f"⚽ {m['title']}",
                  NAMES[m["league"]] + (" (kick-off time not confirmed)" if m["tbd"] else ""), m["venue"])
            for m in ms]


def grouped(ms):
    """One event per kick-off time, so a busy Saturday 3pm is one alert instead of twenty."""
    out = []
    for start, group in groupby(ms, key=lambda m: m["start"]):
        group = list(group)
        if len(group) == 1:
            out += per_match(group)
            continue
        leagues = sorted({NAMES[m["league"]] for m in group})
        summary = f"⚽ {len(group)} kick-offs: " + ", ".join(leagues)
        desc = "\n".join(f"{m['title']} ({NAMES[m['league']]})" for m in group)
        out.append(event(f"slot-{ics_time(start)}@kickoff-calendar", start, summary, desc))
    return out


def main():
    matches, failed = fetch_all()
    if len(failed) == len(LEAGUES):
        sys.exit("Could not reach the fixtures feed; keeping the previous files.")

    # If a league couldn't be reached this run, keep its previous fixtures rather than wiping them.
    cache = OUT / "fixtures.json"
    if failed and cache.exists():
        old = json.loads(cache.read_text())
        for m in old:
            if m["league"] in failed:
                m["start"] = datetime.fromisoformat(m["start"])
                matches.append(m)
        matches.sort(key=lambda m: (m["start"], m["league"]))

    OUT.mkdir(exist_ok=True)
    (OUT / "all.ics").write_text(calendar("Kick-offs", grouped(matches)), encoding="utf-8")
    (OUT / "every-match.ics").write_text(calendar("Kick-offs (every match)", per_match(matches)), encoding="utf-8")
    for lid, name in LEAGUES:
        ms = [m for m in matches if m["league"] == lid]
        (OUT / f"{lid}.ics").write_text(calendar(f"⚽ {name}", per_match(ms)), encoding="utf-8")
    cache.write_text(json.dumps([{**m, "start": m["start"].isoformat()} for m in matches], ensure_ascii=False, indent=0))

    now = datetime.now(timezone.utc)
    upcoming = [m for m in matches if m["start"] > now]
    print(f"{len(matches)} matches ({len(upcoming)} upcoming) across {len(LEAGUES) - len(failed)} leagues."
          + (f" Unreachable: {', '.join(sorted(failed))}" if failed else ""))


if __name__ == "__main__":
    main()
