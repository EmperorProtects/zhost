"""Ссылка на оплату по ZIP-321 (zcash:...) для счёта с несколькими получателями.

Её открывает обычный кошелёк (Zingo и другие): все строки счёта уходят одной транзакцией.
Формат (https://zips.z.cash/zip-0321):
  один получатель:  zcash:<адрес>?amount=<ZEC>&memo=<base64url>&label=<имя>
  несколько:        zcash:?address=<а0>&amount=..&memo=..&address.1=<а1>&amount.1=..&memo.1=..
Сумма — десятичные ZEC без лишних нулей, считается из целых затоши без float.
Memo — байты UTF-8 в base64url без '='. Только shielded-адреса (u..., z...).
Только стандартная библиотека.
"""
import base64
import re
import urllib.parse

ZAT = 10 ** 8
MAX_ZAT = 2_100_000_000_000_000  # весь выпуск ZEC; тот же потолок в схеме базы
MAX_MEMO = 512
MAX_LABEL = 128
MAX_PAYMENTS = 16  # как MAX_LINES у клиента
_ADDR = re.compile(r"[uz][A-Za-z0-9]{1,511}\Z")
_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def zec_amount(zat):
    """Целые затоши -> ZEC строкой ZIP-321: 150000000 -> '1.5', 100000 -> '0.001'."""
    if isinstance(zat, bool) or not isinstance(zat, int) or not 1 <= zat <= MAX_ZAT:
        raise ValueError("amount must be an int of zatoshi from 1 to MAX_ZAT")
    whole, frac = divmod(zat, ZAT)
    if not frac:
        return str(whole)
    return ("%d.%08d" % (whole, frac)).rstrip("0")


def memo_param(text):
    """Текст memo -> base64url без '=' (ZIP-321)."""
    raw = text.encode("utf-8")
    if len(raw) > MAX_MEMO:
        raise ValueError("memo is longer than 512 bytes")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def build(payments):
    """payments: [(адрес, затоши, memo или None, label или None)] -> строка zcash:...

    Неверный адрес (прозрачный и любой не u/z), сумма, memo или label -> ValueError."""
    payments = list(payments)
    if not 1 <= len(payments) <= MAX_PAYMENTS:
        raise ValueError("need 1 to %d payments" % MAX_PAYMENTS)
    params = []
    path = ""
    for i, p in enumerate(payments):
        try:
            address, zat, memo, label = p
        except (TypeError, ValueError):
            raise ValueError("payment must be (address, zatoshi, memo, label)") from None
        if not isinstance(address, str) or not _ADDR.match(address):
            raise ValueError("address must be shielded (u... or z...)")
        suffix = "" if i == 0 else ".%d" % i
        if len(payments) == 1:
            path = address
        else:
            params.append("address%s=%s" % (suffix, address))
        params.append("amount%s=%s" % (suffix, zec_amount(zat)))
        if memo is not None:
            if not isinstance(memo, str) or not memo:
                raise ValueError("memo must be a non-empty string or None")
            params.append("memo%s=%s" % (suffix, memo_param(memo)))
        if label is not None:
            if not isinstance(label, str) or not label or len(label) > MAX_LABEL \
                    or _CTRL.search(label):
                raise ValueError("bad label")
            params.append("label%s=%s" % (suffix, urllib.parse.quote(label, safe="")))
    return "zcash:%s?%s" % (path, "&".join(params))
