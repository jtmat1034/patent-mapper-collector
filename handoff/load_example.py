#!/usr/bin/env python3
"""Minimal loader: stream the claims and the answer bank, and check every test answer resolves to paragraph text.

    python3 load_example.py data

The answer bank is large, so it is streamed, never loaded whole. Each corpus line also has "date" (publication date):
skip publications dated after a claim's effective_date when you build its candidate set.
"""
import glob
import gzip
import json
import os
import sys

d = sys.argv[1] if len(sys.argv) > 1 else "data"


def rows(split):
    for f in sorted(glob.glob(os.path.join(d, split, "*.jsonl.gz"))):
        with gzip.open(f, "rt") as fh:
            for line in fh:
                yield json.loads(line)


def corpus():
    """Yields (publication, publication date, paragraph number, text) for every paragraph in the answer bank."""
    for f in sorted(glob.glob(os.path.join(d, "corpus", "*.jsonl.gz"))):
        with gzip.open(f, "rt") as fh:
            for line in fh:
                r = json.loads(line)
                for n, text in r["paragraphs"].items():
                    yield r["pub"], r.get("date", ""), int(n), text


counts = {s: sum(1 for _ in rows(s)) for s in ("train", "train_after_cutoff", "test")}
print("claims:", counts)
need = {(str(p), int(k)) for r in rows("test") for p, k in r["answers"]}
found, total = {}, 0
for pub, date, n, text in corpus():
    total += 1
    if (pub, n) in need:
        found[(pub, n)] = text
print("paragraphs in answer bank:", total)
print("test answers resolved:", len(found), "of", len(need))
r = next(rows("test"))
p, k = r["answers"][0]
print("\nexample claim (effective date %s):\n" % r.get("effective_date"), r["claim_text_with_parents"][:600])
print("\none correct answer:", p, "paragraph", k, "\n", found.get((str(p), int(k)), "")[:600])
