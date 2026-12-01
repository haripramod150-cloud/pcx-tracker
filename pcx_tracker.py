#!/usr/bin/env python3
"""
pcx_tracker.py (GitHub Actions edition) – Monitor BookMyShow for DOOMSDAY on PCX
screens at Prasads Multiplex Hyderabad (PRHN).
"""

import base64
import html
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

# ─── Configuration (from GitHub Secrets / env vars) ──────────────────────────
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("CHAT_ID", "").strip()
PROXY_URL = os.getenv("PROXY_URL", "").strip()

VENUE_CODE = "PRHN"
VENUE_SLUG = "prasads-multiplex-hyderabad"
CITY_CODE = "HYD"
MOVIE_KEYWORD = os.getenv("MOVIE_KEYWORD", "DOOMSDAY").strip() or "DOOMSDAY"
SCREEN_KEYWORD = "PCX"

DAYS_AHEAD = 28
MIN_AVAILABLE_SEATS = int(os.getenv("MIN_AVAILABLE_SEATS", "421") or "421")  # strictly > 420 available seats

SEAT_LAYOUT_KEY = b"kYp3s6v9y$B&E)H+MbQeThWmZq4t7w!z"
SEAT_LAYOUT_IV = b"\x00" * 16
SEAT_LAYOUT_API = "https://services-in.bookmyshow.com/doTrans.aspx"

STATE_FILE = Path(__file__).parent / (os.getenv("STATE_FILE", "seen_pcx_shows.json").strip() or "seen_pcx_shows.json")

BMS_CINEMA_PAGE = (
    "https://in.bookmyshow.com/cinemas/{city_lower}/{venue_slug}"
    "/buytickets/{venue}/{date}"
)


# ─── State persistence ──────────────────────────────────────────────────────
def load_seen() -> set:
    if STATE_FILE.exists():
        try:
            return set(json.loads(STATE_FILE.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, TypeError):
            return set()
    return set()


def save_seen(seen: set) -> None:
    STATE_FILE.write_text(json.dumps(sorted(seen), indent=2), encoding="utf-8")


# ─── HTTP helpers (curl_cffi) ────────────────────────────────────────────────
IMPERSONATIONS = ["chrome120", "chrome131", "chrome124", "edge101", "safari17_0"]
_impersonation_idx = 0


def _session(impersonate: str | None = None, warm: bool = True):
    from curl_cffi.requests import Session
    global _impersonation_idx
    if impersonate is None:
        impersonate = IMPERSONATIONS[_impersonation_idx % len(IMPERSONATIONS)]
    s = Session(impersonate=impersonate)
    if PROXY_URL:
        s.proxies = {"http": PROXY_URL, "https": PROXY_URL}
    s.headers.update({
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-IN,en-US;q=0.9,en;q=0.8",
        "Referer": "https://in.bookmyshow.com/",
    })
    if warm:
        try:
            s.get("https://in.bookmyshow.com/explore/home/hyderabad", timeout=15)
        except Exception:
            pass
    return s


def _rotate_session():
    global _impersonation_idx
    _impersonation_idx = (_impersonation_idx + 1) % len(IMPERSONATIONS)
    imp = IMPERSONATIONS[_impersonation_idx]
    print(f"  [↻] Rotating session to impersonate='{imp}' and refreshing cookies …")
    return _session(impersonate=imp, warm=True)


def fetch_url(session, url: str, label: str = "") -> tuple[int, str | None]:
    try:
        resp = session.get(url, timeout=30, allow_redirects=True)
        return resp.status_code, resp.text
    except Exception as exc:
        print(f"  [!] fetch error ({label}): {exc}")
        return 0, None


# ─── Telegram ────────────────────────────────────────────────────────────────
def send_telegram(session, text: str) -> bool:
    if not BOT_TOKEN or not CHAT_ID:
        print("  [!] BOT_TOKEN or CHAT_ID not set — skipping Telegram send.")
        return False
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        resp = session.post(url, json=payload, timeout=15)
        ok = resp.json().get("ok", False)
        if not ok:
            print(f"  [!] Telegram API responded: {resp.text[:300]}")
        return ok
    except Exception as exc:
        print(f"  [!] Telegram send error: {exc}")
        return False


# ─── __INITIAL_STATE__ extraction & parsing ──────────────────────────────────
def extract_initial_state(page_html: str) -> dict | None:
    marker = "window.__INITIAL_STATE__ = "
    idx = page_html.find(marker)
    if idx < 0:
        return None
    start = idx + len(marker)
    try:
        obj, _ = json.JSONDecoder().raw_decode(page_html, start)
        return obj
    except (json.JSONDecodeError, ValueError):
        return None


def parse_pcx_shows(state: dict, date_str: str) -> list[dict]:
    results: list[dict] = []
    queries = state.get("venueShowtimesFunctionalApi", {}).get("queries", {})
    query_keys = list(dict.fromkeys(
        [f"getShowtimesByVenue-{VENUE_CODE}-{date_str}"]
        + [k for k in queries if k.startswith("getShowtimesByVenue")]
    ))

    for qk in query_keys:
        query_data = queries.get(qk)
        if not isinstance(query_data, dict):
            continue
        data = query_data.get("data", {})
        if not isinstance(data, dict):
            continue
        events = data.get("showDetailsTransformed", data).get("Event", [])

        for event in events:
            if not isinstance(event, dict):
                continue
            event_title = event.get("EventTitle", "")
            for child in event.get("ChildEvents", []):
                if not isinstance(child, dict):
                    continue
                event_name = child.get("EventName", event_title)
                event_code = child.get("EventCode", "")
                event_dimension = child.get("EventDimension", "")
                movie_match = (
                    MOVIE_KEYWORD.upper() in event_title.upper()
                    or MOVIE_KEYWORD.upper() in event_name.upper()
                )
                for st in child.get("ShowTimes", []):
                    if not isinstance(st, dict):
                        continue
                    attributes = st.get("Attributes", "")
                    if movie_match and SCREEN_KEYWORD.upper() in attributes.upper():
                        results.append({
                            "movie_name": event_name or event_title,
                            "event_code": event_code,
                            "event_dimension": event_dimension,
                            "screen": attributes,
                            "session_id": str(st.get("SessionId", "")),
                            "showtime": st.get("ShowTime", ""),
                            "show_datetime": st.get("ShowDateTime", ""),
                            "show_date": date_str,
                            "min_price": st.get("MinPrice", ""),
                            "avail_status": str(st.get("AvailStatus", "")),
                        })

    if not results:
        _recursive_find(state, MOVIE_KEYWORD, SCREEN_KEYWORD, results, date_str)
    return results


def _recursive_find(obj: Any, movie_kw: str, screen_kw: str,
                    results: list[dict], date_str: str, ctx: dict | None = None):
    if ctx is None:
        ctx = {}
    if isinstance(obj, dict):
        new_ctx = dict(ctx)
        for key in ("EventTitle", "EventName", "movieName", "name", "title", "eventTitle", "eventName"):
            if key in obj and isinstance(obj[key], str) and movie_kw.upper() in obj[key].upper():
                new_ctx["movie_name"] = obj[key]
                for ek in ("EventCode", "eventCode", "code"):
                    if ek in obj:
                        new_ctx["event_code"] = str(obj[ek])
        for key in ("Attributes", "ScreenName", "screenName", "CategoryName", "screenClass", "attrName", "Experience", "screenType"):
            val = obj.get(key, "")
            if isinstance(val, str) and screen_kw.upper() in val.upper():
                new_ctx["screen"] = val
        for key in ("SessionId", "sessionId", "ShowTimeId"):
            if key in obj:
                new_ctx["session_id"] = str(obj[key])
        for key in ("ShowTime", "showTime", "ShowTimeDisplay"):
            if key in obj:
                new_ctx["showtime"] = obj[key]
        if "movie_name" in new_ctx and "screen" in new_ctx and ("session_id" in new_ctx or "showtime" in new_ctx):
            new_ctx.setdefault("show_date", date_str)
            results.append(dict(new_ctx))
        for v in obj.values():
            _recursive_find(v, movie_kw, screen_kw, results, date_str, new_ctx)
    elif isinstance(obj, list):
        for item in obj:
            _recursive_find(item, movie_kw, screen_kw, results, date_str, ctx)


# ─── Seat-layout availability check ──────────────────────────────────────────
def _decrypt_seat_data(str_data: str) -> str:
    raw = base64.b64decode(str_data)
    cipher = Cipher(algorithms.AES(SEAT_LAYOUT_KEY), modes.CBC(SEAT_LAYOUT_IV))
    dec = cipher.decryptor()
    padded = dec.update(raw) + dec.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return (unpadder.update(padded) + unpadder.finalize()).decode("utf-8")


def fetch_available_seats(session, venue_code: str, session_id: str) -> int | None:
    if not session_id:
        return None
    try:
        resp = session.post(
            SEAT_LAYOUT_API,
            data={
                "strAppCode": "WEBV2",
                "lngTransactionIdentifier": "0",
                "strCommand": "GETSEATLAYOUT",
                "strVenueCode": venue_code,
                "strParam1": str(session_id),
                "strParam2": "WEB",
                "strParam5": "Y",
                "strParam6": "",
                "strParam7": "N",
                "strFormat": "json",
            },
            headers={"Origin": "https://in.bookmyshow.com", "Referer": "https://in.bookmyshow.com/"},
            timeout=20,
        )
        if resp.status_code != 200:
            return None
        bms = resp.json().get("BookMyShow", {})
        if bms.get("blnSuccess") != "true" or not bms.get("strData"):
            return None
        parts = _decrypt_seat_data(bms["strData"]).split("||")
        if len(parts) < 2:
            return None
        available = 0
        for row in parts[1].split("|"):
            if not row:
                continue
            for seat in row.split(":")[2:]:
                token = seat.split("+")[0]
                if len(token) >= 2 and token[1] in ("1", "4"):
                    available += 1
        return available
    except Exception as exc:
        print(f"  [!] Seat layout error (SID={session_id}): {exc}")
        return None


# ─── URL & Alert helpers ─────────────────────────────────────────────────────
def seat_layout_url(event_code: str, venue: str, session_id: str, date: str) -> str:
    return f"https://in.bookmyshow.com/movies/{CITY_CODE}/seat-layout/{event_code}/{venue}/{session_id}/{date}"


def fallback_url(venue: str, date: str) -> str:
    return f"https://in.bookmyshow.com/cinemas/{CITY_CODE.lower()}/{VENUE_SLUG}/buytickets/{venue}/{date}"


def cinema_page_url(date_str: str) -> str:
    return BMS_CINEMA_PAGE.format(
        city_lower=CITY_CODE.lower(), venue_slug=VENUE_SLUG, venue=VENUE_CODE, date=date_str
    )


def show_key(show: dict) -> str:
    return "|".join([
        show.get("movie_name", ""),
        show.get("screen", ""),
        show.get("session_id", show.get("showtime", "")),
        show.get("show_date", ""),
    ])


def format_alert(show: dict, url: str) -> str:
    lines = [
        "🎬 <b>PCX Show Found!</b>",
        "",
        f"<b>Movie:</b> {html.escape(show.get('movie_name', MOVIE_KEYWORD))}",
        f"<b>Screen:</b> {html.escape(show.get('screen', SCREEN_KEYWORD))}",
        f"<b>Date:</b> {html.escape(show.get('show_date', '—'))}",
        f"<b>Time:</b> {html.escape(show.get('showtime', '—'))}",
    ]
    if show.get("available_seats") is not None:
        lines.append(f"<b>Available Seats:</b> {show['available_seats']}")
    if show.get("event_dimension"):
        lines.append(f"<b>Format:</b> {html.escape(show['event_dimension'])}")
    if show.get("min_price"):
        lines.append(f"<b>From:</b> ₹{html.escape(show['min_price'])}")
    lines += ["", f'🔗 <a href="{url}">Book Now</a>']
    return "\n".join(lines)


def date_range() -> list[str]:
    today = datetime.now()
    return [(today + timedelta(days=d)).strftime("%Y%m%d") for d in range(DAYS_AHEAD + 1)]


# ─── Single check cycle ──────────────────────────────────────────────────────
def run_check(session, seen: set) -> set:
    dates = date_range()
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Checking {len(dates)} dates ({dates[0]} → {dates[-1]}) …")

    status_counts: dict[str, int] = {}
    new_shows: list[dict] = []
    consecutive_403 = 0

    for date_str in dates:
        url = cinema_page_url(date_str)
        code, body = fetch_url(session, url, label=f"PAGE {date_str}")
        if code == 403:
            session = _rotate_session()
            time.sleep(random.uniform(1.5, 3.0))
            code, body = fetch_url(session, url, label=f"PAGE {date_str} (retry)")

        status_label = f"HTTP {code}" if code else "ERROR"
        status_counts[status_label] = status_counts.get(status_label, 0) + 1

        if code == 200 and body:
            consecutive_403 = 0
            state = extract_initial_state(body)
            if state:
                for s in parse_pcx_shows(state, date_str):
                    sk = show_key(s)
                    if sk in seen:
                        continue
                    avail_seats = fetch_available_seats(session, VENUE_CODE, s.get("session_id", ""))
                    if avail_seats is not None and avail_seats >= MIN_AVAILABLE_SEATS:
                        s["available_seats"] = avail_seats
                        new_shows.append(s)
                        seen.add(sk)
                    elif avail_seats is not None:
                        print(f"  ⊘ Skipping {s.get('movie_name')} @ {s.get('showtime')} ({date_str}): {avail_seats} seats (< {MIN_AVAILABLE_SEATS})")
        elif code == 403:
            consecutive_403 += 1
            if consecutive_403 >= 3:
                print("  [!!] 3 consecutive HTTP 403 responses — stopping cycle early.")
                break
        else:
            consecutive_403 = 0

        time.sleep(random.uniform(0.8, 1.6))

    print(f"Status counts: {json.dumps(status_counts)}")
    print(f"New shows found: {len(new_shows)}")

    for show in new_shows:
        ec, sid, d = show.get("event_code"), show.get("session_id"), show.get("show_date", "")
        url = seat_layout_url(ec, VENUE_CODE, sid, d) if (ec and sid and d) else fallback_url(VENUE_CODE, d)
        send_telegram(session, format_alert(show, url))
        time.sleep(0.5)

    return seen


def main():
    session = _session()
    seen = load_seen()
    print(f"Loaded {len(seen)} previously seen shows.")
    seen = run_check(session, seen)
    save_seen(seen)


if __name__ == "__main__":
    main()
