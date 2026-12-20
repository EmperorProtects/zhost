"""Клиент заказчика: deploy, pay, status, extend, report. Только стандартная библиотека.

Суммы - целые затоши; для показа человеку затоши и ZEC с 8 знаками (целочисленно).
Секреты (адрес кошелька с паролем) не печатаются: тексты ошибок проходят через _scrub.
"""
import argparse
import fnmatch
import io
import json
import os
import re
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from zhost import net, zip321
from zhost.wallet import MAX_ZAT, PaymentPending, Wallet, WalletError

ZAT = 10 ** 8
FEE_ZAT = 10_000
MAX_ARCHIVE = 20 * 1024 * 1024
MAX_RAW = 512 * 1024 * 1024
MAX_RESPONSE = 1024 * 1024
TIMEOUT = 30
UPLOAD_TIMEOUT = 120
POLL_INTERVAL = 3
WAIT_SECONDS = 15 * 60
MAX_PORT = 65535
DEFAULT_MAX_ZAT = 1_000_000  # потолок оплаты по умолчанию: 0.01 ZEC
MAX_LINES = 16
SKIP_DIRS = frozenset((".git", "var", "__pycache__", "node_modules"))
SKIP_FILES = (".env", ".env.*", "*.key", "*.pem", "*.ufvk", "keys.toml", "identity.txt", ".cookie")
_ID = re.compile(r"[0-9a-f]{32}\Z")
_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_ADDR = re.compile(r"[uz][A-Za-z0-9]+\Z")
_ZNS = re.compile(r"[a-z0-9]{1,63}\.zcash\Z")

_sleep = time.sleep
_now = time.time
_monotonic = time.monotonic
_secrets = []


class CliError(Exception):
    pass


def make_wallet(url):
    """Фабрика кошелька; тест подменяет."""
    return Wallet(url)


def _scrub(text):
    text = str(text)
    for s in _secrets:
        text = text.replace(s, "***")
    return text


def _clean(value, limit=300):
    return _CTRL.sub(" ", str(value))[:limit]


def _err(msg):
    print(_scrub(msg), file=sys.stderr)


def zec(zat):
    return "%d.%08d" % (zat // ZAT, zat % ZAT)


def fmt_amount(zat):
    return "%d затоши (%s ZEC)" % (zat, zec(zat))


def fmt_duration(seconds):
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return "%d ч %d мин" % (h, m)
    if m:
        return "%d мин %d с" % (m, s)
    return "%d с" % s


def parse_time(value):
    """Секунды Unix из числа, числа-строки или ISO 8601; иначе None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if not isinstance(value, str):
        return None
    if value.isdigit():
        return int(value)
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def fmt_local(ts):
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return "?"


def check_deploy_id(value):
    if not isinstance(value, str) or not _ID.match(value):
        raise CliError("номер деплоя должен состоять из 32 символов 0-9a-f")
    return value


def _int(value, lo, hi, what):
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise CliError("некорректный ответ сервиса: %s" % what)
    return value


def _text(value, what, allow_none=False):
    if value is None and allow_none:
        return None
    if not isinstance(value, str):
        raise CliError("некорректный ответ сервиса: %s" % what)
    return _clean(value)


def _dict(value, what):
    if not isinstance(value, dict):
        raise CliError("некорректный ответ сервиса: %s" % what)
    return value


# --- HTTP ---------------------------------------------------------------

def _opener():
    try:
        return net.opener()  # без перенаправлений
    except ValueError:
        raise CliError("ZHOST_PROXY должен иметь вид socks5h://host:port") from None
    except OSError:
        raise CliError("не читается файл сертификата из ZHOST_CA") from None


def _service_url():
    url = os.environ.get("ZHOST_SERVICE", "").strip().rstrip("/")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise CliError("задайте адрес сервиса в ZHOST_SERVICE (http://host:port)")
    return url


def _request(method, path, body=None, content_type=None, timeout=TIMEOUT):
    req = urllib.request.Request(_service_url() + path, data=body, method=method)
    if content_type:
        req.add_header("Content-Type", content_type)
    opener = _opener()
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(MAX_RESPONSE + 1)
    except urllib.error.HTTPError as e:
        try:
            raw = e.read(MAX_RESPONSE + 1)
            msg = json.loads(raw).get("error")
        except Exception:
            msg = None
        e.close()
        if not isinstance(msg, str) or not msg:
            msg = "HTTP %d" % e.code
        err = CliError("ошибка сервиса: %s" % _clean(msg))
        err.code = e.code
        raise err from None
    except (urllib.error.URLError, OSError, ValueError):
        raise CliError("сервис недоступен или не ответил вовремя") from None
    if len(raw) > MAX_RESPONSE:
        raise CliError("ответ сервиса слишком большой")
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise CliError("некорректный ответ сервиса: не JSON") from None
    return _dict(data, "ожидался объект")


def _get_deploy(deploy_id):
    return _request("GET", "/deploys/" + deploy_id)


# --- разбор ответов -------------------------------------------------------

def parse_invoice(inv):
    inv = _dict(inv, "счёт")
    lines = inv.get("lines")
    if not isinstance(lines, list):
        raise CliError("некорректный ответ сервиса: строки счёта")
    out = []
    for line in lines:
        line = _dict(line, "строка счёта")
        address = line.get("address")
        if not isinstance(address, str) or not _ADDR.match(address):
            raise CliError("в счёте адрес не shielded (должен начинаться с u или z)")
        zns_name = line.get("zns_name")
        out.append({
            "machine_id": _text(line.get("machine_id"), "machine_id"),
            "address": address,
            "amount_zat": _int(line.get("amount_zat"), 1, MAX_ZAT, "amount_zat"),
            "received_zat": _int(line.get("received_zat", 0), 0, MAX_ZAT, "received_zat"),
            # необязательное поле: ZNS-имя машины, подтверждённое сервисом
            "zns_name": zns_name if isinstance(zns_name, str) and _ZNS.match(zns_name) else None,
        })
    return {"expires": parse_time(inv.get("expires")), "lines": out}


def zingo_uri(inv, deploy_id):
    """Ссылка ZIP-321 на остаток счёта: те же адреса и суммы, что заплатил бы pay, memo =
    номер деплоя, label = ZNS-имя машины. Собирается здесь, из уже проверенных строк, а не
    берётся из ответа сервиса. None, если платить нечего, счёт истёк или строк слишком много."""
    if inv["expires"] is None or inv["expires"] <= _now():
        return None
    due = [(l["address"], l["amount_zat"] - l["received_zat"], deploy_id, l.get("zns_name"))
           for l in inv["lines"] if l["amount_zat"] - l["received_zat"] > 0]
    if not due or len(inv["lines"]) > MAX_LINES:
        return None
    try:
        return zip321.build(due)
    except ValueError:
        return None


def print_zingo(inv, deploy_id):
    uri = zingo_uri(inv, deploy_id)
    if uri:
        print("Оплатить в Zingo: %s" % uri)
    return uri


def _machine_label(line):
    name = line.get("zns_name")
    return "%s (%s)" % (line["machine_id"], name) if name else line["machine_id"]


def print_invoice(inv, deploy_id=None):
    print("Счёт (машина, адрес, сумма):")
    total = 0
    for line in inv["lines"]:
        print("  %s  %s  %s" % (_machine_label(line), line["address"], fmt_amount(line["amount_zat"])))
        total += line["amount_zat"]
    print("Итого: %s" % fmt_amount(total))
    if inv["expires"] is not None:
        print("Счёт действует до %s" % fmt_local(inv["expires"]))
    if deploy_id is not None:
        print_zingo(inv, deploy_id)


# --- архив ----------------------------------------------------------------

def _skip_file(name):
    low = name.lower()
    return any(fnmatch.fnmatchcase(low, pat) for pat in SKIP_FILES)


def _count_files(path):
    return sum(len(files) for _, _, files in os.walk(path, followlinks=False))


def build_archive(folder):
    if not os.path.isdir(folder):
        raise CliError("папка не найдена")
    root = os.path.abspath(folder)
    dockerfile = os.path.join(root, "Dockerfile")
    if os.path.islink(dockerfile) or not os.path.isfile(dockerfile):
        raise CliError("в папке нет файла Dockerfile")
    buf = io.BytesIO()
    total = 0
    skipped = 0
    try:
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                keep = []
                for d in sorted(dirnames):
                    full = os.path.join(dirpath, d)
                    if os.path.islink(full):
                        continue
                    if d in SKIP_DIRS:
                        skipped += _count_files(full)
                    else:
                        keep.append(d)
                dirnames[:] = keep
                for name in sorted(filenames):
                    path = os.path.join(dirpath, name)
                    if _skip_file(name):
                        skipped += 1
                        continue
                    if os.path.islink(path) or not os.path.isfile(path):
                        continue
                    arcname = os.path.relpath(path, root).replace(os.sep, "/")
                    info = tar.gettarinfo(path, arcname=arcname)
                    info.uid = info.gid = 0
                    info.uname = info.gname = ""
                    total += info.size
                    if total > MAX_RAW:
                        raise CliError("папка слишком большая (архив больше 20 МБ)")
                    with open(path, "rb") as f:
                        tar.addfile(info, f)
    except OSError:
        raise CliError("не удалось прочитать папку") from None
    if skipped:
        _err("пропущено файлов (секреты, .git, var, кэши): %d" % skipped)
    data = buf.getvalue()
    if len(data) > MAX_ARCHIVE:
        raise CliError("архив больше 20 МБ")
    return data


# --- команды --------------------------------------------------------------

def cmd_deploy(args):
    if not os.path.isdir(args.folder):
        raise CliError("папка не найдена")
    archive = build_archive(args.folder)
    query = urllib.parse.urlencode({"minutes": args.minutes, "port": args.port})
    if args.zns:
        query += "&zns=1"
    resp = _request("POST", "/deploys?" + query, archive, "application/gzip", UPLOAD_TIMEOUT)
    deploy_id = check_deploy_id(resp.get("deploy_id"))
    print("Номер деплоя: %s" % deploy_id)
    print("Единый адрес: %s/app/%s" % (_service_url(), check_deploy_id(resp.get("public_id"))))
    if args.no_wait:
        return 0
    deadline = _monotonic() + WAIT_SECONDS
    while True:
        info = _get_deploy(deploy_id)
        if info.get("invoice") is not None:
            print_invoice(parse_invoice(info["invoice"]), deploy_id)
            return 0
        replicas = info.get("replicas")
        if isinstance(replicas, list) and replicas and all(
                isinstance(r, dict) and r.get("state") == "failed" for r in replicas):
            for r in replicas:
                _err("машина %s: сборка не удалась: %s" % (
                    _clean(r.get("machine_id")), _clean(r.get("error") or "причина не указана")))
            return 1
        if _monotonic() >= deadline:
            raise CliError("счёт не появился за 15 минут; проверьте позже: status %s" % deploy_id)
        _sleep(POLL_INTERVAL)


def _get_payable(deploy_id):
    """Деплой, а если такого номера нет, - задача (у неё тот же формат счёта)."""
    try:
        return _get_deploy(deploy_id)
    except CliError as e:
        if getattr(e, "code", None) != 404:
            raise
    return _request("GET", "/jobs/" + deploy_id)


def cmd_pay(args):
    deploy_id = args.deploy_id
    info = _get_payable(deploy_id)
    if info.get("invoice") is None:
        raise CliError("счёта ещё нет: приложение не собрано ни на одной машине")
    inv = parse_invoice(info["invoice"])
    due = [(l["address"], l["amount_zat"] - l["received_zat"]) for l in inv["lines"]
           if l["amount_zat"] - l["received_zat"] > 0]
    if not due:
        print("Платить нечего: счёт оплачен.")
        return 0
    if inv["expires"] is None:
        raise CliError("некорректный ответ сервиса: expires")
    if inv["expires"] <= _now():
        raise CliError("счёт истёк; запросите новый: extend %s --minutes N" % deploy_id)
    if len(inv["lines"]) > MAX_LINES:
        raise CliError("в счёте больше %d строк: оплата отменена" % MAX_LINES)
    total = sum(z for _, z in due)
    if total > args.max_zat:
        raise CliError("к оплате %s, это больше потолка %s; платёж не отправлен. "
                       "Если сумма верна, повторите с --max-zat %d" % (
                           fmt_amount(total), fmt_amount(args.max_zat), total))
    url = os.environ.get("ZHOST_WALLET", "").strip()
    if not url:
        if print_zingo(inv, deploy_id):
            raise CliError("задайте адрес кошелька в ZHOST_WALLET (http://логин:пароль@host:port)"
                           " или оплатите по ссылке выше в Zingo")
        raise CliError("задайте адрес кошелька в ZHOST_WALLET (http://логин:пароль@host:port)")
    name = os.environ.get("ZHOST_WALLET_NAME", "").strip() or "customer"
    try:
        wallet = make_wallet(url)
        balance = wallet.balance_zat(name)
        outputs = max(len(due), args.pad)
        # комиссия по ZIP-317: 5000 затоши за действие; действий = выходы + сдача
        fee = max(FEE_ZAT, 5000 * (outputs + 1)) if args.pad else FEE_ZAT
        need = total + max(0, args.pad - len(due)) + fee
        if balance < need:
            raise CliError("недостаточно средств: нужно %s (с комиссией %d затоши), на кошельке %s" % (
                fmt_amount(need - fee), fee, fmt_amount(balance)))
        if 0 < args.pad < len(due):
            _err("Внимание: получателей %d, это больше --pad %d: добивки нет, число машин"
                 " видно по размеру транзакции." % (len(due), args.pad))
        sender = wallet.new_address(name)
        recipients = [(address, zat, deploy_id) for address, zat in due]
        # Добивка: выходы по 1 затоши на свои новые адреса, чтобы по размеру транзакции не
        # было видно, сколько машин оплачено. Снаружи они неотличимы от настоящих. Адрес у
        # каждого свой: кошелёк не принимает один адрес дважды в одной транзакции.
        recipients += [(wallet.new_address(name), 1, None)
                       for _ in range(args.pad - len(recipients))]
        for line in inv["lines"]:
            owed = line["amount_zat"] - line["received_zat"]
            if owed > 0:
                print("  %s  %s  %s" % (_machine_label(line), line["address"], fmt_amount(owed)))
        print("К оплате: %s, получателей: %d" % (fmt_amount(total), len(recipients)))
        opid = wallet.send(name, sender, recipients)
    except PaymentPending as e:
        return _pending(e.opid)
    except (WalletError, ValueError) as e:
        raise CliError("платёж не отправлен: %s" % e) from None
    print("Номер операции: %s" % opid)
    try:
        txid = wallet.wait_payment(name, opid)
    except PaymentPending as e:
        return _pending(e.opid or opid)
    except KeyboardInterrupt:
        return _pending(opid)
    except (WalletError, ValueError) as e:
        raise CliError("платёж не отправлен: %s" % e) from None
    print("Транзакция: %s" % txid)
    return 0


def _pending(opid):
    _err("Исход платежа неизвестен: платёж мог уйти. ПОВТОРЯТЬ pay НЕЛЬЗЯ. "
         "Номер операции: %s. Проверьте баланс и статус: status." % (opid or "неизвестен"))
    return 1


def cmd_job(args):
    archive = build_archive(args.folder)
    resp = _request("POST", "/jobs?max_seconds=%d%s" % (args.max_seconds,
                                                         "&zns=1" if args.zns else ""), archive,
                    "application/gzip", UPLOAD_TIMEOUT)
    job_id = check_deploy_id(resp.get("job_id"))
    print("Номер задачи: %s" % job_id)
    deadline = _monotonic() + args.max_seconds + 600
    while True:
        info = _request("GET", "/jobs/" + job_id)
        state = info.get("state")
        if state == "failed":
            _err("задача не выполнена: %s" % (_clean(info.get("output") or "причина не указана")))
            return 1
        if state == "done" and info.get("invoice") is not None:
            break
        if _monotonic() >= deadline:
            raise CliError("задача не завершилась вовремя; проверьте позже: result %s" % job_id)
        _sleep(POLL_INTERVAL)
    power = _int(info.get("power"), 1, 1024, "power")
    secs = _int(info.get("seconds"), 1, 10 ** 6, "seconds")
    price = _int(info.get("price_zat_hour"), 1, MAX_ZAT, "price_zat_hour")
    cost = _int(info.get("cost_zat"), 1, MAX_ZAT, "cost_zat")
    print("Мощность: %d, время: %d с, цена: %d затоши в час" % (power, secs, price))
    print("Стоимость: %d x %d x %d / 3600 = %s" % (power, secs, price, fmt_amount(cost)))
    print_invoice(parse_invoice(info["invoice"]), job_id)
    print("Оплатить: pay %s; результат: result %s" % (job_id, job_id))
    return 0


_OUT_BAD = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def cmd_result(args):
    info = _request("GET", "/jobs/" + args.job_id)
    output = info.get("output")
    if info.get("state") == "failed":
        _err("задача не выполнена: %s" % _clean(output or "причина не указана"))
        return 1
    if not isinstance(output, str):
        raise CliError("не оплачено: результат выдаётся после оплаты (pay %s)" % args.job_id)
    sys.stdout.write(_OUT_BAD.sub(" ", output))
    if output and not output.endswith("\n"):
        print()
    return 0


def cmd_status(args):
    info = _get_deploy(args.deploy_id)
    replicas = info.get("replicas")
    if not isinstance(replicas, list):
        raise CliError("некорректный ответ сервиса: replicas")
    now = _now()
    print("Единый адрес: %s/app/%s" % (_service_url(), check_deploy_id(info.get("public_id"))))
    if not replicas:
        print("Машин пока нет.")
    for r in replicas:
        r = _dict(r, "машина")
        print("Машина %s" % _text(r.get("machine_id"), "machine_id"))
        print("  адрес приложения: %s" % (_text(r.get("url"), "url", True) or "-"))
        print("  состояние: %s" % _text(r.get("state"), "state"))
        if r.get("available") is not None:
            print("  отвечает: %s" % ("да" if r["available"] is True else "нет"))
        paid = parse_time(r.get("paid_until"))
        if paid is None:
            print("  оплачено до: не оплачено")
        elif paid <= now:
            print("  оплачено до: %s (срок истёк)" % fmt_local(paid))
        else:
            print("  оплачено до: %s (осталось %s)" % (fmt_local(paid), fmt_duration(paid - now)))
        error = _text(r.get("error"), "error", True)
        if error:
            print("  ошибка: %s" % error)
    if info.get("invoice") is not None:
        inv = parse_invoice(info["invoice"])
        print("Счёт (получено / к оплате):")
        for line in inv["lines"]:
            print("  %s  %d / %d затоши" % (_machine_label(line), line["received_zat"], line["amount_zat"]))
        print_zingo(inv, args.deploy_id)
    return 0


def cmd_extend(args):
    resp = _request("POST", "/deploys/%s/invoices" % args.deploy_id,
                    json.dumps({"minutes": args.minutes}).encode(), "application/json")
    print_invoice(parse_invoice(resp.get("invoice")), args.deploy_id)
    return 0


def _fmt_moment(value):
    ts = parse_time(value)
    return fmt_local(ts) if ts is not None else _clean(value)


def cmd_report(args):
    rep = _request("GET", "/deploys/%s/report" % args.deploy_id)
    machines = rep.get("machines")
    if not isinstance(machines, list):
        raise CliError("некорректный ответ сервиса: machines")
    print("Период: %s - %s" % (_fmt_moment(rep.get("from")), _fmt_moment(rep.get("to"))))
    for m in machines:
        m = _dict(m, "машина")
        secs = _int(m.get("available_seconds"), 0, 10 ** 10, "available_seconds")
        share = _int(m.get("share_zat"), 0, MAX_ZAT, "share_zat")
        print("Машина %s: доступна %s (%d с), доля %s" % (
            _text(m.get("machine_id"), "machine_id"), fmt_duration(secs), secs, fmt_amount(share)))
    return 0


# --- разбор аргументов ----------------------------------------------------

class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise CliError(message)


def _minutes(value):
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("minutes должно быть целым числом") from None
    if n < 1:
        raise argparse.ArgumentTypeError("minutes должно быть не меньше 1")
    return n


def _max_zat(value):
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("max-zat должно быть целым числом") from None
    if not 1 <= n <= MAX_ZAT:
        raise argparse.ArgumentTypeError("max-zat вне допустимых границ")
    return n


def _max_seconds(value):
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("max-seconds должно быть целым числом") from None
    if not 1 <= n <= 300:
        raise argparse.ArgumentTypeError("max-seconds должно быть от 1 до 300")
    return n


def _port(value):
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("port должен быть целым числом") from None
    if not 1 <= n <= MAX_PORT:
        raise argparse.ArgumentTypeError("port должен быть от 1 до 65535")
    return n


def _build_parser():
    p = _Parser(prog="zhost.cli", description="Клиент заказчика zhost")
    sub = p.add_subparsers(dest="command", required=True, parser_class=_Parser)
    d = sub.add_parser("deploy", help="отправить папку с Dockerfile")
    d.add_argument("folder")
    d.add_argument("--minutes", type=_minutes, required=True)
    d.add_argument("--port", type=_port, default=8080)
    d.add_argument("--no-wait", action="store_true", help="не ждать счёта")
    zns_help = ("платить на адреса ZNS-имён машин: получателя проверит кошелёк (Zingo), но"
                " адрес имени один на все счета машины; без флага у каждого счёта новый адрес")
    d.add_argument("--zns", action="store_true", help=zns_help)
    j = sub.add_parser("job", help="разовая задача на GPU")
    j.add_argument("folder")
    j.add_argument("--max-seconds", type=_max_seconds, default=120)
    j.add_argument("--zns", action="store_true", help=zns_help)
    r = sub.add_parser("result", help="результат оплаченной задачи")
    r.add_argument("job_id")
    for name, helptext in (("pay", "оплатить текущий счёт"), ("status", "состояние деплоя"),
                           ("extend", "счёт на продление"), ("report", "отчёт о доступности")):
        s = sub.add_parser(name, help=helptext)
        s.add_argument("deploy_id")
        if name == "extend":
            s.add_argument("--minutes", type=_minutes, required=True)
        if name == "pay":
            s.add_argument("--max-zat", type=_max_zat, default=DEFAULT_MAX_ZAT,
                           help="потолок суммы к оплате в затоши (по умолчанию %d)" % DEFAULT_MAX_ZAT)
            s.add_argument("--pad", type=int, choices=range(0, MAX_LINES + 1), default=0,
                           metavar="N", help="добить транзакцию выходами себе до N получателей,"
                           " чтобы скрыть число машин (комиссия растёт: 5000 затоши за выход)")
    return p


_COMMANDS = {"deploy": cmd_deploy, "pay": cmd_pay, "status": cmd_status,
             "extend": cmd_extend, "report": cmd_report, "job": cmd_job,
             "result": cmd_result}


def main(argv=None):
    global _secrets
    _secrets = []
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)  # номер деплоя виден сразу и в конвейере
    wallet_url = os.environ.get("ZHOST_WALLET", "").strip()
    if wallet_url:
        _secrets.append(wallet_url)
        try:
            parts = urllib.parse.urlsplit(wallet_url)
            for s in (parts.password, parts.username,
                      urllib.parse.unquote(parts.password or "")):
                if s and len(s) >= 4 and s not in _secrets:
                    _secrets.append(s)
        except ValueError:
            pass
    try:
        args = _build_parser().parse_args(argv)
        if args.command in ("pay", "status", "extend", "report"):
            check_deploy_id(args.deploy_id)
        elif args.command == "result":
            check_deploy_id(args.job_id)
        return _COMMANDS[args.command](args)
    except CliError as e:
        _err("ошибка: %s" % e if not str(e).startswith("ошибка") else str(e))
        return 1
    except SystemExit as e:  # --help
        return 0 if e.code in (0, None) else 1
    except KeyboardInterrupt:
        _err("прервано")
        return 1


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    sys.exit(main())
