"""Crawler for the yck2027.vip source repository (源仓库).

Scrapes the four listing pages (书源 / 书源合集 / 订阅源 / 订阅源合集), follows
each detail id to its JSON endpoint and stores entries in the shared pool
(state/pool.json) with site "yck". Listing pages are incremental: a section is
only re-scraped when its page count or newest ids change; entries are only
removed once validation judges them invalid (same policy as yuancang.py).

Usage:
    python yck.py                     # incremental
    python yck.py --refresh           # re-fetch every section
    python yck.py --limit 20          # first 20 ids per section (testing)
    python yck.py --dry-run           # don't write state
"""

import argparse
import concurrent.futures
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import yuancang as y

BASE = os.environ.get("YCK_BASE_URL", "https://www.yck2027.vip")
SITE = "yck"
WORKERS = 16
RETRIES = 4
TIMEOUT = 30
CHECKPOINT_EVERY = y.CHECKPOINT_EVERY

# This site keeps its own pool and catalog in state/<file>-yck.json, separate
# from yuancang.cc, so each crawl process only holds one site in memory.
# The pool is JSON Lines (see yuancang.py) to survive multi-GB sizes.
CATALOG_PATH = os.path.join(y.STATE_DIR, "catalog-yck.json")
POOL_PATH = os.path.join(y.STATE_DIR, "pool-yck.jsonl")

# Each site gets its own limiter; yck2027 showed no 429s at 8 workers
# (~15 req/min, 32 requests in 30s), so it is not bound by yuancang's quota.
LIMITER = y.RateLimiter(int(os.environ.get("YCK_RATE_LIMIT", "150")), 60)

# section path -> kind
SECTIONS = {
    "shuyuan": "book",   # 书源
    "shuyuans": "book",  # 书源合集
    "rss": "sub",        # 订阅源
    "rsss": "sub",       # 订阅源合集
}

ID_RE = re.compile(r"/yuedu/(\w+)/content/id/(\d+)\.html")
MAX_PAGE_RE = re.compile(r"page=(\d+)")


def log(msg):
    y.log(f"[yck] {msg}")


def get_text(url):
    """Page text, or None if it is gone or keeps failing (caller decides)."""
    last = None
    for attempt in range(RETRIES):
        LIMITER.acquire()
        req = urllib.request.Request(url, headers={"User-Agent": y.USER_AGENT})
        # some ids answer 302 to another host; follow like a browser would
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return r.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code == 404:
                return None
            if exc.code in (301, 302, 303, 307, 308) and exc.headers.get("Location"):
                url = urllib.parse.urljoin(url, exc.headers["Location"])
                continue
            # 403/429 are anti-bot throttling here; back off longer
            wait = min(120, 10 * 2 ** attempt) if exc.code in (403, 429) else min(60, 3 * 2 ** attempt)
            time.sleep(wait + random.random() * 5)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last = exc
            time.sleep(min(60, 3 * 2 ** attempt) + random.random() * 5)
    log(f"giving up on {url}: {last}")
    return None


def section_ids(section):
    """All detail ids of a section, following ?page=N pagination."""
    def page_html(page):
        url = f"{BASE}/yuedu/{section}/index.html" + (f"?page={page}" if page > 1 else "")
        return get_text(url) or ""

    first = page_html(1)
    pages = [int(p) for p in MAX_PAGE_RE.findall(first)]
    max_page = max(pages) if pages else 1
    ids = [int(i) for s, i in ID_RE.findall(first) if s == section]
    with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for html in pool.map(page_html, range(2, max_page + 1)):
            ids.extend(int(i) for s, i in ID_RE.findall(html) if s == section)
    return list(dict.fromkeys(ids))


def fetch_json(section, source_id):
    text = get_text(f"{BASE}/yuedu/{section}/json/id/{source_id}.json")
    if text is None:
        return None, "unavailable"
    entries, err = y.parse_content(text)
    return entries, err


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--limit", type=int)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--refresh", action="store_true")
    args = ap.parse_args(argv)

    catalog = y.load_json(CATALOG_PATH, {})
    pool = y.load_pool(POOL_PATH)
    log(f"pool has {len(pool)} listings, catalog has {len(catalog)}")
    counters = {"listed": 0, "fetched": 0, "reused": 0, "failed": 0}
    seen = {}

    # every section's ids are collected first, so each fetch pool starts at
    # once instead of waiting behind the next section's page scraping
    plans = []
    for section, kind in SECTIONS.items():
        ids = section_ids(section)
        seen[section] = ids
        if args.limit:
            ids = ids[: args.limit]
        log(f"{section} ({kind}): {len(ids)} ids")
        counters["listed"] += len(ids)
        todo = []
        for source_id in ids:
            key = f"{SITE}-{section}-{source_id}"
            if not args.refresh and catalog.get(key) and pool.get(key) and not pool[key].get("error"):
                counters["reused"] += 1
            else:
                todo.append(source_id)
        plans.append((section, kind, todo))

    def checkpoint():
        if not args.dry_run:
            y.save_json(CATALOG_PATH, catalog, indent=1)
            y.save_pool(POOL_PATH, pool)

    def work(job):
        section, source_id = job
        try:
            entries, err = fetch_json(section, source_id)
        except Exception as exc:  # one bad id must never kill the whole crawl
            entries, err = None, f"fetch failed: {exc}"
        return section, source_id, entries, err

    jobs = [(section, source_id) for section, _, todo in plans for source_id in todo]
    kinds = {section: kind for section, kind, _ in plans}
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool_exec:
            for section, source_id, entries, err in pool_exec.map(work, jobs):
                key = f"{SITE}-{section}-{source_id}"
                pool[key] = {"kind": kinds[section], "site": SITE, "section": section,
                             "source_id": source_id, "entries": entries or [], "error": err}
                catalog[key] = {"section": section, "kind": kinds[section], "source_id": source_id,
                                "fetched_at": y.now_iso()}
                counters["fetched"] += 1
                if err:
                    counters["failed"] += 1
                if counters["fetched"] % 100 == 0:
                    log(f"fetched {counters['fetched']}")
                if counters["fetched"] % CHECKPOINT_EVERY == 0:
                    checkpoint()
    finally:
        checkpoint()

    # ids no longer listed on the site are kept (same policy as yuancang.py)
    if not args.limit:
        listed = {f"{SITE}-{sec}-{sid}" for sec, ids in seen.items() for sid in ids}
        for key in pool:
            if key.startswith(SITE + "-") and key not in listed:
                catalog.setdefault(key, {})["orphaned_at"] = catalog.get(key, {}).get("orphaned_at") or y.now_iso()
                counters["orphaned_kept"] = counters.get("orphaned_kept", 0) + 1

    if not args.dry_run:
        y.save_json(CATALOG_PATH, catalog, indent=1)
        y.save_pool(POOL_PATH, pool)

    # Export this site right away, so its data reaches output/ and the viewer
    # even if the other site's crawl fails later. --limit runs are tests and
    # must not overwrite real outputs.
    if not args.dry_run and not args.limit:
        valid, suspects, invalid, stats = y.dedupe_and_validate(pool, catalog)
        counters["invalid_entries_pruned"] = y.prune_invalid(pool)
        y.write_outputs(valid, suspects, invalid, counters, stats)
        y.save_pool(POOL_PATH, pool)
        log("exported: " + json.dumps(stats.get(SITE, {}), ensure_ascii=False))
    log("done: " + json.dumps(counters, ensure_ascii=False))
    y.log_summary("源仓库", counters)
    return 0


if __name__ == "__main__":
    sys.exit(main())
