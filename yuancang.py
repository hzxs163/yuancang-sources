"""Yuancang (源仓) source crawler.

Pulls every 书源 (book source, category 1) and 订阅源 (subscription source,
category 3) from yuancang.cc, de-duplicates them, checks that each entry is a
valid Legado source and writes combined Legado-importable JSON lists.

Usage:
    python yuancang.py                    # full crawl
    python yuancang.py --limit 50         # only first 50 entries per category
    python yuancang.py --dry-run          # fetch but don't write outputs

Credentials (optional, read from env):
    YUANCANG_ACCOUNT / YUANCANG_PASSWORD  login instead of anonymous access
    YUANCANG_TOKEN                       existing access token (skips login)
"""

import argparse
import concurrent.futures
import hashlib
import json
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

BASE_URL = os.environ.get("YUANCANG_BASE_URL", "https://yuancang.cc")
API = BASE_URL + "/api/v1"
USER_AGENT = "yuancang-crawler/1.0 (+https://github.com/hzxs163/yuancang-sources)"

# category id on yuancang.cc -> (kind, output label)
CATEGORIES = {1: ("book", "书源"), 3: ("sub", "订阅源")}

NAME_FIELD = {"book": "bookSourceName", "sub": "sourceName"}
URL_FIELD = {"book": "bookSourceUrl", "sub": "sourceUrl"}
STATUS_FIELD = {"book": "bookSourceStatus", "sub": "sourceStatus"}

PAGE_SIZE = 100
WORKERS = 4
RETRIES = 6
TIMEOUT = 30

# The site allows 100 requests per 60s window (X-Ratelimit-Limit) and answers
# 429 with Retry-After once exhausted, so all requests share one limiter.
RATE_LIMIT = int(os.environ.get("YUANCANG_RATE_LIMIT", "90"))
RATE_WINDOW = 60

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "output")
OUT_FILES = {"book": os.path.join(OUT_DIR, "booksource.json"),
             "sub": os.path.join(OUT_DIR, "subscribe.json")}

# Legado reports an entry as unusable through these status values.
BAD_STATUS = {"失效", "已失效", "invalid", "disabled", "error"}


def log(msg):
    print(f"[{datetime.now(timezone.utc).strftime('%H:%M:%S')}] {msg}", flush=True)


def entry_key(kind, entry):
    """Identity used for de-duplication: source type + url + name."""
    if not isinstance(entry, dict):
        return None
    url = str(entry.get(URL_FIELD[kind]) or "").strip().rstrip("/").lower()
    name = str(entry.get(NAME_FIELD[kind]) or "").strip()
    if not url and not name:
        return None
    return f"{kind}|{url}|{name}"


def content_hash(entry):
    canon = json.dumps(entry, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()[:16]


def validate_entry(kind, entry):
    """Return (score, reasons). score 2 = valid, 1 = suspicious, 0 = invalid."""
    reasons = []
    hard = False
    if not isinstance(entry, dict):
        return 0, ["not an object"]
    url = entry.get(URL_FIELD[kind])
    name = entry.get(NAME_FIELD[kind])
    if not url or not isinstance(url, str):
        reasons.append(f"missing {URL_FIELD[kind]}")
        hard = True
    elif not re.match(r"^https?://", url):
        reasons.append(f"bad url scheme: {url[:40]}")
        hard = True
    if not name or not isinstance(name, str):
        reasons.append(f"missing {NAME_FIELD[kind]}")
        hard = True
    status = str(entry.get(STATUS_FIELD[kind]) or "").strip().lower()
    if status in BAD_STATUS:
        reasons.append(f"status={status}")
        hard = True
    if kind == "book" and not entry.get("searchUrl") and not entry.get("exploreUrl"):
        reasons.append("no searchUrl/exploreUrl")
    if kind == "book" and not entry.get("ruleSearch") and not entry.get("ruleExplore"):
        reasons.append("no search/explore rules")
    if not reasons:
        return 2, []
    return (0 if hard else 1), reasons


def parse_content(content):
    """Content is a JSON string holding a list of entries (or a single object)."""
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        return None, "unparseable json"
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return None, "unexpected content type"
    return [e for e in data if isinstance(e, dict)], None


class RateLimiter:
    """Sliding-window limiter shared by every request of the crawl."""

    def __init__(self, limit, window):
        self.limit = limit
        self.window = window
        self.stamps = []
        self.lock = threading.Lock()
        self.paused_until = 0.0

    def acquire(self):
        while True:
            with self.lock:
                now = time.monotonic()
                if now >= self.paused_until:
                    cutoff = now - self.window
                    self.stamps = [t for t in self.stamps if t > cutoff]
                    if len(self.stamps) < self.limit:
                        self.stamps.append(now)
                        return
                    wait = self.stamps[0] - cutoff
                else:
                    wait = self.paused_until - now
            time.sleep(max(0.05, min(wait, 5)) + random.random() * 0.05)

    def pause(self, seconds):
        with self.lock:
            self.paused_until = max(self.paused_until, time.monotonic() + seconds)


class Client:
    limiter = RateLimiter(RATE_LIMIT, RATE_WINDOW)

    def __init__(self):
        self.token = os.environ.get("YUANCANG_TOKEN")
        self.account = os.environ.get("YUANCANG_ACCOUNT")
        self.password = os.environ.get("YUANCANG_PASSWORD")
        self.login_error = None
        if not self.token and self.account and self.password:
            self._login()

    def _login(self):
        body = json.dumps({
            "account": self.account,
            "password": self.password,
            "remember_me": False,
        }).encode()
        self.limiter.acquire()
        req = urllib.request.Request(
            API + "/auth/login", data=body, method="POST",
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        )
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                payload = json.loads(r.read().decode("utf-8"))
            self.token = payload["data"]["access_token"]
            log("logged in to yuancang.cc")
        except Exception as exc:  # keep going anonymously
            self.login_error = f"login failed: {exc}"
            log(self.login_error + " - continuing anonymously")

    def get_json(self, path, params=None):
        url = API + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        last = None
        for attempt in range(RETRIES):
            self.limiter.acquire()
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            if self.token:
                req.add_header("Cookie", f"access_token={self.token}; logged_in=1")
            try:
                with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                last = exc
                if exc.code == 404:
                    raise
                if exc.code == 429:
                    retry = int(exc.headers.get("Retry-After") or 60)
                    self.limiter.pause(retry + 1)
                    continue
                time.sleep(min(60, 3 * 2 ** attempt) + random.random())
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                last = exc
                time.sleep(min(60, 3 * 2 ** attempt) + random.random())
        raise RuntimeError(f"GET {path} failed after {RETRIES} tries: {last}")

    def list_sources(self, category_id):
        params = {"page": 1, "page_size": PAGE_SIZE, "category_id": category_id}
        first = (self.get_json("/sources", params).get("data") or {})
        total = first.get("total") or 0
        pages = max(1, -(-total // PAGE_SIZE))

        def page_items(page):
            if page == 1:
                return first.get("items") or []
            data = self.get_json("/sources", {**params, "page": page}).get("data") or {}
            return data.get("items") or []

        items = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
            for batch in pool.map(page_items, range(1, pages + 1)):
                items.extend(batch)
        return items[:total] if total else items, total

    def source_content(self, source_id):
        payload = self.get_json(f"/sources/{source_id}/content")
        return (payload.get("data") or {}).get("content")


def fetch_all(client, limit):
    records = {}
    for cat_id, (kind, label) in CATEGORIES.items():
        listing, total = client.list_sources(cat_id)
        if limit:
            listing = listing[:limit]
        log(f"{label}: {len(listing)} of {total} listed")

        def work(item):
            content = client.source_content(item["id"])
            entries, err = parse_content(content or "")
            return item, entries, err

        done = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futures = [pool.submit(work, item) for item in listing]
            for fut in concurrent.futures.as_completed(futures):
                item, entries, err = fut.result()
                records[item["id"]] = {
                    "id": item["id"],
                    "kind": kind,
                    "name": item.get("name"),
                    "username": item.get("username"),
                    "updated_at": item.get("updated_at"),
                    "download_count": item.get("download_count") or 0,
                    "entries": entries,
                    "error": err,
                }
                done += 1
                if done % 100 == 0 or done == len(listing):
                    log(f"{label}: fetched {done}/{len(listing)}")
    return records


def dedupe_and_validate(records):
    """Pick one winner per entry key (most downloaded listing), then validate."""
    groups = {}
    for rec in records.values():
        for entry in rec["entries"] or []:
            key = entry_key(rec["kind"], entry)
            if key:
                groups.setdefault(key, []).append((rec, entry))

    merged = sum(len(c) - 1 for c in groups.values() if len(c) > 1)
    winners = [max(c, key=lambda rc: rc[0]["download_count"]) for c in groups.values()]

    valid = {"book": [], "sub": []}
    suspects = {"book": [], "sub": []}
    invalid = {"book": [], "sub": []}
    seen_hash = {"book": set(), "sub": set()}
    identical = 0
    for rec, entry in winners:
        kind = rec["kind"]
        score, reasons = validate_entry(kind, entry)
        h = content_hash(entry)
        if score == 2 and h in seen_hash[kind]:
            identical += 1
            continue
        seen_hash[kind].add(h)
        item = {"source_id": rec["id"], "name": entry.get(NAME_FIELD[kind]),
                "entry": entry, "hash": h, "reasons": reasons}
        (valid if score == 2 else suspects if score == 1 else invalid)[kind].append(item)

    stats = {
        "listings_fetched": len(records),
        "listings_with_errors": sum(1 for r in records.values() if r["error"]),
        "unique_entries": len(winners),
        "cross_listing_duplicates_merged": merged,
        "identical_entries_dropped": identical,
        "valid": {label: len(valid[k]) for k, (_, label) in KINDS.items()},
        "suspicious": {label: len(suspects[k]) for k, (_, label) in KINDS.items()},
        "invalid": {label: len(invalid[k]) for k, (_, label) in KINDS.items()},
    }
    return valid, suspects, invalid, stats


def write_outputs(valid, suspects, invalid, records, stats):
    os.makedirs(OUT_DIR, exist_ok=True)
    for kind, items in valid.items():
        with open(OUT_FILES[kind], "w", encoding="utf-8") as f:
            json.dump([i["entry"] for i in items], f, ensure_ascii=False, indent=1)

    def brief(items):
        return [{"source_id": i["source_id"], "name": i["name"], "reasons": i["reasons"]}
                for items_ in items.values() for i in items_]

    report = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "stats": stats,
        "suspicious": brief(suspects),
        "invalid": brief(invalid),
        "fetch_errors": [{"source_id": r["id"], "name": r["name"], "error": r["error"]}
                         for r in records.values() if r["error"]],
    }
    with open(os.path.join(OUT_DIR, "report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)


KINDS = {"book": (1, "书源"), "sub": (3, "订阅源")}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--limit", type=int, help="only crawl the first N listings per category")
    ap.add_argument("--dry-run", action="store_true", help="fetch and validate without writing outputs")
    args = ap.parse_args(argv)

    client = Client()
    records = fetch_all(client, args.limit)
    valid, suspects, invalid, stats = dedupe_and_validate(records)
    if args.dry_run:
        log("dry-run: not writing files")
    else:
        write_outputs(valid, suspects, invalid, records, stats)
    log("done: " + json.dumps(stats, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
