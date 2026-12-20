# VPN fallback (Linux, opt-in)

Some schools put Moodle, or parts of their network, behind a VPN from time to time. moodle-mcp can
retry **reads** through an on-demand OpenVPN interface when Moodle cannot be reached directly. The
fallback stays narrow:

- **Direct first, every time.** The direct attempt keeps all of httpx's normal behaviour. Its connect
  timeout is capped (`direct_connect_timeout_seconds`, default 5 s) so a dead network costs a few
  seconds, not a minute.
- **Only reachability failures fall back:** DNS lookup failed, TCP refused or unreachable, or connect
  timeout. A *VPN-only answer* (see below) falls back too, but only if you configure it.
- **Never falls back on** TLS or certificate errors, connection resets, read timeouts, HTTP errors (401,
  403, 5xx and the rest), redirects, or Moodle errors such as `invalidtoken`. Those are real answers
  or possible attacks, not "the site is unreachable".
- **Only reads fall back:** web-service calls whose function passes `is_read_only_function` (the same
  check read-only mode uses, so `mod_quiz_get_attempt_data` and `core_message_get_messages` don't
  count), and GET/HEAD of `pluginfile.php` files. Writes, uploads, sign-ins (`login/token.php`) and
  unknown functions are never retried. A write that can't reach Moodle fails and says so.
- **Isolated to the Moodle site.** The VPN path opens sockets only to the configured site's host and
  port. Any other host is refused before a socket opens. Each socket is bound to the VPN interface
  (`SO_BINDTODEVICE`, which needs no privileges on Linux 5.7 and later) *before* it connects. Host routes,
  the default route, DNS, the firewall, other VPNs and tunnels are never changed. Other programs never
  reach Moodle through the VPN.
- **Same TLS checks.** Certificates and host names are verified exactly as on the direct path. The VPN
  transport refuses to run with verification off.
- **No redirects.** The client never follows redirects automatically, and file downloads follow only
  same-site `pluginfile.php` redirects, so the token cannot leave the site by either path.
- **Back to direct.** After a fallback, reads go straight to the VPN for `retry_direct_after_seconds`
  (default 60). After that, direct is tried first again. A working direct connection ends the fallback.
  If the VPN path fails too, the error names both failures, and the next request tries direct first.

`moodle status` and the `moodle_whoami` tool show the setting and which path the last request took
(`connection.last_request_via`).

## Configure it

The fallback is off unless `~/.config/moodle-mcp/vpn.toml` (or the file named in
`MOODLE_MCP_VPN_CONFIG`) exists. It takes one of two forms:

1. **A dedicated profile for Moodle**, with an `interface`:

   ```toml
   [vpn]
   interface = "tun-moodle"                         # the OpenVPN tun device
   management_socket = "/run/moodle-vpn/mgmt.sock"  # optional: on-demand, see below
   # direct_connect_timeout_seconds = 5
   # vpn_connect_timeout_seconds = 45
   # retry_direct_after_seconds = 60
   ```

2. **Reuse another tool's on-demand VPN**, with `reuse_config` pointing to that tool's TOML config:

   ```toml
   [vpn]
   reuse_config = "~/.config/other-tool/config.toml"
   # management_socket = "/run/other-vpn/mgmt.sock"  # if the other config doesn't name one
   ```

   Only `interface`, `on_demand` and `management_socket` are read from its `[vpn]` section. Nothing
   else in that file is used, so token files it names are never opened, copied or shown. A
   `management_socket` in `vpn.toml` takes precedence.

Set `fallback = false` in `vpn.toml` to turn the fallback off without deleting the file.

**Errors.** If `vpn.toml` or the file it reuses is invalid, every tool returns a clear `vpnconfig` error
until you fix it, so a broken setup never runs silently without the fallback. Examples: bad TOML, an
unknown key, neither `interface` nor `reuse_config` set, or both set, a bad interface name, a relative
socket path, a missing file, or a reused on-demand config with no management socket.

TOML needs Python 3.11 or newer. On 3.10 the fallback stays off.

### On demand

With a `management_socket` (for a reused config, only when its `on_demand = true`), the VPN
service idles in OpenVPN's `--management-hold`. If the interface is down when a read needs it,
moodle-mcp sends exactly `hold release` to that socket. The socket must be owned by root. Then it waits
up to `vpn_connect_timeout_seconds` for the interface. OpenVPN's `--inactive` timer takes the tunnel
down again when it is idle. Without a management socket, the interface has to be up already, and
moodle-mcp never starts anything itself.

The VPN has to carry traffic for the Moodle address. moodle-mcp doesn't add a route for it. It asks the
kernel (`ip route get <addr> oif <interface>`, read-only) and binds the socket to the interface, so the
packets go into the tunnel even when the VPN only pushed routes for other hosts. Your VPN provider still
decides whether it forwards them.

### VPN-only answer (optional)

Some sites answer outside the campus network with a fixed page instead of failing to connect. If you
have seen that answer yourself, describe it so moodle-mcp can recognize it. The status code alone is
not enough:

```toml
[vpn.vpn_only_response]
status = 403
body_contains = "text that appears only on that page"   # and/or
# location_startswith = "https://login.example.edu/offcampus"
```

Leave this section out unless you are sure. Any other answer with the same status is passed on as it
is.

## Tests

`tests/test_vpnfallback.py` covers the config choices and failures, every fallback and no-fallback
case, the return to direct, and origin isolation. All of it runs offline. Two tests use real sockets:

- a real TLS handshake against an untrusted certificate, to check that it does not fall back;
- `test_netns_fallback`, which runs `tests/netns_harness.py` under `unshare -rn`, in private user and
  network namespaces. Direct DNS and TCP fail for real there. A TLS "Moodle" in a second namespace is
  reachable only through a veth interface the client binds to. The test checks that reads fall back,
  writes don't, other hosts are refused, and a wrong certificate on the VPN path is refused. It is
  skipped where unprivileged user namespaces are not available, such as some CI runners.
