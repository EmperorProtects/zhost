import base64
import contextlib
import gc
import importlib.util
import io
import json
import os
import re
import socket
import threading
import time
import traceback
import unittest
import urllib.parse
import warnings
from unittest import mock
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer

import zhost.wallet as wallet_module
from zhost.wallet import MAX_ZAT, PaymentPending, Wallet, WalletError, zat_to_zec_literal, zec_to_zat

PASSWORD = "s3cretpass"
VKEY = "uviewtest1verysecretkey"
TXID = "AB" * 32
ADDR = "utest1abcdef"
ADDR2 = "utest1ghijkl"


class FakeHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(n)
        srv = self.server
        srv.requests.append({"path": self.path, "auth": self.headers.get("Authorization"),
                             "raw": raw.decode(), "headers": str(self.headers)})
        try:
            method = json.loads(raw)["method"]
        except Exception:
            method = None
        time.sleep(getattr(srv, "delays", {}).get(method, 0))
        status, body, headers = srv.replies.get(method, srv.replies.get("*", (200, {"result": None, "error": None}, {})))
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except OSError:  # клиент уже ушёл по таймауту
            pass


def ok(result):
    return (200, '{"result": %s, "error": null}' % result, {})


class WalletTest(unittest.TestCase):
    def setUp(self):
        self.srv = HTTPServer(("127.0.0.1", 0), FakeHandler)
        self.srv.requests = []
        self.srv.replies = {}
        t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(t.join, 5)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.url = "http://user:%s@127.0.0.1:%d" % (PASSWORD, self.srv.server_address[1])
        self.w = Wallet(self.url, timeout=5)

    def reply(self, method, status=200, body=None, headers=None):
        self.srv.replies[method] = (status, body, headers or {})

    def test_auth_and_clean_url(self):
        self.reply("getnewaddress", *ok('"%s"' % ADDR)[:2])
        self.assertEqual(self.w.new_address("w1"), ADDR)
        r = self.srv.requests[0]
        want = "Basic " + base64.b64encode(("user:%s" % PASSWORD).encode()).decode()
        self.assertEqual(r["auth"], want)
        self.assertEqual(r["path"], "/wallet/w1")
        self.assertNotIn(PASSWORD, r["path"])

    def test_bad_scheme_and_repr(self):
        with self.assertRaises(ValueError):
            Wallet("ftp://127.0.0.1:1")
        self.assertNotIn(PASSWORD, repr(self.w))
        self.assertNotIn("127.0.0.1", repr(self.w))

    def test_create_watch_account_nine_params(self):
        self.reply("createwallet", *ok('{"name": "w1", "warning": ""}')[:2])
        self.w.create_watch_account("w1", VKEY, birthday=1234)
        body = json.loads(self.srv.requests[0]["raw"])
        self.assertEqual(body["method"], "createwallet")
        self.assertEqual(body["params"], ["w1", True, None, None, None, None, None, None,
                                          {"ufvk": VKEY, "birthday": 1234}])
        self.assertEqual(self.srv.requests[0]["path"], "/")

    def test_default_birthday(self):
        self.reply("getblockcount", *ok("5000")[:2])
        self.reply("createwallet", *ok("{}")[:2])
        self.w.create_watch_account("w1", VKEY)
        self.assertEqual(json.loads(self.srv.requests[1]["raw"])["params"][8]["birthday"], 4900)

    def test_default_birthday_floor(self):
        self.reply("getblockcount", *ok("50")[:2])
        self.reply("createwallet", *ok("{}")[:2])
        self.w.create_watch_account("w1", VKEY)
        self.assertEqual(json.loads(self.srv.requests[1]["raw"])["params"][8]["birthday"], 1)

    def test_bad_wallet_names(self):
        for bad in ("", "A", "a/b", "../x", "a" * 33, "w 1", None):
            with self.assertRaises(ValueError):
                self.w.create_watch_account(bad, VKEY, 1)
            with self.assertRaises(ValueError):
                self.w.new_address(bad)
        self.assertEqual(self.srv.requests, [])

    def test_viewing_key_not_in_error(self):
        self.reply("createwallet", 200, {"result": None, "error": {"code": -1, "message": "bad key " + VKEY}})
        with self.assertRaises(WalletError) as cm:
            self.w.create_watch_account("w1", VKEY, 10)
        self.assertNotIn(VKEY, str(cm.exception))

    def test_transparent_address_rejected(self):
        self.reply("getnewaddress", *ok('"tmABCDEF"')[:2])
        with self.assertRaises(WalletError):
            self.w.new_address("w1")

    def listing(self, rows):
        self.reply("listtransactions", 200, '{"result": %s, "error": null}' % json.dumps(rows))

    def row(self, **kw):
        r = {"category": "receive", "address": ADDR, "amount": "AMT", "confirmations": 3,
             "txid": TXID, "vout": 1, "memoStr": "42", "pool": "orchard"}
        r.update(kw)
        return r

    def raw_listing(self, text):
        self.reply("listtransactions", 200, '{"result": [%s], "error": null}' % text)

    def test_incoming(self):
        self.reply("listtransactions", 200, (
            '{"result": [{"category":"receive","address":"%s","amount":0.00100000,"confirmations":0,'
            '"txid":"%s","vout":0,"memoStr":"7"},'
            '{"category":"send","address":"%s","amount":-0.5,"confirmations":9,"txid":"%s","vout":0},'
            '{"category":"receive","address":"%s","amount":0.12500000,"confirmations":5,'
            '"txid":"%s","vout":2}], "error": null}' % (ADDR, TXID, ADDR2, TXID, ADDR2, "cd" * 32)))
        got = self.w.incoming("w1")
        self.assertEqual(got, [
            {"txid": "ab" * 32, "output_index": 0, "address": ADDR, "amount_zat": 100000,
             "memo": "7", "confirmations": 0},
            {"txid": "cd" * 32, "output_index": 2, "address": ADDR2, "amount_zat": 12500000,
             "memo": None, "confirmations": 5},
        ])

    def test_incoming_invalid_entries(self):
        base = ('"category":"receive","address":"%s","confirmations":1,"txid":"%s","vout":0,"amount":0.1'
                % (ADDR, TXID))
        cases = [
            base.replace("0.1", "0.123456789"),
            base.replace("0.1", "-0.1"),
            base.replace(TXID, "abc"),
            base.replace('"vout":0', '"vout":-1'),
            base.replace('"vout":0', '"vout":"0"'),
            base.replace('"vout":0', '"vout":1.5'),
            base.replace('"confirmations":1', '"confirmations":"x"'),
            base.replace("0.1", '"0.1"'),
            base.replace('"amount":0.1', ""),
        ]
        for c in cases:
            self.raw_listing("{" + c + "}")
            with self.assertRaises(WalletError, msg=c):
                self.w.incoming("w1")

    def test_pay_one_call_two_recipients(self):
        self.reply("z_sendmany", *ok('"opid-1"')[:2])
        self.reply("z_waitforoperation", 200,
                   '{"result": {"status":"success","result":{"txid":"%s"}}, "error": null}' % TXID)
        txid = self.w.pay("w1", ADDR, [(ADDR2, 100000, "12"), (ADDR, 250000001, "привет")])
        self.assertEqual(txid, "ab" * 32)
        sends = [r for r in self.srv.requests if '"z_sendmany"' in r["raw"]]
        self.assertEqual(len(sends), 1)
        raw = sends[0]["raw"]
        self.assertIn(": 0.00100000", raw)
        self.assertIn(": 2.50000001", raw)
        self.assertNotIn("0.001,", raw)
        self.assertNotIn('"0.00100000"', raw)
        self.assertNotIn("@@", raw)
        body = json.loads(raw, parse_float=Decimal)
        frm, outs, minconf = body["params"]
        self.assertEqual((frm, minconf), (ADDR, 1))
        self.assertEqual(outs[0]["amount"], Decimal("0.001"))
        self.assertEqual(outs[0]["memo"], b"12".hex())
        self.assertEqual(outs[1]["memo"], "привет".encode().hex())
        self.assertEqual(sends[0]["path"], "/wallet/w1")
        self.assertEqual(json.loads(self.srv.requests[1]["raw"])["params"], ["opid-1", 180])

    def test_pay_failure_message(self):
        self.reply("z_sendmany", *ok('"opid-1"')[:2])
        self.reply("z_waitforoperation", 200, json.dumps({"result": {
            "status": "failed", "error": {"code": -6, "message": "Insufficient funds: have 1"}},
            "error": None}))
        with self.assertRaises(WalletError) as cm:
            self.w.pay("w1", ADDR, [(ADDR2, 5, "1")])
        self.assertIn("Insufficient funds", str(cm.exception))

    def test_pay_validation(self):
        for rec in ([(ADDR2, 0, "1")], [(ADDR2, -1, "1")], [(ADDR2, 1.5, "1")], [(ADDR2, True, "1")],
                    [(ADDR2, Decimal(1), "1")], [("t1abc", 5, "1")], [(ADDR2, 5, "x" * 513)],
                    [(ADDR2, 5, "я" * 257)], []):
            with self.assertRaises(ValueError, msg=rec):
                self.w.pay("w1", ADDR, rec)
        self.assertEqual(self.srv.requests, [])
        self.reply("z_sendmany", *ok('"opid-1"')[:2])
        self.reply("z_waitforoperation", 200,
                   '{"result": {"status":"success","result":{"txid":"%s"}}, "error": null}' % TXID)
        self.w.pay("w1", ADDR, [(ADDR2, 5, "x" * 512)])

    def test_conversions(self):
        self.assertEqual(zec_to_zat(Decimal("0.00000001")), 1)
        self.assertEqual(zec_to_zat(Decimal("21000000.00000000")), 2100000000000000)
        self.assertEqual(zec_to_zat(21000000), 2100000000000000)
        for bad in (Decimal("0.000000001"), 0.5, True, "1", Decimal("NaN")):
            with self.assertRaises(ValueError):
                zec_to_zat(bad)
        self.assertEqual(zat_to_zec_literal(1), "0.00000001")
        self.assertEqual(zat_to_zec_literal(100000), "0.00100000")
        self.assertEqual(zat_to_zec_literal(2100000000000000), "21000000.00000000")
        for bad in (-1, 1.0, True, "1"):
            with self.assertRaises(ValueError):
                zat_to_zec_literal(bad)

    def assert_clean(self, exc):
        text = str(exc)
        for s in (PASSWORD, "Authorization", "Basic", VKEY, "127.0.0.1"):
            self.assertNotIn(s, text)

    def test_rpc_error(self):
        self.reply("getnewaddress", 200, {"result": None, "error": {"code": -4, "message": "wallet locked"}})
        with self.assertRaises(WalletError) as cm:
            self.w.new_address("w1")
        self.assertIn("wallet locked", str(cm.exception))
        self.assert_clean(cm.exception)

    def test_http_errors(self):
        self.reply("getnewaddress", 401, "Unauthorized")
        with self.assertRaises(WalletError) as cm:
            self.w.new_address("w1")
        self.assertIn("401", str(cm.exception))
        self.assert_clean(cm.exception)
        self.reply("getnewaddress", 500, "<html>boom</html>")
        with self.assertRaises(WalletError) as cm:
            self.w.new_address("w1")
        self.assertIn("500", str(cm.exception))
        self.assert_clean(cm.exception)

    def test_http_500_json_error_with_password(self):
        self.reply("getnewaddress", 500, {"result": None, "error": {"code": -1, "message": "bad " + PASSWORD}})
        with self.assertRaises(WalletError) as cm:
            self.w.new_address("w1")
        self.assertNotIn(PASSWORD, str(cm.exception))

    def test_not_json(self):
        self.reply("getnewaddress", 200, "hello")
        with self.assertRaises(WalletError) as cm:
            self.w.new_address("w1")
        self.assert_clean(cm.exception)

    def test_unreachable(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        w = Wallet("http://user:%s@127.0.0.1:%d" % (PASSWORD, port), timeout=2)
        with self.assertRaises(WalletError) as cm:
            w.new_address("w1")
        self.assert_clean(cm.exception)

    def test_timeout(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(1)  # принимает соединения, но не отвечает
        self.addCleanup(s.close)
        w = Wallet("http://user:%s@127.0.0.1:%d" % (PASSWORD, s.getsockname()[1]), timeout=0.3)
        with self.assertRaises(WalletError) as cm:
            w.new_address("w1")
        self.assert_clean(cm.exception)

    def test_redirect_not_followed(self):
        self.reply("getnewaddress", 302, "", {"Location": "http://127.0.0.1:1/evil"})
        with self.assertRaises(WalletError) as cm:
            self.w.new_address("w1")
        self.assertIn("302", str(cm.exception))
        self.assertEqual(len(self.srv.requests), 1)


class RawServer:
    """Сервер на сыром сокете: handler(conn) сам решает, что отправить и когда закрыть."""

    def __init__(self, handler):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.sock.settimeout(0.05)
        self.stop = threading.Event()
        self.port = self.sock.getsockname()[1]
        self.handler = handler
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                conn.settimeout(2)
                self.handler(conn)
            except OSError:
                pass
            finally:
                conn.close()

    def close(self):
        self.stop.set()
        self.thread.join(5)
        self.sock.close()


def read_request(conn):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(65536)
        if not chunk:
            return data
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    m = re.search(rb"(?i)content-length:\s*(\d+)", head)
    need = int(m.group(1)) if m else 0
    while len(rest) < need:
        chunk = conn.recv(65536)
        if not chunk:
            break
        rest += chunk
    return data


class WalletBase(unittest.TestCase):
    def start_fake(self):
        srv = HTTPServer(("127.0.0.1", 0), FakeHandler)
        srv.requests, srv.replies, srv.delays = [], {}, {}
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        t.start()
        self.addCleanup(t.join, 5)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv

    def raw_wallet(self, handler, timeout=2, url_fmt="http://user:%s@127.0.0.1:%d"):
        rs = RawServer(handler)
        self.addCleanup(rs.close)
        return Wallet(url_fmt % (PASSWORD, rs.port), timeout=timeout)

    def assert_clean(self, exc, extra=()):
        seen, e = set(), exc
        chain = []
        while e is not None and id(e) not in seen:
            seen.add(id(e))
            chain.append(e)
            e = e.__cause__ or e.__context__
        auth = base64.b64encode(("user:%s" % PASSWORD).encode()).decode()
        for item in chain:
            text = str(item) + repr(item)
            for s in (PASSWORD, "Authorization", "Basic", VKEY, auth) + tuple(extra):
                self.assertNotIn(s, text)
        tb = "".join(traceback.format_exception(exc))
        self.assertNotIn(PASSWORD, tb)


class WalletUrlTest(WalletBase):
    def setUp(self):
        self.srv = self.start_fake()
        self.srv.replies["getnewaddress"] = ok('"%s"' % ADDR)[:2] + ({},)
        self.port = self.srv.server_address[1]

    def check_basic(self, url, user, password):
        w = Wallet(url, timeout=2)
        self.assertEqual(w.new_address("w1"), ADDR)
        r = self.srv.requests[-1]
        want = "Basic " + base64.b64encode((user + ":" + password).encode("utf-8")).decode()
        self.assertEqual(r["auth"], want)
        self.assertEqual(r["path"], "/wallet/w1")
        if password:
            self.assertNotIn(password, r["raw"] + r["path"] + r["headers"].replace(r["auth"], ""))
        self.assertNotIn("%s:%s@" % (user, password), r["headers"])

    def test_password_special_chars_percent_encoded(self):
        pw = "p@ss:w/rd%41 #?"
        enc = urllib.parse.quote(pw, safe="")
        self.assertIn("%40", enc)
        self.check_basic("http://user:%s@127.0.0.1:%d" % (enc, self.port), "user", pw)

    def test_password_non_ascii_percent_encoded_and_raw(self):
        pw = "пароль-é-日本"
        enc = urllib.parse.quote(pw, safe="")
        self.check_basic("http://user:%s@127.0.0.1:%d" % (enc, self.port), "user", pw)
        self.check_basic("http://user:%s@127.0.0.1:%d" % (pw, self.port), "user", pw)

    def test_user_percent_encoded(self):
        self.check_basic("http://%s:pw@127.0.0.1:%d" % (urllib.parse.quote("us@er%", safe=""), self.port),
                         "us@er%", "pw")

    def test_unencoded_at_in_password(self):
        self.check_basic("http://user:p@ss@127.0.0.1:%d" % self.port, "user", "p@ss")

    def test_user_without_password_and_empty_password(self):
        self.check_basic("http://user@127.0.0.1:%d" % self.port, "user", "")
        self.check_basic("http://user:@127.0.0.1:%d" % self.port, "user", "")

    def test_no_credentials_no_authorization_header(self):
        w = Wallet("http://127.0.0.1:%d" % self.port, timeout=2)
        self.assertEqual(w.new_address("w1"), ADDR)
        self.assertIsNone(self.srv.requests[0]["auth"])
        self.assertNotIn("authorization", self.srv.requests[0]["headers"].lower())

    def test_trailing_slash_and_scheme_case(self):
        for url in ("http://u:%s@127.0.0.1:%d/" % (PASSWORD, self.port),
                    "HTTP://u:%s@127.0.0.1:%d" % (PASSWORD, self.port)):
            w = Wallet(url, timeout=2)
            self.assertEqual(w.new_address("w1"), ADDR)
            self.assertEqual(self.srv.requests[-1]["path"], "/wallet/w1")
        self.srv.replies["createwallet"] = ok("{}")[:2] + ({},)
        Wallet("http://u:p@127.0.0.1:%d/" % self.port, timeout=2).create_watch_account("w1", VKEY, 5)
        self.assertEqual(self.srv.requests[-1]["path"], "/")

    def test_host_header_has_no_credentials(self):
        Wallet("http://u:%s@127.0.0.1:%d" % (PASSWORD, self.port), timeout=2).new_address("w1")
        head = self.srv.requests[0]["headers"]
        self.assertNotIn(PASSWORD, head.replace(self.srv.requests[0]["auth"], ""))
        self.assertIn("127.0.0.1:%d" % self.port, head)

    def test_ipv6_host(self):
        class V6(HTTPServer):
            address_family = socket.AF_INET6
        try:
            srv = V6(("::1", 0), FakeHandler)
        except OSError:
            self.skipTest("IPv6 loopback unavailable")
        srv.requests, srv.replies, srv.delays = [], {}, {}
        srv.replies["getnewaddress"] = ok('"%s"' % ADDR)[:2] + ({},)
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        t.start()
        self.addCleanup(t.join, 5)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        w = Wallet("http://user:%s@[::1]:%d" % (PASSWORD, srv.server_address[1]), timeout=2)
        self.assertEqual(w.new_address("w1"), ADDR)
        self.assertEqual(srv.requests[0]["path"], "/wallet/w1")

    def test_invalid_urls_rejected_without_leaking_password(self):
        for url in ("ftp://u:%s@127.0.0.1:1" % PASSWORD, "file:///etc/passwd", "ws://u:%s@h:1" % PASSWORD,
                    "//u:%s@h:1" % PASSWORD, "127.0.0.1:1", "", "http://", "http://u:%s@" % PASSWORD,
                    "http://u:%s@127.0.0.1:99999" % PASSWORD, "http://u:%s@127.0.0.1:abc" % PASSWORD,
                    "http://u:%s@[::1" % PASSWORD):
            with self.assertRaises(ValueError, msg=url) as cm:
                Wallet(url)
            self.assertNotIn(PASSWORD, str(cm.exception))
            self.assertNotIn(PASSWORD, repr(cm.exception))
            self.assertNotIn(PASSWORD, "".join(traceback.format_exception(cm.exception)))

    def test_repr_and_str_hide_everything(self):
        w = Wallet("http://user:%s@127.0.0.1:%d" % (PASSWORD, self.port))
        for text in (repr(w), str(w), "%s %r" % (w, w)):
            for s in (PASSWORD, "user", "127.0.0.1", str(self.port)):
                self.assertNotIn(s, text)

    def test_https_against_plain_server_is_wallet_error(self):
        w = self.raw_wallet(lambda c: (c.recv(4096), c.sendall(b"HTTP/1.1 400 Bad\r\n\r\n")),
                            url_fmt="https://user:%s@127.0.0.1:%d")
        with self.assertRaises(WalletError) as cm:
            w.new_address("w1")
        self.assert_clean(cm.exception)


class WalletKeyAndBirthdayTest(WalletBase):
    def setUp(self):
        self.srv = self.start_fake()
        self.w = Wallet("http://user:%s@127.0.0.1:%d" % (PASSWORD, self.srv.server_address[1]), timeout=2)

    def reply(self, method, body, status=200):
        self.srv.replies[method] = (status, body, {})

    def test_explicit_birthday_makes_exactly_one_call(self):
        self.reply("createwallet", ok("{}")[1])
        self.w.create_watch_account("w1", VKEY, birthday=7)
        self.assertEqual([json.loads(r["raw"])["method"] for r in self.srv.requests], ["createwallet"])

    def test_default_birthday_boundaries(self):
        self.reply("createwallet", ok("{}")[1])
        for height, want in ((0, 1), (1, 1), (100, 1), (101, 1), (102, 2), (103, 3), (-5, 1)):
            self.srv.requests.clear()
            self.reply("getblockcount", ok(str(height))[1])
            self.w.create_watch_account("w1", VKEY)
            got = json.loads(self.srv.requests[1]["raw"])["params"][8]["birthday"]
            self.assertEqual(got, want, height)

    def test_bad_explicit_birthday_rejected_before_any_request(self):
        for bad in (0, -1, True, False, 1.5, 5.0, "5", [5], Decimal(5)):
            with self.assertRaises(ValueError, msg=repr(bad)) as cm:
                self.w.create_watch_account("w1", VKEY, birthday=bad)
            self.assertNotIn(VKEY, str(cm.exception))
        self.assertEqual(self.srv.requests, [])

    def test_bad_viewing_key_rejected(self):
        for bad in ("", None, 5, b"ukey", ["u"]):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.w.create_watch_account("w1", bad, 5)
        self.assertEqual(self.srv.requests, [])

    def test_bad_block_count_results(self):
        for body in ('"5000"', "5000.0", "null", "true", "[5000]", '{"h": 1}'):
            self.reply("getblockcount", ok(body)[1])
            with self.assertRaises(WalletError, msg=body):
                self.w.create_watch_account("w1", VKEY)
        self.assertFalse([r for r in self.srv.requests if '"createwallet"' in r["raw"]])

    def test_block_count_failure_stops_creation(self):
        self.reply("getblockcount", {"result": None, "error": {"code": -1, "message": "no chain"}})
        with self.assertRaises(WalletError) as cm:
            self.w.create_watch_account("w1", VKEY)
        self.assertIn("no chain", str(cm.exception))
        self.assertEqual(len(self.srv.requests), 1)

    def test_viewing_key_not_leaked_in_any_error_path(self):
        cases = [
            (200, {"result": None, "error": {"code": -1, "message": "bad " + VKEY + " and " + VKEY}}),
            (500, {"result": None, "error": {"code": -1, "message": "bad " + VKEY}}),
            (400, {"result": None, "error": {"code": -1, "message": VKEY}}),
            (200, "not json " + VKEY),
            (500, "<html>" + VKEY + "</html>"),
            (200, {"result": None, "error": VKEY}),
        ]
        for status, body in cases:
            self.reply("createwallet", body, status)
            with self.assertRaises(WalletError) as cm:
                self.w.create_watch_account("w1", VKEY, 10)
            self.assert_clean(cm.exception)

    def test_invalid_names_for_all_methods(self):
        bad_names = ("", "A", "abc\n", "a b", "a/b", "..", "a" * 33, "é", "ａ", "a.b", "a-b", None, 5, b"abc")
        for bad in bad_names:
            for call in (lambda: self.w.incoming(bad),
                         lambda: self.w.pay(bad, ADDR, [(ADDR2, 5, "1")])):
                with self.assertRaises(ValueError, msg=repr(bad)):
                    call()
        self.assertEqual(self.srv.requests, [])

    def test_valid_name_boundaries(self):
        self.reply("getnewaddress", ok('"%s"' % ADDR)[1])
        for name in ("a", "0", "a" * 32, "0abc9"):
            self.assertEqual(self.w.new_address(name), ADDR)
            self.assertEqual(self.srv.requests[-1]["path"], "/wallet/" + name)


class WalletNewAddressTest(WalletBase):
    def setUp(self):
        self.srv = self.start_fake()
        self.w = Wallet("http://user:%s@127.0.0.1:%d" % (PASSWORD, self.srv.server_address[1]), timeout=2)

    def test_request_shape_and_shielded_prefixes(self):
        for addr in ("utest1abc", "zs1abc", "u1" + "q" * 100):
            self.srv.replies["getnewaddress"] = ok('"%s"' % addr)[:2] + ({},)
            self.assertEqual(self.w.new_address("w1"), addr)
        body = json.loads(self.srv.requests[0]["raw"])
        self.assertEqual((body["method"], body["params"]), ("getnewaddress", []))

    def test_bad_addresses_rejected(self):
        for lit in ('""', '"t1abc"', '"tmABC"', '"Utest1abc"', '"Zs1abc"', '"utest abc"', '"utest1abc\\n"',
                    '"utest1/abc"', '"utest1abc?x=1"', '"u-1"', "5", "null", "true", '["utest1abc"]',
                    '{"a": "utest1abc"}', "1.5"):
            self.srv.replies["getnewaddress"] = ok(lit)[:2] + ({},)
            with self.assertRaises(WalletError, msg=lit):
                self.w.new_address("w1")


class WalletIncomingEdgeTest(WalletBase):
    def setUp(self):
        self.srv = self.start_fake()
        self.w = Wallet("http://user:%s@127.0.0.1:%d" % (PASSWORD, self.srv.server_address[1]), timeout=2)

    def listing(self, text):
        self.srv.replies["listtransactions"] = (200, '{"result": %s, "error": null}' % text, {})

    def entry(self, **over):
        fields = {"category": '"receive"', "address": '"%s"' % ADDR, "amount": "0.1", "confirmations": "3",
                  "txid": '"%s"' % TXID, "vout": "0"}
        fields.update(over)
        return "{" + ",".join('"%s":%s' % (k, v) for k, v in fields.items() if v is not None) + "}"

    def one(self, **over):
        self.listing("[" + self.entry(**over) + "]")
        return self.w.incoming("w1")

    def test_request_shape(self):
        self.listing("[]")
        self.assertEqual(self.w.incoming("w1"), [])
        r = self.srv.requests[0]
        body = json.loads(r["raw"])
        self.assertEqual((body["method"], body["params"], r["path"]), ("listtransactions", ["*", 100, 0], "/wallet/w1"))

    def test_result_not_list(self):
        for text in ("null", "{}", '{"txid": "x"}', '"abc"', "5", "true"):
            self.listing(text)
            with self.assertRaises(WalletError, msg=text):
                self.w.incoming("w1")

    def test_non_dict_rows(self):
        for text in ("null", '"receive"', "5", "[]", '["receive"]', "true"):
            self.listing("[%s]" % text)
            with self.assertRaises(WalletError, msg=text):
                self.w.incoming("w1")

    def test_only_receive_category_and_other_rows_not_validated(self):
        rows = ['{"category":"send"}', '{"category":"generate","amount":-1}', '{"category":"RECEIVE"}',
                '{"category":"receive "}', '{"category":null}', self.entry(txid='"abc"', category='"send"'),
                self.entry(txid='"%s"' % ("cd" * 32), vout="4")]
        self.listing("[" + ",".join(rows) + "]")
        got = self.w.incoming("w1")
        self.assertEqual([(g["txid"], g["output_index"]) for g in got], [("cd" * 32, 4)])

    def test_missing_fields(self):
        for field in ("category", "address", "amount", "confirmations", "txid", "vout"):
            with self.assertRaises(WalletError, msg=field):
                self.one(**{field: None})

    def test_amount_forms(self):
        cases = {"1": 100000000, "0": 0, "1e-8": 1, "1E-7": 10, "1e0": 100000000, "1.5E+1": 1500000000,
                 "0.00000000": 0, "1.00000000": 100000000, "0.00000001": 1, "-0.0": 0,
                 "20999999.99999999": 2099999999999999, "21000000": 2100000000000000,
                 "0.10000000000": 10000000, "21000000.00000000": 2100000000000000}
        for text, zat in cases.items():
            got = self.one(amount=text)
            self.assertEqual(got[0]["amount_zat"], zat, text)
            self.assertIs(type(got[0]["amount_zat"]), int, text)

    def test_bad_amount_forms(self):
        for text in ('"1"', '"0.1"', "null", "true", "false", "[]", "{}", "-1", "-1e-8", "1e-9", "1.000000001",
                     "0.000000001", "NaN", "Infinity", "-Infinity", '""'):
            with self.assertRaises(WalletError, msg=text):
                self.one(amount=text)

    def test_memo_forms(self):
        self.assertIsNone(self.one(memoStr="null")[0]["memo"])
        self.assertIsNone(self.one()[0]["memo"])
        self.assertEqual(self.one(memoStr='"42"')[0]["memo"], "42")
        self.assertEqual(self.one(memoStr='"\\u043f\\u0440"')[0]["memo"], "пр")
        self.assertIsNone(self.one(memoStr='""')[0]["memo"])  # пустой memo -> None (T006, п. 5)
        for text in ("42", "true", "[]", '["42"]', '{"a":1}', "4.2"):  # не строка -> memo None, запись цела
            self.assertIsNone(self.one(memoStr=text)[0]["memo"], text)

    def test_confirmations_forms(self):
        self.assertEqual(self.one(confirmations="0")[0]["confirmations"], 0)
        self.assertEqual(self.one(confirmations="123456")[0]["confirmations"], 123456)
        for text in ('"1"', "1.0", "1.5", "null", "true", "[]", "1e0"):
            with self.assertRaises(WalletError, msg=text):
                self.one(confirmations=text)

    def test_txid_forms(self):
        self.assertEqual(self.one(txid='"%s"' % ("Ab" * 32))[0]["txid"], "ab" * 32)
        self.assertEqual(self.one(txid='"%s"' % ("0123456789abcdef" * 4))[0]["txid"], "0123456789abcdef" * 4)
        bad = ['"%s"' % ("ab" * 31), '"%s"' % ("ab" * 33), '"%s"' % ("zz" * 32), '"%s\\n"' % ("ab" * 32),
               '" %s"' % ("ab" * 32), '"0x%s"' % ("ab" * 31), '""', "null", "5", "[]", '["%s"]' % ("ab" * 32)]
        for text in bad:
            with self.assertRaises(WalletError, msg=text):
                self.one(txid=text)

    def test_vout_forms(self):
        self.assertEqual(self.one(vout="0")[0]["output_index"], 0)
        self.assertEqual(self.one(vout="17")[0]["output_index"], 17)
        for text in ("true", "false", "1.0", "0.0", "1e0", '"1"', "null", "-1", "[]"):
            with self.assertRaises(WalletError, msg=text):
                self.one(vout=text)

    def test_address_forms(self):
        for text in ("null", "5", "[]", "true"):
            with self.assertRaises(WalletError, msg=text):
                self.one(address=text)

    def test_unknown_and_extra_fields_ignored(self):
        got = self.one(pool='"orchard"', memo='"3432"', account="3", fee="-0.0001", blocktime="1.7e9",
                       walletconflicts="[]", involvesWatchonly="true", nested='{"a":[1,2,{"b":null}]}')
        self.assertEqual(got, [{"txid": TXID.lower(), "output_index": 0, "address": ADDR,
                                "amount_zat": 10000000, "memo": None, "confirmations": 3}])

    def test_order_and_duplicate_txid_different_vout(self):
        rows = [self.entry(vout="1", amount="0.2"), self.entry(vout="0", amount="0.1"),
                self.entry(vout="1", amount="0.2")]
        self.listing("[" + ",".join(rows) + "]")
        got = self.w.incoming("w1")
        # повтор той же пары (txid, vout) отбрасывается: иначе платёж посчитают дважды
        self.assertEqual([(g["output_index"], g["amount_zat"]) for g in got],
                         [(1, 20000000), (0, 10000000)])

    def test_one_bad_row_fails_whole_listing(self):
        self.listing("[" + self.entry() + "," + self.entry(txid='"abc"') + "]")
        with self.assertRaises(WalletError):
            self.w.incoming("w1")

    def test_repeated_calls_independent(self):
        first = self.one()
        first[0]["memo"] = "mutated"
        self.assertIsNone(self.one()[0]["memo"])

    def test_error_text_does_not_echo_row_data(self):
        with self.assertRaises(WalletError) as cm:
            self.one(memoStr='"%s"' % VKEY, txid='"abc"')
        self.assert_clean(cm.exception)


class WalletPayEdgeTest(WalletBase):
    OK_WAIT = '{"result": {"status":"success","result":{"txid":"%s"}}, "error": null}' % TXID

    def setUp(self):
        self.srv = self.start_fake()
        self.w = Wallet("http://user:%s@127.0.0.1:%d" % (PASSWORD, self.srv.server_address[1]), timeout=2)
        self.reply("z_sendmany", ok('"opid-1"')[1])
        self.reply("z_waitforoperation", self.OK_WAIT)

    def reply(self, method, body, status=200):
        self.srv.replies[method] = (status, body, {})

    def methods(self):
        return [json.loads(r["raw"])["method"] for r in self.srv.requests]

    def sendmany_raw(self):
        return [r for r in self.srv.requests if '"z_sendmany"' in r["raw"]][0]["raw"]

    def test_amount_literals_in_raw_body_at_right_places(self):
        recs = [(ADDR2, 1, "a"), (ADDR, 100000000, "b"), (ADDR2, 12345678901, "c"),
                (ADDR, 2100000000000000, "d"), (ADDR, 99999999, None), (ADDR2, 5, "")]
        self.assertEqual(self.w.pay("w1", ADDR, recs), TXID.lower())
        raw = self.sendmany_raw()
        self.assertEqual(re.findall(r'"amount": (\S+?)\s*[,}]', raw),
                         ["0.00000001", "1.00000000", "123.45678901", "21000000.00000000",
                          "0.99999999", "0.00000005"])
        self.assertNotIn("@@", raw)
        self.assertNotIn('"amount": "', raw)
        outs = json.loads(raw, parse_float=Decimal)["params"][1]
        self.assertEqual([(o["address"], o["amount"]) for o in outs],
                         [(a, Decimal(z) / 10 ** 8) for a, z, _ in recs])
        self.assertEqual([o.get("memo") for o in outs],
                         [b"a".hex(), b"b".hex(), b"c".hex(), b"d".hex(), None, None])
        for o in json.loads(raw)["params"][1]:
            self.assertIsInstance(o["amount"], float)
        self.assertEqual(self.methods(), ["z_sendmany", "z_waitforoperation"])

    def test_identical_recipients_get_separate_literals(self):
        self.w.pay("w1", ADDR, [(ADDR2, 5, "x"), (ADDR2, 5, "x"), (ADDR2, 7, "x")])
        raw = self.sendmany_raw()
        self.assertEqual(re.findall(r'"amount": (\S+?)\s*[,}]', raw), ["0.00000005", "0.00000005", "0.00000007"])

    def test_memo_that_looks_like_marker_is_not_substituted(self):
        memos = ["@@0123456789abcdef@@", '"@@0123456789abcdef@@"', '"amount"', '"}, {"address": "u1"']
        self.w.pay("w1", ADDR, [(ADDR2, 5 + i, m) for i, m in enumerate(memos)])
        raw = self.sendmany_raw()
        body = json.loads(raw)
        self.assertEqual([bytes.fromhex(o["memo"]).decode() for o in body["params"][1]], memos)
        self.assertEqual(len(body["params"][1]), 4)
        self.assertEqual(re.findall(r'"amount": (\S+?)\s*[,}]', raw),
                         ["0.00000005", "0.00000006", "0.00000007", "0.00000008"])

    def test_memo_byte_limit_with_multibyte_characters(self):
        ok_memos = ["я" * 256, "я" * 255 + "ab", "😀" * 128, "日" * 170 + "ab", "x" * 512]
        for m in ok_memos:
            self.srv.requests.clear()
            self.w.pay("w1", ADDR, [(ADDR2, 5, m)])
            memo_hex = json.loads(self.sendmany_raw())["params"][1][0]["memo"]
            self.assertEqual(len(memo_hex), 1024 if len(m.encode()) == 512 else len(m.encode()) * 2)
            self.assertEqual(bytes.fromhex(memo_hex).decode(), m)
        self.srv.requests.clear()
        for m in ("я" * 256 + "a", "я" * 255 + "abc", "😀" * 129, "日" * 171, "x" * 513):
            with self.assertRaises(ValueError, msg=repr(m[:5]) + str(len(m.encode()))):
                self.w.pay("w1", ADDR, [(ADDR2, 5, m)])
        self.assertEqual(self.srv.requests, [])

    def test_memo_with_lone_surrogate_rejected_before_send(self):
        with self.assertRaises(ValueError):
            self.w.pay("w1", ADDR, [(ADDR2, 5, "\ud800")])
        self.assertEqual(self.srv.requests, [])

    def test_no_memo_means_no_memo_field(self):
        self.w.pay("w1", ADDR, [(ADDR2, 5, None), (ADDR2, 6, "")])
        outs = json.loads(self.sendmany_raw())["params"][1]
        self.assertTrue(all("memo" not in o for o in outs))

    def test_second_bad_recipient_sends_nothing(self):
        for rec in ([(ADDR2, 5, "1"), (ADDR2, 0, "1")], [(ADDR2, 5, "1"), ("t1abc", 5, "1")],
                    [(ADDR2, 5, "1"), (ADDR2, 5, "x" * 513)], [(ADDR2, 5, "1"), (ADDR2, 5.0, "1")]):
            with self.assertRaises(ValueError):
                self.w.pay("w1", ADDR, rec)
        self.assertEqual(self.srv.requests, [])

    def test_more_bad_amounts_and_addresses(self):
        bad_recs = [[(ADDR2, 1.0, "1")], [(ADDR2, "5", "1")], [(ADDR2, None, "1")], [(ADDR2, 10 ** 8 - 10 ** 8, "1")],
                    [("", 5, "1")], [(None, 5, "1")], [("U1abc", 5, "1")], [("utest1/x", 5, "1")],
                    [("utest1abc\n", 5, "1")], [("zs1 abc", 5, "1")], [(5, 5, "1")]]
        for rec in bad_recs:
            with self.assertRaises(ValueError, msg=repr(rec)):
                self.w.pay("w1", ADDR, rec)
        for frm in ("", None, "t1abc", "Utest1", "u/x", 5):
            with self.assertRaises(ValueError, msg=repr(frm)):
                self.w.pay("w1", frm, [(ADDR2, 5, "1")])
        for rec in (None, [], ()):
            with self.assertRaises(ValueError):
                self.w.pay("w1", ADDR, rec)
        self.assertEqual(self.srv.requests, [])

    def test_wait_parameter_is_forwarded(self):
        self.w.pay("w1", ADDR, [(ADDR2, 5, "1")], wait=7)
        self.assertEqual(json.loads(self.srv.requests[1]["raw"])["params"], ["opid-1", 7])

    def test_waitforoperation_may_outlast_client_timeout(self):
        self.srv.delays["z_waitforoperation"] = 0.6
        w = Wallet("http://user:%s@127.0.0.1:%d" % (PASSWORD, self.srv.server_address[1]), timeout=0.2)
        self.assertEqual(w.pay("w1", ADDR, [(ADDR2, 5, "1")], wait=1), TXID.lower())

    def test_sendmany_still_uses_short_timeout(self):
        self.srv.delays["z_sendmany"] = 0.6
        w = Wallet("http://user:%s@127.0.0.1:%d" % (PASSWORD, self.srv.server_address[1]), timeout=0.2)
        with self.assertRaises(WalletError) as cm:
            w.pay("w1", ADDR, [(ADDR2, 5, "1")])
        self.assert_clean(cm.exception)

    def test_sendmany_unexpected_results(self):
        for lit in ("null", '""', '"abc"', '"opid"', '"OPID-1"', "5", '{"opid": "opid-1"}', '["opid-1"]', "true"):
            self.srv.requests.clear()
            self.reply("z_sendmany", ok(lit)[1])
            with self.assertRaises(WalletError, msg=lit):
                self.w.pay("w1", ADDR, [(ADDR2, 5, "1")])
            self.assertEqual(self.methods(), ["z_sendmany"], lit)

    def test_sendmany_rpc_error_is_reported_and_stops(self):
        self.reply("z_sendmany", {"result": None, "error": {"code": -6, "message": "Insufficient funds"}}, 500)
        with self.assertRaises(WalletError) as cm:
            self.w.pay("w1", ADDR, [(ADDR2, 5, "1")])
        self.assertIn("Insufficient funds", str(cm.exception))
        self.assert_clean(cm.exception)
        self.assertEqual(self.methods(), ["z_sendmany"])

    def test_operation_not_success(self):
        cases = {
            '{"status":"failed","error":{"code":-6,"message":"Insufficient funds"}}': "Insufficient funds",
            '{"status":"failed"}': "failed",
            '{"status":"executing"}': "payment status unknown",
            '{"status":"queued"}': "payment status unknown",
            '{"status":"cancelled"}': "payment status unknown",
            '{"status":"failed","error":"plain text"}': "failed",
            '{"status":"failed","error":{"code":1}}': "failed",
            '{}': "payment status unknown",
        }
        for lit, expect in cases.items():
            self.reply("z_waitforoperation", ok(lit)[1])
            with self.assertRaises(WalletError, msg=lit) as cm:
                self.w.pay("w1", ADDR, [(ADDR2, 5, "1")])
            self.assertIn(expect, str(cm.exception), lit)
            self.assert_clean(cm.exception)

    def test_operation_result_not_a_dict(self):
        for lit in ("null", "[]", '[{"status":"success"}]', '"success"', "5", "true"):
            self.reply("z_waitforoperation", ok(lit)[1])
            with self.assertRaises(WalletError, msg=lit):
                self.w.pay("w1", ADDR, [(ADDR2, 5, "1")])

    def test_operation_success_without_valid_txid(self):
        for lit in ('{"status":"success"}', '{"status":"success","result":null}', '{"status":"success","result":{}}',
                    '{"status":"success","result":{"txid":null}}', '{"status":"success","result":{"txid":"abc"}}',
                    '{"status":"success","result":{"txid":5}}', '{"status":"success","result":{"txid":"%s"}}' % ("zz" * 32),
                    '{"status":"success","result":{"txid":"%s"}}' % ("ab" * 31),
                    '{"status":"success","result":{"txid":["%s"]}}' % ("ab" * 32)):
            self.reply("z_waitforoperation", ok(lit)[1])
            with self.assertRaises(WalletError, msg=lit):
                self.w.pay("w1", ADDR, [(ADDR2, 5, "1")])

    def test_operation_success_with_non_dict_result_is_wallet_error(self):
        for lit in ('{"status":"success","result":["x"]}', '{"status":"success","result":"txid"}',
                    '{"status":"success","result":5}', '{"status":"success","result":true}'):
            self.reply("z_waitforoperation", ok(lit)[1])
            with self.assertRaises(WalletError, msg=lit):
                self.w.pay("w1", ADDR, [(ADDR2, 5, "1")])

    def test_txid_is_lowercased_and_extra_fields_ignored(self):
        self.reply("z_waitforoperation", ok('{"status":"success","id":"opid-1","method":"z_sendmany",'
                                            '"result":{"txid":"%s","fee":0.0001},"creation_time":1}' % ("Ab" * 32))[1])
        self.assertEqual(self.w.pay("w1", ADDR, [(ADDR2, 5, "1")]), "ab" * 32)

    def test_failure_message_hides_password(self):
        self.reply("z_waitforoperation", ok(json.dumps({"status": "failed", "error": {
            "message": "bad auth %s end %s" % (PASSWORD, PASSWORD)}}))[1])
        with self.assertRaises(WalletError) as cm:
            self.w.pay("w1", ADDR, [(ADDR2, 5, "1")])
        self.assertIn("bad auth", str(cm.exception))
        self.assert_clean(cm.exception)

    def test_http_error_on_waitforoperation(self):
        self.reply("z_waitforoperation", "boom", 500)
        with self.assertRaises(WalletError) as cm:
            self.w.pay("w1", ADDR, [(ADDR2, 5, "1")])
        self.assertIsInstance(cm.exception, PaymentPending)
        self.assertEqual(cm.exception.opid, "opid-1")

    def test_concurrent_pays_do_not_mix_bodies(self):
        amounts = [11, 22, 33, 44]
        results, errors = {}, []

        def run(a):
            try:
                results[a] = self.w.pay("w1", ADDR, [(ADDR2, a, str(a)), (ADDR, a + 1000, "")])
            except Exception as e:  # noqa
                errors.append(e)
        threads = [threading.Thread(target=run, args=(a,)) for a in amounts]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(set(results), set(amounts))
        seen = set()
        for r in self.srv.requests:
            if '"z_sendmany"' in r["raw"]:
                lits = re.findall(r'"amount": (\S+?)\s*[,}]', r["raw"])
                a = int(lits[0].replace(".", ""))
                self.assertEqual(lits, [zat_to_zec_literal(a), zat_to_zec_literal(a + 1000)])
                self.assertNotIn("@@", r["raw"])
                seen.add(a)
        self.assertEqual(seen, set(amounts))


class WalletConversionEdgeTest(unittest.TestCase):
    def test_zec_to_zat_exact_forms(self):
        cases = {Decimal("1E-8"): 1, Decimal("1E+1"): 10 ** 9, Decimal("0.1"): 10 ** 7, Decimal("-0.5"): -5 * 10 ** 7,
                 Decimal("0E-10"): 0, Decimal("1.00000000000000000000"): 10 ** 8, 0: 0, 3: 3 * 10 ** 8,
                 Decimal("21000000"): 2100000000000000, Decimal("20999999.99999999"): 2099999999999999,
                 Decimal("0.12345678"): 12345678, Decimal("12345678.12345678"): 1234567812345678}
        for value, zat in cases.items():
            got = zec_to_zat(value)
            self.assertEqual(got, zat, value)
            self.assertIs(type(got), int)

    def test_zec_to_zat_rejects(self):
        for bad in (Decimal("1E-9"), Decimal("0.123456789"), Decimal("Infinity"), Decimal("-Infinity"),
                    Decimal("sNaN"), Decimal("NaN"), 1.0, 0.0, None, "0.1", b"1", [1], False, True):
            with self.assertRaises(ValueError, msg=repr(bad)):
                zec_to_zat(bad)

    def test_zec_to_zat_never_rounds_a_long_fraction_to_an_integer(self):
        # 70 знаков после запятой: результат нецелый, молча округлять нельзя
        for d in (Decimal("0." + "9" * 70), Decimal("1." + "0" * 69 + "1"), Decimal("12345678." + "9" * 80)):
            with self.assertRaises(ValueError, msg=str(d)):
                zec_to_zat(d)

    def test_literal_exact_and_roundtrip(self):
        for z in (0, 1, 9, 10, 99999999, 100000000, 100000001, 12345678901, 2100000000000000):
            lit = zat_to_zec_literal(z)
            self.assertRegex(lit, r"\A\d+\.\d{8}\Z")
            self.assertEqual(zec_to_zat(Decimal(lit)), z)
        self.assertEqual(zat_to_zec_literal(0), "0.00000000")
        self.assertEqual(zat_to_zec_literal(99999999), "0.99999999")
        self.assertEqual(zat_to_zec_literal(100000000), "1.00000000")

    def test_literal_rejects(self):
        for bad in (-1, 1.0, 1.5, True, False, "1", None, Decimal(1), [1]):
            with self.assertRaises(ValueError, msg=repr(bad)):
                zat_to_zec_literal(bad)


class WalletTransportEdgeTest(WalletBase):
    def test_server_closes_without_answer(self):
        w = self.raw_wallet(lambda c: read_request(c))
        with self.assertRaises(WalletError) as cm:
            w.new_address("w1")
        self.assert_clean(cm.exception)

    def test_server_closes_immediately_without_reading(self):
        w = self.raw_wallet(lambda c: None)
        with self.assertRaises(WalletError) as cm:
            w.new_address("w1")
        self.assert_clean(cm.exception)

    def test_garbage_status_line(self):
        w = self.raw_wallet(lambda c: (read_request(c), c.sendall(b"garbage\r\n\r\n")))
        with self.assertRaises(WalletError) as cm:
            w.new_address("w1")
        self.assert_clean(cm.exception)

    def test_truncated_body(self):
        def handler(c):
            read_request(c)
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\nConnection: close\r\n\r\n"
                      b'{"result": "u')
        w = self.raw_wallet(handler)
        with self.assertRaises(WalletError) as cm:
            w.new_address("w1")
        self.assert_clean(cm.exception)

    def test_truncated_chunked_body(self):
        def handler(c):
            read_request(c)
            c.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
                      b'20\r\n{"result": "u')
        w = self.raw_wallet(handler)
        with self.assertRaises(WalletError) as cm:
            w.new_address("w1")
        self.assert_clean(cm.exception)

    def test_truncated_http_error_body(self):
        def handler(c):
            read_request(c)
            c.sendall(b"HTTP/1.1 500 Err\r\nContent-Length: 100\r\nConnection: close\r\n\r\n{")
        w = self.raw_wallet(handler)
        with self.assertRaises(WalletError) as cm:
            w.new_address("w1")
        self.assertIn("500", str(cm.exception))
        self.assert_clean(cm.exception)

    def test_server_stalls_after_headers(self):
        def handler(c):
            read_request(c)
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\n{")
            time.sleep(0.8)
        w = self.raw_wallet(handler, timeout=0.2)
        t0 = time.time()
        with self.assertRaises(WalletError) as cm:
            w.new_address("w1")
        self.assertLess(time.time() - t0, 0.7)
        self.assert_clean(cm.exception)

    def test_invalid_utf8_and_odd_bodies(self):
        srv = self.start_fake()
        w = Wallet("http://user:%s@127.0.0.1:%d" % (PASSWORD, srv.server_address[1]), timeout=2)
        bodies = [b'{"result": "u\xff\xfe", "error": null}', b"", b" ", b"null", b"[]", b"{}", b"5", b'"x"',
                  b'{"result": "utest1a"', b'\xef\xbb\xbf', b"\x00\x01", b'{"error": null}',
                  b'{"result": "utest1a", "error": null} trailing', b"NaN"]
        for body in bodies:
            srv.replies["getnewaddress"] = (200, body, {})
            with self.assertRaises(WalletError, msg=repr(body)) as cm:
                w.new_address("w1")
            self.assert_clean(cm.exception)

    def test_deeply_nested_json_is_wallet_error(self):
        srv = self.start_fake()
        w = Wallet("http://user:%s@127.0.0.1:%d" % (PASSWORD, srv.server_address[1]), timeout=2)
        srv.replies["getnewaddress"] = (200, b"[" * 200000, {})
        with self.assertRaises(WalletError):
            w.new_address("w1")

    def test_minimal_valid_answers_accepted(self):
        srv = self.start_fake()
        w = Wallet("http://user:%s@127.0.0.1:%d" % (PASSWORD, srv.server_address[1]), timeout=2)
        for body in (b'{"result": "utest1a"}', b'{"result": "utest1a", "error": null, "id": 7, "x": [1]}',
                     b'  {"id": 1, "error": null, "result": "utest1a"}\n'):
            srv.replies["getnewaddress"] = (200, body, {})
            self.assertEqual(w.new_address("w1"), "utest1a")

    def test_error_object_variants(self):
        srv = self.start_fake()
        w = Wallet("http://user:%s@127.0.0.1:%d" % (PASSWORD, srv.server_address[1]), timeout=2)
        for body in ('{"result": "utest1a", "error": {"code": -1}}', '{"result": null, "error": "boom"}',
                     '{"result": null, "error": {"message": null}}', '{"result": null, "error": {"message": 5}}',
                     '{"result": null, "error": [1]}', '{"result": "utest1a", "error": {"message": "x"}}',
                     '{"result": null, "error": true}'):
            srv.replies["getnewaddress"] = (200, body, {})
            with self.assertRaises(WalletError, msg=body) as cm:
                w.new_address("w1")
            self.assert_clean(cm.exception)

    def test_http_status_variants(self):
        srv = self.start_fake()
        w = Wallet("http://user:%s@127.0.0.1:%d" % (PASSWORD, srv.server_address[1]), timeout=2)
        for status in (400, 401, 403, 404, 500, 503):
            srv.replies["getnewaddress"] = (status, "", {})
            with self.assertRaises(WalletError) as cm:
                w.new_address("w1")
            self.assertIn(str(status), str(cm.exception))
        srv.replies["getnewaddress"] = (404, {"result": None, "error": {"code": -18, "message": "Requested wallet does not exist"}}, {})
        with self.assertRaises(WalletError) as cm:
            w.new_address("w1")
        self.assertIn("Requested wallet does not exist", str(cm.exception))
        # 2xx с телом ошибки тоже ошибка, 204 без тела - тоже
        srv.replies["getnewaddress"] = (204, "", {})
        with self.assertRaises(WalletError):
            w.new_address("w1")

    def test_wrong_content_type_with_html_body(self):
        srv = self.start_fake()
        w = Wallet("http://user:%s@127.0.0.1:%d" % (PASSWORD, srv.server_address[1]), timeout=2)
        for ctype in ("text/html", "text/plain; charset=latin-1", "image/png", "application/octet-stream"):
            srv.replies["getnewaddress"] = (200, "<html>captive portal</html>", {"Content-Type": ctype})
            with self.assertRaises(WalletError) as cm:
                w.new_address("w1")
            self.assert_clean(cm.exception)

    def test_redirects_not_followed_and_credentials_not_forwarded(self):
        target = self.start_fake()
        target.replies["*"] = ok('"%s"' % ADDR)[:2] + ({},)
        srv = self.start_fake()
        w = Wallet("http://user:%s@127.0.0.1:%d" % (PASSWORD, srv.server_address[1]), timeout=2)
        for status in (301, 302, 303, 307, 308):
            srv.requests.clear()
            srv.replies["getnewaddress"] = (status, "", {"Location": "http://127.0.0.1:%d/x" % target.server_address[1]})
            with self.assertRaises(WalletError, msg=status) as cm:
                w.new_address("w1")
            self.assertIn(str(status), str(cm.exception))
            self.assert_clean(cm.exception)
            self.assertEqual(len(srv.requests), 1)
        self.assertEqual(target.requests, [])

    def test_redirect_on_pay_does_not_resend_money_request(self):
        srv = self.start_fake()
        w = Wallet("http://user:%s@127.0.0.1:%d" % (PASSWORD, srv.server_address[1]), timeout=2)
        srv.replies["z_sendmany"] = (307, "", {"Location": "http://127.0.0.1:%d/" % srv.server_address[1]})
        with self.assertRaises(WalletError):
            w.pay("w1", ADDR, [(ADDR2, 5, "1")])
        self.assertEqual(len(srv.requests), 1)

    def test_environment_proxy_is_ignored(self):
        proxy = socket.socket()
        proxy.bind(("127.0.0.1", 0))
        proxy.listen(5)
        proxy.setblocking(False)
        self.addCleanup(proxy.close)
        purl = "http://127.0.0.1:%d" % proxy.getsockname()[1]
        srv = self.start_fake()
        srv.replies["getnewaddress"] = ok('"%s"' % ADDR)[:2] + ({},)
        env = {k: purl for k in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")}
        with mock.patch.dict(os.environ, env):
            os.environ.pop("no_proxy", None)
            os.environ.pop("NO_PROXY", None)
            # прокси из окружения читаются при создании opener: загружаем свежую копию модуля
            spec = importlib.util.spec_from_file_location("wallet_fresh_copy", wallet_module.__file__)
            fresh = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(fresh)
            w = fresh.Wallet("http://user:%s@127.0.0.1:%d" % (PASSWORD, srv.server_address[1]), timeout=2)
            self.assertEqual(w.new_address("w1"), ADDR)
        with self.assertRaises(BlockingIOError):
            proxy.accept()
        self.assertEqual(len(srv.requests), 1)

    def test_nothing_written_to_stdout_or_stderr(self):
        srv = self.start_fake()
        w = Wallet("http://user:%s@127.0.0.1:%d" % (PASSWORD, srv.server_address[1]), timeout=2)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            srv.replies["getnewaddress"] = ok('"%s"' % ADDR)[:2] + ({},)
            w.new_address("w1")
            for status, body in ((200, '{"result": null, "error": {"message": "x"}}'), (500, "<html>"),
                                 (200, "not json"), (302, ""), (401, "")):
                srv.replies["getnewaddress"] = (status, body, {})
                with self.assertRaises(WalletError):
                    w.new_address("w1")
            srv.replies["createwallet"] = ok("{}")[:2] + ({},)
            w.create_watch_account("w1", VKEY, 5)
            srv.replies["listtransactions"] = ok("[]")[:2] + ({},)
            w.incoming("w1")
            srv.replies["z_sendmany"] = ok('"opid-1"')[:2] + ({},)
            srv.replies["z_waitforoperation"] = ok('{"status":"failed"}')[:2] + ({},)
            with self.assertRaises(WalletError):
                w.pay("w1", ADDR, [(ADDR2, 5, "1")])
            with self.assertRaises(ValueError):
                w.pay("w1", ADDR, [])
            dead = socket.socket()
            dead.bind(("127.0.0.1", 0))
            port = dead.getsockname()[1]
            dead.close()
            with self.assertRaises(WalletError):
                Wallet("http://u:p@127.0.0.1:%d" % port, timeout=1).new_address("w1")
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))

    def test_no_resource_warnings_on_error_paths(self):
        srv = self.start_fake()
        w = Wallet("http://user:%s@127.0.0.1:%d" % (PASSWORD, srv.server_address[1]), timeout=2)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            for status, body in ((500, '{"error": {"message": "x"}}'), (401, ""), (302, ""), (200, "not json")):
                srv.replies["getnewaddress"] = (status, body, {})
                with self.assertRaises(WalletError):
                    w.new_address("w1")
            gc.collect()
        self.assertEqual([str(c.message) for c in caught if issubclass(c.category, ResourceWarning)], [])

    def test_repeated_calls_and_wallet_reuse(self):
        srv = self.start_fake()
        srv.replies["getnewaddress"] = ok('"%s"' % ADDR)[:2] + ({},)
        w = Wallet("http://user:%s@127.0.0.1:%d" % (PASSWORD, srv.server_address[1]), timeout=2)
        for _ in range(5):
            self.assertEqual(w.new_address("w1"), ADDR)
        self.assertEqual(len(srv.requests), 5)
        self.assertEqual(len({r["auth"] for r in srv.requests}), 1)

    def test_error_text_masks_password_in_all_forms_and_chain(self):
        srv = self.start_fake()
        pw = "p@ss:w/rd%41"
        w = Wallet("http://user:%s@127.0.0.1:%d" % (urllib.parse.quote(pw, safe=""), srv.server_address[1]), timeout=2)
        for status, body in ((200, {"result": None, "error": {"code": 1, "message": "echo " + pw}}),
                             (500, {"result": None, "error": {"code": 1, "message": "echo " + pw + pw}}),
                             (200, {"result": None, "error": {"code": 1, "message": "echo " + pw.upper()}})):
            srv.replies["getnewaddress"] = (status, body, {})
            with self.assertRaises(WalletError) as cm:
                w.new_address("w1")
            self.assertNotIn(pw, str(cm.exception))
            self.assertIn("echo", str(cm.exception))

    def test_listing_a_huge_response_is_not_part_of_error_text(self):
        srv = self.start_fake()
        w = Wallet("http://user:%s@127.0.0.1:%d" % (PASSWORD, srv.server_address[1]), timeout=2)
        srv.replies["getnewaddress"] = (500, "A" * 100000, {})
        with self.assertRaises(WalletError) as cm:
            w.new_address("w1")
        self.assertLess(len(str(cm.exception)), 1000)


class WalletT006ReviewTest(WalletBase):
    OK_WAIT = '{"result": {"status":"success","result":{"txid":"%s"}}, "error": null}' % TXID
    REC = [(ADDR2, 5, "1")]

    def setUp(self):
        self.srv = self.start_fake()
        self.w = Wallet("http://user:%s@127.0.0.1:%d" % (PASSWORD, self.srv.server_address[1]), timeout=2)
        self.srv.replies["z_sendmany"] = (200, ok('"opid-1"')[1], {})
        self.srv.replies["z_waitforoperation"] = (200, self.OK_WAIT, {})

    def methods(self):
        return [json.loads(r["raw"])["method"] for r in self.srv.requests]

    def listing(self, rows, status=200):
        self.srv.replies["listtransactions"] = (status, '{"result": %s, "error": null}' % json.dumps(rows), {})

    def row(self, i=0, **kw):
        r = {"category": "receive", "address": ADDR, "amount": 1, "confirmations": 3,
             "txid": "%064x" % i, "vout": 0}
        r.update(kw)
        return r

    # --- PaymentPending ---
    def test_pending_cases_keep_opid_and_pay_is_not_repeated(self):
        for body, status in (('{"result": null, "error": null}', 200),
                             (ok('{"status":"executing"}')[1], 200),
                             (ok('{"status":"queued"}')[1], 200),
                             ("boom", 500), ("not json", 200),
                             (ok('{"status":"success","result":{"txid":"abc"}}')[1], 200)):
            self.srv.requests.clear()
            self.srv.replies["z_waitforoperation"] = (status, body, {})
            with self.assertRaises(PaymentPending, msg=body) as cm:
                self.w.pay("w1", ADDR, self.REC)
            self.assertEqual(cm.exception.opid, "opid-1")
            self.assertIn("payment status unknown, operation opid-1", str(cm.exception))
            self.assertIsInstance(cm.exception, WalletError)
            self.assertEqual(self.methods().count("z_sendmany"), 1)

    def test_pending_on_dropped_connection(self):
        calls = []

        def handler(c):
            read_request(c)
            calls.append(1)
            if len(calls) == 1:
                body = b'{"result": "opid-7", "error": null}'
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(body) + body)
        w = self.raw_wallet(handler)
        with self.assertRaises(PaymentPending) as cm:
            w.pay("w1", ADDR, self.REC)
        self.assertEqual(cm.exception.opid, "opid-7")

    def test_pending_on_timeout(self):
        with mock.patch.object(wallet_module._OPENER, "open", side_effect=socket.timeout()):
            with self.assertRaises(PaymentPending) as cm:
                self.w.wait_payment("w1", "opid-1", 5)
        self.assertEqual(cm.exception.opid, "opid-1")

    def test_failed_status_is_plain_wallet_error(self):
        self.srv.replies["z_waitforoperation"] = (200, ok('{"status":"failed","error":{"message":"No funds"}}')[1], {})
        with self.assertRaises(WalletError) as cm:
            self.w.pay("w1", ADDR, self.REC)
        self.assertNotIsInstance(cm.exception, PaymentPending)
        self.assertIn("No funds", str(cm.exception))

    def test_wait_payment_repeat_does_not_send(self):
        self.srv.replies["z_waitforoperation"] = (200, '{"result": null, "error": null}', {})
        with self.assertRaises(PaymentPending) as cm:
            self.w.pay("w1", ADDR, self.REC)
        self.srv.replies["z_waitforoperation"] = (200, self.OK_WAIT, {})
        self.srv.requests.clear()
        self.assertEqual(self.w.wait_payment("w1", cm.exception.opid), "ab" * 32)
        self.assertEqual(self.methods(), ["z_waitforoperation"])

    def test_send_returns_opid_and_does_not_wait(self):
        self.assertEqual(self.w.send("w1", ADDR, self.REC), "opid-1")
        self.assertEqual(self.methods(), ["z_sendmany"])

    def test_opid_and_wait_validation(self):
        for opid in ("", "x", "opid-", "opid-XYZ", "opid-" + "a" * 65, "opid-1\n", None, 5):
            with self.assertRaises(ValueError, msg=repr(opid)):
                self.w.wait_payment("w1", opid)
        for wait in (0, 601, -1, True, 1.5, "5", None):
            with self.assertRaises(ValueError, msg=repr(wait)):
                self.w.wait_payment("w1", "opid-1", wait)
            with self.assertRaises(ValueError, msg=repr(wait)):
                self.w.pay("w1", ADDR, self.REC, wait)
        self.assertEqual(self.srv.requests, [])

    def test_recipient_shape_errors_are_value_errors(self):
        for recs in ([(ADDR2, 5)], [(ADDR2, 5, 7)], [5], [None], [(ADDR2, 5, "1", 1)]):
            with self.assertRaises(ValueError, msg=repr(recs)):
                self.w.pay("w1", ADDR, recs)
        self.assertEqual(self.srv.requests, [])

    def test_pay_above_limit_is_rejected_before_network(self):
        with self.assertRaises(ValueError):
            self.w.pay("w1", ADDR, [(ADDR2, MAX_ZAT + 1, "1")])
        self.assertEqual(self.srv.requests, [])
        with self.assertRaises(ValueError):
            zat_to_zec_literal(MAX_ZAT + 1)

    # --- incoming ---
    def test_incoming_reads_all_pages(self):
        rows = [self.row(i) for i in range(250)]

        calls = []

        def fake_call(method, params, wallet=None, **kw):
            calls.append(params)
            return rows[params[2]:params[2] + params[1]]
        with mock.patch.object(self.w, "_call", side_effect=fake_call):
            got = self.w.incoming("w1")
        self.assertEqual(len(got), 250)
        self.assertEqual(calls, [["*", 100, 0], ["*", 100, 100], ["*", 100, 200]])

    def test_incoming_exactly_100_makes_second_empty_request(self):
        calls = []

        def fake_call(method, params, wallet=None, **kw):
            calls.append(params)
            return [self.row(i) for i in range(100)] if params[2] == 0 else []
        with mock.patch.object(self.w, "_call", side_effect=fake_call):
            self.assertEqual(len(self.w.incoming("w1")), 100)
        self.assertEqual(calls, [["*", 100, 0], ["*", 100, 100]])

    def test_incoming_page_guard(self):
        calls = []

        def fake_call(method, params, wallet=None, **kw):
            calls.append(params)
            return [{"category": "send"}] * 100
        with mock.patch.object(self.w, "_call", side_effect=fake_call):
            self.assertEqual(self.w.incoming("w1"), [])  # не ошибка: учёт не должен вставать
        self.assertEqual(len(calls), 100)

    def test_incoming_exactly_page_limit_returns_rows(self):
        def fake_call(method, params, wallet=None, **kw):
            return [self.row(params[2] + i) for i in range(100)] if params[2] < 10000 else []
        with mock.patch.object(self.w, "_call", side_effect=fake_call):
            self.assertEqual(len(self.w.incoming("w1")), 10000)

    def test_incoming_drops_duplicate_from_shifted_window(self):
        rows = [self.row(i) for i in range(150)]

        def fake_call(method, params, wallet=None, **kw):
            shift = 1 if params[2] else 0  # между страницами пришёл новый платёж
            return rows[params[2] - shift:params[2] - shift + params[1]]
        with mock.patch.object(self.w, "_call", side_effect=fake_call):
            got = self.w.incoming("w1")
        keys = [(t["txid"], t["output_index"]) for t in got]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(len(got), 150)

    # --- send: ответ пропал ---
    def test_send_lost_answer_is_pending_without_opid(self):
        for status, body in ((200, "not json"), (200, '{"result": "OPID-XYZ", "error": null}'),
                             (200, '{"result": null, "error": null}')):
            self.srv.requests.clear()
            self.srv.replies["z_sendmany"] = (status, body, {})
            for call in (self.w.send, self.w.pay):
                with self.assertRaises(PaymentPending, msg=body) as cm:
                    call("w1", ADDR, self.REC)
                self.assertIsNone(cm.exception.opid)
            self.assertEqual(self.methods(), ["z_sendmany"] * 2)
        with mock.patch.object(wallet_module._OPENER, "open", side_effect=socket.timeout()):
            with self.assertRaises(PaymentPending) as cm:
                self.w.send("w1", ADDR, self.REC)
        self.assertIsNone(cm.exception.opid)

    def test_send_refused_or_rejected_is_plain_error(self):
        self.srv.replies["z_sendmany"] = (
            200, '{"result": null, "error": {"code": -6, "message": "Insufficient funds"}}', {})
        with self.assertRaises(WalletError) as cm:
            self.w.send("w1", ADDR, self.REC)
        self.assertNotIsInstance(cm.exception, PaymentPending)
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        with self.assertRaises(WalletError) as cm:
            Wallet("http://u:p@127.0.0.1:%d" % port, timeout=2).send("w1", ADDR, self.REC)
        self.assertNotIsInstance(cm.exception, PaymentPending)

    # --- суммы ---
    def test_huge_amounts_fail_fast(self):
        for lit in ("1e999990", "1e999999999", "1e-999999999", "21000000.00000001", "-1e999999999"):
            self.srv.replies["listtransactions"] = (200, '{"result": [{"category":"receive","address":"%s",'
                                                    '"amount":%s,"confirmations":1,"txid":"%s","vout":0}],'
                                                    ' "error": null}' % (ADDR, lit, TXID), {})
            t = time.monotonic()
            with self.assertRaises(WalletError, msg=lit):
                self.w.incoming("w1")
            self.assertLess(time.monotonic() - t, 1, lit)
        for v in (Decimal("21000000.00000001"), Decimal("1e999999999"), Decimal("NaN"), 21000001, 10 ** 400000):
            with self.assertRaises(ValueError, msg=type(v).__name__):
                zec_to_zat(v)

    # --- memo ---
    def test_bad_memo_becomes_none_and_other_rows_survive(self):
        memos = ["a\x00b", "a\nb", "\ud800", "x" * 600, "я" * 257, 5, ["a"], "", "\x7f", "ok", "я" * 256]
        self.listing([self.row(i, memoStr=m) for i, m in enumerate(memos)])
        got = self.w.incoming("w1")
        self.assertEqual([g["memo"] for g in got], [None] * 9 + ["ok", "я" * 256])

    # --- маскировка и размер ---
    def test_short_password_does_not_garble_text(self):
        w = Wallet("http://user:p@127.0.0.1:%d" % self.srv.server_address[1], timeout=2)
        self.srv.replies["getnewaddress"] = (200, {"result": None, "error": {"message": "payment refused"}}, {})
        with self.assertRaises(WalletError) as cm:
            w.new_address("w1")
        self.assertIn("payment refused", str(cm.exception))

    def test_long_password_masked_and_message_truncated(self):
        pw = "longpassword12"
        w = Wallet("http://user:%s@127.0.0.1:%d" % (pw, self.srv.server_address[1]), timeout=2)
        self.srv.replies["getnewaddress"] = (200, {"result": None, "error": {"message": "x %s %s" % (pw, "y" * 500)}}, {})
        with self.assertRaises(WalletError) as cm:
            w.new_address("w1")
        self.assertNotIn(pw, str(cm.exception))
        self.assertIn("***", str(cm.exception))
        self.assertLessEqual(len(str(cm.exception)), 200)

    def test_response_over_8mb_rejected(self):
        self.srv.replies["getnewaddress"] = (200, b" " * (8 * 1024 * 1024 + 1), {})
        with self.assertRaises(WalletError) as cm:
            self.w.new_address("w1")
        self.assertIn("too large", str(cm.exception))

    # --- новые методы ---
    def test_wallets_and_balance(self):
        self.srv.replies["listwallets"] = (200, ok('["w1", "w2"]')[1], {})
        self.srv.replies["getbalance"] = (200, ok("1.23456789")[1], {})
        self.assertEqual(self.w.wallets(), ["w1", "w2"])
        self.assertEqual(self.w.balance_zat("w1"), 123456789)
        self.assertEqual([r["path"] for r in self.srv.requests], ["/", "/wallet/w1"])
        self.srv.replies["listwallets"] = (200, ok('[1]')[1], {})
        with self.assertRaises(WalletError):
            self.w.wallets()
        self.srv.replies["getbalance"] = (200, ok('"1"')[1], {})
        with self.assertRaises(WalletError):
            self.w.balance_zat("w1")
        with self.assertRaises(ValueError):
            self.w.balance_zat("A/b")


if __name__ == "__main__":
    unittest.main()
