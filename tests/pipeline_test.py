"""End-to-end pipeline test on synthetic data (12 applications, 2 weekly files of each kind, one family link).
    python3 tests/pipeline_test.py full   # one uninterrupted pass
    python3 tests/pipeline_test.py ckpt   # final join forced to checkpoint between every file
Both must print identical ROWS lines.  Run with PM_FINAL_MIN=0 PM_CKPT_MARGIN=0."""
import io, json, os, sys, zipfile, gzip, tempfile, shutil, itertools
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODE = sys.argv[1] if len(sys.argv) > 1 else "full"
T = tempfile.mkdtemp(); os.environ["PM_WORK"] = os.path.join(T, "work")
sys.path.insert(0, REPO)
import cloud, collector as C


def oa(ref_pub, name):
    return ("UNITED STATES PATENT AND TRADEMARK OFFICE. DETAILED ACTION. Claims 1-2 are pending in this application.\n"
            "Claim Rejections - 35 USC 103. Claims 1-2 are rejected under 35 U.S.C. 103 as being unpatentable over "
            "%s et al. (US %s/%s).\n"
            "Regarding claim 1, %s teaches a widget comprising a gear (%s, para [0009]-[0010]) and a spring (%s, [0024]).\n"
            "Regarding claim 2, %s teaches the widget of claim 1, wherein the spring is steel (%s, [0030]).\n" % (
                name, ref_pub[:4], ref_pub[4:], name, name, name, name, name)) + "Filler text. " * 50


def pubdoc(pub, app, claims, paras, rel=None):
    cl = "".join('<claim id="CLM-%05d" num="%05d"><claim-text>%d. %s</claim-text></claim>' % (i, i, i, t)
                 for i, t in claims)
    pr = "".join('<p id="p-%04d" num="%04d">%s</p>' % (n, n, t) for n, t in paras)
    relx = ('<us-related-documents><continuation><relation><parent-doc><document-id><doc-number>%s</doc-number>'
            '<date>20180101</date></document-id></parent-doc></relation></continuation></us-related-documents>' % rel
            ) if rel else ""
    return ('<?xml version="1.0"?>\n<us-patent-application><us-bibliographic-data-application>'
            '<publication-reference><document-id><country>US</country><doc-number>%s</doc-number><kind>A1</kind>'
            '<date>20200102</date></document-id></publication-reference>'
            '<application-reference appl-type="utility"><document-id><doc-number>%s</doc-number></document-id>'
            '</application-reference>%s</us-bibliographic-data-application><description>%s</description>'
            '<claims>%s</claims></us-patent-application>\n') % (pub, app, relx, pr, cl)


apps = ["172480%02d" % i for i in range(12)]
refs = ["2015010%04d" % i for i in range(12)]
oa_zips, pub_zips = [], []
for part in range(2):
    recs = [{"patentApplicationNumber": apps[i], "documentCode": "CTNF", "oaText": oa(refs[i], "Smith"),
             "groupArtUnitNumber": 3600, "filingDate": "2021-01-05",
             "sections": {"submissionDate": "2022-%02d-01" % (i + 1)}} for i in range(part * 6, part * 6 + 6)]
    p = os.path.join(T, "oa%d.zip" % part)
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("w.json", "\n".join(json.dumps(r) for r in recs) + "\n")
    oa_zips.append(p)
    docs = ""
    for i in range(part * 6, part * 6 + 6):
        docs += pubdoc("202100%05d" % i, apps[i], [(1, "A widget comprising a gear and a spring."),
                       (2, 'The widget of <claim-ref idref="CLM-00001">claim 1</claim-ref>, wherein the spring is steel.')],
                       [(1, "x")], rel=apps[i - 1] if i % 6 == 5 else None)
        docs += pubdoc(refs[i], "140000%02d" % i, [(1, "Old.")], [(n, "Smith %d gears springs." % n) for n in range(1, 41)])
    p = os.path.join(T, "pub%d.zip" % part)
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("ipa.xml", docs)
    pub_zips.append(p)

C.product_files = lambda pid, cfg: [{"fileName": ("oa%d.zip" if pid == "OACT" else "pub%d.zip") % k,
                                     "fileDownloadURI": C.API + "/x/%s/%d" % (pid, k)} for k in range(2)]
C.find_appxml_product = lambda cfg: "APPXML"
C.download = lambda url, dest, cfg: shutil.copyfile((oa_zips if "/OACT/" in url else pub_zips)[int(url[-1])], dest)
os.environ["USPTO_API_KEY"] = "dummy"
cloud.TEST_SHARE = 0.2
store = cloud.LocalStore(os.path.join(T, "hf"))
if MODE == "ckpt":
    tick = itertools.count()
    cloud.low_time = lambda: next(tick) % 2 == 1  # every other check says time is up
runs = 0
while True:
    runs += 1
    res = cloud.main(store)
    if res == "complete" or runs > 40:
        break
rows = []
for split in cloud.SPLITS:
    for f in store.files(split + "/"):
        for line in gzip.open(os.path.join(store.root, f), "rt"):
            r = json.loads(line)
            rows.append((split, r["id"], json.dumps(r["answers"]), r["strict_answers"] is not None,
                         r["effective_date"], r["family"]))
st = json.load(open(os.path.join(store.root, "stats.json")))
print("RUNS", runs, res)
print("STATS", json.dumps({k: st[k] for k in ("rows", "rows_by_split", "test_cutoff_office_action_date")}))
print("ROWS", json.dumps(sorted(rows)))
print("LEFTOVER_CKPT", cloud.CKPT in store.files("work/final/"))
assert res == "complete" and st["rows"] == 24 and not (cloud.CKPT in store.files("work/final/")), "pipeline test failed"
print("PASS")
