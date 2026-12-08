"""A door station's own camera, live, on the panels while they ring (`camera_url`).

A door station on SIP need not show anything before the call is answered. A
MOBOTIX T24 sends a blank placeholder picture until then (measured 2026-12-08):
the panels ring with an empty window, and the person deciding whether to answer
sees nobody. The station's camera is reachable all the while, as MJPEG over
HTTP or as RTSP. With `camera_url` set on a door, the bridge pulls that stream
with ffmpeg for the length of the call, makes it H.264 the panels take, and
sends it through the same `VideoOut` as the door's SIP video: same multicast
group, port and payload type, one SSRC and timestamp line, SPS/PPS in front of
every keyframe.

**The camera carries the whole call, not just the ringing.** Switching to the
station's SIP video at the answer would put a seam exactly where the panel is
renegotiating its media, and the station's SIP stream is the poorer picture
(CIF at about 6 fps on the T24). So while camera packets are arriving the
door's SIP video is counted and not forwarded; if the camera stops for
`STALE_SECONDS`, the door's own video is forwarded again, so a dead camera URL
costs the picture while ringing and nothing else.

The URL may carry a user and password. They are never logged and never shown
by /status: `describe()` is the only form that leaves this module, and ffmpeg's
own messages are masked before they reach the log.

Standard library only (ffmpeg is an external process, not an import).
"""
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse

STALE_SECONDS = 3.0
SCHEMES = ("http", "https", "rtsp")
FPS = 10

# What the offer promises the panels when a camera carries the picture, and what
# ffmpeg is told to make: Constrained Baseline 3.1, 480 lines, a keyframe every
# second with SPS/PPS in-band (`repeat-headers`), so a panel that joins the
# group late waits a second at most. Cheap enough that a Pi does it live.
FMTP = "profile-level-id=42801f;packetization-mode=1"
ENCODE = ["-vf", "scale=-2:480", "-r", str(FPS),
          "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
          "-profile:v", "baseline", "-level", "3.1", "-pix_fmt", "yuv420p",
          "-g", str(FPS), "-keyint_min", str(FPS),
          "-b:v", "700k", "-maxrate", "700k", "-bufsize", "350k",
          "-x264-params", "repeat-headers=1:sliced-threads=1:sync-lookahead=0:rc-lookahead=0"]


def valid(url):
    """True for a URL ffmpeg can be handed: http(s) or rtsp, with a host, and not an option."""
    try:
        url = str(url or "").strip()
        if any(ord(c) < 0x21 or ord(c) == 0x7F for c in url):      # no spaces, no control characters, no NUL
            return False
        u = urllib.parse.urlsplit(url)
        return u.scheme.lower() in SCHEMES and bool(u.hostname) and u.port != 0
    except ValueError:
        return False


def describe(url):
    """The URL for a log line or /status: scheme, host, port and path. Never the user, password or query."""
    try:
        u = urllib.parse.urlsplit(str(url or "").strip())
        port = f":{u.port}" if u.port else ""
        return f"{u.scheme.lower()}://{u.hostname or '?'}{port}{u.path}"
    except ValueError:
        return "(unreadable url)"


def mask(text, url):
    """`text` with the camera URL, and every secret in it, taken out."""
    text = str(text)
    try:
        u = urllib.parse.urlsplit(str(url or "").strip())
        secrets = [url, u.netloc.rpartition("@")[0], u.password, u.username, u.query]
        secrets += [v for _k, v in urllib.parse.parse_qsl(u.query, keep_blank_values=False)]
        secrets += [piece.partition("=")[2] for piece in u.query.split("&")]
        secrets += [urllib.parse.unquote(s) for s in (u.password, u.username) if s]
    except ValueError:
        secrets = [url]
    for s in sorted({s for s in secrets if s and len(s) > 2}, key=len, reverse=True):
        text = text.replace(s, "***")
    return re.sub(r"(?i)\b(https?|rtsp)://[^\s/@]+@", r"\1://***@", text)


def command(ffmpeg, url, port):
    """The ffmpeg that turns the camera into H.264 RTP on a local port."""
    scheme = urllib.parse.urlsplit(url).scheme.lower()
    source = ["-rtsp_transport", "tcp"] if scheme == "rtsp" else []
    # A doorbell must show a picture now: do not let ffmpeg study the input for seconds first.
    return [ffmpeg, "-hide_banner", "-loglevel", "warning", "-fflags", "nobuffer",
            "-analyzeduration", "300000", "-probesize", "100000",
            *source, "-i", url, "-map", "0:v:0", *ENCODE, "-an", "-payload_type", "96",
            "-f", "rtp", f"rtp://127.0.0.1:{port}?pkt_size=1200"]


class DoorCamera:
    """One call's pull of one door's camera: an ffmpeg and the UDP port it sends to."""

    def __init__(self, url, log=print, ffmpeg=None):
        self.url = str(url or "").strip()
        self.log = log
        self.ffmpeg = ffmpeg or shutil.which("ffmpeg") or "ffmpeg"
        self.sock = None
        self.proc = None
        self.relay = None
        self.started = None
        self.first_packet = None          # seconds from start to the first packet
        self.last_packet = None           # monotonic
        self.packets = 0
        self.error = None

    def start(self, relay, on_packet):
        """Open the port, register it with the relay, start ffmpeg. False if it could not start.

        Called on the SIP thread while a call is being set up, so it never raises:
        a camera that cannot start costs the picture while ringing, not the ring.
        `on_packet` returns False for a packet it did not pass on.
        """
        if not valid(self.url):
            self.error = "camera_url is not an http(s) or rtsp URL"
            self.log(f"camera {describe(self.url)}: {self.error}")
            return False
        try:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.sock.bind(("127.0.0.1", 0))
            port = self.sock.getsockname()[1]
            self.relay = relay
            self.started = time.monotonic()

            def handler(data, addr):
                if on_packet(data, addr) is False:
                    return
                now = time.monotonic()
                if self.first_packet is None:
                    self.first_packet = round(now - self.started, 2)
                    self.log(f"camera {describe(self.url)}: first picture packet after {self.first_packet}s")
                self.last_packet = now
                self.packets += 1

            relay.add(self.sock, handler)
            self.proc = subprocess.Popen(command(self.ffmpeg, self.url, port), stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            _lower_priority(self.proc.pid)
            threading.Thread(target=self._drain, args=(self.proc,), daemon=True).start()
            return True
        except Exception as e:            # no ffmpeg on this box, no port, no thread: whatever it was
            self.error = f"camera did not start ({type(e).__name__})"
            self.log(f"camera {describe(self.url)}: {self.error}")
            self.stop()
            return False

    def _drain(self, proc):
        try:
            for raw in iter(proc.stderr.readline, b""):
                line = mask(raw.decode("utf-8", "replace").rstrip(), self.url)
                if line:
                    self.error = line[:200]
                    self.log(f"[camera {describe(self.url)}] {line[:300]}")
        except (OSError, ValueError):
            pass

    def alive(self, now=None):
        """True while camera packets are arriving: the door's own SIP video is then not forwarded."""
        now = time.monotonic() if now is None else now
        last = self.last_packet           # read once: stop() clears it from another thread
        return last is not None and now - last < STALE_SECONDS

    def stop(self):
        self.last_packet = None           # not live any more, whatever is still on its way
        proc, self.proc = self.proc, None
        if proc:
            threading.Thread(target=_end, args=(proc,), daemon=True).start()
        sock, self.sock = self.sock, None
        if sock:
            if self.relay:
                self.relay.remove(sock)   # unregistered and closed on the relay thread
            else:
                sock.close()

    def public(self, now=None):
        return {"url": describe(self.url), "packets": self.packets, "firstPacketSeconds": self.first_packet,
                "live": self.alive(now), "error": self.error}


def _lower_priority(pid):
    # The transcode shares the box with audio streams that must not crackle. Set from the
    # parent after the start, not in a preexec_fn: a hook between fork and exec can deadlock
    # a process that has other threads.
    try:
        os.setpriority(os.PRIO_PROCESS, pid, 10)
    except (OSError, AttributeError):
        pass


def _end(proc):
    try:
        proc.terminate()
        try:
            proc.wait(3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(3)
    except Exception:
        pass
