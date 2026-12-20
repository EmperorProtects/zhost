"""TLS сервиса, SOCKS5 (Tor) у клиента и агента, добивка транзакции в pay."""
import contextlib
import io
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from zhost import cli, db, net, service


class Hello(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *a):
        pass


def serve(server):
    t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    t.start()
    return t


class FakeSocks:
    """SOCKS5 без пароля: запоминает, куда просили, и соединяет с заданным портом на 127.0.0.1."""

    def __init__(self, port, reply=b"\x00"):
        self.port, self.reply, self.asked = port, reply, []
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.addr = self.sock.getsockname()
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.one, args=(c,), daemon=True).start()

    def one(self, c):
        with c:
            c.settimeout(5)
            if c.recv(3) != b"\x05\x01\x00":
                return
            c.sendall(b"\x05\x00")
            head = c.recv(5)
            name = c.recv(head[4])
            port = int.from_bytes(c.recv(2), "big")
            self.asked.append((head[:4], name, port))
            c.sendall(b"\x05" + self.reply + b"\x00\x01" + bytes(6))
            if self.reply != b"\x00":
                return
            with socket.create_connection(("127.0.0.1", self.port), 5) as up:
                def pump(a, b):
                    try:
                        while True:
                            d = a.recv(65536)
                            if not d:
                                break
                            b.sendall(d)
                    except OSError:
                        pass
                    with contextlib.suppress(OSError):
                        b.shutdown(socket.SHUT_WR)
                t = threading.Thread(target=pump, args=(up, c), daemon=True)
                t.start()
                pump(c, up)
                t.join(5)


class TestSocks(unittest.TestCase):
    def setUp(self):
        self.web = HTTPServer(("127.0.0.1", 0), Hello)
        serve(self.web)
        self.addCleanup(self.web.server_close)
        self.addCleanup(self.web.shutdown)
        self.socks = FakeSocks(self.web.server_port)
        self.addCleanup(self.socks.sock.close)

    def env(self, **kw):
        p = mock.patch.dict(os.environ, kw)
        p.start()
        self.addCleanup(p.stop)

    def test_name_goes_to_proxy_unresolved(self):
        self.env(ZHOST_PROXY="socks5h://127.0.0.1:%d" % self.socks.addr[1])
        # имя не существует в DNS: ответ возможен только если его разрешал прокси
        with net.opener().open("http://zhostexample.onion:8090/x", timeout=5) as r:
            self.assertEqual(r.read(), b"ok")
        self.assertEqual(self.socks.asked, [(b"\x05\x01\x00\x03", b"zhostexample.onion", 8090)])

    def test_refused_by_proxy_is_an_error_not_a_direct_connection(self):
        self.socks.reply = b"\x05"
        self.env(ZHOST_PROXY="socks5h://127.0.0.1:%d" % self.socks.addr[1])
        with self.assertRaises(urllib.error.URLError):
            net.opener().open("http://127.0.0.1:%d/x" % self.web.server_port, timeout=5)
        self.assertEqual(len(self.socks.asked), 1)

    def test_bad_proxy_value_never_falls_back_to_direct(self):
        for bad in ("http://127.0.0.1:9050", "socks5h://127.0.0.1", "127.0.0.1:9050",
                    "socks5h://u:p@127.0.0.1:9050"):
            self.env(ZHOST_PROXY=bad)
            with self.assertRaises(ValueError):
                net.opener()

    def test_cli_and_agent_go_through_proxy(self):
        from zhost import agent
        self.env(ZHOST_PROXY="socks5h://127.0.0.1:%d" % self.socks.addr[1],
                 ZHOST_SERVICE="http://zhostexample.onion")
        with self.assertRaises(cli.CliError):  # ответ "ok" не JSON, но запрос дошёл через прокси
            cli._request("GET", "/machines")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        a = agent.Agent(os.path.join(tmp.name, "s.json"), "http://zhostexample.onion")
        self.assertEqual(a._http("GET", "/agent/jobs"), b"ok")
        self.assertEqual([x[1] for x in self.socks.asked], [b"zhostexample.onion"] * 2)

    def test_redirect_is_not_followed_and_only_http_schemes_exist(self):
        class Redirect(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", "ftp://127.0.0.1:1/x")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass
        web = HTTPServer(("127.0.0.1", 0), Redirect)
        serve(web)
        self.addCleanup(web.server_close)
        self.addCleanup(web.shutdown)
        with self.assertRaises(urllib.error.HTTPError) as e:
            net.opener().open("http://127.0.0.1:%d/x" % web.server_port, timeout=5)
        self.assertEqual(e.exception.code, 302)
        e.exception.close()
        for url in ("ftp://127.0.0.1:1/x", "file:///etc/hostname", "data:,x"):
            with self.assertRaises(urllib.error.URLError):
                net.opener().open(url, timeout=5)

    def test_cli_reports_bad_proxy(self):
        self.env(ZHOST_PROXY="tor", ZHOST_SERVICE="http://127.0.0.1:%d" % self.web.server_port)
        with self.assertRaises(cli.CliError) as e:
            cli._request("GET", "/machines")
        self.assertIn("ZHOST_PROXY", str(e.exception))


@unittest.skipUnless(shutil.which("openssl"), "нет openssl, сертификат сделать нечем")
class TestTls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cert = os.path.join(cls.tmp.name, "c.pem")
        cls.key = os.path.join(cls.tmp.name, "k.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", cls.key,
                        "-out", cls.cert, "-days", "2", "-subj", "/CN=zhost",
                        "-addext", "subjectAltName=IP:127.0.0.1"],
                       check=True, capture_output=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.server = service.make_server(os.path.join(self.tmp.name, self.id() + ".db"),
                                          "127.0.0.1", 0, "http://wallet.invalid",
                                          tls_cert=self.cert, tls_key=self.key)
        t = serve(self.server)
        self.addCleanup(t.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = "https://127.0.0.1:%d" % self.server.server_address[1]
        p = mock.patch.dict(os.environ, {"ZHOST_SERVICE": self.url, "ZHOST_CA": self.cert})
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("ZHOST_PROXY", None)

    def test_client_with_ca_gets_answer(self):
        with net.opener().open(self.url + "/machines", timeout=5) as r:
            self.assertEqual(r.read(), b"[]")

    def test_client_without_ca_refuses_unknown_certificate(self):
        os.environ.pop("ZHOST_CA")
        with self.assertRaises(cli.CliError):
            cli._request("GET", "/deploys/" + "a" * 32)

    def test_plain_http_gets_nothing(self):
        with self.assertRaises((urllib.error.URLError, OSError)):
            urllib.request.urlopen("http://127.0.0.1:%d/machines" % self.server.server_address[1],
                                   timeout=5)

    def test_silent_connection_does_not_block_others(self):
        idle = socket.create_connection(("127.0.0.1", self.server.server_address[1]), 5)
        self.addCleanup(idle.close)  # соединился и молчит: рукопожатия нет
        with net.opener().open(self.url + "/machines", timeout=5) as r:
            self.assertEqual(r.status, 200)

    def test_tls_through_socks(self):
        socks = FakeSocks(self.server.server_address[1])
        self.addCleanup(socks.sock.close)
        os.environ["ZHOST_PROXY"] = "socks5h://127.0.0.1:%d" % socks.addr[1]
        with net.opener().open(self.url + "/machines", timeout=5) as r:
            self.assertEqual(r.read(), b"[]")
        self.assertEqual(socks.asked[0][1:], (b"127.0.0.1", self.server.server_address[1]))

    def test_single_address_over_tls(self):
        # ответ балансировщика идёт с "Connection: close": клиент должен дочитать тело без ошибки
        did, pub, now = "ab" * 16, "cd" * 16, int(time.time())
        conn = db.connect(self.server.db_path)
        with conn:
            conn.execute("INSERT INTO machine(id, token_hash, price_zat_hour, base_url, cpus, mem_mb,"
                         " wallet_account) VALUES ('m1', ?, 100, 'http://10.0.0.1', 2, 1024, 1)",
                         (service.token_hash("m1"),))
            conn.execute("INSERT INTO deploy(id, archive, created, public_id)"
                         " VALUES (?, x'1f8b', ?, ?)", (did, now, pub))
            conn.execute("INSERT INTO replica(deploy_id, machine_id, state, host_port)"
                         " VALUES (?, 'm1', 'running', 20001)", (did,))
            conn.execute("INSERT INTO checks(deploy_id, machine_id, ts, ok) VALUES (?, 'm1', ?, 1)",
                         (did, now))
        conn.close()
        body = b"x" * 100_000
        self.server.proxy_fetch = lambda *a, **kw: (200, [("Content-Type", "text/plain")], body)
        with net.opener().open("%s/app/%s/" % (self.url, pub), timeout=5) as r:
            self.assertEqual(r.read(), body)
        if shutil.which("curl"):
            out = subprocess.run(["curl", "-s", "--cacert", self.cert, "-m", "5",
                                  "%s/app/%s/" % (self.url, pub)], capture_output=True)
            self.assertEqual((out.returncode, out.stdout), (0, body))

    def test_missing_ca_file_reported(self):
        os.environ["ZHOST_CA"] = os.path.join(self.tmp.name, "nope.pem")
        with self.assertRaises(cli.CliError) as e:
            cli._request("GET", "/machines")
        self.assertIn("ZHOST_CA", str(e.exception))


if __name__ == "__main__":
    unittest.main()
