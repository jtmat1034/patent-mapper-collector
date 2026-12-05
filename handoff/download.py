#!/usr/bin/env python3
"""Download the patent-claim dataset from Hugging Face (training files only).

    pip install "huggingface_hub>=0.24"
    export HF_TOKEN=<the read-only token Taylor sends you>
    python3 download.py [destination folder, default: ./data]

Downloads train/, train_after_cutoff/, test/, corpus/, README.md, stats.json and evaluate.py.
Safe to re-run: finished files are skipped.
"""
import os
import sys

from huggingface_hub import snapshot_download

REPO = "tmat1034/patent-mapper-data"
dest = sys.argv[1] if len(sys.argv) > 1 else "data"
token = os.environ.get("HF_TOKEN")
if not token:
    sys.exit("Set HF_TOKEN to the read-only token Taylor sent you, then run again.")
snapshot_download(REPO, repo_type="dataset", local_dir=dest, token=token, max_workers=8,
                  allow_patterns=["train/*", "train_after_cutoff/*", "test/*", "corpus/*", "README.md", "stats.json",
                                  "evaluate.py"])
print("Download complete:", os.path.abspath(dest))
