"""Клиент резолвера Zcash Names (ZNS): имя -> unified-адрес. Только стандартная библиотека.

Протокол взят из zcashname-sdk (github.com/zcashme/zns-resolver, sdk/typescript/src/zns.ts)
и проверен запросом к testnet-резолверу 2026-12-20:
  POST <url>  {"jsonrpc": "2.0", "id": 1, "method": "resolve", "params": {"query": "<имя>"}}
  -> {"result": {"name", "address", "txid", "height", "last_action", "expires_at"}}
  -> {"result": null}, если имя не зарегистрировано.
Имя передаётся без суффикса .zcash: строчные латинские буквы и цифры, 1-63 символа.
Адреса резолверов пробуются по порядку; к следующему переходим только если ответа нет
(сеть, таймаут, 5xx). Ответ резолвера, даже ошибка, окончательный (как в SDK).

Резолвер видит, какое имя спросили, и IP сервиса. Имя спрашивается один раз, при
регистрации машины; данные заказчиков сюда не попадают.
"""
import json
import re
import socket
import urllib.error
import urllib.request

NETWORKS = {
    "test": ("https://light.zcash.me/zns-testnet",),
    "main": ("https://main.zcashnames.com", "https://light.zcash.me/zns-mainnet"),
}
DEFAULT_URLS = NETWORKS["test"]  # zecd работает только в testnet
SUFFIX = ".zcash"
TIMEOUT = 5  # секунд, как у zns:resolve в Zingo
LIMIT = 64 * 1024  # предел ответа на одно имя, байт
_NAME = re.compile(r"[a-z0-9]{1,63}\Z")
_ADDR = re.compile(r"[A-Za-z0-9]{1,512}\Z")


class ZnsError(Exception):
    """Резолвер недоступен или ответил непонятно. Текст без данных ответа."""


class NotShielded(ZnsError):
    """Имя указывает на прозрачный или непонятный адрес: платить на него нельзя."""


def normalize(name):
    """'KzGPU.zcash' -> 'kzgpu'. Неверное имя -> ValueError."""
    if not isinstance(name, str):
        raise ValueError("zns name must be a string")
    bare = name.strip().lower()
    if bare.endswith(SUFFIX):
        bare = bare[:-len(SUFFIX)]
    if not _NAME.match(bare):
        raise ValueError("zns name must be 1-63 letters a-z and digits, optional .zcash")
    return bare


def display(bare):
    """Имя для людей и для label в ссылке ZIP-321: 'kzgpu' -> 'kzgpu.zcash'."""
    return bare + SUFFIX


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class Resolver:
    def __init__(self, urls=None, timeout=TIMEOUT):
        urls = tuple(urls or DEFAULT_URLS)
        if not urls or not all(isinstance(u, str) and u.startswith(("https://", "http://"))
                               for u in urls):
            raise ValueError("zns resolver urls must be http(s)")
        self.urls = urls
        self.timeout = timeout

    def _post(self, url, body):
        req = urllib.request.Request(url, data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        try:
            with _OPENER.open(req, timeout=self.timeout) as resp:
                raw = resp.read(LIMIT + 1)
        except urllib.error.HTTPError as e:
            e.close()
            if e.code >= 500:
                return None  # ответа этого узла нет: пробуем следующий
            raise ZnsError("zns resolver: HTTP %d" % e.code) from None
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError, ValueError):
            return None
        if len(raw) > LIMIT:
            raise ZnsError("zns resolver: response too large")
        try:
            answer = json.loads(raw)
        except (ValueError, RecursionError):
            raise ZnsError("zns resolver: invalid response") from None
        if not isinstance(answer, dict) or "result" not in answer or answer.get("error"):
            raise ZnsError("zns resolver: error response")
        return answer

    def resolve(self, name):
        """Unified-адрес имени или None, если имя не зарегистрировано.

        ValueError - неверное имя; NotShielded - адрес не shielded; ZnsError - нет ответа."""
        bare = normalize(name)
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "resolve",
                           "params": {"query": bare}}).encode("utf-8")
        for url in self.urls:
            answer = self._post(url, body)
            if answer is not None:
                return _address(answer["result"], bare)
        raise ZnsError("zns resolver unavailable")


def _address(result, bare):
    if result is None:
        return None
    if not isinstance(result, dict) or result.get("name") != bare:
        raise ZnsError("zns resolver: unexpected result")
    address = result.get("address")
    if not isinstance(address, str) or not _ADDR.match(address):
        raise ZnsError("zns resolver: unexpected address")
    if address[:1] not in ("u", "z"):
        raise NotShielded("zns name points to a non-shielded address")
    return address
