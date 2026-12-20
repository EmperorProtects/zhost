"""HTTP-сервис: каркас. Пути, ошибки и авторизация по contracts/http-api.md.

Как добавить обработчик пути: написать функцию handler(req) -> (код, тело) и поставить её
в таблицу ROUTES вместо заглушки not_implemented. Тело: dict/list -> JSON,
bytes -> application/gzip, код 204 -> без тела. Третий элемент кортежа (необязательный) -
словарь заголовков ответа: (302, {}, {"Location": url}).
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
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import NamedTuple
from urllib.parse import parse_qs

from zhost import db, shares, zip321, zns
from zhost.wallet import Wallet, WalletError

SMALL_BODY = 64 * 1024
REPORT_BODY = 1024 * 1024  # отчёт агента о задаче: результат до 64 КБ, в JSON до 6x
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


INVOICE_TTL = 1800  # секунд: expires = created + 30 минут (CHECK в схеме)
ONLINE_WINDOW = 30  # машина «в сети», если опрос не старше 30 секунд
MAX_MINUTES = 10080
MAX_PRICE = 1_000_000_000_000  # затоши в час (10 000 ZEC); сумма строки остаётся ниже потолка схемы
MAX_MACHINES = 64
MAX_JOB_SECONDS = 300
MAX_OUTPUT = 65536  # байт результата задачи
BUILD_DEADLINE = 900  # секунд на сборку, потом копия assigned/building считается failed
LOOP_INTERVAL = 5
_URL = re.compile(r"https?://[^\s\x00-\x1f\x7f]+")
_PORT = re.compile(r"[0-9]{1,5}")
_MINUTES = re.compile(r"[0-9]{1,5}")
_HEADER_BAD = re.compile(r"[\r\n\x00]")
# Допустимые переходы состояния копии по запросу агента (data-model.md).
_TRANSITIONS = {
    "assigned": {"building"},
    "building": {"ready", "failed"},
    "ready": {"running"},
    "running": {"stopped"},
    "stopped": {"running"},
}
_AGENT_STATES = {"building", "ready", "failed", "running", "stopped"}


def _wallet(req):
    wallet = req.settings.get("wallet")
    return wallet if wallet is not None else Wallet(req.settings["wallet_url"])


def _is_int(value, low, high):
    return type(value) is int and low <= value <= high


def _new_id():
    return secrets.token_hex(16)


def _addresses(wallet, machine_ids, fixed=None):
    """Адреса машин {machine_id: address}; вызывать вне транзакции. fixed: {machine_id: адрес
    подтверждённого ZNS-имени} - такой машине новый адрес не нужен."""
    fixed = fixed or {}
    try:
        return {m: fixed.get(m) or wallet.new_address(m) for m in machine_ids}
    except WalletError:
        raise HttpError(503, "wallet unavailable") from None


def _verified_zns(conn):
    """{machine_id: (имя без .zcash, адрес)} машин с подтверждённым ZNS-именем."""
    return {r["machine_id"]: (r["name"], r["address"]) for r in conn.execute(
        "SELECT machine_id, name, address FROM machine_zns WHERE status = 'verified'")}


def _fixed_addresses(conn, machine_ids):
    """{machine_id: адрес ZNS-имени} для машин из machine_ids с подтверждённым именем."""
    zns_rows = _verified_zns(conn)
    return {m: zns_rows[m][1] for m in machine_ids if m in zns_rows}


def _last_invoice(conn, deploy_id):
    """Самый новый счёт деплоя, у которого есть строки, или None."""
    return conn.execute(
        "SELECT i.* FROM invoice i WHERE i.deploy_id = ?"
        " AND EXISTS (SELECT 1 FROM invoice_line l WHERE l.invoice_id = i.id)"
        " ORDER BY i.created DESC, i.rowid DESC LIMIT 1", (deploy_id,)).fetchone()


def _check_counts(conn, deploy_id, machine_id, since):
    """(всего проверок, успешных) машины по деплою с момента since включительно."""
    row = conn.execute(
        "SELECT count(*), coalesce(sum(ok), 0) FROM checks"
        " WHERE deploy_id = ? AND machine_id = ? AND ts >= ?",
        (deploy_id, machine_id, since)).fetchone()
    return row[0], row[1]


def _renewable_machines(conn, deploy_id, history=False):
    """[(machine_id, price)] машин, которые попадают в счёт (select_machines). history=True:
    продление, машины без доступности за прошлый период исключаются; машина без оплаты и без
    проверок в прошлом периоде остаётся (иначе неоплаченный счёт блокировал бы продление)."""
    rows = conn.execute(
        "SELECT r.machine_id, r.state, r.paid_until, m.price_zat_hour FROM replica r"
        " JOIN machine m ON m.id = r.machine_id WHERE r.deploy_id = ? ORDER BY r.machine_id",
        (deploy_id,)).fetchall()
    prev = _last_invoice(conn, deploy_id) if history else None
    uptimes = {}
    for r in rows:
        up = None
        if prev is not None:
            total, ok = _check_counts(conn, deploy_id, r["machine_id"], prev["created"])
            if ok > 0:
                up = shares.uptime_seconds(ok)
            elif total > 0 or r["paid_until"] > prev["created"]:
                up = 0
        uptimes[r["machine_id"]] = up
    chosen = set(shares.select_machines(
        [(r["machine_id"], r["state"], uptimes[r["machine_id"]]) for r in rows]))
    return [(r["machine_id"], r["price_zat_hour"]) for r in rows if r["machine_id"] in chosen]


def _write_lines(conn, invoice_id, minutes, addresses, prices):
    for machine_id, address in addresses.items():
        conn.execute(
            "INSERT INTO invoice_line(invoice_id, machine_id, address, amount_zat)"
            " VALUES (?, ?, ?, ?)",
            (invoice_id, machine_id, address, shares.amount_zat(prices[machine_id], minutes)))


def _invoice_dict(conn, row, now):
    """Счёт для ответа. Строка машины с подтверждённым ZNS-именем, у которой адрес совпадает
    с адресом имени, получает zns_name. zip321_uri - ссылка на оплату остатка всех строк
    одной транзакцией (memo = номер деплоя, label = zns_name); None, если платить нечего
    или счёт истёк (клиент тоже отказывается платить по истёкшему счёту)."""
    lines = conn.execute(
        "SELECT machine_id, address, amount_zat, received_zat FROM invoice_line"
        " WHERE invoice_id = ? ORDER BY machine_id", (row["id"],)).fetchall()
    names = _verified_zns(conn)
    out, payments = [], []
    for r in lines:
        item = dict(r)
        z = names.get(r["machine_id"])
        label = zns.display(z[0]) if z is not None and z[1] == r["address"] else None
        if label is not None:
            item["zns_name"] = label
        out.append(item)
        due = r["amount_zat"] - r["received_zat"]
        if due > 0:
            payments.append((r["address"], due, row["deploy_id"], label))
    uri = None
    if payments and row["expires"] > now:
        try:
            uri = zip321.build(payments)
        except ValueError:  # больше 16 получателей: такой счёт и клиент платить откажется
            uri = None
    return {"id": row["id"], "minutes": row["minutes"], "expires": row["expires"],
            "lines": out, "zip321_uri": uri}


def _resolver(req):
    resolver = req.settings.get("zns")
    return resolver if resolver is not None else zns.Resolver(req.settings.get("zns_urls"))


def machines_register(req):
    data = json_body(req)
    expected = req.settings.get("register_secret")
    if expected:
        given = data.get("secret")
        if not isinstance(given, str) or not hmac.compare_digest(
                given.encode("utf-8"), expected.encode("utf-8")):
            raise HttpError(403, "forbidden")
    price, url, vk = data.get("price_zat_hour"), data.get("base_url"), data.get("viewing_key")
    cpus, mem, gpu = data.get("cpus"), data.get("mem_mb"), data.get("gpu", 0)
    gpu_power = data.get("gpu_power")
    if not _is_int(price, 1, MAX_PRICE):
        raise HttpError(400, "bad price_zat_hour")
    if not (isinstance(url, str) and len(url.encode("utf-8")) <= 256 and _URL.fullmatch(url)):
        raise HttpError(400, "bad base_url")
    if not _is_int(cpus, 1, 2 ** 31) or not _is_int(mem, 1, 2 ** 31):
        raise HttpError(400, "bad cpus or mem_mb")
    if type(gpu) is bool or _is_int(gpu, 0, 1):
        gpu = int(gpu)
    else:
        raise HttpError(400, "bad gpu")
    if gpu == 0:
        gpu_power = 0
    elif gpu_power is None:
        gpu_power = 1
    elif not _is_int(gpu_power, 1, 1024):
        raise HttpError(400, "bad gpu_power")
    if not (isinstance(vk, str) and 1 <= len(vk) <= 2048):
        raise HttpError(400, "bad viewing_key")
    zns_bare = None
    if data.get("zns_name") is not None:
        try:
            zns_bare = zns.normalize(data["zns_name"])
        except ValueError:
            raise HttpError(400, "bad zns_name") from None
    if req.conn.execute("SELECT count(*) FROM machine").fetchone()[0] >= MAX_MACHINES:
        raise HttpError(400, "too many machines")
    zns_address = None
    if zns_bare is not None:  # сеть: до кошелька, чтобы отказ не оставил лишнего наблюдателя
        try:
            zns_address = _resolver(req).resolve(zns_bare)
        except zns.NotShielded:
            raise HttpError(400, "zns address not shielded") from None
        except zns.ZnsError:
            raise HttpError(503, "zns unavailable") from None
        if zns_address is None:
            raise HttpError(400, "zns name not found")
    machine_id = _new_id()
    try:
        _wallet(req).create_watch_account(machine_id, vk)
    except WalletError:
        raise HttpError(503, "wallet unavailable") from None
    token = new_token()
    req.conn.execute("BEGIN IMMEDIATE")
    if req.conn.execute("SELECT count(*) FROM machine").fetchone()[0] >= MAX_MACHINES:
        raise HttpError(400, "too many machines")
    req.conn.execute(
        "INSERT INTO machine(id, token_hash, price_zat_hour, base_url, cpus, mem_mb, gpu,"
        " gpu_power, wallet_account, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0)",
        (machine_id, token_hash(token), price, url, cpus, mem, gpu, gpu_power))
    if zns_bare is None:
        return 201, {"machine_id": machine_id, "token": token}
    # Адрес имени попадёт в счета только после verify_zns: он должен принадлежать ключу
    # просмотра этой машины, иначе платёж заказчика не засчитается.
    req.conn.execute("INSERT INTO machine_zns(machine_id, name, address, status, since)"
                     " VALUES (?, ?, ?, 'pending', ?)", (machine_id, zns_bare, zns_address, req.now))
    return 201, {"machine_id": machine_id, "token": token,
                 "zns_name": zns.display(zns_bare), "zns_status": "pending"}


def machines_list(req):
    rows = req.conn.execute(
        "SELECT id, price_zat_hour, cpus, mem_mb, gpu, gpu_power, last_seen FROM machine"
        " ORDER BY id")
    names = {r["machine_id"]: r for r in req.conn.execute(
        "SELECT machine_id, name, status FROM machine_zns")}
    out = []
    for r in rows:
        item = {"id": r["id"], "price_zat_hour": r["price_zat_hour"], "cpus": r["cpus"],
                "mem_mb": r["mem_mb"], "gpu": r["gpu"], "gpu_power": r["gpu_power"],
                "online": req.now - r["last_seen"] <= ONLINE_WINDOW}
        z = names.get(r["id"])
        if z is not None:  # поля есть только у машин, зарегистрированных с zns_name
            item["zns_name"] = zns.display(z["name"])
            item["zns_status"] = z["status"]
        out.append(item)
    return 200, out


def _check_archive(body):
    if not body.startswith(b"\x1f\x8b"):
        raise HttpError(400, "archive must be tar.gz")


def deploys_create(req):
    qm, qp = req.query.get("minutes"), req.query.get("port", "8080")
    if not (qm and _MINUTES.fullmatch(qm)) or not 1 <= int(qm) <= MAX_MINUTES:
        raise HttpError(400, "bad minutes")
    if not _PORT.fullmatch(qp) or not 1 <= int(qp) <= 65535:
        raise HttpError(400, "bad port")
    _check_archive(req.body)
    machines = req.conn.execute("SELECT id FROM machine WHERE last_seen >= ? ORDER BY id",
                                (req.now - ONLINE_WINDOW,)).fetchall()
    if not machines:
        raise HttpError(400, "no machines online")
    deploy_id = _new_id()
    req.conn.execute("INSERT INTO deploy(id, archive, port, created) VALUES (?, ?, ?, ?)",
                     (deploy_id, req.body, int(qp), req.now))
    for m in machines:
        req.conn.execute("INSERT INTO replica(deploy_id, machine_id) VALUES (?, ?)",
                         (deploy_id, m["id"]))
    # Заказанные минуты хранятся в счёте без строк до тех пор, пока make_invoices не получит
    # адреса и не заполнит строки (схема не имеет отдельного столбца).
    req.conn.execute("INSERT INTO invoice(id, deploy_id, minutes, created, expires)"
                     " VALUES (?, ?, ?, ?, ?)",
                     (_new_id(), deploy_id, int(qm), req.now, req.now + INVOICE_TTL))
    return 201, {"deploy_id": deploy_id}


def deploys_status(req):
    deploy_id = req.params["id"]
    conn = req.conn
    if conn.execute("SELECT 1 FROM deploy WHERE id = ?", (deploy_id,)).fetchone() is None:
        raise HttpError(404, "not found")
    replicas = conn.execute(
        "SELECT r.machine_id, r.state, r.host_port, r.paid_until, r.error, m.base_url"
        " FROM replica r JOIN machine m ON m.id = r.machine_id WHERE r.deploy_id = ?"
        " ORDER BY r.machine_id", (deploy_id,)).fetchall()
    inv = _last_invoice(conn, deploy_id)
    return 200, {
        "deploy_id": deploy_id,
        "replicas": [{"machine_id": r["machine_id"], "state": r["state"],
                      "url": None if r["host_port"] is None
                      else "%s:%d" % (r["base_url"], r["host_port"]),
                      "paid_until": r["paid_until"], "error": r["error"],
                      "available": _available(conn, deploy_id, r)} for r in replicas],
        "invoice": None if inv is None else _invoice_dict(conn, inv, req.now),
    }


def _available(conn, deploy_id, replica):
    """Результат последней проверки (True/False) или None: проверок не было или копия не running."""
    if replica["state"] != "running":
        return None
    row = conn.execute("SELECT ok FROM checks WHERE deploy_id = ? AND machine_id = ?"
                       " ORDER BY ts DESC, rowid DESC LIMIT 1",
                       (deploy_id, replica["machine_id"])).fetchone()
    return None if row is None else bool(row["ok"])


def app_redirect(req):
    """Единый адрес: 302 на любую копию в running, у которой последняя проверка успешна."""
    deploy_id = req.params["id"]
    conn = req.conn
    if conn.execute("SELECT 1 FROM deploy WHERE id = ?", (deploy_id,)).fetchone() is None:
        raise HttpError(404, "not found")
    urls = []
    for r in conn.execute(
            "SELECT r.machine_id, r.state, r.host_port, m.base_url FROM replica r"
            " JOIN machine m ON m.id = r.machine_id WHERE r.deploy_id = ? AND r.state = 'running'"
            " AND r.host_port IS NOT NULL ORDER BY r.machine_id", (deploy_id,)).fetchall():
        url = "%s:%d/" % (r["base_url"], r["host_port"])  # только данные машины, не запроса
        if _available(conn, deploy_id, r) and not _HEADER_BAD.search(url):
            urls.append(url)
    if not urls:
        raise HttpError(503, "no replica available")
    return 302, {}, {"Location": urls[req.now % len(urls)]}


def deploys_report(req):
    deploy_id = req.params["id"]
    conn = req.conn
    if conn.execute("SELECT 1 FROM deploy WHERE id = ?", (deploy_id,)).fetchone() is None:
        raise HttpError(404, "not found")
    inv = _last_invoice(conn, deploy_id)
    if inv is None:
        return 200, {"from": req.now, "to": req.now, "machines": []}
    lines = conn.execute(
        "SELECT l.machine_id, m.price_zat_hour FROM invoice_line l"
        " JOIN machine m ON m.id = l.machine_id WHERE l.invoice_id = ? ORDER BY l.machine_id",
        (inv["id"],)).fetchall()
    machines = []
    for l in lines:
        _, ok = _check_counts(conn, deploy_id, l["machine_id"], inv["created"])
        up = shares.uptime_seconds(ok)
        machines.append({"machine_id": l["machine_id"], "available_seconds": up,
                         "share_zat": shares.share_zat(up, l["price_zat_hour"])})
    return 200, {"from": inv["created"], "to": req.now, "machines": machines}


def invoices_extend(req):
    deploy_id = req.params["id"]
    conn = req.conn
    data = json_body(req)
    minutes = data.get("minutes")
    if not _is_int(minutes, 1, MAX_MINUTES):
        raise HttpError(400, "bad minutes")
    if conn.execute("SELECT 1 FROM deploy WHERE id = ?", (deploy_id,)).fetchone() is None:
        raise HttpError(404, "not found")
    machines = _renewable_machines(conn, deploy_id, history=True)
    if not machines:
        raise HttpError(400, "no machines to invoice")
    ids = [m for m, _ in machines]
    addresses = _addresses(_wallet(req), ids, _fixed_addresses(conn, ids))
    conn.execute("BEGIN IMMEDIATE")
    machines = dict(_renewable_machines(conn, deploy_id, history=True))  # состояние могло смениться
    addresses = {m: a for m, a in addresses.items() if m in machines}
    if not addresses:
        raise HttpError(400, "no machines to invoice")
    invoice_id = _new_id()
    conn.execute("INSERT INTO invoice(id, deploy_id, minutes, created, expires)"
                 " VALUES (?, ?, ?, ?, ?)",
                 (invoice_id, deploy_id, minutes, req.now, req.now + INVOICE_TTL))
    _write_lines(conn, invoice_id, minutes, addresses, machines)
    row = conn.execute("SELECT * FROM invoice WHERE id = ?", (invoice_id,)).fetchone()
    return 201, {"invoice": _invoice_dict(conn, row, req.now)}


def agent_jobs(req):
    req.conn.execute("UPDATE machine SET last_seen = ? WHERE id = ?", (req.now, req.machine["id"]))
    rows = req.conn.execute(
        "SELECT r.deploy_id, d.port, r.state, r.paid_until FROM replica r"
        " JOIN deploy d ON d.id = r.deploy_id WHERE r.machine_id = ? AND r.state != 'failed'"
        " ORDER BY d.created, r.deploy_id", (req.machine["id"],))
    return 200, [dict(r) for r in rows]


def agent_archive(req):
    row = req.conn.execute(
        "SELECT d.archive FROM deploy d WHERE d.id = ? AND (EXISTS (SELECT 1 FROM replica r"
        " WHERE r.deploy_id = d.id AND r.machine_id = ?) OR EXISTS (SELECT 1 FROM job j"
        " WHERE j.deploy_id = d.id AND j.machine_id = ?))",
        (req.params["id"], req.machine["id"], req.machine["id"])).fetchone()
    if row is None:
        raise HttpError(404, "not found")
    return 200, bytes(row["archive"])


def agent_replica(req):
    data = json_body(req)
    state, port, error = data.get("state"), data.get("host_port"), data.get("error")
    if not isinstance(state, str) or state not in _AGENT_STATES:
        raise HttpError(400, "bad state")
    if port is not None and not _is_int(port, 1, 65535):
        raise HttpError(400, "bad host_port")
    if error is not None:
        if not isinstance(error, str):
            raise HttpError(400, "bad error")
        error = error.encode("utf-8")[:4096].decode("utf-8", "ignore")
    row = req.conn.execute("SELECT state, paid_until, host_port FROM replica"
                           " WHERE deploy_id = ? AND machine_id = ?",
                           (req.params["deploy_id"], req.machine["id"])).fetchone()
    if row is None:
        raise HttpError(404, "not found")
    if state != row["state"]:
        if state not in _TRANSITIONS.get(row["state"], ()):
            raise HttpError(409, "invalid transition")
        if state == "running" and row["paid_until"] <= req.now:
            raise HttpError(409, "not paid")
    req.conn.execute(
        "UPDATE replica SET state = ?, host_port = ?, error = ? WHERE deploy_id = ? AND machine_id = ?",
        (state, port if port is not None else row["host_port"], error,
         req.params["deploy_id"], req.machine["id"]))
    return 204, None


def jobs_create(req):
    qs = req.query.get("max_seconds", "120")
    if not _MINUTES.fullmatch(qs) or not 1 <= int(qs) <= MAX_JOB_SECONDS:
        raise HttpError(400, "bad max_seconds")
    _check_archive(req.body)
    m = req.conn.execute(
        "SELECT id, price_zat_hour, gpu_power FROM machine WHERE gpu = 1 AND gpu_power >= 1"
        " AND last_seen >= ? ORDER BY price_zat_hour * gpu_power, id LIMIT 1",
        (req.now - ONLINE_WINDOW,)).fetchone()
    if m is None:
        raise HttpError(400, "no gpu machines online")
    job_id = _new_id()
    req.conn.execute("INSERT INTO deploy(id, archive, created) VALUES (?, ?, ?)",
                     (job_id, req.body, req.now))
    req.conn.execute(
        "INSERT INTO job(deploy_id, machine_id, max_seconds, power, price_zat_hour, created)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (job_id, m["id"], int(qs), m["gpu_power"], m["price_zat_hour"], req.now))
    return 201, {"job_id": job_id}


def _job_paid(conn, job_id):
    """(счёт, оплачен ли полностью) последнего счёта задачи."""
    inv = _last_invoice(conn, job_id)
    if inv is None:
        return None, False
    row = conn.execute("SELECT count(*), coalesce(sum(received_zat >= amount_zat), 0)"
                       " FROM invoice_line WHERE invoice_id = ?", (inv["id"],)).fetchone()
    return inv, row[0] > 0 and row[0] == row[1]


def jobs_status(req):
    job_id = req.params["id"]
    conn = req.conn
    j = conn.execute("SELECT * FROM job WHERE deploy_id = ?", (job_id,)).fetchone()
    if j is None:
        raise HttpError(404, "not found")
    inv, paid = _job_paid(conn, job_id)
    cost = None
    if j["state"] == "done":
        cost = shares.job_cost_zat(j["power"], j["seconds"], j["price_zat_hour"])
    output = j["output"] if paid or j["state"] == "failed" else None  # результат после оплаты
    return 200, {"job_id": job_id, "state": j["state"], "machine_id": j["machine_id"],
                 "power": j["power"], "seconds": j["seconds"],
                 "price_zat_hour": j["price_zat_hour"], "cost_zat": cost,
                 "invoice": None if inv is None else _invoice_dict(conn, inv, req.now),
                 "output": output}


def agent_gpu_jobs(req):
    req.conn.execute("UPDATE machine SET last_seen = ? WHERE id = ?", (req.now, req.machine["id"]))
    rows = req.conn.execute(
        "SELECT deploy_id AS job_id, max_seconds FROM job WHERE machine_id = ? AND state = 'queued'"
        " ORDER BY created, deploy_id", (req.machine["id"],))
    return 200, [dict(r) for r in rows]


_JOB_FROM = {"running": ("queued",), "done": ("queued", "running"),
             "failed": ("queued", "running")}


def agent_gpu_job_report(req):
    data = json_body(req)
    state, seconds, output = data.get("state"), data.get("seconds"), data.get("output")
    if not isinstance(state, str) or state not in _JOB_FROM:
        raise HttpError(400, "bad state")
    j = req.conn.execute("SELECT state, max_seconds FROM job WHERE deploy_id = ? AND machine_id = ?",
                         (req.params["id"], req.machine["id"])).fetchone()
    if j is None:
        raise HttpError(404, "not found")
    if j["state"] not in _JOB_FROM[state]:
        raise HttpError(409, "invalid transition")
    if output is not None and not isinstance(output, str):
        raise HttpError(400, "bad output")
    if output is not None:
        output = output.replace("\x00", "").encode("utf-8")[:MAX_OUTPUT].decode("utf-8", "ignore")
    if state == "done":
        if not _is_int(seconds, 1, j["max_seconds"] + 60):
            raise HttpError(400, "bad seconds")
        output = output or ""
    elif state == "failed":
        output = output or ""
        if not _is_int(seconds, 1, 2 ** 31):
            seconds = None
    if state == "running":
        seconds, output = None, None
    req.conn.execute("UPDATE job SET state = ?, seconds = ?, output = ? WHERE deploy_id = ?",
                     (state, seconds, output, req.params["id"]))
    return 204, None


def make_job_invoices(db_path, wallet, now):
    """Фоновый шаг: счёт задачам в done без счёта. Адрес берётся у кошелька вне транзакции;
    сбой одной задачи не мешает остальным (повтор на следующем шаге)."""
    conn = db.connect(db_path)
    try:
        pending = conn.execute(
            "SELECT deploy_id, machine_id, power, seconds, price_zat_hour FROM job"
            " WHERE state = 'done' AND NOT EXISTS (SELECT 1 FROM invoice i"
            " WHERE i.deploy_id = job.deploy_id) ORDER BY created").fetchall()
        for j in pending:
            try:
                amount = shares.job_cost_zat(j["power"], j["seconds"], j["price_zat_hour"])
                fixed = _fixed_addresses(conn, [j["machine_id"]])
                address = fixed.get(j["machine_id"]) or wallet.new_address(j["machine_id"])
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    if conn.execute("SELECT 1 FROM invoice WHERE deploy_id = ?",
                                    (j["deploy_id"],)).fetchone():
                        continue
                    invoice_id = _new_id()
                    conn.execute("INSERT INTO invoice(id, deploy_id, minutes, created, expires)"
                                 " VALUES (?, ?, 1, ?, ?)",
                                 (invoice_id, j["deploy_id"], now, now + INVOICE_TTL))
                    conn.execute("INSERT INTO invoice_line(invoice_id, machine_id, address,"
                                 " amount_zat) VALUES (?, ?, ?, ?)",
                                 (invoice_id, j["machine_id"], address, amount))
            except Exception as e:  # текст исключения не печатаем
                print(f"job invoices: skipped {type(e).__name__}", file=sys.stderr, flush=True)
    finally:
        conn.close()


def make_invoices(db_path, wallet, now):
    """Фоновый шаг: заполнить строки счёта деплоям, у которых ни одна копия не в assigned/building
    и есть хотя бы одна ready. Адреса берутся у кошелька вне транзакции. Копии, которые строятся
    дольше BUILD_DEADLINE секунд, переводятся в failed. Сбой одного счёта не мешает остальным."""
    conn = db.connect(db_path)
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE replica SET state = 'failed', error = 'build timeout'"
                " WHERE state IN ('assigned', 'building') AND deploy_id IN"
                " (SELECT id FROM deploy WHERE ? - created > ?)", (now, BUILD_DEADLINE))
        pending = conn.execute(
            "SELECT i.id, i.deploy_id, i.minutes, d.created AS deploy_created FROM invoice i"
            " JOIN deploy d ON d.id = i.deploy_id"
            " WHERE NOT EXISTS (SELECT 1 FROM invoice_line l WHERE l.invoice_id = i.id)"
            " AND NOT EXISTS (SELECT 1 FROM replica r WHERE r.deploy_id = i.deploy_id"
            "                 AND r.state IN ('assigned', 'building'))"
            " AND EXISTS (SELECT 1 FROM replica r WHERE r.deploy_id = i.deploy_id"
            "             AND r.state = 'ready') ORDER BY i.created").fetchall()
        for inv in pending:
            try:
                _invoice_one(conn, wallet, now, inv)
            except Exception as e:  # текст исключения не печатаем
                print(f"invoices: skipped {type(e).__name__}", file=sys.stderr, flush=True)
    finally:
        conn.close()


def _invoice_one(conn, wallet, now, inv):
    machines = _renewable_machines(conn, inv["deploy_id"])
    fixed = _fixed_addresses(conn, [m for m, _ in machines])
    addresses = {}
    failed = False
    for m, _ in machines:
        try:
            addresses[m] = fixed.get(m) or wallet.new_address(m)
        except WalletError:
            failed = True
    if failed and (not addresses or now - inv["deploy_created"] <= BUILD_DEADLINE):
        # новый наблюдатель выдаёт адреса не сразу (до минуты); повтор на следующем шаге
        print("invoices: wallet not ready, will retry", file=sys.stderr, flush=True)
        return
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM invoice_line WHERE invoice_id = ?",
                        (inv["id"],)).fetchone():
            return
        busy = conn.execute("SELECT 1 FROM replica WHERE deploy_id = ?"
                            " AND state IN ('assigned', 'building')",
                            (inv["deploy_id"],)).fetchone()
        prices = dict(_renewable_machines(conn, inv["deploy_id"]))
        addresses = {m: a for m, a in addresses.items() if m in prices}
        if busy or not addresses:
            return
        conn.execute("UPDATE invoice SET created = ?, expires = ? WHERE id = ?",
                     (now, now + INVOICE_TTL, inv["id"]))
        _write_lines(conn, inv["id"], inv["minutes"], addresses, prices)


def check_payments(db_path, wallet, now):
    """Фоновый шаг: прочитать входящие платежи всех машин и зачесть их по счетам.
    Сбой кошелька по одной машине не мешает остальным."""
    conn = db.connect(db_path)
    try:
        ids = [r["id"] for r in conn.execute("SELECT id FROM machine ORDER BY id")]
        for machine_id in ids:
            try:
                entries = wallet.incoming(machine_id)
            except WalletError:
                continue
            try:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    for e in entries:
                        _credit(conn, machine_id, e, now)
            except Exception as e:  # сбой одной машины не мешает остальным; текст не печатаем
                print(f"payments: skipped {type(e).__name__}", file=sys.stderr, flush=True)
    finally:
        conn.close()


def _credit(conn, machine_id, e, now):
    amount = e["amount_zat"]
    if e["confirmations"] < 0 or amount == 0:
        return
    cur = conn.execute(
        "INSERT OR IGNORE INTO payment(txid, output_index, machine_id, address, amount_zat,"
        " memo, seen) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (e["txid"], e["output_index"], machine_id, e["address"], amount, e["memo"], now))
    if cur.rowcount != 1:
        return  # этот платёж уже учтён
    # Строка счёта: адрес выхода и memo = номер деплоя. Адрес ZNS-имени повторяется во всех
    # счетах машины, поэтому строку выбирает memo, а из нескольких берётся самая новая
    # (её показывают status и ссылка ZIP-321). zecd пишет в listtransactions не тот адрес,
    # что набрал плательщик, а адрес из одного Orchard-получателя; для адреса имени из
    # нескольких получателей строки не совпадут, поэтому строку с адресом имени машины
    # находим по memo. Выход виден только ключу этой машины, значит деньги её.
    zns_row = conn.execute("SELECT address FROM machine_zns WHERE machine_id = ?"
                           " AND status = 'verified'", (machine_id,)).fetchone()
    line = conn.execute(
        "SELECT l.invoice_id, l.amount_zat, l.received_zat, i.deploy_id FROM invoice_line l"
        " JOIN invoice i ON i.id = l.invoice_id WHERE l.machine_id = ? AND i.deploy_id = ?"
        " AND (l.address = ? OR l.address = ?)"
        " ORDER BY l.address = ? DESC, i.created DESC, i.rowid DESC LIMIT 1",
        (machine_id, e["memo"], e["address"], zns_row["address"] if zns_row else None,
         e["address"])).fetchone()
    if line is None or e["memo"] != line["deploy_id"]:
        return
    received = line["received_zat"] + amount
    conn.execute("UPDATE invoice_line SET received_zat = ? WHERE invoice_id = ? AND machine_id = ?",
                 (received, line["invoice_id"], machine_id))
    rep_row = conn.execute("SELECT paid_until FROM replica WHERE deploy_id = ? AND machine_id = ?",
                           (line["deploy_id"], machine_id)).fetchone()
    if rep_row is None:
        return  # разовая задача: копии нет, срок считать не для чего
    paid_until = rep_row["paid_until"]
    price = conn.execute("SELECT price_zat_hour FROM machine WHERE id = ?",
                         (machine_id,)).fetchone()["price_zat_hour"]
    if line["received_zat"] >= line["amount_zat"]:  # строка уже была оплачена: продлить на новую сумму
        new = shares.new_paid_until(now, paid_until, amount, 1, price)
    else:  # недоплата срок не меняет, пока сумма не набрана
        new = shares.new_paid_until(now, paid_until, received, line["amount_zat"], price)
    conn.execute("UPDATE replica SET paid_until = ? WHERE deploy_id = ? AND machine_id = ?",
                 (new, line["deploy_id"], machine_id))


ZNS_VERIFY_WINDOW = 600  # секунд после регистрации, пока "не мой адрес" может значить "ключ ещё не подхвачен"


def verify_zns(db_path, wallet, now):
    """Фоновый шаг: проверить, что адрес ZNS-имени машины выведен из её ключа просмотра.

    Только тогда адрес имени идёт в счета: иначе заказчик заплатил бы на адрес, которого
    ключ машины не видит, и платёж не засчитался бы. verified - кошелёк подтвердил адрес;
    rejected - кошелёк машины уже работает (выдаёт адреса), прошло ZNS_VERIFY_WINDOW секунд,
    а адрес так и не её. Такая машина работает дальше с новым адресом на каждый счёт."""
    conn = db.connect(db_path)
    try:
        rows = conn.execute("SELECT machine_id, address, since FROM machine_zns"
                            " WHERE status = 'pending' ORDER BY machine_id").fetchall()
        for r in rows:
            try:
                if wallet.owns_address(r["machine_id"], r["address"]):
                    status = "verified"
                elif now - r["since"] > ZNS_VERIFY_WINDOW:
                    wallet.new_address(r["machine_id"])  # WalletError: кошелёк не готов, ждём
                    status = "rejected"
                else:
                    continue
            except (WalletError, ValueError):
                continue
            for attempt in (status, "rejected"):
                try:
                    with conn:
                        conn.execute("BEGIN IMMEDIATE")
                        conn.execute("UPDATE machine_zns SET status = ? WHERE machine_id = ?"
                                     " AND status = 'pending'", (attempt, r["machine_id"]))
                    break
                except sqlite3.IntegrityError:  # адрес уже подтверждён у другой машины
                    continue
    finally:
        conn.close()


HEALTH_TIMEOUT = 3  # секунд на один запрос к копии
HEALTH_BODY = 1024  # больше байт тела не читаем
HEALTH_DEADLINE = HEALTH_TIMEOUT + 2  # общий срок ожидания всех потоков


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # редирект не выполняется: 3xx приходит как HTTPError с кодом < 500


_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def _http_fetch(url):
    """True, если получен ответ HTTP с кодом < 500. Любая ошибка соединения -> False."""
    try:
        with _opener.open(url, timeout=HEALTH_TIMEOUT) as resp:
            resp.read(HEALTH_BODY)
            return resp.status < 500
    except urllib.error.HTTPError as e:
        e.close()
        return e.code < 500
    except Exception:
        return False


def check_health(db_path, now, fetch=None):
    """Фоновый шаг: проверить доступность каждой копии в running с известным host_port.
    Запросы идут вне транзакции, параллельно; результаты пишутся одной короткой транзакцией.
    fetch: (url) -> bool, по умолчанию настоящий GET."""
    fetch = fetch or _http_fetch
    conn = db.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT r.deploy_id, r.machine_id, r.host_port, m.base_url FROM replica r"
            " JOIN machine m ON m.id = r.machine_id"
            " WHERE r.state = 'running' AND r.host_port IS NOT NULL"
            " ORDER BY r.deploy_id, r.machine_id").fetchall()
        targets = [(r["deploy_id"], r["machine_id"], "%s:%d/" % (r["base_url"], r["host_port"]))
                   for r in rows if 1024 <= r["host_port"] <= 65535]
        results = [False] * len(targets)

        def probe(i, url):
            try:
                results[i] = bool(fetch(url))
            except Exception:
                results[i] = False

        threads = [threading.Thread(target=probe, args=(i, t[2]), daemon=True)
                   for i, t in enumerate(targets)]
        for t in threads:
            t.start()
        deadline = time.monotonic() + HEALTH_DEADLINE
        for i, t in enumerate(threads):
            t.join(max(0, deadline - time.monotonic()))
            if t.is_alive():
                results[i] = False  # зависшая проверка считается неуспешной
        snapshot = list(results)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            for (deploy_id, machine_id, _), ok in zip(targets, snapshot):
                conn.execute("INSERT INTO checks(deploy_id, machine_id, ts, ok) VALUES (?, ?, ?, ?)",
                             (deploy_id, machine_id, now, int(ok)))
    finally:
        conn.close()


def _background(db_path, wallet, clock):
    last_health = None
    while True:
        for step in (verify_zns, make_invoices, make_job_invoices, check_payments):
            try:
                step(db_path, wallet, clock())
            except Exception as e:  # текст исключения не печатаем: там могут быть адреса и ключи
                print(f"background error: {step.__name__} {type(e).__name__}", file=sys.stderr)
        now = clock()
        if last_health is None or now - last_health >= shares.CHECK_INTERVAL_SECONDS:
            last_health = now
            try:
                check_health(db_path, now)
            except Exception as e:
                print(f"background error: check_health {type(e).__name__}", file=sys.stderr)
        time.sleep(LOOP_INTERVAL)


# Номер деплоя — строго 32 hex нижнего регистра.
_ID = r"(?P<id>[0-9a-f]{32})"
_DEPLOY_ID = r"(?P<deploy_id>[0-9a-f]{32})"

ROUTES = [
    route("GET", r"/machines", machines_list),
    route("POST", r"/machines", machines_register, write=False),  # кошелёк: см. докстринг модуля
    route("POST", r"/deploys", deploys_create, max_body=DEPLOY_BODY),
    route("GET", rf"/deploys/{_ID}", deploys_status),
    route("POST", rf"/deploys/{_ID}/invoices", invoices_extend, write=False),  # кошелёк
    route("GET", rf"/deploys/{_ID}/report", deploys_report),
    route("GET", rf"/app/{_ID}", app_redirect),
    route("POST", r"/jobs", jobs_create, max_body=DEPLOY_BODY),
    route("GET", rf"/jobs/{_ID}", jobs_status),
    route("GET", r"/agent/gpu-jobs", agent_gpu_jobs, auth=True, write=True),  # last_seen
    route("POST", rf"/agent/gpu-jobs/{_ID}", agent_gpu_job_report, auth=True,
          max_body=REPORT_BODY),
    route("GET", r"/agent/jobs", agent_jobs, auth=True, write=True),  # last_seen
    route("GET", rf"/agent/deploys/{_ID}/archive", agent_archive, auth=True),
    route("POST", rf"/agent/replicas/{_DEPLOY_ID}", agent_replica, auth=True),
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

    def _send(self, code, ctype, payload, headers=None):
        self.send_response(code)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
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
                code, result, *extra = hit.handler(req)
                headers = extra[0] if extra else None
                ctype, payload = _encode(code, result)
        finally:
            conn.close()
        self._send(code, ctype, payload, headers)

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


def make_server(db_path, host, port, wallet_url, register_secret=None, zns_urls=None):
    folder = os.path.dirname(db_path)
    if folder:
        os.makedirs(folder, mode=0o700, exist_ok=True)
    conn = db.connect(db_path)  # создать схему до приёма запросов
    conn.execute("PRAGMA journal_mode=WAL")  # читатели не блокируются записью
    conn.close()
    server = Server((host, port), Handler)
    server.db_path = db_path
    server.settings = {"wallet_url": wallet_url}
    if register_secret:
        server.settings["register_secret"] = register_secret
    if zns_urls:
        server.settings["zns_urls"] = tuple(zns_urls)
    return server


def main(argv=None):
    p = argparse.ArgumentParser(prog="zhost.service", description="Сервис хостинга")
    p.add_argument("--db", default="var/zhost.db", help="файл базы SQLite")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--wallet", default=os.environ.get("ZHOST_WALLET"),
                   help="адрес HTTP-интерфейса кошелька (или переменная ZHOST_WALLET)")
    p.add_argument("--register-secret", default=os.environ.get("ZHOST_REGISTER_SECRET"),
                   help="секрет регистрации машин (или переменная ZHOST_REGISTER_SECRET)")
    p.add_argument("--zns-url", action="append",
                   help="адрес резолвера ZNS, можно несколько (или ZHOST_ZNS_URL через запятую);"
                        " по умолчанию testnet: %s" % ", ".join(zns.DEFAULT_URLS))
    args = p.parse_args(argv)
    if not args.wallet:
        p.error("--wallet or ZHOST_WALLET is required")
    zns_urls = args.zns_url or [u.strip() for u in os.environ.get("ZHOST_ZNS_URL", "").split(",")
                                if u.strip()] or None
    try:
        zns.Resolver(zns_urls)
    except ValueError:
        p.error("--zns-url must be http(s)")
    if not args.register_secret:
        print("warning: machine registration is open (set ZHOST_REGISTER_SECRET)",
              file=sys.stderr, flush=True)
    server = make_server(args.db, args.host, args.port, args.wallet, args.register_secret or None,
                         zns_urls)
    threading.Thread(target=_background, args=(args.db, Wallet(args.wallet), server.clock),
                     daemon=True).start()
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
