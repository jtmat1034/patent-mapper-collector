#!/usr/bin/env python3
"""Run the collector on a cloud runner (GitHub Actions) with Hugging Face as the only storage.

Nothing is kept on the runner between runs: every finished piece is committed to the private
Hugging Face dataset, together with state/state.json, so the next run picks up exactly where
the last one stopped. Each run works until its time budget is spent, then commits and exits.

    python3 cloud.py            do as much as fits in the time budget (PM_BUDGET_MIN, default 320)
    python3 cloud.py status     print progress

Environment: USPTO_API_KEY, HF_TOKEN, optional HF_REPO (default <your HF user>/patent-mapper-data).

Stages (same rules as collector.py):
  oact      office actions -> work/labels/*.jsonl.gz
  appxml    publications   -> work/candidates/*.jsonl.gz (claim rows, answers not yet checked)
                              work/index/*.jsonl.gz      (which paragraphs each publication has)
                              corpus/*.jsonl.gz          (the answer bank: every paragraph's text)
  final     join           -> train/*.jsonl.gz, test/*.jsonl.gz, stats.json, README.md, evaluate.py
"""
import glob
import gzip
import hashlib
import json
import pickle
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("PM_WORK", os.path.join(tempfile.gettempdir(), "pm-work"))
sys.path.insert(0, HERE)
import collector as C  # noqa: E402

START = time.time()
BUDGET = float(os.environ.get("PM_BUDGET_MIN", "320")) * 60
COMMIT_EVERY = int(os.environ.get("PM_COMMIT_EVERY", "5"))
ROWS_PER_SHARD = 250000


def time_left():
    return BUDGET - (time.time() - START)


# --- storage -------------------------------------------------------------------------------------

class HFStore:
    def __init__(self):
        from huggingface_hub import HfApi
        self.api = HfApi(token=os.environ["HF_TOKEN"])
        self.repo = os.environ.get("HF_REPO") or "%s/patent-mapper-data" % self.api.whoami()["name"]
        self.api.create_repo(self.repo, repo_type="dataset", private=True, exist_ok=True)

    def files(self, prefix):
        return sorted(f for f in self.api.list_repo_files(self.repo, repo_type="dataset") if f.startswith(prefix))

    def get(self, path, dest_dir):
        from huggingface_hub import hf_hub_download
        return hf_hub_download(self.repo, path, repo_type="dataset", local_dir=dest_dir, token=self.api.token)

    def get_prefix(self, prefix, dest_dir):
        from huggingface_hub import snapshot_download
        snapshot_download(self.repo, repo_type="dataset", allow_patterns=[prefix + "*"], local_dir=dest_dir,
                          token=self.api.token, max_workers=8)
        return sorted(glob.glob(os.path.join(dest_dir, prefix + "*")))

    def put(self, files, message, delete=()):
        """files: {repo_path: local_path}; delete: repo paths to remove; one atomic commit, retried."""
        from huggingface_hub import CommitOperationAdd, CommitOperationDelete
        ops = [CommitOperationAdd(path_in_repo=k, path_or_fileobj=v) for k, v in files.items()]
        ops += [CommitOperationDelete(path_in_repo=k) for k in delete]
        for attempt in range(6):
            try:
                self.api.create_commit(self.repo, repo_type="dataset", operations=ops, commit_message=message)
                return
            except Exception as e:  # rate limits / transient errors
                C.log("  upload retry %d: %s" % (attempt + 1, str(e)[:200]))
                time.sleep(60 * (attempt + 1))
        raise RuntimeError("upload kept failing")


class LocalStore:
    """Stand-in for Hugging Face used by the tests: a plain directory."""

    def __init__(self, root):
        self.root = root
        self.repo = root
        os.makedirs(root, exist_ok=True)

    def files(self, prefix):
        out = []
        for d, _, fs in os.walk(self.root):
            for f in fs:
                rel = os.path.relpath(os.path.join(d, f), self.root)
                if rel.startswith(prefix):
                    out.append(rel)
        return sorted(out)

    def get(self, path, dest_dir):
        dst = os.path.join(dest_dir, path)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copyfile(os.path.join(self.root, path), dst)
        return dst

    def get_prefix(self, prefix, dest_dir):
        return [self.get(p, dest_dir) for p in self.files(prefix)]

    def put(self, files, message, delete=()):
        for k in delete:
            if os.path.exists(os.path.join(self.root, k)):
                os.remove(os.path.join(self.root, k))
        for k, v in files.items():
            dst = os.path.join(self.root, k)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copyfile(v, dst)


def load_state(store, tmp):
    if store.files("state/state.json"):
        with open(store.get("state/state.json", tmp)) as f:
            return json.load(f)
    return {"oact_done": [], "appxml_done": [], "final_done": False}


def state_file(st, tmp):
    p = os.path.join(tmp, "state_out.json")
    with open(p, "w") as f:
        json.dump(st, f)
    return p


# --- stage 1 ------------------------------------------------------------------------------------

def run_oact(store, st, cfg, tmp):
    files = C.product_files("OACT", cfg)
    todo = [f for f in files if f["fileName"] not in st["oact_done"]]
    C.log("Office actions: %d of %d archive files left" % (len(todo), len(files)))
    pending, avg = {}, 120.0
    for f in todo:
        if time_left() < max(900, 3 * avg):
            break
        t0 = time.time()
        try:
            z = os.path.join(tmp, f["fileName"])
            C.download(f["fileDownloadURI"], z, cfg)
            out = os.path.join(tmp, "labels_" + f["fileName"] + ".jsonl.gz")
            samp = os.path.join(tmp, "samples_" + f["fileName"] + ".jsonl.gz")
            evp = os.path.join(tmp, "events_" + f["fileName"] + ".jsonl.gz")
            counts, n_s = {}, {}
            with gzip.open(out, "wt") as g, gzip.open(samp, "wt") as gs, gzip.open(evp, "wt") as ge:
                for obj in C.json_members(z):
                    for rec in C.oa_records(obj):
                        try:
                            app, date, code, _ = C.oa_event(rec)
                            if app and date and C.substantive(code):
                                ge.write(json.dumps([app, date, code]) + "\n")
                            row, why = C.oa_row(rec)
                        except Exception:  # anything unreadable: drop this office action, keep going
                            row, why = None, "unreadable"
                        counts[why] = counts.get(why, 0) + 1
                        if row:
                            g.write(json.dumps(row) + "\n")
                            tier = "s" if row.get("strict") else "l"
                            if n_s.get(tier, 0) < (25 if tier == "s" else 10):  # raw text kept for audits
                                n_s[tier] = n_s.get(tier, 0) + 1
                                t = rec.get("oaText") or rec.get("bodyText")
                                gs.write(json.dumps({"app": row["app"], "date": row["date"], "row": row,
                                                     "text": "\n".join(t) if isinstance(t, list) else t}) + "\n")
            os.remove(z)
            pending["work/labels/%s.jsonl.gz" % f["fileName"]] = out
            pending["work/samples/%s.jsonl.gz" % f["fileName"]] = samp
            pending["work/events/%s.jsonl.gz" % f["fileName"]] = evp
            st["oact_done"].append(f["fileName"])
            avg = 0.7 * avg + 0.3 * (time.time() - t0)
            C.log("[OA] %s %s (%.0fs)" % (f["fileName"], json.dumps(counts), time.time() - t0))
        except Exception as e:  # the whole weekly file is unreadable: skip it for good, never retry in a loop
            C.log("[OA] SKIPPED %s: %s" % (f["fileName"], str(e)[:300]))
            for x in (os.path.join(tmp, f["fileName"]), os.path.join(tmp, "labels_" + f["fileName"] + ".jsonl.gz"),
                      os.path.join(tmp, "samples_" + f["fileName"] + ".jsonl.gz"),
                      os.path.join(tmp, "events_" + f["fileName"] + ".jsonl.gz")):
                if os.path.exists(x):
                    os.remove(x)
            for k in ("labels", "samples", "events"):
                pending.pop("work/%s/%s.jsonl.gz" % (k, f["fileName"]), None)
            st["oact_done"].append(f["fileName"])
            nd = re.search(r"(\d{4}-\d\d-\d\d)", f["fileName"])
            d0 = (f.get("fileDataFromDate") or (nd.group(1) if nd else "") or "0000-00-00")[:10]
            d1 = (f.get("fileDataToDate") or (nd.group(1) if nd else "") or "9999-99-99")[:10]
            st.setdefault("oact_skipped", []).append([f["fileName"], d0, d1])
            continue
        if len(pending) >= 2 * COMMIT_EVERY:
            pending["state/state.json"] = state_file(st, tmp)
            store.put(pending, "office actions through %s" % f["fileName"])
            for p in pending.values():
                if p.startswith(tmp) and os.path.exists(p) and not p.endswith("state_out.json"):
                    os.remove(p)
            pending = {}
    if pending:
        pending["state/state.json"] = state_file(st, tmp)
        store.put(pending, "office actions")
    return len(st["oact_done"]) == len(files)


# --- stage 2 ------------------------------------------------------------------------------------

STATE_SKIPPED = [None]  # skipped office-action files, set by run_appxml from the state
STATE = [None]  # the run state, so work files left over from an older build or a skipped week are never read


def current(paths, done_key, skipped_key):
    """Only work files written by this build: their weekly file is done and was not skipped."""
    st = STATE[0]
    if st is None:
        return paths
    skipped = {x[0] if isinstance(x, list) else x for x in st.get(skipped_key) or []}
    ok = set(st.get(done_key) or []) - skipped
    keep = []
    for p in paths:
        name = os.path.basename(p)[:-len(".jsonl.gz")] if p.endswith(".jsonl.gz") else None
        if name in ok:
            keep.append(p)
        else:
            os.remove(p)
    return keep


def label_db(store, tmp):
    """All office-action labels in a local SQLite table: earliest action per application."""
    paths = current(store.get_prefix("work/labels/", os.path.join(tmp, "dl")), "oact_done", "oact_skipped")
    db = sqlite3.connect(os.path.join(tmp, "labels.sqlite"))
    db.execute("CREATE TABLE IF NOT EXISTS a (app TEXT PRIMARY KEY, date TEXT, row TEXT)")
    for p in paths:
        with gzip.open(p, "rt") as f:
            for line in f:
                try:
                    r = json.loads(line); r["app"], r["date"]
                except Exception:
                    continue
                old = db.execute("SELECT date FROM a WHERE app=?", (r["app"],)).fetchone()
                if old is None or r["date"] < old[0]:
                    db.execute("INSERT OR REPLACE INTO a VALUES (?,?,?)", (r["app"], r["date"], line))
        os.remove(p)
    db.commit()
    # drop any application whose earliest substantive action anywhere in the archive is not the kept rejection
    first = {}
    for p in store.get_prefix("work/events/", os.path.join(tmp, "dl")):
        with gzip.open(p, "rt") as f:
            for line in f:
                try:
                    app, date, _ = json.loads(line)
                except Exception:
                    continue
                if app not in first or date < first[app]:
                    first[app] = date
        os.remove(p)
    stale = [app for app, date in db.execute("SELECT app, date FROM a") if first.get(app, date) < date]
    skipped = STATE_SKIPPED[0] or []
    if skipped:  # a skipped weekly file could hide an earlier action: drop every application it could affect
        for app, date, row in db.execute("SELECT app, date, row FROM a").fetchall():
            filed = json.loads(row).get("filed") or ""
            if any(filed <= (x[2] or x[1]) and x[1] <= date for x in skipped):
                stale.append(app)
    db.executemany("DELETE FROM a WHERE app=?", [(a,) for a in stale])
    db.commit()
    C.log("Dropped %d applications whose kept rejection was not their first action" % len(stale))
    apps = {r[0] for r in db.execute("SELECT app FROM a")}
    pubs = set()
    for (row,) in db.execute("SELECT row FROM a"):
        for v in json.loads(row)["labels"].values():
            for q, _ in v:
                pubs.add(q)
    return db, apps, pubs


def candidate_rows(app, pub, kind, doc, db):
    """Claim rows for one examined application (answers checked against the corpus later)."""
    a = json.loads(db.execute("SELECT row FROM a WHERE app=?", (app,)).fetchone()[0])
    cl = C.claims(doc)
    n_claims = max((int(k) for k in cl), default=0)
    if a["pending_max"] is not None and a["pending_max"] != n_claims:
        return [], "claim_count_mismatch"
    rel = C.RELATED.search(doc)
    links = sorted({C.digits(x) for x in C.REL_DOC.findall(rel.group(0))} - {"", app}) if rel else []
    filed = a.get("filed") or ""
    eff = min([d for d in (filed, C.earliest_related_date(doc)) if d] or [""])
    strict = a.get("strict") or {}
    rows = []
    quotes = a.get("quotes") or {}
    if any(r == pub for v in a["labels"].values() for r, _ in v):
        return [], "cites_own_publication"  # the 'reference' is the application's own publication
    for k, answers in a["labels"].items():
        if k not in cl:
            continue
        text, independent, complete = C.with_parents(cl, int(k))
        if not complete:
            continue  # a claim it depends on is missing: the input would be incomplete
        q = {"%s|%d" % (r, n): quotes["%s|%d" % (r, n)] for r, n in answers if "%s|%d" % (r, n) in quotes}
        rows.append({"id": "%s-%s" % (app, k), "application": app, "publication": pub, "kind": kind,
                     "claim_number": int(k), "claim_text": cl[k][0], "claim_text_with_parents": text,
                     "independent": independent, "answers": answers, "quotes": q,
                     "strict_answers": strict.get(k), "filed": filed, "effective_date": eff,
                     "office_action_date": a["date"], "art_unit": a["art_unit"], "related": links})
    return rows, "ok"


def run_appxml(store, st, cfg, tmp):
    STATE_SKIPPED[0] = st.get("oact_skipped")
    db, apps, pubs = label_db(store, tmp)
    C.log("Need claims for %d applications, paragraphs for %d cited publications" % (len(apps), len(pubs)))
    have = set()  # cited publications whose paragraphs this build already saved
    for p in current(store.get_prefix("work/index/", os.path.join(tmp, "dl")), "appxml_done", "appxml_skipped"):
        with gzip.open(p, "rt") as f:
            for line in f:
                try:
                    have.add(json.loads(line)[0])
                except Exception:
                    continue
        os.remove(p)
    pid = C.find_appxml_product(cfg)
    files = C.product_files(pid, cfg)
    todo = [f for f in files if f["fileName"] not in st["appxml_done"]]
    C.log("Publications (%s): %d of %d archive files left" % (pid, len(todo), len(files)))
    pending, avg = {}, 180.0
    remote = set(store.files("work/candidates/") + store.files("work/index/") + store.files("corpus/"))
    stale_remote = set()
    for f in todo:
        if time_left() < max(900, 3 * avg):
            break
        t0 = time.time()
        try:
            z = os.path.join(tmp, f["fileName"])
            C.download(f["fileDownloadURI"], z, cfg)
            base = f["fileName"] + ".jsonl.gz"
            paths = {s: os.path.join(tmp, s + "_" + base) for s in ("candidates", "index", "corpus")}
            n = {"docs": 0, "examined_apps": 0, "claim_rows": 0, "corpus_docs": 0, "no_paragraphs": 0,
                 "claim_count_mismatch": 0}
            with gzip.open(paths["candidates"], "wt") as fc, gzip.open(paths["index"], "wt") as fi, \
                    gzip.open(paths["corpus"], "wt") as fp:
                for doc in C.split_docs(z):
                    n["docs"] += 1
                    try:  # anything unreadable in one publication: drop that publication, keep going
                        pub, kind, app = C.doc_ids(doc[:6000])
                        rows, why, corpus_line = [], None, None
                        if app in apps:
                            rows, why = candidate_rows(app, pub, kind, doc, db)
                        if pub in pubs and pub not in have:
                            paras = C.paragraphs(doc)
                            if paras:
                                corpus_line = (json.dumps({"pub": pub, "kind": kind, "date": C.pub_date(doc[:6000]),
                                                           "paragraphs":
                                                           {str(k): v for k, v in sorted(paras.items())}}),
                                               json.dumps([pub, C.ranges(paras)]))
                            else:
                                n["no_paragraphs"] += 1
                    except Exception:
                        n["unreadable"] = n.get("unreadable", 0) + 1
                        continue
                    if app in apps:
                        n["examined_apps"] += 1
                        if why != "ok":
                            n[why] = n.get(why, 0) + 1
                        for r in rows:
                            fc.write(json.dumps(r) + "\n")
                        n["claim_rows"] += len(rows)
                    if corpus_line:
                        fp.write(corpus_line[0] + "\n")
                        fi.write(corpus_line[1] + "\n")
                        have.add(pub)
                        n["corpus_docs"] += 1
            os.remove(z)
            # corpus and index for one archive file always go up in the same commit
            pending["work/candidates/" + base] = paths["candidates"]
            pending["work/index/" + base] = paths["index"]
            pending["corpus/" + base] = paths["corpus"]
            st["appxml_done"].append(f["fileName"])
            avg = 0.7 * avg + 0.3 * (time.time() - t0)
            C.log("[PUB] %s %s (%.0fs)" % (f["fileName"], json.dumps(n), time.time() - t0))
        except Exception as e:  # the whole weekly file is unreadable: skip it for good, never retry in a loop
            C.log("[PUB] SKIPPED %s: %s" % (f["fileName"], str(e)[:300]))
            base = f["fileName"] + ".jsonl.gz"
            for x in [os.path.join(tmp, f["fileName"])] + [os.path.join(tmp, k + "_" + base) for k in ("candidates", "index", "corpus")]:
                if os.path.exists(x):
                    os.remove(x)
            for k in ("work/candidates/", "work/index/", "corpus/"):
                pending.pop(k + base, None)
                if k + base in remote:
                    stale_remote.add(k + base)  # left by an older build: remove it so it can never be read
            st["appxml_done"].append(f["fileName"])
            st.setdefault("appxml_skipped", []).append(f["fileName"])
            continue
        if len(pending) >= 3 * COMMIT_EVERY:
            pending["state/state.json"] = state_file(st, tmp)
            store.put(pending, "publications through %s" % f["fileName"], delete=sorted(stale_remote))
            stale_remote = set()
            for p in pending.values():
                if os.path.exists(p) and not p.endswith("state_out.json"):
                    os.remove(p)
            pending = {}
    if pending or stale_remote:
        pending["state/state.json"] = state_file(st, tmp)
        store.put(pending, "publications", delete=sorted(stale_remote))
    db.close()
    return len(st["appxml_done"]) == len(files)


# --- stage 3 ------------------------------------------------------------------------------------

WORD = re.compile(r"[a-z0-9]+")


def norm(t):
    return " " + " ".join(WORD.findall(t.lower())) + " "


def quote_matches(quote, para):
    """None if the quote cannot be checked; else whether every substantial fragment of it is in the paragraph."""
    frags = [norm(f) for f in re.split(r"\.\.\.|…|\[[^\]]*\]", quote)]
    frags = [f for f in frags if len(f.split()) >= 4]
    if not frags:
        return None
    p = norm(para)
    return all(f in p for f in frags)


def shingles(t, n=4):
    w = norm(t).split()
    return {" ".join(w[i:i + n]) for i in range(max(0, len(w) - n + 1))}


def is_claim_quote(quote, claim_text):
    """True when the quoted words are (nearly all) the claim's own wording, i.e. the examiner quoted the claim."""
    q = shingles(quote)
    if not q:
        return norm(quote).strip() in norm(claim_text)
    return len(q & shingles(claim_text)) >= 0.8 * len(q)


AUDIT_N = int(os.environ.get("PM_AUDIT_N", "1000"))
AUDIT_TEST_SHARE = 0.7  # of the audit sample: 70% strict test rows, 30% loose train rows
TEST_SHARE = float(os.environ.get("PM_TEST_SHARE", "0.06"))  # newest share of strict applications held out


AUDIT = {}
FINAL_MIN = int(os.environ.get("PM_FINAL_MIN", "40"))  # minutes a run needs left to work on the final join
CKPT_MARGIN = int(os.environ.get("PM_CKPT_MARGIN", "1500"))  # seconds kept free to save a checkpoint
SPLITS = ("train", "test", "train_after_cutoff")
CKPT = "work/final/checkpoint.pkl.gz"
try:
    import orjson
    loads = orjson.loads
except ImportError:  # local tests
    loads = json.loads


def current_remote(store, prefix, done_key, skipped_key):
    """Remote work files written by this build (their weekly file is done and was not skipped)."""
    st = STATE[0] or {}
    skipped = {x[0] if isinstance(x, list) else x for x in st.get(skipped_key) or []}
    ok = set(st.get(done_key) or []) - skipped
    return sorted(p for p in store.files(prefix)
                  if p.endswith(".jsonl.gz") and os.path.basename(p)[:-len(".jsonl.gz")] in ok)


def save_ckpt(store, tmp, st, ck, extra=None):
    p = os.path.join(tmp, "checkpoint.pkl.gz")
    with gzip.open(p, "wb", compresslevel=3) as f:
        pickle.dump(ck, f, protocol=pickle.HIGHEST_PROTOCOL)
    files = dict(extra or {})
    files[CKPT] = p
    files["state/state.json"] = state_file(st, tmp)
    store.put(files, "final join checkpoint: %s" % ck["phase"])
    C.log("Final join checkpoint saved (phase %s, %d files done)" % (ck["phase"], len(ck.get("done", ()))))


def load_ckpt(store, tmp):
    if CKPT not in store.files("work/final/"):
        return None
    local = store.get(CKPT, os.path.join(tmp, "ck"))
    with gzip.open(local, "rb") as f:
        ck = pickle.load(f)
    os.remove(local)
    return ck


def low_time():
    return time_left() < CKPT_MARGIN


def final_p1(store, tmp, st, ck, cand):
    """Pass 1 over the candidates: families, which publication of each application to use, strict office-action
    dates, every examiner quote to check, and audit candidates."""
    sample_apps = ck.get("sample_apps")
    if sample_apps is None:
        sample_apps = set()
        for path in store.files("work/samples/"):
            local = store.get(path, os.path.join(tmp, "samp"))
            with gzip.open(local, "rt") as f:
                for line in f:
                    try:
                        sample_apps.add(json.loads(line)["app"])
                    except Exception:
                        continue
            os.remove(local)
        ck.update(sample_apps=sample_apps, fam=C.Families(), best={}, sdates={}, need={}, claim_quotes=0,
                  acands={}, done=[])
    fam, best, sdates, need, acands = ck["fam"], ck["best"], ck["sdates"], ck["need"], ck["acands"]
    done = set(ck["done"])
    for path in cand:
        if path in done:
            continue
        if low_time():
            return False
        base = os.path.basename(path)
        local = store.get(path, os.path.join(tmp, "cand"))
        with gzip.open(local, "rb") as f:
            for line in f:
                try:
                    r = loads(line)
                    app = r["application"]
                    for x in r["related"]:
                        fam.union(app, x)
                    b = best.get(app)
                    if b is None or (r["kind"].startswith("A1") and not b.startswith("A1")):
                        best[app] = "%s|%s|%s" % (r["kind"], r["publication"], base)
                    date = r.get("office_action_date") or ""
                    if r.get("strict_answers") and date:
                        sdates[app] = date
                    for key, q in (r.get("quotes") or {}).items():
                        if is_claim_quote(q, r.get("claim_text_with_parents") or r.get("claim_text") or ""):
                            ck["claim_quotes"] += 1
                            continue  # the examiner quoted the claim, not the reference: treat as no quote
                        pub, n = key.split("|")
                        need.setdefault(pub, {}).setdefault(n, []).append((app, q))
                    if app in sample_apps:
                        sc = hashlib.sha1(r["id"].encode()).hexdigest()
                        tier = "s" if r.get("strict_answers") else "l"
                        old = acands.get((app, tier))
                        if old is None or sc < old[0]:
                            acands[(app, tier)] = (sc, r["id"], (r.get("strict_answers") or []) + r["answers"], date)
                except Exception:
                    continue
        os.remove(local)
        ck["done"].append(path)
        done.add(path)
    ds = sorted(sdates.values())  # time split: the newest share of strictly parsed applications is the test period
    cutoff = ds[int(len(ds) * (1 - TEST_SHARE))] if ds else "9999"
    test_fams = {fam.find(a) for a, d in sdates.items() if d >= cutoff}
    pools = {"test": [], "train": []}
    for (app, tier), (sc, rid, answers, date) in acands.items():
        f = fam.find(app)
        if f in test_fams:
            if tier == "s" and date >= cutoff:
                pools["test"].append((sc, rid, answers))
        elif date < cutoff:
            pools["train"].append((sc, rid, answers))
    n_test = int(AUDIT_N * AUDIT_TEST_SHARE)
    pool = sorted(pools["test"])[:int(n_test * 1.6)] + sorted(pools["train"])[:int((AUDIT_N - n_test) * 1.6)]
    want = {}
    for _, _, answers in pool:
        for q, n in answers:
            want.setdefault(q, set()).add(str(n))
    C.log("Test period: office actions on or after %s; %d test families; %d quoted citations to check" % (
        cutoff, len(test_fams), sum(len(v) for d in need.values() for v in d.values())))
    for k in ("sample_apps", "sdates", "acands"):
        ck.pop(k, None)
    ck.update(phase="q", done=[], cutoff=cutoff, test_fams=test_fams, audit_ids={x[1] for x in pool}, want=want,
              bad={}, good={}, verified=set(), bad_keys=set(), paras={})
    return True


def final_q(store, tmp, st, ck):
    """Look up every quoted (publication, paragraph) in the corpus, and the paragraphs the audit rows need."""
    need, want = ck["need"], ck["want"]
    bad, good, verified, bad_keys, paras = ck["bad"], ck["good"], ck["verified"], ck["bad_keys"], ck["paras"]
    done = set(ck["done"])
    for path in current_remote(store, "corpus/", "appxml_done", "appxml_skipped"):
        if path in done:
            continue
        if low_time():
            return False
        local = store.get(path, os.path.join(tmp, "corp"))
        with gzip.open(local, "rb") as f:
            for line in f:
                pub = line[9:20].decode("ascii", "ignore")  # lines start with {"pub": "<11 digits>"
                if pub not in need and pub not in want:
                    continue
                try:
                    d = loads(line)
                    pub = d["pub"]
                    pg = d["paragraphs"]
                except Exception:
                    continue
                for n in want.get(pub, ()):
                    if n in pg:
                        paras["%s|%s" % (pub, n)] = pg[n]
                for n, items in need.get(pub, {}).items():
                    para = pg.get(n)
                    for app, q in items:
                        ok = quote_matches(q, para) if para else False
                        if ok is True:
                            good[app] = good.get(app, 0) + 1
                            verified.add((app, pub + "|" + n))
                        elif ok is False:
                            bad[app] = bad.get(app, 0) + 1
                            bad_keys.add((app, pub + "|" + n))
        os.remove(local)
        ck["done"].append(path)
        done.add(path)
    ck.pop("need", None)
    ck.pop("want", None)
    ck.update(phase="p2", done=[], out_names=[], audit_rows=[], shard_no={s: 0 for s in SPLITS}, stats=None)
    return True


def final_p2(store, tmp, st, ck, cand):
    """Pass 2: check every answer against the corpus, assign the split, write the final rows (resumable)."""
    index = {}
    for path in current_remote(store, "work/index/", "appxml_done", "appxml_skipped"):
        local = store.get(path, os.path.join(tmp, "dl"))
        with gzip.open(local, "rb") as f:
            for line in f:
                try:
                    pub, spec = loads(line)
                except Exception:
                    continue
                index.setdefault(pub, spec)
        os.remove(local)
    fam, best, cutoff, test_fams = ck["fam"], ck["best"], ck["cutoff"], ck["test_fams"]
    bad, good, verified, bad_keys = ck["bad"], ck["good"], ck["verified"], ck["bad_keys"]
    stats = ck["stats"] or {
        "applications": len(best), "test_cutoff_office_action_date": cutoff, "rows": 0, "answers": 0,
        "rows_by_split": {s: 0 for s in SPLITS}, "answers_by_split": {s: 0 for s in SPLITS},
        "train_rows_with_strict_answers": 0, "rows_with_quote_verified_answer": 0,
        "quoted_citations_checked": sum(bad.values()) + sum(good.values()),
        "quoted_citations_matching": sum(good.values()), "claim_language_quotes_ignored": ck["claim_quotes"],
        "applications_with_a_quote_mismatch": len(bad), "loose_answers_dropped_quote_mismatch": 0,
        "loose_answers_dropped_paragraph_missing": 0, "rows_scrapped_no_answer_left": 0,
        "test_family_rows_not_used": 0, "unreadable_rows": 0, "corpus_publications": len(index)}
    ck["stats"] = stats
    audit_rows, shard_no = ck["audit_rows"], ck["shard_no"]
    writers, counts, new_files = {}, {s: 0 for s in SPLITS}, {}

    def writer(split):
        if split not in writers or counts[split] >= ROWS_PER_SHARD:
            if split in writers:
                writers[split].close()
            shard_no[split] += 1
            counts[split] = 0
            path = os.path.join(tmp, "%s-%05d.jsonl.gz" % (split, shard_no[split]))
            writers[split] = gzip.open(path, "wt")
            new_files["%s/%s-%05d.jsonl.gz" % (split, split, shard_no[split])] = path
        return writers[split]

    def present(q, n):
        return q in index and C.in_ranges(index[q], n)

    def flush():
        for w in writers.values():
            w.close()
        writers.clear()
        ck["out_names"].extend(new_files)

    done = set(ck["done"])
    for path in cand:
        if path in done:
            continue
        if low_time():
            flush()
            save_ckpt(store, tmp, st, ck, extra=new_files)
            return False
        base = os.path.basename(path)
        local = store.get(path, os.path.join(tmp, "cand"))
        seen = set()
        with gzip.open(local, "rb") as f:
            for line in f:
                try:  # any unreadable row is dropped
                    r = loads(line)
                    app = r["application"]
                    if best[app] != "%s|%s|%s" % (r["kind"], r["publication"], base) or r["id"] in seen:
                        continue
                    seen.add(r["id"])
                    loose = []
                    for q, n in r["answers"]:
                        if (app, "%s|%d" % (q, n)) in bad_keys:
                            stats["loose_answers_dropped_quote_mismatch"] += 1
                        elif not present(q, n):
                            stats["loose_answers_dropped_paragraph_missing"] += 1
                        else:
                            loose.append([q, n])
                    strict = r.get("strict_answers")
                    if strict and (app in bad or not all(present(q, n) for q, n in strict)):
                        strict = None  # strict tier: one bad quote or missing paragraph disqualifies it
                    family = fam.find(app)
                    date = r.get("office_action_date") or ""
                    if family in test_fams:
                        if not (strict and date >= cutoff):
                            stats["test_family_rows_not_used"] += 1
                            continue  # keeps every test family entirely out of training
                        split, answers = "test", strict
                    else:
                        if not loose:
                            stats["rows_scrapped_no_answer_left"] += 1
                            continue
                        split, answers = ("train" if date < cutoff else "train_after_cutoff"), loose
                    row = {k: r.get(k) for k in ("id", "application", "publication", "claim_number", "claim_text",
                                                 "claim_text_with_parents", "independent", "filed",
                                                 "effective_date", "office_action_date", "art_unit")}
                    row["answers"] = answers
                    row["strict_answers"] = strict
                    row["quote_verified"] = [[q, n] for q, n in answers if (app, "%s|%d" % (q, n)) in verified]
                    row["family"] = family
                    writer(split).write(json.dumps(row) + "\n")
                    if r["id"] in ck["audit_ids"] and len(audit_rows) < AUDIT_N:
                        audit_rows.append(dict(row, split=split, cited_paragraph_text={
                            "%s|%d" % (q, n): ck["paras"].get("%s|%d" % (q, n)) for q, n in answers}))
                    counts[split] += 1
                    stats["rows"] += 1
                    stats["answers"] += len(answers)
                    stats["rows_by_split"][split] += 1
                    stats["answers_by_split"][split] += len(answers)
                    stats["train_rows_with_strict_answers"] += bool(split != "test" and strict)
                    stats["rows_with_quote_verified_answer"] += bool(row["quote_verified"])
                except Exception:
                    stats["unreadable_rows"] += 1
        os.remove(local)
        ck["done"].append(path)
        done.add(path)
    flush()
    out_files = dict(new_files)
    audit_apps = {r["application"] for r in audit_rows}
    texts = {}
    for path in store.files("work/samples/"):
        local = store.get(path, os.path.join(tmp, "samp"))
        with gzip.open(local, "rt") as f:
            for line in f:
                try:
                    x = json.loads(line)
                except Exception:
                    continue
                if x.get("app") in audit_apps and x.get("text"):
                    texts.setdefault(x["app"], x["text"])
        os.remove(local)
    ap = os.path.join(tmp, "audit.jsonl.gz")
    with gzip.open(ap, "wt") as f:
        for r in audit_rows:
            r["office_action_text"] = texts.get(r["application"])
            f.write(json.dumps(r) + "\n")
    out_files["audit/audit.jsonl.gz"] = ap
    C.log("Audit sample: %d rows" % len(audit_rows))
    sp = os.path.join(tmp, "stats.json")
    with open(sp, "w") as f:
        json.dump(stats, f, indent=1)
    out_files["stats.json"] = sp
    out_files["README.md"] = os.path.join(HERE, "DATASET_README.md")
    out_files["evaluate.py"] = os.path.join(HERE, "evaluate.py")
    st["final_done"] = True
    out_files["state/state.json"] = state_file(st, tmp)
    keep = set(ck["out_names"]) | set(out_files)
    stale = [f for d in SPLITS for f in store.files(d + "/") if f not in keep]
    live = set(current_remote(store, "corpus/", "appxml_done", "appxml_skipped"))
    stale += [f for f in store.files("corpus/") if f not in live]  # answer-bank files from older builds
    if CKPT in store.files("work/final/"):
        stale.append(CKPT)
    store.put(out_files, "final dataset", delete=stale)
    C.log("Done:", json.dumps(stats))
    return stats


def run_final(store, st, tmp):
    C.log("Final join ...")
    ck = load_ckpt(store, tmp) or {"phase": "p1"}
    if ck.get("parser") not in (None, C.P.VERSION):
        ck = {"phase": "p1"}  # a checkpoint from an older build
    ck["parser"] = C.P.VERSION
    cand = current_remote(store, "work/candidates/", "appxml_done", "appxml_skipped")
    if ck["phase"] == "p1" and not final_p1(store, tmp, st, ck, cand):
        save_ckpt(store, tmp, st, ck)
        return None
    if ck["phase"] == "q":
        if not final_q(store, tmp, st, ck):
            save_ckpt(store, tmp, st, ck)
            return None
        if low_time():
            save_ckpt(store, tmp, st, ck)
            return None
    return final_p2(store, tmp, st, ck, cand) or None  # None: checkpointed, continue in the next run


def main(store=None):
    tmp = os.environ["PM_WORK"]
    os.makedirs(tmp, exist_ok=True)
    store = store or HFStore()
    st = load_state(store, tmp)
    if st.get("parser") != C.P.VERSION:  # labels were made by an older parser: redo them (files are overwritten)
        C.log("Parser version changed (%s -> %s): re-parsing all office actions" % (st.get("parser"), C.P.VERSION))
        st.update({"parser": C.P.VERSION, "oact_done": [], "appxml_done": [], "final_done": False})
    if st.get("build") != 2:  # build 1 reused an older build's paragraph index and leaked its skipped weeks: redo stage 2
        C.log("Build fix: redoing the publication stage (office-action labels are kept)")
        st.update({"build": 2, "appxml_done": [], "appxml_skipped": [], "final_done": False})
    STATE[0] = st
    if len(sys.argv) > 1 and sys.argv[1] == "status":
        print(json.dumps({"oact_done": len(st["oact_done"]), "appxml_done": len(st["appxml_done"]),
                          "final_done": st["final_done"]}))
        return "status"
    if len(sys.argv) > 1 and sys.argv[1] == "rejoin":
        run_final(store, st, tmp)
        shutil.copyfile(os.path.join(tmp, "audit.jsonl.gz"), os.path.join(HERE, "audit.jsonl.gz"))
        return "complete"
    if st["final_done"]:
        C.log("Dataset already complete.")
        return "complete"
    cfg = C.curl_config(os.environ["USPTO_API_KEY"])
    if not run_oact(store, st, cfg, tmp):
        return "continue"
    if not run_appxml(store, st, cfg, tmp):
        return "continue"
    if time_left() < FINAL_MIN * 60:
        return "continue"
    return "complete" if run_final(store, st, tmp) is not None else "continue"


if __name__ == "__main__":
    result = main()
    print("RESULT=" + result)
    gh = os.environ.get("GITHUB_OUTPUT")
    if gh:
        with open(gh, "a") as f:
            f.write("result=%s\n" % result)
