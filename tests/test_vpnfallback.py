"""VPN fallback: config resolution, when it falls back (and when it must not), origin isolation.

Offline: direct and VPN transports are httpx.MockTransports, except the TLS test (a local TLS server
with an untrusted certificate) and test_netns_fallback (real sockets in an unprivileged network
namespace; skipped where user namespaces are unavailable)."""

import errno
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import threading
from pathlib import Path

import httpx
import pytest

from moodle_mcp import client as mc
from moodle_mcp import vpnfallback as vf

SITE = "https://moodle.example.edu"
LINUX = sys.platform.startswith("linux")
needs_toml = pytest.mark.skipif(sys.version_info < (3, 11), reason="TOML configs need Python 3.11+ (tomllib)")
linux_only = pytest.mark.skipif(not LINUX, reason="the VPN path (SO_BINDTODEVICE, OpenVPN management) is Linux-only")
TOKEN = "t" * 32


def settings(**kw) -> vf.VpnSettings:
    base = dict(enabled=True, source="moodle", interface="tun-test", management_socket=None,
                direct_connect_timeout=5.0, retry_direct_after=60.0)
    base.update(kw)
    return vf.VpnSettings(**base)


def site_info(_request=None) -> httpx.Response:
    return httpx.Response(200, json={"sitename": "Example", "userid": 7, "functions": []})


def failing(exc_factory):
    def handler(request):
        raise exc_factory(request)
    return handler


def conn_error(cause: BaseException):
    def make(request):
        try:
            raise cause
        except BaseException as c:
            raise httpx.ConnectError("boom", request=request) from c
    return make


class Recorder:
    def __init__(self, handler=site_info):
        self.requests = []
        self.handler = handler

    def __call__(self, request):
        self.requests.append(request)
        return self.handler(request)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make(direct_handler, vpn_handler=None, clock=None, **kw):
    vpn = Recorder(vpn_handler or site_info)
    t = vf.FallbackTransport(SITE, settings(**kw), direct=httpx.MockTransport(direct_handler),
                             vpn=httpx.MockTransport(vpn), clock=clock or Clock())
    client = mc.Moodle(url=SITE, token=TOKEN)
    client.http = httpx.Client(transport=t, follow_redirects=False,
                               timeout=httpx.Timeout(connect=10, read=60, write=60, pool=10))  # as Moodle()
    return client, t, vpn


# ------------------------------------------------------------------------------------ direct path
def test_direct_success_never_touches_the_vpn():
    direct = Recorder()
    c, t, vpn = make(direct)
    assert c.call("core_webservice_get_site_info")["sitename"] == "Example"
    assert len(direct.requests) == 1 and vpn.requests == []
    assert t.last_path == "direct"


def test_direct_attempt_connect_timeout_is_bounded():
    seen = {}

    def direct(request):
        seen.update(request.extensions["timeout"])
        return site_info()
    c, _, _ = make(direct, direct_connect_timeout=3.0)
    c.call("core_webservice_get_site_info")
    assert seen["connect"] == 3.0 and seen["read"] == 60


# --------------------------------------------------------------------------- reachability fallback
@pytest.mark.parametrize("cause", [
    socket.gaierror(socket.EAI_NONAME, "Name or service not known"),
    ConnectionRefusedError(errno.ECONNREFUSED, "refused"),
    OSError(errno.ENETUNREACH, "Network is unreachable"),
    OSError(errno.EHOSTUNREACH, "No route to host"),
    TimeoutError("timed out"),
])
def test_reads_fall_back_on_reachability_failures(cause):
    c, t, vpn = make(failing(conn_error(cause)))
    assert c.call("core_course_get_contents", courseid=5) == {"sitename": "Example", "userid": 7, "functions": []}
    assert len(vpn.requests) == 1 and t.last_path == "vpn"
    # The very same request goes through the VPN: same origin, token and function, original timeouts.
    r = vpn.requests[0]
    assert r.url.host == "moodle.example.edu" and b"wsfunction=core_course_get_contents" in r.content
    assert r.extensions["timeout"]["connect"] == 10


def test_connect_timeout_falls_back():
    c, _, vpn = make(failing(lambda r: httpx.ConnectTimeout("slow", request=r)))
    c.call("core_webservice_get_site_info")
    assert len(vpn.requests) == 1


def test_file_download_falls_back():
    c, _, vpn = make(failing(conn_error(socket.gaierror(-2, "x"))),
                     vpn_handler=lambda r: httpx.Response(200, content=b"%PDF-1.4 data"))
    data, _, _ = c.fetch_file(f"{SITE}/pluginfile.php/1/mod_resource/content/0/notes.txt")
    assert data == b"%PDF-1.4 data" and vpn.requests[0].method == "GET"


# ------------------------------------------------------------------------------ never fall back
@pytest.mark.parametrize("cause", [
    ssl.SSLCertVerificationError(1, "certificate verify failed"),
    ssl.SSLError(1, "wrong version number"),
    ConnectionResetError(errno.ECONNRESET, "reset"),
    OSError(errno.EPERM, "Operation not permitted"),
])
def test_no_fallback_on_tls_or_other_connect_errors(cause):
    c, _, vpn = make(failing(conn_error(cause)))
    with pytest.raises(mc.MoodleError) as e:
        c.call("core_webservice_get_site_info")
    assert e.value.code == "network" and vpn.requests == []


@pytest.mark.parametrize("exc", [httpx.ReadTimeout, httpx.RemoteProtocolError, httpx.WriteError])
def test_no_fallback_once_the_request_may_have_been_sent(exc):
    c, _, vpn = make(failing(lambda r: exc("x", request=r)))
    with pytest.raises(mc.MoodleError):
        c.call("core_webservice_get_site_info")
    assert vpn.requests == []


@pytest.mark.parametrize("response", [
    httpx.Response(401),
    httpx.Response(403, text="Forbidden"),
    httpx.Response(503),
    httpx.Response(200, json={"exception": "moodle_exception", "errorcode": "invalidtoken", "message": "Invalid token"}),
    httpx.Response(303, headers={"location": "https://elsewhere.example/login"}),
])
def test_no_fallback_on_auth_http_or_moodle_errors(response):
    c, _, vpn = make(lambda r: response)
    with pytest.raises(mc.MoodleError):
        c._call("core_webservice_get_site_info", {})
    assert vpn.requests == []


@pytest.mark.parametrize("fn", ["mod_assign_save_submission", "mod_assign_submit_for_grading",
                                "mod_quiz_get_attempt_data", "core_message_get_messages", "local_x_get_things"])
def test_writes_and_stateful_or_unknown_functions_never_fall_back(fn):
    c, _, vpn = make(failing(conn_error(socket.gaierror(-2, "x"))))
    with pytest.raises(mc.MoodleError):
        c._call(fn, {})
    assert vpn.requests == []


def test_upload_and_sign_in_never_fall_back(tmp_path, monkeypatch):
    direct = failing(conn_error(OSError(errno.ENETUNREACH, "x")))
    c, _, vpn = make(direct)
    monkeypatch.setenv("MOODLE_MCP_UPLOAD_DIRS", str(tmp_path))
    f = tmp_path / "a.txt"
    f.write_text("hi")
    with pytest.raises(mc.MoodleError):
        c.upload_draft(str(f))
    with pytest.raises(mc.MoodleError):
        mc.password_login(SITE, "student", "pw", c.http)
    assert vpn.requests == []


def test_other_origins_never_use_the_vpn():
    c, t, vpn = make(failing(conn_error(socket.gaierror(-2, "x"))))
    for url in ("https://other.example.edu/pluginfile.php/1/a", "http://moodle.example.edu/pluginfile.php/1/a",
                "https://moodle.example.edu:8443/pluginfile.php/1/a"):
        with pytest.raises(httpx.ConnectError):
            c.http.get(url)
    assert vpn.requests == []


# ------------------------------------------------------------------------- back to direct, VPN down
def test_returns_to_direct_after_the_retry_window():
    clock = Clock()
    state = {"down": True}
    direct = Recorder(lambda r: conn_error(socket.gaierror(-2, "x"))(r) if state["down"] else site_info())
    c, t, vpn = make(direct, clock=clock, retry_direct_after=60)
    c.call("core_webservice_get_site_info")
    assert (len(direct.requests), len(vpn.requests)) == (1, 1)
    c.call("core_webservice_get_site_info")  # inside the window: straight to the VPN, no slow direct attempt
    assert (len(direct.requests), len(vpn.requests)) == (1, 2)
    state["down"] = False
    clock.t += 61
    c.call("core_webservice_get_site_info")  # window over: direct again, and it works
    assert (len(direct.requests), len(vpn.requests)) == (2, 2) and t.last_path == "direct"
    c.call("core_webservice_get_site_info")
    assert (len(direct.requests), len(vpn.requests)) == (3, 2)


def test_writes_still_go_direct_inside_the_window():
    direct = Recorder(failing(conn_error(socket.gaierror(-2, "x"))))
    c, _, vpn = make(direct)
    c.call("core_webservice_get_site_info")
    with pytest.raises(mc.MoodleError):
        c._call("mod_assign_save_submission", {})
    assert len(vpn.requests) == 1  # only the read


def test_vpn_failure_is_reported_clearly_and_direct_is_tried_next():
    def vpn(request):
        raise httpx.ConnectError("VPN fallback unavailable: interface 'tun-test' is not up", request=request)
    direct = Recorder(failing(conn_error(socket.gaierror(-2, "x"))))
    c, t, _ = make(direct, vpn_handler=vpn)
    with pytest.raises(mc.MoodleError) as e:
        c.call("core_webservice_get_site_info")
    assert "DNS lookup failed" in str(e.value) and "VPN fallback" in str(e.value) and TOKEN not in str(e.value)
    with pytest.raises(mc.MoodleError):
        c.call("core_webservice_get_site_info")
    assert len(direct.requests) == 2


# ----------------------------------------------------------------------- configured VPN-only answer
MARK = dict(vpn_only=vf.VpnOnlyMarker(403, body_contains="only from the campus network"))


def test_configured_vpn_only_answer_falls_back():
    c, _, vpn = make(lambda r: httpx.Response(403, text="<p>Access only from the campus network or VPN</p>"), **MARK)
    assert c.call("core_webservice_get_site_info")["userid"] == 7
    assert len(vpn.requests) == 1


def test_same_status_without_the_marker_is_passed_on_intact():
    c, _, vpn = make(lambda r: httpx.Response(403, text="Forbidden for another reason"), **MARK)
    r = c.http.post(f"{SITE}/webservice/rest/server.php", data={"wsfunction": "core_webservice_get_site_info"})
    assert r.status_code == 403 and r.text == "Forbidden for another reason" and vpn.requests == []


def test_vpn_only_answer_to_a_write_does_not_fall_back():
    c, _, vpn = make(lambda r: httpx.Response(403, text="only from the campus network"), **MARK)
    with pytest.raises(mc.MoodleError):
        c._call("mod_assign_save_submission", {})
    assert vpn.requests == []


# ------------------------------------------------------------------------------------ config
def write(path: Path, text: str) -> str:
    path.write_text(text)
    return str(path)


OTHER_TOOL = """
[service]
token_file = "/nonexistent/never-read"
[vpn]
interface = "tun-other"
on_demand = true
management_socket = "/run/other-vpn/mgmt.sock"
"""


def reuse(tmp_path, other=OTHER_TOOL, extra="") -> str:
    o = write(tmp_path / "other.toml", other)
    return write(tmp_path / "vpn.toml", f'[vpn]\nreuse_config = "{o}"\n{extra}')


def test_config_off_without_a_file():
    s = vf.load_settings()
    assert not s.enabled and s.source == "off"


@needs_toml
def test_config_dedicated_moodle_profile(tmp_path):
    own = write(tmp_path / "vpn.toml", '[vpn]\ninterface = "tun-moodle"\nmanagement_socket = "/run/m/mgmt.sock"\n'
                                       'retry_direct_after_seconds = 30\n')
    s = vf.load_settings(own)
    assert (s.enabled, s.source, s.interface, s.management_socket, s.retry_direct_after) == (
        True, "moodle", "tun-moodle", "/run/m/mgmt.sock", 30.0)


@needs_toml
def test_config_dedicated_without_socket_is_not_on_demand(tmp_path):
    s = vf.load_settings(write(tmp_path / "vpn.toml", '[vpn]\ninterface = "tun0"\n'))
    assert s.interface == "tun0" and s.management_socket is None


@needs_toml
def test_config_reuses_another_tools_vpn_without_reading_anything_else(tmp_path):
    s = vf.load_settings(reuse(tmp_path, extra="direct_connect_timeout_seconds = 2\n"))
    assert (s.enabled, s.source, s.interface, s.management_socket, s.direct_connect_timeout) == (
        True, "reused", "tun-other", "/run/other-vpn/mgmt.sock", 2.0)
    assert s.config_path == str(tmp_path / "other.toml") and "never-read" not in repr(s)


@needs_toml
def test_config_reuse_socket_in_vpn_toml_wins_and_fills_in(tmp_path):
    s = vf.load_settings(reuse(tmp_path, extra='management_socket = "/run/mine.sock"\n'))
    assert s.management_socket == "/run/mine.sock"
    other = '[vpn]\ninterface = "tun-other"\non_demand = true\n'
    s = vf.load_settings(reuse(tmp_path, other, 'management_socket = "/run/mine.sock"\n'))
    assert s.management_socket == "/run/mine.sock"


@needs_toml
def test_config_reuse_without_on_demand_has_no_socket(tmp_path):
    s = vf.load_settings(reuse(tmp_path, '[vpn]\ninterface = "tun-x"\nmanagement_socket = "/run/x.sock"\n'))
    assert s.interface == "tun-x" and s.management_socket is None


@needs_toml
def test_config_fallback_false_turns_it_off(tmp_path):
    s = vf.load_settings(reuse(tmp_path, extra="fallback = false\n"))
    assert not s.enabled and s.source == "off"


@needs_toml
@pytest.mark.parametrize("text, msg", [
    ("[vpn\n", "not valid TOML"),
    ("[vpn]\n", "set interface"),
    ("[vpn]\ninterface = \"lo\"\n", "interface"),
    ("[vpn]\ninterface = \"bad name!\"\n", "interface"),
    ("[vpn]\ninterfce = \"tun0\"\n", "unknown key"),
    ("[other]\n", "unknown section"),
    ("[vpn]\nfallback = \"yes\"\n", "true or false"),
    ("[vpn]\ninterface = \"tun0\"\nreuse_config = \"/x\"\n", "not both"),
    ("[vpn]\nmanagement_socket = \"/run/x.sock\"\n", "set interface"),
    ("[vpn]\ninterface = \"tun0\"\nmanagement_socket = \"relative.sock\"\n", "absolute path"),
    ("[vpn]\nreuse_config = \"/does/not/exist.toml\"\n", "does not exist"),
    ("[vpn]\nreuse_config = 3\n", "must be a path"),
    ("[vpn]\ndirect_connect_timeout_seconds = 0\n", "direct_connect_timeout_seconds"),
    ("[vpn]\ninterface = \"tun0\"\n[vpn.vpn_only_response]\nstatus = 403\n", "does not identify"),
    ("[vpn]\ninterface = \"tun0\"\n[vpn.vpn_only_response]\nstatus = 200\nbody_contains = \"xxxxxxxxxx\"\n", "status"),
])
def test_config_invalid_fails_clearly(tmp_path, text, msg):
    with pytest.raises(vf.VpnConfigError, match=msg):
        vf.load_settings(write(tmp_path / "vpn.toml", text))


def test_config_explicit_env_path_missing_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("MOODLE_MCP_VPN_CONFIG", str(tmp_path / "missing.toml"))
    with pytest.raises(vf.VpnConfigError, match="does not exist"):
        vf.load_settings()


@needs_toml
@pytest.mark.parametrize("other, msg", [
    ('[vpn]\ninterface = "lo"\n', "interface"),
    ("[vpn]\non_demand = true\n", "no interface"),
    ("[service]\n", "no \\[vpn\\] table"),
    ('[vpn]\ninterface = "tun0"\non_demand = 3\n', "true or false"),
    ('[vpn]\ninterface = "tun0"\non_demand = true\n', "names no management_socket"),
    ("[vpn\n", "not valid TOML"),
])
def test_config_reused_invalid_fails_clearly(tmp_path, other, msg):
    with pytest.raises(vf.VpnConfigError, match=msg):
        vf.load_settings(reuse(tmp_path, other))


@needs_toml
def test_moodle_client_refuses_to_start_with_an_invalid_config(tmp_path, monkeypatch):
    monkeypatch.setenv("MOODLE_MCP_VPN_CONFIG", write(tmp_path / "vpn.toml", "[vpn]\ninterface = 7\n"))
    with pytest.raises(mc.MoodleError) as e:
        mc.Moodle(url=SITE, token=TOKEN)
    assert e.value.code == "vpnconfig" and "interface" in str(e.value)


@needs_toml
def test_moodle_client_uses_the_fallback_transport_when_configured(tmp_path, monkeypatch):
    monkeypatch.setattr(vf, "DEFAULT_CONFIG", reuse(tmp_path))
    c = mc.Moodle(url=SITE, token=TOKEN)
    assert isinstance(c.http._transport, vf.FallbackTransport)
    info = c.connection_info()
    assert info["vpn_fallback"] == "on" and info["interface"] == "tun-other" and "never-read" not in json.dumps(info)


def test_moodle_client_plain_without_config():
    c = mc.Moodle(url=SITE, token=TOKEN)
    assert not isinstance(c.http._transport, vf.FallbackTransport)
    assert c.connection_info() == {"vpn_fallback": "off", "last_request_via": "direct"}


# ------------------------------------------------------------------------------ VPN path pieces
def test_backend_refuses_any_other_host_or_port():
    b = vf.InterfaceBoundBackend("moodle.example.edu", 443, "tun-test", None,
                                 resolve=lambda *a, **k: pytest.fail("must not resolve"))
    import httpcore
    for host, port in (("evil.example", 443), ("moodle.example.edu", 80)):
        with pytest.raises(httpcore.ConnectError, match="only connects to the Moodle site"):
            b.connect_tcp(host, port)


def test_backend_refuses_addresses_the_kernel_will_not_send_via_the_interface():
    import httpcore
    b = vf.InterfaceBoundBackend("moodle.example.edu", 443, "tun-test", None,
                                 resolve=lambda *a, **k: [(socket.AF_INET, 1, 6, "", ("192.0.2.10", 443))],
                                 route_check=lambda addr, iface: "eth0")
    with pytest.raises(httpcore.ConnectError, match="will not route"):
        b.connect_tcp("moodle.example.edu", 443, timeout=1)


def test_vpn_transport_refuses_unverified_tls():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with pytest.raises(ValueError, match="never turns TLS verification off"):
        vf.vpn_transport("moodle.example.edu", 443, settings(), ssl_context=ctx)


class FakeVpn:
    """A management socket stand-in: records commands; 'brings up' the interface on hold release."""

    def __init__(self, path, reply=b"SUCCESS: hold release succeeded\n"):
        self.path, self.reply, self.commands, self.up = path, reply, [], False
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(path)
        self.srv.listen()
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            with conn:
                conn.sendall(b">INFO:OpenVPN Management Interface\n>HOLD:Waiting for hold release:0\n")
                data = conn.recv(100)
                self.commands.append(data)
                if data == b"hold release\n":
                    self.up = self.reply.startswith(b"SUCCESS")
                conn.sendall(self.reply)
                conn.recv(100)


def ondemand(tmp_path, fake=None, **kw):
    sock = str(tmp_path / "m.sock")
    fake = fake or FakeVpn(sock, **kw)
    s = settings(management_socket=sock, vpn_connect_timeout=5, require_root_socket=False)
    return vf.OnDemandVpn(s, interface_present=lambda name: fake.up, sleep=lambda x: None), fake


@linux_only
def test_on_demand_sends_exactly_hold_release(tmp_path):
    vpn, fake = ondemand(tmp_path)
    vpn.ensure_up()
    assert fake.commands == [b"hold release\n"] and fake.up
    vpn.ensure_up()  # already up: no second command
    assert fake.commands == [b"hold release\n"]


@linux_only
def test_on_demand_reports_refusal(tmp_path):
    vpn, _ = ondemand(tmp_path, reply=b"ERROR: nope\n")
    with pytest.raises(vf.VpnUnavailable, match="refused hold release"):
        vpn.ensure_up()


@linux_only
def test_on_demand_requires_a_root_owned_socket(tmp_path):
    sock = str(tmp_path / "m.sock")
    FakeVpn(sock)
    vpn = vf.OnDemandVpn(settings(management_socket=sock), interface_present=lambda n: False)
    with pytest.raises(vf.VpnUnavailable, match="not owned by root"):
        vpn.ensure_up()


def test_on_demand_without_socket_fails_closed():
    vpn = vf.OnDemandVpn(settings(), interface_present=lambda n: False)
    with pytest.raises(vf.VpnUnavailable, match="not up"):
        vpn.ensure_up()


# --------------------------------------------------------------------------- real TLS failure
def _openssl_cert(tmp_path: Path, name: str, ca: tuple[Path, Path] | None = None) -> tuple[Path, Path]:
    key, crt = tmp_path / f"{name}.key", tmp_path / f"{name}.crt"
    run = lambda *a: subprocess.run(["openssl", *a], check=True, capture_output=True)  # noqa: E731
    if ca is None:
        run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(crt), "-days", "2",
            "-subj", "/CN=Test CA", "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    else:
        csr = tmp_path / f"{name}.csr"
        ext = tmp_path / f"{name}.ext"
        ext.write_text(f"subjectAltName=DNS:{name},IP:127.0.0.1\nauthorityKeyIdentifier=keyid\n"
                       "subjectKeyIdentifier=hash\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
                       "extendedKeyUsage=serverAuth\n")
        run("req", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(csr), "-subj", f"/CN={name}")
        run("x509", "-req", "-in", str(csr), "-CA", str(ca[1]), "-CAkey", str(ca[0]), "-CAcreateserial",
            "-out", str(crt), "-days", "2", "-extfile", str(ext))
    return key, crt


@linux_only
@pytest.mark.skipif(not shutil.which("openssl"), reason="needs the openssl command")
def test_real_tls_verification_failure_does_not_fall_back(tmp_path):
    """A real handshake against a certificate no one trusts: the error chain carries ssl.SSLError."""
    ca = _openssl_cert(tmp_path, "ca")
    key, crt = _openssl_cert(tmp_path, "moodle.example.edu", ca)
    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.load_cert_chain(crt, key)
    lsock = socket.socket()
    lsock.bind(("127.0.0.1", 0))
    lsock.listen()
    port = lsock.getsockname()[1]

    def serve():
        try:
            conn, _ = lsock.accept()
            with conn:
                try:
                    srv_ctx.wrap_socket(conn, server_side=True).recv(10)
                except (ssl.SSLError, OSError):
                    pass
        except OSError:
            pass
    threading.Thread(target=serve, daemon=True).start()
    site = f"https://127.0.0.1:{port}"
    vpn = Recorder()
    t = vf.FallbackTransport(site, settings(), direct=httpx.HTTPTransport(), vpn=httpx.MockTransport(vpn))
    with httpx.Client(transport=t) as h, pytest.raises(httpx.ConnectError) as e:
        h.post(f"{site}/webservice/rest/server.php", data={"wsfunction": "core_webservice_get_site_info"})
    assert vf.reachability_failure(e.value) is None and vpn.requests == []
    lsock.close()


# ------------------------------------------------------------------ isolated real-socket fallback
def _userns_available() -> bool:
    if not (LINUX and shutil.which("unshare") and shutil.which("ip")):
        return False
    r = subprocess.run(["unshare", "-rn", "ip", "link", "add", "probe0", "type", "dummy"], capture_output=True)
    return r.returncode == 0


@pytest.mark.skipif(not shutil.which("openssl") or not _userns_available(),
                    reason="needs Linux user+network namespaces (unshare -rn), iproute2 and openssl")
def test_netns_fallback(tmp_path):
    """Real sockets, no host changes: inside a private user+network namespace, direct DNS/TCP fails, and a TLS
    "Moodle" in a second namespace is reachable only through interface vpn0. See tests/netns_harness.py."""
    ca = _openssl_cert(tmp_path, "ca")
    _openssl_cert(tmp_path, "moodle.example.edu", ca)
    harness = Path(__file__).with_name("netns_harness.py")
    # RES_OPTIONS: the blackholed resolver gives up after 1s instead of the default 5s x 2.
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p), "RES_OPTIONS": "timeout:1 attempts:1"}
    r = subprocess.run(["unshare", "-rn", sys.executable, str(harness), str(tmp_path)], env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    result = json.loads(r.stdout.strip().splitlines()[-1])
    assert result["read"] == {"sitename": "Netns Moodle", "peer": "10.9.0.2"}  # vpn0's address
    assert result["last_path"] == "vpn"
    assert result["direct_failure"] in ("DNS lookup failed", "TCP ENETUNREACH", "TCP connection refused")
    assert result["write_error"] and result["server_saw"] == ["core_webservice_get_site_info"]
    assert result["other_host_refused"] and result["bad_tls_refused"]
