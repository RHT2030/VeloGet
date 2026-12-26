"""SOCKS5/HTTP(S) proxy parsing, bypass host matching, and stdlib SOCKS5 tunnel."""

from __future__ import annotations

import http.client
import io
import ipaddress
import re
import socket
import ssl
import struct
import threading
import urllib.parse
import urllib.request


_VALID_SCHEMES = {'http', 'https', 'socks5', 'socks5h'}
_SSL_CONTEXT: ssl.SSLContext | None = None
_SSL_LOCK = threading.Lock()


def default_ssl_context() -> ssl.SSLContext:
    """Return a shared TLS context so worker threads reuse CA stores and TLS sessions."""
    global _SSL_CONTEXT
    with _SSL_LOCK:
        if _SSL_CONTEXT is None:
            _SSL_CONTEXT = ssl.create_default_context()
        return _SSL_CONTEXT


def tune_socket(sock: socket.socket | None) -> None:
    """Apply TCP_NODELAY and a 4 MiB receive buffer (with 1 MiB fallback) for sustained throughput."""
    if sock is None:
        return
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    for buf_size in (4 * 1024 * 1024, 1024 * 1024):
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, buf_size)
            break
        except OSError:
            continue


def is_loopback_host(host: str) -> bool:
    """Return True when ``host`` refers to localhost or a loopback IP address."""
    if not host:
        return False
    clean = host.strip().lower().rstrip('.')
    addr = clean[1:-1] if clean.startswith('[') and clean.endswith(']') else clean
    if addr == 'localhost' or addr.endswith('.localhost'):
        return True
    try:
        return ipaddress.ip_address(addr).is_loopback
    except ValueError:
        return False


class _BufferedHTTPResponse(http.client.HTTPResponse):
    def __init__(self, sock, debuglevel=0, method=None, url=None):
        super().__init__(sock, debuglevel, method, url)
        if self.fp is not None and not self.fp.closed and hasattr(self.fp, "detach"):
            self.fp = io.BufferedReader(self.fp.detach(), 262_144)


class TunedHTTPConnection(http.client.HTTPConnection):
    response_class = _BufferedHTTPResponse

    def connect(self):
        super().connect()
        tune_socket(self.sock)


class TunedHTTPSConnection(http.client.HTTPSConnection):
    response_class = _BufferedHTTPResponse

    def __init__(self, host, port=None, *, context=None, **kwargs):
        super().__init__(host, port, context=context or default_ssl_context(), **kwargs)

    def connect(self):
        super().connect()
        tune_socket(self.sock)


def parse_bypass_rules(raw: str) -> tuple[str, ...]:
    if not raw or not raw.strip():
        return ()
    tokens = re.split(r'[,;\s]+', raw.strip().lower())
    return tuple(dict.fromkeys(tok.strip() for tok in tokens if tok.strip()))


def should_bypass_proxy(host: str, bypass_rules: str | tuple[str, ...]) -> bool:
    """Return True when ``host`` matches any proxy bypass rule (hostname, *.suffix, or CIDR)."""
    rules = parse_bypass_rules(bypass_rules) if isinstance(bypass_rules, str) else bypass_rules
    if not rules or not host:
        return False
    clean = host.strip().lower().rstrip('.')
    addr_text = clean[1:-1] if clean.startswith('[') and clean.endswith(']') else clean
    ip_obj = None
    try:
        ip_obj = ipaddress.ip_address(addr_text)
    except ValueError:
        pass
    for rule in rules:
        if rule == '*':
            return True
        if rule == '<local>' and ('.' not in clean or clean == 'localhost' or (ip_obj and ip_obj.is_loopback)):
            return True
        if rule.startswith('*.'):
            suffix = rule[1:]
            if clean == suffix[1:] or clean.endswith(suffix):
                return True
        elif rule.startswith('.'):
            if clean == rule[1:] or clean.endswith(rule):
                return True
        elif '/' in rule and ip_obj is not None:
            try:
                if ip_obj in ipaddress.ip_network(rule, strict=False):
                    return True
            except ValueError:
                continue
        elif clean == rule or addr_text == rule:
            return True
    return False


def validate_proxy_url(raw: str) -> str:
    """Validate and normalize an HTTP, HTTPS, or SOCKS5(h) proxy address without embedded credentials."""
    value = raw.strip()
    if not value:
        return ''
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in value):
        raise ValueError('Enter a valid proxy address without spaces or control characters.')
    normalized = value if '://' in value else 'http://' + value
    try:
        parsed = urllib.parse.urlsplit(normalized)
        port = parsed.port
    except ValueError as error:
        raise ValueError('The proxy address has an invalid host or port.') from error
    if parsed.username is not None or parsed.password is not None:
        raise ValueError('Proxy URLs cannot include embedded credentials.')
    if (parsed.scheme.lower() not in _VALID_SCHEMES or not parsed.hostname or port == 0
            or parsed.path not in {'', '/'} or parsed.query or parsed.fragment):
        raise ValueError('Use an HTTP, HTTPS, or SOCKS5 proxy address (e.g. socks5://127.0.0.1:1080).')
    return urllib.parse.urlunsplit((parsed.scheme.lower(), parsed.netloc, '', '', ''))


def sanitize_saved_proxy(raw: str) -> tuple[str, bool]:
    """Return (clean_proxy, changed) when loading persisted settings, scrubbing legacy credentials."""
    if not isinstance(raw, str):
        raise TypeError('Proxy setting must be a string.')
    stripped = raw.strip()
    if not stripped:
        return '', raw != ''
    try:
        clean = validate_proxy_url(stripped)
        return clean, clean != raw
    except ValueError:
        candidate = stripped if '://' in stripped else 'http://' + stripped
        try:
            parsed = urllib.parse.urlsplit(candidate)
            port = parsed.port
            if parsed.hostname and parsed.scheme.lower() in _VALID_SCHEMES and port != 0:
                host = f'[{parsed.hostname}]' if ':' in parsed.hostname else parsed.hostname
                netloc = f'{host}:{port}' if port else host
                rebuilt = urllib.parse.urlunsplit((parsed.scheme.lower(), netloc, '', '', ''))
                return validate_proxy_url(rebuilt), True
        except ValueError:
            pass
        return '', True


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise OSError('SOCKS5 proxy closed the connection unexpectedly.')
        buf.extend(chunk)
    return bytes(buf)


def socks5_connect(proxy_host: str, proxy_port: int, dest_host: str, dest_port: int,
                   timeout: float = 10.0, username: str = '', password: str = '') -> socket.socket:
    """Open a TCP tunnel through an RFC-1928 SOCKS5 proxy (remote DNS via domain ATYP=0x03)."""
    if (not dest_host or any(ord(ch) <= 32 or ord(ch) == 127 for ch in dest_host)
            or not 1 <= int(dest_port) <= 65535):
        raise ValueError('Invalid destination host or port for SOCKS5 connection.')
    sock = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
    try:
        use_auth = bool(username or password)
        methods = b'\x00\x02' if use_auth else b'\x00'
        sock.sendall(struct.pack('!BB', 5, len(methods)) + methods)
        ver, chosen = struct.unpack('!BB', _recv_exact(sock, 2))
        if ver != 5 or chosen == 0xFF:
            raise OSError('SOCKS5 proxy rejected authentication methods.')
        if chosen == 0x02:
            if not use_auth:
                raise OSError('SOCKS5 proxy requires username/password authentication.')
            u_bytes, p_bytes = username.encode('utf-8')[:255], password.encode('utf-8')[:255]
            sock.sendall(b'\x01' + bytes([len(u_bytes)]) + u_bytes + bytes([len(p_bytes)]) + p_bytes)
            aver, status = struct.unpack('!BB', _recv_exact(sock, 2))
            if aver != 1 or status != 0:
                raise OSError('SOCKS5 proxy authentication failed.')
        try:
            ip = ipaddress.ip_address(dest_host.strip('[]'))
            if ip.version == 4:
                addr_blob = b'\x01' + ip.packed
            else:
                addr_blob = b'\x04' + ip.packed
        except ValueError:
            host_bytes = dest_host.encode('idna')
            if not host_bytes or len(host_bytes) > 255:
                raise ValueError('Destination hostname exceeds SOCKS5 length limit.')
            addr_blob = b'\x03' + bytes([len(host_bytes)]) + host_bytes
        sock.sendall(b'\x05\x01\x00' + addr_blob + struct.pack('!H', int(dest_port)))
        ver, rep, _rsv, atyp = struct.unpack('!BBBB', _recv_exact(sock, 4))
        if ver != 5 or rep != 0:
            raise OSError(f'SOCKS5 CONNECT failed with reply code {rep}.')
        if atyp == 1:
            _recv_exact(sock, 4 + 2)
        elif atyp == 4:
            _recv_exact(sock, 16 + 2)
        elif atyp == 3:
            length = _recv_exact(sock, 1)[0]
            _recv_exact(sock, length + 2)
        else:
            raise OSError('SOCKS5 proxy returned an unknown address type.')
        return sock
    except Exception:
        sock.close()
        raise


class _SocksHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, port=None, *, proxy_parts=None, bypass=(), **kwargs):
        super().__init__(host, port, **kwargs)
        self._proxy_parts = proxy_parts
        self._bypass = bypass

    def connect(self):
        if self._proxy_parts is None or should_bypass_proxy(self.host, self._bypass):
            super().connect()
            tune_socket(self.sock)
            return
        self.sock = socks5_connect(
            self._proxy_parts.hostname,
            self._proxy_parts.port or 1080,
            self.host,
            self.port,
            timeout=self.timeout if self.timeout is not None else 10.0,
        )
        tune_socket(self.sock)


class _SocksHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port=None, *, proxy_parts=None, bypass=(), context=None, **kwargs):
        super().__init__(host, port, context=context, **kwargs)
        self._proxy_parts = proxy_parts
        self._bypass = bypass

    def connect(self):
        if self._proxy_parts is None or should_bypass_proxy(self.host, self._bypass):
            super().connect()
            tune_socket(self.sock)
            return
        raw = socks5_connect(
            self._proxy_parts.hostname,
            self._proxy_parts.port or 1080,
            self.host,
            self.port,
            timeout=self.timeout if self.timeout is not None else 10.0,
        )
        tune_socket(raw)
        ctx = self._context if hasattr(self, '_context') and self._context is not None else default_ssl_context()
        self.sock = ctx.wrap_socket(raw, server_hostname=self.host.strip('[]'))


class _TunedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(TunedHTTPConnection, req)


class _TunedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(TunedHTTPSConnection, req)


class _BypassProxyHandler(urllib.request.ProxyHandler):
    def __init__(self, proxies: dict[str, str], bypass_rules: tuple[str, ...], *, check_system: bool = False):
        super().__init__(proxies)
        self._bypass = bypass_rules
        self._check_system = check_system

    def proxy_open(self, req, proxy, type):
        host = urllib.parse.urlsplit(req.full_url).hostname or ''
        if should_bypass_proxy(host, self._bypass):
            return None
        if self._check_system:
            if is_loopback_host(host):
                return None
            try:
                if urllib.request.proxy_bypass(host):
                    return None
            except Exception:
                pass
        return super().proxy_open(req, proxy, type)


class _SocksHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, proxy_parts, bypass_rules):
        super().__init__()
        self._proxy_parts = proxy_parts
        self._bypass = bypass_rules

    def http_open(self, req):
        return self.do_open(
            lambda host, **kw: _SocksHTTPConnection(host, proxy_parts=self._proxy_parts, bypass=self._bypass, **kw),
            req,
        )


class _SocksHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, proxy_parts, bypass_rules):
        super().__init__()
        self._proxy_parts = proxy_parts
        self._bypass = bypass_rules

    def https_open(self, req):
        return self.do_open(
            lambda host, **kw: _SocksHTTPSConnection(host, proxy_parts=self._proxy_parts, bypass=self._bypass, **kw),
            req,
        )


def should_use_proxy(host: str, proxy_raw: str, bypass_raw: str = '') -> bool:
    """Return True when requests to ``host`` should route through an explicit or system proxy."""
    if not host:
        return False
    proxy = validate_proxy_url(proxy_raw) if proxy_raw and proxy_raw.strip() else ''
    bypass = parse_bypass_rules(bypass_raw)
    if proxy:
        return not should_bypass_proxy(host, bypass)
    sys_proxies = urllib.request.getproxies()
    if not sys_proxies:
        return False
    if is_loopback_host(host) or should_bypass_proxy(host, bypass):
        return False
    try:
        if urllib.request.proxy_bypass(host):
            return False
    except Exception:
        pass
    return True


def build_proxy_handlers(proxy_raw: str, bypass_raw: str = '') -> list[urllib.request.BaseHandler]:
    """Return urllib handlers supporting HTTP(S) proxy, SOCKS5(h), and bypass patterns."""
    proxy = validate_proxy_url(proxy_raw)
    bypass = parse_bypass_rules(bypass_raw)
    if not proxy:
        sys_proxies = urllib.request.getproxies()
        if not sys_proxies:
            return [urllib.request.ProxyHandler({}), _TunedHTTPHandler(), _TunedHTTPSHandler()]
        effective_bypass = bypass + ('<local>', 'localhost', '127.0.0.1', '::1')
        return [_BypassProxyHandler(sys_proxies, effective_bypass, check_system=True),
                _TunedHTTPHandler(), _TunedHTTPSHandler()]
    parsed = urllib.parse.urlsplit(proxy)
    if parsed.scheme.lower() in {'socks5', 'socks5h'}:
        return [urllib.request.ProxyHandler({}), _SocksHTTPHandler(parsed, bypass), _SocksHTTPSHandler(parsed, bypass)]
    return [_BypassProxyHandler({'http': proxy, 'https': proxy}, bypass), _TunedHTTPHandler(), _TunedHTTPSHandler()]
