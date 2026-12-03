"""Print office-action texts of given audit rows, base64-encoded, for local debugging.
    PM_IDS="18278034-2" python tools/oadump.py"""
import base64, gzip, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cloud
ids = set(os.environ["PM_IDS"].split())
p = cloud.HFStore().get("audit/audit.jsonl.gz", "dl")
out = [json.loads(l) for l in gzip.open(p, "rt")]
out = [r for r in out if r["id"] in ids]
blob = base64.b64encode(gzip.compress(json.dumps(out).encode())).decode()
for i in range(0, len(blob), 3000):
    print("OADUMP:" + blob[i:i + 3000])
