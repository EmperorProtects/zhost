import os
import tempfile
import unittest

from zhost import db, service
from zhost.wallet import WalletError

DEPLOY = "d" * 32
NOW = 1_000_000
PRICE = 3600  # затоши в час: 1 затоша в секунду, счёт на 60 минут = 3600


class FakeWallet:
    def __init__(self):
        self.payments = {}   # machine_id -> список записей incoming
        self.broken = set()  # машины, у которых кошелёк отвечает ошибкой
        self.count = 0

    def new_address(self, name):
        self.count += 1
        return "u1%s%d" % (name, self.count)

    def incoming(self, name):
        if name in self.broken:
            raise WalletError("secret text")
        return list(self.payments.get(name, []))

    def pay(self, name, address, amount, memo=DEPLOY, txid=None, index=0, conf=1):
        txid = txid or "%064x" % (len(self.payments.get(name, [])) + 1)
        self.payments.setdefault(name, []).append(
            {"txid": txid, "output_index": index, "address": address, "amount_zat": amount,
             "memo": memo, "confirmations": conf})


class PaymentsBase(unittest.TestCase):
    machines = ("m1",)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "t.db")
        self.wallet = FakeWallet()
        c = self.conn()
        with c:
            for i, m in enumerate(self.machines):
                c.execute("INSERT INTO machine(id, token_hash, price_zat_hour, base_url, cpus, mem_mb,"
                          " wallet_account) VALUES (?, ?, ?, 'http://h', 1, 1, 0)",
                          (m, "%064x" % (i + 1), PRICE))
            c.execute("INSERT INTO deploy(id, archive, created) VALUES (?, x'1f8b', ?)", (DEPLOY, NOW))
        c.close()

    def conn(self):
        return db.connect(self.path)

    def add_replicas(self, state="ready", minutes=60):
        c = self.conn()
        with c:
            for m in self.machines:
                c.execute("INSERT INTO replica(deploy_id, machine_id, state) VALUES (?, ?, ?)",
                          (DEPLOY, m, state))
            c.execute("INSERT INTO invoice(id, deploy_id, minutes, created, expires)"
                      " VALUES ('i1', ?, ?, ?, ?)", (DEPLOY, minutes, NOW, NOW + 1800))
        c.close()

    def add_lines(self, amount=3600):
        c = self.conn()
        with c:
            for m in self.machines:
                c.execute("INSERT INTO invoice_line(invoice_id, machine_id, address, amount_zat)"
                          " VALUES ('i1', ?, ?, ?)", (m, "u1addr" + m, amount))
        c.close()

    def state(self, m="m1"):
        c = self.conn()
        try:
            line = c.execute("SELECT received_zat FROM invoice_line WHERE machine_id = ?", (m,)).fetchone()
            rep = c.execute("SELECT paid_until FROM replica WHERE machine_id = ?", (m,)).fetchone()
            n = c.execute("SELECT count(*) FROM payment").fetchone()[0]
            return line["received_zat"], rep["paid_until"], n
        finally:
            c.close()

    def check(self, now=NOW + 10):
        service.check_payments(self.path, self.wallet, now)


class TestCheckPayments(PaymentsBase):
    def setUp(self):
        super().setUp()
        self.add_replicas()
        self.add_lines()

    def test_exact_payment_sets_term(self):
        self.wallet.pay("m1", "u1addrm1", 3600)
        self.check()
        self.assertEqual(self.state(), (3600, NOW + 10 + 3600, 1))

    def test_underpayment_keeps_term_zero(self):
        self.wallet.pay("m1", "u1addrm1", 1000)
        self.check()
        self.assertEqual(self.state(), (1000, 0, 1))

    def test_topping_up_underpaid_line(self):
        self.wallet.pay("m1", "u1addrm1", 1000)
        self.check()
        self.wallet.pay("m1", "u1addrm1", 2600)
        self.check()
        self.assertEqual(self.state(), (3600, NOW + 10 + 3600, 2))

    def test_overpayment_extends_proportionally(self):
        self.wallet.pay("m1", "u1addrm1", 7200)
        self.check()
        self.assertEqual(self.state(), (7200, NOW + 10 + 7200, 1))

    def test_payment_after_paid_extends_by_new_amount(self):
        self.wallet.pay("m1", "u1addrm1", 3600)
        self.check()
        self.wallet.pay("m1", "u1addrm1", 1800)
        self.check(NOW + 20)
        self.assertEqual(self.state(), (5400, NOW + 10 + 3600 + 1800, 2))

    def test_repeated_payment_counted_once(self):
        self.wallet.pay("m1", "u1addrm1", 3600)
        self.check()
        before = self.state()
        self.check(NOW + 500)
        self.assertEqual(self.state(), before)

    def test_foreign_memo_saved_but_not_credited(self):
        self.wallet.pay("m1", "u1addrm1", 3600, memo="e" * 32)
        self.wallet.pay("m1", "u1addrm1", 3600, memo=None)
        self.wallet.pay("m1", "u1addrm1", 3600, memo=DEPLOY.upper())
        self.check()
        self.assertEqual(self.state(), (0, 0, 3))

    def test_unknown_address_saved_but_not_credited(self):
        self.wallet.pay("m1", "u1other", 3600)
        self.check()
        self.assertEqual(self.state(), (0, 0, 1))

    def test_negative_confirmations_and_zero_amount_skipped(self):
        self.wallet.pay("m1", "u1addrm1", 3600, conf=-1)
        self.wallet.pay("m1", "u1addrm1", 0)
        self.check()
        self.assertEqual(self.state(), (0, 0, 0))
        self.wallet.payments["m1"][0]["confirmations"] = 1  # конфликт снят: теперь засчитывается
        self.check()
        self.assertEqual(self.state(), (3600, NOW + 10 + 3600, 1))

    def test_expired_invoice_still_credited(self):
        self.wallet.pay("m1", "u1addrm1", 3600)
        self.check(NOW + 100000)
        self.assertEqual(self.state()[0], 3600)

    def test_same_txid_other_output_counted_separately(self):
        self.wallet.pay("m1", "u1addrm1", 1800, txid="a" * 64, index=0)
        self.wallet.pay("m1", "u1addrm1", 1800, txid="a" * 64, index=1)
        self.check()
        self.assertEqual(self.state(), (3600, NOW + 10 + 3600, 2))


class TestTwoMachines(PaymentsBase):
    machines = ("m1", "m2")

    def test_wallet_failure_of_one_machine_does_not_block_other(self):
        self.add_replicas()
        self.add_lines()
        self.wallet.broken.add("m1")
        self.wallet.pay("m2", "u1addrm2", 3600)
        self.check()
        self.assertEqual(self.state("m2"), (3600, NOW + 10 + 3600, 1))
        self.assertEqual(self.state("m1")[:2], (0, 0))

    def test_payment_to_other_machines_address_not_credited(self):
        self.add_replicas()
        self.add_lines()
        self.wallet.pay("m1", "u1addrm2", 3600)  # адрес m2 в кошельке m1: так не бывает
        self.check()
        self.assertEqual(self.state("m2")[0], 0)


class TestMakeInvoices(PaymentsBase):
    machines = ("m1", "m2")

    def make(self):
        service.make_invoices(self.path, self.wallet, NOW + 50)

    def lines(self):
        c = self.conn()
        try:
            return [dict(r) for r in c.execute(
                "SELECT l.machine_id, l.amount_zat, l.address FROM invoice_line l ORDER BY 1")]
        finally:
            c.close()

    def set_state(self, m, state):
        c = self.conn()
        with c:
            c.execute("UPDATE replica SET state = ? WHERE machine_id = ?", (state, m))
        c.close()

    def test_waits_until_all_replicas_built(self):
        self.add_replicas(state="assigned", minutes=30)
        self.make()
        self.assertEqual(self.lines(), [])
        self.set_state("m1", "ready")
        self.set_state("m2", "building")
        self.make()
        self.assertEqual(self.lines(), [])
        self.set_state("m2", "failed")
        self.make()
        lines = self.lines()
        self.assertEqual([(x["machine_id"], x["amount_zat"]) for x in lines], [("m1", 1800)])

    def test_amounts_and_single_invoice_on_repeat(self):
        self.add_replicas(state="ready", minutes=90)
        self.make()
        first = self.lines()
        self.assertEqual([x["amount_zat"] for x in first], [5400, 5400])
        self.assertEqual(len({x["address"] for x in first}), 2)
        self.make()
        self.assertEqual(self.lines(), first)
        c = self.conn()
        inv = c.execute("SELECT count(*) AS n, min(created) AS c, min(expires) AS e FROM invoice").fetchone()
        c.close()
        self.assertEqual((inv["n"], inv["c"], inv["e"]), (1, NOW + 50, NOW + 50 + 1800))

    def test_wallet_failure_creates_nothing(self):
        self.add_replicas(state="ready")

        class Broken(FakeWallet):
            def new_address(self, name):
                raise WalletError("x")

        service.make_invoices(self.path, Broken(), NOW + 50)
        self.assertEqual(self.lines(), [])
        self.make()  # кошелёк ожил: счёт появился
        self.assertEqual(len(self.lines()), 2)


    def test_failing_invoice_does_not_block_next(self):
        c = self.conn()
        with c:
            c.execute("UPDATE machine SET price_zat_hour = 2100000000000000 WHERE id = 'm2'")
            c.execute("INSERT INTO deploy(id, archive, created) VALUES (?, x'1f8b', ?)", ("e" * 32, NOW))
            c.execute("INSERT INTO replica(deploy_id, machine_id, state) VALUES (?, 'm2', 'ready')", (DEPLOY,))
            c.execute("INSERT INTO replica(deploy_id, machine_id, state) VALUES (?, 'm1', 'ready')", ("e" * 32,))
            c.execute("INSERT INTO invoice(id, deploy_id, minutes, created, expires)"
                      " VALUES ('bad', ?, 120, ?, ?)", (DEPLOY, NOW, NOW + 1800))
            c.execute("INSERT INTO invoice(id, deploy_id, minutes, created, expires)"
                      " VALUES ('good', ?, 60, ?, ?)", ("e" * 32, NOW + 1, NOW + 1801))
        c.close()
        self.make()
        c = self.conn()
        ids = [r[0] for r in c.execute("SELECT invoice_id FROM invoice_line")]
        c.close()
        self.assertEqual(ids, ["good"])

    def test_stuck_replica_times_out_and_invoice_goes_to_ready_machine(self):
        self.add_replicas(state="assigned")
        self.set_state("m1", "ready")
        self.set_state("m2", "building")
        service.make_invoices(self.path, self.wallet, NOW + service.BUILD_DEADLINE)  # ещё не старше
        self.assertEqual(self.lines(), [])
        service.make_invoices(self.path, self.wallet, NOW + service.BUILD_DEADLINE + 1)
        self.assertEqual([x["machine_id"] for x in self.lines()], ["m1"])
        c = self.conn()
        row = c.execute("SELECT state, error FROM replica WHERE machine_id = 'm2'").fetchone()
        c.close()
        self.assertEqual((row["state"], row["error"]), ("failed", "build timeout"))

    def test_young_stuck_replica_still_blocks_invoice(self):
        self.add_replicas(state="assigned")
        self.set_state("m1", "ready")
        self.make()
        self.assertEqual(self.lines(), [])
        c = self.conn()
        state = c.execute("SELECT state FROM replica WHERE machine_id = 'm2'").fetchone()[0]
        c.close()
        self.assertEqual(state, "assigned")

    def test_address_failure_of_one_machine_retries_then_skips_it(self):
        self.add_replicas(state="ready")

        class OneBroken(FakeWallet):
            def new_address(self, name):
                if name == "m2":
                    raise WalletError("x")
                return super().new_address(name)

        service.make_invoices(self.path, OneBroken(), NOW + 50)
        self.assertEqual(self.lines(), [])
        service.make_invoices(self.path, OneBroken(), NOW + service.BUILD_DEADLINE + 1)
        self.assertEqual([x["machine_id"] for x in self.lines()], ["m1"])


if __name__ == "__main__":
    unittest.main()
