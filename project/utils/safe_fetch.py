"""Fetch a URL a client handed in, without letting it reach the server's own network.

Every connection, including each redirect hop, resolves the host itself and
refuses it unless every address it resolves to is public, then connects to the
address it checked. A DNS answer cannot change between the check and the
connect.
"""

import contextlib
import ipaddress
import queue
import socket
import threading
import time
from urllib.parse import urljoin, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError, ReadTimeoutError

CONNECT_TIMEOUT = 10
READ_TIMEOUT = 30
MAX_REDIRECTS = 5
# Everything one caller fetches together: looking hosts up, connecting, TLS,
# redirects and all files. READ_TIMEOUT only bounds a single read.
TOTAL_TIMEOUT = 20
# The size UploadAssetView accepts (api/media/views.py MAX_FILE_SIZE, 150 MiB).
MAX_FETCH_BYTES = 157286400
CHUNK_SIZE = 64 * 1024

ALLOWED_SCHEMES = ("http", "https")
NAT64_PREFIX = ipaddress.ip_network("64:ff9b::/96")


class FetchError(Exception):
    """A URL that was not fetched. `reason` is a short machine-readable code."""

    def __init__(self, reason: str, message: str):
        self.reason = reason
        super().__init__(message)


class UnsafeUrl(FetchError):
    """The URL was refused before or while connecting: the client's fault."""


class FetchFailed(FetchError):
    """The URL was allowed but could not be fetched."""


class _Budget:
    """The time left for one or more fetches. When it runs out, a timer shuts
    the open connection, whatever it is waiting for."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        self._ends = time.monotonic() + seconds
        self._lock = threading.Lock()
        self._sockets = []
        self._timer = threading.Timer(seconds, self._shut)
        self._timer.daemon = True
        self._timer.start()

    @property
    def remaining(self) -> float:
        return max(0.0, self._ends - time.monotonic())

    def check(self) -> None:
        if not self.remaining:
            raise FetchFailed("timeout", f"The files took longer than {self.seconds} seconds.")

    def watch(self, sock) -> None:
        # A second handle on the same connection: TLS takes over the first.
        with self._lock:
            self._sockets.append(sock.dup())

    def _shut(self) -> None:
        with self._lock:
            for sock in self._sockets:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def forget(self) -> None:
        with self._lock:
            for sock in self._sockets:
                sock.close()
            self._sockets.clear()

    def close(self) -> None:
        self._timer.cancel()
        self.forget()


_active = threading.local()


def active_budget():
    """The fetch_budget this thread is in, or None."""
    return getattr(_active, "budget", None)


@contextlib.contextmanager
def fetch_budget(seconds: float = None):
    """One time limit (TOTAL_TIMEOUT) for every transfer in the block."""
    outer = active_budget()
    _active.budget = budget = _Budget(TOTAL_TIMEOUT if seconds is None else seconds)
    try:
        yield budget
    finally:
        _active.budget = outer
        budget.close()


def _getaddrinfo(host: str, port: int):
    budget = active_budget()
    if budget is None:
        return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)

    # A lookup cannot be interrupted, so it runs aside and is left behind
    # when the time is up; the resolver's own timeout ends it.
    answers = queue.SimpleQueue()

    def look_up():
        try:
            answers.put((socket.getaddrinfo(host, port, type=socket.SOCK_STREAM), None))
        except Exception as e:
            answers.put((None, e))

    threading.Thread(target=look_up, daemon=True).start()
    try:
        infos, error = answers.get(timeout=budget.remaining)
    except queue.Empty:
        raise FetchFailed("timeout", f"Timed out resolving host {host!r}.")
    if error is not None:
        raise error
    return infos


def _embedded_ipv4(ip):
    if ip.version != 6:
        return None
    if ip.ipv4_mapped:
        return ip.ipv4_mapped
    if ip.sixtofour:
        return ip.sixtofour
    if ip.teredo:
        return ip.teredo[1]
    if ip in NAT64_PREFIX:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def is_public_address(address: str) -> bool:
    """False for private, loopback, link-local (169.254.169.254), CGNAT, multicast and reserved ranges."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    embedded = _embedded_ipv4(ip)
    if embedded is not None and not is_public_address(str(embedded)):
        return False
    return ip.is_global and not ip.is_multicast


def resolve_public(host: str, port: int) -> list:
    """Every address `host` resolves to, or UnsafeUrl when any of them is not public."""
    try:
        infos = _getaddrinfo(host, port)
    except socket.gaierror as e:
        raise FetchFailed("unresolvable", f"Could not resolve host {host!r}: {e}")
    if not infos:
        raise FetchFailed("unresolvable", f"Could not resolve host {host!r}")
    for _family, _type, _proto, _canon, sockaddr in infos:
        if not is_public_address(sockaddr[0]):
            # The address itself is left out: it would map internal names for the caller.
            raise UnsafeUrl(
                "blocked_address", f"Host {host!r} does not resolve to a public address."
            )
    return infos


class _PublicConnectionMixin:
    def _new_conn(self):
        infos = resolve_public(self._dns_host, self.port)
        budget = active_budget()
        last_error = None
        for family, socktype, proto, _canon, sockaddr in infos:
            if budget is not None:
                budget.check()
            sock = socket.socket(family, socktype, proto)
            try:
                for option in self.socket_options or ():
                    sock.setsockopt(*option)
                if self.timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                    sock.settimeout(self.timeout)
                if budget is None:
                    sock.connect(sockaddr)
                    return sock
                budget.watch(sock)
                timeout = sock.gettimeout()
                left = max(budget.remaining, 0.001)
                sock.settimeout(left if timeout is None else min(timeout, left))
                sock.connect(sockaddr)
                sock.settimeout(timeout)
                if budget.remaining:
                    return sock
                # The timer may have run before there was a connection to shut.
                raise socket.timeout("timed out")
            except OSError as e:
                sock.close()
                last_error = e
        if isinstance(last_error, socket.timeout):
            raise ConnectTimeoutError(self, f"Connection to {self.host} timed out.")
        raise NewConnectionError(self, f"Failed to establish a new connection: {last_error}")


class _PublicHTTPConnection(_PublicConnectionMixin, HTTPConnection):
    pass


class _PublicHTTPSConnection(_PublicConnectionMixin, HTTPSConnection):
    pass


class _PublicHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = _PublicHTTPConnection


class _PublicHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _PublicHTTPSConnection


class _PublicOnlyAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _PublicHTTPConnectionPool,
            "https": _PublicHTTPSConnectionPool,
        }


class _NoRedirectSession(requests.Session):
    """fetch_to_file follows redirects itself, checking each hop.

    With allow_redirects=False, Session.send still prepares Response.next by
    reading the whole redirect body, before any size check can run.
    """

    def resolve_redirects(self, *args, **kwargs):
        return iter(())


def _public_session() -> requests.Session:
    session = _NoRedirectSession()
    # No proxy from the environment: a proxy would connect for the server, unchecked.
    session.trust_env = False
    adapter = _PublicOnlyAdapter(max_retries=0)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def check_url(url: str) -> None:
    """UnsafeUrl unless `url` is an http(s) URL with a host."""
    try:
        parsed = urlparse(url)
        parsed.port
    except ValueError as e:
        raise UnsafeUrl("invalid_url", f"URL {url!r} is not a valid URL: {e}")
    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        raise UnsafeUrl("scheme", f"Only http and https URLs can be fetched, not {url!r}.")
    if not parsed.hostname:
        raise UnsafeUrl("invalid_url", f"URL {url!r} has no host.")


def fetch_to_file(url: str, file, max_bytes: int = MAX_FETCH_BYTES) -> int:
    """Stream `url` into the open binary `file` and return the number of bytes written.

    Raises UnsafeUrl when the URL, a redirect or the size is refused, and
    FetchFailed when the host cannot be reached, times out or answers an error.
    Outside a fetch_budget block the call gets TOTAL_TIMEOUT for itself.
    """
    budget = active_budget()
    if budget is None:
        with fetch_budget():
            return fetch_to_file(url, file, max_bytes)

    budget.check()
    try:
        written = _fetch(url, file, max_bytes)
    except FetchFailed:
        budget.check()
        raise
    finally:
        budget.forget()
    # A body without a declared length ends the same way when it is cut off.
    budget.check()
    return written


def _fetch(url: str, file, max_bytes: int) -> int:
    with _public_session() as session:
        for _hop in range(MAX_REDIRECTS + 1):
            check_url(url)
            try:
                response = session.get(
                    url,
                    stream=True,
                    allow_redirects=False,
                    timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
                )
            except requests.Timeout as e:
                raise FetchFailed("timeout", f"Timed out fetching {url!r}: {e}")
            except requests.RequestException as e:
                raise FetchFailed("unreachable", f"Could not fetch {url!r}: {e}")

            with response:
                if response.is_redirect:
                    url = urljoin(url, response.headers["Location"])
                    continue
                return _write_body(url, response, file, max_bytes)

    raise UnsafeUrl("too_many_redirects", f"More than {MAX_REDIRECTS} redirects.")


def _write_body(url, response, file, max_bytes) -> int:
    try:
        response.raise_for_status()
    except requests.HTTPError:
        raise FetchFailed("http_status", f"{url!r} answered HTTP {response.status_code}.")

    declared = response.headers.get("Content-Length")
    if declared and declared.isdigit() and int(declared) > max_bytes:
        raise UnsafeUrl("too_large", f"{url!r} is larger than {max_bytes} bytes.")

    written = 0
    try:
        for chunk in response.iter_content(CHUNK_SIZE):
            written += len(chunk)
            if written > max_bytes:
                raise UnsafeUrl("too_large", f"{url!r} is larger than {max_bytes} bytes.")
            file.write(chunk)
    except requests.Timeout as e:
        raise FetchFailed("timeout", f"Timed out reading {url!r}: {e}")
    except requests.RequestException as e:
        # iter_content wraps a read timeout in a ConnectionError.
        if e.args and isinstance(e.args[0], ReadTimeoutError):
            raise FetchFailed("timeout", f"Timed out reading {url!r}: {e}")
        raise FetchFailed("unreachable", f"Lost the connection reading {url!r}: {e}")
    return written
