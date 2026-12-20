"""Thin Moodle web-service client.

Talks to the REST endpoint (webservice/rest/server.php) with a user token,
the same kind the official Moodle app uses. Every helper returns plain
dicts/lists already trimmed down to the fields worth reading.
"""

from __future__ import annotations

import base64
import html
import io
import itertools
import json
import logging
import os
import re
import time
import zipfile
from contextlib import closing, contextmanager
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlparse, urlsplit, urlunsplit

import httpx

CONFIG_PATH = Path(os.environ.get("MOODLE_MCP_CONFIG", "~/.config/moodle-mcp/config.json")).expanduser()
MAX_FILE_REDIRECTS = 5
DOWNLOAD_ROOT = "~/Downloads/Moodle"
DOWNLOAD_MAX_BYTES = 1024 * 1024 * 1024  # 1 GB
UPLOAD_MAX_BYTES = 100 * 1024 * 1024
JSON_PROBE_BYTES = 64 * 1024  # how much of a JSON download is read to spot a Moodle error body
FETCH_MAX_BYTES = 50 * 1024 * 1024  # files read into memory for their text
ZIP_MAX_PARTS = 500  # slides in a .pptx
ZIP_MAX_BYTES = 100 * 1024 * 1024  # total unpacked XML read from a .docx/.pptx/.xlsx
PDF_MAX_PAGES = 1000
TEXT_MAX_CHARS = 5_000_000

# httpx logs every request URL at INFO, and file downloads carry the token in the query string.
# The MCP server turns INFO logging on, so keep these loggers quiet.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)


_SAFE_CODE = re.compile(r"[a-z0-9_]{1,64}")


def safe_code(code: Any) -> str | None:
    """An error code fit to show: Moodle's own codes are short lowercase identifiers, so anything else
    (which a hostile server could fill with text aimed at the model) becomes the generic "moodleerror"."""
    if code is None:
        return None
    return code if isinstance(code, str) and _SAFE_CODE.fullmatch(code) else "moodleerror"


class MoodleError(RuntimeError):
    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        self.code = safe_code(code)


_TOKEN_PARAM = re.compile(r"((?:ws)?token=)[^&\s'\"<>]+", re.IGNORECASE)


def redact(text: str, token: str | None = None) -> str:
    """Strip a token from text meant for a person or a model: the literal value and any token=/wstoken= param."""
    text = str(text)
    if token:
        text = text.replace(token, "***")
    return _TOKEN_PARAM.sub(lambda m: m.group(1) + "***", text)


# ---------------------------------------------------------------- config

def site_id(url: str | None) -> str:
    """The canonical identity of a Moodle site: scheme and host[:port] lowercased, path kept as written
    (Moodle paths are case-sensitive on most servers), trailing slashes dropped. "" for an empty URL."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    u = urlsplit(raw)
    host = (u.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    try:
        port = u.port
    except ValueError:
        port = None
    scheme = u.scheme.lower()
    if port is not None and (scheme, port) not in (("https", 443), ("http", 80)):
        host += f":{port}"
    return f"{scheme}://{host}{u.path.rstrip('/')}"


def load_config() -> dict:
    cfg: dict = {}
    if CONFIG_PATH.exists():
        cfg = json.loads(CONFIG_PATH.read_text())
    env_url = os.environ.get("MOODLE_URL", "").strip()
    if env_url:
        # The saved token belongs to the saved site; never send it to a different one.
        if site_id(env_url) != site_id(cfg.get("url")):
            cfg.pop("token", None)
        cfg["url"] = env_url
    if os.environ.get("MOODLE_TOKEN"):
        cfg["token"] = os.environ["MOODLE_TOKEN"]
    return cfg


# Characters and escapes that let a URL path mean something other than what it says once a server decodes it.
_BAD_URL_CHARS = re.compile(r"[\x00-\x1f\x7f\\]")
_ENCODED_DOT_SLASH = re.compile(r"%(2e|2f|5c)", re.IGNORECASE)
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def check_site_url(url: str) -> str:
    """Normalise a Moodle site URL and insist on https (plain http only for a Moodle on this machine)."""
    url = (url or "").strip().rstrip("/")
    u = urlparse(url)
    if not u.scheme or not u.hostname or "@" in u.netloc or u.query or u.fragment:
        raise MoodleError(f"{url!r} is not a Moodle site URL (expected something like https://moodle.school.edu).",
                          "badurl")
    scheme = u.scheme.lower()
    if scheme != "https" and not (scheme == "http" and u.hostname.lower() in _LOCAL_HOSTS):
        raise MoodleError(f"The Moodle site URL must start with https:// (got {url}); the token would travel "
                          "unencrypted otherwise.", "badurl")
    return url


def read_saved_config() -> dict | None:
    """The config file exactly as saved (no environment overrides), or None if there is none or it's unreadable."""
    try:
        data = json.loads(CONFIG_PATH.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


LOCK_TIMEOUT = 10.0
LOCK_STALE_SECONDS = 60.0


@contextmanager
def config_lock(timeout: float | None = None):
    """Hold a cross-process lock on the config file while reading-then-writing it (see file_lock)."""
    with file_lock(CONFIG_PATH, timeout):
        yield


@contextmanager
def file_lock(target: Path, timeout: float | None = None):
    """Hold a cross-process lock on `target` (a file in the config folder) while reading-then-writing it.

    The lock is a file `<target>.lock` created with O_CREAT|O_EXCL; a lock older than LOCK_STALE_SECONDS
    is treated as left behind by a crashed process and taken over. Raises MoodleError("locked") after
    `timeout` seconds (default LOCK_TIMEOUT)."""
    folder = target.parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = target.with_name(target.name + ".lock")
    deadline = time.monotonic() + (LOCK_TIMEOUT if timeout is None else timeout)
    while True:
        try:
            fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            try:
                age = time.time() - lock.stat().st_mtime
            except FileNotFoundError:
                continue
            if age > LOCK_STALE_SECONDS:
                # Move it aside first so two processes can't both decide to delete one fresh lock.
                stale = lock.with_name(f"{lock.name}.{os.getpid()}.{os.urandom(4).hex()}.stale")
                try:
                    os.replace(lock, stale)
                    stale.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            if time.monotonic() >= deadline:
                raise MoodleError(f"Another moodle-mcp process is updating {target}; try again in a moment "
                                  f"(or delete {lock} if nothing else is running).", "locked") from None
            time.sleep(0.05)
            continue
        with os.fdopen(fd, "w") as fh:
            fh.write(str(os.getpid()))
        break
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def clear_config() -> bool:
    if CONFIG_PATH.exists():
        CONFIG_PATH.unlink()
        return True
    return False


def _write_private(path: Path, data: bytes) -> None:
    """Write a file atomically, created 0600 from the start (never briefly world-readable) in a 0700 folder.
    On Windows those modes don't set ACLs, so it relies on the profile folder's ACLs."""
    folder = path.parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(folder, 0o700)
    except OSError:
        pass
    tmp = folder / f".{path.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def save_config(cfg: dict) -> None:
    """Write the config atomically and privately (see _write_private)."""
    _write_private(CONFIG_PATH, json.dumps(cfg, indent=2).encode("utf-8"))


# ---------------------------------------------------------------- staying signed in
#
# Moodle tokens can expire (sites often set a few months). Two things keep a long-running server working:
#  1. When Moodle says the token is invalid, the client re-reads the config file, so running `moodle auth`
#     in a terminal fixes a running server without a restart.
#  2. On sites with a Moodle password (not SSO), `moodle auth --password --remember` keeps the password in
#     the OS keychain and the client fetches a fresh token itself. Machines without a keychain (headless
#     Linux) get a private auto-password.json next to the config instead, bound to the site and account;
#     MOODLE_MCP_PASSWORD_FILE can name a file of your own, which moodle-mcp never writes or deletes.

KEYRING_SERVICE = "moodle-mcp"
TOKEN_ERRORS = {"invalidtoken", "accessexception"}


def _keyring():
    try:
        import keyring
    except ImportError:
        return None
    return keyring


def _keyring_user(url: str, username: str) -> str:
    return f"{site_id(url)}|{username}"



def default_password_file() -> Path:
    """The automatic password file for machines without a keychain: next to config.json, mode 0600.

    It holds JSON naming the site and account it belongs to, and is only ever used for that account. It is
    deliberately not called `password`, the name the docs once suggested for a MOODLE_MCP_PASSWORD_FILE."""
    return CONFIG_PATH.parent / "auto-password.json"


def _user_password_file() -> Path | None:
    """The file named by MOODLE_MCP_PASSWORD_FILE, if set. moodle-mcp only ever reads it."""
    raw = os.environ.get("MOODLE_MCP_PASSWORD_FILE", "").strip()
    return Path(raw).expanduser() if raw else None


def _same_file(a: Path, b: Path | None) -> bool:
    if b is None:
        return False
    try:
        return a.resolve() == b.resolve()
    except (OSError, RuntimeError):
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _auto_file_is_ours() -> bool:
    """False when the automatic path is (by accident) the user's own MOODLE_MCP_PASSWORD_FILE: never touch it."""
    return not _same_file(default_password_file(), _user_password_file())


def _read_auto_password() -> tuple[dict | None, str | None]:
    """({site, username, password}, problem) from the automatic password file, or (None, None) if there's none."""
    path = default_password_file()
    if not path.exists():
        return None, None
    text, problem = _read_password_file(path)
    if problem:
        return None, problem
    try:
        data = json.loads(text or "")
    except ValueError:
        data = None
    if not (isinstance(data, dict) and all(isinstance(data.get(k), str) and data.get(k)
                                           for k in ("site", "username", "password"))):
        return None, (f"The password file {path} isn't in the expected format; run "
                      "`moodle auth --password --remember` again.")
    return data, None


def _auto_matches(data: dict | None, url: str, username: str) -> bool:
    return bool(data) and data.get("site") == site_id(url) and data.get("username") == username


def _delete_auto_file() -> bool:
    path = default_password_file()
    if not _auto_file_is_ours() or not path.exists():
        return False
    path.unlink()
    return True


def remember_password(url: str, username: str, password: str) -> str:
    """Remember the password for automatic token renewal. Returns where it went.

    MOODLE_MCP_PASSWORD_FILE set: the user manages that file, nothing is stored. Otherwise the OS keychain;
    if there is none (typical on headless Linux), a private file next to the config (0600 in a 0700 folder)
    that names the site and account it belongs to."""
    if _user_password_file() is not None:
        return "MOODLE_MCP_PASSWORD_FILE (not copied anywhere)"
    kr = _keyring()
    if kr is not None:
        try:
            kr.set_password(KEYRING_SERVICE, _keyring_user(url, username), password)
        except Exception:
            pass
        else:
            _delete_auto_file()  # don't leave an older copy on disk
            return "the system keychain"
    path = default_password_file()
    record = {"site": site_id(url), "username": username, "password": password}
    _write_private(path, json.dumps(record).encode("utf-8"))
    where = ("only your user account can read it" if os.name != "nt"
             else "it's in your profile folder and inherits its permissions")
    return f"{path} (no system keychain here; {where})"


def _read_password_file(path: str | Path) -> tuple[str | None, str | None]:
    """(password, problem) for a password file. On macOS/Linux the file must belong to this user and
    give no access to group/other (chmod 600), checked with fstat on the opened file. Windows has no such mode
    bits, so there the file relies on the folder's ACLs (keep it in your profile folder)."""
    try:
        fd = os.open(Path(path).expanduser(), os.O_RDONLY | getattr(os, "O_BINARY", 0))
    except OSError as e:
        return None, f"The password file {path} can't be opened ({type(e).__name__})."
    with os.fdopen(fd, "rb") as fh:
        if os.name != "nt":
            st = os.fstat(fh.fileno())
            if st.st_uid != os.getuid():
                return None, f"The password file {path} belongs to another user; refusing to use it."
            if st.st_mode & 0o077:
                return None, (f"The password file {path} is accessible to other users; refusing to use it. "
                              f"Run: chmod 600 {path}")
        text = fh.read(64 * 1024).decode("utf-8", "replace").strip()
    return (text or None), (None if text else f"The password file {path} is empty.")


def password_file_problem(include_auto: bool = True) -> str | None:
    """Why the password file renewal would read can't be used, or None when it's fine or there is none.

    That is MOODLE_MCP_PASSWORD_FILE when set; otherwise (with include_auto) the automatic fallback file,
    if it exists."""
    path = _user_password_file()
    if path is not None:
        return _read_password_file(path)[1]
    return _read_auto_password()[1] if include_auto else None


def recall_password(url: str, username: str) -> str | None:
    """The remembered password: MOODLE_MCP_PASSWORD_FILE first (handy for systemd credentials), then the
    keychain, then the private fallback file written on machines without a keychain (only if it was written
    for this site and username)."""
    path = _user_password_file()
    if path is not None:
        return _read_password_file(path)[0]
    kr = _keyring()
    if kr is not None:
        try:
            found = kr.get_password(KEYRING_SERVICE, _keyring_user(url, username))
        except Exception:
            found = None
        if found:
            return found
    data, _ = _read_auto_password()
    return data["password"] if _auto_matches(data, url, username) else None


def forget_password(url: str, username: str) -> str:
    """Delete a remembered password from the OS keychain.

    Also removes the fallback password file if it belongs to this account. Never touches a
    MOODLE_MCP_PASSWORD_FILE. Returns "deleted", "absent" (nothing stored), "nokeyring" (no keyring module
    and no file) or "failed"."""
    file_deleted = False
    if _auto_file_is_ours() and default_password_file().exists():
        data, _ = _read_auto_password()
        if _auto_matches(data, url, username):
            try:
                file_deleted = _delete_auto_file()
            except OSError:
                return "failed"
    kr = _keyring()
    if kr is None:
        return "deleted" if file_deleted else "nokeyring"
    not_found = getattr(getattr(kr, "errors", None), "PasswordDeleteError", ())
    # Also the key format from before site_id() (whole URL lowercased), so upgrades don't leave it behind.
    keys = {_keyring_user(url, username), f"{str(url).rstrip('/').lower()}|{username}"}
    deleted = failed = False
    for key in keys:
        try:
            kr.delete_password(KEYRING_SERVICE, key)
            deleted = True
        except not_found:
            pass
        except Exception:
            failed = True
    return "failed" if failed else "deleted" if (deleted or file_deleted) else "absent"


def password_login(url: str, username: str, password: str, http: httpx.Client | None = None) -> str:
    """Trade a Moodle username/password for a mobile-app token via login/token.php (sites without SSO only)."""
    url = check_site_url(url)
    own = http is None
    http = http or httpx.Client(timeout=httpx.Timeout(connect=10, read=60, write=60, pool=10), follow_redirects=False,
                                headers={"User-Agent": "moodle-mcp/0.1 (MoodleMobile)"})
    try:
        r = http.post(f"{url}/login/token.php",
                      data={"username": username, "password": password, "service": "moodle_mobile_app"})
        out = r.json() if r.status_code < 400 and r.content else None
    except (httpx.HTTPError, ValueError) as e:
        raise MoodleError(redact(f"Password sign-in failed: {type(e).__name__}", password), "network") from None
    finally:
        if own:
            http.close()
    if not isinstance(out, dict):
        raise MoodleError(f"Password sign-in failed (HTTP {r.status_code}). Does this site use single sign-on?",
                          "loginfailed")
    if not out.get("token"):
        msg = redact(str(out.get("error") or "Moodle refused the sign-in"), password)
        raise MoodleError(f"Password sign-in failed: {msg}", redact(str(out.get("errorcode") or "loginfailed"), password))
    return str(out["token"])


def app_login_type(url: str, http: httpx.Client | None = None) -> int | None:
    """How the site signs the Moodle app in (tool_mobile_get_public_config, no token needed):
    1 = username/password inside the app (login/token.php works), 2 = browser, 3 = embedded browser."""
    own = http is None
    http = http or httpx.Client(timeout=httpx.Timeout(connect=10, read=20, write=20, pool=10), follow_redirects=False,
                                headers={"User-Agent": "moodle-mcp/0.1 (MoodleMobile)"})
    try:
        r = http.post(f"{check_site_url(url)}/lib/ajax/service-nologin.php?info=tool_mobile_get_public_config",
                      json=[{"index": 0, "methodname": "tool_mobile_get_public_config", "args": {}}])
        out = r.json()
        value = out[0]["data"]["typeoflogin"] if r.status_code == 200 and not out[0].get("error") else None
        return int(value) if value is not None else None
    except Exception:
        return None
    finally:
        if own:
            http.close()


def parse_token(raw: str) -> str:
    """Accept a bare token or the moodlemobile://token=... link the app launch page produces."""
    raw = raw.strip()
    m = re.search(r"token=([A-Za-z0-9+/=_-]+)", raw)
    if m:
        decoded = base64.b64decode(m.group(1) + "===").decode()
        parts = decoded.split(":::")
        if len(parts) < 2:
            raise ValueError("That link didn't contain a token.")
        return parts[1]
    if not re.fullmatch(r"[A-Za-z0-9]{20,64}", raw):
        raise ValueError("That doesn't look like a Moodle token (expected ~32 letters/digits).")
    return raw


# ---------------------------------------------------------------- formatting

class _TextExtractor(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol", "section"}

    SKIP = {"script", "style", "template"}
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}

    def __init__(self):
        super().__init__()
        self.out: list[str] = []
        self.skip = 0
        # Content a browser wouldn't show (hidden attribute, display:none) is dropped, so text hidden from the
        # student on the page can't reach the model either. Tracks one hidden element and its nesting depth.
        self.hidden_tag: str | None = None
        self.hidden_depth = 0

    # Bootstrap/Moodle classes that hide an element from everyone (sr-only / visually-hidden stay: screen readers
    # read those, so they're part of the page).
    HIDDEN_CLASSES = {"d-none", "hidden", "invisible"}

    @classmethod
    def _is_hidden(cls, attrs) -> bool:
        a = {k.lower(): (v or "") for k, v in attrs}
        style = re.sub(r"/\*.*?\*/", "", a.get("style", "").lower(), flags=re.DOTALL)  # CSS comments split words
        style = re.sub(r"\s+", "", style)
        if "hidden" in a or a.get("aria-hidden", "").strip().lower() == "true":
            return True
        if cls.HIDDEN_CLASSES & set(a.get("class", "").lower().split()):
            return True
        return ("display:none" in style or "visibility:hidden" in style
                or re.search(r"(?:^|;)font-size:0*\.?0+(?:[a-z%]*)(?:!important)?(?:;|$)", style) is not None)

    def handle_starttag(self, tag, attrs):
        if self.hidden_tag is not None:
            if tag == self.hidden_tag:
                self.hidden_depth += 1
            return
        if tag not in self.VOID and self._is_hidden(attrs):
            self.hidden_tag, self.hidden_depth = tag, 1
            return
        if tag in self.SKIP:
            self.skip += 1
        elif tag == "li":
            self.out.append("\n- ")
        elif tag in self.BLOCK:
            self.out.append("\n")
        elif tag == "a":
            href = dict(attrs).get("href")
            if href and href.startswith("http"):
                self._href = href
        elif tag in ("td", "th"):
            self.out.append(" | ")

    def handle_endtag(self, tag):
        if self.hidden_tag is not None:
            if tag == self.hidden_tag:
                self.hidden_depth -= 1
                if self.hidden_depth == 0:
                    self.hidden_tag = None
            return
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)  # a stray </script> must not turn skipping back on for good
        elif tag == "a" and getattr(self, "_href", None):
            self.out.append(f" <{self._href}>")
            self._href = None
        elif tag in self.BLOCK and tag != "li":
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skip and self.hidden_tag is None:
            self.out.append(data)


def html_to_text(html: str | None) -> str:
    if not html:
        return ""
    p = _TextExtractor()
    p.feed(html)
    p.close()
    text = "".join(p.out).replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def fmt_time(ts: int | None) -> str | None:
    if not ts:
        return None
    d = datetime.fromtimestamp(ts)
    # Built by hand because %-d / %-I don't exist on Windows.
    return f"{d:%a %b} {d.day} {d.year} {d.hour % 12 or 12}:{d:%M %p}"


FLATTEN_MAX_DEPTH = 10
_PARAM_NAME = re.compile(r"[A-Za-z0-9_]+")
# Names the client sets itself. PHP trims and decodes parameter names (" wsfunction", "ws.function" and
# "wsfunction" can all land on $_POST['wsfunction']), so only plain identifiers are accepted and these are refused.
_RESERVED_PARAMS = {"wstoken", "wsfunction", "moodlewsrestformat"}


def _flatten(prefix: str, value: Any, out: dict, depth: int = 0) -> None:
    """Moodle REST wants nested params as courseids[0]=1&options[0][name]=x.

    Every dict key at every level must be a plain identifier ([A-Za-z0-9_]+), and the top level may not use
    the names the client sets itself (wstoken, wsfunction, moodlewsrestformat, moodlewssetting*)."""
    if depth > FLATTEN_MAX_DEPTH:
        raise MoodleError(f"Parameters are nested more than {FLATTEN_MAX_DEPTH} levels deep.", "badparams")
    if isinstance(value, dict):
        for k, v in value.items():
            k = str(k)
            if "[" in k or "]" in k:
                raise MoodleError(f"Parameter names can't contain [ or ]: {k!r}. Nest dicts/lists instead.", "badparams")
            if not _PARAM_NAME.fullmatch(k):
                raise MoodleError(f"Parameter names may only use letters, digits and _: {k!r}.", "badparams")
            if not prefix and (k.lower() in _RESERVED_PARAMS or k.lower().startswith("moodlewssetting")):
                raise MoodleError(f"{k!r} is set by moodle-mcp itself and can't be passed as a parameter.", "badparams")
            _flatten(f"{prefix}[{k}]" if prefix else k, v, out, depth + 1)
    elif isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            _flatten(f"{prefix}[{i}]", v, out, depth + 1)
    elif isinstance(value, bool):
        out[prefix] = int(value)
    elif value is not None:
        out[prefix] = value


# ---------------------------------------------------------------- client

class Moodle:
    def __init__(self, url: str | None = None, token: str | None = None):
        cfg = load_config()
        if not (url or cfg.get("url")):
            raise MoodleError("No Moodle site configured. Run `moodle auth --url https://moodle.yourschool.edu` "
                              "in a terminal (or set MOODLE_URL).", "notoken")
        self.url = check_site_url(url or cfg["url"])
        self.token = token or cfg.get("token")
        # Only a token that came from the config file may be swapped for a fresh one later.
        self._renewable = token is None and not os.environ.get("MOODLE_TOKEN") and url is None
        if not self.token:
            raise MoodleError(
                "No Moodle token configured. Run `moodle auth` in a terminal to add one.", "notoken"
            )
        # Direct first; reads may fall back to a VPN interface bound to this site only (see vpnfallback.py).
        from . import vpnfallback
        try:
            transport = vpnfallback.make_transport(self.url)
        except vpnfallback.VpnConfigError as e:
            raise MoodleError(f"VPN fallback config is invalid: {e}", "vpnconfig") from None
        # No automatic redirects: a redirected POST would replay wstoken to wherever Location points.
        self.http = httpx.Client(timeout=httpx.Timeout(connect=10, read=60, write=60, pool=10), follow_redirects=False,
                                 headers={"User-Agent": "moodle-mcp/0.1 (MoodleMobile)"}, transport=transport)
        self._me: dict | None = None

    # -- raw ------------------------------------------------------------
    @contextmanager
    def _net(self, what: str = "Moodle"):
        """Turn httpx network errors into MoodleError with the token scrubbed (httpx messages include URLs)."""
        try:
            yield
        except httpx.HTTPError as e:
            raise MoodleError(redact(f"{what}: network error ({type(e).__name__}: {e})", self.token), "network") from None

    def _adopt_saved_token(self) -> bool:
        """Switch to the token in the config file if it belongs to this site and differs from ours."""
        cfg = load_config()
        if site_id(cfg.get("url")) != site_id(self.url):
            return False
        if cfg.get("token") and cfg["token"] != self.token:
            self.token, self._me = cfg["token"], None
            return True
        return False

    def renew_token(self) -> bool:
        """Swap an expired token for a working one without a restart. Returns True if the token changed:
        either the config file now holds a different token (the user ran `moodle auth`), or a remembered
        password got a new one from login/token.php (which is then saved).

        The sign-in happens without holding the config lock (it's a network call); the save then happens
        under the lock and only if the file still holds the site, account and token we started from, so a
        `moodle auth` or `moodle logout` that ran meanwhile is never overwritten or undone."""
        if not self._renewable:
            return False
        if self._adopt_saved_token():
            return True
        cfg = load_config()
        if site_id(cfg.get("url")) != site_id(self.url):
            return False
        start = read_saved_config()
        username = cfg.get("username")
        if not (cfg.get("remember") and username):
            return False
        password = recall_password(self.url, username)
        if not password:
            return False
        try:
            token = password_login(self.url, username, password, self.http)
        except MoodleError:
            return False
        if token == self.token or start is None or site_id(start.get("url")) != site_id(self.url):
            return False

        def same(a: dict | None, b: dict) -> bool:
            return (a is not None and site_id(a.get("url")) == site_id(b.get("url"))
                    and a.get("username") == b.get("username") and a.get("token") == b.get("token"))

        try:
            with config_lock():
                # Update the file itself (not the env-merged view) so env settings never get written to disk.
                saved = read_saved_config()
                if not same(saved, start):
                    changed = True
                else:
                    changed = False
                    saved.update(token=token, saved_at=int(time.time()))
                    save_config(saved)
        except MoodleError:
            return False
        if changed:
            # Someone ran `moodle auth` or `moodle logout` while we signed in: their choice wins.
            return self._adopt_saved_token()
        self.token, self._me = token, None
        return True

    def call(self, wsfunction: str, /, **params) -> Any:
        try:
            return self._call(wsfunction, params)
        except MoodleError as e:
            if e.code in TOKEN_ERRORS and self.renew_token():
                return self._call(wsfunction, params)
            raise

    def _call(self, wsfunction: str, params: dict) -> Any:
        data: dict = {}
        _flatten("", params, data)
        data.update(wstoken=self.token, wsfunction=wsfunction, moodlewsrestformat="json")
        with self._net(wsfunction):
            r = self.http.post(f"{self.url}/webservice/rest/server.php", data=data)
        if r.is_redirect:
            raise MoodleError(f"{wsfunction}: Moodle answered with a redirect (HTTP {r.status_code}). "
                              "Check the site URL (https, www, sub-path).", "redirect")
        if r.status_code >= 400:
            raise MoodleError(f"{wsfunction}: Moodle returned HTTP {r.status_code}.", "httperror")
        try:
            out = r.json() if r.content else None
        except ValueError:
            raise MoodleError(f"{wsfunction}: Moodle did not answer with JSON. Check the site URL.", "badresponse") from None
        if isinstance(out, dict) and "exception" in out:
            code = out.get("errorcode")
            msg = out.get("message", "Moodle error")
            if code in ("invalidtoken", "accessexception") and "token" in msg.lower():
                msg += " — the token is missing or expired; run `moodle auth` again."
            raise MoodleError(f"{wsfunction}: {msg}", code)
        return out

    @property
    def me(self) -> dict:
        if self._me is None:
            self._me = self.call("core_webservice_get_site_info")
        return self._me

    def whoami(self) -> dict:
        m = self.me
        return {
            "site": m.get("sitename"), "url": m.get("siteurl"), "release": m.get("release"),
            "userid": m.get("userid"), "username": m.get("username"), "fullname": m.get("fullname"),
            "functions_available": len(m.get("functions", [])),
            **self.token_info(),
            "connection": self.connection_info(),
        }

    def connection_info(self) -> dict:
        """Direct or VPN fallback: config summary and the path the last request took (no secrets)."""
        from . import vpnfallback
        t = getattr(self.http, "_transport", None)
        if isinstance(t, vpnfallback.FallbackTransport):
            return {**vpnfallback.describe(t.settings), "last_request_via": t.last_path}
        return {"vpn_fallback": "off", "last_request_via": "direct"}

    def token_info(self) -> dict:
        """How old the saved token is and whether it can renew itself (no secrets)."""
        cfg = load_config() if self._renewable else {}
        info: dict = {}
        if cfg.get("saved_at") and cfg.get("token") == self.token:
            info["token_age_days"] = int((time.time() - cfg["saved_at"]) // 86400)
        info["auto_renew"] = bool(self._renewable and cfg.get("remember") and cfg.get("username"))
        if info["auto_renew"]:
            problem = password_file_problem()
            if problem:
                info["auto_renew"] = False
                info["auto_renew_problem"] = problem
        return info

    def has_function(self, name: str) -> bool:
        return any(f.get("name") == name for f in self.me.get("functions", []))

    def functions(self, match: str | None = None) -> list[str]:
        """Names of every web-service function this token may call, optionally filtered by a substring."""
        names = sorted(f["name"] for f in self.me.get("functions", []))
        return [n for n in names if match.lower() in n.lower()] if match else names

    # -- courses ----------------------------------------------------------
    def courses(self, which: str = "inprogress") -> list[dict]:
        """which: inprogress | future | past | all"""
        if which != "all" and self.has_function("core_course_get_enrolled_courses_by_timeline_classification"):
            res = self.call("core_course_get_enrolled_courses_by_timeline_classification",
                            classification=which, limit=0)
            raw = res.get("courses", [])
        else:
            raw = self.call("core_enrol_get_users_courses", userid=self.me["userid"])
        return [{
            "id": c["id"], "shortname": _u(c.get("shortname")), "fullname": _u(c.get("fullname")),
            "start": fmt_time(c.get("startdate")), "end": fmt_time(c.get("enddate")),
            "progress": c.get("progress"), "url": f"{self.url}/course/view.php?id={c['id']}",
        } for c in raw]

    def course_contents(self, course_id: int, include_descriptions: bool = True) -> list[dict]:
        sections = self.call("core_course_get_contents", courseid=course_id)
        out = []
        for s in sections:
            mods = []
            for m in s.get("modules", []):
                if m.get("uservisible") is False:
                    continue
                mod = {"cmid": m["id"], "type": m.get("modname"), "name": _u(m.get("name")),
                       "instance": m.get("instance"), "url": m.get("url")}
                dates = [f"{d['label']} {fmt_time(d['timestamp'])}" for d in m.get("dates", []) if d.get("timestamp")]
                if dates:
                    mod["dates"] = dates
                if include_descriptions and m.get("description"):
                    mod["description"] = html_to_text(m["description"])[:1500]
                files = [{"filename": f["filename"], "fileurl": f.get("fileurl"), "size": f.get("filesize"),
                          "modified": fmt_time(f.get("timemodified"))}
                         for f in m.get("contents", []) if f.get("type") == "file"]
                if files:
                    mod["files"] = files
                if m.get("modname") == "url":
                    ext = [f.get("fileurl") for f in m.get("contents", []) if f.get("type") == "url"]
                    if ext:
                        mod["external_url"] = ext[0]
                comp = m.get("completiondata")
                if comp:
                    mod["completed"] = bool(comp.get("state"))
                mods.append(mod)
            sec = {"section": s.get("section"), "name": _u(s.get("name")), "modules": mods}
            if include_descriptions and s.get("summary"):
                sec["summary"] = html_to_text(s["summary"])[:3000]
            if mods or sec.get("summary"):
                out.append(sec)
        return out

    def search(self, query: str, course_ids: list[int] | None = None) -> list[dict]:
        """Case-insensitive search over module names, descriptions, section text and file names."""
        q = query.lower()
        ids = course_ids or [c["id"] for c in self.courses()]
        hits = []
        for cid in ids:
            for sec in self.course_contents(cid):
                if q in (sec.get("summary") or "").lower() or q in (sec.get("name") or "").lower():
                    hits.append({"course": cid, "section": sec["name"], "match": "section text",
                                 "excerpt": _excerpt(sec.get("summary") or sec["name"], q)})
                for m in sec["modules"]:
                    blob = " ".join([m.get("name") or "", m.get("description") or "",
                                     *[f["filename"] for f in m.get("files", [])]]).lower()
                    if q in blob:
                        hits.append({"course": cid, "section": sec["name"], "cmid": m["cmid"],
                                     "type": m["type"], "name": m["name"], "url": m["url"],
                                     "excerpt": _excerpt(m.get("description") or m["name"], q)})
        return hits

    # -- deadlines --------------------------------------------------------
    def deadlines(self, days_ahead: int = 14, days_back: int = 0, course_id: int | None = None) -> list[dict]:
        now = int(time.time())
        params = dict(timesortfrom=now - days_back * 86400, timesortto=now + days_ahead * 86400,
                      limitnum=50, limittononsuspendedevents=True)
        if course_id:
            res = self.call("core_calendar_get_action_events_by_course", courseid=course_id,
                            timesortfrom=params["timesortfrom"], timesortto=params["timesortto"], limitnum=50)
        else:
            res = self.call("core_calendar_get_action_events_by_timesort", **params)
        out = []
        for e in res.get("events", []):
            out.append({
                "name": _u(e.get("activityname") or e.get("name")),
                "course": _u((e.get("course") or {}).get("shortname")),
                "course_id": (e.get("course") or {}).get("id"),
                "type": e.get("modulename"), "cmid": _cmid(e.get("url")),
                "due": fmt_time(e.get("timesort")), "due_ts": e.get("timesort"),
                "overdue": e.get("timesort", now) < now or bool(e.get("overdue")),
                "action": (e.get("action") or {}).get("name"),
                "url": e.get("url"),
            })
        return out

    # -- assignments ------------------------------------------------------
    def assignments(self, course_ids: list[int] | None = None, include_status: bool = True,
                    only_open: bool = False) -> list[dict]:
        ids = course_ids or [c["id"] for c in self.courses()]
        res = self.call("mod_assign_get_assignments", courseids=ids)
        now = time.time()
        out = []
        for c in res.get("courses", []):
            for a in c.get("assignments", []):
                if only_open and a.get("duedate") and a.get("cutoffdate") and a["cutoffdate"] < now:
                    continue
                item = {
                    "assign_id": a["id"], "cmid": a["cmid"], "course": _u(c.get("shortname")), "course_id": c["id"],
                    "name": _u(a["name"]), "due": fmt_time(a.get("duedate")), "due_ts": a.get("duedate") or None,
                    "cutoff": fmt_time(a.get("cutoffdate")),
                    "url": f"{self.url}/mod/assign/view.php?id={a['cmid']}",
                }
                if include_status:
                    try:
                        item.update(self._assign_status_brief(a["id"]))
                    except MoodleError as e:
                        item["status_error"] = str(e)
                out.append(item)
        out.sort(key=lambda x: x.get("due_ts") or 1 << 40)
        return out

    def _assign_status_brief(self, assign_id: int) -> dict:
        st = self.call("mod_assign_get_submission_status", assignid=assign_id)
        last = st.get("lastattempt") or {}
        sub = last.get("submission") or (last.get("teamsubmission") or {})
        fb = st.get("feedback") or {}
        brief = {"submission": sub.get("status", "nosubmission"),
                 "grading": last.get("gradingstatus")}
        if fb.get("gradefordisplay"):
            brief["grade"] = html_to_text(fb["gradefordisplay"])
        return brief

    def assignment(self, assign_id: int | None = None, cmid: int | None = None) -> dict:
        """Full detail for one assignment: instructions, attachments, dates, submission, feedback."""
        if assign_id is None:
            if cmid is None:
                raise MoodleError("Give assign_id or cmid.")
            cm = self.call("core_course_get_course_module", cmid=cmid)["cm"]
            assign_id, course_id = cm["instance"], cm["course"]
        else:
            course_id = None
        res = self.call("mod_assign_get_assignments", courseids=[course_id] if course_id else [])
        a = next((a for c in res.get("courses", []) for a in c.get("assignments", []) if a["id"] == assign_id), None)
        if not a:
            raise MoodleError(f"Assignment {assign_id} not found in your courses.")
        st = self.call("mod_assign_get_submission_status", assignid=assign_id)
        last = st.get("lastattempt") or {}
        sub = last.get("submission") or {}
        sub_files, sub_text = [], None
        for p in sub.get("plugins", []):
            for fa in p.get("fileareas", []) or []:
                sub_files += [{"filename": f["filename"], "fileurl": f.get("fileurl")} for f in fa.get("files", [])]
            for ef in p.get("editorfields", []) or []:
                if ef.get("text"):
                    sub_text = html_to_text(ef["text"])
        plugins = [c["plugin"] for c in a.get("configs", [])
                   if c.get("subtype") == "assignsubmission" and c.get("name") == "enabled" and c.get("value") == "1"
                   and c.get("plugin") != "comments"]
        fb = st.get("feedback") or {}
        feedback_text = []
        for p in fb.get("plugins", []) or []:
            for ef in p.get("editorfields", []) or []:
                if ef.get("text"):
                    feedback_text.append(html_to_text(ef["text"]))
        return {
            "assign_id": a["id"], "cmid": a["cmid"], "name": _u(a["name"]),
            "url": f"{self.url}/mod/assign/view.php?id={a['cmid']}",
            "opens": fmt_time(a.get("allowsubmissionsfromdate")), "due": fmt_time(a.get("duedate")),
            "cutoff": fmt_time(a.get("cutoffdate")), "grading_due": fmt_time(a.get("gradingduedate")),
            "submission_types": plugins,
            "requires_submit_button": bool(a.get("submissiondrafts")),
            "requires_statement": bool(a.get("requiresubmissionstatement")),
            "instructions": html_to_text(a.get("intro")),
            "attachments": [{"filename": f["filename"], "fileurl": f.get("fileurl")} for f in a.get("introattachments", [])],
            "submission_status": sub.get("status", "nosubmission"),
            "last_modified": fmt_time(sub.get("timemodified")),
            "grading_status": last.get("gradingstatus"),
            "can_edit": last.get("canedit"), "can_submit": last.get("cansubmit"),
            "submitted_files": sub_files, "submitted_text": sub_text,
            "grade": html_to_text(fb.get("gradefordisplay")) or None,
            "feedback": "\n\n".join(feedback_text) or None,
            "time_remaining": None if not a.get("duedate") else _remaining(a["duedate"]),
        }

    # -- grades -----------------------------------------------------------
    def grades(self, course_id: int) -> list[dict]:
        res = self.call("gradereport_user_get_grade_items", courseid=course_id, userid=self.me["userid"])
        items = []
        for ug in res.get("usergrades", []):
            for g in ug.get("gradeitems", []):
                items.append({
                    "item": g.get("itemname") or ("Course total" if g.get("itemtype") == "course" else g.get("itemtype")),
                    "type": g.get("itemmodule") or g.get("itemtype"), "cmid": g.get("cmid"),
                    "grade": g.get("gradeformatted"), "max": g.get("grademax"),
                    "percent": g.get("percentageformatted"), "weight": g.get("weightformatted"),
                    "feedback": html_to_text(g.get("feedback")) or None,
                })
        return items

    def course_overview_grades(self) -> list[dict]:
        res = self.call("gradereport_overview_get_course_grades", userid=self.me["userid"])
        names = {c["id"]: c["shortname"] for c in self.courses("all")}
        return [{"course_id": g["courseid"], "course": names.get(g["courseid"]), "grade": g.get("grade")}
                for g in res.get("grades", [])]

    # -- modules ----------------------------------------------------------
    def read_module(self, cmid: int) -> dict:
        """Open any course activity/resource by its cmid and return what's readable in it."""
        cm = self.call("core_course_get_course_module", cmid=cmid)["cm"]
        kind, inst, course = cm["modname"], cm["instance"], cm["course"]
        base = {"cmid": cmid, "type": kind, "name": _u(cm.get("name")), "course_id": course,
                "url": f"{self.url}/mod/{kind}/view.php?id={cmid}"}

        def by_course(fn: str, key: str) -> dict:
            res = self.call(fn, courseids=[course])
            return next((x for x in res.get(key, []) if x.get("id") == inst or x.get("coursemodule") == cmid), {})

        if kind == "assign":
            return {**base, **self.assignment(assign_id=inst)}
        if kind == "page":
            p = by_course("mod_page_get_pages_by_courses", "pages")
            return {**base, "intro": html_to_text(p.get("intro")), "content": html_to_text(p.get("content")),
                    "files": _files(p.get("contentfiles"))}
        if kind == "resource":
            r = by_course("mod_resource_get_resources_by_courses", "resources")
            return {**base, "intro": html_to_text(r.get("intro")), "files": _files(r.get("contentfiles"))}
        if kind == "url":
            u = by_course("mod_url_get_urls_by_courses", "urls")
            return {**base, "external_url": u.get("externalurl"), "intro": html_to_text(u.get("intro"))}
        if kind == "folder":
            f = by_course("mod_folder_get_folders_by_courses", "folders")
            contents = self.call("core_course_get_contents", courseid=course,
                                 options=[{"name": "cmid", "value": cmid}])
            files = [{"filename": c["filename"], "path": c.get("filepath"), "fileurl": c.get("fileurl")}
                     for s in contents for m in s.get("modules", []) if m["id"] == cmid
                     for c in m.get("contents", []) if c.get("type") == "file"]
            return {**base, "intro": html_to_text(f.get("intro")), "files": files}
        if kind == "label":
            lb = by_course("mod_label_get_labels_by_courses", "labels")
            return {**base, "content": html_to_text(lb.get("intro"))}
        if kind == "forum":
            return {**base, "discussions": self.forum_discussions(inst)}
        if kind == "quiz":
            q = by_course("mod_quiz_get_quizzes_by_courses", "quizzes")
            att = self.call("mod_quiz_get_user_attempts", quizid=inst, status="all").get("attempts", [])
            best = None
            try:
                best = self.call("mod_quiz_get_user_best_grade", quizid=inst).get("grade")
            except MoodleError:
                pass
            return {**base, "intro": html_to_text(q.get("intro")), "opens": fmt_time(q.get("timeopen")),
                    "closes": fmt_time(q.get("timeclose")), "time_limit_min": (q.get("timelimit") or 0) // 60 or None,
                    "attempts_allowed": q.get("attempts") or "unlimited", "grade_max": q.get("grade"),
                    "your_attempts": [{"state": a["state"], "finished": fmt_time(a.get("timefinish")),
                                       "grade": a.get("sumgrades")} for a in att],
                    "best_grade": best}
        # Fallback: whatever core_course_get_contents knows about it.
        return {**base, "note": f"No dedicated reader for '{kind}'; showing the course listing entry.",
                "entry": next((m for s in self.course_contents(course) for m in s["modules"] if m["cmid"] == cmid), None)}

    # -- forums -----------------------------------------------------------
    def forum_discussions(self, forum_id: int, limit: int = 15) -> list[dict]:
        res = self.call("mod_forum_get_forum_discussions", forumid=forum_id, sortorder=-1, page=0, perpage=limit)
        return [{"discussion_id": d["discussion"], "subject": _u(d.get("subject") or d.get("name")),
                 "author": d.get("userfullname"), "posted": fmt_time(d.get("created")), "posted_ts": d.get("created"),
                 "replies": d.get("numreplies"), "message": html_to_text(d.get("message"))[:2500],
                 "attachments": _files(d.get("attachments"))}
                for d in res.get("discussions", [])]

    def discussion(self, discussion_id: int) -> list[dict]:
        res = self.call("mod_forum_get_discussion_posts", discussionid=discussion_id, sortby="created",
                        sortdirection="ASC")
        return [{"author": (p.get("author") or {}).get("fullname"), "posted": fmt_time(p.get("timecreated")),
                 "subject": _u(p.get("subject")), "message": html_to_text(p.get("message")),
                 "attachments": _files(p.get("attachments"))} for p in res.get("posts", [])]

    def announcements(self, course_ids: list[int] | None = None, per_course: int = 5) -> list[dict]:
        ids = course_ids or [c["id"] for c in self.courses()]
        forums = self.call("mod_forum_get_forums_by_courses", courseids=ids)
        out = []
        for f in forums:
            if f.get("type") != "news":
                continue
            for d in self.forum_discussions(f["id"], per_course):
                out.append({"course_id": f["course"], **d})
        out.sort(key=lambda d: d.get("posted_ts") or 0, reverse=True)
        return out

    def notifications(self, limit: int = 20, unread_only: bool = False) -> list[dict]:
        res = self.call("message_popup_get_popup_notifications", useridto=self.me["userid"],
                        newestfirst=1, limit=limit, offset=0)
        out = [{"subject": _u(n.get("subject")), "read": n.get("read"), "when": fmt_time(n.get("timecreated")),
                "text": html_to_text(n.get("smallmessage") or n.get("fullmessage"))[:600],
                "url": n.get("contexturl")} for n in res.get("notifications", [])]
        return [n for n in out if not n["read"]] if unread_only else out

    # -- files ------------------------------------------------------------
    def _same_origin(self, url: str) -> bool:
        """True when `url` has exactly the configured site's scheme and host[:port], with no user@ part."""
        site, u = urlparse(self.url), urlparse(url)
        return (bool(u.scheme) and bool(u.netloc) and "@" not in u.netloc
                and u.scheme.lower() == site.scheme.lower() and u.netloc.lower() == site.netloc.lower())

    def _check_file_path(self, url: str, what: str = "badfileurl") -> None:
        """Insist that `url`'s path is a plain pluginfile.php path directly under the configured site's path.

        Checked on the raw text, before httpx normalises anything: no backslashes, control characters,
        `.`/`..` segments or percent-encoded dots/slashes (which servers may decode into those), and the
        path must start with <site path>/pluginfile.php/ or <site path>/webservice/pluginfile.php/."""
        if _BAD_URL_CHARS.search(url):
            raise MoodleError("Refusing a file URL with backslashes or control characters.", what)
        path = urlsplit(url).path
        if _ENCODED_DOT_SLASH.search(path):
            raise MoodleError("Refusing a file URL with encoded dots or slashes in its path.", what)
        if any(seg in (".", "..") for seg in path.split("/")):
            raise MoodleError("Refusing a file URL with . or .. in its path.", what)
        site_path = urlsplit(self.url).path.rstrip("/")
        if not (path.startswith(f"{site_path}/pluginfile.php/") or path.startswith(f"{site_path}/webservice/pluginfile.php/")):
            raise MoodleError("That is not a Moodle file URL on your site (expected …/pluginfile.php/…).", what)

    def _file_url(self, fileurl: str) -> str:
        """The token-bearing download URL for a Moodle `fileurl`, after checking it belongs to this site.

        Only pluginfile.php URLs under the configured site get the token; anything else could hand it to a
        third party or another app on the same host (a file URL can come from a teacher-written page or a
        forum post)."""
        fileurl = fileurl.strip()
        if not self._same_origin(fileurl):
            raise MoodleError("Refusing to fetch a file from outside your Moodle site. "
                              "Pass a fileurl returned by another moodle_* tool.", "badfileurl")
        self._check_file_path(fileurl)
        u = urlsplit(fileurl)
        site_path = urlsplit(self.url).path.rstrip("/")
        path = u.path
        if path.startswith(f"{site_path}/pluginfile.php/"):
            path = f"{site_path}/webservice{path[len(site_path):]}"
        query = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True) if k not in ("token", "wstoken")]
        query.append(("token", self.token))
        return urlunsplit((u.scheme, u.netloc, path, urlencode(query), ""))

    def _open_file(self, fileurl: str) -> httpx.Response:
        """GET a Moodle file as a streamed response (wrap it in `closing()`).

        Redirects are followed by hand, at most MAX_FILE_REDIRECTS times, and only to pluginfile.php URLs on
        the same site that pass the same path checks as the original URL. `Accept-Encoding: identity` keeps the
        size caps honest: a gzip body could otherwise expand far past them before a byte is counted."""
        url = self._file_url(fileurl)
        for _ in range(MAX_FILE_REDIRECTS + 1):
            with self._net("file download"):
                r = self.http.send(self.http.build_request("GET", url, headers={"Accept-Encoding": "identity"}),
                                   stream=True)
            if r.is_redirect:
                location = r.headers.get("location", "")
                r.close()
                loc_path = urlsplit(location).path
                if (_BAD_URL_CHARS.search(location) or _ENCODED_DOT_SLASH.search(loc_path)
                        or any(seg in (".", "..") for seg in loc_path.split("/"))):
                    raise MoodleError("The file download redirected to a suspicious URL; not following it.", "redirect")
                url = urljoin(url, location)
                if not self._same_origin(url):
                    raise MoodleError("The file download redirected to another site; not following it.", "redirect")
                self._check_file_path(url, "redirect")
                continue
            if r.status_code >= 400:
                r.close()
                raise MoodleError(f"File download failed (HTTP {r.status_code}).", "httperror")
            return r
        raise MoodleError("The file download redirected too many times.", "redirect")

    def fetch_file(self, fileurl: str) -> tuple[bytes, str, str]:
        with closing(self._open_file(fileurl)) as r, self._net("file download"):
            data = _read_capped(r, FETCH_MAX_BYTES)
            ctype = r.headers.get("content-type", "")
        if "application/json" in ctype:
            _raise_if_moodle_error(data)
        name = unquote(Path(urlparse(fileurl).path).name)
        return data, ctype, name

    def download(self, fileurl: str, dest: str = DOWNLOAD_ROOT, root: str | None = None,
                 created_dirs: list[str] | None = None) -> str:
        """Stream a Moodle file into `dest` and return the new file's path. Never overwrites: a clash gets
        ` (1)`, ` (2)`… appended. With `root`, `dest` (absolute, or relative to root) must resolve inside root.
        Folders this call creates are appended to `created_dirs` (outermost first), if given."""
        d = _dest_dir(dest, root)
        name = safe_filename(urlparse(fileurl).path)
        with closing(self._open_file(fileurl)) as r, self._net("file download"):
            ctype = r.headers.get("content-type", "")
            chunks = r.iter_bytes()
            if "application/json" in ctype:
                # pluginfile.php reports errors as a small JSON body. Look at the first JSON_PROBE_BYTES only;
                # a real .json file of any size is then streamed to disk like everything else.
                head = bytearray()
                for chunk in chunks:
                    head += chunk
                    if len(head) > JSON_PROBE_BYTES:
                        break
                _raise_if_moodle_error(bytes(head))
                chunks = itertools.chain([bytes(head)], chunks)
            missing = []
            cur = d
            while not cur.exists() and cur.parent != cur:
                missing.append(cur)
                cur = cur.parent
            d.mkdir(parents=True, exist_ok=True)
            if created_dirs is not None:
                created_dirs.extend(str(x) for x in reversed(missing))
            path, fh = _create_unique(d, name)
            try:
                with fh:
                    total = 0
                    for chunk in chunks:
                        total += len(chunk)
                        if total > DOWNLOAD_MAX_BYTES:
                            raise MoodleError(f"File is larger than {DOWNLOAD_MAX_BYTES // 2**20} MB; not saving it.",
                                              "toolarge")
                        fh.write(chunk)
            except BaseException:
                path.unlink(missing_ok=True)
                raise
        _mark_of_the_web(path, fileurl)
        return str(path)

    def file_text(self, fileurl: str) -> str:
        data, ctype, name = self.fetch_file(fileurl)
        return extract_text(data, ctype, name)

    # -- writes -----------------------------------------------------------
    def upload_draft(self, path: str, itemid: int = 0) -> int:
        p = check_upload_path(path)
        with p.open("rb") as fh, self._net("file upload"):
            r = self.http.post(f"{self.url}/webservice/upload.php",
                               data={"token": self.token, "filearea": "draft", "itemid": itemid},
                               files={"file_1": (p.name, fh)})
        if r.status_code >= 300:
            raise MoodleError(f"File upload failed (HTTP {r.status_code}).", "httperror")
        try:
            res = r.json()
        except ValueError:
            raise MoodleError("File upload: Moodle did not answer with JSON.", "badresponse") from None
        if isinstance(res, dict) and ("error" in res or "exception" in res):
            raise MoodleError(res.get("error") or res.get("message") or "File upload failed", res.get("errorcode"))
        return res[0]["itemid"]

    def save_submission(self, assign_id: int, text_html: str | None = None,
                        file_paths: list[str] | None = None, submit_for_grading: bool = False) -> dict:
        plugindata: dict = {}
        if text_html is not None:
            plugindata["onlinetext_editor"] = {"text": text_html, "format": 1, "itemid": 0}
        if file_paths:
            for fp in file_paths:  # check every file before uploading any of them
                check_upload_path(fp)
            itemid = 0
            for fp in file_paths:
                itemid = self.upload_draft(fp, itemid)
            plugindata["files_filemanager"] = itemid
        if not plugindata:
            raise MoodleError("Nothing to submit: give text and/or files.")
        warnings = self.call("mod_assign_save_submission", assignmentid=assign_id, plugindata=plugindata)
        result = {"saved": True, "warnings": warnings or []}
        if submit_for_grading:
            w2 = self.call("mod_assign_submit_for_grading", assignmentid=assign_id, acceptsubmissionstatement=1)
            result["submitted_for_grading"] = True
            result["warnings"] += w2 or []
        result["status_now"] = self._assign_status_brief(assign_id)
        return result


# ---------------------------------------------------------------- helpers

_UNSAFE_NAME_CHARS = re.compile(r'[\x00-\x1f<>:"|?*]')
# File types Windows Explorer runs or follows on its own (folder customisation, shortcuts, search connectors).
_SHELL_ACTIVE_SUFFIXES = (".library-ms", ".searchconnector-ms", ".url", ".scf", ".lnk", ".settingcontent-ms")
_WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def safe_filename(raw: str) -> str:
    """A plain file name from a URL path: decoded first, then reduced to its last part, so `..%2f..%2fx` can't escape."""
    name = unquote(raw).replace("\\", "/").rsplit("/", 1)[-1].strip()
    if re.match(r"^[A-Za-z]:", name):
        raise MoodleError("Refusing a file name with a drive prefix.", "badfilename")
    name = _UNSAFE_NAME_CHARS.sub("_", name).rstrip(". ")
    if name in ("", ".", ".."):
        raise MoodleError("The file URL has no usable file name.", "badfilename")
    if name.split(".", 1)[0].upper() in _WINDOWS_RESERVED:
        name = "_" + name
    low = name.lower()
    if low == "desktop.ini" or low.endswith(_SHELL_ACTIVE_SUFFIXES):
        name += ".download"  # Explorer acts on these just by showing the folder (or with one click)
    return name


def _mark_of_the_web(path: Path, source_url: str) -> None:
    """On Windows, tag a downloaded file as coming from the internet (Zone.Identifier stream), like a browser
    does, so Office opens it in Protected View and SmartScreen checks it. Ignored on other systems and on
    drives without alternate data streams (FAT32, network shares)."""
    if os.name != "nt":
        return
    u = urlsplit(source_url)
    host_url = urlunsplit((u.scheme, u.netloc, u.path, "", ""))  # never the query: it can carry a token
    try:
        with open(f"{path}:Zone.Identifier", "w", encoding="utf-8", newline="") as fh:
            fh.write(f"[ZoneTransfer]\r\nZoneId=3\r\nHostUrl={host_url}\r\n")
    except OSError:
        pass


def _dest_dir(dest: str, root: str | None) -> Path:
    d = Path(dest).expanduser()
    if root is None:
        return d
    base = Path(root).expanduser()
    if not d.is_absolute():
        d = base / d
    base_r, d_r = base.resolve(), d.resolve()
    if d_r != base_r and base_r not in d_r.parents:
        raise MoodleError(f"dest_dir must be inside {root} (give a subfolder name such as 'CHEM 111').", "baddest")
    return d_r


_READ_VERBS = {"get", "search", "list", "count", "check", "can", "is", "has"}
_PREDICATE_VERBS = {"check", "can", "is", "has"}  # yes/no questions such as mod_forum_can_add_discussion
# Words that mean a write anywhere in the name, even after a read verb (get_..._and_save would be odd, but be safe).
# "read" is deliberately not here: Moodle's mark-as-read functions use "mark", and "read" shows up in getters.
_WRITE_WORDS = {"add", "create", "update", "delete", "remove", "save", "submit", "set", "send", "mark", "edit",
                "insert", "upload", "import", "reset", "lock", "unlock", "grant", "revoke", "toggle", "process",
                "start", "finish", "accept", "decline", "confirm", "copy", "move", "duplicate", "restore", "approve",
                "reject", "change", "enable", "disable", "block", "unblock", "mute", "unmute", "star", "unstar",
                "trigger", "log", "join", "launch", "record", "notify", "subscribe", "unsubscribe", "complete",
                "purge", "clear", "viewed"}
# Functions that hand out credentials (e.g. tool_mobile_get_autologin_key) are never "read-only" here.
_CREDENTIAL_WORDS = {"token", "tokens", "autologin", "key", "keys", "password", "session"}
# Standard Moodle plugin types (plus core). local_* and anything unknown is refused in read-only mode: a site's
# own plugins can name a write however they like.
_KNOWN_COMPONENTS = {
    "core", "mod", "tool", "block", "gradereport", "report", "message", "enrol", "auth", "qbank", "qtype",
    "assignsubmission", "assignfeedback", "booktool", "quizaccess", "theme", "format", "filter", "editor",
    "availability", "customfield", "aiplacement", "ai", "h5plib", "contenttype", "repository", "gradingform",
    "ltiservice",
}
# Getters known (or, where noted, believed) to change state despite their names.
_STATEFUL_GETTERS = {
    "mod_quiz_get_attempt_data",  # moves the attempt's current page and logs an "attempt viewed" event
    "mod_quiz_process_attempt",  # saves answers / finishes the attempt (also caught by "process")
    "core_message_get_messages",  # markasread=1 marks the returned messages as read
    "mod_lesson_get_page_data",  # believed to record lesson progress/timer for the page; not fully certain
    "mod_scorm_insert_scorm_tracks",  # writes SCORM tracking data (also caught by "insert")
}


def is_read_only_function(wsfunction: str) -> bool:
    """Best-effort guess, from the name alone, that a web-service function only reads.

    This is a name check, not a guarantee: read-only mode can only promise that moodle_call refuses names
    that look like writes. Moodle names functions <component>_<verb>_<thing>, where the component is one or
    two words (core_get_string, core_course_get_contents, mod_assign_get_assignments). The rules:
    the component must be a standard Moodle plugin type (no local_* or unknown types); the verb must be a
    read verb (get/search/list/count, or a check/can/is/has question); no word may name a credential or a
    write (for can_<action> questions the action word itself is allowed); "view" anywhere but at the end
    counts as a write (*_view_* functions log a view and can tick activity completion); and a short list of
    getters known to change state is refused."""
    if not re.fullmatch(r"[a-z][a-z0-9]*(_[a-z0-9]+)+", wsfunction or ""):
        return False
    if wsfunction in _STATEFUL_GETTERS:
        return False
    words = wsfunction.split("_")
    if words[0] not in _KNOWN_COMPONENTS:
        return False
    if words[1] in _READ_VERBS:
        vi = 1
    elif len(words) > 2 and words[2] in _READ_VERBS:
        vi = 2
    else:
        return False
    if set(words) & _CREDENTIAL_WORDS:
        return False
    if "view" in words[:-1]:
        return False
    checked = list(words)
    if words[vi] == "can" and vi + 1 < len(words):
        del checked[vi + 1]  # mod_forum_can_add_discussion asks whether adding is allowed; it doesn't add
    return not (set(checked) & _WRITE_WORDS)


_WINDOWS_HIDDEN_OR_SYSTEM = 0x2 | 0x4  # FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_SYSTEM


def upload_roots() -> list[Path]:
    """Folders submissions may upload from: MOODLE_MCP_UPLOAD_DIRS (os.pathsep-separated), else the user's
    Documents, Desktop and Downloads folders that exist (including OneDrive's Documents/Desktop on Windows)."""
    raw = os.environ.get("MOODLE_MCP_UPLOAD_DIRS", "")
    dirs = [Path(d.strip()).expanduser() for d in raw.split(os.pathsep) if d.strip()]
    if not dirs:
        home = Path.home()
        dirs = [d for d in (home / "Documents", home / "Desktop", home / "Downloads",
                            home / "OneDrive" / "Documents", home / "OneDrive" / "Desktop") if d.is_dir()]
    out: list[Path] = []
    for d in dirs:
        r = d.resolve()
        if r not in out:
            out.append(r)
    return out


def _hidden_or_system(path: Path) -> bool:
    """True for a Windows file or folder marked hidden or system (always False elsewhere)."""
    try:
        return bool(getattr(os.stat(path), "st_file_attributes", 0) & _WINDOWS_HIDDEN_OR_SYSTEM)
    except OSError:
        return False


def check_upload_path(path: str) -> Path:
    """Resolve a file the user wants to submit and refuse anything that looks like it shouldn't leave the machine.

    The file must be a regular file of at most UPLOAD_MAX_BYTES inside an upload root, with no hidden
    (dot-named, or on Windows hidden/system-attributed) folder or file below that root. It must not be in
    ~/AppData or ~/Library (application data, browser profiles, keychains), and must not be this tool's
    config file, the MOODLE_MCP_PASSWORD_FILE, or anything else in the config folder (runtime key, HTTP token,
    tunnel settings, password files)."""
    try:
        p = Path(path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        raise MoodleError(f"File not found: {path}", "badupload") from None
    if not p.is_file():
        raise MoodleError(f"Not a regular file: {path}", "badupload")
    if p == CONFIG_PATH.expanduser().resolve():
        raise MoodleError("Refusing to upload the moodle-mcp config file (it holds your token).", "badupload")
    env_pw = os.environ.get("MOODLE_MCP_PASSWORD_FILE", "").strip()
    pw_files = [default_password_file()] + ([Path(env_pw).expanduser()] if env_pw else [])
    if any(p == f.resolve() for f in pw_files):
        raise MoodleError("Refusing to upload the moodle-mcp password file (it holds your password).", "badupload")
    config_dir = CONFIG_PATH.expanduser().parent.resolve()
    if p == config_dir or config_dir in p.parents:
        raise MoodleError(f"Refusing to upload {path}: the moodle-mcp config folder holds your token, passwords "
                          "and keys.", "badupload")
    home = Path.home().resolve()
    for private in (home / "AppData", home / "Library"):
        if p == private or private in p.parents:
            raise MoodleError(f"Refusing to upload {path}: files under {private} hold application data.", "badupload")
    roots = upload_roots()
    root = next((r for r in roots if p == r or r in p.parents), None)
    if root is None:
        allowed = ", ".join(str(r) for r in roots) or "none found"
        raise MoodleError(f"Refusing to upload {path}: it is outside the allowed folders ({allowed}). "
                          "Set MOODLE_MCP_UPLOAD_DIRS to change them.", "badupload")
    rel = p.relative_to(root).parts
    if any(part.startswith(".") for part in rel):
        raise MoodleError(f"Refusing to upload {path}: hidden files and folders (names starting with '.') "
                          "are off limits.", "badupload")
    cur = root
    for part in rel:
        cur = cur / part
        if _hidden_or_system(cur):
            raise MoodleError(f"Refusing to upload {path}: it is (or is inside) a hidden or system file/folder.",
                              "badupload")
    size = p.stat().st_size
    if size > UPLOAD_MAX_BYTES:
        raise MoodleError(f"{p.name} is {size // 2**20} MB; the upload limit is {UPLOAD_MAX_BYTES // 2**20} MB.",
                          "badupload")
    return p


def _create_unique(d: Path, name: str):
    """Create a new file in `d` without ever replacing one; returns (path, binary file handle)."""
    stem, suffix = Path(name).stem, Path(name).suffix
    d_r = d.resolve()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    for n in range(1000):
        path = d / (name if n == 0 else f"{stem} ({n}){suffix}")
        if path.resolve().parent != d_r:
            raise MoodleError("Refusing to write outside the download folder.", "baddest")
        try:
            fd = os.open(path, flags, 0o644)
        except FileExistsError:
            continue
        return path, os.fdopen(fd, "wb")
    raise MoodleError(f"Too many files named {name} in {d}.", "baddest")


def _read_capped(r: httpx.Response, limit: int) -> bytes:
    buf = bytearray()
    for chunk in r.iter_bytes():
        buf += chunk
        if len(buf) > limit:
            raise MoodleError(f"File is larger than {limit // 2**20} MB.", "toolarge")
    return bytes(buf)


def _raise_if_moodle_error(data: bytes) -> None:
    """pluginfile.php reports errors (bad token, no access) as a JSON body instead of the file."""
    if data[:1] != b"{":
        return
    try:
        err = json.loads(data)
    except ValueError:
        return
    if isinstance(err, dict) and ("error" in err or "exception" in err or "errorcode" in err):
        raise MoodleError(err.get("error") or err.get("message") or "File download failed", err.get("errorcode"))

def _u(s):
    return html.unescape(s) if isinstance(s, str) else s


def _files(lst) -> list[dict]:
    return [{"filename": f.get("filename"), "fileurl": f.get("fileurl"), "size": f.get("filesize")}
            for f in (lst or [])]


def _cmid(url: str | None) -> int | None:
    m = re.search(r"[?&]id=(\d+)", url or "")
    return int(m.group(1)) if m else None


def _excerpt(text: str, q: str, width: int = 160) -> str:
    i = text.lower().find(q)
    if i < 0:
        return text[:width]
    s = max(0, i - width // 2)
    return ("…" if s else "") + text[s:s + width].replace("\n", " ") + "…"


def _remaining(due: int) -> str:
    delta = due - time.time()
    sign = "" if delta >= 0 else "overdue by "
    delta = abs(delta)
    d, h = int(delta // 86400), int(delta % 86400 // 3600)
    return f"{sign}{d}d {h}h" if d else f"{sign}{h}h {int(delta % 3600 // 60)}m"


def extract_text(data: bytes, ctype: str, name: str) -> str:
    low = name.lower()
    if low.endswith(".pdf") or "pdf" in ctype:
        return _guarded_extract(_pdf_text, data, name)
    if low.endswith((".docx", ".pptx", ".xlsx")):
        return _guarded_extract(_office_text, data, name)
    if "html" in ctype or low.endswith((".html", ".htm")):
        return html_to_text(data.decode("utf8", "ignore"))
    if ctype.startswith("text/") or low.endswith((".txt", ".md", ".c", ".h", ".py", ".java", ".csv", ".json", ".s")):
        return data.decode("utf8", "ignore")
    raise MoodleError(f"Can't extract text from {name} ({ctype}); use download instead.")


def _guarded_extract(fn, data: bytes, name: str) -> str:
    """Run a parser over an untrusted file; any parser failure becomes a plain MoodleError."""
    try:
        return fn(data, name)
    except MoodleError:
        raise
    except Exception as e:
        raise MoodleError(f"Couldn't read {name} ({type(e).__name__}); try download instead.", "badfile") from None


def _pdf_text(data: bytes, name: str) -> str:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    chunks, total = [], 0
    for i, pg in enumerate(reader.pages):
        if i >= PDF_MAX_PAGES:
            chunks.append(f"[stopped after {PDF_MAX_PAGES} pages]")
            break
        chunk = f"--- page {i + 1} ---\n{(pg.extract_text() or '').strip()}"
        total += len(chunk)
        chunks.append(chunk)
        if total > TEXT_MAX_CHARS:
            chunks.append(f"[stopped after {TEXT_MAX_CHARS:,} characters]")
            break
    return "\n\n".join(chunks)


def _office_text(data: bytes, name: str) -> str:
    low = name.lower()
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        if low.endswith(".docx"):
            parts = ["word/document.xml"]
        elif low.endswith(".pptx"):
            parts = sorted((n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                           key=lambda n: int(re.search(r"(\d+)", n.rsplit("/", 1)[1]).group(1)))
            if len(parts) > ZIP_MAX_PARTS:
                raise MoodleError(f"{name} has more than {ZIP_MAX_PARTS} slides; download it instead.", "toolarge")
        else:
            parts = ["xl/sharedStrings.xml"]
        chunks, budget = [], ZIP_MAX_BYTES
        for i, part in enumerate(parts):
            # Read at most budget+1 bytes: the sizes in the zip header can lie (zip bombs).
            with z.open(part) as fh:
                raw = fh.read(budget + 1)
            budget -= len(raw)
            if budget < 0:
                raise MoodleError(f"{name} unpacks to more than {ZIP_MAX_BYTES // 2**20} MB; download it instead.",
                                  "toolarge")
            xml = re.sub(r"</w:p>|</a:p>|</si>", "\n", raw.decode("utf8", "ignore"))
            txt = re.sub(r"<[^>]+>", "", xml)
            chunks.append((f"--- slide {i + 1} ---\n" if low.endswith(".pptx") else "") + txt.strip())
        return "\n\n".join(chunks)
