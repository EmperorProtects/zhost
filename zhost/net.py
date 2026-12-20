"""Исходящие соединения клиента и агента с сервисом: TLS со своим сертификатом и SOCKS5 (Tor).

ZHOST_CA    - файл PEM с сертификатом сервиса или его центра (для https:// с самоподписанным
              сертификатом). Без него https проверяется по системным сертификатам.
ZHOST_PROXY - socks5h://host:port (Tor: socks5h://127.0.0.1:9050). Имя узла уходит прокси
              как есть, без запроса DNS с этой машины, поэтому работают адреса .onion и
              сервис не видит IP клиента. Системные HTTP_PROXY и подобные не используются.
Только стандартная библиотека.
"""
import http.client
import os
import socket
import ssl
import urllib.parse
import urllib.request


def proxy_from_env():
    """(host, port) из ZHOST_PROXY или None. Непонятное значение -> ValueError: молча идти
    напрямую нельзя, это раскрыло бы IP."""
    raw = os.environ.get("ZHOST_PROXY", "").strip()
    if not raw:
        return None
    parts = urllib.parse.urlsplit(raw)
    if parts.scheme not in ("socks5h", "socks5") or not parts.hostname or not parts.port \
            or parts.username or parts.path not in ("", "/"):
        raise ValueError("ZHOST_PROXY must be socks5h://host:port")
    return parts.hostname, parts.port


def tls_context():
    cafile = os.environ.get("ZHOST_CA", "").strip()
    return ssl.create_default_context(cafile=cafile or None)  # проверка имени и цепочки включена


def _exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise OSError("socks: connection closed")
        buf += chunk
    return buf


def socks5_connect(proxy, host, port, timeout):
    """Сокет до host:port через SOCKS5 без пароля (RFC 1928); имя разрешает прокси."""
    name = host.encode("idna") if not host.isascii() else host.encode("ascii")
    if not 1 <= len(name) <= 255 or not 1 <= port <= 65535:
        raise OSError("socks: bad target")
    sock = socket.create_connection(proxy, timeout)
    try:
        sock.sendall(b"\x05\x01\x00")
        if _exact(sock, 2) != b"\x05\x00":
            raise OSError("socks: no acceptable auth method")
        sock.sendall(b"\x05\x01\x00\x03" + bytes([len(name)]) + name + port.to_bytes(2, "big"))
        head = _exact(sock, 4)
        if head[:2] != b"\x05\x00":
            raise OSError("socks: connect refused")
        if head[3] == 3:
            tail = _exact(sock, 1)[0]
        elif head[3] in (1, 4):
            tail = 4 if head[3] == 1 else 16
        else:
            raise OSError("socks: bad reply")
        _exact(sock, tail + 2)  # адрес и порт привязки не нужны
        return sock
    except BaseException:
        sock.close()
        raise


class _SocksHTTP(http.client.HTTPConnection):
    proxy = None

    def connect(self):
        self.sock = socks5_connect(self.proxy, self.host, self.port, self.timeout)


class _SocksHTTPS(http.client.HTTPSConnection):
    proxy = None

    def connect(self):
        sock = socks5_connect(self.proxy, self.host, self.port, self.timeout)
        try:  # _context: тот, что передан в конструктор (context=...)
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


def opener():
    """urllib-opener для запросов к сервису. Читает ZHOST_PROXY и ZHOST_CA при каждом вызове.
    ValueError - неверный ZHOST_PROXY; OSError (ssl.SSLError) - не читается ZHOST_CA.

    Собран без стандартных обработчиков: только http и https, без ftp:, file:, data: и без
    перенаправлений (3xx приходит как HTTPError). Иначе ответ "302 на ftp://..." увёл бы
    запрос мимо прокси, а перенаправление на другой узел унесло бы туда токен агента."""
    proxy = proxy_from_env()
    context = tls_context()
    if proxy is None:
        own = [urllib.request.HTTPHandler(), urllib.request.HTTPSHandler(context=context)]
    else:
        plain = type("SocksHTTP", (_SocksHTTP,), {"proxy": proxy})
        secure = type("SocksHTTPS", (_SocksHTTPS,), {"proxy": proxy})

        class Http(urllib.request.HTTPHandler):
            def http_open(self, req):
                return self.do_open(plain, req)

        class Https(urllib.request.HTTPSHandler):
            def https_open(self, req):
                return self.do_open(secure, req, context=context)

        own = [Http(), Https(context=context)]
    director = urllib.request.OpenerDirector()
    for h in own + [urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor(),
                    urllib.request.UnknownHandler()]:  # другая схема -> URLError
        director.add_handler(h)
    return director
