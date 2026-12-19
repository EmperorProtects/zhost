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

    def test_every_path_is_501_stub(self):
        self.insert_machine()
        for method, path, auth in ALL_PATHS:
            with self.subTest(method=method, path=path):
                headers = {"Authorization": f"Bearer {TOKEN}"} if auth else {}
                body = b"{}" if method == "POST" else None
                status, ctype, data, _ = self.request(method, path, body, headers)
                self.assertEqual(status, 501)
                self.assertEqual(ctype, "application/json")
                self.assertEqual(json.loads(data), {"error": "not implemented"})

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
        self.assertEqual(status, 501)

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
        self.assertEqual(status, 501)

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
        self.assertIn(status, (404, 501))
        status, _, _, _ = self.request("GET", "//evil.example/machines")
        self.assertEqual(status, 404)

    def test_query_and_fragment_do_not_change_route(self):
        for path in ["/machines?", "/machines?a=1&a=2", "/machines#frag", "/machines?x=1#f",
                     f"/deploys/{ID}?%00=%ff"]:
            with self.subTest(path=path):
                status, _, _, _ = self.request("GET", path)
                self.assertEqual(status, 501)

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
        self.assertEqual(status, 501)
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
        self.assertEqual(status, 501)

    def test_deploy_limits_values(self):
        self.assertEqual(service.SMALL_BODY, 64 * 1024)
        self.assertEqual(service.DEPLOY_BODY, 20 * 1024 * 1024)
        limits = {(r.method, r.pattern.pattern): r.max_body for r in service.ROUTES}
        for (m, pat), mb in limits.items():
            self.assertEqual(mb, service.DEPLOY_BODY if (m, pat) == ("POST", "/deploys")
                             else service.SMALL_BODY)

    def test_413_for_every_post_path(self):
        self.insert_machine()
        for method, path, auth in ALL_PATHS:
            if method != "POST" or path == "/deploys":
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
        self.assertEqual(status, 501)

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
        self.assertEqual(status, 501)

    def test_auth_checked_before_body_and_on_unknown_machine_table(self):
        # пустая таблица машин: любой токен -> 401, а не 500
        status, _, data, _ = self.request("GET", "/agent/jobs", headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(status, 401)
        status, data = self.raw_post(f"/agent/replicas/{ID}", {"Content-Length": "999999999"})
        self.assertEqual(status, 401)

    def test_customer_paths_ignore_token(self):
        status, _, _, _ = self.request("GET", "/machines", headers={"Authorization": "garbage"})
        self.assertEqual(status, 501)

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
        self.assertEqual(status, 501)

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
                     service.route("GET", r"/machines", lambda req: (501, {})))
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
                self.assertEqual(c.getresponse().status, 501)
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


if __name__ == "__main__":
    unittest.main()
