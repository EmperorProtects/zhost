"""Клиент кошелька zecd (JSON-RPC в стиле bitcoind). Только стандартная библиотека.

Синхронизации отдельным вызовом нет: демон zecd синхронизируется сам, а входящие
платежи видны в listtransactions по мере сканирования (confirmations: 0 уже через
30-45 с). waitforsync не используется.

Деньги: ответы разбираются с parse_float=Decimal, ZEC переводится в целые затоши
точным умножением; в запросы суммы пишутся десятичным литералом, без float.
Учётные данные берутся из адреса демона, в тексты исключений и repr не попадают.
Клиент ничего не пишет в stdout/stderr, перенаправления не выполняет.
"""
import base64
import http.client
import json
import re
import secrets
import socket
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal

ZAT = 10 ** 8
MAX_ZAT = 2_100_000_000_000_000  # весь выпуск ZEC; тот же потолок в схеме базы и zhost/shares.py
MAX_MEMO = 512
LIMIT = 8 * 1024 * 1024  # предел размера ответа демона, байт
MAX_PAGES = 100
PAGE = 100
MIN_SECRET = 8  # более короткие строки не маскируются: портят обычный текст
MAX_MSG = 200
_OPID = re.compile(r"opid-[0-9a-f-]{1,64}\Z")
_NAME = re.compile(r"[a-z0-9]{1,32}\Z")
_TXID = re.compile(r"[0-9a-fA-F]{64}\Z")
_ADDR = re.compile(r"[A-Za-z0-9]+\Z")


class WalletError(Exception):
    pass


def zec_to_zat(value):
    """ZEC (Decimal или целое число ZEC) -> целые затоши, без округления.

    Не целое число затоши, NaN/Infinity, |значение| > MAX_ZAT -> ValueError."""
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        raise ValueError("amount must be Decimal or int")
    if isinstance(value, int):
        if abs(value) > MAX_ZAT // ZAT:
            raise ValueError("amount is too large")
        return value * ZAT
    if not value.is_finite():
        raise ValueError("amount is not finite")
    sign, digits, exp = value.as_tuple()
    n = int("".join(map(str, digits)) or "0")  # порядок величины проверяется ниже, до степеней
    if n == 0:
        return 0
    if value.adjusted() > 8:  # больше 10^8 ZEC
        raise ValueError("amount is too large")
    shift = exp + 8
    if shift >= 0:
        zat = n * 10 ** shift
    else:
        if -shift > len(digits) or n % 10 ** -shift:
            raise ValueError("amount has more than 8 decimal places")
        zat = n // 10 ** -shift
    if zat > MAX_ZAT:
        raise ValueError("amount is too large")
    return -zat if sign else zat


def zat_to_zec_literal(zat):
    """Целые затоши -> десятичный литерал ZEC с 8 знаками: 100000 -> '0.00100000'."""
    if isinstance(zat, bool) or not isinstance(zat, int) or not 0 <= zat <= MAX_ZAT:
        raise ValueError("zatoshi must be an int from 0 to MAX_ZAT")
    return "%d.%08d" % (zat // ZAT, zat % ZAT)


class PaymentPending(WalletError):
    """Запрос на отправку мог дойти до демона, итог неизвестен: платёж мог уйти. Не повторять pay.

    opid - номер операции для wait_payment; None, если пропал сам ответ z_sendmany: тогда
    перед повтором сверяться вручную (баланс, входящие у получателя)."""

    def __init__(self, opid):
        super().__init__("payment status unknown, operation %s" % (opid or "id lost"))
        self.opid = opid


class _NoAnswer(WalletError):
    """Запрос мог дойти до демона, но понятного ответа нет."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


class Wallet:
    def __init__(self, url, timeout=30):
        try:
            parts = urllib.parse.urlsplit(url)
            scheme = parts.scheme
            host = parts.netloc.rpartition("@")[2]
            user = urllib.parse.unquote(parts.username or "")
            password = urllib.parse.unquote(parts.password or "")
            parts.port  # проверка номера порта
        except ValueError:
            raise ValueError("invalid wallet url") from None
        if scheme not in ("http", "https") or not host:
            raise ValueError("wallet url must be http or https")
        self._base = "%s://%s" % (scheme, host)
        self._secrets = [s for s in (password,) if s]
        self._auth = None
        if user or password:
            raw = ("%s:%s" % (user, password)).encode("utf-8")
            self._auth = "Basic " + base64.b64encode(raw).decode("ascii")
        self.timeout = timeout

    def __repr__(self):
        return "Wallet(<redacted>)"

    def _scrub(self, text, extra=()):
        text = str(text)
        for s in list(self._secrets) + list(extra):
            if isinstance(s, str) and len(s) >= MIN_SECRET:
                text = text.replace(s, "***")
        return text[:MAX_MSG]

    def _call(self, method, params, wallet=None, timeout=None, hide=(), marks=None):
        path = "/wallet/" + wallet if wallet else "/"
        body = {"jsonrpc": "1.0", "id": 1, "method": method, "params": params}
        text = json.dumps(body)
        for mark, literal in (marks or {}).items():  # сумма остаётся JSON-числом
            text = text.replace('"%s"' % mark, literal)
        data = text.encode("utf-8")
        req = urllib.request.Request(self._base + path, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        if self._auth:
            req.add_header("Authorization", self._auth)
        hide = tuple(hide)
        try:
            with _OPENER.open(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read(LIMIT + 1)
            if len(raw) > LIMIT:
                raise _NoAnswer("wallet %s: response too large" % method)
        except urllib.error.HTTPError as e:
            msg = None
            try:
                err = json.loads(e.read(LIMIT + 1), parse_float=Decimal).get("error")
                msg = err.get("message")
            except Exception:
                pass
            if not isinstance(msg, str):
                msg = "HTTP %d" % e.code
            e.close()
            raise WalletError(self._scrub("wallet %s: %s" % (method, msg), hide)) from None
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError,
                http.client.HTTPException) as e:
            # отказ в соединении - запрос точно не дошёл; всё остальное - мог дойти
            refused = isinstance(getattr(e, "reason", e), ConnectionRefusedError)
            raise (WalletError if refused else _NoAnswer)(
                "wallet %s: daemon unavailable or timed out" % method) from None
        try:
            answer = json.loads(raw, parse_float=Decimal)
            error = answer.get("error")
            result = answer["result"]
        except (ValueError, AttributeError, KeyError, RecursionError):
            raise _NoAnswer("wallet %s: invalid response" % method) from None
        if error:
            msg = error.get("message") if isinstance(error, dict) else None
            raise WalletError(self._scrub("wallet %s: %s" % (method, msg or "error"), hide))
        return result

    def block_count(self):
        height = self._call("getblockcount", [])
        if isinstance(height, bool) or not isinstance(height, int):
            raise WalletError("wallet getblockcount: unexpected result")
        return height

    def create_watch_account(self, name, viewing_key, birthday=None):
        """Счёт только для просмотра (createwallet с ufvk); без birthday - высота минус 100."""
        _check_name(name)
        if not isinstance(viewing_key, str) or not viewing_key:
            raise ValueError("viewing key must be a non-empty string")
        if birthday is None:
            birthday = max(1, self.block_count() - 100)
        if isinstance(birthday, bool) or not isinstance(birthday, int) or birthday < 1:
            raise ValueError("birthday must be a positive int")
        params = [name, True, None, None, None, None, None, None,
                  {"ufvk": viewing_key, "birthday": birthday}]
        self._call("createwallet", params, hide=(viewing_key,))

    def new_address(self, name):
        _check_name(name)
        addr = self._call("getnewaddress", [], wallet=name)
        if not isinstance(addr, str) or not _is_shielded(addr):
            raise WalletError("wallet getnewaddress: unexpected or transparent address")
        return addr

    def owns_address(self, name, address):
        """True, если адрес выведен из ключа кошелька name (z_validateaddress -> ismine).

        Нужно для ZNS: платёж на адрес имени засчитывается, только если ключ просмотра
        машины видит этот адрес. Недопустимый адрес -> False. Наблюдатель, который ещё не
        подхватил свой ключ (первые 30-60 с), тоже отвечает False: вызывающий повторяет."""
        _check_name(name)
        _check_address(address)
        res = self._call("z_validateaddress", [address], wallet=name)
        if not isinstance(res, dict):
            raise WalletError("wallet z_validateaddress: unexpected result")
        if res.get("isvalid") is not True:
            return False
        mine = res.get("ismine")
        if not isinstance(mine, bool):
            raise WalletError("wallet z_validateaddress: unexpected result")
        return mine

    def wallets(self):
        """Имена кошельков, известных демону (listwallets)."""
        names = self._call("listwallets", [])
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise WalletError("wallet listwallets: unexpected result")
        return names

    def balance_zat(self, name):
        _check_name(name)
        try:
            zat = zec_to_zat(self._call("getbalance", [], wallet=name))
        except ValueError:
            raise WalletError("wallet getbalance: unexpected result") from None
        if zat < 0:
            raise WalletError("wallet getbalance: unexpected result")
        return zat

    def incoming(self, name):
        """Все входящие платежи (category == receive) списком словарей; суммы в затоши.

        listtransactions читается постранично (по 100 записей, от новых к старым), записи
        не повторяются: новый платёж между страницами сдвигает окно и даёт дубль.
        memo - текст не длиннее 512 байт без управляющих символов, иначе None: это единственное
        поле, которое пишет плательщик. Остальные неверные поля - WalletError на весь вызов.
        confirmations может быть отрицательным (конфликтующая транзакция): вызывающий
        сам решает, что с этим делать."""
        _check_name(name)
        rows = []
        # shortcut: читаются только 10 000 самых новых записей, старее - молча пропускаются;
        # при таком числе платежей на машину перейти на чтение с запомненного места.
        for _ in range(MAX_PAGES):
            chunk = self._call("listtransactions", ["*", PAGE, len(rows)], wallet=name)
            if not isinstance(chunk, list):
                raise WalletError("wallet listtransactions: unexpected result")
            rows.extend(chunk)
            if len(chunk) < PAGE:
                break
        out, seen = [], set()
        for row in rows:
            try:
                if row["category"] != "receive":
                    continue
                txid, vout, conf = row["txid"], row["vout"], row["confirmations"]
                amount, address = row["amount"], row["address"]
                memo = _clean_memo(row.get("memoStr"))
                if not (isinstance(txid, str) and _TXID.match(txid)):
                    raise ValueError("txid")
                for n in (vout, conf):
                    if isinstance(n, bool) or not isinstance(n, int):
                        raise ValueError("int")
                if vout < 0 or not isinstance(address, str):
                    raise ValueError("vout")
                if isinstance(amount, float):
                    raise ValueError("float")
                zat = zec_to_zat(amount)
                if zat < 0:
                    raise ValueError("negative")
            except (KeyError, TypeError, ValueError, AttributeError):
                raise WalletError("wallet listtransactions: invalid entry") from None
            if (txid.lower(), vout) in seen:
                continue
            seen.add((txid.lower(), vout))
            out.append({"txid": txid.lower(), "output_index": vout, "address": address,
                        "amount_zat": zat, "memo": memo, "confirmations": conf})
        return out

    def send(self, name, from_address, recipients):
        """Запускает одну транзакцию всем получателям [(адрес, затоши, memo_текст)]; возвращает opid.

        После этого платёж мог уйти: судьбу узнают через wait_payment(name, opid), не повторяя send.
        PaymentPending с opid = None - запрос мог дойти, но ответ пропал: send тоже не повторять.
        Обычный WalletError - демон отказал или недоступен: платёж не отправлен."""
        _check_name(name)
        _check_address(from_address)
        if not recipients:
            raise ValueError("no recipients")
        marks, outs = {}, []
        for rec in recipients:
            try:
                address, zat, memo = rec
            except (TypeError, ValueError):
                raise ValueError("recipient must be (address, zatoshi, memo)") from None
            _check_address(address)
            if isinstance(zat, bool) or not isinstance(zat, int) or zat <= 0:
                raise ValueError("amount must be a positive int of zatoshi")
            if memo is not None and not isinstance(memo, str):
                raise ValueError("memo must be a string or None")
            mark = "@@%s@@" % secrets.token_hex(8)
            marks[mark] = zat_to_zec_literal(zat)
            out = {"address": address, "amount": mark}
            if memo:
                raw = memo.encode("utf-8")
                if len(raw) > MAX_MEMO:
                    raise ValueError("memo is longer than 512 bytes")
                out["memo"] = raw.hex()
            outs.append(out)
        try:
            opid = self._call("z_sendmany", [from_address, outs, 1], wallet=name, marks=marks)
        except _NoAnswer:
            raise PaymentPending(None) from None
        if not isinstance(opid, str) or not _OPID.match(opid):
            raise PaymentPending(None)
        return opid

    def wait_payment(self, name, opid, wait=180):
        """Ждёт итог операции и возвращает txid; можно вызывать повторно с тем же opid.

        failed -> WalletError (платёж точно не ушёл); итог неизвестен -> PaymentPending."""
        _check_name(name)
        _check_opid(opid)
        _check_wait(wait)
        try:
            res = self._call("z_waitforoperation", [opid, wait], wallet=name, timeout=wait + 30)
        except WalletError:
            raise PaymentPending(opid) from None
        if not isinstance(res, dict):
            raise PaymentPending(opid)
        if res.get("status") == "failed":
            err = res.get("error")
            msg = err.get("message") if isinstance(err, dict) else None
            raise WalletError(self._scrub("wallet payment failed: %s" % (msg or "failed")))
        if res.get("status") != "success":
            raise PaymentPending(opid)
        result = res.get("result")
        txid = result.get("txid") if isinstance(result, dict) else None
        if not (isinstance(txid, str) and _TXID.match(txid)):
            raise PaymentPending(opid)
        return txid.lower()

    def pay(self, name, from_address, recipients, wait=180):
        """send + wait_payment; возвращает txid. PaymentPending - платёж мог уйти, не повторять."""
        _check_wait(wait)
        return self.wait_payment(name, self.send(name, from_address, recipients), wait)


def _clean_memo(memo):
    """Memo плательщика: пригодная строка или None (пусто, не строка, длинная, управляющие символы)."""
    if not isinstance(memo, str) or not memo:
        return None
    try:
        if len(memo.encode("utf-8")) > MAX_MEMO:
            return None
    except UnicodeEncodeError:
        return None
    if any(c < " " or "\x7f" <= c <= "\x9f" for c in memo):
        return None
    return memo


def _check_wait(wait):
    if isinstance(wait, bool) or not isinstance(wait, int) or not 1 <= wait <= 600:
        raise ValueError("wait must be an int from 1 to 600")


def _check_opid(opid):
    if not isinstance(opid, str) or not _OPID.match(opid):
        raise ValueError("invalid operation id")


def _is_shielded(addr):
    return isinstance(addr, str) and addr[:1] in ("u", "z") and bool(_ADDR.match(addr))


def _check_name(name):
    if not isinstance(name, str) or not _NAME.match(name):
        raise ValueError("wallet name must match [a-z0-9]{1,32}")


def _check_address(addr):
    if not _is_shielded(addr):
        raise ValueError("address must be shielded (u... or z...)")
