"""HTTP-сервис: каркас. Пути, ошибки и авторизация по contracts/http-api.md.

Как добавить обработчик пути: написать функцию handler(req) -> (код, тело) и поставить её
в таблицу ROUTES вместо заглушки not_implemented. Тело: dict/list -> JSON,
bytes -> application/gzip, код 204 -> без тела.
  route(method, pattern, handler, auth=False, max_body=SMALL_BODY, write=None)
  Request: conn, params, query, body, machine, settings, now (целые секунды Unix,
           server.clock()).
  Ошибку для клиента: raise HttpError(код, "текст"). Всё остальное, включая ValueError,
  -> 500 "internal error" без текста исключения.

Транзакция: для путей с записью (write; по умолчанию все методы, кроме GET) перед обработчиком
выполняется BEGIN IMMEDIATE, коммит или откат — по выходу из обработчика. Блокировка записи
держится до конца обработчика: остальные пишущие запросы ждут до 5 с и получают 503 "busy",
поэтому внутри обработчика нельзя ходить по сети (к кошельку) и делать долгие операции.
Пути без записи идут без транзакции.
Обработчик, которому нужен кошелёк, ставится с write=False (POST /machines, POST .../invoices):
сначала вызовы кошелька, потом req.conn.execute("BEGIN IMMEDIATE") и запись; коммит или откат
каркас сделает сам. Всё прочитанное из базы до BEGIN IMMEDIATE перечитать после него.

FR-024: IP-адреса не пишутся. Журнал http.server отключён, client_address и заголовки
прокси не читаются; в stderr при 500 попадают только класс исключения, шаблон пути и кадры
стека (файл:строка функция), без текста исключения.
"""
import argparse
import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import NamedTuple
from urllib.parse import parse_qs

from zhost import db

SMALL_BODY = 64 * 1024
DEPLOY_BODY = 20 * 1024 * 1024  # как length(archive) <= 20971520 в схеме
REQUEST_TIMEOUT = 30  # секунд на один recv: медленный клиент не держит поток вечно
REQUEST_DEADLINE = 60  # секунд на весь запрос от начала обработки
DRAIN_IDLE = 0.5  # пауза в данных, после которой вычитывание тела перед отказом бросают
MAX_CONNECTIONS = 32  # одновременно обрабатываемых соединений
MAX_UPLOADS = 4  # одновременных запросов с телом больше SMALL_BODY
CHUNK = 64 * 1024


class HttpError(Exception):
    """Единственное исключение, текст которого уходит клиенту: {"error": text} с кодом code."""

    def __init__(self, code, text):
        super().__init__(code, text)
        self.code = code
        self.text = text


class _Abort(Exception):
    """Срок запроса или таймаут сокета: закрыть соединение без ответа."""


class Request(NamedTuple):
    conn: object      # sqlite3.Connection; для путей с записью внутри BEGIN IMMEDIATE
    params: dict      # группы из регулярного выражения пути
    query: dict       # параметры строки запроса: имя -> первое значение
    body: bytes
    machine: object   # sqlite3.Row машины для агентских путей, иначе None
    settings: dict    # {"wallet_url": ...}
    now: int          # целые секунды Unix из server.clock()


class Route(NamedTuple):
    method: str
    pattern: object
    handler: object
    auth: bool
    max_body: int
    write: bool


def new_token():
    return secrets.token_urlsafe(32)


def token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def json_body(req):
    """Тело запроса как JSON-объект; иначе HttpError(400, "invalid json")."""
    try:
        data = json.loads(req.body.decode("utf-8"))
    except ValueError:  # JSONDecodeError и UnicodeDecodeError
        raise HttpError(400, "invalid json") from None
    if not isinstance(data, dict):
        raise HttpError(400, "invalid json")
    return data


def not_implemented(req):
    return 501, {"error": "not implemented"}


def route(method, pattern, handler, auth=False, max_body=SMALL_BODY, write=None):
    """Запись таблицы маршрутов. write: нужен ли BEGIN IMMEDIATE (по умолчанию для всех
    методов, кроме GET)."""
    if write is None:
        write = method != "GET"
    return Route(method, re.compile(pattern), handler, auth, max_body, write)


# Номер деплоя — строго 32 hex нижнего регистра.
_ID = r"(?P<id>[0-9a-f]{32})"
_DEPLOY_ID = r"(?P<deploy_id>[0-9a-f]{32})"

ROUTES = [
    route("GET", r"/machines", not_implemented),
    route("POST", r"/machines", not_implemented, write=False),  # кошелёк: см. докстринг модуля
    route("POST", r"/deploys", not_implemented, max_body=DEPLOY_BODY),
    route("GET", rf"/deploys/{_ID}", not_implemented),
    route("POST", rf"/deploys/{_ID}/invoices", not_implemented, write=False),  # кошелёк
    route("GET", rf"/deploys/{_ID}/report", not_implemented),
    route("GET", r"/agent/jobs", not_implemented, auth=True, write=True),  # last_seen
    route("GET", rf"/agent/deploys/{_ID}/archive", not_implemented, auth=True),
    route("POST", rf"/agent/replicas/{_DEPLOY_ID}", not_implemented, auth=True),
]

_BEARER = re.compile(r"Bearer ([A-Za-z0-9_\-]{1,128})")
_LENGTH = re.compile(r"[0-9]{1,12}")


def _encode(code, body):
    if code == 204:
        return None, b""
    if isinstance(body, bytes):
        return "application/gzip", body
    return "application/json", json.dumps(body).encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    server_version = "zhost"
    sys_version = ""
    timeout = REQUEST_TIMEOUT
    _pattern = "-"
    _consumed = False  # тело запроса уже прочитано (или читать его не нужно)

    def version_string(self):
        return self.server_version

    def log_message(self, format, *args):
        pass  # FR-024: встроенный журнал содержит IP клиента

    def setup(self):
        super().setup()
        self.deadline = time.monotonic() + REQUEST_DEADLINE

    def send_error(self, code, message=None, explain=None):
        self._send(code, *_encode(code, {"error": "bad request" if code < 500 else "server error"}))

    def _send(self, code, ctype, payload):
        self.send_response(code)
        if ctype:
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)
        self.close_connection = True

    def _error(self, code, text):
        if not self._consumed:
            self._drain()
        self._send(code, *_encode(code, {"error": text}))

    def _drain(self):
        """Вычитать и выбросить объявленное тело, чтобы клиент увидел ответ, а не обрыв."""
        length = self.headers.get("Content-Length")
        if self.command == "GET" or not length or not _LENGTH.fullmatch(length):
            return
        if int(length) > 2 * DEPLOY_BODY:
            return
        self._consumed = True
        try:
            self._read(int(length), keep=False)
        except (_Abort, HttpError, OSError):
            pass

    def _read(self, n, keep=True):
        out = []
        idle = REQUEST_TIMEOUT if keep else DRAIN_IDLE
        try:
            while n:
                left = self.deadline - time.monotonic()
                if left <= 0:
                    raise _Abort
                self.connection.settimeout(min(idle, left))
                try:
                    chunk = self.rfile.read1(min(CHUNK, n))
                except OSError:  # TimeoutError и обрыв соединения
                    raise _Abort from None
                if not chunk:
                    raise HttpError(400, "incomplete body")
                n -= len(chunk)
                if keep:
                    out.append(chunk)
        finally:
            self.connection.settimeout(REQUEST_TIMEOUT)
        return b"".join(out)

    def _body(self, max_body):
        if self.command != "POST":
            return b""
        length = self.headers.get("Content-Length")
        if length is None:
            raise HttpError(411, "length required")
        if not _LENGTH.fullmatch(length):
            raise HttpError(400, "bad content-length")
        n = int(length)
        if n > max_body:
            raise HttpError(400, "body too large")
        big = n > SMALL_BODY
        if big and not self.server.uploads.acquire(blocking=False):
            self._consumed = True  # без чтения тела
            raise HttpError(503, "busy")
        self._consumed = True
        try:
            return self._read(n)
        finally:
            if big:
                self.server.uploads.release()

    def _handle(self):
        try:
            self._dispatch()
        except HttpError as e:
            self._error(e.code, e.text)
        except (_Abort, ConnectionError):  # срок вышел или клиент ушёл
            self.close_connection = True
        except Exception as e:
            self._fail(e)

    def _fail(self, e):
        if isinstance(e, sqlite3.OperationalError) and "database is locked" in str(e):
            return self._error(503, "busy")
        frames = " ".join(f"{os.path.basename(f.filename)}:{f.lineno} {f.name}"
                          for f in traceback.extract_tb(e.__traceback__))
        print(f"internal error: {type(e).__name__} {self._pattern} {frames}", file=sys.stderr)
        self._error(500, "internal error")

    def _dispatch(self):
        path, _, qs = self.path.split("#", 1)[0].partition("?")
        if not path.startswith("/"):  # абсолютный URI и прочее
            raise HttpError(400, "bad request")
        known = False
        hit = None
        for entry in ROUTES:
            m = entry.pattern.fullmatch(path)
            if m:
                known = True
                if entry.method == self.command:
                    hit = entry
                    break
        if not known:
            raise HttpError(404, "not found")
        if hit is None:
            raise HttpError(405, "method not allowed")
        self._pattern = hit.pattern.pattern
        query = {k: v[0] for k, v in parse_qs(qs).items()}

        conn = db.connect(self.server.db_path)
        try:
            machine = None
            if hit.auth:
                machine = self._machine(conn)
                if machine is None:
                    raise HttpError(401, "unauthorized")
            body = self._body(hit.max_body)
            if hit.write:
                conn.execute("BEGIN IMMEDIATE")
            req = Request(conn, m.groupdict(), query, body, machine, self.server.settings,
                          self.server.clock())
            with conn:
                code, result = hit.handler(req)
                ctype, payload = _encode(code, result)
        finally:
            conn.close()
        self._send(code, ctype, payload)

    def _machine(self, conn):
        m = _BEARER.fullmatch(self.headers.get("Authorization", ""))
        if not m:
            return None
        return conn.execute("SELECT * FROM machine WHERE token_hash = ?",
                            (token_hash(m.group(1)),)).fetchone()

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _handle


class Server(ThreadingHTTPServer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self.uploads = threading.BoundedSemaphore(MAX_UPLOADS)
        self.clock = lambda: int(time.time())

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)  # мест нет: закрыть, не создавая поток
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        # Стандартная реализация печатает адрес клиента и трассировку.
        print(f"connection error: {sys.exc_info()[0].__name__}", file=sys.stderr)


def make_server(db_path, host, port, wallet_url):
    folder = os.path.dirname(db_path)
    if folder:
        os.makedirs(folder, mode=0o700, exist_ok=True)
    conn = db.connect(db_path)  # создать схему до приёма запросов
    conn.execute("PRAGMA journal_mode=WAL")  # читатели не блокируются записью
    conn.close()
    server = Server((host, port), Handler)
    server.db_path = db_path
    server.settings = {"wallet_url": wallet_url}
    return server


def main(argv=None):
    p = argparse.ArgumentParser(prog="zhost.service", description="Сервис хостинга")
    p.add_argument("--db", default="var/zhost.db", help="файл базы SQLite")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--wallet", default=os.environ.get("ZHOST_WALLET"),
                   help="адрес HTTP-интерфейса кошелька (или переменная ZHOST_WALLET)")
    args = p.parse_args(argv)
    if not args.wallet:
        p.error("--wallet or ZHOST_WALLET is required")
    server = make_server(args.db, args.host, args.port, args.wallet)
    print(f"listening on {args.host}:{server.server_address[1]}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
