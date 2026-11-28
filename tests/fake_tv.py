"""A simulated Philips JointSpace v6 TV (digest auth + PIN pairing) and DIAL launcher, used in-memory by the tests.

`FakeTV.handle(port, method, path, headers, body)` returns (status, headers, body) exactly as the TV would, and
`FakeConnection` stands in for http.client.HTTPConnection / HTTPSConnection so no network socket is needed.
"""
import base64
import hashlib
import hmac
import json
import secrets

SHARED = base64.b64decode("ZmVay1EQVFOaZhwQ4Kv81ypLAZNczV9sG4KkseXWn1NEk6cXmPKO/MCa9sryslvLCFMnNe4Z4CPXzToowvhHvA==")
REALM = "XTV"
JS_PORT, DIAL_PORT = 1926, 56789


def parse_digest(h):
    _, _, rest = h.partition(" ")
    out, cur, q, parts = {}, "", False, []
    for ch in rest:
        if ch == '"':
            q = not q
        if ch == "," and not q:
            parts.append(cur); cur = ""
        else:
            cur += ch
    parts.append(cur)
    for p in parts:
        k, _, v = p.strip().partition("=")
        out[k.lower()] = v.strip().strip('"')
    return out


class FakeTV:
    def __init__(self):
        self.users = {}            # device id -> password (auth_key) after pairing
        self.pending = {}          # device id -> (auth_key, timestamp, pin)
        self.keys, self.texts, self.apps = [], [], []
        self.nonce = secrets.token_hex(16)
        self.last_pin = None
        self.reachable = True
        self.power = "On"          # "On", "Standby" (quick standby, still on the network) or "Off" (deep standby)
        self.seen_nc = set()

    def check_digest(self, method, header, pw_lookup):
        if not header or not header.lower().startswith("digest"):
            return False
        d = parse_digest(header)
        pw = pw_lookup(d.get("username"))
        if pw is None or d.get("nonce") != self.nonce or d.get("realm") != REALM:
            return False
        H = lambda s: hashlib.md5(s.encode()).hexdigest()
        ha1 = H(f"{d['username']}:{REALM}:{pw}")
        ha2 = H(f"{method}:{d['uri']}")
        if d.get("qop") != "auth":
            return False                                   # the TV advertises qop=auth, so it is required
        exp = H(f"{ha1}:{d['nonce']}:{d['nc']}:{d['cnonce']}:auth:{ha2}")
        return hmac.compare_digest(exp, d.get("response", ""))

    def _json(self, code, obj=None, challenge=False):
        h = {"Content-Type": "application/json"}
        if challenge:
            h["WWW-Authenticate"] = f'Digest realm="{REALM}", nonce="{self.nonce}", qop="auth", algorithm=MD5'
        return code, h, json.dumps(obj).encode() if obj is not None else b""

    def handle(self, port, method, path, headers, body):
        if not self.reachable or self.power == "Off":
            raise OSError("No route to host")
        b = json.loads(body or b"{}") if port == JS_PORT else None
        auth = headers.get("Authorization")
        authed = lambda: self.check_digest(method, auth, lambda u: self.users.get(u))
        if port == DIAL_PORT:
            need = {"Netflix": "https://www.netflix.com", "YouTube": "https://www.youtube.com", "AmazonInstantVideo": None}
            app = path.rsplit("/", 1)[-1]
            if method != "POST" or app not in need:
                return 404, {}, b""
            if need[app] and headers.get("Origin") != need[app]:
                return 403, {}, b""
            self.apps.append(app)
            return 201, {}, b""
        if method == "GET" and path == "/6/system":
            return self._json(200, {"name": "Fake Philips 55PUS7009", "api_version": {"Major": 6, "Minor": 1, "Patch": 0},
                                    "featuring": {"jsonfeatures": {"pairing_type": ["digest_auth_pairing"]}}})
        if method == "GET" and path == "/6/network/devices":
            if not authed(): return self._json(401, challenge=True)
            return self._json(200, [{"type": "Wired", "mac": "11:22:33:44:55:66", "wake-on-lan": "Disabled"},
                                    {"type": "Wifi", "mac": "aa:bb:cc:dd:ee:ff", "wake-on-lan": "Enabled"}])
        if method == "POST" and path == "/6/pair/request":
            dev = b.get("device", {})
            if b.get("access", {}).get("scope") != ["read", "write", "control"] or not dev.get("id"):
                return self._json(200, {"error_id": "INVALID_PARAMETER"})
            ak, ts, pin = secrets.token_hex(16), 1700000000 + len(self.pending), f"{secrets.randbelow(10000):04d}"
            self.pending[dev["id"]] = (ak, ts, pin); self.last_pin = pin
            return self._json(200, {"error_id": "SUCCESS", "auth_key": ak, "timestamp": ts, "timeout": 60})
        if method == "POST" and path == "/6/pair/grant":
            dev, a = b.get("device", {}), b.get("auth", {})
            p = self.pending.get(dev.get("id"))
            if not p: return self._json(200, {"error_id": "INVALID_PARAMETER"})
            ak, ts, pin = p
            if not self.check_digest("POST", auth, lambda u: ak if u == dev["id"] else None):
                return self._json(401, challenge=True)
            sig = base64.b64encode(hmac.new(SHARED, str(ts).encode() + pin.encode(), hashlib.sha1).digest()).decode()
            if a.get("pin") != pin or a.get("auth_signature") != sig or a.get("auth_timestamp") != ts or a.get("auth_appId") != "1":
                return self._json(200, {"error_id": "INVALID_PIN"})
            self.users[dev["id"]] = ak; del self.pending[dev["id"]]
            return self._json(200, {"error_id": "SUCCESS"})
        if path == "/6/powerstate":
            if not authed(): return self._json(401, challenge=True)
            if method == "GET":
                return self._json(200, {"powerstate": self.power})
            self.power = b.get("powerstate", self.power)
            return self._json(200, {})
        if method == "POST" and path == "/6/input/key" and b.get("key") == "Standby":
            if not authed(): return self._json(401, challenge=True)
            self.keys.append("Standby")
            self.power = "Standby" if self.power == "On" else self.power   # Standby key only switches OFF on Titan OS
            return self._json(200, {})
        if method == "POST" and path in ("/6/input/key", "/6/input/textentry"):
            if not authed(): return self._json(401, challenge=True)
            (self.keys if path.endswith("key") else self.texts).append(b.get("key") or b.get("textentry"))
            return self._json(200, {})
        return self._json(404, {})


class _Resp:
    def __init__(self, status, headers, body):
        self.status, self._h, self._b = status, headers, body
    def read(self): return self._b
    def getheader(self, k, default=None): return self._h.get(k, default)


def connection_factory(tv):
    """Returns a class with the http.client.HTTP(S)Connection interface that talks to `tv` in memory."""
    class FakeConnection:
        def __init__(self, host, port, timeout=None, context=None):
            self.port = port
        def request(self, method, path, body=None, headers=None):
            self._resp = _Resp(*tv.handle(self.port, method, path, headers or {}, body))
        def getresponse(self): return self._resp
        def close(self): pass
    return FakeConnection
