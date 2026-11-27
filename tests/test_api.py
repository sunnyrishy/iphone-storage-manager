"""End-to-end test against the mock phone. Run: python3 tests/test_api.py (starts its own helper)."""
import hashlib, json, os, subprocess, sys, tempfile, time, urllib.request, urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT = 8798
B = f"http://127.0.0.1:{PORT}"
home = tempfile.mkdtemp()
env = dict(os.environ, HOME=home, USERPROFILE=home, NO_PROXY="*", no_proxy="*")
proc = subprocess.Popen([sys.executable, str(ROOT / "helper/server.py"), "--mock", "--no-browser", "--port", str(PORT)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

import http.client
def keepalive_regression():
    """POST with a body to an endpoint that ignores it, then reuse the same connection."""
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
    c.request("POST", "/api/scan", body="{}", headers={"X-Token": TOKEN, "Content-Type": "application/json"}); r1 = c.getresponse(); r1.read()
    c.request("GET", "/api/status", headers={"X-Token": TOKEN}); r2 = c.getresponse(); r2.read()
    return r1.status in (200, 409) and r2.status == 200

def call(path, body=None, token=True, raw=False):
    req = urllib.request.Request(B + path, data=json.dumps(body).encode() if body is not None else None, method="POST" if body is not None else "GET")
    if token: req.add_header("X-Token", TOKEN)
    try:
        r = opener.open(req, timeout=20)
        data = r.read()
        return r.status, (data if raw else json.loads(data))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")

def wait_job(jid):
    while True:
        _, j = call(f"/api/jobs/{jid}")
        if j["state"] != "running": return j
        time.sleep(0.1)

fails = []
def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond: fails.append(name)

try:
    for _ in range(60):
        try: opener.open(B + "/api/ping", timeout=1); break
        except Exception: time.sleep(0.5)
    TOKEN = (Path(home) / ".iphone-storage-manager/token").read_text().strip()

    check("kept-alive connection survives a POST body", keepalive_regression())
    check("ping works without token", call("/api/ping", token=False)[0] == 200)
    check("status rejects missing token", call("/api/status", token=False)[0] == 401)
    st = call("/api/status")[1]
    check("status connected + mock device", st["state"] == "connected" and st["device"]["mock"] and st["device"]["total"] > 0)

    j = wait_job(call("/api/scan", {})[1]["id"])
    check("scan finishes", j["state"] == "done")
    lib = call("/api/library")[1]["library"]
    files = lib["files"]
    check("scan found files incl. read-only system folders", len(files) > 50 and any(f[3] == "p" for f in files))
    phone = Path(home) / ".iphone-storage-manager/mock-phone"

    pics = [f for f in files if f[0].startswith("/DCIM/100APPLE/")][:3]
    paths = [f[0] for f in pics]
    dest = Path(home) / "out"
    # copy only: nothing deleted
    j = wait_job(call("/api/transfer", {"paths": paths, "dest": str(dest), "deleteAfter": False})[1]["id"])
    check("copy-only done", j["state"] == "done" and j["counts"]["copied"] == 3)
    check("copy-only keeps files on phone", all((phone / p.lstrip("/")).exists() for p in paths))
    sha = lambda p: hashlib.sha1(Path(p).read_bytes()).hexdigest()
    check("copies are byte-identical", all(sha(dest / p.lstrip("/")) == sha(phone / p.lstrip("/")) for p in paths))
    check("mtime preserved", all(int((dest / p.lstrip('/')).stat().st_mtime) == f[2] for p, f in zip(paths, pics)))

    # re-run is resumable (already verified) and then move deletes
    j = wait_job(call("/api/transfer", {"paths": paths, "dest": str(dest), "deleteAfter": True})[1]["id"])
    check("move deletes from phone after verify", j["counts"]["moved"] == 3 and not any((phone / p.lstrip("/")).exists() for p in paths))
    check("moved files still on laptop", all((dest / p.lstrip("/")).exists() for p in paths))
    lib2 = call("/api/library")[1]["library"]["files"]
    check("library updated after move", not any(f[0] in paths for f in lib2))

    # corrupted copy must not delete: tamper by making dest dir read-only is flaky; instead pre-place wrong-size file -> recopied correctly
    victim = [f[0] for f in files if f[0].startswith("/DCIM/101APPLE/")][0]
    lp = dest / victim.lstrip("/"); lp.parent.mkdir(parents=True, exist_ok=True); lp.write_bytes(b"garbage")
    j = wait_job(call("/api/transfer", {"paths": [victim], "dest": str(dest), "deleteAfter": True})[1]["id"])
    check("stale partial copy is replaced then verified", j["counts"]["moved"] == 1 and sha(lp) != hashlib.sha1(b"garbage").hexdigest())

    # protected locations
    prot = "/PhotoData/Photos.sqlite"
    s, r = call("/api/delete", {"paths": [prot], "confirm": "DELETE"})
    j = wait_job(r["id"])
    check("delete refuses protected path", j["counts"]["failed"] == 1 and (phone / "PhotoData/Photos.sqlite").exists())
    j = wait_job(call("/api/transfer", {"paths": [prot], "dest": str(dest), "deleteAfter": True})[1]["id"])
    check("move of read-only location copies but never deletes", j["counts"]["copied"] == 1 and (phone / "PhotoData/Photos.sqlite").exists())

    # confirmation + bad paths
    check("delete needs confirmation", call("/api/delete", {"paths": [paths[0]]})[0] == 400)
    for bad in ("/DCIM/../PhotoData/Photos.sqlite", "relative/path", "/DCIM//x", "/DCIM/100APPLE/../../x"):
        s, _ = call("/api/delete", {"paths": [bad], "confirm": "DELETE"})
        check(f"rejects bad path {bad}", s in (400, 500))

    # real delete
    d = [f[0] for f in files if f[0].startswith("/Recordings/")][:2]
    j = wait_job(call("/api/delete", {"paths": d, "confirm": "DELETE"})[1]["id"])
    check("delete removes files", j["counts"]["deleted"] == 2 and not any((phone / p.lstrip("/")).exists() for p in d))
    check("delete reports freed bytes", j["freedBytes"] > 0 and j["freedBytes"] == sum(i["size"] for i in j["items"]))
    check("delete reports free space gained", j["freeAfter"] - j["freeBefore"] == j["freedBytes"])
    s, lib = call("/api/library")
    check("library free space refreshed after delete", lib["library"]["device"]["free"] == j["freeAfter"])

    # self test: write a temp file, delete it, free space comes back, nothing left behind
    j = wait_job(call("/api/selftest", {"size": 4 * 1024 * 1024})[1]["id"])
    r = j["result"]
    check("selftest passes", j["state"] == "done" and r["spaceReturned"] and r["writeShowedUp"])
    check("selftest leaves nothing behind", not list((phone / "Downloads").glob("Offload-test-*")))

    # media streaming with Range support (video/audio preview)
    vid = [f[0] for f in files if f[0].endswith(".MOV")][-1]
    full = (phone / vid.lstrip("/")).read_bytes()
    def rng(h):
        req = urllib.request.Request(B + "/api/media?token=" + TOKEN + "&path=" + vid, headers=h)
        try:
            r = opener.open(req, timeout=20); return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e: return e.code, e.headers, b""
    s, hd, body = rng({})
    check("media: full file", s == 200 and body == full and hd["Accept-Ranges"] == "bytes")
    s, hd, body = rng({"Range": "bytes=10-99"})
    check("media: byte range", s == 206 and body == full[10:100] and hd["Content-Range"] == f"bytes 10-99/{len(full)}")
    s, hd, body = rng({"Range": "bytes=%d-" % (len(full) - 5)})
    check("media: open-ended range", s == 206 and body == full[-5:])
    s, hd, body = rng({"Range": "bytes=-7"})
    check("media: suffix range", s == 206 and body == full[-7:])
    s, hd, body = rng({"Range": "bytes=%d-" % (len(full) + 10)})
    check("media: out-of-range gives 416", s == 416)
    req = urllib.request.Request(B + "/api/media?path=/DCIM/../x&token=" + TOKEN)
    try: s = opener.open(req).status
    except urllib.error.HTTPError as e: s = e.code
    check("media: rejects bad path", s == 400)
    req = urllib.request.Request(B + "/api/media?path=" + vid)
    try: s = opener.open(req).status
    except urllib.error.HTTPError as e: s = e.code
    check("media: needs token", s == 401)

    # thumbnails
    s, data = call("/api/thumb?path=" + [f[0] for f in files if f[0].endswith(".PNG")][5], raw=True)
    check("thumbnail served", s == 200 and len(data) > 100)
    # static UI + host check
    r = opener.open(B + "/", timeout=5) if (ROOT / "web/index.html").exists() else None
    check("UI served", r is None or r.status == 200)
    req = urllib.request.Request(B + "/api/ping", headers={"Host": "evil.example"})
    try: s = opener.open(req, timeout=5).status
    except urllib.error.HTTPError as e: s = e.code
    check("rejects foreign Host header (DNS rebinding)", s == 403)
    # CORS
    req = urllib.request.Request(B + "/api/ping", headers={"Origin": "https://foo.vercel.app"})
    check("CORS allows *.vercel.app", opener.open(req).headers.get("Access-Control-Allow-Origin") == "https://foo.vercel.app")
    req = urllib.request.Request(B + "/api/ping", headers={"Origin": "https://evil.com"})
    check("CORS blocks other origins", opener.open(req).headers.get("Access-Control-Allow-Origin") is None)
finally:
    proc.terminate()

print("\n%d failed" % len(fails) if fails else "\nall passed")
sys.exit(1 if fails else 0)
