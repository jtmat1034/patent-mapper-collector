"""Print the office-action text of given audit rows around given terms.
    PM_IDS="18278034-2 18643311-19" PM_TERMS="Sannan,0232681" python tools/oatext.py"""
import gzip, json, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cloud
ids = set(os.environ["PM_IDS"].split())
terms = [t for t in os.environ.get("PM_TERMS", "").split(",") if t]
s = cloud.HFStore()
p = s.get("audit/audit.jsonl.gz", "dl")
for line in gzip.open(p, "rt"):
    r = json.loads(line)
    if r["id"] not in ids:
        continue
    t = r.get("office_action_text") or ""
    print("ROW %s answers=%s len=%d" % (r["id"], r["answers"], len(t)))
    for m in re.finditer(r"rejected under[^.]{0,400}", t):
        print("STMT", re.sub(r"\s+", " ", t[max(0, m.start() - 120):m.end()]))
    for term in terms:
        for m in list(re.finditer(re.escape(term), t))[:8]:
            print("HIT[%s]" % term, re.sub(r"\s+", " ", t[max(0, m.start() - 250):m.end() + 250]))
