"""Open a door that is not a UniFi Access door: one message to the door station.

A door's `open_url` says how:

    tcp://192.168.1.20:42555/OpenDoor
        connect, send the text after the slash, close. This is a MOBOTIX door
        station's "IP Receive" port: an event profile there matches the text
        and its action group fires the door relay. No login on the wire, so
        the station's own profile is what limits it.
    http://user:pass@192.168.1.20/control/rcontrol?action=sigout&profile=~Door
        one GET, with basic auth when the URL carries a user. https works too,
        without certificate checks: a door station's certificate is its own.

Standard library only. Nothing here raises: the caller gets (ok, detail), and
the detail never carries the URL's password.
"""
import base64
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request

SCHEMES = ("tcp", "http", "https")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """One GET means one GET: a redirect is a failure, and the login is never
    carried on to wherever it points."""

    def redirect_request(self, *a, **k):
        return None


def describe(url):
    """The URL as it may be shown and logged: no user, no password, no query."""
    try:
        u = urllib.parse.urlsplit(str(url or "").strip())
        if u.scheme not in SCHEMES or not u.hostname:
            return ""
        port = f":{u.port}" if u.port else ""
        path = u.path if u.scheme == "tcp" else (u.path or "/")
        return f"{u.scheme}://{u.hostname}{port}{path}"
    except ValueError:
        return ""


def valid(url):
    return bool(describe(url))


def open_door(url, timeout=5.0):
    """Send the door its open message. Returns (ok, detail)."""
    shown = describe(url)
    if not shown:
        return False, "open_url must be tcp://host:port/MESSAGE or http(s)://host/path"
    u = urllib.parse.urlsplit(str(url).strip())
    try:
        if u.scheme == "tcp":
            message = urllib.parse.unquote(u.path[1:])
            if not u.port or not message:
                return False, "a tcp open_url needs a port and a message: tcp://host:port/MESSAGE"
            with socket.create_connection((u.hostname, u.port), timeout=timeout) as s:
                s.sendall(message.encode("utf-8"))
                try:
                    s.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
            return True, f"sent {message!r} to {u.hostname}:{u.port}"
        host = u.hostname if ":" not in u.hostname else f"[{u.hostname}]"
        netloc = host + (f":{u.port}" if u.port else "")
        target = urllib.parse.urlunsplit((u.scheme, netloc, u.path or "/", u.query, ""))
        req = urllib.request.Request(target, method="GET")
        if u.username:
            raw = f"{urllib.parse.unquote(u.username)}:{urllib.parse.unquote(u.password or '')}"
            req.add_header("Authorization", "Basic " + base64.b64encode(raw.encode("utf-8")).decode("ascii"))
        ctx = None
        if u.scheme == "https":
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        handlers = [_NoRedirect()] + ([urllib.request.HTTPSHandler(context=ctx)] if ctx else [])
        with urllib.request.build_opener(*handlers).open(req, timeout=timeout) as r:
            return 200 <= r.status < 300, f"HTTP {r.status} from {shown}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code} from {shown}"
    except Exception as e:      # http.client's own errors are not OSError: a non-HTTP answer must not raise
        return False, f"{type(e).__name__} reaching {shown}"


DTMF = "0123456789*#ABCD"


def dtmf_digits(content_type, body):
    """The one digit in a SIP INFO body: `Signal=5` (application/dtmf-relay) or a
    bare digit (application/dtmf). Anything else - another content type, two
    characters, a letter that is not a DTMF key - is no digit at all."""
    kind = str(content_type or "").split(";")[0].strip().lower()
    text = (body or b"").decode("utf-8", "replace")
    if kind == "application/dtmf-relay":
        value = ""
        for line in text.splitlines():
            key, _, v = line.partition("=")
            if key.strip().lower() == "signal":
                value = v.strip()
                break
    elif kind == "application/dtmf":
        value = text.strip()
    else:
        return ""
    value = value.upper()
    return value if len(value) == 1 and value in DTMF else ""
