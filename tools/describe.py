"""Count what a trainer downloads (one file at a time, so disk use stays small), print one example test row,
and upload the dataset README."""
import gzip
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cloud

s = cloud.HFStore()
sizes = {f.path: f.size for f in s.api.list_repo_tree(s.repo, repo_type="dataset", recursive=True)
         if getattr(f, "size", None) is not None}
out, ex = {}, None
for split in ("train", "train_after_cutoff", "test", "corpus"):
    files = sorted(p for p in sizes if p.startswith(split + "/") and p.endswith(".jsonl.gz"))
    out[split + "_files"] = len(files)
    out[split + "_gb"] = round(sum(sizes[p] for p in files) / 1e9, 2)
    if split in ("corpus", "test"):
        n = paras = 0
        for p in files:
            local = s.get(p, "dl")
            with gzip.open(local, "rt") as fh:
                for line in fh:
                    n += 1
                    if split == "corpus":
                        paras += len(json.loads(line)["paragraphs"])
                    elif ex is None:
                        ex = json.loads(line)
            os.remove(local)
        out[split + "_lines"] = n
        if split == "corpus":
            out["corpus_paragraphs"] = paras
print("DESCRIBE:" + json.dumps(out))
if ex:
    ex["claim_text_with_parents"] = ex["claim_text_with_parents"][:400]
    ex["claim_text"] = ex["claim_text"][:200]
    print("EXAMPLE:" + json.dumps(ex))
s.put({"README.md": os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "DATASET_README.md")},
      "Update dataset README")
print("README uploaded")
