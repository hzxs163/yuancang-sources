"""Yuancang (源仓) source crawler.

Pulls every 书源 (book source, category 1) and 订阅源 (subscription source,
category 3) from yuancang.cc, de-duplicates them, checks that each entry is a
valid Legado source and writes combined Legado-importable JSON lists.

Runs incrementally: state/catalog.json (committed) tracks each listing's
updated_at, state/pool.json (kept in the CI cache) holds the parsed entries.
Only new or changed listings are downloaded; listings that disappear from the
site are kept, and entries are only dropped once validation judges them
invalid. A missing pool falls back to a full crawl.

Usage:
    python yuancang.py                    # incremental crawl
    python yuancang.py --refresh          # ignore state, re-fetch everything
    python yuancang.py --limit 50         # only first 50 listings per category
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
KINDS = {"book": (1, "书源"), "sub": (3, "订阅源")}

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

# The pool is written to disk every N fetched listings so a failed run keeps
# its progress and the next run resumes instead of starting over.
CHECKPOINT_EVERY = int(os.environ.get("YUANCANG_CHECKPOINT_EVERY", "100"))

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.path.join(HERE, "state")
# Each site keeps its own pool and catalog so a run never has to hold both
# sites' entries in memory at once (the runner died with exit 137 doing that).
CATALOG_PATH = os.path.join(STATE_DIR, "catalog-yuancang.json")
# The pool is JSON Lines, not one JSON doc: a multi-GB single doc cannot be
# parsed in one piece on the runner (exit 137), one line per record can.
POOL_PATH = os.path.join(STATE_DIR, "pool-yuancang.jsonl")
# Every repository site (yuancang.cc, yck2027.vip, ...) gets its own pair of
# output files: <files_prefix>-<site>.json for book and subscription sources.
SITE = "yuancang"
OUT_DIR = os.path.join(HERE, "output")
FILES_PREFIX = os.environ.get("YUANCANG_FILES_PREFIX", "booksource")


def out_file(kind, site=SITE):
    stem = FILES_PREFIX if kind == "book" else "subscribe"
    return os.path.join(OUT_DIR, f"{stem}-{site}.json")


# Chunky copies served from the Pages site itself (same origin, CDN-compressed).
# Pages rejects files above 25 MiB, so each chunk stays below this cap.
WEB_DATA_DIR = os.path.join(HERE, "web", "data")
CHUNK_MAX_BYTES = 20 * 1024 * 1024

# Legado reports an entry as unusable through these status values.
BAD_STATUS = {"失效", "已失效", "invalid", "disabled", "error"}


def log(msg):
    print(f"[{datetime.now(timezone.utc).strftime('%H:%M:%S')}] {msg}", flush=True)


def log_summary(site_label, counters, extra=""):
    """One human-readable line per site, e.g.
    源仓：本次更新 2 条（复用 6640 条，失败 1 条）
    """
    parts = [f"本次更新 {counters.get('fetched', 0)} 条"]
    if counters.get("reused"):
        parts.append(f"复用 {counters['reused']} 条")
    if counters.get("failed"):
        parts.append(f"失败 {counters['failed']} 条")
    if counters.get("orphaned_kept"):
        parts.append(f"已下架保留 {counters['orphaned_kept']} 条")
    if counters.get("invalid_entries_pruned"):
        parts.append(f"剔除无效 {counters['invalid_entries_pruned']} 条")
    if extra:
        parts.append(extra)
    log(f"{site_label}：{parts[0]}" + (f"（{'，'.join(parts[1:])}）" if len(parts) > 1 else ""))


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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


def load_json(path, default):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return default


# Compact by default: the default separators (", ", ": ") add ~20-30% to
# files of tens of thousands of entries. Every consumer (Legado, the Worker
# functions, the viewer) parses JSON, so no one needs the spaces.
def dumps(obj, indent=None):
    if indent is None:
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return json.dumps(obj, ensure_ascii=False, indent=indent, sort_keys=True)


def save_json(path, data, indent=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(dumps(data, indent))
    os.replace(tmp, path)


def load_pool(path):
    """Pool as a dict, read one JSONL record at a time (constant memory)."""
    pool = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                rec = json.loads(line)
                pool[rec["k"]] = rec["v"]
    return pool


def save_pool(path, pool):
    """Pool back to JSON Lines, one write per record (no giant string)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        for k, v in pool.items():
            f.write(dumps({"k": k, "v": v}) + "\n")
    os.replace(tmp, path)


def needs_fetch(meta, record, item, refresh):
    if refresh or not meta or not record:
        return True
    if meta.get("updated_at") != item.get("updated_at"):
        return True
    if record.get("error"):
        return True
    return False


def crawl(client, catalog, pool, limit, refresh, checkpoint):
    """Refresh catalog and pool from the live listing; returns run counters.

    checkpoint() is called every CHECKPOINT_EVERY fetched listings so progress
    survives a failed run.
    """
    counters = {"listed": 0, "fetched": 0, "reused": 0, "failed": 0,
                "orphaned_kept": 0, "full_refresh": False}
    seen = set()
    if not pool:
        counters["full_refresh"] = True

    for cat_id, (kind, label) in CATEGORIES.items():
        listing, total = client.list_sources(cat_id)
        if limit:
            listing = listing[:limit]
        log(f"{label}: {len(listing)} of {total} listed")
        seen.update(str(i["id"]) for i in listing)

        todo = []
        for item in listing:
            sid = str(item["id"])
            meta, record = catalog.get(sid), pool.get(sid)
            if needs_fetch(meta, record, item, refresh or counters["full_refresh"]):
                todo.append(item)
            else:
                counters["reused"] += 1
                meta.pop("orphaned_at", None)
        log(f"{label}: {len(todo)} to fetch, {len(listing) - len(todo)} unchanged")

        def work(item):
            sid = str(item["id"])
            try:
                content = client.source_content(sid)
                entries, err = parse_content(content or "")
                return sid, entries, err
            except Exception as exc:  # network/API failure, retried next run
                return sid, None, f"fetch failed: {exc}"

        todo_by_id = {str(i["id"]): i for i in todo}
        done = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as workers:
            # map keeps listing order, so pool ids stay in a stable sequence
            for sid, entries, err in workers.map(work, todo):
                item = todo_by_id[sid]
                old = pool.get(sid) or {}
                if err and old.get("entries"):
                    # a failed refetch must not wipe what an earlier run got
                    pool[sid] = {**old, "error": err}
                else:
                    pool[sid] = {"kind": kind, "entries": entries or [], "error": err}
                catalog[sid] = {
                    "updated_at": item.get("updated_at"),
                    "kind": kind,
                    "name": item.get("name"),
                    "download_count": item.get("download_count") or 0,
                    "fetched_at": now_iso(),
                }
                counters["fetched"] += 1
                if err:
                    counters["failed"] += 1
                done += 1
                if done % 100 == 0 or done == len(todo):
                    log(f"{label}: fetched {done}/{len(todo)}")
                if checkpoint and counters["fetched"] % CHECKPOINT_EVERY == 0:
                    checkpoint()
                    log(f"checkpoint saved at {counters['fetched']} fetched")

    if not limit:  # a partial listing cannot tell what was removed from the site
        for sid in pool:
            if sid not in seen:
                catalog.setdefault(sid, {})["orphaned_at"] = catalog.get(sid, {}).get("orphaned_at") or now_iso()
                counters["orphaned_kept"] += 1
    counters["listed"] = len(seen)
    return counters


def dedupe_and_validate(pool, catalog):
    """Pick one winner per entry key (most downloaded listing), then validate.

    Runs separately per site so the same source listed on two sites stays
    available from both.
    """
    per_site = {}
    for sid, rec in pool.items():
        site = rec.get("site") or SITE
        kind = rec.get("kind") or catalog.get(sid, {}).get("kind")
        for entry in rec.get("entries") or []:
            key = entry_key(kind, entry)
            if key:
                per_site.setdefault(site, {}).setdefault((kind, key), []).append((sid, entry))

    valid, suspects, invalid = {}, {}, {}
    stats = {}
    for site, groups in per_site.items():
        merged = sum(len(c) - 1 for c in groups.values() if len(c) > 1)
        seen_hash = {"book": set(), "sub": set()}
        identical = 0
        valid[site] = {"book": [], "sub": []}
        suspects[site] = {"book": [], "sub": []}
        invalid[site] = {"book": [], "sub": []}
        for (kind, _), candidates in groups.items():
            sid, entry = max(candidates, key=lambda t: catalog.get(t[0], {}).get("download_count", 0))
            score, reasons = validate_entry(kind, entry)
            h = content_hash(entry)
            if score == 2 and h in seen_hash[kind]:
                identical += 1
                continue
            seen_hash[kind].add(h)
            item = {"source_id": sid, "name": entry.get(NAME_FIELD[kind]),
                    "entry": entry, "hash": h, "reasons": reasons}
            (valid if score == 2 else suspects if score == 1 else invalid)[site][kind].append(item)
        stats[site] = {
            "unique_entries": len(groups),
            "cross_listing_duplicates_merged": merged,
            "identical_entries_dropped": identical,
            "valid": {label: len(valid[site][k]) for k, (_, label) in KINDS.items()},
            "suspicious": {label: len(suspects[site][k]) for k, (_, label) in KINDS.items()},
            "invalid": {label: len(invalid[site][k]) for k, (_, label) in KINDS.items()},
        }
    return valid, suspects, invalid, stats


def prune_invalid(pool):
    """Drop entries that validation judges invalid; that is the only deletion."""
    removed = 0
    for rec in pool.values():
        kind = rec.get("kind")
        kept = []
        for entry in rec.get("entries") or []:
            if validate_entry(kind, entry)[0] == 0:
                removed += 1
            else:
                kept.append(entry)
        rec["entries"] = kept
    return removed


CHUNK_RE = re.compile(r"^(book|sub)-([a-z0-9]+)-(\d+)\.json$")


def rebuild_index():
    """index.json is derived from the chunk files actually on disk.

    Each site runs in its own process, so building the index from the files
    (instead of incrementally editing the old index) means a process can
    never drop another site's chunks from it.
    """
    index = {"book": [], "sub": []}
    if os.path.isdir(WEB_DATA_DIR):
        for name in sorted(os.listdir(WEB_DATA_DIR)):
            m = CHUNK_RE.match(name)
            if m:
                index[m.group(1)].append({"site": m.group(2), "file": name})
    save_json(os.path.join(WEB_DATA_DIR, "index.json"), index)
    return index


def write_web_chunks(valid):
    """Split each site's lists into <=CHUNK_MAX_BYTES chunk files plus an index.

    Chunk files are JSON Lines whose lines are separated by a comma and a
    newline: one entry per line, each line except the last ending in a comma. That format lets
    the merged import endpoint (/all/...) stream chunk bytes straight through
    inside "[" + chunk + "," + chunk + ... + "]" with no per-byte rewriting,
    keeping the Worker inside its CPU/memory limits even with hundreds of MB
    of sources, and lets /entry/<file>/<pos> serve one entry by line position
    without parsing the whole chunk.

    index.json maps kind -> [{site, file}] so the viewer can group by site
    and build /entry/<file>/<pos> links. Chunk names sort by site then part
    number, so the index order is stable.
    """
    os.makedirs(WEB_DATA_DIR, exist_ok=True)
    for site, kinds in valid.items():
        for old in os.listdir(WEB_DATA_DIR):
            if old.startswith(tuple(f"{k}-{site}-" for k in kinds)) and old.endswith(".json"):
                os.remove(os.path.join(WEB_DATA_DIR, old))
        for kind, items in kinds.items():
            chunks, cur, size = [], [], 0
            for it in items:
                line = dumps(it["entry"])
                if cur and size + len(line.encode("utf-8")) > CHUNK_MAX_BYTES:
                    chunks.append(cur)
                    cur, size = [], 0
                cur.append(line)
                size += len(line.encode("utf-8")) + 2  # comma + newline
            if cur:
                chunks.append(cur)
            for n, chunk in enumerate(chunks):
                path = os.path.join(WEB_DATA_DIR, f"{kind}-{site}-{n:02d}.json")
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                    f.write(",\n".join(chunk) + "\n")
                os.replace(tmp, path)
    rebuild_index()


def write_outputs(valid, suspects, invalid, counters, stats):
    os.makedirs(OUT_DIR, exist_ok=True)
    for site, kinds in valid.items():
        for kind, items in kinds.items():
            save_json(out_file(kind, site), [i["entry"] for i in items])
    write_web_chunks(valid)

    report_path = os.path.join(OUT_DIR, "report.json")
    report = load_json(report_path, {})
    report["generated_at"] = now_iso()
    report["run"] = counters
    report["sites"] = {**(report.get("sites") or {}), **stats}

    def brief(by_site):
        return [{"site": site, "source_id": i["source_id"], "name": i["name"], "reasons": i["reasons"]}
                for site, items in by_site.items() for items_ in items.values() for i in items_]

    report["suspicious"] = brief(suspects)
    report["invalid"] = brief(invalid)
    save_json(report_path, report, indent=1)


def write_collections(pool, catalog):
    """Curated collections (pool records with section="collection") as their
    own importable units: coll-<site>-<id>-NN.json chunk files in the same
    JSON Lines format as the site chunks, listed in web/data/collections.json.
    The viewer shows them under its 合集 tab and /coll/<id>.json serves the
    merged array. Invalid entries are dropped and byte-identical ones merged,
    but different rules for the same source are all kept (the site-wide
    one-entry-per-url question is deliberately still open). Only the yiove
    process holds collection records today, so rewriting the whole file here
    cannot drop another site's collections.
    """
    # a shrunk or removed collection must not leave stale chunk files behind,
    # but a failed sweep must not wipe working ones: only rewrite when at
    # least one collection was exported this time (see below)
    listings = []
    for key, rec in pool.items():
        if rec.get("section") != "collection" or catalog.get(key, {}).get("orphaned_at"):
            continue
        site = rec.get("site") or SITE
        coll_id = re.sub(r"[^0-9A-Za-z-]", "", str(rec.get("source_id") or ""))
        if not coll_id:
            continue
        kind = rec.get("kind") or "book"
        entries, seen_hash = [], set()
        for entry in rec.get("entries") or []:
            if validate_entry(kind, entry)[0] == 0:
                continue
            h = content_hash(entry)
            if h in seen_hash:
                continue
            seen_hash.add(h)
            entries.append(entry)
        if not entries:
            continue
        chunks, cur, size = [], [], 0
        for entry in entries:
            line = dumps(entry)
            if cur and size + len(line.encode("utf-8")) > CHUNK_MAX_BYTES:
                chunks.append(cur)
                cur, size = [], 0
            cur.append(line)
            size += len(line.encode("utf-8")) + 2  # comma + newline
        if cur:
            chunks.append(cur)
        files = []
        for n, chunk in enumerate(chunks):
            name = f"coll-{site}-{coll_id}-{n:02d}.json"
            tmp = os.path.join(WEB_DATA_DIR, name) + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                f.write(",\n".join(chunk) + "\n")
            os.replace(tmp, os.path.join(WEB_DATA_DIR, name))
            files.append(name)
        listings.append({"site": site, "id": coll_id, "name": catalog.get(key, {}).get("name") or coll_id,
                         "count": len(entries), "files": files})

    collections_path = os.path.join(WEB_DATA_DIR, "collections.json")
    if not listings:
        # the sweep exported nothing (fetch failures, empty pool restore):
        # keep the last good collections instead of replacing them with []
        log("no collections exported this run - keeping the existing collections.json")
        return 0

    # a shrunk or removed collection must not leave stale chunk files behind,
    # but files just written this run must survive
    keep = {name for c in listings for name in c["files"]}
    for site in sorted({c["site"] for c in listings}):
        for old in os.listdir(WEB_DATA_DIR):
            if old.startswith(f"coll-{site}-") and old.endswith(".json") and old not in keep:
                os.remove(os.path.join(WEB_DATA_DIR, old))
    save_json(collections_path, listings)
    return len(listings)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--limit", type=int, help="only crawl the first N listings per category")
    ap.add_argument("--dry-run", action="store_true", help="fetch and validate without writing")
    ap.add_argument("--refresh", action="store_true", help="re-fetch every listing, ignoring state")
    args = ap.parse_args(argv)

    catalog = load_json(CATALOG_PATH, {})
    pool = load_pool(POOL_PATH)
    if not pool:
        log("no entry pool found - doing a full crawl")
    else:
        log(f"pool has {len(pool)} listings, catalog has {len(catalog)}")

    client = Client()

    def checkpoint():
        if not args.dry_run:
            save_json(CATALOG_PATH, catalog, indent=1)
            save_pool(POOL_PATH, pool)

    try:
        counters = crawl(client, catalog, pool, args.limit, args.refresh,
                         None if args.dry_run else checkpoint)
    finally:
        # keep whatever was fetched even if the run fails half-way
        checkpoint()

    valid, suspects, invalid, stats = dedupe_and_validate(pool, catalog)
    counters["invalid_entries_pruned"] = prune_invalid(pool)

    if args.dry_run:
        log("dry-run: not writing files")
    else:
        write_outputs(valid, suspects, invalid, counters, stats)
        checkpoint()
    log("done: " + json.dumps({**counters, **stats}, ensure_ascii=False))
    log_summary("源仓",
                counters,
                f"有效书源 {stats.get(SITE, {}).get('valid', {}).get('书源', 0)} 条、"
                f"有效订阅源 {stats.get(SITE, {}).get('valid', {}).get('订阅源', 0)} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main())
