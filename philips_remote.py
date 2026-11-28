#!/usr/bin/env python3
"""
Philips TV Remote — a small bridge that lets a phone on the same Wi-Fi control a Philips smart TV.

Run it on a Mac (or any computer) on the home network:   python3 philips_remote.py
then open the printed address (http://<computer-ip>:8765) on the phone.

It talks to the TV over its local JointSpace API v6 (https://<tv>:1926/6/, PIN pairing + HTTP digest
authentication) for remote keys and text entry, and over DIAL (http://<tv>:56789/apps/) to launch
Netflix, Prime Video and YouTube. Tested against a simulated TV; written for Titan OS models such as the
55PUS7009/12, and also usable with Philips Android TVs that expose JointSpace v6.

Only the Python standard library is used (Python 3.9+, which ships with macOS).
"""
import base64
import concurrent.futures
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import secrets
import socket
import ssl
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

VERSION = "1.1"
CONFIG_PATH = os.environ.get("PHILIPS_REMOTE_CONFIG", os.path.expanduser("~/.philips_tv_remote.json"))
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

# Key used by Philips for the pairing signature (public; same value as Home Assistant's ha-philipsjs).
AUTH_SHARED_KEY = base64.b64decode(
    "ZmVay1EQVFOaZhwQ4Kv81ypLAZNczV9sG4KkseXWn1NEk6cXmPKO/MCa9sryslvLCFMnNe4Z4CPXzToowvhHvA=="
)

# JointSpace v6 key names (documented list). Unknown names are silently accepted by the TV, so only these are allowed.
KEYS = {
    "Standby", "Home", "Back", "Source", "Options", "Info", "Find", "Online", "Adjust", "WatchTV",
    "CursorUp", "CursorDown", "CursorLeft", "CursorRight", "Confirm",
    "VolumeUp", "VolumeDown", "Mute", "ChannelStepUp", "ChannelStepDown",
    "Digit0", "Digit1", "Digit2", "Digit3", "Digit4", "Digit5", "Digit6", "Digit7", "Digit8", "Digit9", "Dot",
    "PlayPause", "Pause", "Stop", "Rewind", "FastForward", "Record", "Next", "Previous",
    "RedColour", "GreenColour", "YellowColour", "BlueColour", "Teletext", "Subtitle", "Viewmode",
}

# DIAL applications and the Origin header each one requires (otherwise the TV answers 403).
DIAL_APPS = {
    "Netflix": "https://www.netflix.com",
    "YouTube": "https://www.youtube.com",
    "AmazonInstantVideo": None,
}


def pairing_signature(timestamp, pin):
    """base64(HMAC-SHA1(shared key, str(timestamp) + pin)), as the TV expects in pair/grant."""
    mac = hmac.new(AUTH_SHARED_KEY, str(timestamp).encode() + str(pin).encode(), hashlib.sha1)
    return base64.b64encode(mac.digest()).decode()


# --------------------------------------------------------------------------------------------- config

def load_config():
    try:
        with open(CONFIG_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_config(cfg):
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2)
    os.chmod(tmp, 0o600)          # holds the pairing password
    os.replace(tmp, CONFIG_PATH)


# --------------------------------------------------------------------------------------------- TV client

class TVError(Exception):
    pass


class DigestAuth:
    """RFC 2617/7616 digest authentication (MD5 or SHA-256, qop=auth) with a cached challenge."""

    def __init__(self, username, password):
        self.username, self.password = username, password
        self.challenge = None
        self.nc = 0

    @staticmethod
    def parse(header):
        _, _, params = header.partition(" ")
        out = {}
        for part in _split_header(params):
            k, _, v = part.strip().partition("=")
            out[k.strip().lower()] = v.strip().strip('"')
        return out

    def header(self, method, path):
        c = self.challenge
        algo = c.get("algorithm", "MD5").upper()
        h = hashlib.sha256 if algo.startswith("SHA-256") else hashlib.md5
        H = lambda s: h(s.encode()).hexdigest()
        realm, nonce = c.get("realm", ""), c.get("nonce", "")
        ha1 = H(f"{self.username}:{realm}:{self.password}")
        self.nc += 1
        nc = f"{self.nc:08x}"
        cnonce = secrets.token_hex(8)
        if algo.endswith("-SESS"):
            ha1 = H(f"{ha1}:{nonce}:{cnonce}")
        ha2 = H(f"{method}:{path}")
        qops = [q.strip() for q in c.get("qop", "").split(",") if q.strip()]
        if "auth" in qops:
            resp = H(f"{ha1}:{nonce}:{nc}:{cnonce}:auth:{ha2}")
            extra = f', qop=auth, nc={nc}, cnonce="{cnonce}"'
        else:
            resp = H(f"{ha1}:{nonce}:{ha2}")
            extra = ""
        opaque = f', opaque="{c["opaque"]}"' if "opaque" in c else ""
        return (f'Digest username="{self.username}", realm="{realm}", nonce="{nonce}", uri="{path}", '
                f'algorithm={c.get("algorithm", "MD5")}, response="{resp}"{opaque}{extra}')


def _split_header(s):
    """Split a header parameter list on commas that are not inside quotes."""
    parts, cur, q = [], "", False
    for ch in s:
        if ch == '"':
            q = not q
        if ch == "," and not q:
            parts.append(cur); cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur)
    return parts


class PhilipsTV:
    def __init__(self, host, https_port=1926, http_port=1925, dial_port=56789, api=6, timeout=5.0):
        self.host, self.https_port, self.http_port, self.dial_port, self.api = host, https_port, http_port, dial_port, api
        self.timeout = timeout
        self.auth = None
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE   # the TV uses a self-signed certificate

    def set_credentials(self, username, password):
        self.auth = DigestAuth(username, password) if username and password else None

    def _conn(self, secure=True):
        if secure:
            return http.client.HTTPSConnection(self.host, self.https_port, timeout=self.timeout, context=self.ctx)
        return http.client.HTTPConnection(self.host, self.http_port, timeout=self.timeout)

    def request(self, method, path, body=None, auth=None, secure=True):
        """JointSpace request; returns (status, parsed JSON or text)."""
        auth = auth if auth is not None else self.auth
        full = f"/{self.api}/{path}"
        data = json.dumps(body).encode() if body is not None else None
        for attempt in range(2):
            headers = {"Content-Type": "application/json"} if data is not None else {}
            if auth and auth.challenge:
                headers["Authorization"] = auth.header(method, full)
            conn = self._conn(secure)
            try:
                conn.request(method, full, body=data, headers=headers)
                r = conn.getresponse()
                raw = r.read()
                www = r.getheader("WWW-Authenticate", "")
            except (OSError, http.client.HTTPException) as e:
                raise TVError(f"Cannot reach the TV at {self.host}: {e}")
            finally:
                conn.close()
            if r.status == 401 and auth and www.lower().startswith("digest") and attempt == 0:
                auth.challenge = DigestAuth.parse(www)
                auth.nc = 0
                continue
            break
        text = raw.decode("utf-8", "replace")
        try:
            return r.status, (json.loads(text) if text.strip() else {})
        except ValueError:
            return r.status, text

    # --- information
    def system(self):
        for secure in (True, False):
            try:
                st, js = self.request("GET", "system", secure=secure, auth=False)
                if st == 200 and isinstance(js, dict):
                    return js
            except TVError:
                pass
        raise TVError(f"No Philips JointSpace API answered at {self.host}")

    # --- pairing
    def pair_request(self, device_id, device_name="Phone remote (Mac bridge)"):
        device = {"device_name": device_name, "device_os": "macOS", "type": "native",
                  "id": device_id, "app_id": "app.philips.remote", "app_name": "Philips TV Remote"}
        body = {"access": {"scope": ["read", "write", "control"]}, "device": device}
        try:
            feat = self.system().get("featuring")
            if feat:
                body["access"]["featuring"] = feat
        except TVError:
            pass
        st, js = self.request("POST", "pair/request", body, auth=False)
        if not isinstance(js, dict) or js.get("error_id") != "SUCCESS":
            raise TVError(f"The TV refused to start pairing (HTTP {st}): {js}")
        return {"device": device, "timestamp": js["timestamp"], "auth_key": js["auth_key"]}

    def pair_grant(self, state, pin):
        pin = str(pin).strip()
        auth = DigestAuth(state["device"]["id"], state["auth_key"])
        body = {"auth": {"auth_appId": "1", "auth_timestamp": state["timestamp"],
                         "auth_signature": pairing_signature(state["timestamp"], pin), "pin": pin},
                "device": state["device"]}
        st, js = self.request("POST", "pair/grant", body, auth=auth)
        if not isinstance(js, dict) or js.get("error_id") != "SUCCESS":
            raise TVError(f"Pairing was not accepted (HTTP {st}). Check the PIN and try again: {js}")
        return state["device"]["id"], state["auth_key"]

    # --- control
    def key(self, name):
        if name not in KEYS:
            raise TVError(f"Unknown key {name!r}")
        st, js = self.request("POST", "input/key", {"key": name})
        if st == 401:
            raise TVError("The TV rejected the stored pairing. Pair again from the settings panel.")
        if st >= 300:
            raise TVError(f"The TV answered HTTP {st} to key {name}")
        return True

    def text(self, s):
        st, js = self.request("POST", "input/textentry", {"textentry": s})
        if st >= 300:
            raise TVError(f"The TV answered HTTP {st} to text entry")
        return True

    def powerstate(self):
        """'On', 'Standby', 'StandbyKeep' ... as reported by the TV; raises TVError if unreachable."""
        st, js = self.request("GET", "powerstate")
        if st == 401:
            raise TVError("The TV rejected the stored pairing. Pair again from the settings panel.")
        if st != 200 or not isinstance(js, dict):
            raise TVError(f"The TV answered HTTP {st} to a power-state query")
        return str(js.get("powerstate", ""))

    def set_powerstate(self, state):
        st, js = self.request("POST", "powerstate", {"powerstate": state})
        if st >= 300:
            raise TVError(f"The TV answered HTTP {st} when asked to switch {state}")
        return True

    def network_mac(self):
        """MAC address of the interface with Wake-on-LAN enabled, if the TV reports it."""
        try:
            st, js = self.request("GET", "network/devices")
        except TVError:
            return None
        if st == 200 and isinstance(js, list):
            for dev in sorted(js, key=lambda d: str(d.get("wake-on-lan", "")).lower() != "enabled"):
                mac = dev.get("mac")
                if mac:
                    return mac
        return None

    def dial_launch(self, app):
        if app not in DIAL_APPS:
            raise TVError(f"Unknown app {app!r}")
        headers = {"Content-Type": "text/plain; charset=utf-8", "Content-Length": "0"}
        if DIAL_APPS[app]:
            headers["Origin"] = DIAL_APPS[app]
        conn = http.client.HTTPConnection(self.host, self.dial_port, timeout=self.timeout)
        try:
            conn.request("POST", f"/apps/{app}", body=b"", headers=headers)
            r = conn.getresponse(); r.read()
        except (OSError, http.client.HTTPException) as e:
            raise TVError(f"Cannot reach the TV's app launcher: {e}")
        finally:
            conn.close()
        if r.status not in (200, 201, 204):
            raise TVError(f"The TV answered HTTP {r.status} when launching {app}")
        return True


def normalise_mac(mac):
    h = "".join(c for c in str(mac) if c in "0123456789abcdefABCDEF")
    if len(h) != 12:
        raise TVError(f"Invalid MAC address {mac!r}; it should look like aa:bb:cc:dd:ee:ff")
    return ":".join(h[i:i + 2] for i in range(0, 12, 2)).lower()


def wake_on_lan(mac, host=None, repeats=3):
    """Send the magic packet to the limited broadcast, the /24 subnet broadcast and the TV's last address,
    on ports 9 and 7, several times (macOS often does not forward 255.255.255.255 onto Wi-Fi)."""
    m = bytes.fromhex(normalise_mac(mac).replace(":", ""))
    packet = b"\xff" * 6 + m * 16
    targets = ["255.255.255.255"]
    ip = local_ip()
    if not ip.startswith("127."):
        targets.append(str(ipaddress.ip_network(ip + "/24", strict=False).broadcast_address))
    if host:
        targets.append(host)
    sent = 0
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for _ in range(repeats):
            for t in targets:
                for port in (9, 7):
                    try:
                        s.sendto(packet, (t, port)); sent += 1
                    except OSError:
                        pass
    if not sent:
        raise TVError("Could not send the wake signal on this network.")
    return sent


def local_ip():
    """The computer's address on the home network (no traffic is sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.168.1.1", 1))
            return s.getsockname()[0]
        except OSError:
            return "127.0.0.1"


def discover(port=1926, timeout=0.4):
    """Scan the local /24 for a Philips TV answering JointSpace /system."""
    ip = local_ip()
    if ip.startswith("127."):
        return []
    net = ipaddress.ip_network(ip + "/24", strict=False)

    def probe(addr):
        try:
            with socket.create_connection((str(addr), port), timeout=timeout):
                pass
        except OSError:
            return None
        try:
            js = PhilipsTV(str(addr), timeout=2).system()
            return {"ip": str(addr), "name": js.get("name", "Philips TV"), "api": js.get("api_version", {})}
        except TVError:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as ex:
        found = [r for r in ex.map(probe, net.hosts()) if r]
    return found


# --------------------------------------------------------------------------------------------- bridge state

class Bridge:
    def __init__(self, ports=None):
        self.cfg = load_config()
        self.ports = ports or {}
        self.pending = None
        self.lock = threading.Lock()

    def tv(self):
        host = self.cfg.get("host")
        if not host:
            raise TVError("No TV set up yet. Open Settings and find or enter the TV's IP address.")
        t = PhilipsTV(host, **self.ports)
        t.set_credentials(self.cfg.get("username"), self.cfg.get("password"))
        return t

    def status(self):
        return {"version": VERSION, "host": self.cfg.get("host"), "paired": bool(self.cfg.get("password")),
                "name": self.cfg.get("name"), "mac": self.cfg.get("mac"), "pairing": self.pending is not None}

    def set_host(self, host):
        host = host.strip()
        ipaddress.ip_address(host)            # raises ValueError for anything that is not an IP address
        info = PhilipsTV(host, **self.ports).system()
        with self.lock:
            if self.cfg.get("host") != host:
                self.cfg = {}
            self.cfg.update({"host": host, "name": info.get("name", "Philips TV"),
                             "api": info.get("api_version", {})})
            save_config(self.cfg)
        return info

    def pair_start(self):
        t = self.tv()
        device_id = self.cfg.get("device_id") or uuid.uuid4().hex[:16]
        self.pending = t.pair_request(device_id)
        with self.lock:
            self.cfg["device_id"] = device_id
            save_config(self.cfg)

    def pair_finish(self, pin):
        if not self.pending:
            raise TVError("Start pairing first; a PIN appears on the TV.")
        t = self.tv()
        user, pw = t.pair_grant(self.pending, pin)
        self.pending = None
        t.set_credentials(user, pw)
        mac = t.network_mac()
        with self.lock:
            self.cfg.update({"username": user, "password": pw})
            if mac:
                self.cfg["mac"] = mac
            save_config(self.cfg)

    def key(self, name):
        self._need_pair()
        return self.tv().key(name)

    def text(self, s):
        self._need_pair()
        return self.tv().text(s)

    def app(self, name):
        return self.tv().dial_launch(name)

    def power(self):
        """Off if the TV reports On; otherwise ask it to switch on and send Wake-on-LAN as well.

        Returns (ok, how) with how in {"off", "on", "wol"}."""
        self._need_pair()
        t = self.tv()
        mac = self.cfg.get("mac")
        try:
            state = t.powerstate()
        except TVError as e:
            if "Pair again" in str(e):
                raise
            state = None                                   # unreachable: deep standby
        if state == "On":
            t.key("Standby")
            return True, "off"
        if state is not None:                              # quick standby: the TV is still listening
            try:
                t.set_powerstate("On")
            except TVError:
                t.key("Standby")
            if mac:
                wake_on_lan(mac, self.cfg.get("host"))
            return True, "on"
        if not mac:
            raise TVError("The TV is not on the network and its MAC address is unknown. Enter the MAC address "
                          "in Settings (TV: Settings > Wireless and networks > View network settings) and turn on "
                          "'Switch on with Wi-Fi (WoWLAN)' on the TV.")
        wake_on_lan(mac, self.cfg.get("host"))
        return True, "wol"

    def set_mac(self, mac):
        mac = normalise_mac(mac)
        with self.lock:
            self.cfg["mac"] = mac
            save_config(self.cfg)
        return mac

    def _need_pair(self):
        if not self.cfg.get("host"):
            raise TVError("No TV set up yet. Open Settings and find or enter the TV's IP address.")
        if not self.cfg.get("password"):
            raise TVError("This bridge is not paired with the TV yet. Open Settings and pair.")


# --------------------------------------------------------------------------------------------- HTTP server

CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".png": "image/png", ".json": "application/json",
                 ".webmanifest": "application/manifest+json", ".svg": "image/svg+xml"}


def make_handler(bridge):
    class Handler(BaseHTTPRequestHandler):
        server_version = "PhilipsRemote/" + VERSION

        def log_message(self, fmt, *args):
            if os.environ.get("PHILIPS_REMOTE_VERBOSE"):
                sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

        def _json(self, code, obj):
            data = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/api/status":
                return self._json(200, bridge.status())
            if path == "/api/discover":
                try:
                    return self._json(200, {"tvs": discover(**({"port": bridge.ports["https_port"]} if "https_port" in bridge.ports else {}))})
                except Exception as e:      # noqa: BLE001 — report any scan failure to the phone
                    return self._json(500, {"error": str(e)})
            if path == "/":
                path = "/index.html"
            full = os.path.normpath(os.path.join(WEB_DIR, path.lstrip("/")))
            if not full.startswith(WEB_DIR) or not os.path.isfile(full):
                self.send_error(404); return
            with open(full, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", CONTENT_TYPES.get(os.path.splitext(full)[1], "application/octet-stream"))
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            path = urlparse(self.path).path
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self._json(400, {"error": "Invalid JSON"})
            try:
                if path == "/api/host":
                    info = bridge.set_host(str(body.get("host", "")))
                    return self._json(200, {"ok": True, "name": info.get("name"), "status": bridge.status()})
                if path == "/api/pair/start":
                    bridge.pair_start(); return self._json(200, {"ok": True})
                if path == "/api/pair/finish":
                    bridge.pair_finish(body.get("pin", "")); return self._json(200, {"ok": True, "status": bridge.status()})
                if path == "/api/key":
                    bridge.key(str(body.get("key", ""))); return self._json(200, {"ok": True})
                if path == "/api/text":
                    bridge.text(str(body.get("text", ""))[:200]); return self._json(200, {"ok": True})
                if path == "/api/app":
                    bridge.app(str(body.get("app", ""))); return self._json(200, {"ok": True})
                if path == "/api/mac":
                    bridge.set_mac(body.get("mac", "")); return self._json(200, {"ok": True, "status": bridge.status()})
                if path == "/api/power":
                    _, how = bridge.power(); return self._json(200, {"ok": True, "via": how})
                return self._json(404, {"error": "Unknown endpoint"})
            except ValueError:
                return self._json(400, {"error": "That is not a valid IP address."})
            except TVError as e:
                return self._json(502, {"error": str(e)})

    return Handler


def serve(port=8765, bridge=None, quiet=False):
    bridge = bridge or Bridge()
    httpd = ThreadingHTTPServer(("0.0.0.0", port), make_handler(bridge))
    if not quiet:
        ip = local_ip()
        print(f"Philips TV Remote {VERSION}")
        print(f"  Open on your phone (same Wi-Fi):  http://{ip}:{port}")
        print(f"  TV: {bridge.cfg.get('name') or 'not set up yet'} {('at ' + bridge.cfg['host']) if bridge.cfg.get('host') else ''}")
        print("  Keep this window open while you use the remote. Press Ctrl+C to stop.")
    return httpd


if __name__ == "__main__":
    port = int(os.environ.get("PHILIPS_REMOTE_PORT", "8765"))
    httpd = serve(port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
