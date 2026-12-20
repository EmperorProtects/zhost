"""SDK заказчика (zhost.sdk) и локальный веб-интерфейс (zhost.ui)."""
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from zhost import cli, sdk, ui
from zhost.wallet import PaymentPending, WalletError

DID, PUB = "d" * 32, "e" * 32
A1, A2 = "utest1aaaa", "utest1bbbb"
PASSWORD = "s3cretpassw0rd"


class Service(BaseHTTPRequestHandler):
    def _go(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        path = self.path.split("?")[0]
        self.server.requests.append((self.command, self.path, body))
        code, obj = self.server.routes.get((self.command, path), (404, {"error": "not found"}))
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = _go

    def log_message(self, *a):
        pass


class FakeWallet:
    def __init__(self):
        self.balance, self.sent, self.n = 10 ** 9, [], 0
        self.send_error = self.wait_error = None

    def balance_zat(self, name):
        return self.balance

    def new_address(self, name):
        self.n += 1
        return "uown%d" % self.n

    def send(self, name, sender, recipients):
        self.sent.append(list(recipients))
        if self.send_error:
            raise self.send_error
        return "opid-1"

    def wait_payment(self, name, opid):
        if self.wait_error:
            raise self.wait_error
        return "f" * 64


def line(machine, address, amount, received=0):
    return {"machine_id": machine, "address": address, "amount_zat": amount, "received_zat": received}


class Base(unittest.TestCase):
    def setUp(self):
        self.srv = HTTPServer(("127.0.0.1", 0), Service)
        self.srv.requests, self.srv.routes = [], {}
        threading.Thread(target=self.srv.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.wallet = FakeWallet()
        p = mock.patch.object(cli, "make_wallet", lambda url: self.wallet)
        p.start()
        self.addCleanup(p.stop)
        for name in ("ZHOST_PROXY", "ZHOST_CA"):
            os.environ.pop(name, None)
        self.z = sdk.Client("http://127.0.0.1:%d" % self.srv.server_port,
                            wallet_url="http://user:%s@127.0.0.1:1" % PASSWORD)

    def state(self, lines, expires=None, replicas=()):
        self.srv.routes[("GET", "/deploys/" + DID)] = (200, {
            "deploy_id": DID, "public_id": PUB, "replicas": list(replicas),
            "invoice": None if lines is None else {
                "id": "i1", "minutes": 60, "lines": lines,
                "expires": int(time.time()) + 600 if expires is None else expires}})


class TestSdk(Base):
    def test_deploy_uploads_archive_and_returns_public_address(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with open(os.path.join(tmp.name, "Dockerfile"), "w") as f:
            f.write("FROM scratch\n")
        self.srv.routes[("POST", "/deploys")] = (201, {"deploy_id": DID, "public_id": PUB})
        d = self.z.deploy(tmp.name, minutes=5, zns=True)
        self.assertEqual(d, {"deploy_id": DID, "public_id": PUB,
                             "app_url": self.z.service_url + "/app/" + PUB})
        method, path, body = self.srv.requests[0]
        self.assertEqual(path, "/deploys?minutes=5&port=8080&zns=1")
        self.assertTrue(body.startswith(b"\x1f\x8b"))
        with self.assertRaises(sdk.Error):
            self.z.deploy(os.path.join(tmp.name, "nope"), minutes=5)

    def test_status_and_machines(self):
        self.srv.routes[("GET", "/machines")] = (200, [{"id": "m1", "online": True}, "junk"])
        self.assertEqual(self.z.machines(), [{"id": "m1", "online": True}])
        self.state([line("m1", A1, 100, 40)], replicas=[
            {"machine_id": "m1", "state": "running", "url": "http://10.0.0.1:2000",
             "available": True, "paid_until": 1800000000}])
        st = self.z.status(DID)
        self.assertEqual(st["app_url"], self.z.service_url + "/app/" + PUB)
        self.assertEqual(st["replicas"][0]["paid_until"], 1800000000)
        self.assertEqual((st["invoice"]["due_zat"], st["invoice"]["total_zat"]), (60, 100))
        self.assertTrue(st["invoice"]["payment_uri"].startswith("zcash:" + A1 + "?amount=0.0000006"))
        with self.assertRaises(sdk.Error):
            self.z.status("not-an-id")

    def test_transparent_address_in_invoice_refused(self):
        self.state([line("m1", "t1transparent", 100)])
        with self.assertRaises(sdk.Error):
            self.z.status(DID)
        with self.assertRaises(sdk.Error):
            self.z.pay(DID)
        self.assertEqual(self.wallet.sent, [])

    def test_pay_one_transaction_for_what_is_due(self):
        self.state([line("m1", A1, 100_000, 30_000), line("m2", A2, 50_000, 50_000),
                    line("m3", "utest1cccc", 70_000)])
        out = self.z.pay(DID)
        self.assertEqual(out, {"txid": "f" * 64, "amount_zat": 140_000, "recipients": 2})
        self.assertEqual(self.wallet.sent, [[(A1, 70_000, DID), ("utest1cccc", 70_000, DID)]])

    def test_pay_pad_adds_only_own_addresses(self):
        self.state([line("m1", A1, 100_000), line("m2", A2, 50_000)])
        out = self.z.pay(DID, pad=4)
        sent = self.wallet.sent[0]
        self.assertEqual(sent[:2], [(A1, 100_000, DID), (A2, 50_000, DID)])
        self.assertEqual([(z, memo) for _, z, memo in sent[2:]], [(1, None), (1, None)])
        self.assertEqual(len({a for a, _, _ in sent}), 4)
        self.assertTrue(all(a.startswith("uown") for a, _, _ in sent[2:]))
        self.assertEqual((out["amount_zat"], out["recipients"]), (150_000, 4))

    def test_pay_refusals_send_nothing(self):
        cases = [
            (lambda: self.state(None), {}),
            (lambda: self.state([line("m1", A1, 100, 100)]), {}),
            (lambda: self.state([line("m1", A1, 100)], expires=int(time.time()) - 1), {}),
            (lambda: self.state([line("m%d" % i, "utest1x%d" % i, 1) for i in range(17)]), {}),
            (lambda: self.state([line("m1", A1, 2_000_000)]), {}),
            (lambda: self.state([line("m1", A1, 100)]), {"max_zat": 99}),
            (lambda: self.state([line("m1", A1, 100)]), {"pad": 17}),
            (lambda: self.state([line("m1", A1, 100)]), {"pad": True}),
        ]
        for prepare, kw in cases:
            prepare()
            with self.assertRaises(sdk.Error):
                self.z.pay(DID, **kw)
        self.state([line("m1", A1, 100_000)])
        self.wallet.balance = 100_000 + 10_000 - 1
        with self.assertRaises(sdk.Error):
            self.z.pay(DID)
        self.wallet.balance = 100_000 + 10_000  # хватает без добивки, не хватает с ней
        with self.assertRaises(sdk.Error):
            self.z.pay(DID, pad=8)
        self.assertEqual(self.wallet.sent, [])
        self.z.pay(DID)
        self.assertEqual(len(self.wallet.sent), 1)

    def test_unknown_outcome_is_a_separate_error(self):
        self.state([line("m1", A1, 100)])
        for attr, error in (("send_error", PaymentPending(None)), ("wait_error", PaymentPending("opid-9"))):
            setattr(self.wallet, attr, error)
            with self.assertRaises(sdk.PaymentUnknown) as e:
                self.z.pay(DID)
            self.assertIn("Do not pay again", str(e.exception))
            setattr(self.wallet, attr, None)

    def test_wallet_error_text_has_no_password(self):
        self.state([line("m1", A1, 100)])
        self.wallet.send_error = WalletError("refused by http://user:%s@127.0.0.1:1" % PASSWORD)
        with self.assertRaises(sdk.Error) as e:
            self.z.pay(DID)
        self.assertNotIsInstance(e.exception, sdk.PaymentUnknown)
        self.assertNotIn(PASSWORD, str(e.exception))

    def test_job_is_paid_like_a_deploy(self):
        self.srv.routes[("GET", "/jobs/" + DID)] = (200, {"state": "done", "invoice": {
            "id": "i", "minutes": 0, "expires": int(time.time()) + 600, "lines": [line("m1", A1, 267)]}})
        self.assertIsNone(self.z.result(DID))
        self.assertEqual(self.z.job_status(DID)["invoice"]["due_zat"], 267)
        self.assertEqual(self.z.pay(DID)["amount_zat"], 267)
        self.assertEqual(self.wallet.sent, [[(A1, 267, DID)]])

    def test_no_wallet_and_bad_service_url(self):
        with self.assertRaises(sdk.Error):
            sdk.Client("ftp://x")
        with mock.patch.dict(os.environ, {"ZHOST_WALLET": ""}):
            z = sdk.Client(self.z.service_url)
        self.state([line("m1", A1, 100)])
        with self.assertRaises(sdk.Error):
            z.pay(DID)


class TestUi(Base):
    def setUp(self):
        super().setUp()
        self.ui = ui.make_server(self.z)
        threading.Thread(target=self.ui.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.ui.server_close)
        self.addCleanup(self.ui.shutdown)
        self.port = self.ui.server_address[1]

    def call(self, method, path, body=None, key=True, host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            h = {"X-Zhost-Key": self.ui.key} if key else {}
            if host:
                h["Host"] = host
            c.request(method, path, body=None if body is None else json.dumps(body).encode(), headers=h)
            r = c.getresponse()
            return r.status, r.read(), dict(r.getheaders())
        finally:
            c.close()

    def test_listens_on_loopback_only(self):
        self.assertEqual(self.ui.server_address[0], "127.0.0.1")

    def test_page_needs_the_key_and_never_shows_the_wallet(self):
        self.assertEqual(self.call("GET", "/")[0], 403)
        self.assertEqual(self.call("GET", "/?k=wrong")[0], 403)
        status, page, headers = self.call("GET", "/?k=" + self.ui.key, key=False)
        self.assertEqual(status, 200)
        self.assertIn(self.ui.key.encode(), page)
        self.assertNotIn(PASSWORD.encode(), page)
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertNotIn("Access-Control-Allow-Origin", headers)

    def test_api_refuses_other_sites(self):
        self.state([line("m1", A1, 100)])
        body = {"id": DID}
        self.assertEqual(self.call("POST", "/api/pay", body, key=False)[0], 403)  # чужая страница
        self.assertEqual(self.call("POST", "/api/pay", body, host="evil.example")[0], 403)  # DNS rebinding
        self.assertEqual(self.call("POST", "/api/pay?k=" + self.ui.key, body, key=False)[0], 403)
        self.assertEqual(self.wallet.sent, [])

    def test_pay_and_state_through_the_api(self):
        self.state([line("m1", A1, 100), line("m2", A2, 50)])
        status, raw, _ = self.call("GET", "/api/config")
        cfg = json.loads(raw)
        self.assertEqual((cfg["wallet"], cfg["balance_zat"]), (True, 10 ** 9))
        self.assertNotIn(PASSWORD.encode(), raw)
        status, raw, _ = self.call("GET", "/api/state?id=" + DID)
        self.assertEqual((status, json.loads(raw)["invoice"]["due_zat"]), (200, 150))
        status, raw, _ = self.call("POST", "/api/pay", {"id": DID, "pad": 3})
        self.assertEqual((status, json.loads(raw)["recipients"]), (200, 3))
        self.assertEqual(len(self.wallet.sent), 1)

    def test_unknown_outcome_blocks_a_second_payment(self):
        self.state([line("m1", A1, 100)])
        self.wallet.wait_error = PaymentPending("opid-9")
        status, raw, _ = self.call("POST", "/api/pay", {"id": DID})
        self.assertEqual((status, json.loads(raw)["unknown"]), (400, True))
        self.wallet.wait_error = None
        status, raw, _ = self.call("POST", "/api/pay", {"id": DID})  # счёт всё ещё не оплачен
        self.assertEqual((status, json.loads(raw)["unknown"]), (400, True))
        self.assertEqual(len(self.wallet.sent), 1)
        ui._unknown.discard(DID)

    def test_one_payment_at_a_time(self):
        self.state([line("m1", A1, 100)])
        self.assertTrue(ui._pay_lock.acquire(blocking=False))
        try:
            status, raw, _ = self.call("POST", "/api/pay", {"id": DID})
        finally:
            ui._pay_lock.release()
        self.assertEqual(status, 400)
        self.assertIn("another payment", json.loads(raw)["error"])
        self.assertEqual(self.wallet.sent, [])
        self.assertEqual(self.call("POST", "/api/pay", {"id": DID, "pad": 1e999})[0], 400)

    def test_errors_are_json_without_traceback(self):
        self.state([line("m1", A1, 100, 100)])
        status, raw, _ = self.call("POST", "/api/pay", {"id": DID})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(raw), {"error": "nothing to pay: the invoice is paid",
                                           "unknown": False})
        for method, path, body in (("POST", "/api/pay", {}), ("GET", "/api/state", None),
                                   ("POST", "/api/deploy", {"folder": 5, "minutes": "x"}),
                                   ("GET", "/api/nope", None)):
            self.assertIn(self.call(method, path, body)[0], (400, 404))


if __name__ == "__main__":
    unittest.main()
