import os
import sqlite3
import tempfile
import unittest

from zhost import db

TOKEN = "a" * 64
DID = "0123456789abcdef" * 2


class DbTest(unittest.TestCase):
    def setUp(self):
        self.c = db.connect(":memory:")
        self.addCleanup(self.c.close)

    def machine(self, mid="m1", token=TOKEN, price=100):
        self.c.execute(
            "INSERT INTO machine(id, token_hash, price_zat_hour, base_url, cpus, mem_mb,"
            " gpu, wallet_account, last_seen) VALUES (?, ?, ?, 'http://x', 2, 1024, 0, 1, 0)",
            (mid, token, price))

    def deploy(self, did=DID, archive=b"x", port=None):
        if port is None:
            self.c.execute("INSERT INTO deploy(id, archive, created) VALUES (?, ?, 1)",
                           (did, archive))
        else:
            self.c.execute("INSERT INTO deploy(id, archive, port, created) VALUES (?, ?, ?, 1)",
                           (did, archive, port))

    def invoice(self, iid="i1", minutes=60, created=1000, expires=2800):
        self.c.execute("INSERT INTO invoice VALUES (?, ?, ?, ?, ?)",
                       (iid, DID, minutes, created, expires))

    def line(self, addr="zs1a", amount=5, received=0, iid="i1", mid="m1"):
        self.c.execute("INSERT INTO invoice_line VALUES (?, ?, ?, ?, ?)",
                       (iid, mid, addr, amount, received))

    def bad(self, fn, *a, **kw):
        with self.assertRaises(sqlite3.IntegrityError):
            fn(*a, **kw)

    def test_tables_created(self):
        names = {r["name"] for r in self.c.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertEqual(names, {"machine", "deploy", "replica", "invoice",
                                 "invoice_line", "payment", "checks", "job", "pay_address",
                                 "machine_zns"})

    def test_no_ip_or_viewing_key_columns(self):
        for t in ("machine", "deploy", "replica", "invoice", "invoice_line",
                  "payment", "checks"):
            cols = {r["name"] for r in self.c.execute(f"PRAGMA table_info({t})")}
            self.assertFalse({c for c in cols if "ip" == c or "key" in c or "ufvk" in c})

    def test_connect_twice_same_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "t.db")
            c1 = db.connect(p)
            c1.close()
            c2 = db.connect(p)
            c2.close()

    def test_foreign_keys_on(self):
        self.assertEqual(self.c.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.bad(self.c.execute, "INSERT INTO replica(deploy_id, machine_id) VALUES (?, 'zz')",
                 (DID,))

    def test_token_hash(self):
        self.machine()
        self.bad(self.machine, "m2", TOKEN)  # уникальность
        self.bad(self.machine, "m3", "a" * 63)
        self.bad(self.machine, "m4", "g" * 64)
        self.bad(self.machine, "m5", "A" * 64)
        self.bad(self.machine, "m6", None)

    def test_price(self):
        self.bad(self.machine, "m1", TOKEN, 0)
        self.bad(self.machine, "m1", TOKEN, -5)
        self.bad(self.machine, "m1", TOKEN, 1.5)

    def test_deploy_id(self):
        self.deploy()
        for bad in ("a" * 31, "a" * 33, "A" * 32, "g" * 32):
            self.bad(self.deploy, bad)

    def test_deploy_port_and_archive(self):
        self.deploy()
        self.assertEqual(self.c.execute("SELECT port FROM deploy").fetchone()[0], 8080)
        self.bad(self.deploy, "b" * 32, b"x", 0)
        self.bad(self.deploy, "b" * 32, b"x", 65536)
        self.deploy("c" * 32, b"x" * (20 * 1024 * 1024))
        self.bad(self.deploy, "d" * 32, b"x" * (20 * 1024 * 1024 + 1))
        self.bad(self.deploy, "e" * 32, "text")

    def test_replica(self):
        self.machine()
        self.deploy()
        self.c.execute("INSERT INTO replica(deploy_id, machine_id) VALUES (?, 'm1')", (DID,))
        row = self.c.execute("SELECT state, paid_until FROM replica").fetchone()
        self.assertEqual((row["state"], row["paid_until"]), ("assigned", 0))
        self.bad(self.c.execute, "INSERT INTO replica(deploy_id, machine_id) VALUES (?, 'm1')",
                 (DID,))
        self.bad(self.c.execute, "UPDATE replica SET state = 'bogus'")
        self.bad(self.c.execute, "UPDATE replica SET paid_until = -1")

    def test_invoice(self):
        self.deploy()
        self.invoice()
        self.bad(self.invoice, "i2", 0, 1000, 2800)
        self.bad(self.invoice, "i3", 60, 1000, 2801)

    def test_invoice_line(self):
        self.machine()
        self.machine("m2", "b" * 64)
        self.deploy()
        self.invoice()
        self.line()
        self.assertEqual(self.c.execute("SELECT received_zat FROM invoice_line"
                                        ).fetchone()[0], 0)
        self.bad(self.line, "zs1b")  # тот же ключ
        self.bad(self.line, "zs1a", 5, 0, "i1", "m2")  # адрес не уникален
        self.bad(self.line, None, 5, 0, "i1", "m2")
        self.bad(self.line, "zs1c", 0, 0, "i1", "m2")
        self.bad(self.line, "zs1c", 5, -1, "i1", "m2")
        self.bad(self.line, "zs1c", 5.5, 0, "i1", "m2")

    def test_payment(self):
        ins = ("INSERT INTO payment(txid, output_index, machine_id, address, amount_zat,"
               " memo, seen) VALUES (?, ?, ?, 'zs1a', ?, 'm', 1)")
        self.c.execute(ins, ("tx", 0, None, 0))  # без привязки, нулевая сумма
        self.c.execute(ins, ("tx", 1, None, 5))
        self.bad(self.c.execute, ins, ("tx", 0, None, 7))
        self.bad(self.c.execute, ins, ("tx2", 0, None, -1))
        self.bad(self.c.execute, ins, ("tx2", 0, None, 1.5))
        self.bad(self.c.execute, ins, ("tx2", 0, "nomachine", 1))

    def test_checks_ok(self):
        self.machine()
        self.deploy()
        ins = "INSERT INTO checks(deploy_id, machine_id, ts, ok) VALUES (?, 'm1', 1, ?)"
        self.c.execute(ins, (DID, 0))
        self.c.execute(ins, (DID, 1))
        self.bad(self.c.execute, ins, (DID, 2))
        self.bad(self.c.execute, ins, (DID, 0.5))

    # ---- дополнительные тесты T003 ----

    def cols(self, table):
        return [r["name"] for r in self.c.execute(f"PRAGMA table_info({table})")]

    def pk(self, table):
        rows = [r for r in self.c.execute(f"PRAGMA table_info({table})") if r["pk"]]
        return [r["name"] for r in sorted(rows, key=lambda r: r["pk"])]

    def full(self):
        """Машина m1, деплой DID, счёт i1 — база для проверок внешних ключей."""
        self.machine()
        self.deploy()
        self.invoice()

    def test_exact_columns_match_data_model(self):
        expected = {
            "machine": ["id", "token_hash", "price_zat_hour", "base_url", "cpus", "mem_mb",
                        "gpu", "gpu_power", "wallet_account", "self_wallet", "last_seen"],
            "deploy": ["id", "archive", "port", "created", "public_id", "zns"],
            "replica": ["deploy_id", "machine_id", "state", "host_port", "error",
                        "paid_until"],
            "invoice": ["id", "deploy_id", "minutes", "created", "expires"],
            "invoice_line": ["invoice_id", "machine_id", "address", "amount_zat",
                             "received_zat"],
            "payment": ["txid", "output_index", "machine_id", "address", "amount_zat",
                        "memo", "seen"],
            "checks": ["deploy_id", "machine_id", "ts", "ok"],
            "pay_address": ["address", "machine_id", "used", "created"],
            "job": ["deploy_id", "machine_id", "state", "max_seconds", "seconds", "power",
                    "price_zat_hour", "output", "created"],
        }
        for t, want in expected.items():
            self.assertEqual(sorted(self.cols(t)), sorted(want), t)

    def test_primary_keys(self):
        self.assertEqual(self.pk("replica"), ["deploy_id", "machine_id"])
        self.assertEqual(self.pk("invoice_line"), ["invoice_id", "machine_id"])
        self.assertEqual(self.pk("payment"), ["txid", "output_index"])
        self.assertEqual(self.pk("machine"), ["id"])
        self.assertEqual(self.pk("deploy"), ["id"])
        self.assertEqual(self.pk("invoice"), ["id"])

    def test_composite_keys_allow_other_half(self):
        # ключ составной: одинаковая половина допустима, дубль пары — нет
        self.machine()
        self.machine("m2", "b" * 64)
        self.deploy()
        self.deploy("b" * 32)
        ins = "INSERT INTO replica(deploy_id, machine_id) VALUES (?, ?)"
        self.c.execute(ins, (DID, "m1"))
        self.c.execute(ins, (DID, "m2"))
        self.c.execute(ins, ("b" * 32, "m1"))
        self.bad(self.c.execute, ins, ("b" * 32, "m1"))

    def test_foreign_keys_all_tables(self):
        self.full()
        ghost = "f" * 32
        # replica: нет деплоя
        self.bad(self.c.execute,
                 "INSERT INTO replica(deploy_id, machine_id) VALUES (?, 'm1')", (ghost,))
        # invoice: нет деплоя
        self.bad(self.c.execute, "INSERT INTO invoice VALUES ('i9', ?, 60, 1000, 2800)",
                 (ghost,))
        # invoice_line: нет счёта / нет машины
        self.bad(self.line, "zs1x", 5, 0, "nope", "m1")
        self.bad(self.line, "zs1y", 5, 0, "i1", "nope")
        # checks: нет деплоя / нет машины
        ins = "INSERT INTO checks(deploy_id, machine_id, ts, ok) VALUES (?, ?, 1, 1)"
        self.bad(self.c.execute, ins, (ghost, "m1"))
        self.bad(self.c.execute, ins, (DID, "nope"))
        # payment с существующей машиной допустим
        self.c.execute("INSERT INTO payment VALUES ('t', 0, 'm1', 'zs1a', 1, 'm', 1)")

    def test_foreign_key_blocks_parent_delete(self):
        self.full()
        self.c.execute("INSERT INTO replica(deploy_id, machine_id) VALUES (?, 'm1')", (DID,))
        self.bad(self.c.execute, "DELETE FROM machine WHERE id = 'm1'")
        self.bad(self.c.execute, "DELETE FROM deploy WHERE id = ?", (DID,))
        self.line()
        self.bad(self.c.execute, "DELETE FROM invoice WHERE id = 'i1'")

    def test_token_hash_boundaries(self):
        self.bad(self.machine, "m1", "a" * 65)
        self.bad(self.machine, "m2", "")
        self.bad(self.machine, "m3", "a" * 63 + "F")
        self.bad(self.machine, "m4", "a" * 63 + "\n")
        self.bad(self.machine, "m5", "a" * 62 + " a")
        self.bad(self.machine, "m6", b"a" * 64)  # blob, не текст
        self.machine("ok1", "0123456789abcdef" * 4)
        self.machine("ok2", "f" * 64)

    def test_money_and_numbers_reject_non_numeric_text(self):
        self.bad(self.machine, "m1", TOKEN, "abc")
        self.bad(self.machine, "m1", TOKEN, "1.5")
        self.bad(self.machine, "m1", TOKEN, None)
        self.bad(self.machine, "m1", TOKEN, b"1")
        self.machine("m2", "b" * 64, 1)  # минимальная допустимая цена
        self.assertEqual(self.c.execute(
            "SELECT typeof(price_zat_hour) FROM machine").fetchone()[0], "integer")

    def test_machine_required_fields_not_null(self):
        base = ["m1", TOKEN, 100, "http://x", 2, 1024, 0, 1, 0]
        names = ["id", "token_hash", "price_zat_hour", "base_url", "cpus", "mem_mb",
                 "gpu", "wallet_account", "last_seen"]
        sql = "INSERT INTO machine(%s) VALUES (%s)" % (",".join(names), ",".join("?" * 9))
        for i, n in enumerate(names):
            if n in ("gpu", "last_seen", "id"):
                continue  # DEFAULT-поля проверяются ниже; id — в test_text_primary_keys_not_null
            vals = list(base)
            vals[i] = None
            self.bad(self.c.execute, sql, vals)
        for n in ("gpu", "last_seen"):
            vals = list(base)
            vals[names.index(n)] = None
            self.bad(self.c.execute, sql, vals)

    def test_text_primary_keys_not_null(self):
        # в SQLite PRIMARY KEY у не-INTEGER столбца допускает NULL, если нет NOT NULL
        self.bad(self.machine, None, TOKEN)
        self.deploy()
        self.bad(self.invoice, None, 60, 1000, 2800)

    def test_machine_defaults(self):
        self.c.execute("INSERT INTO machine(id, token_hash, price_zat_hour, base_url, cpus,"
                       " mem_mb, wallet_account) VALUES ('m1', ?, 1, 'http://h', 1, 1, 1)", (TOKEN,))
        row = self.c.execute("SELECT gpu, last_seen FROM machine").fetchone()
        self.assertEqual((row["gpu"], row["last_seen"]), (0, 0))

    def test_deploy_id_other_bad_values(self):
        for bad in ("", "a" * 32 + "\n", "a" * 31 + "-", "Z" * 32, "A" + "a" * 31, None,
                    b"a" * 32):
            self.bad(self.deploy, bad)
        self.deploy("0" * 32)
        self.deploy("f" * 32)

    def test_deploy_port_boundaries(self):
        for i, p in enumerate((1, 65535, 8080)):
            self.deploy("%032x" % (i + 1), b"x", p)
        for i, p in enumerate((-1, 65536, 100000, 1.5, "abc")):
            self.bad(self.deploy, "%032x" % (100 + i), b"x", p)
        # явный NULL порта — не то же самое, что «не указан»
        self.bad(self.c.execute,
                 "INSERT INTO deploy(id, archive, port, created) VALUES (?, x'00', NULL, 1)",
                 ("e" * 32,))

    def test_deploy_archive_limit_zeroblob(self):
        limit = 20 * 1024 * 1024
        ins = "INSERT INTO deploy(id, archive, created) VALUES (?, zeroblob(?), 1)"
        self.c.execute(ins, ("a" * 32, 0))  # пустой архив допустим на уровне схемы
        self.c.execute(ins, ("b" * 32, limit - 1))
        self.c.execute(ins, ("c" * 32, limit))
        self.bad(self.c.execute, ins, ("d" * 32, limit + 1))
        self.bad(self.c.execute, ins, ("e" * 32, limit + 1024))
        sizes = {r[0]: r[1] for r in self.c.execute("SELECT id, length(archive) FROM deploy")}
        self.assertEqual(sizes["c" * 32], limit)
        self.assertNotIn("d" * 32, sizes)

    def test_deploy_archive_null_and_int(self):
        self.bad(self.deploy, "a" * 32, None)
        self.bad(self.deploy, "b" * 32, 12345)
        self.bad(self.deploy, "c" * 32, 1.5)

    def test_replica_states_and_defaults(self):
        self.machine()
        self.deploy()
        self.c.execute("INSERT INTO replica(deploy_id, machine_id) VALUES (?, 'm1')", (DID,))
        for s in ("assigned", "building", "ready", "failed", "running", "stopped"):
            self.c.execute("UPDATE replica SET state = ?", (s,))
        for s in ("", "READY", "Ready", "ready ", "done", None, 1):
            self.bad(self.c.execute, "UPDATE replica SET state = ?", (s,))
        row = self.c.execute("SELECT * FROM replica").fetchone()
        self.assertEqual(row["state"], "stopped")  # неудачные UPDATE не изменили строку
        self.assertIsNone(row["host_port"])
        self.assertIsNone(row["error"])

    def test_replica_paid_until_boundaries(self):
        self.machine()
        self.deploy()
        self.c.execute("INSERT INTO replica(deploy_id, machine_id) VALUES (?, 'm1')", (DID,))
        self.c.execute("UPDATE replica SET paid_until = 0")
        self.c.execute("UPDATE replica SET paid_until = 1700000000")
        for v in (-1, 1.5, "abc", None):
            self.bad(self.c.execute, "UPDATE replica SET paid_until = ?", (v,))
        self.assertEqual(self.c.execute("SELECT paid_until FROM replica").fetchone()[0],
                         1700000000)

    def test_replica_host_port_type(self):
        self.machine()
        self.deploy()
        self.c.execute("INSERT INTO replica(deploy_id, machine_id) VALUES (?, 'm1')", (DID,))
        self.c.execute("UPDATE replica SET host_port = 20001")
        self.bad(self.c.execute, "UPDATE replica SET host_port = 'abc'")

    def test_invoice_boundaries(self):
        self.deploy()
        self.invoice("i1", 1, 1000, 2800)  # минимум minutes
        self.bad(self.invoice, "i2", -1, 1000, 2800)
        self.bad(self.invoice, "i3", 1.5, 1000, 2800)
        self.bad(self.invoice, "i4", "abc", 1000, 2800)
        self.bad(self.invoice, "i5", None, 1000, 2800)
        self.bad(self.invoice, "i6", 60, 1000, 2799)
        self.bad(self.invoice, "i7", 60, 1000, 1000)
        self.bad(self.invoice, "i8", 60, 1000, None)
        self.bad(self.invoice, "i9", 60, None, 2800)
        self.bad(self.invoice, "i1", 60, 1000, 2800)  # дубль id
        self.invoice("ia", 60, 0, 1800)  # created = 0

    def test_invoice_line_amounts(self):
        self.machine()
        self.deploy()
        self.invoice()
        self.line("zs1a", 1, 0)
        self.c.execute("UPDATE invoice_line SET received_zat = 999999999999")  # переплата
        for v in (-1, 0.5, "abc", None):
            self.bad(self.c.execute, "UPDATE invoice_line SET received_zat = ?", (v,))
        for v in (0, -1, 0.5, "abc", None):
            self.bad(self.c.execute, "UPDATE invoice_line SET amount_zat = ?", (v,))
        # крупная сумма в затоши, больше 2^31, хранится без потерь
        big = 21_000_000 * 10 ** 8
        self.c.execute("UPDATE invoice_line SET amount_zat = ?", (big,))
        self.assertEqual(self.c.execute("SELECT amount_zat FROM invoice_line").fetchone()[0],
                         big)

    def test_invoice_line_address_unique_within_invoice(self):
        # ZNS: адрес подтверждённого имени машины повторяется в её счетах; внутри одного
        # счёта адрес по-прежнему уникален. Новые адреса остальных машин выдаёт кошелёк.
        self.machine()
        self.machine("m2", "b" * 64)
        self.deploy()
        self.invoice("i1")
        self.invoice("i2", 60, 5000, 6800)
        self.line("zs1a", 5, 0, "i1", "m1")
        self.line("zs1a", 5, 0, "i2", "m1")  # тот же адрес в другом счёте (адрес ZNS-имени)
        self.bad(self.line, "zs1a", 5, 0, "i1", "m2")  # две строки одного счёта с одним адресом
        self.line("zs1b", 5, 0, "i2", "m2")
        self.assertEqual(self.c.execute("SELECT count(*) FROM invoice_line").fetchone()[0], 3)

    def test_payment_duplicate_key_keeps_original(self):
        ins = ("INSERT INTO payment(txid, output_index, machine_id, address, amount_zat,"
               " memo, seen) VALUES (?, ?, NULL, 'zs1a', ?, 'm', 1)")
        self.c.execute(ins, ("tx", 0, 100))
        self.bad(self.c.execute, ins, ("tx", 0, 100))
        self.bad(self.c.execute, ins, ("tx", 0, 999))
        self.assertEqual(self.c.execute("SELECT amount_zat FROM payment").fetchone()[0], 100)
        self.assertEqual(self.c.execute("SELECT count(*) FROM payment").fetchone()[0], 1)
        self.c.execute(ins, ("tx", 1, 100))  # тот же txid, другой выход

    def test_payment_not_null_and_types(self):
        ins = ("INSERT INTO payment(txid, output_index, machine_id, address, amount_zat,"
               " memo, seen) VALUES (?, ?, NULL, ?, ?, ?, ?)")
        self.c.execute(ins, ("t", 0, "zs1a", 1, None, 1))  # memo может быть NULL
        self.bad(self.c.execute, ins, (None, 1, "zs1a", 1, "m", 1))
        self.bad(self.c.execute, ins, ("t", None, "zs1a", 1, "m", 1))
        self.bad(self.c.execute, ins, ("t", 2, None, 1, "m", 1))
        self.bad(self.c.execute, ins, ("t", 3, "zs1a", None, "m", 1))
        self.bad(self.c.execute, ins, ("t", 4, "zs1a", 1, "m", None))
        self.bad(self.c.execute, ins, ("t", 5, "zs1a", "abc", "m", 1))
        self.bad(self.c.execute, ins, ("t", 6, "zs1a", 1, "m", "abc"))
        self.bad(self.c.execute, ins, ("t", "abc", "zs1a", 1, "m", 1))
        self.bad(self.c.execute, ins, ("t", 1.5, "zs1a", 1, "m", 1))

    def test_checks_ok_other_values(self):
        self.machine()
        self.deploy()
        ins = "INSERT INTO checks(deploy_id, machine_id, ts, ok) VALUES (?, 'm1', ?, ?)"
        for v in (-1, 2, None, "abc", 0.5):
            self.bad(self.c.execute, ins, (DID, 1, v))
        self.bad(self.c.execute, ins, (DID, None, 1))
        self.bad(self.c.execute, ins, (DID, 1.5, 1))

    def test_no_ip_or_key_columns_by_name(self):
        banned = ("ip", "ip_addr", "ip_address", "client_ip", "remote_addr", "ufvk", "uvk",
                  "viewing_key", "view_key", "seed", "mnemonic", "token", "spending_key")
        for t in ("machine", "deploy", "replica", "invoice", "invoice_line", "payment",
                  "checks"):
            names = [c.lower() for c in self.cols(t)]
            for b in banned:
                self.assertNotIn(b, names, t)
            for n in names:
                self.assertNotRegex(n, r"(^|_)ip($|_)", t)
                self.assertNotIn("seed", n)
                self.assertNotIn("ufvk", n)

    # ---- connect ----

    def test_connect_persists_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "t.db")
            c1 = db.connect(p)
            c1.execute("INSERT INTO machine(id, token_hash, price_zat_hour, base_url, cpus,"
                       " mem_mb, wallet_account) VALUES ('m1', ?, 7, 'http://h', 1, 1, 1)", (TOKEN,))
            c1.commit()
            c1.close()
            c2 = db.connect(p)  # повторный connect не стирает данные и не падает
            row = c2.execute("SELECT id, price_zat_hour FROM machine").fetchone()
            self.assertEqual((row["id"], row["price_zat_hour"]), ("m1", 7))
            self.assertEqual(c2.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            names = {r[0] for r in c2.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
            self.assertEqual(len(names), 10)
            c2.close()
            c3 = db.connect(p)
            self.assertEqual(c3.execute("SELECT count(*) FROM machine").fetchone()[0], 1)
            c3.close()

    def test_connect_two_handles_same_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "t.db")
            a = db.connect(p)
            b = db.connect(p)  # схема уже есть, второй открытый connect не падает
            a.execute("INSERT INTO deploy(id, archive, created) VALUES (?, x'00', 1)", (DID,))
            a.commit()
            self.assertEqual(b.execute("SELECT count(*) FROM deploy").fetchone()[0], 1)
            a.close()
            b.close()

    def test_connect_memory_isolated_and_row_factory(self):
        other = db.connect(":memory:")
        self.addCleanup(other.close)
        self.deploy()
        self.assertEqual(other.execute("SELECT count(*) FROM deploy").fetchone()[0], 0)
        self.assertEqual(other.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertIsInstance(other.execute("SELECT 1 AS x").fetchone(), sqlite3.Row)

    def test_connect_creates_file_only_at_given_path(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "new.db")
            self.assertFalse(os.path.exists(p))
            db.connect(p).close()
            self.assertTrue(os.path.exists(p))
            self.assertEqual(os.listdir(d), ["new.db"])



class HardeningTest(unittest.TestCase):
    """Правки по проверке безопасности T003."""

    def setUp(self):
        self.c = db.connect(":memory:")
        self.c.execute("INSERT INTO machine(id, token_hash, price_zat_hour, base_url, cpus,"
                       " mem_mb, wallet_account) VALUES ('m1', ?, 100, 'http://h', 1, 1, 1)",
                       ("a" * 64,))
        self.c.execute("INSERT INTO deploy(id, archive, created) VALUES (?, x'00', 1)", ("d" * 32,))
        self.c.execute("INSERT INTO invoice VALUES ('i1', ?, 60, 1, 1801)", ("d" * 32,))

    def bad(self, sql, *args):
        with self.assertRaises(sqlite3.IntegrityError):
            self.c.execute(sql, args)

    def test_transparent_or_empty_address_rejected(self):
        ins = "INSERT INTO invoice_line(invoice_id, machine_id, address, amount_zat) VALUES ('i1', 'm1', ?, 5)"
        self.bad(ins, "t1abc")
        self.bad(ins, "")
        self.c.execute(ins, ("utest1abc",))

    def test_money_upper_bound(self):
        top = 2100000000000000
        self.bad("UPDATE machine SET price_zat_hour = ?", top + 1)
        ins = "INSERT INTO invoice_line(invoice_id, machine_id, address, amount_zat) VALUES ('i1', 'm1', 'zs1a', ?)"
        self.bad(ins, top + 1)
        self.c.execute(ins, (top,))
        self.bad("UPDATE invoice_line SET received_zat = ?", top + 1)
        self.bad("INSERT INTO payment(txid, output_index, address, amount_zat, seen) VALUES ('t', 0, 'zs1a', ?, 1)", top + 1)

    def test_text_length_limits(self):
        self.bad("UPDATE machine SET base_url = ?", "h" * 257)
        self.bad("UPDATE machine SET base_url = ''")
        self.c.execute("INSERT INTO replica(deploy_id, machine_id) VALUES (?, 'm1')", ("d" * 32,))
        self.bad("UPDATE replica SET error = ?", "e" * 4097)
        self.bad("INSERT INTO payment(txid, output_index, address, amount_zat, memo, seen) VALUES ('t', 0, 'zs1a', 1, ?, 1)", "m" * 513)

    def test_nul_byte_does_not_bypass_checks(self):
        self.bad("UPDATE machine SET token_hash = ?", "a" * 64 + "\x00zz")
        self.bad("UPDATE machine SET base_url = ?", "http://h\x00" + "x" * 1000)
        self.bad("INSERT INTO deploy(id, archive, created) VALUES (?, x'00', 1)", "e" * 32 + "\x00evil")
        self.bad("INSERT INTO invoice_line(invoice_id, machine_id, address, amount_zat)"
                 " VALUES ('i1', 'm1', ?, 5)", "u\x00" + "x" * 1000)
        self.c.execute("INSERT INTO replica(deploy_id, machine_id) VALUES (?, 'm1')", ("d" * 32,))
        self.bad("UPDATE replica SET error = ?", "\x00" + "x" * 5000)
        self.bad("INSERT INTO payment(txid, output_index, address, amount_zat, memo, seen)"
                 " VALUES ('t', 0, 'zs1a', 1, ?, 1)", "\x00" + "x" * 600)

    def test_base_url_only_http(self):
        for url in ("file:///etc/passwd", "javascript:x", "ftp://h", "http://", "h"):
            self.bad("UPDATE machine SET base_url = ?", url)
        self.c.execute("UPDATE machine SET base_url = 'https://h.example:8443'")


class JobSchemaTest(unittest.TestCase):
    setUp = DbTest.setUp
    machine = DbTest.machine
    deploy = DbTest.deploy
    bad = DbTest.bad

    def job(self, **over):
        v = {"deploy_id": DID, "machine_id": "m1", "state": "queued", "max_seconds": 60,
             "seconds": None, "power": 2, "price_zat_hour": 100, "output": None, "created": 1}
        v.update(over)
        self.c.execute("INSERT INTO job(%s) VALUES (%s)" % (",".join(v), ",".join("?" * len(v))),
                       list(v.values()))

    def test_gpu_power_range(self):
        self.machine()
        for good in (0, 1, 1024):
            self.c.execute("UPDATE machine SET gpu_power = ?", (good,))
        for bad in (-1, 1025, 1.5, None):
            self.bad(self.c.execute, "UPDATE machine SET gpu_power = ?", (bad,))
        self.assertEqual(self.c.execute("SELECT gpu_power FROM machine").fetchone()[0], 1024)

    def test_job_constraints(self):
        self.machine()
        self.deploy()
        self.job()
        self.bad(self.job)  # один деплой - одна задача
        self.deploy("1" * 32)
        for over in ({"state": "bogus"}, {"max_seconds": 0}, {"max_seconds": 301}, {"seconds": 0},
                     {"seconds": 1.5}, {"power": 0}, {"power": 1025}, {"price_zat_hour": 0},
                     {"output": "a\x00b"}, {"output": "x" * 65537}, {"machine_id": "nope"},
                     {"deploy_id": "2" * 32}):
            with self.subTest(over=over):
                self.bad(self.job, **{"deploy_id": "1" * 32, **over})
        self.job(deploy_id="1" * 32, state="done", seconds=5, output="x" * 65536)

    def test_old_schema_is_not_silent(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "old.db")
            c = sqlite3.connect(p)
            c.execute("CREATE TABLE machine (id TEXT, gpu INTEGER)")
            c.commit()
            c.close()
            with self.assertRaises(RuntimeError):
                db.connect(p)

    def test_old_schema_without_public_id(self):
        import re
        old = re.sub(r",\n    public_id TEXT.*?x'00'\) = 0\)", "", db.SCHEMA, flags=re.S)
        self.assertNotIn("public_id", old)
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "old.db")
            c = sqlite3.connect(p)
            c.executescript(old)
            c.close()
            with self.assertRaises(RuntimeError):
                db.connect(p)

    def test_public_id_constraints(self):
        self.deploy("1" * 32)
        for bad in ("X" * 32, "a" * 31, "a" * 32 + "0", "a" * 31 + "\x00"):
            with self.subTest(bad=bad):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.c.execute("UPDATE deploy SET public_id = ?", (bad,))
        self.deploy("2" * 32)
        with self.assertRaises(sqlite3.IntegrityError):  # UNIQUE
            self.c.execute("UPDATE deploy SET public_id = (SELECT public_id FROM deploy WHERE id = ?)"
                           " WHERE id = ?", ("1" * 32, "2" * 32))

if __name__ == "__main__":
    unittest.main()
