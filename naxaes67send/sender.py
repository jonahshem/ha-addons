"""The AES67 stream the NAX listens to, carrying silence until it is spoken to.

v0.1.0 emitted a 440 Hz tone forever, which proved the path. This version
keeps the same stream up but feeds it from a queue: silence normally, an
announcement when one arrives.

**The stream must never stop.** From the session that solved this: if the
sender stops, the NAX drops the session from its discovered list and routing a
zone to `Aes67` will not take. So there is no "start the stream when somebody
speaks" - the stream is always running, and what changes is what is in it.

That is also why this uses `appsrc` rather than swapping `filesrc` in and out.
A pipeline that is rebuilt per announcement is a pipeline that is briefly not
there, and being briefly not there is the one thing that breaks the binding.

Audio is 2ch/48k/S24BE at 1 ms packet time, which is what the NAX expects
(Crestron KB 1001151) and what the SAP announcement claims.
"""
import fcntl
import os
import queue
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

import gi
gi.require_version("Gst", "1.0")
gi.require_version("GstNet", "1.0")
from gi.repository import Gst, GstNet, GLib      # noqa: E402

import pacing                                     # noqa: E402
import sap                                        # noqa: E402

Gst.init(None)

# Blank means "work it out". `end0` is the Raspberry Pi's built-in NIC and was
# the default here for as long as this only ran on Pis; an Intel box calls the
# same port `eno1` or `enp1s0` and a VM calls it `ens18`, so a hardcoded default
# is a stream sent out of an interface that does not exist. Houses that already
# have `end0` saved in their options keep it - see `resolve_iface`.
IFACE = os.environ.get("IFACE", "").strip()
MCAST = os.environ.get("MCAST", "239.69.4.4")     # inside 239.8.0.0-239.128.255.255
PORT = int(os.environ.get("PORT", "5004"))
PT = int(os.environ.get("PT", "98"))
CH = 2
RATE = 48000
WIDTH = 3                                          # S24BE: three bytes a sample
SESSION = os.environ.get("SESSION", "HA Announce 1")

# One millisecond of audio, which is the packet time the NAX is told to expect.
FRAME_BYTES = (RATE // 1000) * CH * WIDTH
SILENCE = b"\x00" * FRAME_BYTES

_pending = queue.Queue()

# 0.15.8: the feeder may never outrun real time, whatever the PTP clock does.
# See pacing.py. One guard for the process; `status()` reports it to /health.
_guard = pacing.RateGuard()
_recovery = pacing.Recovery()
QUIET_AFTER_PLAY_S = 15.0          # after an announcement ends: time for the rooms to be restored
_playing = threading.Event()


def local_ip(towards="8.8.8.8"):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((towards, 1))
        return s.getsockname()[0]
    finally:
        s.close()


def iface_for(ip):
    """The name of the interface holding `ip`, or None.

    SIOCGIFADDR rather than parsing `ip addr`: this image has iproute2, but a
    name is worth reading straight from the kernel rather than out of text that
    changes format between releases.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for _, name in socket.if_nameindex():
            try:
                packed = fcntl.ioctl(sock.fileno(), 0x8915,          # SIOCGIFADDR
                                     struct.pack("256s", name[:15].encode()))
            except OSError:
                continue                                # no IPv4 on this one
            if socket.inet_ntoa(packed[20:24]) == ip:
                return name
    finally:
        sock.close()
    return None


def resolve_iface(src):
    """Which interface the stream leaves by.

    `src` was already chosen by the kernel, by routing towards the multicast
    group, so the interface holding it is the right one by construction - on a
    Pi (`end0`), an Intel box (`eno1`) or a VM (`ens18`), with nobody typing a
    name.

    A name that *was* typed wins, because a box with two NICs on the house LAN
    is a real thing and only a person knows which one the amplifier is on. But a
    name that does not exist here is reported and worked around rather than
    used: a house whose NIC was renamed by an OS update should keep playing, and
    failing silently is the one outcome nobody can diagnose.
    """
    present = {name for _, name in socket.if_nameindex()}
    if IFACE and IFACE in present:
        return IFACE
    found = iface_for(src)
    if IFACE:
        print(f"[sender] configured iface={IFACE!r} is not on this box "
              f"({', '.join(sorted(present))}) - using {found or 'the default route'}",
              flush=True)
    return found


def decode_to_pcm(path):
    """Any file GStreamer can read -> raw S24BE/48k/2ch.

    Uses gst-launch rather than a library call because the add-on already
    ships the tools, and a separate process cannot wedge the live pipeline if
    somebody uploads something strange.
    """
    out = tempfile.NamedTemporaryFile(suffix=".raw", delete=False)
    out.close()
    cmd = ["gst-launch-1.0", "-q",
           "filesrc", f"location={path}", "!", "decodebin", "!",
           "audioconvert", "!", "audioresample", "!",
           f"audio/x-raw,format=S24BE,rate={RATE},channels={CH},layout=interleaved", "!",
           "filesink", f"location={out.name}"]
    r = subprocess.run(cmd, capture_output=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or b"").decode("utf-8", "replace")[:400]
                           or "decode failed")
    with open(out.name, "rb") as f:
        pcm = f.read()
    os.unlink(out.name)
    if not pcm:
        raise RuntimeError("decoded to nothing - was that actually audio?")
    return pcm


def play(pcm):
    """Queue raw PCM for the stream. Returns how long it will take, in seconds."""
    _pending.put(pcm)
    return len(pcm) / (RATE * CH * WIDTH)


def is_playing():
    return _playing.is_set()


def _feed(appsrc):
    """Push one millisecond at a time, forever.

    Silence when there is nothing to say. The timing comes from the PTP clock
    and `sync=true` on the sink; this thread only has to keep the queue fed,
    and `block=true` on the appsrc is what stops it running ahead.
    """
    # Real-time round-robin for this one thread, so a video transcode or a
    # clip decode starting on the same Pi cannot hold it off the CPU. Best
    # effort: a kernel that refuses it still gets the bigger queue above.
    try:
        os.sched_setscheduler(0, os.SCHED_RR, os.sched_param(10))
        print("[sender] feeder thread is SCHED_RR 10", flush=True)
    except Exception as e:
        print(f"[sender] feeder thread stays normal priority ({e!r})", flush=True)
    while True:
        try:
            pcm = _pending.get_nowait()
        except queue.Empty:
            pcm = None

        if pcm is None:
            _playing.clear()
            _push(appsrc, SILENCE)
            continue

        _playing.set()
        for i in range(0, len(pcm), FRAME_BYTES):
            chunk = pcm[i:i + FRAME_BYTES]
            if len(chunk) < FRAME_BYTES:
                chunk = chunk + b"\x00" * (FRAME_BYTES - len(chunk))
            _push(appsrc, chunk)
        _playing.clear()


_pts = 0


def _push(appsrc, data):
    """One millisecond, stamped explicitly.

    Not `do-timestamp`, which stamps on arrival and so inherits every hiccup
    of this thread - and not a free-running loop either, which would push as
    fast as Python can and leave the timestamps galloping ahead of real time.
    The cadence is exact by construction here, and `block=true` on the appsrc
    paces the thread against the sink rather than the other way round.

    AES67 receivers are unforgiving about this. A stream whose timestamps
    drift is one the NAX will accept, play, and slowly turn into clicking.
    """
    global _pts
    # The hard wall-clock limit (0.15.8). Normally returns at once - the sink
    # still does the fine pacing - and only sleeps when the pipeline clock has
    # jumped and the sink has stopped holding the feeder back.
    _guard.acquire()
    buf = Gst.Buffer.new_wrapped(data)
    buf.pts = _pts
    buf.duration = Gst.MSECOND
    _pts += Gst.MSECOND
    if appsrc.emit("push-buffer", buf) != Gst.FlowReturn.OK:
        # A pipeline that has stopped accepting audio is a NAX about to drop
        # the session. Loud, because silence here is indistinguishable from
        # working.
        print("[sender] appsrc refused a buffer", flush=True)


def status():
    """For /health: the measured send rate and how often a clock jump was recovered."""
    st = _guard.stats()
    st["clock_jump_recoveries"] = _recovery.count()
    st["held_total_s"] = round(_guard.total_held_s, 3)
    st["runaway"] = _guard.persistently_held()
    return st


def _recover(reason):
    """Restart cleanly so the stream re-syncs to the clock that is there now.

    The process re-executes itself (run.sh already `exec`s it, so this is the
    same thing as the Supervisor restarting it, without depending on the
    Supervisor noticing). The announcement is withdrawn first, as on a stop,
    and the next start waits out the back-off in `pacing.Recovery`.
    """
    n = _recovery.record()
    print(f"[sender] CLOCK JUMP RECOVERY #{n}: {reason} - restarting the stream "
          f"(next start waits for the back-off, rate now {_guard.stats()})", flush=True)
    try:
        sap.stop_all(log=lambda m: print(m, flush=True))
    except Exception as e:
        print(f"[sender] withdrawing the announcement failed ({e!r})", flush=True)
    try:
        os.execv(sys.executable, [sys.executable, "-u"] + sys.argv)
    except Exception as e:
        print(f"[sender] re-exec failed ({e!r}); exiting for the Supervisor", flush=True)
        os._exit(3)


def _watchdog(clock):
    """Notice a runaway feeder or a new grandmaster, and recover (rate-limited)."""
    started = time.monotonic()
    quiet_since = started
    gm = pacing.GmWatch()
    while True:
        time.sleep(2.0)
        try:
            gid = int(clock.get_property("grandmaster-clock-id") or 0)
        except Exception:
            gid = 0
        if time.monotonic() - started < pacing.GRACE_S:
            gm.settle(gid)                 # still settling: whatever is elected now is the baseline
            continue
        changed = gm.update(gid)
        # Never in the middle of an announcement, nor in the seconds after one while the rooms
        # are being put back: the guard already holds the rate, so waiting costs nothing, and a
        # restart here would leave rooms on the announcement input until the next start.
        if _playing.is_set():
            quiet_since = None
            continue
        if quiet_since is None:
            quiet_since = time.monotonic()
        if time.monotonic() - quiet_since < QUIET_AFTER_PLAY_S:
            continue
        if _guard.persistently_held():
            _recover(f"feeder held back {_guard.stats()['held_s_window']}s of the last "
                     f"{pacing.WINDOW_S:.0f}s - the pipeline clock stopped pacing it")
        elif changed:
            _recover(f"PTP grandmaster changed from {gm.base:#018x} to {gid:#018x}")


def build():
    wait = _recovery.delay_at_start()
    if wait > 0:
        print(f"[sender] backing off {wait:.0f}s after a clock-jump recovery before "
              f"starting the stream again", flush=True)
        time.sleep(wait)
    src = local_ip(MCAST)
    iface = resolve_iface(src)
    print(f"[sender] src={src} iface={iface or '(auto)'} mcast={MCAST}:{PORT} "
          f"pt={PT} session={SESSION!r}", flush=True)

    # PTP, in userspace, never disciplining the host clock. The NAX is its own
    # grandmaster on domain 0; a client that tries to take over would drag the
    # five DM-NVX with it, so `sap.py` also pins priority in the SDP.
    print("[sender] PTP supported:", GstNet.ptp_is_supported(), flush=True)
    # An empty list means every interface, which is GStreamer's own default and
    # the only sane answer if the interface could not be identified at all.
    GstNet.ptp_init(GstNet.PTP_CLOCK_ID_NONE, [iface] if iface else [])
    clock = GstNet.PtpClock.new("ptp0", 0)
    print("[sender] waiting for PTP sync (up to 45s)…", flush=True)
    print("[sender] PTP synced:", clock.wait_for_sync(45 * Gst.SECOND), flush=True)

    # 🔴 The SDP must name THIS network's grandmaster. Until 0.14.2 `sap.GM`
    # was a constant copied from 14 Malke's amplifier, so every other house
    # advertised a clock it does not have - the DM-NAX still plays such a
    # stream, but as one it cannot trust to its own clock. Read from the PTP
    # clock we just synced to; the constant stays only as the fallback.
    gm, gm_id = sap.GM, 0
    try:
        gm_id = int(clock.get_property("grandmaster-clock-id") or 0)
        if gm_id:
            gm = sap.eui64(gm_id)
    except Exception as e:
        print(f"[sender] grandmaster id not readable ({e!r}); advertising the default", flush=True)
    print(f"[sender] PTP grandmaster: {gm}" + (" (default - NOT read from the network)" if gm == sap.GM and not gm_id else ""), flush=True)

    # 🔴 And read again before every announcement (0.15.5), not only here: a
    # house that restarts all at once can elect a different grandmaster after
    # we have read it, and a stale ts-refclk made 110 Roosevelt's doorbell
    # play only some of the time for five days. See sap.Announcement.
    def current_gm():
        gid = int(clock.get_property("grandmaster-clock-id") or 0)
        return sap.eui64(gid) if gid else None

    # The stream is 1000 packets a second and the feeder is a Python thread:
    # anything that holds the CPU for longer than the appsrc queue is a gap
    # on the speakers. The add-on is granted SYS_NICE for exactly this.
    try:
        os.setpriority(os.PRIO_PROCESS, 0, -10)
        print("[sender] process priority raised (nice -10)", flush=True)
    except Exception as e:
        print(f"[sender] could not raise priority ({e!r})", flush=True)

    sap.start(src_ip=src, mcast=MCAST, port=PORT, session_name=SESSION,
              iface_ip=src, gm=current_gm if gm_id else gm, log=lambda m: print(m, flush=True))

    # `block=true` with a small `max-bytes` is what paces the feeder: it
    # blocks in push-buffer once about 250 ms is queued (30 ms until 0.14.2 -
    # too little slack on a Pi that also transcodes doorbell video), so the thread runs at
    # multicast-iface / bind-address: without them the multicast egress follows
    # whatever the host's default route happens to be, which on a box that also
    # runs VPN and bridge add-ons is not guaranteed to stay the house LAN. The
    # stream has exactly one correct interface; say so when it is known.
    # the speed the sink drains rather than the speed Python can loop.
    desc = (f"appsrc name=feed is-live=true format=time do-timestamp=false "
            f"block=true max-bytes={FRAME_BYTES * 250} "
            f"caps=audio/x-raw,format=S24BE,rate={RATE},channels={CH},layout=interleaved "
            f"! audioconvert ! audioresample "
            f"! rtpL24pay pt={PT} min-ptime=1000000 max-ptime=1000000 mtu=1452 "
            f"! udpsink host={MCAST} port={PORT} "
            + (f"multicast-iface={iface} " if iface else "")
            + f"bind-address={src} ttl-mc=16 sync=true async=false")
    print("[sender] pipeline:", desc, flush=True)
    pipe = Gst.parse_launch(desc)
    pipe.use_clock(clock)
    appsrc = pipe.get_by_name("feed")
    pipe.set_state(Gst.State.PLAYING)
    threading.Thread(target=_feed, args=(appsrc,), daemon=True).start()
    threading.Thread(target=_watchdog, args=(clock,), daemon=True, name="rate-watchdog").start()
    print("[sender] PLAYING (silence)", flush=True)
    return pipe


def run_forever(pipe):
    loop = GLib.MainLoop()
    bus = pipe.get_bus()
    bus.add_signal_watch()

    def on_msg(_b, m):
        if m.type == Gst.MessageType.ERROR:
            print("[sender] ERROR:", m.parse_error(), flush=True)
            loop.quit()
        elif m.type == Gst.MessageType.EOS:
            print("[sender] EOS", flush=True)
            loop.quit()

    bus.connect("message", on_msg)

    # 🔴 0.15.5: withdraw the SAP announcement when the Supervisor stops us
    # (stop, restart, update - all SIGTERM). An amplifier that is told the
    # session is gone drops it; one that is not keeps the old description, and
    # at 110 Roosevelt three DM-NAX-4ZSA-50s kept a stale one for hours. The
    # loop is GLib's, so the signal has to be caught there, not with `signal`.
    import signal

    def on_term(*_):
        print("[sender] stopping: withdrawing the announcement", flush=True)
        try:
            sap.stop_all(log=lambda m: print(m, flush=True))
        finally:
            loop.quit()
        return False

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            GLib.unix_signal_add(GLib.PRIORITY_HIGH, sig, on_term)
        except Exception as e:
            print(f"[sender] cannot catch signal {sig} ({e!r}); a stop will not withdraw the announcement",
                  flush=True)
    loop.run()
