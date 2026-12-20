"""Схема SQLite сервиса и подключение. Суммы — целые затоши, время — целые секунды."""
import sqlite3

# STRICT не используем: он требует SQLite >= 3.37, а у агента/сервиса на Windows
# версия может быть старее. Типы защищены CHECK(typeof(...)).
# 2100000000000000 — весь выпуск ZEC в затоши: больше быть не может, а без потолка
# арифметика SQL молча уходит во float.
# Длины считаются в байтах через CAST(... AS BLOB): length() и GLOB для текста
# останавливаются на первом NUL-байте, и хвост прошёл бы без проверки.
# Таблица проверок названа checks: слово check зарезервировано в SQL.
#
# ZNS: адрес строки счёта уникален только внутри счёта. Машина с подтверждённым ZNS-именем
# (machine_zns.status = 'verified') получает в каждом счёте один и тот же адрес этого имени,
# чтобы кошелёк заказчика (Zingo) мог проверить получателя по ZNS. Остальные машины
# по-прежнему получают от кошелька новый адрес на каждую строку.
INVOICE_LINE = """
    invoice_id TEXT NOT NULL REFERENCES invoice(id),
    machine_id TEXT NOT NULL REFERENCES machine(id),
    address TEXT NOT NULL CHECK(address GLOB '[uz]*' AND length(CAST(address AS BLOB)) <= 512
              AND instr(CAST(address AS BLOB), x'00') = 0),
    amount_zat INTEGER NOT NULL CHECK(typeof(amount_zat) = 'integer' AND amount_zat BETWEEN 1 AND 2100000000000000),
    received_zat INTEGER NOT NULL DEFAULT 0
        CHECK(typeof(received_zat) = 'integer' AND received_zat BETWEEN 0 AND 2100000000000000),
    PRIMARY KEY (invoice_id, machine_id),
    UNIQUE(invoice_id, address)
"""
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
              AND instr(CAST(public_id AS BLOB), x'00') = 0),
    -- 1: заказчик попросил адреса ZNS-имён машин (их проверяет кошелёк, но они повторяются
    -- из счёта в счёт); 0: каждой строке счёта новый адрес
    zns INTEGER NOT NULL DEFAULT 0 CHECK(zns IN (0, 1))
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
CREATE TABLE IF NOT EXISTS invoice_line (@INVOICE_LINE@);
CREATE TABLE IF NOT EXISTS machine_zns (
    machine_id TEXT NOT NULL PRIMARY KEY REFERENCES machine(id),
    name TEXT NOT NULL CHECK(typeof(name) = 'text' AND length(name) BETWEEN 1 AND 63
              AND name NOT GLOB '*[^a-z0-9]*'),
    address TEXT NOT NULL CHECK(address GLOB '[uz]*' AND length(CAST(address AS BLOB)) <= 512
              AND address NOT GLOB '*[^A-Za-z0-9]*'),
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'verified', 'rejected')),
    since INTEGER NOT NULL CHECK(typeof(since) = 'integer')
);
CREATE UNIQUE INDEX IF NOT EXISTS machine_zns_verified ON machine_zns(address)
    WHERE status = 'verified';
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
""".replace("@INVOICE_LINE@", INVOICE_LINE)

_LINE_UNIQUE = "UNIQUE(invoice_id, address)"


def _migrate_invoice_line(conn):
    """База до ZNS: адрес строки был UNIQUE по всей таблице. Пересоздать таблицу с новым
    ограничением, сохранив строки (машины и их наблюдатели в кошельке остаются: тот же
    ключ просмотра второй раз не зарегистрировать)."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table'"
                       " AND name = 'invoice_line'").fetchone()
    if row is None or _LINE_UNIQUE in row["sql"]:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table'"
                           " AND name = 'invoice_line'").fetchone()
        if _LINE_UNIQUE not in row["sql"]:  # другой процесс мог успеть раньше
            conn.execute("CREATE TABLE invoice_line_new (%s)" % INVOICE_LINE)
            conn.execute("INSERT INTO invoice_line_new(invoice_id, machine_id, address,"
                         " amount_zat, received_zat) SELECT invoice_id, machine_id, address,"
                         " amount_zat, received_zat FROM invoice_line")
            conn.execute("DROP TABLE invoice_line")
            conn.execute("ALTER TABLE invoice_line_new RENAME TO invoice_line")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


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
    if not any(r["name"] == "zns" for r in conn.execute("PRAGMA table_info(deploy)")):
        conn.close()
        raise RuntimeError("база старой схемы (нет deploy.zns): создайте её заново")
    try:
        _migrate_invoice_line(conn)
    except BaseException:
        conn.close()
        raise
    return conn
