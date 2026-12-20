"""Direct-first access to the Moodle site, with an opt-in fallback through an on-demand VPN interface.

Model
-----
Every request first goes to Moodle directly, as before. Only when *all* of these hold is it retried
through a VPN interface:

* the request is for the configured Moodle origin (same scheme, host and port),
* the request only reads: a web-service call whose function `is_read_only_function` accepts, or a
  GET/HEAD of a pluginfile.php URL. Uploads, writes, sign-ins and unknown functions never fall back,
* the direct attempt failed to *reach* the site: DNS failure, TCP connect refused/unreachable, or a
  connect timeout (bounded by `direct_connect_timeout_seconds`), or the site answered with the
  operator-configured "VPN only" response (status plus a body or Location marker; off unless set).
  TLS/certificate errors, resets, read timeouts, HTTP errors, auth errors and Moodle errors never
  fall back.

The VPN path keeps the host's routing, DNS and firewall untouched: each socket is bound to the VPN
interface with SO_BINDTODEVICE (unprivileged on Linux >= 5.7) *before* connect, and only to the
Moodle origin's host and port; any other host is refused at the socket level. TLS is verified for
the real host name with the same defaults as the direct path. Redirects are never followed here
(the client handles them and keeps them same-origin).

If the interface is missing and a management socket is configured, the OpenVPN instance behind it is
asked to `hold release` (OpenVPN started with `--management-hold` idles until released and goes back
to HOLD after `--inactive` seconds). Nothing else is ever sent to it.

After a fallback, reads go straight to the VPN for `retry_direct_after_seconds`; then direct is tried
again first, and a working direct connection clears the fallback state.

Configuration (`~/.config/moodle-mcp/vpn.toml`, or MOODLE_MCP_VPN_CONFIG):

    [vpn]
    fallback = true                      # false: direct only
    interface = "tun-moodle"             # dedicated profile: interface ...
    management_socket = "/run/moodle-vpn/mgmt.sock"   # ... and optional on-demand socket
    # reuse_config = "~/.config/other-tool/config.toml"  # or reuse another tool's [vpn] section
    direct_connect_timeout_seconds = 5
    vpn_connect_timeout_seconds = 45
    retry_direct_after_seconds = 60

    [vpn.vpn_only_response]              # optional, only for a positively identified answer
    status = 403
    body_contains = "..."                # and/or location_startswith = "https://..."

With `reuse_config`, only `interface`, `on_demand` and `management_socket` are read from that file's
`[vpn]` section; nothing else in it (such as token file paths) is used. A `management_socket` in
vpn.toml takes precedence. Without a vpn.toml the fallback is off. An invalid vpn.toml or reused file
is an error, so a broken setup never silently runs without the fallback.
"""

from __future__ import annotations

import errno
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import ssl
import stat
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, urlsplit

import httpcore
import httpx
from httpcore._backends.sync import SyncStream

log = logging.getLogger("moodle_mcp.vpn")

DEFAULT_CONFIG = "~/.config/moodle-mcp/vpn.toml"
VPN_TCP_MSS = 1200  # tunnels with a path-MTU blackhole stall TLS; small segments always fit

_IFACE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,15}$")
_SOCK_RE = re.compile(r"^/[A-Za-z0-9_./-]{1,100}$")
_REACH_ERRNOS = {getattr(errno, n) for n in ("ENETUNREACH", "EHOSTUNREACH", "ECONNREFUSED", "ETIMEDOUT", "ENETDOWN",
                                             "EHOSTDOWN") if hasattr(errno, n)}
_VPN_KEYS = {"fallback", "interface", "management_socket", "reuse_config", "direct_connect_timeout_seconds",
             "vpn_connect_timeout_seconds", "retry_direct_after_seconds", "vpn_only_response"}
_MARKER_KEYS = {"status", "body_contains", "location_startswith"}


class VpnConfigError(ValueError):
    """A VPN fallback config the user wrote cannot be used. The message says what to fix."""


class VpnUnavailable(Exception):
    """The VPN path cannot be used right now (fail closed)."""


@dataclass(frozen=True)
class VpnOnlyMarker:
    status: int
    body_contains: str | None = None
    location_startswith: str | None = None


@dataclass(frozen=True)
class VpnSettings:
    enabled: bool
    source: str  # "moodle" (dedicated), "reused", "off"
    detail: str = ""
    interface: str | None = None
    management_socket: str | None = None
    config_path: str | None = None
    direct_connect_timeout: float = 5.0
    vpn_connect_timeout: float = 45.0
    retry_direct_after: float = 60.0
    vpn_only: VpnOnlyMarker | None = None
    require_root_socket: bool = field(default=True, repr=False)


# ------------------------------------------------------------------------------------------- config
def _load_toml(path: Path) -> dict:
    try:
        import tomllib
    except ImportError:  # Python 3.10
        raise VpnConfigError(f"{path}: reading TOML needs Python 3.11 or newer") from None
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except OSError as e:
        raise VpnConfigError(f"{path}: cannot read ({e.strerror or type(e).__name__})") from None
    except tomllib.TOMLDecodeError as e:
        raise VpnConfigError(f"{path}: not valid TOML ({e})") from None


def _num(section: dict, key: str, default: float, lo: float, hi: float, where: str) -> float:
    v = section.get(key, default)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not (lo <= v <= hi):
        raise VpnConfigError(f"{where}: {key} must be a number from {lo:g} to {hi:g}")
    return float(v)


def _iface(v: Any, where: str) -> str:
    if not isinstance(v, str) or not _IFACE_RE.match(v) or v == "lo":
        raise VpnConfigError(f"{where}: interface must be a network interface name such as 'tun0' (not 'lo')")
    return v


def _sock(v: Any, where: str) -> str | None:
    if v is None or v == "":
        return None
    if not isinstance(v, str) or not _SOCK_RE.match(v) or ".." in v.split("/"):
        raise VpnConfigError(f"{where}: management_socket must be an absolute path")
    return v


def _marker(v: Any, where: str) -> VpnOnlyMarker | None:
    if v is None:
        return None
    if not isinstance(v, dict) or set(v) - _MARKER_KEYS:
        raise VpnConfigError(f"{where}: vpn_only_response takes only {sorted(_MARKER_KEYS)}")
    status = v.get("status")
    if isinstance(status, bool) or not isinstance(status, int) or not (300 <= status <= 599):
        raise VpnConfigError(f"{where}: vpn_only_response.status must be an HTTP status from 300 to 599")
    body, loc = v.get("body_contains"), v.get("location_startswith")
    for name, val in (("body_contains", body), ("location_startswith", loc)):
        if val is not None and (not isinstance(val, str) or len(val.strip()) < 8):
            raise VpnConfigError(f"{where}: vpn_only_response.{name} must be a string of at least 8 characters")
    if not (body or loc):
        raise VpnConfigError(f"{where}: vpn_only_response needs body_contains or location_startswith "
                             "(a status code alone does not identify the VPN-only answer)")
    return VpnOnlyMarker(status, body, loc)


def _from_reused(path: Path) -> tuple[str, bool, str | None]:
    """(interface, on_demand, management socket or None) from another tool's [vpn] section. Reads nothing else."""
    where = f"{path} [vpn]"
    vpn = _load_toml(path).get("vpn")
    if not isinstance(vpn, dict):
        raise VpnConfigError(f"{where}: no [vpn] table")
    if "interface" not in vpn:
        raise VpnConfigError(f"{where}: no interface")
    iface = _iface(vpn["interface"], where)
    on_demand = vpn.get("on_demand", False)
    if not isinstance(on_demand, bool):
        raise VpnConfigError(f"{where}: on_demand must be true or false")
    return iface, on_demand, _sock(vpn.get("management_socket"), where)


def load_settings(config_path: str | None = None) -> VpnSettings:
    """Resolve the fallback settings from vpn.toml. Off without one; raises VpnConfigError if it is invalid."""
    explicit = config_path or os.environ.get("MOODLE_MCP_VPN_CONFIG")
    own = Path(os.path.expanduser(explicit or DEFAULT_CONFIG))
    if not own.exists() and not explicit:
        return VpnSettings(False, "off", f"no VPN fallback config ({DEFAULT_CONFIG})")
    if not own.is_file():
        raise VpnConfigError(f"{own}: MOODLE_MCP_VPN_CONFIG points to a file that does not exist")
    data = _load_toml(own)
    if set(data) - {"vpn"}:
        raise VpnConfigError(f"{own}: unknown section(s) {sorted(set(data) - {'vpn'})}; only [vpn] is read")
    vpn = data.get("vpn", {})
    if not isinstance(vpn, dict) or set(vpn) - _VPN_KEYS:
        raise VpnConfigError(f"{own} [vpn]: unknown key(s) {sorted(set(vpn) - _VPN_KEYS)}")
    where = f"{own} [vpn]"
    fallback = vpn.get("fallback", True)
    if not isinstance(fallback, bool):
        raise VpnConfigError(f"{where}: fallback must be true or false")
    timing = dict(
        direct_connect_timeout=_num(vpn, "direct_connect_timeout_seconds", 5, 1, 30, where),
        vpn_connect_timeout=_num(vpn, "vpn_connect_timeout_seconds", 45, 5, 115, where),
        retry_direct_after=_num(vpn, "retry_direct_after_seconds", 60, 0, 3600, where),
        vpn_only=_marker(vpn.get("vpn_only_response"), where),
    )
    if not fallback:
        return VpnSettings(False, "off", f"turned off in {own}", config_path=str(own), **timing)
    sock = _sock(vpn.get("management_socket"), where)
    if "interface" in vpn and "reuse_config" in vpn:
        raise VpnConfigError(f"{where}: set either interface (dedicated profile) or reuse_config, not both")
    if "interface" in vpn:
        return VpnSettings(True, "moodle", "dedicated Moodle VPN profile", _iface(vpn["interface"], where),
                           sock, str(own), **timing)
    if "reuse_config" not in vpn:
        raise VpnConfigError(f"{where}: set interface (dedicated profile) or reuse_config, or fallback = false")
    rc = vpn["reuse_config"]
    if not isinstance(rc, str) or not rc.strip():
        raise VpnConfigError(f"{where}: reuse_config must be a path")
    reused = Path(os.path.expanduser(rc))
    if not reused.is_file():
        raise VpnConfigError(f"{where}: reuse_config {reused} does not exist")
    iface, on_demand, reused_sock = _from_reused(reused)
    sock = (sock or reused_sock) if on_demand else sock
    if on_demand and not sock:
        raise VpnConfigError(f"{where}: the reused config is on demand but names no management_socket; "
                             "set management_socket here")
    return VpnSettings(True, "reused", f"reusing the VPN from {reused.name}", iface, sock, str(reused), **timing)


# ------------------------------------------------------------------------------------- VPN control
def _ip_binary() -> str | None:
    for cand in ("/usr/sbin/ip", "/sbin/ip", "/usr/bin/ip", "/bin/ip"):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return shutil.which("ip")


def route_dev(address: str, interface: str) -> str | None:
    """Read-only: which device the kernel picks for `address` when forced out of `interface`."""
    ipaddress.ip_address(address)
    ip = _ip_binary()
    if not ip:
        return None
    try:
        out = subprocess.run([ip, "-j", "route", "get", address, "oif", interface], capture_output=True, text=True,
                             timeout=5, check=False, env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"})
        return json.loads(out.stdout)[0].get("dev") if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError, IndexError, AttributeError, TypeError):
        return None


class OnDemandVpn:
    """Brings the VPN interface up (via `hold release`) and checks it is usable. Never changes routes."""

    def __init__(self, settings: VpnSettings, *, interface_present: Callable[[str], bool] | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        assert settings.interface
        self.s = settings
        self.interface = settings.interface
        self._present = interface_present or (lambda name: os.path.isdir(f"/sys/class/net/{name}"))
        self._sleep = sleep
        self._lock = threading.Lock()

    def _release_hold(self) -> None:
        path = self.s.management_socket
        assert path
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            raise VpnUnavailable(f"VPN management socket {path} is missing (is the VPN service running?)") from None
        if not stat.S_ISSOCK(st.st_mode):
            raise VpnUnavailable("VPN management path is not a socket; refusing")
        if self.s.require_root_socket and st.st_uid != 0:
            raise VpnUnavailable("VPN management socket is not owned by root; refusing")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(5)
            try:
                s.connect(path)
                s.sendall(b"hold release\n")
                buf, end = b"", time.monotonic() + 5
                while time.monotonic() < end:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                    for line in buf.decode("utf-8", "replace").splitlines():
                        if line.startswith(("SUCCESS:", "ERROR:")):
                            try:
                                s.sendall(b"quit\n")
                            except OSError:
                                pass
                            if line.startswith("ERROR:"):
                                raise VpnUnavailable(f"OpenVPN refused hold release: {line[:120]}")
                            return
            except OSError as e:
                raise VpnUnavailable(f"cannot talk to the VPN management socket ({type(e).__name__})") from None
        raise VpnUnavailable("no answer from the VPN management socket")

    def ensure_up(self) -> None:
        with self._lock:
            if self._present(self.interface):
                return
            if not self.s.management_socket:
                raise VpnUnavailable(f"VPN interface '{self.interface}' is not up and no on-demand management "
                                     "socket is configured")
            self._release_hold()
            deadline = time.monotonic() + self.s.vpn_connect_timeout
            while time.monotonic() < deadline:
                if self._present(self.interface):
                    return
                self._sleep(0.5)
            raise VpnUnavailable(f"VPN interface '{self.interface}' did not come up within "
                                 f"{int(self.s.vpn_connect_timeout)}s")


# ----------------------------------------------------------------------------- bound network backend
class InterfaceBoundBackend(httpcore.SyncBackend):
    """Opens TCP only to one host:port, with the socket bound to the VPN interface before connect."""

    def __init__(self, host: str, port: int, interface: str, vpn: OnDemandVpn | None,
                 resolve: Callable[..., list] = socket.getaddrinfo,
                 route_check: Callable[[str, str], str | None] = route_dev) -> None:
        self.host, self.port, self.interface = host.lower(), port, interface
        self.vpn = vpn
        self._resolve = resolve
        self._route_check = route_check

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        if str(host).lower() != self.host or int(port) != self.port:
            raise httpcore.ConnectError("VPN fallback only connects to the Moodle site; refusing another host")
        try:
            if self.vpn is not None:
                self.vpn.ensure_up()
            if not hasattr(socket, "SO_BINDTODEVICE"):
                raise VpnUnavailable("binding a socket to an interface is not supported on this platform")
            try:
                infos = self._resolve(self.host, self.port, type=socket.SOCK_STREAM)
            except socket.gaierror:
                raise VpnUnavailable("cannot resolve the Moodle host for the VPN path") from None
            last = "no usable address"
            for family, _t, _p, _c, sockaddr in infos:
                addr = sockaddr[0]
                ip = ipaddress.ip_address(addr)
                if ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip.is_link_local:
                    continue
                if self._route_check(addr, self.interface) != self.interface:
                    last = f"the kernel will not route the Moodle host via '{self.interface}'"
                    continue
                sock = socket.socket(family, socket.SOCK_STREAM)
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, self.interface.encode() + b"\0")
                    try:
                        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_MAXSEG, VPN_TCP_MSS)
                    except OSError:
                        pass
                    sock.settimeout(timeout)
                    sock.connect((addr, self.port))
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    return SyncStream(sock)
                except socket.timeout:
                    sock.close()
                    last = "connect timeout via the VPN"
                except OSError as e:
                    sock.close()
                    last = f"{type(e).__name__} via the VPN"
            raise VpnUnavailable(last)
        except VpnUnavailable as e:
            raise httpcore.ConnectError(f"VPN fallback unavailable: {e}") from None

    def connect_unix_socket(self, *a, **k):  # pragma: no cover - never used
        raise httpcore.ConnectError("unix sockets are not used by the VPN fallback")


def vpn_transport(origin_host: str, port: int, settings: VpnSettings, vpn: OnDemandVpn | None = None,
                  ssl_context: ssl.SSLContext | None = None, **backend_kw) -> httpx.HTTPTransport:
    """An httpx transport whose every connection goes through InterfaceBoundBackend, TLS verified as usual.
    `ssl_context` is for tests (a private test CA); it must still verify."""
    # Same verification as httpx's default (certifi, hostname check).
    ctx = ssl_context or httpx.create_ssl_context()
    if ctx.verify_mode != ssl.CERT_REQUIRED or not ctx.check_hostname:
        raise ValueError("the VPN path never turns TLS verification off")
    t = httpx.HTTPTransport(verify=ctx, retries=0)
    if not hasattr(t, "_pool"):  # pragma: no cover - guards an httpx upgrade that moves the pool
        raise RuntimeError("unsupported httpx version for the VPN fallback")
    t._pool = httpcore.ConnectionPool(
        ssl_context=ctx, max_connections=10, max_keepalive_connections=5, keepalive_expiry=5.0,
        http1=True, http2=False, retries=0,
        network_backend=InterfaceBoundBackend(origin_host, port, settings.interface or "", vpn, **backend_kw))
    return t


# ---------------------------------------------------------------------------------- fallback logic
def reachability_failure(exc: BaseException) -> str | None:
    """Why the direct attempt never reached the site, or None if it is anything else (no fallback)."""
    if not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return None
    chain, e = [], exc.__cause__ or exc.__context__
    while e is not None and len(chain) < 10:
        chain.append(e)
        e = e.__cause__ or e.__context__
    if any(isinstance(c, (ssl.SSLError, ssl.CertificateError)) for c in chain):
        return None  # certificate / TLS failures are never "unreachable"
    if any(isinstance(c, socket.gaierror) for c in chain):
        return "DNS lookup failed"
    if isinstance(exc, httpx.ConnectTimeout) or any(isinstance(c, (socket.timeout, TimeoutError)) for c in chain):
        return "connect timeout"
    for c in chain:
        if isinstance(c, ConnectionRefusedError):
            return "TCP connection refused"
        if isinstance(c, OSError) and c.errno in _REACH_ERRNOS:
            return f"TCP {errno.errorcode.get(c.errno, c.errno)}"
    return None


def _origin(url: httpx.URL | str) -> tuple[str, str, int]:
    u = httpx.URL(str(url))
    port = u.port or (443 if u.scheme == "https" else 80)
    return (u.scheme, (u.host or "").lower(), port)


class FallbackTransport(httpx.BaseTransport):
    def __init__(self, site_url: str, settings: VpnSettings, direct: httpx.BaseTransport | None = None,
                 vpn: httpx.BaseTransport | None = None, clock: Callable[[], float] = time.monotonic,
                 read_only: Callable[[str], bool] | None = None) -> None:
        self.settings = settings
        self.origin = _origin(site_url)
        self.site_path = urlsplit(site_url).path.rstrip("/")
        self.direct = direct or httpx.HTTPTransport()
        if vpn is None and settings.enabled:
            vpn = vpn_transport(self.origin[1], self.origin[2], settings, OnDemandVpn(settings))
        self.vpn = vpn
        self._clock = clock
        self._down_until = 0.0
        if read_only is None:
            from .client import is_read_only_function as read_only
        self._read_only = read_only
        self.last_path = "direct"

    # -- classification -----------------------------------------------------------------
    def is_read(self, request: httpx.Request) -> bool:
        path = request.url.path
        if request.method in ("GET", "HEAD"):
            return (path.startswith(f"{self.site_path}/webservice/pluginfile.php/")
                    or path.startswith(f"{self.site_path}/pluginfile.php/"))
        if request.method == "POST" and path == f"{self.site_path}/webservice/rest/server.php":
            if "application/x-www-form-urlencoded" not in request.headers.get("content-type", ""):
                return False
            try:
                fields = parse_qsl(request.content.decode("ascii"), keep_blank_values=True)
            except (httpx.RequestNotRead, UnicodeDecodeError):
                return False
            fns = [v for k, v in fields if k == "wsfunction"]
            return len(fns) == 1 and self._read_only(fns[0])
        return False

    def _vpn_only(self, resp: httpx.Response, request: httpx.Request) -> tuple[bool, httpx.Response]:
        """Is this the configured "only via VPN" answer? Returns (verdict, response to hand on)."""
        m = self.settings.vpn_only
        if m is None or resp.status_code != m.status:
            return False, resp
        if m.location_startswith and not resp.headers.get("location", "").startswith(m.location_startswith):
            return False, resp
        if not m.body_contains:
            return True, resp
        if hasattr(resp, "_content"):  # already read (e.g. built from bytes): check and hand on as it is
            return m.body_contains.encode() in resp.content, resp
        raw = b"".join(resp.iter_raw())  # the status already matches a configured error page: small
        resp.close()

        def replay() -> httpx.Response:
            return httpx.Response(resp.status_code, headers=resp.headers, stream=httpx.ByteStream(raw),
                                  request=request, extensions=resp.extensions)
        try:
            text = replay().read()  # decoded (gzip etc.) for the check only
        except httpx.DecodingError:
            text = raw
        return m.body_contains.encode() in text, replay()

    # -- transport ----------------------------------------------------------------------
    @staticmethod
    def _restore(request: httpx.Request, timeout: Any) -> None:
        ext = {k: v for k, v in request.extensions.items() if k != "timeout"}
        if timeout is not None:
            ext["timeout"] = timeout
        request.extensions = ext

    def _bounded(self, request: httpx.Request) -> httpx.Request:
        t = dict(request.extensions.get("timeout") or {})
        cap = self.settings.direct_connect_timeout
        t["connect"] = cap if t.get("connect") is None else min(t["connect"], cap)
        request.extensions = {**request.extensions, "timeout": t}
        return request

    def _via_vpn(self, request: httpx.Request, why: str) -> httpx.Response:
        log.warning("Moodle: direct connection unavailable (%s); retrying a read via VPN interface %s",
                    why, self.settings.interface)
        try:
            resp = self.vpn.handle_request(request)
        except httpx.TransportError as e:
            self._down_until = 0.0  # try direct first next time
            raise httpx.ConnectError(f"direct connection failed ({why}) and the VPN fallback failed too ({e})",
                                     request=request) from None
        self.last_path = "vpn"
        return resp

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if self.vpn is None or not self.settings.enabled or _origin(request.url) != self.origin:
            self.last_path = "direct"
            return self.direct.handle_request(request)
        read = self.is_read(request)
        if read and self._clock() < self._down_until:
            return self._via_vpn(request, "direct was unreachable moments ago")
        orig_timeout = request.extensions.get("timeout")
        try:
            resp = self.direct.handle_request(self._bounded(request))
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            why = reachability_failure(e)
            if why is None or not read:
                if why and not read:
                    log.info("Moodle: direct connection unavailable (%s); not a read, so no VPN fallback", why)
                raise
            self._down_until = self._clock() + self.settings.retry_direct_after
            self._restore(request, orig_timeout)
            return self._via_vpn(request, why)
        self._restore(request, orig_timeout)
        vpn_only, resp = self._vpn_only(resp, request) if read else (False, resp)
        if vpn_only:
            resp.close()
            self._down_until = self._clock() + self.settings.retry_direct_after
            return self._via_vpn(request, "the site answered that it is only reachable via VPN")
        if self._down_until:
            log.info("Moodle: direct connection works again; VPN fallback no longer used")
        self._down_until = 0.0
        self.last_path = "direct"
        return resp

    def close(self) -> None:
        self.direct.close()
        if self.vpn is not None:
            self.vpn.close()


def make_transport(site_url: str) -> httpx.BaseTransport | None:
    """The transport for Moodle(): None (plain httpx) when the fallback is off. Raises VpnConfigError."""
    settings = load_settings()
    if not settings.enabled:
        return None
    return FallbackTransport(site_url, settings)


def describe(settings: VpnSettings | None = None) -> dict:
    """What the fallback would do, without touching the network. Never includes secrets."""
    try:
        s = settings or load_settings()
    except VpnConfigError as e:
        return {"vpn_fallback": "error", "problem": str(e)}
    out: dict[str, Any] = {"vpn_fallback": "on" if s.enabled else "off", "source": s.source, "detail": s.detail}
    if s.enabled:
        out.update(interface=s.interface, on_demand=bool(s.management_socket),
                   interface_up=os.path.isdir(f"/sys/class/net/{s.interface}"),
                   direct_connect_timeout_seconds=s.direct_connect_timeout,
                   retry_direct_after_seconds=s.retry_direct_after,
                   vpn_only_response_check=s.vpn_only is not None)
    if s.config_path:
        home = os.path.expanduser("~")
        p = s.config_path
        out["config"] = "~" + p[len(home):] if home not in ("", "/") and p.startswith(home + os.sep) else p
    return out
