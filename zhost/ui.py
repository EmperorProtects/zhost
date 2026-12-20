"""Local web interface of the customer, built on zhost.sdk. Standard library only.

    export ZHOST_SERVICE=http://127.0.0.1:8090
    export ZHOST_WALLET="http://login:password@127.0.0.1:18232"
    python3 -m zhost.ui            # prints the address to open

It runs on the customer's own machine and listens on 127.0.0.1 only: the wallet address
and password stay here, the browser talks to this process, and this process talks to the
service. The page can spend money from the local wallet, so every request must carry the
random key printed at start (in the link), must be addressed to 127.0.0.1 and gets no
cross-origin permission: another site open in the same browser cannot press "Pay".
Nothing is written to a log.
"""
import argparse
import hmac
import json
import os
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from zhost import sdk

MAX_BODY = 64 * 1024
PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui.html")


class Handler(BaseHTTPRequestHandler):
    server_version = "zhost-ui"
    sys_version = ""
    timeout = 30

    def log_message(self, *args):
        pass  # the key is in the first link; nothing is logged

    # --- answers ---

    def _send(self, code, body, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline';"
                         " connect-src 'self'; base-uri 'none'; form-action 'none';"
                         " frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj).encode())

    # --- checks ---

    def _local(self):
        """The request is addressed to this server by its loopback name (no DNS rebinding)."""
        port = self.server.server_address[1]
        return self.headers.get("Host", "") in ("127.0.0.1:%d" % port, "localhost:%d" % port)

    def _key_ok(self, given):
        return isinstance(given, str) and hmac.compare_digest(given.encode(),
                                                               self.server.key.encode())

    def _route(self, method):
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        if not self._local():
            return self._json(403, {"error": "forbidden"})
        if method == "GET" and url.path == "/":
            if not self._key_ok((query.get("k") or [""])[0]):
                return self._send(403, b"Open the link printed by zhost.ui.\n", "text/plain")
            with open(PAGE, "rb") as f:
                page = f.read().replace(b"__KEY__", self.server.key.encode())
            return self._send(200, page, "text/html; charset=utf-8")
        if not url.path.startswith("/api/") or not self._key_ok(self.headers.get("X-Zhost-Key")):
            return self._json(403, {"error": "forbidden"})
        data = {k: v[0] for k, v in query.items()}
        if method == "POST":
            try:
                length = int(self.headers.get("Content-Length", ""))
                if not 0 <= length <= MAX_BODY:
                    raise ValueError
                data = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(data, dict):
                    raise ValueError
            except (ValueError, RecursionError):
                return self._json(400, {"error": "bad request"})
        action = API.get((method, url.path[len("/api/"):]))
        if action is None:
            return self._json(404, {"error": "not found"})
        try:
            self._json(200, action(self.server.client, data))
        except sdk.Error as e:
            self._json(400, {"error": str(e), "unknown": isinstance(e, sdk.PaymentUnknown)})
        except (TypeError, ValueError, KeyError, OverflowError):
            self._json(400, {"error": "bad request"})

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")


_pay_lock = threading.Lock()
_paid_at = [None]  # when the last payment left: its change is unspendable for a few minutes
_unknown = set()  # ids whose payment outcome is unknown: no second payment from this process


def _pay(client, data):
    """One payment at a time: two requests for one invoice (two tabs, a double click) would
    both see it unpaid and both send. After an unknown outcome the id stays blocked."""
    deploy_id = data["id"]
    if deploy_id in _unknown:
        raise sdk.PaymentUnknown("an earlier payment for this id may have been sent: check the"
                                 " status and the wallet, then restart zhost.ui to pay again")
    if not _pay_lock.acquire(blocking=False):
        raise sdk.Error("another payment is being sent: wait for it to finish")
    try:
        out = client.pay(deploy_id, pad=int(data.get("pad", 0)))
        _paid_at[0] = time.monotonic()
        return out
    except sdk.PaymentUnknown:
        _unknown.add(deploy_id)
        raise
    finally:
        _pay_lock.release()


def _state(client, data):
    st = client.status(data["id"])
    try:
        st["report"] = client.report(data["id"])
    except sdk.Error:
        st["report"] = None
    return st


def _config(client, data):
    try:
        balance = client.balance() if client.wallet_url else None
    except sdk.Error:
        balance = None
    # host and port only: a login in ZHOST_SERVICE must not reach the page
    return {"service": urlsplit(client.service_url).netloc.rpartition("@")[2],
            "wallet": bool(client.wallet_url), "balance_zat": balance,
            "confirming": balance == 0 and _paid_at[0] is not None
            and time.monotonic() - _paid_at[0] < 600,
            "tor": bool(os.environ.get("ZHOST_PROXY", "").strip())}


API = {
    ("GET", "config"): _config,
    ("GET", "machines"): lambda c, d: c.machines(),
    ("GET", "state"): _state,
    ("GET", "job"): lambda c, d: c.job_status(d["id"]),
    ("POST", "deploy"): lambda c, d: c.deploy(d["folder"], int(d["minutes"]),
                                              zns=d.get("zns") is True),
    ("POST", "job"): lambda c, d: {"job_id": c.job(d["folder"], zns=d.get("zns") is True)},
    ("POST", "pay"): _pay,
    ("POST", "extend"): lambda c, d: c.extend(d["id"], int(d["minutes"])),
}


class Server(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets another process take a port that is already in use; on
    # other systems it only allows a quick restart.
    allow_reuse_address = os.name != "nt"
    daemon_threads = True


def make_server(client, port=0):
    server = Server(("127.0.0.1", port), Handler)  # loopback only, on purpose
    server.client = client
    server.key = secrets.token_urlsafe(24)
    return server


def main(argv=None):
    p = argparse.ArgumentParser(prog="zhost.ui", description=__doc__.split("\n\n")[0])
    p.add_argument("--port", type=int, default=8765)
    args = p.parse_args(argv)
    try:
        client = sdk.Client()
    except sdk.Error as e:
        print("error: set ZHOST_SERVICE (%s)" % e, file=sys.stderr)
        return 1
    try:
        server = make_server(client, args.port)
    except OSError:
        print("error: port %d is busy; choose another with --port" % args.port, file=sys.stderr)
        return 1
    print("Open: http://127.0.0.1:%d/?k=%s" % (server.server_address[1], server.key), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
