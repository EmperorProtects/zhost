"""Режим «машина сама следит за своим кошельком»: пул адресов и отчёты о платежах."""
import http.client
import json
import os
import tempfile
import threading
import unittest

from zhost import db, service
from zhost.wallet import WalletError

NOW = 1_000_000
D1 = "d" * 32
D2 = "e" * 32
REG = {"price_zat_hour": 3600, "base_url": "http://10.0.0.1", "cpus": 2, "mem_mb": 512}
TXID = "%064x"


class CountingWallet:
    """Кошелёк сервиса; записывает все обращения, чтобы проверить, что по машине без ключа их нет."""

    def __init__(self):
        self.calls = []
        self.n = 0
        self.entries = {}

    def create_watch_account(self, name, viewing_key):
        self.calls.append(("create", name))

    def new_address(self, name):
        self.calls.append(("new_address", name))
        self.n += 1
        return "u1wallet%d" % self.n

    def incoming(self, name):
        self.calls.append(("incoming", name))
        return list(self.entries.get(name, []))


class SelfWalletCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = os.path.join(tmp.name, "t.db")
        self.server = service.make_server(self.db_path, "127.0.0.1", 0, "http://wallet.invalid")
        self.server.clock = lambda: NOW
        self.wallet = CountingWallet()
        self.server.settings["wallet"] = self.wallet
        self.server.settings["register_secret"] = "reg-secret"
        thread = threading.Thread(target=self.server.serve_forever,
                                  kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()

        def stop():
            self.server.shutdown()
            self.server.server_close()
            thread.join()

        self.addCleanup(stop)

    def call(self, method, path, data=None, token=None):
        h = {"Authorization": "Bearer " + token} if token else {}
        c = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        try:
            c.request(method, path, None if data is None else json.dumps(data).encode(), h)
            r = c.getresponse()
            raw = r.read()
            return r.status, json.loads(raw) if raw else None
        finally:
            c.close()

    def register(self, key=None):
        body = dict(REG, secret="reg-secret")
        if key:
            body["viewing_key"] = key
        else:
            body["self_wallet"] = True
        status, res = self.call("POST", "/machines", body)
        self.assertEqual(status, 201, res)
        return res["machine_id"], res["token"]

    def conn(self):
        return db.connect(self.db_path)

    def add_addresses(self, token, *names):
        status, res = self.call("POST", "/agent/addresses", {"addresses": list(names)}, token)
        self.assertEqual(status, 200, res)
        return res["accepted"]

    def add_deploy(self, mid, deploy=D1, address="u1line", amount=3600, state="ready",
                   lines=True, invoice="i1"):
        c = self.conn()
        with c:
            if c.execute("SELECT 1 FROM deploy WHERE id = ?", (deploy,)).fetchone() is None:
                c.execute("INSERT INTO deploy(id, archive, created) VALUES (?, x'1f8b', ?)",
                          (deploy, NOW))
            c.execute("INSERT INTO replica(deploy_id, machine_id, state) VALUES (?, ?, ?)",
                      (deploy, mid, state))
            c.execute("INSERT OR IGNORE INTO invoice(id, deploy_id, minutes, created, expires)"
                      " VALUES (?, ?, 60, ?, ?)", (invoice, deploy, NOW, NOW + 1800))
            if lines:
                c.execute("INSERT INTO invoice_line(invoice_id, machine_id, address, amount_zat)"
                          " VALUES (?, ?, ?, ?)", (invoice, mid, address, amount))
        c.close()

    def line_state(self, mid, deploy=D1):
        c = self.conn()
        try:
            line = c.execute("SELECT received_zat FROM invoice_line WHERE machine_id = ?",
                             (mid,)).fetchone()
            rep = c.execute("SELECT paid_until FROM replica WHERE machine_id = ? AND deploy_id = ?",
                            (mid, deploy)).fetchone()
            n = c.execute("SELECT count(*) FROM payment").fetchone()[0]
            return line["received_zat"], rep["paid_until"], n
        finally:
            c.close()

    def pay(self, token, address="u1line", amount=3600, memo=D1, txid=None, vout=0):
        return self.call("POST", "/agent/payments", {"payments": [
            {"txid": txid or TXID % 1, "vout": vout, "address": address,
             "amount_zat": amount, "memo": memo}]}, token)

    def pool(self, mid):
        c = self.conn()
        try:
            return [tuple(r) for r in c.execute(
                "SELECT address, used FROM pay_address WHERE machine_id = ? ORDER BY created, rowid",
                (mid,))]
        finally:
            c.close()


class TestRegister(SelfWalletCase):
    def test_without_key_no_wallet_call(self):
        mid, _ = self.register()
        self.assertEqual(self.wallet.calls, [])
        c = self.conn()
        self.assertEqual(c.execute("SELECT self_wallet FROM machine WHERE id = ?",
                                   (mid,)).fetchone()[0], 1)
        c.close()
        status, _ = self.call("POST", "/machines", {**REG, "secret": "reg-secret",
                                                    "self_wallet": True, "viewing_key": None})
        self.assertEqual(status, 201)
        self.assertEqual(self.wallet.calls, [])

    def test_self_wallet_must_be_explicit_and_never_open(self):
        base = dict(REG, secret="reg-secret")
        for body in (base, {**base, "viewing_key": None},                  # ни ключа, ни флага
                     {**base, "self_wallet": False},
                     {**base, "self_wallet": True, "viewing_key": "uview-secret"},
                     {**base, "self_wallet": 1}, {**base, "self_wallet": "true"}):
            with self.subTest(body=body):
                self.assertEqual(self.call("POST", "/machines", body)[0], 400)
        self.assertEqual(self.call("POST", "/machines", {**base, "secret": "x",
                                                         "self_wallet": True})[0], 403)
        self.assertEqual(self.wallet.calls, [])
        del self.server.settings["register_secret"]  # секрет не задан: без ключа нельзя
        self.assertEqual(self.call("POST", "/machines", {**REG, "self_wallet": True})[0], 403)
        self.assertEqual(self.call("POST", "/machines", {**REG, "viewing_key": "uview"})[0], 201)

    def test_with_key_as_before(self):
        mid, _ = self.register("uview-secret")
        self.assertEqual(self.wallet.calls, [("create", mid)])
        c = self.conn()
        self.assertEqual(c.execute("SELECT self_wallet FROM machine").fetchone()[0], 0)
        c.close()

    def test_bad_key_still_rejected(self):
        for bad in ("", 5, "k" * 2049):
            self.assertEqual(self.call("POST", "/machines", {**REG, "secret": "reg-secret",
                                                              "viewing_key": bad})[0], 400)

    def test_jobs_need_addresses(self):
        _, token = self.register()
        _, vk_token = self.register("uview-secret")
        self.assertEqual(self.call("GET", "/agent/jobs", token=token)[1],
                         {"jobs": [], "need_addresses": 8})
        self.assertEqual(self.call("GET", "/agent/jobs", token=vk_token)[1], [])
        self.add_addresses(token, "u1a", "u1b", "u1c")
        self.assertEqual(self.call("GET", "/agent/jobs", token=token)[1]["need_addresses"], 5)


class TestOldSchema(unittest.TestCase):
    def test_db_without_self_wallet_is_not_silent(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "old.db")
            c = sqlite3.connect(p)
            c.execute("CREATE TABLE machine (id TEXT, gpu_power INTEGER)")
            c.commit()
            c.close()
            with self.assertRaises(RuntimeError):
                db.connect(p)


class TestAddresses(SelfWalletCase):
    def test_validation(self):
        _, token = self.register()
        for bad in (None, [], ["t1transparent"], ["u1 bad"], ["u1bad!"], [5], ["u" + "a" * 512],
                    ["u1a%d" % i for i in range(17)], "u1a", [""]):
            with self.subTest(bad=bad):
                self.assertEqual(self.call("POST", "/agent/addresses", {"addresses": bad},
                                           token)[0], 400)
        self.assertEqual(self.pool(_), [])
        self.assertEqual(self.call("POST", "/agent/addresses", {"addresses": ["u" + "a" * 511]},
                                   token), (200, {"accepted": 1}))

    def test_viewing_key_machine_gets_409(self):
        _, token = self.register("uview-secret")
        self.assertEqual(self.call("POST", "/agent/addresses", {"addresses": ["u1a"]}, token)[0], 409)
        self.assertEqual(self.call("POST", "/agent/payments", {"payments": []}, token)[0], 409)

    def test_pool_capped_at_64_unused(self):
        mid, token = self.register()
        total = 0
        for i in range(5):
            total += self.add_addresses(token, *["u1a%dx%d" % (i, j) for j in range(16)])
        self.assertEqual(total, 64)
        self.assertEqual(len(self.pool(mid)), 64)
        self.assertEqual(self.call("GET", "/agent/jobs", token=token)[1]["need_addresses"], 0)

    def test_duplicates_ignored(self):
        mid, token = self.register()
        self.assertEqual(self.add_addresses(token, "u1a", "u1a", "u1b"), 2)
        self.assertEqual(self.add_addresses(token, "u1a"), 0)

    def test_other_machines_address_not_reassigned(self):
        m1, t1 = self.register()
        m2, t2 = self.register()
        self.add_addresses(t1, "u1shared")
        self.assertEqual(self.add_addresses(t2, "u1shared"), 0)
        self.assertEqual(self.pool(m1), [("u1shared", 0)])
        self.assertEqual(self.pool(m2), [])

    def test_address_of_existing_line_not_accepted(self):
        m1, t1 = self.register()
        m2, t2 = self.register("uview-secret")
        self.add_deploy(m2, address="u1taken")
        self.assertEqual(self.add_addresses(t1, "u1taken"), 0)


class TestPayments(SelfWalletCase):
    def setUp(self):
        super().setUp()
        self.mid, self.token = self.register()
        self.add_deploy(self.mid)

    def test_credits_once(self):
        self.assertEqual(self.pay(self.token), (200, {"credited": 1}))
        self.assertEqual(self.line_state(self.mid), (3600, NOW + 3600, 1))
        self.pay(self.token)
        self.assertEqual(self.line_state(self.mid), (3600, NOW + 3600, 1))

    def test_same_as_check_payments_underpaid_then_completed(self):
        self.pay(self.token, amount=1000)
        self.assertEqual(self.line_state(self.mid), (1000, 0, 1))
        self.pay(self.token, amount=2600, txid=TXID % 2)
        self.assertEqual(self.line_state(self.mid), (3600, NOW + 3600, 2))

    def test_top_up_on_paid_line(self):
        self.pay(self.token)
        self.pay(self.token, amount=1800, txid=TXID % 2)
        self.assertEqual(self.line_state(self.mid), (5400, NOW + 3600 + 1800, 2))

    def test_overpayment_extends_proportionally(self):
        self.pay(self.token, amount=7200)
        self.assertEqual(self.line_state(self.mid), (7200, NOW + 7200, 1))

    def test_wrong_memo_or_address_not_credited(self):
        for memo in ("f" * 32, None, D1.upper()):
            self.pay(self.token, memo=memo, txid=TXID % (10 + len(str(memo))))
        self.pay(self.token, address="u1unknown", txid=TXID % 99)
        self.assertEqual(self.line_state(self.mid)[:2], (0, 0))

    def test_other_machines_line_not_credited(self):
        m2, _ = self.register("uview-secret")
        self.add_deploy(m2, deploy=D2, address="u1other", invoice="i2")
        self.assertEqual(self.pay(self.token, address="u1other", memo=D2)[0], 200)
        c = self.conn()
        self.assertEqual(c.execute("SELECT received_zat FROM invoice_line WHERE machine_id = ?",
                                   (m2,)).fetchone()[0], 0)
        self.assertEqual(c.execute("SELECT paid_until FROM replica WHERE machine_id = ?",
                                   (m2,)).fetchone()[0], 0)
        c.close()

    def test_report_cannot_squat_real_payment_of_other_machine(self):
        m2, _ = self.register("uview-secret")
        self.add_deploy(m2, deploy=D2, address="u1other", invoice="i2")
        self.pay(self.token, address="u1x", txid=TXID % 7)  # выдуманный платёж с тем же txid
        self.wallet.entries[m2] = [{"txid": TXID % 7, "output_index": 0, "address": "u1other",
                                    "amount_zat": 3600, "memo": D2, "confirmations": 1}]
        service.check_payments(self.db_path, self.wallet, NOW + 5)
        c = self.conn()
        self.assertEqual(c.execute("SELECT received_zat FROM invoice_line WHERE machine_id = ?",
                                   (m2,)).fetchone()[0], 3600)
        c.close()

    def test_validation(self):
        good = {"txid": TXID % 1, "vout": 0, "address": "u1line", "amount_zat": 5, "memo": None}
        bad = [{**good, "txid": "ab"}, {**good, "txid": "g" * 64}, {**good, "txid": 5},
               {**good, "vout": True}, {**good, "vout": -1}, {**good, "vout": 1.0},
               {**good, "address": "t1abc"}, {**good, "address": 5},
               {**good, "amount_zat": 0}, {**good, "amount_zat": True},
               {**good, "amount_zat": 2_100_000_000_000_001}, {**good, "amount_zat": 1.5},
               {**good, "memo": 5}, {**good, "memo": "m" * 513}, "x", None]
        for item in bad:
            with self.subTest(item=item):
                self.assertEqual(self.call("POST", "/agent/payments", {"payments": [item]},
                                           self.token)[0], 400)
        for body in ({}, {"payments": "x"}, {"payments": [good] * 201}):
            self.assertEqual(self.call("POST", "/agent/payments", body, self.token)[0], 400)
        self.assertEqual(self.call("POST", "/agent/payments", {"payments": []}, self.token),
                         (200, {"credited": 0}))
        self.assertEqual(self.line_state(self.mid)[2], 0)  # ни одна запись не сохранена

    def test_junk_not_stored_and_valid_after_it_credited(self):
        junk = [{"txid": TXID % (100 + i), "vout": 0, "address": "u1junk%d" % i,
                 "amount_zat": 1, "memo": D1} for i in range(50)]
        good = {"txid": TXID % 1, "vout": 0, "address": "u1line", "amount_zat": 3600, "memo": D1}
        self.assertEqual(self.call("POST", "/agent/payments", {"payments": junk + [good]},
                                   self.token), (200, {"credited": 1}))
        self.assertEqual(self.line_state(self.mid), (3600, NOW + 3600, 1))

    def test_other_machines_address_not_stored(self):
        m2, _ = self.register("uview-secret")
        self.add_deploy(m2, deploy=D2, address="u1other", invoice="i2")
        self.assertEqual(self.pay(self.token, address="u1other", memo=D2),
                         (200, {"credited": 0}))
        self.assertEqual(self.line_state(self.mid)[2], 0)

    def test_at_most_64_foreign_memo_stored_per_address(self):
        items = [{"txid": TXID % i, "vout": 0, "address": "u1line", "amount_zat": 1, "memo": "x"}
                 for i in range(1, 71)]
        self.assertEqual(self.call("POST", "/agent/payments", {"payments": items}, self.token),
                         (200, {"credited": 64}))
        self.assertEqual(self.line_state(self.mid)[2], 64)
        self.assertEqual(self.call("POST", "/agent/payments", {"payments": items}, self.token),
                         (200, {"credited": 0}))
        self.assertEqual(self.line_state(self.mid)[2], 64)

    def test_batch_of_200(self):
        items = [{"txid": TXID % i, "vout": 0, "address": "u1line", "amount_zat": 1, "memo": "x"}
                 for i in range(1, 201)]
        self.assertEqual(self.call("POST", "/agent/payments", {"payments": items}, self.token),
                         (200, {"credited": 64}))
        self.assertEqual(self.line_state(self.mid)[2], 64)  # дальше предела не хранится

    def test_dust_with_foreign_memo_cannot_block_real_payment(self):
        dust = [{"txid": TXID % i, "vout": 0, "address": "u1line", "amount_zat": 1, "memo": "x"}
                for i in range(1, 66)]  # 65 штук: 65-й отбрасывается
        self.assertEqual(self.call("POST", "/agent/payments", {"payments": dust}, self.token),
                         (200, {"credited": 64}))
        before = self.line_state(self.mid)[0]
        real = [{"txid": TXID % 1000, "vout": 0, "address": "u1line", "amount_zat": 7, "memo": D1}]
        self.assertEqual(self.call("POST", "/agent/payments", {"payments": real}, self.token),
                         (200, {"credited": 1}))
        self.assertEqual(self.line_state(self.mid)[0], before + 7)
        extra = [{"txid": TXID % 2000, "vout": 0, "address": "u1line", "amount_zat": 1, "memo": "x"}]
        self.assertEqual(self.call("POST", "/agent/payments", {"payments": extra}, self.token),
                         (200, {"credited": 0}))

    def test_credit_payments_limit_is_1024(self):
        c = self.conn()
        with c:
            for i in range(1, 1025):
                c.execute("INSERT INTO payment(txid, output_index, machine_id, address, amount_zat,"
                          " memo, seen) VALUES (?, 0, ?, 'u1line', 1, ?, 1)", (TXID % i, self.mid, D1))
        c.close()
        item = [{"txid": TXID % 5000, "vout": 0, "address": "u1line", "amount_zat": 1, "memo": D1}]
        self.assertEqual(self.call("POST", "/agent/payments", {"payments": item}, self.token),
                         (200, {"credited": 0}))

    def test_check_payments_makes_no_wallet_call(self):
        service.check_payments(self.db_path, self.wallet, NOW + 5)
        self.assertEqual(self.wallet.calls, [])
        vk, _ = self.register("uview-secret")
        self.wallet.calls.clear()
        service.check_payments(self.db_path, self.wallet, NOW + 5)
        self.assertEqual(self.wallet.calls, [("incoming", vk)])  # только машина с ключом


class TestAllocation(SelfWalletCase):
    def invoice_lines(self):
        c = self.conn()
        try:
            return [tuple(r) for r in c.execute(
                "SELECT invoice_id, address FROM invoice_line ORDER BY invoice_id")]
        finally:
            c.close()

    def test_invoice_takes_pool_address_and_marks_used(self):
        mid, token = self.register()
        self.add_addresses(token, "u1p1", "u1p2")
        self.add_deploy(mid, lines=False)
        service.make_invoices(self.db_path, self.wallet, NOW + 5)
        self.assertEqual(self.invoice_lines(), [("i1", "u1p1")])
        self.assertEqual(self.pool(mid), [("u1p1", 1), ("u1p2", 0)])
        self.assertEqual(self.wallet.calls, [])

    def test_two_invoices_never_share_an_address(self):
        mid, token = self.register()
        self.add_addresses(token, "u1p1", "u1p2")
        self.add_deploy(mid, lines=False)
        self.add_deploy(mid, deploy=D2, lines=False, invoice="i2")
        service.make_invoices(self.db_path, self.wallet, NOW + 5)
        self.assertEqual(sorted(a for _, a in self.invoice_lines()), ["u1p1", "u1p2"])
        self.assertEqual([u for _, u in self.pool(mid)], [1, 1])

    def test_empty_pool_retries_on_later_tick(self):
        mid, token = self.register()
        other, other_token = self.register()
        self.add_addresses(other_token, "u1o1")
        self.add_deploy(mid, lines=False)
        service.make_invoices(self.db_path, self.wallet, NOW + 5)
        self.assertEqual(self.invoice_lines(), [])
        self.add_addresses(token, "u1p1")
        service.make_invoices(self.db_path, self.wallet, NOW + 10)
        self.assertEqual(self.invoice_lines(), [("i1", "u1p1")])
        self.assertEqual(self.pool(other), [("u1o1", 0)])

    def test_empty_pool_does_not_block_other_machines(self):
        s, token = self.register()
        v, _ = self.register("uview-secret")
        self.add_deploy(v, lines=False)
        self.add_deploy(s, lines=False)
        service.make_invoices(self.db_path, self.wallet, NOW + 5)  # первый же шаг
        c = self.conn()
        rows = [tuple(r) for r in c.execute("SELECT machine_id FROM invoice_line")]
        c.close()
        self.assertEqual(rows, [(v,)])
        self.assertEqual(self.pool(s), [])

    def test_extension_skips_empty_pool_machine(self):
        s, token = self.register()
        v, _ = self.register("uview-secret")
        self.add_deploy(v)
        self.add_deploy(s, address="u1sline", invoice="i2")
        self.server.clock = lambda: NOW + 20  # счета не чаще раза в 10 с
        status, res = self.call("POST", "/deploys/%s/invoices" % D1, {"minutes": 30})
        self.assertEqual(status, 201, res)
        self.assertEqual([l["machine_id"] for l in res["invoice"]["lines"]], [v])
        self.add_addresses(token, "u1p1")
        self.server.clock = lambda: NOW + 40
        status, res = self.call("POST", "/deploys/%s/invoices" % D1, {"minutes": 30})
        self.assertEqual(sorted(l["machine_id"] for l in res["invoice"]["lines"]), sorted([s, v]))
        self.assertEqual(self.pool(s), [("u1p1", 1)])

    def test_busy_exit_does_not_burn_pool_addresses(self):
        mid, token = self.register()
        self.add_addresses(token, "u1p1", "u1p2")
        self.add_deploy(mid, state="building", lines=False)
        before = self.pool(mid)
        service.make_invoices(self.db_path, self.wallet, NOW + 5)
        self.assertEqual(self.invoice_lines(), [])
        self.assertEqual(self.pool(mid), before)  # адреса остались свободными

    def test_extension_rate_limit_takes_no_address(self):
        mid, token = self.register()
        self.add_addresses(token, "u1p1")
        self.add_deploy(mid)  # счёт i1 создан в момент NOW
        before = self.pool(mid)
        path = "/deploys/%s/invoices" % D1
        for later in (0, 5, 9):
            self.server.clock = lambda later=later: NOW + later
            self.assertEqual(self.call("POST", path, {"minutes": 30}),
                             (429, {"error": "too many invoices"}))
        self.assertEqual(self.pool(mid), before)
        self.server.clock = lambda: NOW + 10
        self.assertEqual(self.call("POST", path, {"minutes": 30})[0], 201)
        self.server.clock = lambda: NOW + 15  # новый счёт тоже считается
        self.assertEqual(self.call("POST", path, {"minutes": 30})[0], 429)

    def test_job_invoice_from_pool(self):
        mid, token = self.register()
        c = self.conn()
        with c:
            c.execute("UPDATE machine SET gpu = 1, gpu_power = 2 WHERE id = ?", (mid,))
            c.execute("INSERT INTO deploy(id, archive, created) VALUES (?, x'1f8b', ?)", (D1, NOW))
            c.execute("INSERT INTO job(deploy_id, machine_id, state, max_seconds, seconds, power,"
                      " price_zat_hour, output, created) VALUES (?, ?, 'done', 30, 10, 2, 3600,"
                      " 'x', ?)", (D1, mid, NOW))
        c.close()
        service.make_job_invoices(self.db_path, self.wallet, NOW + 5)
        self.assertEqual(self.invoice_lines(), [])  # пул пуст: повтор позже
        self.add_addresses(token, "u1p1")
        service.make_job_invoices(self.db_path, self.wallet, NOW + 10)
        self.assertEqual([a for _, a in self.invoice_lines()], ["u1p1"])
        self.assertEqual(self.pool(mid), [("u1p1", 1)])
        self.assertEqual(self.wallet.calls, [])

    def test_extension_uses_pool_or_fails_like_wallet_down(self):
        mid, token = self.register()
        self.add_deploy(mid)
        self.server.clock = lambda: NOW + 20  # счета не чаще раза в 10 с
        self.assertEqual(self.call("POST", "/deploys/%s/invoices" % D1, {"minutes": 30}),
                         (503, {"error": "wallet unavailable"}))
        self.add_addresses(token, "u1p1")
        status, res = self.call("POST", "/deploys/%s/invoices" % D1, {"minutes": 30})
        self.assertEqual(status, 201, res)
        self.assertEqual([l["address"] for l in res["invoice"]["lines"]], ["u1p1"])
        self.assertEqual(self.pool(mid), [("u1p1", 1)])
        self.assertEqual(self.wallet.calls, [])


if __name__ == "__main__":
    unittest.main()
