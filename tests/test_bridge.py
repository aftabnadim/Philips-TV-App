"""End-to-end test, entirely in memory: phone request -> bridge HTTP handler -> TV client -> simulated Philips TV.

Run:  python3 tests/test_bridge.py
"""
import base64
import hashlib
import hmac
import http.client
import io
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE)); sys.path.insert(0, HERE)
os.environ["PHILIPS_REMOTE_CONFIG"] = os.path.join(tempfile.mkdtemp(), "cfg.json")
import philips_remote as pr                     # noqa: E402
from fake_tv import FakeTV, connection_factory  # noqa: E402

fails, n = 0, 0
def check(name, ok, detail=""):
    global fails, n
    n += 1
    if not ok: fails += 1
    print("PASS" if ok else "FAIL", name, "" if ok else detail)

# --- 1. digest implementation against the RFC 2617 section 3.5 worked example (independent reference)
d = pr.DigestAuth("Mufasa", "Circle Of Life")
d.challenge = pr.DigestAuth.parse('Digest realm="testrealm@host.com", qop="auth,auth-int", '
                                  'nonce="dcd98b7102dd2f0e8b11d0f600bfb0c093", opaque="5ccc069c403ebaf9f0171e9517f40e41"')
_orig = pr.secrets.token_hex
pr.secrets.token_hex = lambda k=8: "0a4f113b"
hdr = d.header("GET", "/dir/index.html")
pr.secrets.token_hex = _orig
check("digest matches RFC 2617 example", 'response="6629fae49393a05397450978507c4ef1"' in hdr and "nc=00000001" in hdr, hdr)

# --- 2. pairing signature formula (ha-philipsjs: base64 of the raw HMAC-SHA1 digest)
exp = base64.b64encode(hmac.new(pr.AUTH_SHARED_KEY, b"1700000000" + b"1234", hashlib.sha1).digest()).decode()
check("pairing signature formula", pr.pairing_signature(1700000000, "1234") == exp)
check("shared key length", len(pr.AUTH_SHARED_KEY) == 64, len(pr.AUTH_SHARED_KEY))

# --- route the bridge's HTTP(S) connections to the simulated TV
tv = FakeTV()
Fake = connection_factory(tv)
http.client.HTTPSConnection = Fake
http.client.HTTPConnection = Fake
bridge = pr.Bridge()
Handler = pr.make_handler(bridge)


class Sock:
    def __init__(self, raw): self.r, self.w = io.BytesIO(raw), io.BytesIO()
    def makefile(self, mode, *a, **k): return self.r if "r" in mode else self.w
    def sendall(self, b): self.w.write(b)
    def settimeout(self, t): pass
    def setsockopt(self, *a): pass


class Server:
    pass


def api(path, body=None):
    data = json.dumps(body).encode() if body is not None else b""
    method = "POST" if body is not None else "GET"
    raw = (f"{method} {path} HTTP/1.1\r\nHost: test\r\nContent-Type: application/json\r\n"
           f"Content-Length: {len(data)}\r\n\r\n").encode() + data
    s = Sock(raw)
    Handler(s, ("127.0.0.1", 50000), Server())
    out = s.w.getvalue()
    head, _, payload = out.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    ctype = [l for l in head.split(b"\r\n") if l.lower().startswith(b"content-type")]
    if ctype and b"json" in ctype[0]:
        return status, json.loads(payload)
    return status, payload.decode("utf-8", "replace")


# --- 3. web page and static files
s, html = api("/"); check("serves remote page", s == 200 and "Philips TV Remote" in html and "app.js" in html)
s, css = api("/style.css"); check("serves stylesheet", s == 200 and ".remote" in css)
s, _ = api("/../philips_remote.py"); check("blocks path traversal", s == 404, s)

# --- 4. before setup
s, js = api("/api/status"); check("status before setup", s == 200 and js["host"] is None and not js["paired"], js)
s, js = api("/api/key", {"key": "Home"}); check("key refused before setup", s == 502 and "No TV set up" in js["error"], js)
s, js = api("/api/host", {"host": "not-an-ip"}); check("invalid IP rejected", s == 400, js)

# --- 5. set host and pair
s, js = api("/api/host", {"host": "192.168.1.40"}); check("set host reads TV name", s == 200 and js["name"] == "Fake Philips 55PUS7009", js)
s, js = api("/api/key", {"key": "Home"}); check("key refused before pairing", s == 502 and "not paired" in js["error"], js)
s, js = api("/api/pair/finish", {"pin": "1234"}); check("finish without start refused", s == 502 and "Start pairing" in js["error"], js)
s, js = api("/api/pair/start", {}); check("pair start shows PIN on TV", s == 200 and tv.last_pin is not None, js)
wrong = "0000" if tv.last_pin != "0000" else "1111"
s, js = api("/api/pair/finish", {"pin": wrong}); check("wrong PIN rejected", s == 502 and "not accepted" in js["error"], js)
s, js = api("/api/pair/start", {}); pin = tv.last_pin
s, js = api("/api/pair/finish", {"pin": " " + pin + " "}); check("right PIN pairs (spaces trimmed)", s == 200 and js["status"]["paired"], js)
check("Wake-on-LAN MAC prefers enabled interface", bridge.cfg.get("mac") == "aa:bb:cc:dd:ee:ff", bridge.cfg.get("mac"))
check("config file is private (600)", oct(os.stat(os.environ["PHILIPS_REMOTE_CONFIG"]).st_mode & 0o777) == "0o600")
saved = json.load(open(os.environ["PHILIPS_REMOTE_CONFIG"]))
check("pairing persisted to disk", saved.get("password") and saved.get("username") and saved.get("host") == "192.168.1.40")

# --- 6. keys with digest auth
seq = ["CursorUp", "Confirm", "VolumeUp", "Digit7", "RedColour", "Back", "ChannelStepDown", "Source"]
for k in seq:
    api("/api/key", {"key": k})
check("keys delivered in order", tv.keys == seq, tv.keys)
tv.nonce = "rotated-nonce-123"
s, js = api("/api/key", {"key": "Home"}); check("re-authenticates after the TV rotates its nonce", s == 200 and tv.keys[-1] == "Home", js)
s, js = api("/api/key", {"key": "Netflix"}); check("undocumented key refused", s == 502 and "Unknown key" in js["error"], js)
wol = []
pr.wake_on_lan = lambda mac, host=None, repeats=3: wol.append((mac, host))
s, js = api("/api/power", {}); check("power when on: turns off with Standby", s == 200 and js["via"] == "off" and tv.keys[-1] == "Standby" and tv.power == "Standby", js)
s, js = api("/api/power", {}); check("power in quick standby: powerstate On + wake signal", s == 200 and js["via"] == "on" and tv.power == "On" and wol == [("aa:bb:cc:dd:ee:ff", "192.168.1.40")], (js, tv.power, wol))
tv.power = "Off"; wol.clear()
s, js = api("/api/power", {}); check("power in deep standby: Wake-on-LAN only", s == 200 and js["via"] == "wol" and wol == [("aa:bb:cc:dd:ee:ff", "192.168.1.40")], (js, wol))
tv.power = "On"
s, js = api("/api/text", {"text": "dune"}); check("text entry", s == 200 and tv.texts == ["dune"], js)

# --- 7. bridge restart reloads the pairing
bridge2 = pr.Bridge(); Handler = pr.make_handler(bridge2)
s, js = api("/api/key", {"key": "Info"}); check("pairing survives a bridge restart", s == 200 and tv.keys[-1] == "Info", js)

# --- 8. DIAL apps with the right Origin headers
for app in ["Netflix", "YouTube", "AmazonInstantVideo"]:
    api("/api/app", {"app": app})
check("DIAL launches apps with required Origin", tv.apps == ["Netflix", "YouTube", "AmazonInstantVideo"], tv.apps)
s, js = api("/api/app", {"app": "RakutenTV"}); check("unknown app refused", s == 502, js)

# --- 9. failures are reported clearly
tv.users.clear()
s, js = api("/api/key", {"key": "Home"}); check("stale pairing reported", s == 502 and "Pair again" in js["error"], js)
tv.reachable = False
s, js = api("/api/key", {"key": "Home"}); check("unreachable TV reported", s == 502 and "Cannot reach" in js["error"], js)
sent = []
pr.wake_on_lan = lambda mac, *a, **k: sent.append(mac)
s, js = api("/api/power", {}); check("unreachable TV: power falls back to Wake-on-LAN", s == 200 and js["via"] == "wol" and sent == ["aa:bb:cc:dd:ee:ff"], js)
saved_mac = bridge2.cfg.pop("mac")
s, js = api("/api/power", {}); check("no MAC: explains how to fix", s == 502 and "MAC address" in js["error"] and "WoWLAN" in js["error"], js)
s, js = api("/api/mac", {"mac": "AA-BB-CC-DD-EE-01"}); check("manual MAC saved and normalised", s == 200 and js["status"]["mac"] == "aa:bb:cc:dd:ee:01", js)
s, js = api("/api/mac", {"mac": "12:34"}); check("bad MAC rejected", s == 502 and "Invalid MAC" in js["error"], js)

# --- 10. Wake-on-LAN packet format
pkt = []
class U:
    def __init__(self, *a): pass
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def setsockopt(self, *a): pass
    def sendto(self, p, addr): pkt.append((p, addr))
import importlib; real = importlib.reload(pr)   # restore the real wake_on_lan
real.socket.socket = U
real.local_ip = lambda: "192.168.1.23"
n_sent = real.wake_on_lan("aa:bb:cc:dd:ee:ff", "192.168.1.40")
dests = sorted(set(a for _, a in pkt))
check("magic packet is 6×FF + 16×MAC", pkt and all(p == b"\xff" * 6 + bytes.fromhex("aabbccddeeff") * 16 for p, _ in pkt))
check("wake burst: 3 targets × ports 9 and 7 × 3 repeats", n_sent == 18 and dests == [("192.168.1.255", 7), ("192.168.1.255", 9), ("192.168.1.40", 7), ("192.168.1.40", 9), ("255.255.255.255", 7), ("255.255.255.255", 9)], (n_sent, dests))

print(f"{n - fails}/{n} passed")
sys.exit(1 if fails else 0)
