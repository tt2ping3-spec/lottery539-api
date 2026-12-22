#!/usr/bin/env python3
"""今彩539 API — clean-room reimplementation of the public 539 endpoints
from the uploaded Manus bundle.

Deliberately excludes the original bundle's OAuth, admin metrics,
storage proxy and Google Drive proxy routes: those need Manus secrets /
a database and are not safe to expose as a public API.

Stdlib only. Run:  python3 server.py   (PORT/HOST env optional)
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

TAIPEI = ZoneInfo("Asia/Taipei")
BASE = Path(__file__).resolve().parent
CACHE_FILE = BASE / "cache.json"
HISTORY_FILE = BASE / "history.json"
UA = "Mozilla/5.0 (compatible; Lottery539App/1.0)"

LOTTERY_COM_URL = "https://www.lottery.com.tw/l539?c=list"
LOTTO8_URL = "https://www.lotto-8.com/listlto539bbk.asp"
WINGCHAN_URL = "https://apps.wingchan.net/android/539/xml/latest_v2.xml"

# App version config served at /api/app/version for in-app update prompts.
APP_VERSION = {
    "latestVersionCode": 47,
    "latestVersionName": "1.2.1",
    "minimumVersionCode": 45,
    "updateUrl": "https://play.google.com/store/apps/details?id=com.lottery539.app",
    "message": "組合查詢分組顯示、頻率 ALL、未開獎資料擋門與穩定性改善",
}

# App announcement served at /api/app/announcement; the app shows it as a
# popup on launch. To publish: set active True, bump id, edit title/body
# (optional url adds a link button), then deploy. Users who tapped 知道了
# won't see the same id again. (boss requested 2026-12-20, replacing the
# in-app version comparison.)
ANNOUNCEMENT = {
    "id": 2,
    "active": True,
    "title": "公告",
    "body": "開發者感謝您對APP的支持與使用，本APP目前已更新至V48版本，若你並非使用此版本可能造成開獎資料無法更新，建議您請至商店更新使用，謝謝。",
    "url": "https://play.google.com/store/apps/details?id=com.lottery539.app",
    "updatedAt": "2026-12-22",
}

# Per-IP rate limit: at most RATE_LIMIT requests per RATE_WINDOW seconds
# on /api/* (health checks exempt so Render probes never trip it).
RATE_LIMIT = 60
RATE_WINDOW = 60
_rate_hits = {}
_rate_lock = threading.Lock()


def rate_limited(ip):
    now = time.time()
    with _rate_lock:
        hits = [t for t in _rate_hits.get(ip, []) if now - t < RATE_WINDOW]
        if len(hits) >= RATE_LIMIT:
            _rate_hits[ip] = hits
            return True
        hits.append(now)
        _rate_hits[ip] = hits
        return False


def fetch(url, accept="text/html,application/xhtml+xml"):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept})
    with urllib.request.urlopen(req, timeout=12) as resp:
        return resp.read().decode("utf-8", "replace")


def strip_tags(html):
    text = re.sub(r"<script[\s\S]*?</script>", " ", html, flags=re.I)
    text = re.sub(r"<style[\s\S]*?</style>", " ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = text.replace("&nbsp;", " ").replace("&#160;", " ").replace("&amp;", "&")
    return re.sub(r"\s+", " ", text)


def valid_numbers(numbers):
    return (
        len(numbers) == 5
        and len(set(numbers)) == 5
        and all(isinstance(n, int) and 1 <= n <= 39 for n in numbers)
    )


def parse_lottery_com(html):
    text = strip_tags(html)
    pattern = re.compile(
        r"(\d{3})/(\d{1,2})/(\d{1,2})\s*(\d{9})\s*頭獎\s*[:：]\s*(\d+)\s*([0-3]\d(?:\s*[0-3]\d){4})"
    )
    by_date = {}
    for roc, month, day, issue, head_count, raw in pattern.findall(text):
        numbers = [int(n) for n in re.findall(r"\d{2}", raw)]
        if not valid_numbers(numbers):
            continue
        date = f"{int(roc) + 1911}/{int(month):02d}/{int(day):02d}"
        by_date[date] = {
            "issue": issue,
            "date": date,
            "numbers": sorted(numbers),
            "head": {"amount": 8000000, "count": int(head_count)},
        }
    return sorted(by_date.values(), key=lambda d: d["date"], reverse=True)


def plausible_draw(draw, now=None):
    """Reject future / not-yet-drawn / Sunday entries.

    2026-12-15 incident: pilio page layout change made the parser read
    calendar-grid numbers as draws (12/15: 06-10, 12/16: 21-25,
    Sunday 12/13: 21-25) before those draws existed.
    """
    try:
        d = datetime.strptime(draw["date"], "%Y/%m/%d").date()
    except Exception:
        return False
    # Note: Lunar New Year period has Sunday draws, so no weekday filter.
    expected = datetime.strptime(expected_draw_date(now), "%Y/%m/%d").date()
    return d <= expected




def parse_lotto8(html):
    """樂透雲 lotto-8.com recent draws (boss approved third source 2026-12-16;
    updates faster than lottery.com.tw on draw night).
    Rows are date + weekday + five comma-separated numbers; no issue/head,
    richer sources fill those in on merge. Future dates are filtered by
    plausible_draw in Store.refresh."""
    text = re.sub(r"<script[\s\S]*?</script>", " ", html, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text).replace("&nbsp;", " ")
    text = re.sub(r"\s+", " ", text)
    pat = re.compile(
        r"(\d{4})\s+(\d{1,2})/(\d{1,2})\s*\([一二三四五六日]\)\s*"
        r"(\d{2})\s*,\s*(\d{2})\s*,\s*(\d{2})\s*,\s*(\d{2})\s*,\s*(\d{2})"
    )
    draws = []
    for year, month, day, *nums in pat.findall(text):
        numbers = [int(n) for n in nums]
        if valid_numbers(numbers):
            draws.append({
                "date": f"{year}/{int(month):02d}/{int(day):02d}",
                "numbers": sorted(numbers),
            })
    return draws


def parse_wingchan(xml):
    """台灣樂透今 App 公開 XML（boss 核准第四來源 2026-12-20）。
    <dw><dd>期別|日期</dd><b>五碼</b><sb>開出順序</sb><w>頭獎注數|...</w>
    只接受期別+日期+五碼完整者；未來日期由 plausible_draw 擋門。"""
    draws = []
    pat = re.compile(
        r"<dd>(\d{9})\|(\d{4})-(\d{2})-(\d{2})</dd>\s*"
        r"<b>(\d{1,2})\|(\d{1,2})\|(\d{1,2})\|(\d{1,2})\|(\d{1,2})</b>"
        r"(?:\s*<sb>[^<]*</sb>)?(?:\s*<w>(\d+)\|[^<]*</w>)?"
    )
    for issue, year, month, day, *rest in pat.findall(xml):
        numbers = [int(n) for n in rest[:5]]
        if not valid_numbers(numbers):
            continue
        draw = {
            "issue": issue,
            "date": f"{year}/{month}/{day}",
            "numbers": sorted(numbers),
        }
        if rest[5]:
            draw["head"] = {"amount": 8000000, "count": int(rest[5])}
        draws.append(draw)
    return draws




def expected_draw_date(now=None):
    now = now or datetime.now(TAIPEI)
    candidate = now.date()
    if (now.hour, now.minute) < (20, 30):
        candidate -= timedelta(days=1)
    while candidate.weekday() == 6:  # Sunday: no 539 draw
        candidate -= timedelta(days=1)
    return candidate.strftime("%Y/%m/%d")


# --- Expo push notifications (boss 2026-12-22) ---
# App registers its Expo push token when the user enables 開獎通知.
# When refresh() first sees a new latest draw date, push the numbers to
# every registered token via Expo's push service. Tokens live in memory
# plus a local file; Render's filesystem is ephemeral, so the app
# re-registers on every launch while the toggle is on.
PUSH_TOKENS_FILE = BASE / "push_tokens.json"
EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"
_push_lock = threading.Lock()
_push_tokens = set()
try:
    _push_tokens = set(json.loads(PUSH_TOKENS_FILE.read_text("utf-8")))
except Exception:
    pass
_last_pushed_date = None


def _save_push_tokens():
    try:
        PUSH_TOKENS_FILE.write_text(json.dumps(sorted(_push_tokens)), "utf-8")
    except Exception:
        pass


def register_push_token(token):
    if not isinstance(token, str) or not re.fullmatch(r"ExponentPushToken\[[A-Za-z0-9_-]+\]", token):
        return False
    with _push_lock:
        _push_tokens.add(token)
        _save_push_tokens()
    return True


def unregister_push_token(token):
    with _push_lock:
        _push_tokens.discard(token)
        _save_push_tokens()
    return True


def send_draw_push(draw):
    """Push the new draw to all registered tokens (background thread)."""
    global _last_pushed_date
    with _push_lock:
        if _last_pushed_date == draw["date"]:
            return
        _last_pushed_date = draw["date"]
        tokens = sorted(_push_tokens)
    if not tokens:
        return
    numbers = "、".join(f"{n:02d}" for n in draw["numbers"])
    messages = [
        {
            "to": token,
            "title": f"今彩539 開獎：{numbers}",
            "body": "打開 App 看開獎結果與對獎。",
            "data": {"type": "draw-result", "date": draw["date"]},
            "channelId": "draw-result",
        }
        for token in tokens
    ]
    # Expo accepts up to 100 messages per request.
    for i in range(0, len(messages), 100):
        chunk = messages[i:i + 100]
        try:
            req = urllib.request.Request(
                EXPO_PUSH_URL,
                data=json.dumps(chunk).encode("utf-8"),
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                result = json.loads(resp.read().decode("utf-8"))
            # Drop tokens Expo reports as no longer registered.
            dead = [
                chunk[j]["to"]
                for j, ticket in enumerate(result.get("data", []))
                if ticket.get("status") == "error"
                and ticket.get("details", {}).get("error") == "DeviceNotRegistered"
            ]
            if dead:
                with _push_lock:
                    for token in dead:
                        _push_tokens.discard(token)
                    _save_push_tokens()
        except Exception as exc:  # noqa: BLE001 - push must never break the API
            print(f"[539] push send failed: {exc}")



class Store:
    def __init__(self):
        self.lock = threading.Lock()
        self.draws = []
        self.source = "cache"
        self.updated_at = 0
        self.error = None
        try:
            data = json.loads(CACHE_FILE.read_text("utf-8"))
            self.draws = data.get("draws", [])
            self.updated_at = data.get("updatedAt", 0) / 1000
            self.source = data.get("source", "cache")
        except Exception:
            pass
        # Bundled history (2025/01/01 onward, boss request 2026-12-15):
        # merge under cache so fresher records win per date.
        try:
            hist = json.loads(HISTORY_FILE.read_text("utf-8")).get("draws", [])
            merged = {d["date"]: d for d in hist if plausible_draw(d)}
            for d in self.draws:
                if plausible_draw(d):
                    merged[d["date"]] = {**merged.get(d["date"], {}), **d}
            self.draws = sorted(merged.values(), key=lambda d: d["date"], reverse=True)
        except Exception:
            pass

    def refresh(self, force=False):
        with self.lock:
            fresh_enough = time.time() - self.updated_at < 600
            latest_ok = self.draws and self.draws[0]["date"] == expected_draw_date()
            if not force and fresh_enough and latest_ok:
                return
            candidates, errors = [], []
            for name, fn in [
                ("wingchan.net", lambda: parse_wingchan(fetch(WINGCHAN_URL))),
                ("lottery.com.tw", lambda: parse_lottery_com(fetch(LOTTERY_COM_URL))),
                ("lotto-8.com", lambda: parse_lotto8(fetch(LOTTO8_URL))),
            ]:
                try:
                    draws = fn()
                    if draws:
                        candidates.append((name, draws))
                    else:
                        errors.append(f"{name}: no valid draws")
                except Exception as exc:  # noqa: BLE001 - report per-source
                    errors.append(f"{name}: {exc}")
            if not candidates:
                self.error = "; ".join(errors)
                return
            # Merge every source; richer records (issue/head) win per date.
            # Drop implausible entries (future/Sunday) from every source
            # and from the existing cache.
            candidates = [
                (name, [d for d in draws if plausible_draw(d)])
                for name, draws in candidates
            ]
            candidates = [(n, d) for n, d in candidates if d]
            if not candidates:
                self.error = "; ".join(errors) or "no plausible draws"
                return
            previous_latest_date = self.draws[0]["date"] if self.draws else None
            merged = {d["date"]: d for d in self.draws if plausible_draw(d)}
            for _name, draws in reversed(candidates):
                for draw in draws:
                    prev = merged.get(draw["date"], {})
                    merged[draw["date"]] = {**prev, **{k: v for k, v in draw.items() if v}}
            self.draws = sorted(merged.values(), key=lambda d: d["date"], reverse=True)
            # Issue sanity (2026-12-22): wingchan once published the
            # previous issue number for a new draw (115000306 repeated
            # for 2026-12-21, correct 115000307) and the merge let the
            # first source win. Walk chronologically; an issue that does
            # not increase is replaced by another source's issue for the
            # same date when that one increases, else previous + 1.
            alt_issues = {}
            for _name, draws in candidates:
                for draw in draws:
                    if draw.get("issue"):
                        alt_issues.setdefault(draw["date"], []).append(draw["issue"])
            prev_issue = None
            for draw in reversed(self.draws):
                issue = draw.get("issue")
                try:
                    issue_int = int(issue) if issue else None
                except (TypeError, ValueError):
                    issue_int = None
                if prev_issue is not None and (issue_int is None or issue_int <= prev_issue):
                    fixed = None
                    for alt in alt_issues.get(draw["date"], []):
                        try:
                            if int(alt) > prev_issue:
                                fixed = int(alt)
                                break
                        except (TypeError, ValueError):
                            continue
                    issue_int = fixed if fixed is not None else prev_issue + 1
                    draw["issue"] = str(issue_int)
                if issue_int is not None:
                    prev_issue = issue_int
            self.source = candidates[0][0]
            self.updated_at = time.time()
            self.error = "; ".join(errors) or None
            try:
                CACHE_FILE.write_text(
                    json.dumps(
                        {
                            "draws": self.draws,
                            "source": self.source,
                            "updatedAt": int(self.updated_at * 1000),
                        },
                        ensure_ascii=False,
                    ),
                    "utf-8",
                )
            except Exception:
                pass
            # New draw arrived: push it to registered app tokens.
            if self.draws and previous_latest_date and self.draws[0]["date"] > previous_latest_date:
                threading.Thread(target=send_draw_push, args=(dict(self.draws[0]),), daemon=True).start()


STORE = Store()


def as_strings(draws):
    return [
        {**d, "numbers": [f"{n:02d}" for n in d["numbers"]]} for d in draws
    ]


class Handler(BaseHTTPRequestHandler):
    server_version = "Lottery539/1.0"

    def log_message(self, fmt, *args):
        print(f"{self.address_string()} {fmt % args}")

    def send_json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Accept, Authorization")
        self.end_headers()

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path not in ("/api/push/register", "/api/push/unregister"):
            return self.send_json({"error": "not found"}, 404)
        ip = (self.headers.get("CF-Connecting-IP")
              or self.headers.get("X-Forwarded-For")
              or self.client_address[0])
        if rate_limited(ip.split(",")[0].strip()):
            return self.send_json({"error": "too many requests", "retryAfterSeconds": RATE_WINDOW}, 429)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(min(length, 4096)).decode("utf-8"))
            token = body.get("token")
        except Exception:
            return self.send_json({"error": "invalid body"}, 400)
        if path == "/api/push/register":
            if not register_push_token(token):
                return self.send_json({"error": "invalid token"}, 400)
            return self.send_json({"ok": True, "registered": len(_push_tokens)})
        unregister_push_token(token)
        return self.send_json({"ok": True, "registered": len(_push_tokens)})

    def do_GET(self):
        parsed = urlparse(self.path)
        path, query = parsed.path.rstrip("/") or "/", parse_qs(parsed.query)

        if path.startswith("/api/") and path != "/api/health":
            ip = (self.headers.get("CF-Connecting-IP")
                  or self.headers.get("X-Forwarded-For")
                  or self.client_address[0])
            ip = ip.split(",")[0].strip()
            if rate_limited(ip):
                return self.send_json(
                    {"error": "too many requests", "retryAfterSeconds": RATE_WINDOW},
                    429,
                )

        if path == "/":
            return self.send_json(
                {
                    "name": "今彩539 API",
                    "endpoints": [
                        "/api/health",
                        "/api/539/latest",
                        "/api/539/daily_cash",
                        "/api/539/draws_synced",
                        "/api/539/lottery_com",
                        "/api/draws?date=YYYY-MM-DD",
                        "/api/app/version",
                        "/api/app/announcement",
                    ],
                }
            )
        if path == "/api/app/version":
            return self.send_json(APP_VERSION)
        if path == "/api/app/announcement":
            return self.send_json(ANNOUNCEMENT)
        if path == "/api/health":
            return self.send_json({"ok": True, "timestamp": int(time.time() * 1000)})

        if path == "/api/539/lottery_com":
            try:
                draws, source = parse_lottery_com(fetch(LOTTERY_COM_URL)), "lottery.com.tw"
            except Exception as exc:  # noqa: BLE001
                return self.send_json({"error": str(exc)}, 502)
            draws = [d for d in draws if plausible_draw(d)]
            if not draws:
                return self.send_json({"error": f"{source} returned no valid 539 draws"}, 502)
            return self.send_json({"draws": as_strings(draws), "source": source})

        if path == "/api/draws":
            date = (query.get("date") or [""])[0]
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
                return self.send_json({"error": "date must use YYYY-MM-DD"}, 400)
            STORE.refresh()
            want = date.replace("-", "/")
            rows = [d for d in STORE.draws if d["date"] == want]
            return self.send_json(
                {
                    "success": bool(rows),
                    "data": [
                        {
                            "期別": d.get("issue"),
                            "開獎日期": d["date"].replace("/", "-"),
                            **{f"號碼{i+1}": str(n) for i, n in enumerate(d["numbers"])},
                        }
                        for d in rows
                    ],
                },
                200 if rows else 404,
            )

        if path in ("/api/539/latest", "/api/539/daily_cash", "/api/539/draws_synced"):
            STORE.refresh(force=query.get("refresh") == ["1"])
            if not STORE.draws:
                return self.send_json(
                    {"status": "syncing", "expectedDate": expected_draw_date(), "error": STORE.error},
                    503,
                )
            if path == "/api/539/daily_cash":
                return self.send_json({"draws": as_strings(STORE.draws), "source": STORE.source})
            if path == "/api/539/draws_synced":
                return self.send_json(
                    {
                        "draws": as_strings(STORE.draws),
                        "syncedAt": int(STORE.updated_at * 1000),
                        "source": STORE.source,
                    }
                )
            expected = expected_draw_date()
            latest = STORE.draws[0]
            draws = STORE.draws
            dates = (query.get("dates") or [""])[0]
            since = (query.get("since") or [""])[0].replace("-", "/")
            if dates:
                wanted = {d.strip().replace("-", "/") for d in dates.split(",")}
                draws = [d for d in draws if d["date"] in wanted]
            elif since:
                draws = [d for d in draws if d["date"] > since or d["date"] == latest["date"]]
            payload = {
                "latest": latest,
                "draws": draws,
                "source": STORE.source,
                "expectedDate": expected,
                "isCurrent": latest["date"] == expected,
                "updatedAt": int(STORE.updated_at * 1000),
                "syncStatus": "ok" if latest["date"] == expected else "syncing",
                "error": STORE.error,
            }
            if query.get("includeDates") == ["1"]:
                payload["availableDates"] = [d["date"] for d in STORE.draws]
            return self.send_json(payload, 200 if latest["date"] == expected else 503)

        return self.send_json({"error": "not found", "path": path}, 404)


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8539"))
    STORE.refresh()
    print(f"[539] listening on http://{host}:{port}  latest={STORE.draws[0] if STORE.draws else None}")
    ThreadingHTTPServer((host, port), Handler).serve_forever()
