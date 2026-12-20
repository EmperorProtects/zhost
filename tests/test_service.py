import contextlib
import http.client
import io
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from zhost import db, service
from zhost.wallet import WalletError

ID = "0123456789abcdef" * 2


def stream(n, chunk=64 * 1024, pause=0.0):
    """Тело из n байт частями: клиент не держит всё тело в памяти."""
    sent = 0
    while sent < n:
        step = min(chunk, n - sent)
        yield b"x" * step
        sent += step
        if pause:
            time.sleep(pause)
TOKEN = "test-token_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"

# Все пути контракта: (метод, путь, нужен токен).
ALL_PATHS = [
    ("GET", "/machines", False),
    ("POST", "/machines", False),
    ("POST", "/deploys", False),
    ("GET", f"/deploys/{ID}", False),
    ("POST", f"/deploys/{ID}/invoices", False),
    ("GET", f"/deploys/{ID}/report", False),
    ("GET", "/agent/jobs", True),
    ("GET", f"/agent/deploys/{ID}/archive", True),
    ("POST", f"/agent/replicas/{ID}", True),
    ("GET", f"/app/{ID}", False),
    ("POST", "/jobs", False),
    ("GET", f"/jobs/{ID}", False),
    ("GET", "/agent/gpu-jobs", True),
    ("POST", f"/agent/gpu-jobs/{ID}", True),
    ("POST", "/agent/addresses", True),
    ("POST", "/agent/payments", True),
]


class ServiceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = os.path.join(tmp.name, "sub", "test.db")
        self.start_server()
        self.addCleanup(lambda: self.stop_server())

    def start_server(self):
        self.server = service.make_server(self.db_path, "127.0.0.1", 0, "http://wallet.invalid")
        self.port = self.server.server_address[1]
        server = self.server
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join()
            self.stop_server = lambda: None

        self.stop_server = stop

    def insert_machine(self, token=TOKEN):
        conn = db.connect(self.db_path)
        with conn:
            conn.execute(
                "INSERT INTO machine(id, token_hash, price_zat_hour, base_url, cpus, mem_mb,"
                " wallet_account) VALUES ('m1', ?, 100, 'http://10.0.0.1', 2, 1024, 1)",
                (service.token_hash(token),))
        conn.close()

    def request(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.request(method, path, body=body, headers=headers or {})
            r = c.getresponse()
            return r.status, r.getheader("Content-Type"), r.read(), r
        finally:
            c.close()

    def raw_post(self, path, headers):
        """POST с произвольными заголовками и без тела."""
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.putrequest("POST", path, skip_accept_encoding=True)
            for k, v in headers.items():
                c.putheader(k, v)
            c.endheaders()
            r = c.getresponse()
            return r.status, json.loads(r.read())
        finally:
            c.close()

    def patched(self, *entries):
        p = mock.patch.object(service, "ROUTES", list(entries))
        p.start()
        self.addCleanup(p.stop)


class TestRouting(ServiceTest):
    def test_table_has_all_contract_paths(self):
        self.assertEqual(len(service.ROUTES), len(ALL_PATHS))

    def test_no_stubs_left(self):
        status, _, data, _ = self.request("GET", f"/deploys/{ID}/report")
        self.assertEqual(status, 404)
        for method, path, _ in ALL_PATHS:
            if path == "/machines" and method == "GET":
                continue
            with self.subTest(method=method, path=path):  # без токена и тела: 4xx, не 501/500
                status, _, _, _ = self.request(method, path, b"{}" if method == "POST" else None)
                self.assertIn(status, (400, 401, 404))

    def test_unknown_path_404(self):
        for path in ["/", "/nope", "/machines/", "/deploys/", "/agent"]:
            with self.subTest(path=path):
                status, _, data, _ = self.request("GET", path)
                self.assertEqual(status, 404)
                self.assertEqual(json.loads(data), {"error": "not found"})

    def test_bad_deploy_id_404(self):
        bad = ["0" * 31, "0" * 33, "A" * 32, "g" * 32, "0" * 31 + "-", ID.upper()]
        for i in bad:
            for path in [f"/deploys/{i}", f"/deploys/{i}/report", f"/agent/deploys/{i}/archive"]:
                with self.subTest(path=path):
                    status, _, _, _ = self.request("GET", path)
                    self.assertEqual(status, 404)
        status, _, _, _ = self.request("POST", f"/agent/replicas/{'x' * 32}", b"{}")
        self.assertEqual(status, 404)

    def test_wrong_method_405(self):
        for method, path in [("DELETE", "/machines"), ("GET", "/deploys"),
                             ("PUT", f"/deploys/{ID}"), ("POST", "/agent/jobs"),
                             ("PATCH", f"/deploys/{ID}/report")]:
            with self.subTest(method=method, path=path):
                status, _, data, _ = self.request(method, path)
                self.assertEqual(status, 405)
                self.assertEqual(json.loads(data), {"error": "method not allowed"})

    def test_query_and_params_reach_handler(self):
        seen = {}

        def h(req):
            seen.update(params=req.params, query=req.query, settings=req.settings)
            return 200, {"ok": True}

        self.patched(service.route("GET", rf"/x/(?P<id>[0-9a-f]{{32}})", h))
        status, _, _, _ = self.request("GET", f"/x/{ID}?minutes=5&port=80")
        self.assertEqual(status, 200)
        self.assertEqual(seen["params"], {"id": ID})
        self.assertEqual(seen["query"], {"minutes": "5", "port": "80"})
        self.assertEqual(seen["settings"], {"wallet_url": "http://wallet.invalid"})


class TestBody(ServiceTest):
    def test_small_limit_400_without_reading_body(self):
        # Тело не отправляется вовсе: ответ 400 приходит по одному заголовку (вычитывание
        # тела бросается после паузы DRAIN_IDLE).
        status, data = self.raw_post("/machines", {"Content-Length": str(service.SMALL_BODY + 1)})
        self.assertEqual(status, 400)
        self.assertEqual(data, {"error": "body too large"})

    def test_deploy_limit(self):
        status, _ = self.raw_post("/deploys", {"Content-Length": str(service.DEPLOY_BODY + 1)})
        self.assertEqual(status, 400)
        body = b"x" * (service.SMALL_BODY + 1)  # для /deploys это ещё допустимо
        status, _, _, _ = self.request("POST", "/deploys", body)
        self.assertEqual(status, 400)

    def test_missing_or_bad_content_length(self):
        status, _ = self.raw_post("/machines", {})
        self.assertEqual(status, 411)
        for value in ["abc", "-1", "1e3", " ", "99999999999999999999"]:
            with self.subTest(value=value):
                status, _ = self.raw_post("/machines", {"Content-Length": value})
                self.assertEqual(status, 400)

    def test_body_read_exactly(self):
        got = []

        def h(req):
            got.append(req.body)
            return 200, {}

        self.patched(service.route("POST", r"/t", h))
        self.request("POST", "/t", b"hello")
        self.assertEqual(got, [b"hello"])

    def test_json_body_errors_400(self):
        def h(req):
            return 200, service.json_body(req)

        self.patched(service.route("POST", r"/t", h))
        for body in [b"not json", b"[1]", b"\xff\xfe", b"", b"5"]:
            with self.subTest(body=body):
                status, _, data, _ = self.request("POST", "/t", body)
                self.assertEqual(status, 400)
                self.assertIn("error", json.loads(data))
        status, _, data, _ = self.request("POST", "/t", b'{"a": 1}')
        self.assertEqual((status, json.loads(data)), (200, {"a": 1}))


class TestAuth(ServiceTest):
    def test_unauthorized_variants(self):
        self.insert_machine()
        for h in [{}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN},
                  {"Authorization": f"Basic {TOKEN}"}, {"Authorization": "Bearer "},
                  {"Authorization": f"bearer {TOKEN}"}]:
            with self.subTest(headers=h):
                status, _, data, _ = self.request("GET", "/agent/jobs", headers=h)
                self.assertEqual(status, 401)
                self.assertEqual(json.loads(data), {"error": "unauthorized"})

    def test_agent_gets_machine_record(self):
        self.insert_machine()

        def h(req):
            return 200, {"machine": req.machine["id"]}

        self.patched(service.route("GET", r"/agent/jobs", h, auth=True))
        status, _, data, _ = self.request(
            "GET", "/agent/jobs", headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual((status, json.loads(data)), (200, {"machine": "m1"}))

    def test_token_helpers(self):
        t = service.new_token()
        self.assertGreaterEqual(len(t), 43)
        self.assertNotEqual(t, service.new_token())
        h = service.token_hash(t)
        self.assertRegex(h, r"^[0-9a-f]{64}$")
        self.assertEqual(h, service.token_hash(t))


class TestResponses(ServiceTest):
    def test_500_does_not_leak(self):
        def h(req):
            raise RuntimeError("secret-detail")

        self.patched(service.route("GET", rf"/boom/(?P<id>[0-9a-f]{{32}})", h))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            status, _, data, _ = self.request("GET", f"/boom/{ID}")
        self.assertEqual(status, 500)
        self.assertEqual(json.loads(data), {"error": "internal error"})
        self.assertNotIn(b"secret-detail", data)
        self.assertNotIn("secret-detail", err.getvalue())
        self.assertNotIn(ID, err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        self.assertIn("RuntimeError", err.getvalue())

    def test_http_error_400(self):
        def h(req):
            raise service.HttpError(400, "minutes must be >= 1")

        self.patched(service.route("GET", r"/t", h))
        status, _, data, _ = self.request("GET", "/t")
        self.assertEqual((status, json.loads(data)), (400, {"error": "minutes must be >= 1"}))

    def test_bytes_and_204(self):
        self.patched(service.route("GET", r"/arc", lambda req: (200, b"\x1f\x8bdata")),
                     service.route("GET", r"/none", lambda req: (204, None)))
        status, ctype, data, _ = self.request("GET", "/arc")
        self.assertEqual((status, ctype, data), (200, "application/gzip", b"\x1f\x8bdata"))
        status, ctype, data, _ = self.request("GET", "/none")
        self.assertEqual((status, ctype, data), (204, None, b""))

    def test_server_header_hides_python(self):
        _, _, _, r = self.request("GET", "/machines")
        self.assertNotIn("Python", r.getheader("Server"))
        self.assertNotIn("BaseHTTP", r.getheader("Server"))

    def test_handler_runs_in_transaction(self):
        def ok(req):
            req.conn.execute("INSERT INTO deploy(id, archive, created) VALUES (?, x'00', 0)",
                             ("a" * 32,))
            return 200, {}

        def bad(req):
            req.conn.execute("INSERT INTO deploy(id, archive, created) VALUES (?, x'00', 0)",
                             ("b" * 32,))
            raise RuntimeError("x")

        self.patched(service.route("GET", r"/ok", ok), service.route("GET", r"/bad", bad))
        with contextlib.redirect_stderr(io.StringIO()):
            self.request("GET", "/ok")
            self.request("GET", "/bad")
        conn = db.connect(self.db_path)
        ids = [r["id"] for r in conn.execute("SELECT id FROM deploy")]
        conn.close()
        self.assertEqual(ids, ["a" * 32])

    def test_no_client_ip_or_token_in_output(self):
        self.insert_machine()

        def boom(req):
            raise RuntimeError("detail")

        self.patched(service.route("GET", r"/agent/jobs", lambda req: (200, []), auth=True),
                     service.route("GET", r"/boom", boom),
                     service.route("POST", r"/t", lambda req: (200, service.json_body(req))))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            auth = {"Authorization": f"Bearer {TOKEN}"}
            self.request("GET", "/agent/jobs", headers=auth)
            self.request("GET", "/agent/jobs", headers={"Authorization": "Bearer other"})
            self.request("GET", "/boom", headers={"X-Forwarded-For": "203.0.113.9"})
            self.request("GET", "/missing")
            self.request("POST", "/t", b"not json secret-body")
            self.raw_post("/t", {"Content-Length": "999999"})
            # битый запрос: стандартная реализация логирует его с адресом клиента
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            c.connect()
            c.sock.sendall(b"GARBAGE\r\n\r\n")
            c.sock.recv(4096)
            c.close()
        text = out.getvalue() + err.getvalue()
        for secret in ["127.0.0.1", TOKEN, "203.0.113.9", "secret-body"]:
            self.assertNotIn(secret, text)


class TestStartup(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "права 0700 только в POSIX")
    def test_db_dir_created_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "a", "b", "z.db")
            server = service.make_server(path, "127.0.0.1", 0, "http://w")
            server.server_close()
            self.assertEqual(os.stat(os.path.dirname(path)).st_mode & 0o777, 0o700)
            self.assertTrue(os.path.exists(path))


ID2 = "fedcba9876543210" * 2


class TestEdgeCases(ServiceTest):
    """Граничные случаи: пути, длина тела, токены, утечки, параллельность."""

    def raw(self, data, shutdown_write=False):
        """Сырые байты в сокет; возвращает (код, заголовки-строкой, тело)."""
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        try:
            s.sendall(data)
            if shutdown_write:
                s.shutdown(socket.SHUT_WR)
            buf = b""
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
        finally:
            s.close()
        head, _, body = buf.partition(b"\r\n\r\n")
        status = int(head.split(b" ", 2)[1]) if head else 0
        return status, head.decode("latin-1"), body

    def insert_machine_as(self, mid, token):
        conn = db.connect(self.db_path)
        with conn:
            conn.execute(
                "INSERT INTO machine(id, token_hash, price_zat_hour, base_url, cpus, mem_mb,"
                " wallet_account) VALUES (?, ?, 100, 'http://10.0.0.1', 2, 1024, 1)",
                (mid, service.token_hash(token)))
        conn.close()

    def assert_alive(self):
        status, _, data, _ = self.request("GET", "/machines")
        self.assertEqual(status, 200)

    # --- пути ---
    def test_path_variants(self):
        cases = {
            f"/deploys/{ID}/": 404,
            f"/deploys/{ID}//report": 404,
            "/machines//": 404,
            "/deploys/%2e%2e": 404,
            f"/deploys/{ID[:-2]}%36%36": 404,   # закодированные символы не декодируются
            "/machines%00": 404,
            "/machines/%2e%2e/machines": 404,
            "/" + "a" * 5000: 404,
        }
        for path, want in cases.items():
            with self.subTest(path=path[:60]):
                status, _, data, _ = self.request("GET", path)
                self.assertEqual(status, want)
                self.assertEqual(json.loads(data), {"error": "not found"})

    def test_double_slash_prefix_is_safe(self):
        # Python 3.11.x+/3.14 сворачивают ведущие // в /, старые дают 404; 500 быть не должно.
        status, _, _, _ = self.request("GET", "//machines")
        self.assertIn(status, (404, 200))
        status, _, _, _ = self.request("GET", "//evil.example/machines")
        self.assertEqual(status, 404)

    def test_query_and_fragment_do_not_change_route(self):
        for path in ["/machines?", "/machines?a=1&a=2", "/machines#frag", "/machines?x=1#f",
                     f"/deploys/{ID}?%00=%ff"]:
            with self.subTest(path=path):
                status, _, _, _ = self.request("GET", path)
                self.assertEqual(status, 404 if '/deploys/' in path else 200)

    def test_query_param_in_path_does_not_hide_bad_id(self):
        status, _, _, _ = self.request("GET", f"/deploys/{ID.upper()}?x=1")
        self.assertEqual(status, 404)
        status, _, _, _ = self.request("GET", f"/deploys/{ID}x")
        self.assertEqual(status, 404)

    def test_newline_in_id_not_matched(self):
        # fullmatch + $ -> "\n" в конце не должен проходить как 32 hex
        status, _, _, _ = self.request("GET", f"/deploys/{ID}%0a")
        self.assertEqual(status, 404)

    def test_very_long_path_gets_json_error_and_server_lives(self):
        status, head, body = self.raw(b"GET /" + b"a" * 100000 + b" HTTP/1.1\r\nHost: x\r\n\r\n")
        self.assertIn(status, (404, 414))
        self.assertIn("error", json.loads(body))
        self.assert_alive()

    def test_duplicate_query_params_first_wins(self):
        seen = {}

        def h(req):
            seen.update(req.query)
            return 200, {}

        self.patched(service.route("GET", r"/t", h))
        self.request("GET", "/t?a=1&a=2&b=&c=%D0%B0")
        self.assertEqual(seen.get("a"), "1")
        self.assertEqual(seen.get("c"), "\u0430")

    # --- тело ---
    def test_post_content_length_zero(self):
        status, _ = self.raw_post("/machines", {"Content-Length": "0"})
        self.assertEqual(status, 400)
        got = []

        def h(req):
            got.append(req.body)
            return 200, service.json_body(req)

        self.patched(service.route("POST", r"/t", h))
        status, _, data, _ = self.request("POST", "/t", b"")
        self.assertEqual(status, 400)
        self.assertEqual(got, [b""])

    def test_small_limit_exact_and_plus_one(self):
        self.patched(service.route("POST", r"/t", lambda req: (200, {"n": len(req.body)})))
        status, _, data, _ = self.request("POST", "/t", b"x" * service.SMALL_BODY)
        self.assertEqual((status, json.loads(data)), (200, {"n": service.SMALL_BODY}))
        status, _, data, _ = self.request("POST", "/t", b"x" * (service.SMALL_BODY + 1))
        self.assertEqual((status, json.loads(data)), (400, {"error": "body too large"}))

    def test_deploy_limit_exact_accepted(self):
        status, _, _, _ = self.request(
            "POST", "/deploys", stream(service.DEPLOY_BODY),
            {"Content-Length": str(service.DEPLOY_BODY)})
        self.assertEqual(status, 400)

    def test_deploy_limits_values(self):
        self.assertEqual(service.SMALL_BODY, 64 * 1024)
        self.assertEqual(service.DEPLOY_BODY, 20 * 1024 * 1024)
        limits = {(r.method, r.pattern.pattern): r.max_body for r in service.ROUTES}
        for (m, pat), mb in limits.items():
            self.assertEqual(mb, {("POST", "/deploys"): service.DEPLOY_BODY, ("POST", "/jobs"): service.DEPLOY_BODY}.get(
                                 (m, pat), service.REPORT_BODY if m == "POST" and ("gpu-jobs" in pat or "payments" in pat)
                                 else service.SMALL_BODY))

    def test_413_for_every_post_path(self):
        self.insert_machine()
        for method, path, auth in ALL_PATHS:
            if method != "POST" or path in ("/deploys", "/jobs") or "gpu-jobs" in path \
                    or path == "/agent/payments":
                continue
            with self.subTest(path=path):
                h = {"Content-Length": str(service.SMALL_BODY + 1)}
                if auth:
                    h["Authorization"] = f"Bearer {TOKEN}"
                status, data = self.raw_post(path, h)
                self.assertEqual((status, data), (400, {"error": "body too large"}))

    def test_incomplete_body_400(self):
        self.patched(service.route("POST", r"/t", lambda req: (200, {})))
        status, _, body = self.raw(
            b"POST /t HTTP/1.1\r\nHost: x\r\nContent-Length: 10\r\n\r\nabc", shutdown_write=True)
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body), {"error": "incomplete body"})
        status, _, _, _ = self.request("POST", "/t", b"{}")
        self.assertEqual(status, 200)

    def test_chunked_without_content_length_411(self):
        status, _, body = self.raw(
            b"POST /machines HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"5\r\nhello\r\n0\r\n\r\n")
        self.assertEqual(status, 411)
        self.assertEqual(json.loads(body), {"error": "length required"})

    def test_chunked_with_content_length_is_not_dechunked(self):
        # Content-Length имеет приоритет; тело читается ровно по нему, без разбора chunked.
        got = []
        self.patched(service.route("POST", r"/t", lambda req: (got.append(req.body) or (200, {}))))
        status, _, _ = self.raw(
            b"POST /t HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\nContent-Length: 3\r\n\r\nabcdef")
        self.assertIn(status, (200, 400, 411, 501))
        if status == 200:
            self.assertEqual(got, [b"abc"])

    def test_content_length_odd_values(self):
        self.patched(service.route("POST", r"/t", lambda req: (200, {"n": len(req.body)})))
        for value in ["+5", "5.0", "0x5", "5 5", "1" * 13, "--1"]:
            with self.subTest(value=value):
                status, _ = self.raw_post("/t", {"Content-Length": value})
                self.assertEqual(status, 400)
        status, _, body = self.raw(b"POST /t HTTP/1.1\r\nHost: x\r\nContent-Length: 003\r\n\r\nabc")
        self.assertEqual(status, 200)

    def test_get_with_body_ignored(self):
        status, _, body = self.raw(
            b"GET /machines HTTP/1.1\r\nHost: x\r\nContent-Length: 99999999\r\n\r\n")
        self.assertEqual(status, 200)

    def test_server_alive_after_413_and_garbage(self):
        self.raw_post("/machines", {"Content-Length": str(service.SMALL_BODY + 1)})
        self.assert_alive()
        for junk in [b"GARBAGE\r\n\r\n", b"\x00\xff\xfe\r\n\r\n", b"GET\r\n\r\n",
                     b"GET /machines HTTP/9.9\r\n\r\n", b""]:
            with self.subTest(junk=junk):
                with contextlib.redirect_stderr(io.StringIO()):
                    self.raw(junk, shutdown_write=True)
                self.assert_alive()

    # --- токен ---
    def test_auth_header_variants_401(self):
        self.insert_machine()
        long_token = "A" * 10000
        variants = [
            f"Bearer  {TOKEN}", f"Bearer\t{TOKEN}",
            "Bearer", "Bearer  ", f"BEARER {TOKEN}", f"Bearer {long_token}",
            f"Bearer {TOKEN}x", f"Bearer {TOKEN[:-1]}", f"Bearer {TOKEN}\u00e9",
            f"Bearer \u00e9{TOKEN}", f"Bearer {TOKEN},{TOKEN}", "Bearer %s" % TOKEN.upper(),
        ]
        for v in variants:
            with self.subTest(header=v[:40]):
                raw = (b"GET /agent/jobs HTTP/1.1\r\nHost: x\r\nAuthorization: "
                       + v.encode("latin-1", "replace") + b"\r\n\r\n")
                status, _, body = self.raw(raw)
                self.assertEqual(status, 401)
                self.assertEqual(json.loads(body), {"error": "unauthorized"})

    def test_auth_raw_non_ascii_bytes_401(self):
        self.insert_machine()
        status, _, body = self.raw(
            b"GET /agent/jobs HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer \xd1\x82\xff\r\n\r\n")
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(body), {"error": "unauthorized"})

    def test_auth_lowercase_header_name_ok(self):
        self.insert_machine()
        status, _, body = self.raw(
            f"GET /agent/jobs HTTP/1.1\r\nHost: x\r\nauthorization: Bearer {TOKEN}\r\n\r\n".encode())
        self.assertEqual(status, 200)

    def test_auth_checked_before_body_and_on_unknown_machine_table(self):
        # пустая таблица машин: любой токен -> 401, а не 500
        status, _, data, _ = self.request("GET", "/agent/jobs", headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(status, 401)
        status, data = self.raw_post(f"/agent/replicas/{ID}", {"Content-Length": "999999999"})
        self.assertEqual(status, 401)

    def test_customer_paths_ignore_token(self):
        status, _, _, _ = self.request("GET", "/machines", headers={"Authorization": "garbage"})
        self.assertEqual(status, 200)

    def test_each_machine_gets_own_record(self):
        t2 = "second-token_BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"
        self.insert_machine_as("m1", TOKEN)
        self.insert_machine_as("m2", t2)
        self.patched(service.route("GET", r"/agent/jobs",
                                   lambda req: (200, {"m": req.machine["id"]}), auth=True))
        for token, want in [(TOKEN, "m1"), (t2, "m2")]:
            status, _, data, _ = self.request(
                "GET", "/agent/jobs", headers={"Authorization": f"Bearer {token}"})
            self.assertEqual((status, json.loads(data)), (200, {"m": want}))

    def test_stored_hash_is_not_valid_as_token(self):
        # знание хеша из базы не даёт доступа
        self.insert_machine()
        status, _, _, _ = self.request(
            "GET", "/agent/jobs",
            headers={"Authorization": "Bearer " + service.token_hash(TOKEN)})
        self.assertEqual(status, 401)

    def test_token_hash_known_value(self):
        self.assertEqual(
            service.token_hash("abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")

    # --- утечки ---
    def test_head_and_options_no_version_no_leak(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            for method in ["HEAD", "OPTIONS", "TRACE", "CONNECT", "FOO"]:
                with self.subTest(method=method):
                    status, head, body = self.raw(
                        f"{method} /machines HTTP/1.1\r\nHost: x\r\n"
                        f"Authorization: Bearer {TOKEN}\r\n\r\n".encode())
                    self.assertGreaterEqual(status, 400)
                    self.assertNotIn("Python", head)
                    self.assertNotIn("BaseHTTP", head)
                    self.assertNotRegex(head, r"\d+\.\d+\.\d+")
                    if body:
                        self.assertIn("error", json.loads(body))
        text = out.getvalue() + err.getvalue()
        for secret in ["127.0.0.1", TOKEN]:
            self.assertNotIn(secret, text)
        self.assert_alive()

    def test_server_header_on_all_error_kinds(self):
        for method, path in [("GET", "/nope"), ("DELETE", "/machines"), ("GET", "/machines")]:
            _, _, _, r = self.request(method, path)
            self.assertEqual(r.getheader("Server"), "zhost")
            self.assertNotIn("Python", "".join(f"{k}{v}" for k, v in r.getheaders()))

    def test_500_secret_not_in_response_or_output(self):
        secret = "SEKRET-seed-phrase-xyz"

        def h(req):
            raise RuntimeError(secret + " " + req.body.decode())

        self.patched(service.route("POST", rf"/boom/(?P<id>[0-9a-f]{{32}})", h))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status, _, data, r = self.request(
                "POST", f"/boom/{ID}?token={secret}", b"BODY-secret-123",
                {"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(status, 500)
        self.assertEqual(json.loads(data), {"error": "internal error"})
        everything = data.decode() + str(r.getheaders()) + out.getvalue() + err.getvalue()
        for s in [secret, "BODY-secret-123", TOKEN, "127.0.0.1", ID]:
            self.assertNotIn(s, everything)

    def test_500_when_result_not_serializable_rolls_back(self):
        def h(req):
            req.conn.execute("INSERT INTO deploy(id, archive, created) VALUES (?, x'00', 0)",
                             ("c" * 32,))
            return 200, {"x": object()}

        self.patched(service.route("GET", r"/t", h))
        with contextlib.redirect_stderr(io.StringIO()):
            status, _, data, _ = self.request("GET", "/t")
        self.assertEqual((status, json.loads(data)), (500, {"error": "internal error"}))
        conn = db.connect(self.db_path)
        n = conn.execute("SELECT COUNT(*) FROM deploy").fetchone()[0]
        conn.close()
        self.assertEqual(n, 0)

    def test_value_error_and_http_error_roll_back(self):
        for exc, want in [(ValueError("nope"), 500), (service.HttpError(400, "nope"), 400)]:
            def h(req, exc=exc):
                req.conn.execute("INSERT INTO deploy(id, archive, created) VALUES (?, x'00', 0)",
                                 ("d" * 32,))
                raise exc

            self.patched(service.route("GET", r"/t", h))
            with contextlib.redirect_stderr(io.StringIO()):
                status, _, _, _ = self.request("GET", "/t")
            self.assertEqual(status, want)
            conn = db.connect(self.db_path)
            n = conn.execute("SELECT COUNT(*) FROM deploy").fetchone()[0]
            conn.close()
            self.assertEqual(n, 0)

    def test_handler_returning_list_and_empty_dict(self):
        self.patched(service.route("GET", r"/l", lambda req: (200, [])),
                     service.route("GET", r"/d", lambda req: (201, {})))
        status, ctype, data, _ = self.request("GET", "/l")
        self.assertEqual((status, ctype, json.loads(data)), (200, "application/json", []))
        status, ctype, data, _ = self.request("GET", "/d")
        self.assertEqual((status, ctype, json.loads(data)), (201, "application/json", {}))

    def test_204_has_no_body_or_content_type_for_post(self):
        self.patched(service.route("POST", r"/n", lambda req: (204, {"ignored": 1})))
        status, ctype, data, r = self.request("POST", "/n", b"{}")
        self.assertEqual((status, ctype, data), (204, None, b""))

    def test_new_connection_per_request(self):
        conns = []

        def h(req):
            conns.append(id(req.conn))
            return 200, {}

        self.patched(service.route("GET", r"/t", h))
        for _ in range(3):
            self.request("GET", "/t")
        conn = None
        # соединение закрыто после запроса
        seen = []
        self.patched(service.route("GET", r"/c", lambda req: (seen.append(req.conn) or (200, {}))))
        self.request("GET", "/c")
        with self.assertRaises(Exception):
            seen[0].execute("SELECT 1")

    def test_committed_write_visible_to_next_request(self):
        def w(req):
            req.conn.execute("INSERT INTO deploy(id, archive, created) VALUES (?, x'00', 0)",
                             ("e" * 32,))
            return 200, {}

        def r_(req):
            return 200, [x["id"] for x in req.conn.execute("SELECT id FROM deploy")]

        self.patched(service.route("POST", r"/w", w), service.route("GET", r"/r", r_))
        self.request("POST", "/w", b"")
        _, _, data, _ = self.request("GET", "/r")
        self.assertEqual(json.loads(data), ["e" * 32])

    # --- параллельность ---
    def test_concurrent_requests(self):
        self.insert_machine()
        counter = []

        def w(req):
            n = json.loads(req.body)["n"]
            req.conn.execute("INSERT INTO deploy(id, archive, created) VALUES (?, x'00', ?)",
                             (f"{n:032x}", n))
            return 200, {}

        self.patched(service.route("GET", r"/agent/jobs",
                                   lambda req: (200, {"m": req.machine["id"]}), auth=True),
                     service.route("POST", r"/w", w))
        errors = []

        def worker(t):
            for i in range(20):
                try:
                    if i % 2:
                        status, _, data, _ = self.request(
                            "GET", "/agent/jobs", headers={"Authorization": f"Bearer {TOKEN}"})
                        ok = status == 200 and json.loads(data) == {"m": "m1"}
                    else:
                        n = t * 100 + i
                        status, _, data, _ = self.request("POST", "/w", json.dumps({"n": n}).encode())
                        ok = status == 200
                    if not ok:
                        errors.append((t, i, status, data[:100]))
                except Exception as e:  # noqa: BLE001
                    errors.append((t, i, repr(e)))

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            threads = [threading.Thread(target=worker, args=(t,)) for t in range(10)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(60)
        self.assertEqual(errors, [])
        conn = db.connect(self.db_path)
        n = conn.execute("SELECT COUNT(*) FROM deploy").fetchone()[0]
        conn.close()
        self.assertEqual(n, 100)
        # ResourceWarning от соединений чужих тестов, собранных сборщиком мусора, не считаем
        self.assertNotIn("internal error", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        self.assertNotIn("connection error", err.getvalue())


class TestHardening(ServiceTest):
    def assert_alive(self):
        status, _, _, _ = self.request("GET", "/machines")
        self.assertEqual(status, 200)

    def test_parallel_writers_are_serialized(self):
        def h(req):
            n = req.conn.execute("SELECT COUNT(*) FROM deploy").fetchone()[0]
            time.sleep(0.2)
            if n == 0:
                req.conn.execute("INSERT INTO deploy(id, archive, created) VALUES (?, x'00', 0)",
                                 ("a" * 32,))
            return 200, {"saw": n}

        self.patched(service.route("POST", r"/once", h))
        results = []
        threads = [threading.Thread(target=lambda: results.append(
            self.request("POST", "/once", b"")[0])) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        self.assertEqual(results, [200, 200])
        conn = db.connect(self.db_path)
        n = conn.execute("SELECT COUNT(*) FROM deploy").fetchone()[0]
        conn.close()
        self.assertEqual(n, 1)

    def test_get_does_not_take_write_lock_but_agent_jobs_does(self):
        self.assertEqual(
            {(r.method, r.pattern.pattern): r.write for r in service.ROUTES}[("GET", "/agent/jobs")],
            True)
        self.assertFalse(service.route("GET", "/x", None).write)
        self.assertTrue(service.route("POST", "/x", None).write)
        self.assertTrue(service.route("GET", "/x", None, write=True).write)

    def test_wallet_routes_do_not_hold_write_lock_and_can_write_later(self):
        flags = {(r.method, r.pattern.pattern): r.write for r in service.ROUTES}
        self.assertFalse(flags[("POST", "/machines")])
        self.assertFalse([w for (m, p), w in flags.items() if p.endswith("/invoices")][0])

        def h(req):  # сеть (кошелёк) была бы здесь, до блокировки
            self.assertFalse(req.conn.in_transaction)
            req.conn.execute("BEGIN IMMEDIATE")
            req.conn.execute("INSERT INTO deploy(id, archive, created) VALUES (?, x'00', 0)",
                             (req.body.decode(),))
            if req.body == b"b" * 32:
                raise service.HttpError(400, "no")
            return 200, {}

        self.patched(service.route("POST", r"/late", h, write=False))
        self.assertEqual(self.request("POST", "/late", b"a" * 32)[0], 200)
        self.assertEqual(self.request("POST", "/late", b"b" * 32)[0], 400)
        conn = db.connect(self.db_path)
        ids = [r[0] for r in conn.execute("SELECT id FROM deploy")]
        conn.close()
        self.assertEqual(ids, ["a" * 32])

    def test_locked_database_503(self):
        def h(req):
            raise sqlite3.OperationalError("database is locked")

        self.patched(service.route("POST", r"/t", h))
        status, _, data, _ = self.request("POST", "/t", b"")
        self.assertEqual((status, json.loads(data)), (503, {"error": "busy"}))

    def test_broken_database_500_without_path(self):
        for kind in ["corrupt", "directory"]:
            with self.subTest(kind=kind):
                for suffix in ["", "-wal", "-shm"]:
                    if os.path.exists(self.db_path + suffix):
                        os.remove(self.db_path + suffix)
                if kind == "corrupt":
                    with open(self.db_path, "wb") as f:
                        f.write(b"this is not a database" * 100)
                else:
                    os.mkdir(self.db_path)
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    status, _, data, _ = self.request("GET", "/machines")
                self.assertEqual((status, json.loads(data)), (500, {"error": "internal error"}))
                self.assertNotIn(self.db_path, err.getvalue())
                self.assertNotIn(os.path.dirname(self.db_path), err.getvalue())
                self.assertIn("Error", err.getvalue())
                if kind == "directory":
                    os.rmdir(self.db_path)

    def test_21mb_body_gets_readable_400(self):
        n = 21 * 1024 * 1024
        status, ctype, data, _ = self.request(
            "POST", "/deploys", stream(n), {"Content-Length": str(n)})
        self.assertEqual((status, json.loads(data)), (400, {"error": "body too large"}))

    def test_connection_limit(self):
        with mock.patch.object(service, "MAX_CONNECTIONS", 2):
            self.stop_server()
            self.start_server()
        held = []
        try:
            for _ in range(2):
                s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
                s.sendall(b"GET /machines HTTP/1.1\r\n")  # заголовки не закончены
                held.append(s)
            time.sleep(0.3)
            extra = socket.create_connection(("127.0.0.1", self.port), timeout=5)
            held.append(extra)
            extra.sendall(b"GET /machines HTTP/1.1\r\n\r\n")
            self.assertEqual(extra.recv(1024), b"")  # закрыто без ответа
            for s in held:
                s.close()
            held.clear()
            deadline = time.monotonic() + 5
            while True:
                try:
                    self.assert_alive()
                    break
                except Exception:
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(0.1)
        finally:
            for s in held:
                s.close()

    def test_request_deadline_closes_slow_body(self):
        self.patched(service.route("POST", r"/t", lambda req: (200, {})),
                     service.route("GET", r"/machines", lambda req: (200, [])))
        with mock.patch.object(service, "REQUEST_DEADLINE", 1):
            s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
            try:
                s.sendall(b"POST /t HTTP/1.1\r\nHost: x\r\nContent-Length: 1000\r\n\r\n")
                started = time.monotonic()
                closed = False
                try:
                    for _ in range(20):
                        s.sendall(b"x")
                        time.sleep(0.2)
                except OSError:
                    closed = True
                if not closed:
                    self.assertEqual(s.recv(1024), b"")
                self.assertLess(time.monotonic() - started, 5)
            finally:
                s.close()
        self.assert_alive()

    def test_upload_slots_busy_503(self):
        self.patched(service.route("POST", r"/t", lambda req: (200, {}),
                                   max_body=service.DEPLOY_BODY))
        for _ in range(service.MAX_UPLOADS):
            self.assertTrue(self.server.uploads.acquire(blocking=False))
        try:
            status, data = self.raw_post(
                "/t", {"Content-Length": str(service.SMALL_BODY + 1)})
            self.assertEqual((status, data), (503, {"error": "busy"}))
            status, _, _, _ = self.request("POST", "/t", b"{}")  # малое тело не считается
            self.assertEqual(status, 200)
        finally:
            for _ in range(service.MAX_UPLOADS):
                self.server.uploads.release()

    def test_http_error_404_and_value_error_secret_500(self):
        secret = "SECRET-seed-123"

        def nf(req):
            raise service.HttpError(404, "no such thing")

        def boom(req):
            int("abc" + secret)

        self.patched(service.route("GET", r"/nf", nf), service.route("GET", r"/boom", boom))
        status, _, data, _ = self.request("GET", "/nf")
        self.assertEqual((status, json.loads(data)), (404, {"error": "no such thing"}))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            status, _, data, _ = self.request("GET", "/boom")
        self.assertEqual((status, json.loads(data)), (500, {"error": "internal error"}))
        self.assertNotIn(secret, err.getvalue())
        self.assertIn("ValueError", err.getvalue())

    def test_absolute_uri_and_bad_authority_400(self):
        for target in [b"http://[/machines", b"http://example.com/machines", b"machines", b"*"]:
            with self.subTest(target=target):
                c = socket.create_connection(("127.0.0.1", self.port), timeout=10)
                try:
                    c.sendall(b"GET " + target + b" HTTP/1.1\r\nHost: x\r\n\r\n")
                    buf = b""
                    while True:
                        chunk = c.recv(4096)
                        if not chunk:
                            break
                        buf += chunk
                finally:
                    c.close()
                head, _, body = buf.partition(b"\r\n\r\n")
                self.assertEqual(int(head.split(b" ", 2)[1]), 400)
                self.assertEqual(json.loads(body), {"error": "bad request"})
        self.assert_alive()

    def test_security_headers_on_all_kinds(self):
        self.patched(service.route("GET", r"/ok", lambda req: (200, {})),
                     service.route("GET", r"/none", lambda req: (204, None)))
        for path in ["/ok", "/none", "/missing"]:
            _, _, _, r = self.request("GET", path)
            self.assertEqual(r.getheader("Cache-Control"), "no-store")
            self.assertEqual(r.getheader("X-Content-Type-Options"), "nosniff")
        _, _, _, r = self.request("DELETE", "/machines")
        self.assertEqual(r.getheader("Cache-Control"), "no-store")

    def test_request_now_from_clock(self):
        seen = []
        self.patched(service.route("GET", r"/t", lambda req: (seen.append(req.now) or (200, {}))))
        self.request("GET", "/t")
        self.assertIsInstance(seen[0], int)  # часы по умолчанию
        self.assertLess(abs(seen[0] - time.time()), 5)
        self.server.clock = lambda: 1234567890
        self.request("GET", "/t")
        self.assertEqual(seen[1], 1234567890)

    def test_500_stderr_has_frames_but_no_message(self):
        def h(req):
            raise RuntimeError("the-exception-text")

        self.patched(service.route("GET", r"/boom", h))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.request("GET", "/boom")
        text = err.getvalue()
        self.assertRegex(text, r"test_service\.py:\d+ h")
        self.assertIn("/boom", text)
        self.assertNotIn("the-exception-text", text)
        self.assertNotIn("raise RuntimeError", text)

    def test_wal_enabled(self):
        conn = db.connect(self.db_path)
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        conn.close()
        self.assertEqual(mode, "wal")


class TestCommandLine(unittest.TestCase):
    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def start(self, *args, wallet_env=None):
        env = {k: v for k, v in os.environ.items() if k != "ZHOST_WALLET"}
        if wallet_env:
            env["ZHOST_WALLET"] = wallet_env
        return subprocess.Popen(
            [sys.executable, "-m", "zhost.service", *args], cwd=self.ROOT, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def test_runs_from_command_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            dbfile = os.path.join(tmp, "d", "x.db")
            p = self.start("--db", dbfile, "--port", "0", "--wallet", "http://w.invalid")
            try:
                line = p.stdout.readline()
                m = re.fullmatch(r"listening on 127\.0\.0\.1:(\d+)\n", line)
                self.assertIsNotNone(m, line)
                c = http.client.HTTPConnection("127.0.0.1", int(m.group(1)), timeout=10)
                c.request("GET", "/machines")
                self.assertEqual(c.getresponse().status, 200)
                c.close()
                self.assertEqual(os.stat(os.path.dirname(dbfile)).st_mode & 0o777, 0o700)
            finally:
                p.terminate()
                try:
                    out, err = p.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    p.kill()
                    out, err = p.communicate()
            self.assertNotIn("Traceback", err)
            self.assertNotIn("127.0.0.1", err)

    def test_wallet_is_required(self):
        # без --wallet и без ZHOST_WALLET в окружении
        p = self.start("--port", "0")
        out, err = p.communicate(timeout=20)
        self.assertEqual(p.returncode, 2)
        self.assertIn("--wallet", err)

    def test_wallet_from_environment(self):
        secret = "http://wallet-secret.invalid:9"
        with tempfile.TemporaryDirectory() as tmp:
            p = self.start("--db", os.path.join(tmp, "x.db"), "--port", "0", wallet_env=secret)
            try:
                line = p.stdout.readline()
                self.assertRegex(line, r"listening on 127\.0\.0\.1:\d+\n")
            finally:
                p.terminate()
                try:
                    out, err = p.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    p.kill()
                    out, err = p.communicate()
            self.assertNotIn(secret, line + out + err)

    def test_make_server_uses_existing_dir_and_relative_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                server = service.make_server("only.db", "127.0.0.1", 0, "http://w")
                server.server_close()
                self.assertTrue(os.path.exists(os.path.join(tmp, "only.db")))
            finally:
                os.chdir(cwd)


class FakeWallet:
    def __init__(self):
        self.created = []
        self.n = 0
        self.fail = False

    def create_watch_account(self, name, viewing_key):
        if self.fail:
            raise WalletError("secret viewing key text")
        self.created.append((name, viewing_key))

    def new_address(self, name):
        if self.fail:
            raise WalletError("secret")
        self.n += 1
        return f"u1addr{self.n}"


GZ = b"\x1f\x8b" + b"archive"
REG = {"price_zat_hour": 3600, "base_url": "http://10.0.0.1", "cpus": 2, "mem_mb": 512,
       "gpu": False, "viewing_key": "uview-secret"}


class TestHandlers(ServiceTest):
    def setUp(self):
        super().setUp()
        self.wallet = FakeWallet()
        self.server.settings["wallet"] = self.wallet

    def call(self, method, path, data=None, token=None, raw=None):
        h = {"Authorization": f"Bearer {token}"} if token else {}
        body = raw if raw is not None else (None if data is None else json.dumps(data).encode())
        status, ctype, payload, _ = self.request(method, path, body, h)
        if ctype == "application/json":
            payload = json.loads(payload)
        return status, payload

    def register(self, **over):
        status, data = self.call("POST", "/machines", {**REG, **over})
        self.assertEqual(status, 201, data)
        return data["machine_id"], data["token"]

    def seen(self, machine_id, token):
        self.assertEqual(self.call("GET", "/agent/jobs", token=token)[0], 200)

    def deploy(self, minutes=60):
        status, data = self.call("POST", f"/deploys?minutes={minutes}", raw=GZ)
        self.assertEqual(status, 201, data)
        return data["deploy_id"]

    def set_replica(self, token, deploy_id, state, **extra):
        return self.call("POST", f"/agent/replicas/{deploy_id}", {"state": state, **extra}, token)

    def test_register_and_list(self):
        mid, token = self.register()
        self.assertEqual(self.wallet.created, [(mid, "uview-secret")])
        self.assertEqual(len(mid), 32)
        conn = db.connect(self.db_path)
        dump = repr([tuple(r) for r in conn.execute("SELECT * FROM machine")])
        conn.close()
        self.assertNotIn("uview-secret", dump)
        self.assertNotIn(token, dump)
        status, listed = self.call("GET", "/machines")
        self.assertEqual(listed, [{"id": mid, "price_zat_hour": 3600, "cpus": 2, "mem_mb": 512,
                                   "gpu": 0, "gpu_power": 0, "online": False}])
        self.seen(mid, token)  # токен работает и отмечает машину в сети
        self.assertTrue(self.call("GET", "/machines")[1][0]["online"])

    def test_register_price_ceiling(self):
        self.register(price_zat_hour=service.MAX_PRICE)
        status, _ = self.call("POST", "/machines", {**REG, "price_zat_hour": service.MAX_PRICE + 1})
        self.assertEqual(status, 400)

    def test_register_secret(self):
        self.server.settings["register_secret"] = "s3cret"
        for extra in ({}, {"secret": "wrong"}, {"secret": 5}):
            with self.subTest(extra=extra):
                status, data = self.call("POST", "/machines", {**REG, **extra})
                self.assertEqual((status, data), (403, {"error": "forbidden"}))
        self.assertEqual(self.wallet.created, [])
        status, _ = self.call("POST", "/machines", {**REG, "secret": "s3cret"})
        self.assertEqual(status, 201)
        conn = db.connect(self.db_path)
        dump = repr([tuple(r) for r in conn.execute("SELECT * FROM machine")])
        conn.close()
        self.assertNotIn("s3cret", dump)

    def test_register_without_secret_setting_is_open(self):
        self.assertNotIn("register_secret", self.server.settings)
        self.assertEqual(self.call("POST", "/machines", {**REG, "secret": "any"})[0], 201)

    def test_register_machine_limit(self):
        for _ in range(service.MAX_MACHINES):
            self.register()
        status, data = self.call("POST", "/machines", REG)
        self.assertEqual((status, data), (400, {"error": "too many machines"}))

    def test_register_validation_and_wallet_failure(self):
        for over in [{"price_zat_hour": 0}, {"price_zat_hour": True}, {"base_url": "ftp://x"},
                     {"base_url": "http://" + "a" * 260}, {"cpus": 0}, {"mem_mb": 1.5},
                     {"gpu": 2}, {"viewing_key": ""}, {"viewing_key": 5}]:
            with self.subTest(over=over):
                self.assertEqual(self.call("POST", "/machines", {**REG, **over})[0], 400)
        self.assertEqual(self.wallet.created, [])
        self.wallet.fail = True
        status, data = self.call("POST", "/machines", REG)
        self.assertEqual((status, data), (503, {"error": "wallet unavailable"}))
        self.assertEqual(self.call("GET", "/machines")[1], [])

    def test_deploy_without_machines_online_is_400(self):
        self.register()  # зарегистрирована, но опроса не было
        status, data = self.call("POST", "/deploys?minutes=60", raw=GZ)
        self.assertEqual(status, 400)

    def test_deploy_validation(self):
        mid, token = self.register()
        self.seen(mid, token)
        for q, body in [("minutes=0", GZ), ("minutes=10081", GZ), ("minutes=x", GZ), ("", GZ),
                        ("minutes=5&port=0", GZ), ("minutes=5&port=70000", GZ),
                        ("minutes=5", b"plain"), ("minutes=5", b"")]:
            with self.subTest(q=q, body=body):
                self.assertEqual(self.call("POST", f"/deploys?{q}", raw=body)[0], 400)

    def test_deploy_flow_status_invoice_and_agent(self):
        mid, token = self.register()
        self.seen(mid, token)
        did = self.deploy(minutes=90)
        status, st = self.call("GET", f"/deploys/{did}")
        self.assertEqual(status, 200)
        self.assertEqual(st["replicas"], [{"machine_id": mid, "state": "assigned", "url": None,
                                           "paid_until": 0, "error": None, "available": None}])
        self.assertIsNone(st["invoice"])
        self.assertEqual(self.call("GET", "/agent/jobs", token=token)[1],
                         [{"deploy_id": did, "port": 8080, "state": "assigned", "paid_until": 0}])
        status, body = self.call("GET", f"/agent/deploys/{did}/archive", token=token)
        self.assertEqual((status, body), (200, GZ))
        # счёт появляется после сборки (фоновый шаг)
        self.assertEqual(self.set_replica(token, did, "building")[0], 204)
        self.assertEqual(self.set_replica(token, did, "building")[0], 204)  # повтор допустим
        self.assertEqual(self.set_replica(token, did, "ready", host_port=20001, error="x" * 5000)[0], 204)
        service.make_invoices(self.db_path, self.wallet, 5000)
        st = self.call("GET", f"/deploys/{did}")[1]
        self.assertEqual(st["replicas"][0]["url"], "http://10.0.0.1:20001")
        self.assertEqual(len(st["replicas"][0]["error"]), 4096)
        inv = st["invoice"]
        self.assertEqual((inv["minutes"], inv["expires"]), (90, 5000 + 1800))
        self.assertEqual(inv["lines"], [{"machine_id": mid, "address": "u1addr1",
                                         "amount_zat": 5400, "received_zat": 0}])

    def test_replica_transitions_and_paid_guard(self):
        mid, token = self.register()
        self.seen(mid, token)
        did = self.deploy()
        self.assertEqual(self.set_replica(token, did, "ready")[0], 409)     # через building
        self.assertEqual(self.set_replica(token, did, "assigned")[0], 400)  # не от агента
        self.assertEqual(self.set_replica(token, did, "building")[0], 204)
        self.assertEqual(self.set_replica(token, did, "ready")[0], 204)
        self.assertEqual(self.set_replica(token, did, "running")[0], 409)   # не оплачено
        conn = db.connect(self.db_path)
        with conn:
            conn.execute("UPDATE replica SET paid_until = ?", (int(time.time()) + 600,))
        conn.close()
        self.assertEqual(self.set_replica(token, did, "running")[0], 204)
        self.assertEqual(self.set_replica(token, did, "ready")[0], 409)
        self.assertEqual(self.set_replica(token, did, "stopped")[0], 204)
        self.assertEqual(self.set_replica(token, did, "running")[0], 204)   # stopped -> running
        self.assertEqual(self.set_replica(token, "0" * 32, "building")[0], 404)

    def test_agent_cannot_see_foreign_deploy(self):
        mid, token = self.register()
        self.seen(mid, token)
        did = self.deploy()
        _, other = self.register()  # без опроса: копии нет
        self.assertEqual(self.call("GET", f"/agent/deploys/{did}/archive", token=other)[0], 404)
        self.assertEqual(self.set_replica(other, did, "building")[0], 404)
        self.assertEqual(self.call("GET", "/agent/jobs", token=other)[1], [])

    def test_extend_invoice(self):
        mid, token = self.register()
        self.seen(mid, token)
        did = self.deploy()
        path = f"/deploys/{did}/invoices"
        self.assertEqual(self.call("POST", path, {"minutes": 30})[0], 400)  # копия ещё assigned
        self.set_replica(token, did, "building")
        self.set_replica(token, did, "ready")
        self.assertEqual(self.call("POST", path, {"minutes": 0})[0], 400)
        self.assertEqual(self.call("POST", f"/deploys/{'1' * 32}/invoices", {"minutes": 5})[0], 404)
        self.wallet.fail = True
        self.assertEqual(self.call("POST", path, {"minutes": 30}), (503, {"error": "wallet unavailable"}))
        self.wallet.fail = False
        status, data = self.call("POST", path, {"minutes": 30})
        self.assertEqual(status, 201)
        inv = data["invoice"]
        self.assertEqual(inv["minutes"], 30)
        self.assertEqual([(x["machine_id"], x["amount_zat"]) for x in inv["lines"]], [(mid, 1800)])
        self.assertEqual(self.call("GET", f"/deploys/{did}")[1]["invoice"], inv)



class TestApp(ServiceTest):
    """T019: единый адрес /app/{id}."""

    def setUp(self):
        super().setUp()
        self.did = "ab" * 16
        now = int(time.time())
        conn = db.connect(self.db_path)
        with conn:
            for m, url in (("m1", "http://10.0.0.1"), ("m2", "http://10.0.0.2")):
                conn.execute(
                    "INSERT INTO machine(id, token_hash, price_zat_hour, base_url, cpus, mem_mb,"
                    " wallet_account) VALUES (?, ?, 100, ?, 2, 1024, 1)",
                    (m, service.token_hash(m), url))
            conn.execute("INSERT INTO deploy(id, archive, created) VALUES (?, x'1f8b', ?)",
                         (self.did, now))
        conn.close()
        self.now = now

    def replica(self, machine, state="running", port=20001, checks=()):
        conn = db.connect(self.db_path)
        with conn:
            conn.execute("INSERT INTO replica(deploy_id, machine_id, state, host_port)"
                         " VALUES (?, ?, ?, ?)", (self.did, machine, state, port))
            for i, ok in enumerate(checks):
                conn.execute("INSERT INTO checks(deploy_id, machine_id, ts, ok) VALUES (?, ?, ?, ?)",
                             (self.did, machine, self.now + i, ok))
        conn.close()

    def get(self):
        status, _, data, r = self.request("GET", f"/app/{self.did}")
        return status, json.loads(data), r.getheader("Location")

    def test_redirect_to_live_replica(self):
        self.replica("m1", checks=[1])
        status, _, loc = self.get()
        self.assertEqual((status, loc), (302, "http://10.0.0.1:20001/"))

    def test_skips_replica_with_failed_last_check_or_not_running(self):
        self.replica("m1", port=20001, checks=[1, 0])  # последняя проверка неуспешна
        self.replica("m2", port=20002, checks=[0, 1])  # последняя успешна
        for _ in range(3):
            self.assertEqual(self.get()[2], "http://10.0.0.2:20002/")

    def test_503_when_no_replica(self):
        self.assertEqual(self.get()[:2], (503, {"error": "no replica available"}))
        self.replica("m1", checks=[0])
        self.replica("m2", state="stopped", checks=[1])
        status, body, loc = self.get()
        self.assertEqual((status, body, loc), (503, {"error": "no replica available"}, None))

    def test_no_check_yet_is_not_available(self):
        self.replica("m1")
        self.assertEqual(self.get()[0], 503)

    def test_404_unknown_and_bad_id(self):
        self.assertEqual(self.request("GET", f"/app/{'1' * 32}")[0], 404)
        self.assertEqual(self.request("GET", "/app/zz")[0], 404)

    def test_location_has_no_line_breaks(self):
        self.replica("m1", checks=[1])
        _, _, _, r = self.request("GET", f"/app/{self.did}?x=%0d%0aSet-Cookie:a")
        loc = r.getheader("Location")
        self.assertEqual(loc, "http://10.0.0.1:20001/")
        self.assertFalse(set(loc) & set("\r\n"))
        self.assertIsNone(r.getheader("Set-Cookie"))


class JobWallet:
    def __init__(self):
        self.n = 0
        self.fail = False
        self.entries = {}

    def create_watch_account(self, name, viewing_key):
        pass

    def new_address(self, name):
        if self.fail:
            raise WalletError("secret")
        self.n += 1
        return f"u1job{self.n}"

    def incoming(self, name):
        return list(self.entries.get(name, []))

    def pay(self, name, address, amount, memo):
        self.entries.setdefault(name, []).append(
            {"txid": "%064x" % (len(self.entries.get(name, [])) + 1), "output_index": 0,
             "address": address, "amount_zat": amount, "memo": memo, "confirmations": 1})


class TestJobs(ServiceTest):
    """T020: разовые задачи на GPU."""

    def setUp(self):
        super().setUp()
        self.wallet = JobWallet()
        self.server.settings["wallet"] = self.wallet

    def call(self, method, path, data=None, token=None, raw=None):
        h = {"Authorization": f"Bearer {token}"} if token else {}
        body = raw if raw is not None else (None if data is None else json.dumps(data).encode())
        status, ctype, payload, _ = self.request(method, path, body, h)
        if ctype == "application/json":
            payload = json.loads(payload)
        return status, payload

    def register(self, price=3600, **over):
        data = {"price_zat_hour": price, "base_url": "http://10.0.0.1", "cpus": 2, "mem_mb": 512,
                "gpu": 1, "viewing_key": "uview-secret", **over}
        status, res = self.call("POST", "/machines", data)
        self.assertEqual(status, 201, res)
        self.assertEqual(self.call("GET", "/agent/jobs", token=res["token"])[0], 200)
        return res["machine_id"], res["token"]

    def create(self, seconds=None):
        q = "" if seconds is None else f"?max_seconds={seconds}"
        return self.call("POST", "/jobs" + q, raw=b"\x1f\x8bjob")

    def report(self, token, job_id, state, **extra):
        return self.call("POST", f"/agent/gpu-jobs/{job_id}", {"state": state, **extra}, token)

    def finished(self, price=3600, power=2, seconds=100, output="result 42"):
        mid, token = self.register(price, gpu_power=power)
        status, data = self.create()
        self.assertEqual(status, 201, data)
        job = data["job_id"]
        self.assertEqual(self.report(token, job, "running")[0], 204)
        self.assertEqual(self.report(token, job, "done", seconds=seconds, output=output)[0], 204)
        return mid, token, job

    def test_register_gpu_power(self):
        for over, want in (({}, 1), ({"gpu_power": 7}, 7), ({"gpu": 0, "gpu_power": 5}, 0),
                           ({"gpu": 0}, 0)):
            with self.subTest(over=over):
                mid, _ = self.register(**over)
                got = {m["id"]: m for m in self.call("GET", "/machines")[1]}[mid]["gpu_power"]
                self.assertEqual(got, want)
        for bad in (0, 1025, -1, 1.5, True, "3"):
            with self.subTest(bad=bad):
                status, _ = self.call("POST", "/machines", {
                    "price_zat_hour": 1, "base_url": "http://h", "cpus": 1, "mem_mb": 1,
                    "gpu": 1, "gpu_power": bad, "viewing_key": "k"})
                self.assertEqual(status, 400)

    def test_no_gpu_machines_is_400(self):
        mid, token = self.register(gpu=0)
        self.assertEqual(self.create(), (400, {"error": "no gpu machines online"}))
        self.assertEqual(self.call("GET", "/agent/gpu-jobs", token=token), (200, []))

    def test_create_validation(self):
        self.register()
        for q in ("0", "301", "x", "-1"):
            with self.subTest(q=q):
                self.assertEqual(self.create(q)[0], 400)
        self.assertEqual(self.call("POST", "/jobs", raw=b"notgzip")[0], 400)

    def test_cheapest_machine_chosen_without_replicas_and_invoice(self):
        self.register(price=3600, gpu_power=10)   # 36000
        cheap, token = self.register(price=5000, gpu_power=2)  # 10000
        self.register(price=1, gpu=0)
        status, data = self.create()
        job = data["job_id"]
        st = self.call("GET", f"/jobs/{job}")[1]
        self.assertEqual((st["state"], st["machine_id"], st["power"], st["price_zat_hour"]),
                         ("queued", cheap, 2, 5000))
        self.assertEqual((st["cost_zat"], st["invoice"], st["output"]), (None, None, None))
        conn = db.connect(self.db_path)
        counts = [conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                  for t in ("replica", "invoice", "invoice_line")]
        conn.close()
        self.assertEqual(counts, [0, 0, 0])
        service.make_invoices(self.db_path, self.wallet, 1000)
        self.assertEqual(self.wallet.n, 0)
        self.assertEqual(self.call("GET", "/agent/gpu-jobs", token=token)[1],
                         [{"job_id": job, "max_seconds": 120}])
        self.assertEqual(self.call("GET", "/agent/jobs", token=token)[1], [])

    def test_agent_report_transitions(self):
        mid, token = self.register()
        job = self.create(30)[1]["job_id"]
        self.assertEqual(self.report(token, job, "bogus")[0], 400)
        self.assertEqual(self.report(token, job, "done", seconds=5)[0], 204)  # queued -> done
        self.assertEqual(self.report(token, job, "running")[0], 409)
        self.assertEqual(self.report(token, job, "failed", output="x")[0], 409)
        job2 = self.create(30)[1]["job_id"]
        self.assertEqual(self.report(token, job2, "running")[0], 204)
        self.assertEqual(self.report(token, job2, "running")[0], 409)
        self.assertEqual(self.report(token, job2, "done", seconds=0)[0], 400)
        self.assertEqual(self.report(token, job2, "done", seconds=91)[0], 400)  # > max + 60
        self.assertEqual(self.report(token, job2, "done", seconds=90.0)[0], 400)
        self.assertEqual(self.report(token, job2, "done", seconds=90, output=5)[0], 400)
        self.assertEqual(self.report(token, job2, "failed", output="timeout")[0], 204)
        st = self.call("GET", f"/jobs/{job2}")[1]
        self.assertEqual((st["state"], st["output"], st["cost_zat"]), ("failed", "timeout", None))
        self.assertEqual(self.call("GET", "/agent/gpu-jobs", token=token)[1], [])

    def test_output_truncated_and_nul_removed(self):
        mid, token = self.register()
        job = self.create()[1]["job_id"]
        self.report(token, job, "running")
        text = "a\x00" + "я" * 70000
        self.assertEqual(self.report(token, job, "done", seconds=1, output=text)[0], 204)
        conn = db.connect(self.db_path)
        out = conn.execute("SELECT output FROM job").fetchone()[0]
        conn.close()
        self.assertLessEqual(len(out.encode()), service.MAX_OUTPUT)
        self.assertNotIn("\x00", out)
        self.assertTrue(out.startswith("aя"))

    def test_other_machine_cannot_report_or_download(self):
        mid, token = self.register()
        _, other = self.register(price=9999)  # дороже: задача уйдёт на первую
        job = self.create()[1]["job_id"]
        self.assertEqual(self.call("GET", f"/agent/deploys/{job}/archive", token=token)[0], 200)
        self.assertEqual(self.call("GET", f"/agent/deploys/{job}/archive", token=other)[0], 404)
        self.assertEqual(self.report(other, job, "running")[0], 404)
        self.assertEqual(self.report(other, job, "failed", output="x")[0], 404)
        self.assertEqual(self.call("GET", "/agent/gpu-jobs", token=other)[1], [])
        self.assertEqual(self.call("GET", f"/jobs/{job}")[1]["state"], "queued")
        self.assertEqual(self.call("POST", f"/agent/gpu-jobs/{job}", {"state": "running"})[0], 401)

    def test_cost_invoice_once_and_output_after_payment(self):
        mid, token, job = self.finished(price=3600, power=2, seconds=100)
        cost = 2 * 100 * 3600 // 3600
        st = self.call("GET", f"/jobs/{job}")[1]
        self.assertEqual((st["state"], st["cost_zat"], st["seconds"], st["invoice"], st["output"]),
                         ("done", cost, 100, None, None))
        service.make_job_invoices(self.db_path, self.wallet, 5000)
        service.make_job_invoices(self.db_path, self.wallet, 5001)  # повтор: тот же счёт
        self.assertEqual(self.wallet.n, 1)
        st = self.call("GET", f"/jobs/{job}")[1]
        inv = st["invoice"]
        self.assertEqual((inv["minutes"], inv["expires"]), (1, 5000 + service.INVOICE_TTL))
        self.assertEqual([(l["machine_id"], l["amount_zat"], l["received_zat"]) for l in inv["lines"]],
                         [(mid, cost, 0)])
        self.assertIsNone(st["output"])
        addr = inv["lines"][0]["address"]
        self.wallet.pay(mid, addr, cost - 1, job)  # недоплата
        service.check_payments(self.db_path, self.wallet, 5010)
        st = self.call("GET", f"/jobs/{job}")[1]
        self.assertEqual((st["invoice"]["lines"][0]["received_zat"], st["output"]), (cost - 1, None))
        self.wallet.pay(mid, addr, 1, "f" * 32)  # чужое memo не засчитывается
        service.check_payments(self.db_path, self.wallet, 5011)
        self.assertIsNone(self.call("GET", f"/jobs/{job}")[1]["output"])
        self.wallet.pay(mid, addr, 1, job)
        service.check_payments(self.db_path, self.wallet, 5012)
        st = self.call("GET", f"/jobs/{job}")[1]
        self.assertEqual((st["invoice"]["lines"][0]["received_zat"], st["output"]), (cost, "result 42"))
        conn = db.connect(self.db_path)
        self.assertEqual(conn.execute("SELECT count(*) FROM replica").fetchone()[0], 0)
        conn.close()

    def test_cost_rounds_up(self):
        mid, token, job = self.finished(price=1000, power=1, seconds=1)
        service.make_job_invoices(self.db_path, self.wallet, 5000)
        st = self.call("GET", f"/jobs/{job}")[1]
        self.assertEqual((st["cost_zat"], st["invoice"]["lines"][0]["amount_zat"]), (1, 1))

    def test_wallet_failure_retries_later(self):
        mid, token, job = self.finished()
        self.wallet.fail = True
        service.make_job_invoices(self.db_path, self.wallet, 5000)
        self.assertIsNone(self.call("GET", f"/jobs/{job}")[1]["invoice"])
        self.wallet.fail = False
        service.make_job_invoices(self.db_path, self.wallet, 5001)
        self.assertIsNotNone(self.call("GET", f"/jobs/{job}")[1]["invoice"])

    def test_failed_job_has_no_invoice(self):
        mid, token = self.register()
        job = self.create()[1]["job_id"]
        self.report(token, job, "failed", output="build error")
        service.make_job_invoices(self.db_path, self.wallet, 5000)
        st = self.call("GET", f"/jobs/{job}")[1]
        self.assertEqual((st["state"], st["output"], st["invoice"]), ("failed", "build error", None))

    def test_unknown_job_404(self):
        self.assertEqual(self.call("GET", f"/jobs/{'1' * 32}")[0], 404)


if __name__ == "__main__":
    unittest.main()
