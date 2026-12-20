"""Isolated real-socket check of the VPN fallback. Run by tests/test_vpnfallback.py::test_netns_fallback as
`unshare -rn python netns_harness.py <tmpdir>`: everything happens in private user+network namespaces, so
the host's interfaces, routes, DNS and firewall are never touched.

Namespace A (this process): `lo`, `vpn0` (10.9.0.2/24) and a default route into a dummy interface that
goes nowhere, so direct DNS/TCP fails for real. Namespace B (a child): a TLS "Moodle" for
moodle.example.edu on 198.51.100.10:443, reachable from A only through vpn0 (the client's socket is
bound to vpn0; the kernel treats the address as on-link there).
Prints one JSON line with what happened."""

import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl

SITE = "https://moodle.example.edu"
GOOD, WRONG = "198.51.100.10", "198.51.100.11"


def ip(*args: str) -> None:
    subprocess.run(["ip", *args], check=True)


def server(tmp: Path) -> None:
    for _ in range(200):  # wait for the parent to move srv0 into this namespace
        # /sys still shows the original namespace (no new mount namespace), so ask iproute2.
        if subprocess.run(["ip", "link", "show", "srv0"], capture_output=True).returncode == 0:
            break
        time.sleep(0.05)
    ip("link", "set", "lo", "up")
    ip("addr", "add", "10.9.0.1/24", "dev", "srv0")
    ip("addr", "add", f"{GOOD}/32", "dev", "srv0")
    ip("addr", "add", f"{WRONG}/32", "dev", "srv0")
    ip("link", "set", "srv0", "up")
    seen = tmp / "seen.txt"

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("content-length", 0))).decode()
            fn = dict(parse_qsl(body)).get("wsfunction", "?")
            with seen.open("a") as f:
                f.write(fn + "\n")
            out = json.dumps({"sitename": "Netns Moodle", "peer": self.client_address[0]}).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(tmp / "moodle.example.edu.crt", tmp / "moodle.example.edu.key")
    for addr in (GOOD, WRONG):  # WRONG serves the same certificate under another name
        srv = ThreadingHTTPServer((addr, 443), H)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    (tmp / "ready").touch()
    time.sleep(120)


def client(tmp: Path) -> None:
    import httpx

    from moodle_mcp import client as mc
    from moodle_mcp import vpnfallback as vf

    # Never read the real user config from inside the test.
    mc.CONFIG_PATH = tmp / "config.json"
    vf.DEFAULT_CONFIG = str(tmp / "none.toml")
    for var in ("MOODLE_URL", "MOODLE_TOKEN", "MOODLE_MCP_VPN_CONFIG"):
        os.environ.pop(var, None)
    ip("link", "set", "lo", "up")
    ip("link", "add", "vpn0", "type", "veth", "peer", "name", "srv0")
    child = subprocess.Popen(["unshare", "-n", sys.executable, __file__, str(tmp), "--server"])
    try:
        ip("link", "set", "srv0", "netns", str(child.pid))
        ip("addr", "add", "10.9.0.2/24", "dev", "vpn0")
        ip("link", "set", "vpn0", "up")
        # Like a real host: a default route (here into a black hole, so direct traffic goes nowhere). Loose
        # reverse-path filtering needs it to accept the server's replies on vpn0.
        ip("link", "add", "direct0", "type", "dummy")
        ip("addr", "add", "192.0.2.2/24", "dev", "direct0")
        ip("link", "set", "direct0", "up")
        ip("route", "add", "default", "via", "192.0.2.1", "dev", "direct0")
        for _ in range(200):
            if (tmp / "ready").exists():
                break
            time.sleep(0.05)
        else:
            raise SystemExit("test server did not start")

        settings = vf.VpnSettings(True, "moodle", "netns test", interface="vpn0", direct_connect_timeout=3)
        test_ca = ssl.create_default_context(cafile=str(tmp / "ca.crt"))

        def resolver(addr):
            return lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (addr, port))]

        class RecordingDirect(httpx.BaseTransport):
            failure = None

            def __init__(self):
                self.real = httpx.HTTPTransport()

            def handle_request(self, request):
                try:
                    return self.real.handle_request(request)
                except httpx.TransportError as e:
                    RecordingDirect.failure = vf.reachability_failure(e)
                    raise

        vpn = vf.vpn_transport("moodle.example.edu", 443, settings, None, ssl_context=test_ca, resolve=resolver(GOOD))
        t = vf.FallbackTransport(SITE, settings, direct=RecordingDirect(), vpn=vpn)
        c = mc.Moodle(url=SITE, token="t" * 32)
        c.http = httpx.Client(transport=t, follow_redirects=False, timeout=httpx.Timeout(10))
        result = {"read": c.call("core_webservice_get_site_info"), "last_path": t.last_path,
                  "direct_failure": RecordingDirect.failure}
        try:
            c._call("mod_assign_save_submission", {})
            result["write_error"] = None
        except mc.MoodleError as e:
            result["write_error"] = e.code
        try:
            vpn.handle_request(httpx.Request("GET", "https://evil.example.edu/pluginfile.php/1/x"))
            result["other_host_refused"] = False
        except httpx.ConnectError as e:
            result["other_host_refused"] = "only connects to the Moodle site" in str(e)
        wrong = vf.vpn_transport("wrong.example.edu", 443, settings, None, ssl_context=test_ca,
                                 resolve=resolver(WRONG))
        try:
            wrong.handle_request(httpx.Request("GET", "https://wrong.example.edu/pluginfile.php/1/x"))
            result["bad_tls_refused"] = False
        except httpx.ConnectError as e:
            result["bad_tls_refused"] = "certificate" in str(e).lower()
        result["server_saw"] = (tmp / "seen.txt").read_text().split()
        print(json.dumps(result))
    finally:
        child.kill()


if __name__ == "__main__":
    tmp = Path(sys.argv[1])
    server(tmp) if sys.argv[2:] == ["--server"] else client(tmp)
