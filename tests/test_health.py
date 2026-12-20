import json
import os
import tempfile
import unittest

from zhost import db, service

DEPLOY = "d" * 32
T0 = 1_000_000
PRICE = 7200


class FakeWallet:
    def __init__(self):
        self.n = 0

    def new_address(self, name):
        self.n += 1
        return "u1%s%d" % (name, self.n)


def resolve(host, port, type=0):
    """Подмена getaddrinfo: mN.test -> 10.0.0.N."""
    return [(2, 1, 6, "", ("10.0.0.%s" % host[1:host.index(".")], port))]


class HealthBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "t.db")
        c = db.connect(self.path)
        with c:
            for i, m in enumerate(("m1", "m2", "m3")):
                c.execute("INSERT INTO machine(id, token_hash, price_zat_hour, base_url, cpus, mem_mb,"
                          " wallet_account) VALUES (?, ?, ?, ?, 1, 1, 0)",
                          (m, "%064x" % (i + 1), PRICE, "http://%s.test" % m))
            c.execute("INSERT INTO deploy(id, archive, created) VALUES (?, x'1f8b', ?)", (DEPLOY, T0))
        c.close()
        self.conn = db.connect(self.path)
        self.addCleanup(self.conn.close)

    def replica(self, m, state="running", port=20000, paid_until=0):
        with self.conn:
            self.conn.execute("INSERT INTO replica(deploy_id, machine_id, state, host_port, paid_until)"
                              " VALUES (?, ?, ?, ?, ?)", (DEPLOY, m, state, port, paid_until))

    def invoice(self, iid, created, machines=("m1",), minutes=60):
        with self.conn:
            self.conn.execute("INSERT INTO invoice(id, deploy_id, minutes, created, expires)"
                              " VALUES (?, ?, ?, ?, ?)", (iid, DEPLOY, minutes, created, created + 1800))
            for m in machines:
                self.conn.execute("INSERT INTO invoice_line(invoice_id, machine_id, address, amount_zat)"
                                  " VALUES (?, ?, ?, 1)", (iid, m, "u1%s%s" % (iid, m)))

    def checks(self, m, ts_list, ok=1):
        with self.conn:
            for ts in ts_list:
                self.conn.execute("INSERT INTO checks(deploy_id, machine_id, ts, ok) VALUES (?, ?, ?, ?)",
                                  (DEPLOY, m, ts, ok))

    def call(self, handler, now, method_params=None, body=b""):
        req = service.Request(self.conn, {"id": DEPLOY}, {}, body, None,
                              {"wallet": FakeWallet()}, now)
        code, data = handler(req)
        return code, data

    def rows(self):
        return self.conn.execute("SELECT machine_id, ts, ok FROM checks ORDER BY machine_id").fetchall()


class TestCheckHealth(HealthBase):
    def test_only_running_with_port(self):
        self.replica("m1")
        self.replica("m2", state="stopped")
        self.replica("m3", port=None)
        seen = []
        service.check_health(self.path, T0, fetch=lambda url: seen.append(url) or True, resolve=resolve)
        self.assertEqual(seen, ["http://10.0.0.1:20000/"])
        self.assertEqual([tuple(r) for r in self.rows()], [("m1", T0, 1)])

    def test_ok_true_false(self):
        self.replica("m1")
        self.replica("m2")
        service.check_health(self.path, T0, fetch=lambda url: "10.0.0.1:" in url, resolve=resolve)
        self.assertEqual([tuple(r) for r in self.rows()], [("m1", T0, 1), ("m2", T0, 0)])

    def test_exception_is_failure_others_checked(self):
        self.replica("m1")
        self.replica("m2")

        def fetch(url):
            if "10.0.0.1:" in url:
                raise OSError("boom")
            return True
        service.check_health(self.path, T0, fetch=fetch, resolve=resolve)
        self.assertEqual([tuple(r) for r in self.rows()], [("m1", T0, 0), ("m2", T0, 1)])

    def test_low_port_not_requested(self):
        self.replica("m1", port=80)
        seen = []
        service.check_health(self.path, T0, fetch=lambda url: seen.append(url) or True, resolve=resolve)
        self.assertEqual(seen, [])
        self.assertEqual(self.rows(), [])

    def test_status_available(self):
        self.replica("m1")
        self.replica("m2")
        self.replica("m3", state="stopped")
        self.checks("m3", [T0], ok=1)
        _, data = self.call(service.deploys_status, T0 + 1)
        self.assertEqual([r["available"] for r in data["replicas"]], [None, None, None])
        service.check_health(self.path, T0, fetch=lambda url: "10.0.0.1:" in url, resolve=resolve)
        _, data = self.call(service.deploys_status, T0 + 1)
        self.assertEqual([r["available"] for r in data["replicas"]], [True, False, None])


class TestReport(HealthBase):
    def test_no_invoice_is_empty(self):
        code, data = self.call(service.deploys_report, T0 + 5)
        self.assertEqual((code, data), (200, {"from": T0 + 5, "to": T0 + 5, "machines": []}))

    def test_unknown_deploy(self):
        req = service.Request(self.conn, {"id": "e" * 32}, {}, b"", None, {}, T0)
        with self.assertRaises(service.HttpError) as cm:
            service.deploys_report(req)
        self.assertEqual(cm.exception.code, 404)

    def test_six_checks_and_period_start(self):
        self.replica("m1")
        self.invoice("i1", T0 + 100)
        self.checks("m1", [T0 + 10, T0 + 99])  # до начала периода
        self.checks("m1", [T0 + 100 + 10 * i for i in range(6)])
        self.checks("m1", [T0 + 200], ok=0)
        _, data = self.call(service.deploys_report, T0 + 300)
        self.assertEqual(data, {"from": T0 + 100, "to": T0 + 300, "machines": [
            {"machine_id": "m1", "available_seconds": 60, "share_zat": 60 * PRICE // 3600}]})
        json.dumps(data)

    def test_newest_invoice_with_lines_defines_period(self):
        self.replica("m1")
        self.invoice("i1", T0 + 100)
        self.invoice("i2", T0 + 500)
        self.checks("m1", [T0 + 200, T0 + 600])
        _, data = self.call(service.deploys_report, T0 + 700)
        self.assertEqual(data["from"], T0 + 500)
        self.assertEqual(data["machines"][0]["available_seconds"], 10)


class TestRenewal(HealthBase):
    def extend(self, now):
        return self.call(service.invoices_extend, now, body=b'{"minutes": 60}')

    def ids(self, data):
        return [l["machine_id"] for l in data["invoice"]["lines"]]

    def test_zero_availability_excluded_unpaid_kept(self):
        for m in ("m1", "m2", "m3"):
            self.replica(m, state="running")
        # m1: только неуспешные проверки; m2: успешные; m3: нет оплаты и нет проверок
        self.invoice("i1", T0 + 100, machines=("m1", "m2", "m3"))
        self.checks("m1", [T0 + 110, T0 + 120], ok=0)
        self.checks("m2", [T0 + 110])
        code, data = self.extend(T0 + 1000)
        self.assertEqual(code, 201)
        self.assertEqual(self.ids(data), ["m2", "m3"])

    def test_paid_without_checks_excluded(self):
        self.replica("m1", paid_until=T0 + 5000)
        self.replica("m2", paid_until=T0 + 50)  # оплата кончилась до счёта
        self.invoice("i1", T0 + 100, machines=("m1", "m2"))
        _, data = self.extend(T0 + 1000)
        self.assertEqual(self.ids(data), ["m2"])

    def test_nothing_left_is_400(self):
        self.replica("m1")
        self.invoice("i1", T0 + 100)
        self.checks("m1", [T0 + 110], ok=0)
        with self.assertRaises(service.HttpError) as cm:
            self.extend(T0 + 1000)
        self.assertEqual(cm.exception.code, 400)

    def test_unpaid_previous_invoice_does_not_block(self):
        self.replica("m1", state="ready", port=None)
        self.invoice("i1", T0 + 100)
        code, data = self.extend(T0 + 1000)
        self.assertEqual((code, self.ids(data)), (201, ["m1"]))


if __name__ == "__main__":
    unittest.main()
