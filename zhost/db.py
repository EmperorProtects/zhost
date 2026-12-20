"""Схема SQLite сервиса и подключение. Суммы — целые затоши, время — целые секунды."""
import sqlite3

# STRICT не используем: он требует SQLite >= 3.37, а у агента/сервиса на Windows
# версия может быть старее. Типы защищены CHECK(typeof(...)).
# 2100000000000000 — весь выпуск ZEC в затоши: больше быть не может, а без потолка
# арифметика SQL молча уходит во float.
# Длины считаются в байтах через CAST(... AS BLOB): length() и GLOB для текста
# останавливаются на первом NUL-байте, и хвост прошёл бы без проверки.
# Таблица проверок названа checks: слово check зарезервировано в SQL.
SCHEMA = """
CREATE TABLE IF NOT EXISTS machine (
    id TEXT NOT NULL PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE
        CHECK(typeof(token_hash) = 'text' AND length(token_hash) = 64
              AND token_hash NOT GLOB '*[^0-9a-f]*'
              AND instr(CAST(token_hash AS BLOB), x'00') = 0),
    price_zat_hour INTEGER NOT NULL
        CHECK(typeof(price_zat_hour) = 'integer' AND price_zat_hour BETWEEN 1 AND 2100000000000000),
    base_url TEXT NOT NULL CHECK(length(CAST(base_url AS BLOB)) <= 256
              AND (base_url GLOB 'http://?*' OR base_url GLOB 'https://?*')
              AND instr(CAST(base_url AS BLOB), x'00') = 0),
    cpus INTEGER NOT NULL CHECK(typeof(cpus) = 'integer'),
    mem_mb INTEGER NOT NULL CHECK(typeof(mem_mb) = 'integer'),
    gpu INTEGER NOT NULL DEFAULT 0 CHECK(typeof(gpu) = 'integer'),
    gpu_power INTEGER NOT NULL DEFAULT 0
        CHECK(typeof(gpu_power) = 'integer' AND gpu_power BETWEEN 0 AND 1024),
    wallet_account INTEGER NOT NULL CHECK(typeof(wallet_account) = 'integer'),
    self_wallet INTEGER NOT NULL DEFAULT 0
        CHECK(typeof(self_wallet) = 'integer' AND self_wallet IN (0, 1)),
    last_seen INTEGER NOT NULL DEFAULT 0 CHECK(typeof(last_seen) = 'integer')
);
CREATE TABLE IF NOT EXISTS pay_address (
    address TEXT NOT NULL PRIMARY KEY CHECK(address GLOB '[uz]*'
              AND length(CAST(address AS BLOB)) <= 512
              AND instr(CAST(address AS BLOB), x'00') = 0),
    machine_id TEXT NOT NULL REFERENCES machine(id),
    used INTEGER NOT NULL DEFAULT 0 CHECK(typeof(used) = 'integer' AND used IN (0, 1)),
    created INTEGER NOT NULL CHECK(typeof(created) = 'integer')
);
CREATE TABLE IF NOT EXISTS deploy (
    id TEXT PRIMARY KEY
        CHECK(typeof(id) = 'text' AND length(id) = 32 AND id NOT GLOB '*[^0-9a-f]*'
              AND instr(CAST(id AS BLOB), x'00') = 0),
    archive BLOB NOT NULL
        CHECK(typeof(archive) = 'blob' AND length(archive) <= 20971520),
    port INTEGER NOT NULL DEFAULT 8080
        CHECK(typeof(port) = 'integer' AND port BETWEEN 1 AND 65535),
    created INTEGER NOT NULL CHECK(typeof(created) = 'integer'),
    public_id TEXT NOT NULL UNIQUE DEFAULT (lower(hex(randomblob(16))))
        CHECK(typeof(public_id) = 'text' AND length(public_id) = 32
              AND public_id NOT GLOB '*[^0-9a-f]*'
              AND instr(CAST(public_id AS BLOB), x'00') = 0)
);
CREATE TABLE IF NOT EXISTS replica (
    deploy_id TEXT NOT NULL REFERENCES deploy(id),
    machine_id TEXT NOT NULL REFERENCES machine(id),
    state TEXT NOT NULL DEFAULT 'assigned'
        CHECK(state IN ('assigned', 'building', 'ready', 'failed', 'running', 'stopped')),
    host_port INTEGER CHECK(host_port IS NULL OR typeof(host_port) = 'integer'),
    error TEXT CHECK(error IS NULL OR length(CAST(error AS BLOB)) <= 4096),
    paid_until INTEGER NOT NULL DEFAULT 0
        CHECK(typeof(paid_until) = 'integer' AND paid_until >= 0),
    PRIMARY KEY (deploy_id, machine_id)
);
CREATE TABLE IF NOT EXISTS invoice (
    id TEXT NOT NULL PRIMARY KEY,
    deploy_id TEXT NOT NULL REFERENCES deploy(id),
    minutes INTEGER NOT NULL CHECK(typeof(minutes) = 'integer' AND minutes > 0),
    created INTEGER NOT NULL CHECK(typeof(created) = 'integer'),
    expires INTEGER NOT NULL CHECK(typeof(expires) = 'integer' AND expires = created + 1800)
);
CREATE TABLE IF NOT EXISTS invoice_line (
    invoice_id TEXT NOT NULL REFERENCES invoice(id),
    machine_id TEXT NOT NULL REFERENCES machine(id),
    address TEXT NOT NULL UNIQUE CHECK(address GLOB '[uz]*' AND length(CAST(address AS BLOB)) <= 512
              AND instr(CAST(address AS BLOB), x'00') = 0),
    amount_zat INTEGER NOT NULL CHECK(typeof(amount_zat) = 'integer' AND amount_zat BETWEEN 1 AND 2100000000000000),
    received_zat INTEGER NOT NULL DEFAULT 0
        CHECK(typeof(received_zat) = 'integer' AND received_zat BETWEEN 0 AND 2100000000000000),
    PRIMARY KEY (invoice_id, machine_id)
);
CREATE TABLE IF NOT EXISTS job (
    deploy_id TEXT NOT NULL PRIMARY KEY REFERENCES deploy(id),
    machine_id TEXT NOT NULL REFERENCES machine(id),
    state TEXT NOT NULL DEFAULT 'queued'
        CHECK(state IN ('queued', 'running', 'done', 'failed')),
    max_seconds INTEGER NOT NULL
        CHECK(typeof(max_seconds) = 'integer' AND max_seconds BETWEEN 1 AND 300),
    seconds INTEGER CHECK(seconds IS NULL OR (typeof(seconds) = 'integer' AND seconds >= 1)),
    power INTEGER NOT NULL CHECK(typeof(power) = 'integer' AND power BETWEEN 1 AND 1024),
    price_zat_hour INTEGER NOT NULL
        CHECK(typeof(price_zat_hour) = 'integer' AND price_zat_hour BETWEEN 1 AND 2100000000000000),
    output TEXT CHECK(output IS NULL OR (length(CAST(output AS BLOB)) <= 65536
              AND instr(CAST(output AS BLOB), x'00') = 0)),
    created INTEGER NOT NULL CHECK(typeof(created) = 'integer')
);
CREATE TABLE IF NOT EXISTS payment (
    txid TEXT NOT NULL,
    output_index INTEGER NOT NULL CHECK(typeof(output_index) = 'integer'),
    machine_id TEXT REFERENCES machine(id),
    address TEXT NOT NULL,
    amount_zat INTEGER NOT NULL CHECK(typeof(amount_zat) = 'integer' AND amount_zat BETWEEN 0 AND 2100000000000000),
    memo TEXT CHECK(memo IS NULL OR length(CAST(memo AS BLOB)) <= 512),
    seen INTEGER NOT NULL CHECK(typeof(seen) = 'integer'),
    PRIMARY KEY (txid, output_index)
);
CREATE TABLE IF NOT EXISTS checks (
    deploy_id TEXT NOT NULL REFERENCES deploy(id),
    machine_id TEXT NOT NULL REFERENCES machine(id),
    ts INTEGER NOT NULL CHECK(typeof(ts) = 'integer'),
    ok INTEGER NOT NULL CHECK(typeof(ok) = 'integer' AND ok IN (0, 1))
);
"""


def connect(path):
    """Новое соединение. Открывать на каждый запрос (соединение привязано к потоку),
    пишущие транзакции держать короткими: вторая запись ждёт не дольше 5 секунд."""
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    if not any(r["name"] == "gpu_power" for r in conn.execute("PRAGMA table_info(machine)")):
        conn.close()
        raise RuntimeError("база старой схемы (нет machine.gpu_power): создайте её заново")
    if not any(r["name"] == "self_wallet" for r in conn.execute("PRAGMA table_info(machine)")):
        conn.close()
        raise RuntimeError("база старой схемы (нет machine.self_wallet): создайте её заново")
    if not any(r["name"] == "public_id" for r in conn.execute("PRAGMA table_info(deploy)")):
        conn.close()
        raise RuntimeError("база старой схемы (нет deploy.public_id): создайте её заново")
    return conn
