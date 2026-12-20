"""ZNS-имя машины: резолвер, проверка адреса ключом просмотра, счёт с адресом имени,
ссылка ZIP-321, зачёт платежа, миграция базы, клиент и агент."""
import base64
import contextlib
import io
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import zhost.agent as agent_module
import zhost.cli as cli
from zhost import db, service, zns
from zhost.wallet import Wallet, WalletError

ZADDR = "utest1zns0name0address"
ZREDUCED = "utest1orchard0only0receiver"  # как zecd пишет тот же адрес в listtransactions
DEPLOY = "d" * 32
NOW = 1_000_000


def b64(text):
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


# --- резолвер ---------------------------------------------------------------

class RpcHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        self.server.requests.append((self.headers.get("Content-Type"), self.rfile.read(n)))
        status, body, headers = self.server.reply
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class RpcServer:
    def __init__(self, test, reply):
        self.srv = HTTPServer(("127.0.0.1", 0), RpcHandler)
        self.srv.requests = []
        self.srv.reply = reply
        threading.Thread(target=self.srv.serve_forever, args=(0.01,), daemon=True).start()
        test.addCleanup(self.srv.server_close)
        test.addCleanup(self.srv.shutdown)
        self.url = "http://127.0.0.1:%d/zns" % self.srv.server_port

    @property
    def requests(self):
        return self.srv.requests


def found(name="kzgpu", address=ZADDR):
    return (200, {"jsonrpc": "2.0", "id": 1, "result": {
        "name": name, "address": address, "txid": "ab" * 32, "height": 1,
        "last_action": "claim", "expires_at": "1829098142"}}, {})


def refused_url():
    s = HTTPServer(("127.0.0.1", 0), RpcHandler)
    port = s.server_port
    s.server_close()
    return "http://127.0.0.1:%d/" % port


class TestNames(unittest.TestCase):
    def test_normalize(self):
        for given, want in [("KzGPU.zcash", "kzgpu"), (" kzgpu ", "kzgpu"), ("a1", "a1"),
                            ("x" * 63, "x" * 63)]:
            self.assertEqual(zns.normalize(given), want)
        for bad in ("", ".zcash", "kz-gpu", "kz.gpu", "kzgpu.zec", "x" * 64, "кз", 5, None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    zns.normalize(bad)

    def test_display(self):
        self.assertEqual(zns.display("kzgpu"), "kzgpu.zcash")


class TestResolver(unittest.TestCase):
    def test_found_and_request_shape(self):
        srv = RpcServer(self, found())
        self.assertEqual(zns.Resolver([srv.url]).resolve("KzGPU.zcash"), ZADDR)
        ctype, raw = srv.requests[0]
        self.assertEqual(ctype, "application/json")
        self.assertEqual(json.loads(raw), {"jsonrpc": "2.0", "id": 1, "method": "resolve",
                                           "params": {"query": "kzgpu"}})

    def test_not_registered_is_none(self):
        srv = RpcServer(self, (200, {"jsonrpc": "2.0", "id": 1, "result": None}, {}))
        self.assertIsNone(zns.Resolver([srv.url]).resolve("kzgpu"))

    def test_transparent_address_refused(self):
        srv = RpcServer(self, found(address="tmEZhbWHTpdKMw5it8YDspUXSMGQyFwovpU"))
        with self.assertRaises(zns.NotShielded):
            zns.Resolver([srv.url]).resolve("kzgpu")

    def test_unexpected_answers(self):
        for reply in [found(name="other"), found(address="utest1 bad"), found(address=5),
                      (200, b"not json", {}), (200, [1], {}),
                      (200, {"jsonrpc": "2.0", "id": 1, "error": {"code": 1, "message": "x"}}, {}),
                      (200, {"jsonrpc": "2.0", "id": 1, "result": "x"}, {}),
                      (200, b"{" + b" " * (zns.LIMIT + 1) + b"}", {}),
                      (400, {"error": "bad"}, {}),
                      (302, b"", {"Location": "http://example.invalid/"})]:
            with self.subTest(reply=reply[:1] + (str(reply[1])[:40],)):
                srv = RpcServer(self, reply)
                with self.assertRaises(zns.ZnsError):
                    zns.Resolver([srv.url]).resolve("kzgpu")

    def test_next_url_only_without_answer(self):
        good = RpcServer(self, found())
        down = RpcServer(self, (503, b"", {}))
        self.assertEqual(zns.Resolver([refused_url(), down.url, good.url]).resolve("kzgpu"), ZADDR)
        final = RpcServer(self, (404, b"", {}))  # ответ резолвера окончательный
        unused = RpcServer(self, found())
        with self.assertRaises(zns.ZnsError):
            zns.Resolver([final.url, unused.url]).resolve("kzgpu")
        self.assertEqual(unused.requests, [])

    def test_all_down(self):
        with self.assertRaises(zns.ZnsError):
            zns.Resolver([refused_url()], timeout=2).resolve("kzgpu")

    def test_bad_name_and_urls(self):
        with self.assertRaises(ValueError):
            zns.Resolver(["http://127.0.0.1:1/"]).resolve("bad name")
        for urls in (["ftp://x"], [5]):
            with self.assertRaises(ValueError):
                zns.Resolver(urls)
        self.assertEqual(zns.Resolver().urls, zns.NETWORKS["test"])


# --- кошелёк: адрес принадлежит ключу ---------------------------------------

class TestOwnsAddress(unittest.TestCase):
    def wallet(self, reply):
        srv = RpcServer(self, reply)
        url = srv.url.rsplit("/", 1)[0]
        return Wallet(url, timeout=5), srv

    def test_ismine(self):
        for mine in (True, False):
            w, srv = self.wallet((200, {"result": {"isvalid": True, "ismine": mine}, "error": None}, {}))
            self.assertIs(w.owns_address("m1", ZADDR), mine)
            body = json.loads(srv.requests[0][1])
            self.assertEqual((body["method"], body["params"]), ("z_validateaddress", [ZADDR]))

    def test_invalid_address_is_not_mine(self):
        w, _ = self.wallet((200, {"result": {"isvalid": False}, "error": None}, {}))
        self.assertFalse(w.owns_address("m1", ZADDR))

    def test_unexpected_result(self):
        for result in ({"isvalid": True}, {"isvalid": True, "ismine": "yes"}, [1], None):
            w, _ = self.wallet((200, {"result": result, "error": None}, {}))
            with self.assertRaises(WalletError):
                w.owns_address("m1", ZADDR)

    def test_checks_arguments_before_request(self):
        w, srv = self.wallet((200, {"result": None, "error": None}, {}))
        for name, addr in (("m1", "tmEZhbWHTpdKMw5it8YDspUXSMGQyFwovpU"), ("BAD", ZADDR)):
            with self.assertRaises(ValueError):
                w.owns_address(name, addr)
        self.assertEqual(srv.requests, [])


# --- база ---------------------------------------------------------------------

OLD_LINE = """CREATE TABLE invoice_line (
    invoice_id TEXT NOT NULL REFERENCES invoice(id),
    machine_id TEXT NOT NULL REFERENCES machine(id),
    address TEXT NOT NULL UNIQUE CHECK(address GLOB '[uz]*'),
    amount_zat INTEGER NOT NULL,
    received_zat INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (invoice_id, machine_id)
)"""


class TestSchema(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "t.db")

    def seed(self, c):
        c.execute("INSERT INTO machine(id, token_hash, price_zat_hour, base_url, cpus, mem_mb,"
                  " wallet_account) VALUES ('m1', ?, 1, 'http://h', 1, 1, 0)", ("a" * 64,))
        c.execute("INSERT INTO machine(id, token_hash, price_zat_hour, base_url, cpus, mem_mb,"
                  " wallet_account) VALUES ('m2', ?, 1, 'http://h', 1, 1, 0)", ("b" * 64,))
        c.execute("INSERT INTO deploy(id, archive, created) VALUES (?, x'1f8b', 1)", (DEPLOY,))
        for i in ("i1", "i2"):
            c.execute("INSERT INTO invoice(id, deploy_id, minutes, created, expires)"
                      " VALUES (?, ?, 1, 1, 1801)", (i, DEPLOY))

    def test_old_database_migrated_keeping_rows(self):
        c = sqlite3.connect(self.path)
        c.executescript(db.SCHEMA.split("CREATE TABLE IF NOT EXISTS invoice_line")[0])
        c.execute(OLD_LINE)
        self.seed(c)
        c.execute("INSERT INTO invoice_line VALUES ('i1', 'm1', 'u1old', 5, 2)")
        c.commit()
        c.close()
        conn = db.connect(self.path)
        try:
            sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'invoice_line'").fetchone()[0]
            self.assertIn("UNIQUE(invoice_id, address)", sql)
            self.assertEqual([tuple(r) for r in conn.execute("SELECT * FROM invoice_line")],
                             [("i1", "m1", "u1old", 5, 2)])
            with conn:
                conn.execute("INSERT INTO invoice_line VALUES ('i2', 'm1', 'u1old', 5, 0)")
        finally:
            conn.close()
        db.connect(self.path).close()  # повторное открытие ничего не ломает

    def test_address_unique_within_invoice_only(self):
        conn = db.connect(self.path)
        self.addCleanup(conn.close)
        with conn:
            self.seed(conn)
            conn.execute("INSERT INTO invoice_line VALUES ('i1', 'm1', 'u1z', 5, 0)")
            conn.execute("INSERT INTO invoice_line VALUES ('i2', 'm1', 'u1z', 5, 0)")
        with self.assertRaises(sqlite3.IntegrityError):
            with conn:
                conn.execute("INSERT INTO invoice_line VALUES ('i1', 'm2', 'u1z', 5, 0)")

    def test_machine_zns_constraints(self):
        conn = db.connect(self.path)
        self.addCleanup(conn.close)
        with conn:
            self.seed(conn)
        ins = "INSERT INTO machine_zns(machine_id, name, address, status, since) VALUES (?, ?, ?, ?, 1)"
        for bad in [("m1", "Kz", ZADDR, "pending"), ("m1", "kz.zcash", ZADDR, "pending"),
                    ("m1", "kz", "tmAbc", "pending"), ("m1", "kz", "u1 x", "pending"),
                    ("m1", "kz", ZADDR, "maybe"), ("mX", "kz", ZADDR, "pending")]:
            with self.subTest(bad=bad):
                with self.assertRaises(sqlite3.IntegrityError):
                    with conn:
                        conn.execute(ins, bad)
        with conn:  # один адрес у двух машин допустим, пока подтверждён не больше чем у одной
            conn.execute(ins, ("m1", "kz", ZADDR, "verified"))
            conn.execute(ins, ("m2", "kz", ZADDR, "pending"))
        with self.assertRaises(sqlite3.IntegrityError):
            with conn:
                conn.execute("UPDATE machine_zns SET status = 'verified' WHERE machine_id = 'm2'")


# --- сервис -----------------------------------------------------------------

class FakeWallet:
    def __init__(self):
        self.created = []
        self.n = 0
        self.mine = {}        # machine_id -> ответ owns_address (или исключение)
        self.not_ready = set()  # new_address отвечает ошибкой
        self.payments = {}

    def create_watch_account(self, name, viewing_key):
        self.created.append(name)

    def new_address(self, name):
        if name in self.not_ready:
            raise WalletError("not ready")
        self.n += 1
        return "u1fresh%d" % self.n

    def owns_address(self, name, address):
        result = self.mine.get(name, False)
        if isinstance(result, Exception):
            raise result
        return result and address == ZADDR

    def incoming(self, name):
        return list(self.payments.get(name, []))

    def pay(self, name, address, amount, memo):
        rows = self.payments.setdefault(name, [])
        rows.append({"txid": "%064x" % (len(rows) + 1), "output_index": 0, "address": address,
                     "amount_zat": amount, "memo": memo, "confirmations": 0})


class FakeResolver:
    def __init__(self, answer=ZADDR):
        self.answer = answer
        self.asked = []

    def resolve(self, name):
        self.asked.append(name)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


GZ = b"\x1f\x8b" + b"archive"
REG = {"price_zat_hour": 3600, "base_url": "http://10.0.0.1", "cpus": 2, "mem_mb": 512,
       "gpu": False, "viewing_key": "uview-secret"}


class ServiceBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = os.path.join(tmp.name, "t.db")
        self.server = service.make_server(self.db_path, "127.0.0.1", 0, "http://wallet.invalid")
        self.wallet = FakeWallet()
        self.resolver = FakeResolver()
        self.server.settings["wallet"] = self.wallet
        self.server.settings["zns"] = self.resolver
        t = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01},
                             daemon=True)
        t.start()
        self.addCleanup(t.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, method, path, data=None, token=None, raw=None):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        try:
            h = {"Authorization": "Bearer " + token} if token else {}
            body = raw if raw is not None else (None if data is None else json.dumps(data).encode())
            c.request(method, path, body=body, headers=h)
            r = c.getresponse()
            return r.status, json.loads(r.read() or b"null")
        finally:
            c.close()

    def register(self, **over):
        status, data = self.call("POST", "/machines", {**REG, **over})
        self.assertEqual(status, 201, data)
        self.call("GET", "/agent/jobs", token=data["token"])  # в сети
        return data

    def sql(self, query, args=()):
        c = db.connect(self.db_path)
        try:
            with c:
                return [tuple(r) for r in c.execute(query, args)]
        finally:
            c.close()


class TestRegister(ServiceBase):
    def test_register_with_zns_name(self):
        data = self.register(zns_name="KzGPU.zcash")
        self.assertEqual((data["zns_name"], data["zns_status"]), ("kzgpu.zcash", "pending"))
        self.assertEqual(self.resolver.asked, ["kzgpu"])
        self.assertEqual(self.sql("SELECT name, address, status FROM machine_zns"),
                         [("kzgpu", ZADDR, "pending")])
        listed = self.call("GET", "/machines")[1][0]
        self.assertEqual((listed["zns_name"], listed["zns_status"]), ("kzgpu.zcash", "pending"))

    def test_self_wallet_machine_cannot_bind_name(self):
        # имя проверяется по ключу просмотра; у машины со своим кошельком его нет
        self.server.settings["register_secret"] = "s"
        body = {**REG, "secret": "s", "self_wallet": True, "zns_name": "kzgpu"}
        del body["viewing_key"]
        status, data = self.call("POST", "/machines", body)
        self.assertEqual((status, data), (400, {"error": "zns_name needs viewing_key"}))
        self.assertEqual(self.resolver.asked, [])

    def test_register_without_zns_name_unchanged(self):
        data = self.register()
        self.assertEqual(set(data), {"machine_id", "token"})
        self.assertNotIn("zns_name", self.call("GET", "/machines")[1][0])
        self.assertEqual(self.resolver.asked, [])

    def test_register_errors_leave_nothing(self):
        cases = [({"zns_name": "bad name"}, ZADDR, 400, "bad zns_name"),
                 ({"zns_name": 5}, ZADDR, 400, "bad zns_name"),
                 ({"zns_name": "kzgpu"}, None, 400, "zns name not found"),
                 ({"zns_name": "kzgpu"}, zns.NotShielded("t"), 400, "zns address not shielded"),
                 ({"zns_name": "kzgpu"}, zns.ZnsError("down"), 503, "zns unavailable")]
        for over, answer, code, text in cases:
            with self.subTest(over=over, answer=answer):
                self.resolver.answer = answer
                status, data = self.call("POST", "/machines", {**REG, **over})
                self.assertEqual((status, data), (code, {"error": text}))
        self.assertEqual(self.wallet.created, [])
        self.assertEqual(self.sql("SELECT count(*) FROM machine"), [(0,)])


class TestVerify(ServiceBase):
    def setUp(self):
        super().setUp()
        self.mid = self.register(zns_name="kzgpu")["machine_id"]
        self.since = self.sql("SELECT since FROM machine_zns")[0][0]

    def status(self):
        return self.sql("SELECT status FROM machine_zns")[0][0]

    def verify(self, now):
        service.verify_zns(self.db_path, self.wallet, now)

    def test_verified_when_key_sees_address(self):
        self.verify(self.since + 1)
        self.assertEqual(self.status(), "pending")  # кошелёк ещё не подхватил ключ
        self.wallet.mine[self.mid] = WalletError("down")
        self.verify(self.since + 2)
        self.assertEqual(self.status(), "pending")
        self.wallet.mine[self.mid] = True
        self.verify(self.since + 3)
        self.assertEqual(self.status(), "verified")
        self.assertEqual(self.call("GET", "/machines")[1][0]["zns_status"], "verified")

    def test_rejected_only_when_wallet_ready_and_window_passed(self):
        late = self.since + service.ZNS_VERIFY_WINDOW + 1
        self.wallet.not_ready.add(self.mid)
        self.verify(late)
        self.assertEqual(self.status(), "pending")
        self.wallet.not_ready.clear()
        self.verify(late)
        self.assertEqual(self.status(), "rejected")
        self.wallet.mine[self.mid] = True
        self.verify(late + 1)
        self.assertEqual(self.status(), "rejected")  # окончательно

    def test_same_address_verified_once(self):
        other = self.register(zns_name="kzgpu")["machine_id"]
        self.wallet.mine[self.mid] = self.wallet.mine[other] = True
        self.verify(self.since + 1)
        self.assertEqual(sorted(r[0] for r in self.sql("SELECT status FROM machine_zns")),
                         ["rejected", "verified"])


class TestInvoices(ServiceBase):
    def setUp(self):
        super().setUp()
        reg = self.register(zns_name="kzgpu")
        self.zmid, self.ztoken = reg["machine_id"], reg["token"]
        reg = self.register()
        self.mid, self.token = reg["machine_id"], reg["token"]
        self.label = {self.zmid: "kzgpu.zcash", self.mid: None}

    def deploy(self, zns="&zns=1"):
        status, data = self.call("POST", "/deploys?minutes=60" + zns, raw=GZ)
        self.assertEqual(status, 201, data)
        did = data["deploy_id"]
        for tok in (self.ztoken, self.token):
            for state in ("building", "ready"):
                self.call("POST", "/agent/replicas/" + did, {"state": state}, tok)
        return did

    def invoice(self, did):
        return self.call("GET", "/deploys/" + did)[1]["invoice"]

    def verify(self):
        self.wallet.mine[self.zmid] = True
        service.verify_zns(self.db_path, self.wallet, int(time.time()))

    def test_pending_name_gets_fresh_address_and_no_label(self):
        did = self.deploy()
        service.make_invoices(self.db_path, self.wallet, int(time.time()))
        inv = self.invoice(did)
        self.assertEqual(sorted(l["address"] for l in inv["lines"]), ["u1fresh1", "u1fresh2"])
        self.assertFalse(any("zns_name" in l for l in inv["lines"]))
        self.assertNotIn("label", inv["zip321_uri"])

    def test_verified_name_address_label_and_uri(self):
        self.verify()
        did = self.deploy()
        service.make_invoices(self.db_path, self.wallet, int(time.time()) - 60)  # продление не чаще раза в 10 с
        inv = self.invoice(did)
        lines = {l["machine_id"]: l for l in inv["lines"]}
        self.assertEqual(lines[self.zmid]["address"], ZADDR)
        self.assertEqual(lines[self.zmid]["zns_name"], "kzgpu.zcash")
        self.assertNotIn("zns_name", lines[self.mid])
        self.assertEqual(self.wallet.n, 1)  # новый адрес только у машины без имени
        q = urllib.parse.parse_qs(inv["zip321_uri"][len("zcash:?"):])
        order = [l["machine_id"] for l in inv["lines"]]
        for i, m in enumerate(order):
            sfx = "" if i == 0 else ".%d" % i
            self.assertEqual(q["address" + sfx], [lines[m]["address"]])
            self.assertEqual(q["amount" + sfx], ["0.000036"])
            self.assertEqual(q["memo" + sfx], [b64(did)])
            self.assertEqual(q.get("label" + sfx), None if self.label[m] is None else [self.label[m]])
        # продление: тот же адрес имени во втором счёте
        status, data = self.call("POST", "/deploys/%s/invoices" % did, {"minutes": 30})
        self.assertEqual(status, 201, data)
        ext = {l["machine_id"]: l for l in data["invoice"]["lines"]}
        self.assertEqual(ext[self.zmid]["address"], ZADDR)
        self.assertNotEqual(ext[self.mid]["address"], lines[self.mid]["address"])
        self.assertEqual(self.invoice(did), data["invoice"])

    def test_without_customer_request_every_invoice_gets_fresh_addresses(self):
        # принцип I: адрес имени повторялся бы из счёта в счёт, поэтому он только по просьбе
        self.verify()
        did = self.deploy(zns="")
        service.make_invoices(self.db_path, self.wallet, int(time.time()) - 60)
        first = self.invoice(did)
        status, data = self.call("POST", "/deploys/%s/invoices" % did, {"minutes": 30})
        self.assertEqual(status, 201, data)
        seen = [l["address"] for inv in (first, data["invoice"]) for l in inv["lines"]]
        self.assertEqual(len(set(seen)), 4)
        self.assertNotIn(ZADDR, seen)
        for inv in (first, data["invoice"]):
            self.assertFalse(any("zns_name" in l for l in inv["lines"]))
            self.assertNotIn("label", inv["zip321_uri"])
        self.assertEqual(self.call("POST", "/deploys?minutes=60&zns=yes", raw=GZ)[0], 400)

    def test_uri_only_for_unpaid_and_not_expired(self):
        self.verify()
        did = self.deploy()
        service.make_invoices(self.db_path, self.wallet, int(time.time()))
        self.sql("UPDATE invoice_line SET received_zat = amount_zat WHERE machine_id = ?", (self.mid,))
        uri = self.invoice(did)["zip321_uri"]
        self.assertEqual(uri, "zcash:%s?amount=0.000036&memo=%s&label=kzgpu.zcash" % (ZADDR, b64(did)))
        self.sql("UPDATE invoice_line SET received_zat = amount_zat")
        self.assertIsNone(self.invoice(did)["zip321_uri"])
        self.sql("UPDATE invoice_line SET received_zat = 0")
        self.sql("UPDATE invoice SET created = 1, expires = 1801")
        self.assertIsNone(self.invoice(did)["zip321_uri"])

    def test_payment_to_name_credited_by_memo_to_newest_line(self):
        self.verify()
        did = self.deploy()
        now = int(time.time())
        service.make_invoices(self.db_path, self.wallet, now - 60)  # продление не чаще раза в 10 с
        self.call("POST", "/deploys/%s/invoices" % did, {"minutes": 30})
        # zecd показывает адрес из одного Orchard-получателя, не строку адреса имени
        self.wallet.pay(self.zmid, ZREDUCED, 1800, "e" * 32)   # чужой memo: не засчитан
        self.wallet.pay(self.zmid, ZREDUCED, 1800, did)
        self.wallet.pay(self.mid, ZREDUCED, 3600, did)          # машина без имени: адрес не её строки
        service.check_payments(self.db_path, self.wallet, now + 5)
        rows = self.sql("SELECT l.machine_id, i.minutes, l.received_zat FROM invoice_line l"
                        " JOIN invoice i ON i.id = l.invoice_id ORDER BY l.machine_id, i.minutes")
        self.assertEqual(sorted(rows), sorted([(self.zmid, 30, 1800), (self.zmid, 60, 0),
                                               (self.mid, 30, 0), (self.mid, 60, 0)]))
        paid = dict(self.sql("SELECT machine_id, paid_until FROM replica"))
        self.assertEqual(paid[self.zmid], now + 5 + 1800)
        self.assertEqual(paid[self.mid], 0)

    def test_job_invoice_uses_name_address(self):
        self.verify()
        self.sql("UPDATE machine SET gpu = 1, gpu_power = 1 WHERE id = ?", (self.zmid,))
        self.call("GET", "/agent/gpu-jobs", token=self.ztoken)
        status, data = self.call("POST", "/jobs?max_seconds=10&zns=1", raw=GZ)
        self.assertEqual(status, 201, data)
        job = data["job_id"]
        self.call("POST", "/agent/gpu-jobs/" + job, {"state": "done", "seconds": 5, "output": "ok"},
                  self.ztoken)
        service.make_job_invoices(self.db_path, self.wallet, int(time.time()))
        inv = self.call("GET", "/jobs/" + job)[1]["invoice"]
        self.assertEqual(inv["lines"][0]["address"], ZADDR)
        # без просьбы заказчика задача получает новый адрес
        other = self.call("POST", "/jobs?max_seconds=10", raw=GZ)[1]["job_id"]
        self.call("POST", "/agent/gpu-jobs/" + other, {"state": "done", "seconds": 5,
                                                       "output": "ok"}, self.ztoken)
        service.make_job_invoices(self.db_path, self.wallet, int(time.time()))
        plain = self.call("GET", "/jobs/" + other)[1]["invoice"]
        self.assertNotEqual(plain["lines"][0]["address"], ZADDR)
        self.assertNotIn("label", plain["zip321_uri"])
        self.assertIn("label=kzgpu.zcash", inv["zip321_uri"])
        self.assertIn("memo=" + b64(job), inv["zip321_uri"])


class TestServiceArgs(unittest.TestCase):
    def test_zns_url_setting(self):
        with tempfile.TemporaryDirectory() as d:
            s = service.make_server(os.path.join(d, "t.db"), "127.0.0.1", 0, "http://w",
                                    zns_urls=["http://r1/"])
            try:
                self.assertEqual(s.settings["zns_urls"], ("http://r1/",))
            finally:
                s.server_close()


# --- клиент и агент -----------------------------------------------------------

class CliHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        raw = json.dumps(self.server.answer).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class TestCli(unittest.TestCase):
    def setUp(self):
        self.srv = HTTPServer(("127.0.0.1", 0), CliHandler)
        threading.Thread(target=self.srv.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        p = mock.patch.dict(os.environ, {"ZHOST_SERVICE": "http://127.0.0.1:%d" % self.srv.server_port})
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("ZHOST_WALLET", None)

    def state(self, zns_name="kzgpu.zcash", expires=None):
        line = {"machine_id": "m1", "address": ZADDR, "amount_zat": 100_000, "received_zat": 0}
        if zns_name is not None:
            line["zns_name"] = zns_name
        self.srv.answer = {"deploy_id": DEPLOY, "public_id": "a" * 32, "replicas": [],
                           "invoice": {
            "id": "i1", "minutes": 60, "expires": expires or int(time.time()) + 600,
            "lines": [line, {"machine_id": "m2", "address": "utest1other", "amount_zat": 5,
                             "received_zat": 0}]}}

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def want(self, label="&label=kzgpu.zcash"):
        return ("Оплатить в Zingo: zcash:?address=%s&amount=0.001&memo=%s%s"
                "&address.1=utest1other&amount.1=0.00000005&memo.1=%s"
                % (ZADDR, b64(DEPLOY), label, b64(DEPLOY)))

    def test_status_prints_zingo_link_with_name(self):
        self.state()
        code, out, err = self.run_cli("status", DEPLOY)
        self.assertEqual(code, 0, err)
        self.assertIn("m1 (kzgpu.zcash)", out)
        self.assertIn(self.want(), out)

    def test_pay_without_wallet_offers_zingo(self):
        self.state()
        code, out, err = self.run_cli("pay", DEPLOY)
        self.assertEqual(code, 1)
        self.assertIn(self.want(), out)
        self.assertIn("Zingo", err)

    def test_bad_name_from_service_is_dropped(self):
        self.state(zns_name="evil\x1b[31m.zcash")
        code, out, _ = self.run_cli("status", DEPLOY)
        self.assertIn(self.want(label=""), out)
        self.assertNotIn("\x1b", out)

    def test_expired_invoice_no_link(self):
        self.state(expires=int(time.time()) - 1)
        code, out, _ = self.run_cli("status", DEPLOY)
        self.assertNotIn("Zingo", out)


class TestAgent(unittest.TestCase):
    def test_register_sends_zns_name(self):
        with tempfile.TemporaryDirectory() as d:
            a = agent_module.Agent(os.path.join(d, "a.json"), "http://127.0.0.1:1")
            sent = []

            def fake_json(method, path, body=None, **kw):
                sent.append(body)
                return {"machine_id": "m" * 32, "token": "t"}

            a._json = fake_json
            a.register(1, "http://h", "uview", 1, 1, False, zns_name="kzgpu.zcash")
            a.register(1, "http://h", "uview", 1, 1, False)
        self.assertEqual(sent[0]["zns_name"], "kzgpu.zcash")
        self.assertNotIn("zns_name", sent[1])


if __name__ == "__main__":
    unittest.main()
