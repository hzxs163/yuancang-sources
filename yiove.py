"""Crawler for the Yiove source repository (shuyuan.yiove.com).

The site is a SPA over a JSON API (shuyuan-api.yiove.com). Sources are
published through two bulk endpoints:

    /import/book-sources/{page}-{size}          every book source (size <= 100)
    /import/book-source-collection/{id}         curated collections

The per-source detail /shuyuan/book-source/{id} returns the same entry as
the bulk page (origin_json, verified byte-identical), but the listing at
/shuyuan/book-sources has ~32k ids and the API throttles hard (429/520), so
fetching each id separately would take hours. The bulk endpoint carries the
same entries in ~321 requests, so it is used instead.

Bulk pages come back in no particular order, so the pool is keyed by entry
identity (kind + url + name) rather than by listing id. Pages are fetched
until the first empty one; a page only counts as seen when the whole sweep
completed, otherwise its entries are kept as orphans instead of being
dropped because of a partial listing.

Incremental like yck.py: entries already in the pool are reused by content
hash, entries are only removed once validation judges them invalid.

Usage:
    python yiove.py                   # incremental
    python yiove.py --refresh         # re-fetch every page
    python yiove.py --limit 5         # first 5 pages (testing)
    python yiove.py --dry-run         # don't write state
"""

import argparse
import concurrent.futures
import hashlib
import json
import os
import random
import sys
import threading
import time
import urllib.error
import urllib.request

import yuancang as y

BASE = os.environ.get("YIOVE_BASE_URL", "https://shuyuan-api.yiove.com")
SITE = "yiove"
WORKERS = 4
RETRIES = 8
TIMEOUT = 30
# one collection can be 20k+ entries; 30s times out mid-body
COLLECTION_TIMEOUT = int(os.environ.get("YIOVE_COLLECTION_TIMEOUT", "180"))
PAGE_SIZE = 100
# a checkpoint rewrites the whole pool, and Yiove's entries are big (~32k of
# them), so it runs far less often than the other sites' every-100
CHECKPOINT_EVERY = int(os.environ.get("YIOVE_CHECKPOINT_EVERY", "1000"))

CATALOG_PATH = os.path.join(y.STATE_DIR, "catalog-yiove.json")
POOL_PATH = os.path.join(y.STATE_DIR, "pool-yiove.jsonl")

# The API sits behind Cloudflare and answers 429/520 when pushed too hard,
# so requests go through their own modest limiter.
LIMITER = y.RateLimiter(int(os.environ.get("YIOVE_RATE_LIMIT", "60")), 60)


def log(msg):
    y.log(f"[yiove] {msg}")


def get_json(path, limiter=LIMITER, timeout=TIMEOUT):
    url = BASE + path
    last = None
    for attempt in range(RETRIES):
        limiter.acquire()
        req = urllib.request.Request(url, headers={"User-Agent": y.USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code == 404:
                return None
            # 429/520 are throttling here: back off hard and hold everyone
            if exc.code in (429, 520):
                wait = min(120, 10 * 2 ** attempt)
                limiter.pause(wait)
            else:
                wait = min(60, 3 * 2 ** attempt)
            time.sleep(wait + random.random() * 3)
        except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as exc:
            last = exc
            time.sleep(min(60, 3 * 2 ** attempt) + random.random() * 3)
    log(f"giving up on {path}: {last}")
    return None


def entry_hash(entry):
    canon = json.dumps(entry, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()[:16]


def entry_key(kind, entry):
    """Pool key: content identity, since bulk pages have no stable order."""
    return y.entry_key(kind, entry) or f"{kind}|anonymous|{entry_hash(entry)}"


def fetch_page(page):
    """Entries of one bulk page, or None when the page could not be fetched."""
    data = get_json(f"/import/book-sources/{page}-{PAGE_SIZE}")
    if data is None:
        return None
    if not isinstance(data, list):
        log(f"page {page}: unexpected shape {type(data).__name__}")
        return None
    entries, err = y.parse_content(json.dumps(data))
    if err:
        log(f"page {page}: {err}")
        return None
    return entries


def fetch_collection(coll):
    """Entries of one curated collection, or ([], error)."""
    coll_id = coll.get("id")
    # collections can carry 20k+ entries and take far longer than a bulk page
    detail = get_json(f"/import/book-source-collection/{coll_id}",
                      timeout=COLLECTION_TIMEOUT)
    if detail is None:
        return [], "unavailable"
    return y.parse_content(json.dumps(detail))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--limit", type=int, help="only fetch the first N bulk pages")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--refresh", action="store_true")
    args = ap.parse_args(argv)

    catalog = y.load_json(CATALOG_PATH, {})
    pool = y.load_pool(POOL_PATH)
    log(f"pool has {len(pool)} entries, catalog has {len(catalog)}")
    counters = {"listed": 0, "fetched": 0, "reused": 0, "failed": 0}

    def checkpoint():
        # catalog first: if the run dies between the two writes, the pool is
        # merely re-fetched next time, never lost. An empty pool never
        # overwrites the cache (that would discard a good restore).
        if not args.dry_run and pool:
            y.save_json(CATALOG_PATH, catalog, indent=1)
            y.save_pool(POOL_PATH, pool)

    seen = set()          # entry keys present in this sweep
    sweep_complete = False
    # the listing's total is the authoritative size of the bulk endpoint
    # (probed earlier: 32050 items -> 321 pages of 100), and its count can
    # shift mid-sweep as sources are added, so it is only read once here
    probe = get_json(f"/shuyuan/book-sources?page=1&page_size=1") or {}
    total = int(probe.get("total") or 0)
    last_page = -(-total // PAGE_SIZE) if total else 1
    if args.limit:
        last_page = min(last_page, args.limit)
    log(f"listing says {total} sources -> {last_page} pages of {PAGE_SIZE}")
    page = 1
    next_checkpoint = CHECKPOINT_EVERY
    try:
        while page <= last_page:
            batch = list(range(page, min(page + WORKERS, last_page + 1)))
            with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as workers:
                results = list(workers.map(fetch_page, batch))
            stop = False
            for n, entries in zip(batch, results):
                if entries is None:
                    counters["failed"] += 1
                    log(f"page {n}: fetch failed")
                    stop = True
                    break
                if not entries:
                    # fewer pages than the count suggested; done, but a page
                    # may have shuffled so this alone proves nothing
                    stop = True
                    break
                counters["listed"] += len(entries)
                for entry in entries:
                    key = entry_key("book", entry)
                    seen.add(key)
                    h = entry_hash(entry)
                    old = pool.get(key) or {}
                    if not args.refresh and old.get("entries") and not old.get("error") and \
                            catalog.get(key, {}).get("entry_hash") == h:
                        counters["reused"] += 1
                        catalog[key].pop("orphaned_at", None)
                    else:
                        pool[key] = {"kind": "book", "site": SITE, "section": "bulk",
                                     "entries": [entry], "error": None}
                        catalog[key] = {"section": "bulk", "kind": "book",
                                        "name": entry.get(y.NAME_FIELD["book"]),
                                        "url": entry.get(y.URL_FIELD["book"]),
                                        "entry_hash": h, "fetched_at": y.now_iso()}
                        counters["fetched"] += 1
                if counters["fetched"] >= next_checkpoint:
                    next_checkpoint += CHECKPOINT_EVERY
                    if not args.dry_run:
                        checkpoint()
                        log(f"checkpoint saved at page {n}")
            log(f"page {batch[-1]}: listed {counters['listed']}, fetched {counters['fetched']}, reused {counters['reused']}")
            if stop:
                break
            page = batch[-1] + 1
        else:
            sweep_complete = True
    finally:
        checkpoint()

    # Collections are curated bundles already contained in the bulk listing;
    # they are crawled too so a collection-only source is never missed. The
    # listing endpoint returns only its first page (10 items) without params,
    # so every page must be walked to see all collections.
    coll_list = []
    coll_listing_ok = True
    for pageno in range(1, 100):
        listing = get_json(f"/shuyuan/book-source-collections?page={pageno}&page_size=50")
        if listing is None:
            log(f"collection page {pageno}: fetch failed")
            coll_listing_ok = False
            break
        items = listing.get("items") if isinstance(listing, dict) else listing
        if not items:
            break
        coll_list.extend(items)
        total = int(listing.get("total") or 0) if isinstance(listing, dict) else 0
        if total and len(coll_list) >= total:
            break
    for coll in coll_list or []:
        coll_id = coll.get("id")
        key = f"{SITE}-collection-{coll_id}"
        seen.add(key)
        old = pool.get(key) or {}
        if not args.refresh and old.get("entries") and not old.get("error") and \
                catalog.get(key, {}).get("total") == coll.get("total"):
            counters["reused"] += 1
            catalog[key].pop("orphaned_at", None)
            continue
        entries, err = fetch_collection(coll)
        if err and old.get("entries"):
            # a failed refetch must not wipe a working collection
            pool[key] = {**old, "error": err}
        else:
            pool[key] = {"kind": "book", "site": SITE, "section": "collection",
                         "source_id": coll_id, "entries": entries or [], "error": err}
        catalog[key] = {"section": "collection", "kind": "book", "source_id": coll_id,
                        "name": coll.get("name"), "total": coll.get("total"),
                        "fetched_at": y.now_iso()}
        counters["fetched"] += 1
        if err:
            counters["failed"] += 1
    checkpoint()

    # entries no longer listed are kept; only a complete sweep may mark them
    # (the pool holds yiove alone, so every key here is ours)
    if sweep_complete and coll_listing_ok and not args.refresh:
        for key in pool:
            if key not in seen:
                catalog.setdefault(key, {})["orphaned_at"] = catalog.get(key, {}).get("orphaned_at") or y.now_iso()
                counters["orphaned_kept"] = counters.get("orphaned_kept", 0) + 1

    # an empty pool means nothing usable was fetched or restored; saving it
    # would replace a good cache with an empty one
    if not args.dry_run and not pool:
        log("pool is empty - not saving state or outputs")
    # a --limit run is a test: it must not overwrite the real outputs
    elif not args.dry_run and not args.limit:
        valid, suspects, invalid, stats = y.dedupe_and_validate(pool, catalog)
        counters["invalid_entries_pruned"] = y.prune_invalid(pool)
        counters["collections_written"] = y.write_collections(pool, catalog)
        y.write_outputs(valid, suspects, invalid, counters, stats)
        checkpoint()
        log("exported: " + json.dumps(stats.get(SITE, {}), ensure_ascii=False))
    else:
        log("not exporting (dry-run or --limit)")
    log("done: " + json.dumps(counters, ensure_ascii=False))
    y.log_summary("Yiove", counters,
                  f"合集 {counters.get('collections_written', 0)} 个")
    return 0


if __name__ == "__main__":
    sys.exit(main())
