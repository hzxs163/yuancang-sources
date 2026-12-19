"""One-time: convert a legacy single-JSON pool file to JSON Lines.

Streaming via ijson so a multi-GB pool converts in constant memory instead of
being parsed in one piece (which is what killed the runner with exit 137).
Self-retiring: the workflow only calls this when the legacy file exists and
the JSONL one does not.
"""
import ijson
import json
import os
import sys

src, dst = sys.argv[1], sys.argv[2]
n = 0
with open(src, "rb") as f, open(dst + ".tmp", "w", encoding="utf-8", newline="\n") as out:
    for k, v in ijson.kvitems(f, ""):
        out.write(json.dumps({"k": k, "v": v}, ensure_ascii=False) + "\n")
        n += 1
os.replace(dst + ".tmp", dst)
print(f"converted {n} records: {src} -> {dst}")
