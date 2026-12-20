import contextlib
import io
import json
import os
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import zhost.cli as cli
from zhost.wallet import PaymentPending, WalletError

PASSWORD = "s3cretpass"
DID = "ab" * 16
PUB = "cd" * 16  # публичный номер единого адреса: не равен номеру деплоя
OPID = "opid-1234-abcd"
TXID = "cd" * 32
ADDR1 = "utest1aaaa"
ADDR2 = "utest1bbbb"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _serve(self, method):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n)
        srv = self.server
        srv.requests.append((method, self.path, body, self.headers.get("Content-Type")))
        route = urllib.parse.urlsplit(self.path).path
        code, obj = srv.routes.get((method, route), (404, {"error": "не найдено"}))
        if callable(obj):
            obj = obj()
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._serve("GET")

    def do_POST(self):
        self._serve("POST")


class FakeWallet:
    def __init__(self, balance=10 ** 9):
        self.balance = balance
        self.sent = []
        self.send_error = None
        self.wait_error = None

    def balance_zat(self, name):
        self.name = name
        return self.balance

    def new_address(self, name):
        return "usender1xyz"

    def send(self, name, from_address, recipients):
        self.sent.append((name, from_address, list(recipients)))
        if self.send_error:
            raise self.send_error
        return OPID

    def wait_payment(self, name, opid):
        if self.wait_error:
            raise self.wait_error
        return TXID


def invoice(lines, expires=None):
    return {"id": "i1", "minutes": 60,
            "expires": int(time.time()) + 600 if expires is None else expires,
            "lines": lines}


def line(machine, address, amount, received=0):
    return {"machine_id": machine, "address": address, "amount_zat": amount, "received_zat": received}


class CliTest(unittest.TestCase):
    def setUp(self):
        self.srv = HTTPServer(("127.0.0.1", 0), Handler)
        self.srv.requests = []
        self.srv.routes = {}
        threading.Thread(target=self.srv.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        env = {"ZHOST_SERVICE": "http://127.0.0.1:%d" % self.srv.server_port,
               "ZHOST_WALLET": "http://user:%s@127.0.0.1:1" % PASSWORD}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("ZHOST_WALLET_NAME", None)
        for name, value in (("_sleep", lambda s: None),):
            q = mock.patch.object(cli, name, value)
            q.start()
            self.addCleanup(q.stop)
        self.wallet = FakeWallet()
        q = mock.patch.object(cli, "make_wallet", lambda url: self.wallet)
        q.start()
        self.addCleanup(q.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        self.assertNotIn(PASSWORD, out.getvalue())
        self.assertNotIn(PASSWORD, err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def route(self, method, path, obj, code=200):
        self.srv.routes[(method, path)] = (code, obj)

    def project(self, dockerfile=True):
        d = os.path.join(self.tmp.name, "app")
        os.makedirs(os.path.join(d, "sub"))
        if dockerfile:
            with open(os.path.join(d, "Dockerfile"), "w") as f:
                f.write("FROM scratch\n")
        with open(os.path.join(d, "sub", "a.txt"), "w") as f:
            f.write("hello")
        return d

    def deploy_state(self, inv, replicas=None):
        self.route("GET", "/deploys/" + DID, {
            "deploy_id": DID, "public_id": PUB, "replicas": replicas or [], "invoice": inv})

    # deploy

    def test_deploy_packs_folder_and_prints_invoice(self):
        d = self.project()
        outside = os.path.join(self.tmp.name, "secret.txt")
        with open(outside, "w") as f:
            f.write("x")
        try:
            os.symlink(outside, os.path.join(d, "link.txt"))
        except (OSError, NotImplementedError):
            pass
        self.route("POST", "/deploys", {"deploy_id": DID, "public_id": PUB}, 201)
        self.deploy_state(invoice([line("m1", ADDR1, 150_000_000), line("m2", ADDR2, 50_000_000)]))
        code, out, err = self.run_cli("deploy", d, "--minutes", "60", "--port", "9000")
        self.assertEqual(code, 0, err)
        self.assertIn(DID, out)
        self.assertIn(ADDR1, out)
        self.assertIn("150000000", out)
        self.assertIn("200000000 затоши (2.00000000 ZEC)", out)
        method, path, body, ctype = self.srv.requests[0]
        self.assertEqual(method, "POST")
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
        self.assertEqual(q, {"minutes": ["60"], "port": ["9000"]})
        with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as tar:
            names = sorted(tar.getnames())
        self.assertEqual(names, ["Dockerfile", "sub/a.txt"])

    def test_deploy_zns_flag_asks_for_name_addresses(self):
        d = self.project()
        self.route("POST", "/deploys", {"deploy_id": DID, "public_id": PUB}, 201)
        self.deploy_state(invoice([line("m1", ADDR1, 100)]))
        self.assertEqual(self.run_cli("deploy", d, "--minutes", "60", "--zns")[0], 0)
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.srv.requests[0][1]).query)
        self.assertEqual(q, {"minutes": ["60"], "port": ["8080"], "zns": ["1"]})

    def test_deploy_waits_for_invoice(self):
        d = self.project()
        self.route("POST", "/deploys", {"deploy_id": DID, "public_id": PUB}, 201)
        answers = [{"deploy_id": DID, "public_id": PUB, "replicas": [{"state": "building"}], "invoice": None},
                   {"deploy_id": DID, "public_id": PUB, "replicas": [],
                    "invoice": invoice([line("m1", ADDR1, 5)])}]
        self.route("GET", "/deploys/" + DID, lambda: answers.pop(0))
        code, out, err = self.run_cli("deploy", d, "--minutes", "5")
        self.assertEqual(code, 0, err)
        self.assertIn(ADDR1, out)
        self.assertEqual(answers, [])

    def test_deploy_no_wait(self):
        d = self.project()
        self.route("POST", "/deploys", {"deploy_id": DID, "public_id": PUB}, 201)
        code, out, _ = self.run_cli("deploy", d, "--minutes", "5", "--no-wait")
        self.assertEqual(code, 0)
        self.assertIn(DID, out)
        self.assertEqual(len(self.srv.requests), 1)

    def test_deploy_all_failed(self):
        d = self.project()
        self.route("POST", "/deploys", {"deploy_id": DID, "public_id": PUB}, 201)
        self.deploy_state(None, [{"machine_id": "m1", "state": "failed", "error": "сломался шаг 3"}])
        code, out, err = self.run_cli("deploy", d, "--minutes", "5")
        self.assertEqual(code, 1)
        self.assertIn("сломался шаг 3", err)

    def test_deploy_without_dockerfile(self):
        d = self.project(dockerfile=False)
        code, _, err = self.run_cli("deploy", d, "--minutes", "5")
        self.assertEqual(code, 1)
        self.assertIn("Dockerfile", err)
        self.assertEqual(self.srv.requests, [])

    def test_deploy_archive_too_big(self):
        d = self.project()
        with mock.patch.object(cli, "MAX_ARCHIVE", 10):
            code, _, err = self.run_cli("deploy", d, "--minutes", "5")
        self.assertEqual(code, 1)
        self.assertEqual(self.srv.requests, [])

    def test_deploy_bad_arguments(self):
        d = self.project()
        for extra in (["--minutes", "0"], ["--minutes", "x"], ["--minutes", "5", "--port", "70000"],
                      ["--minutes", "5", "--port", "0"], []):
            code, _, err = self.run_cli("deploy", d, *extra)
            self.assertEqual(code, 1, extra)
            self.assertNotIn("Traceback", err)
        self.assertEqual(self.srv.requests, [])

    def test_service_error_text(self):
        d = self.project()
        self.route("POST", "/deploys", {"error": "нет машин в сети"}, 400)
        code, _, err = self.run_cli("deploy", d, "--minutes", "5")
        self.assertEqual(code, 1)
        self.assertEqual(err.strip(), "ошибка сервиса: нет машин в сети")

    # pay

    def test_pay_one_transaction_for_remaining_amounts(self):
        self.deploy_state(invoice([line("m1", ADDR1, 100_000, 30_000),
                                   line("m2", ADDR2, 50_000, 50_000),
                                   line("m3", "utest1cccc", 70_000)]))
        code, out, err = self.run_cli("pay", DID)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.wallet.sent), 1)
        name, sender, recipients = self.wallet.sent[0]
        self.assertEqual(name, "customer")
        self.assertEqual(recipients, [(ADDR1, 70_000, DID), ("utest1cccc", 70_000, DID)])
        self.assertIn(OPID, out)
        self.assertIn(TXID, out)

    def test_pay_pad_smaller_than_invoice_warns(self):
        self.deploy_state(invoice([line("m1", ADDR1, 100_000), line("m2", ADDR2, 50_000)]))
        code, out, err = self.run_cli("pay", DID, "--pad", "1")
        self.assertEqual(code, 0)
        self.assertIn("добивки нет", err)

    def test_pay_pad_hides_number_of_machines(self):
        self.deploy_state(invoice([line("m1", ADDR1, 100_000), line("m2", ADDR2, 50_000)]))
        code, out, err = self.run_cli("pay", DID, "--pad", "4")
        self.assertEqual(code, 0, err)
        name, sender, recipients = self.wallet.sent[0]
        # настоящие получатели не меняются; добивка - 1 затоши себе, без memo
        self.assertEqual(recipients, [(ADDR1, 100_000, DID), (ADDR2, 50_000, DID),
                                      (sender, 1, None), (sender, 1, None)])

    def test_pay_pad_smaller_than_invoice_adds_nothing(self):
        self.deploy_state(invoice([line("m1", ADDR1, 100_000), line("m2", ADDR2, 50_000)]))
        self.run_cli("pay", DID, "--pad", "1")
        self.assertEqual(len(self.wallet.sent[0][2]), 2)

    def test_pay_pad_counts_bigger_fee(self):
        self.deploy_state(invoice([line("m1", ADDR1, 100_000)]))
        self.wallet.balance = 100_000 + 10_000  # хватает без добивки, не хватает с ней
        code, out, err = self.run_cli("pay", DID, "--pad", "8")
        self.assertEqual(code, 1)
        self.assertEqual(self.wallet.sent, [])
        self.assertIn("недостаточно средств", err)
        self.assertEqual(self.run_cli("pay", DID)[0], 0)

    def test_pay_above_ceiling_refused_then_allowed(self):
        self.deploy_state(invoice([line("m1", ADDR1, 1_000_001)]))
        code, _, err = self.run_cli("pay", DID)
        self.assertEqual(code, 1)
        self.assertIn("--max-zat 1000001", err)
        self.assertEqual(self.wallet.sent, [])
        code, out, err = self.run_cli("pay", DID, "--max-zat", "1000001")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.wallet.sent), 1)
        self.assertIn(ADDR1, out)

    def test_pay_prints_every_line(self):
        self.deploy_state(invoice([line("m1", ADDR1, 100_000), line("m2", ADDR2, 50_000)]))
        code, out, err = self.run_cli("pay", DID)
        self.assertEqual(code, 0, err)
        for text in ("m1", ADDR1, "100000", "m2", ADDR2, "50000"):
            self.assertIn(text, out)

    def test_pay_too_many_lines(self):
        self.deploy_state(invoice([line("m%d" % i, "utest1%d" % i, 10) for i in range(17)]))
        code, _, err = self.run_cli("pay", DID)
        self.assertEqual(code, 1)
        self.assertEqual(self.wallet.sent, [])
        self.deploy_state(invoice([line("m%d" % i, "utest1%d" % i, 10) for i in range(16)]))
        code, _, err = self.run_cli("pay", DID)
        self.assertEqual(code, 0, err)

    def test_deploy_skips_secrets_and_junk(self):
        d = self.project()
        for rel in (".git/config", "var/db", "__pycache__/a.pyc", "node_modules/x/y.js", ".env",
                    ".env.local", "k.key", "sub/c.pem", "w.ufvk", "keys.toml", "identity.txt",
                    "sub/.cookie"):
            path = os.path.join(d, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write("secret")
        self.route("POST", "/deploys", {"deploy_id": DID, "public_id": PUB}, 201)
        code, _, err = self.run_cli("deploy", d, "--minutes", "5", "--no-wait")
        self.assertEqual(code, 0, err)
        self.assertIn("12", err)
        with tarfile.open(fileobj=io.BytesIO(self.srv.requests[0][2]), mode="r:gz") as tar:
            self.assertEqual(sorted(tar.getnames()), ["Dockerfile", "sub/a.txt"])

    def test_pay_wallet_name_from_env(self):
        self.deploy_state(invoice([line("m1", ADDR1, 100_000)]))
        with mock.patch.dict(os.environ, {"ZHOST_WALLET_NAME": "mine"}):
            code, _, err = self.run_cli("pay", DID)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.wallet.sent[0][0], "mine")

    def test_pay_nothing_to_pay(self):
        self.deploy_state(invoice([line("m1", ADDR1, 100, 100)]))
        code, out, _ = self.run_cli("pay", DID)
        self.assertEqual(code, 0)
        self.assertEqual(self.wallet.sent, [])

    def test_pay_insufficient_balance(self):
        self.deploy_state(invoice([line("m1", ADDR1, 100_000)]))
        self.wallet.balance = 100_000 + cli.FEE_ZAT - 1
        code, _, err = self.run_cli("pay", DID)
        self.assertEqual(code, 1)
        self.assertIn("недостаточно", err)
        self.assertEqual(self.wallet.sent, [])
        self.wallet.balance = 100_000 + cli.FEE_ZAT
        code, _, err = self.run_cli("pay", DID)
        self.assertEqual(code, 0, err)

    def test_pay_expired_invoice(self):
        self.deploy_state(invoice([line("m1", ADDR1, 100_000)], expires=int(time.time()) - 1))
        code, _, err = self.run_cli("pay", DID)
        self.assertEqual(code, 1)
        self.assertIn("extend", err)
        self.assertEqual(self.wallet.sent, [])

    def test_pay_rejects_bad_invoice(self):
        for bad in (line("m1", "t1transparent", 100_000),
                    line("m1", ADDR1, 1.5),
                    line("m1", ADDR1, "100000"),
                    line("m1", ADDR1, 1.0),
                    line("m1", ADDR1, True),
                    line("m1", ADDR1, 0),
                    line("m1", ADDR1, cli.MAX_ZAT + 1)):
            self.deploy_state(invoice([bad]))
            code, _, err = self.run_cli("pay", DID)
            self.assertEqual(code, 1, bad)
            self.assertNotIn("Traceback", err)
            self.assertEqual(self.wallet.sent, [], bad)

    def test_pay_pending(self):
        self.deploy_state(invoice([line("m1", ADDR1, 100_000)]))
        self.wallet.wait_error = PaymentPending(OPID)
        code, out, err = self.run_cli("pay", DID)
        self.assertEqual(code, 1)
        self.assertIn("НЕЛЬЗЯ", err)
        self.assertIn(OPID, err)
        self.assertEqual(len(self.wallet.sent), 1)

    def test_pay_pending_without_opid(self):
        self.deploy_state(invoice([line("m1", ADDR1, 100_000)]))
        self.wallet.send_error = PaymentPending(None)
        code, _, err = self.run_cli("pay", DID)
        self.assertEqual(code, 1)
        self.assertIn("НЕЛЬЗЯ", err)
        self.assertEqual(len(self.wallet.sent), 1)

    def test_pay_wallet_error_hides_password(self):
        self.deploy_state(invoice([line("m1", ADDR1, 100_000)]))
        self.wallet.send_error = WalletError("refused http://user:%s@host" % PASSWORD)
        code, _, err = self.run_cli("pay", DID)
        self.assertEqual(code, 1)
        self.assertIn("платёж не отправлен", err)

    def test_pay_without_wallet_env(self):
        self.deploy_state(invoice([line("m1", ADDR1, 100_000)]))
        os.environ.pop("ZHOST_WALLET")
        code, _, err = self.run_cli("pay", DID)
        self.assertEqual(code, 1)
        self.assertEqual(self.wallet.sent, [])

    # status, extend, report

    def test_status(self):
        paid = int(time.time()) + 7200
        self.deploy_state(invoice([line("m1", ADDR1, 100, 40)]), [
            {"machine_id": "m1", "state": "running", "url": "http://m1:31000",
             "paid_until": paid, "error": None},
            {"machine_id": "m2", "state": "failed", "url": None, "paid_until": None,
             "error": "нет памяти"}])
        code, out, err = self.run_cli("status", DID)
        self.assertEqual(code, 0, err)
        self.assertIn("http://m1:31000", out)
        self.assertIn("running", out)
        self.assertIn("осталось 1 ч", out)
        self.assertIn("нет памяти", out)
        self.assertIn("40 / 100", out)

    def test_status_prints_unified_address(self):
        self.deploy_state(None, [])
        code, out, err = self.run_cli("status", DID)
        self.assertEqual(code, 0, err)
        line = [l for l in out.splitlines() if l.startswith("Единый адрес")]
        self.assertEqual(line, ["Единый адрес: %s/app/%s" % (os.environ["ZHOST_SERVICE"], PUB)])
        self.assertNotIn(DID, line[0])

    def test_deploy_prints_unified_address(self):
        self.route("POST", "/deploys", {"deploy_id": DID, "public_id": PUB}, 201)
        code, out, err = self.run_cli("deploy", self.project(), "--minutes", "5", "--no-wait")
        self.assertEqual(code, 0, err)
        line = [l for l in out.splitlines() if l.startswith("Единый адрес")]
        self.assertEqual(line, ["Единый адрес: %s/app/%s" % (os.environ["ZHOST_SERVICE"], PUB)])

    def test_bad_public_id_rejected(self):
        self.route("GET", "/deploys/" + DID, {"deploy_id": DID, "replicas": [], "invoice": None})
        code, out, err = self.run_cli("status", DID)
        self.assertEqual(code, 1)

    # разовые задачи на GPU

    def job_info(self, state="done", output=None, inv=True, **over):
        info = {"job_id": DID, "state": state, "machine_id": "m1", "power": 2, "seconds": 100,
                "price_zat_hour": 3600, "cost_zat": 200 if state == "done" else None,
                "invoice": invoice([line("m1", ADDR1, 200)]) if inv else None, "output": output}
        info.update(over)
        return info

    def test_job_prints_calculation_and_invoice(self):
        d = self.project()
        self.route("POST", "/jobs", {"job_id": DID}, 201)
        self.route("GET", "/jobs/" + DID, self.job_info())
        code, out, err = self.run_cli("job", d, "--max-seconds", "30")
        self.assertEqual(code, 0, err)
        self.assertIn("Номер задачи: " + DID, out)
        self.assertIn("Мощность: 2, время: 100 с, цена: 3600", out)
        self.assertIn("2 x 100 x 3600 / 3600 = 200 затоши", out)
        self.assertIn(ADDR1, out)
        post = [r for r in self.srv.requests if r[0] == "POST"][0]
        self.assertEqual(post[1], "/jobs?max_seconds=30")
        with tarfile.open(fileobj=io.BytesIO(post[2])) as tar:
            self.assertIn("Dockerfile", tar.getnames())

    def test_job_waits_until_done_and_invoice(self):
        d = self.project()
        self.route("POST", "/jobs", {"job_id": DID}, 201)
        states = [self.job_info("running", inv=False, cost_zat=None, seconds=None),
                  self.job_info(inv=False), self.job_info()]
        self.route("GET", "/jobs/" + DID, lambda: states.pop(0) if len(states) > 1 else states[0])
        code, out, err = self.run_cli("job", d)
        self.assertEqual(code, 0, err)
        self.assertEqual(states, [self.job_info()])
        self.assertIn(ADDR1, out)

    def test_job_failed_prints_error_and_code_1(self):
        d = self.project()
        self.route("POST", "/jobs", {"job_id": DID}, 201)
        self.route("GET", "/jobs/" + DID, self.job_info("failed", "timeout", inv=False))
        code, out, err = self.run_cli("job", d)
        self.assertEqual(code, 1)
        self.assertIn("timeout", err)

    def test_job_no_gpu_machines(self):
        d = self.project()
        self.route("POST", "/jobs", {"error": "no gpu machines online"}, 400)
        code, out, err = self.run_cli("job", d)
        self.assertEqual(code, 1)
        self.assertIn("no gpu machines online", err)

    def test_job_bad_arguments(self):
        d = self.project()
        for extra in (["--max-seconds", "0"], ["--max-seconds", "301"], ["--max-seconds", "x"]):
            self.assertEqual(self.run_cli("job", d, *extra)[0], 1)
        self.assertEqual(self.srv.requests, [])

    def test_result_paid_unpaid_failed(self):
        self.route("GET", "/jobs/" + DID, self.job_info(output="line1\nline2"))
        code, out, err = self.run_cli("result", DID)
        self.assertEqual((code, out), (0, "line1\nline2\n"))
        self.route("GET", "/jobs/" + DID, self.job_info(output=None))
        code, out, err = self.run_cli("result", DID)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("не оплачено", err)
        self.route("GET", "/jobs/" + DID, self.job_info("failed", "boom", inv=False))
        self.assertEqual(self.run_cli("result", DID)[0], 1)
        self.assertEqual(self.run_cli("result", "zz")[0], 1)

    def test_result_strips_escape_sequences(self):
        self.route("GET", "/jobs/" + DID, self.job_info(output="a\x1b[31mred"))
        code, out, _ = self.run_cli("result", DID)
        self.assertNotIn("\x1b", out)

    def test_pay_works_for_job(self):
        self.route("GET", "/jobs/" + DID, self.job_info())
        code, out, err = self.run_cli("pay", DID)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.wallet.sent, [("customer", "usender1xyz", [(ADDR1, 200, DID)])])
        self.assertEqual(self.srv.requests[0][1], "/deploys/" + DID)  # сначала деплой, потом задача

    def test_pay_unknown_id_still_error(self):
        code, out, err = self.run_cli("pay", DID)
        self.assertEqual(code, 1)
        self.assertEqual(self.wallet.sent, [])

    def test_extend(self):
        self.route("POST", "/deploys/%s/invoices" % DID, {"invoice": invoice([line("m1", ADDR1, 123)])}, 201)
        code, out, err = self.run_cli("extend", DID, "--minutes", "30")
        self.assertEqual(code, 0, err)
        self.assertIn(ADDR1, out)
        self.assertIn("123", out)
        self.assertEqual(json.loads(self.srv.requests[0][2]), {"minutes": 30})

    def test_report(self):
        self.route("GET", "/deploys/%s/report" % DID, {
            "from": 1_700_000_000, "to": 1_700_003_600,
            "machines": [{"machine_id": "m1", "available_seconds": 3600, "share_zat": 777}]})
        code, out, err = self.run_cli("report", DID)
        self.assertEqual(code, 0, err)
        self.assertIn("m1", out)
        self.assertIn("1 ч 0 мин", out)
        self.assertIn("777", out)

    def test_bad_deploy_id_no_network(self):
        for cmd in (["pay"], ["status"], ["report"], ["extend", "--minutes", "5"]):
            for bad in ("", "AB" * 16, "ab" * 15, "../etc", "zz" * 16, DID + "0"):
                code, _, err = self.run_cli(cmd[0], bad, *cmd[1:])
                self.assertEqual(code, 1, (cmd, bad))
        self.assertEqual(self.srv.requests, [])
        self.assertEqual(self.wallet.sent, [])

    def test_service_unavailable(self):
        os.environ["ZHOST_SERVICE"] = "http://127.0.0.1:1"
        code, _, err = self.run_cli("status", DID)
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", err)


if __name__ == "__main__":
    unittest.main()
