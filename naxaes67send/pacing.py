"""Wall-clock rate guard for the feeder, and the recovery bookkeeping.

Pure Python on purpose (no GStreamer), with an injectable clock, so the
decisions can be unit-tested.

Why this exists: the feeder pushes 1 ms buffers with explicit PTS and is
normally paced only by the sink draining the appsrc queue (`block=true`,
`sync=true`, PTP pipeline clock). When the PTP grandmaster restarts the clock
jumps, the sink sees every buffer as late and stops waiting, and the feeder
free-ran at ~80,000 packets/s (~230 Mbps of multicast) until somebody noticed.
The guard makes that impossible: whatever the pipeline clock does, the feeder
never pushes faster than real time (`time.monotonic()`), apart from the
250 ms the appsrc queue is allowed to hold anyway.
"""
import json
import os
import tempfile
import threading
import time
from collections import deque

FRAME_S = 0.001                  # one buffer is 1 ms of audio
SLACK_S = 0.250                  # the appsrc queue's own headroom (250 buffers)
TOLERANCE_S = 0.050              # buffers in flight beyond the queue (sink, payloader)
# The guard runs 2 % faster than nominal. The sink paces against the PTP clock,
# which never matches this machine's monotonic clock exactly: a guard at exactly
# 1,000/s under a PTP clock that is a few ppm fast would shave the appsrc queue
# a little every second until it ran dry (a click every hour or so). At 1,020/s
# the guard is inert while the sink paces, and a runaway is still held to
# 1,020 packets/s instead of 80,000.
HEADROOM = 1.02

# A held-back feeder that has had to sleep this long within WINDOW_S is not
# jitter, it is a clock the sink no longer paces against.
WINDOW_S = 5.0
HELD_LIMIT_S = 3.0
GRACE_S = 30.0                   # after start: PTP is still settling, do not judge
GM_CONFIRM_POLLS = 2             # a new grandmaster id must be seen this many times in a row


class RateGuard:
    """Allows at most one buffer per FRAME_S of real time, plus a bounded lead."""

    def __init__(self, clock=time.monotonic, frame_s=FRAME_S / HEADROOM,
                 lead_s=SLACK_S + TOLERANCE_S):
        self.clock = clock
        self.frame_s = frame_s
        self.lead_s = lead_s
        self._due = None              # when the next buffer is "due" in real time
        self._lock = threading.Lock()
        self._sent = deque()          # (whole second, count) over the last WINDOW_S
        self._held = deque()          # (whole second, seconds slept)
        self.total_held_s = 0.0

    def delay(self):
        """Seconds to wait before the next push (0.0 = go now). Does not sleep."""
        now = self.clock()
        if self._due is None or self._due < now:
            self._due = now           # behind real time: no credit beyond the lead
        ahead = self._due - now
        return max(0.0, ahead - self.lead_s)

    def acquire(self, sleep=time.sleep):
        """Block until a push is allowed, then account for it. Returns seconds held."""
        waited = 0.0
        while True:
            d = self.delay()
            if d <= 0:
                break
            sleep(d)
            waited += d
            if waited > 60:           # a frozen test clock must not loop forever
                break
        now = self.clock()
        with self._lock:
            self._due = (self._due if self._due is not None else now) + self.frame_s
            self._add(self._sent, now, 1)
            if waited:
                self._add(self._held, now, waited)
                self.total_held_s += waited
        return waited

    def _add(self, dq, now, amount):
        sec = int(now)
        if dq and dq[-1][0] == sec:
            dq[-1] = (sec, dq[-1][1] + amount)
        else:
            dq.append((sec, amount))
        self._trim(dq, now)

    @staticmethod
    def _trim(dq, now):
        while dq and dq[0][0] < int(now) - WINDOW_S:
            dq.popleft()

    @staticmethod
    def _window_sum(dq, now):
        """The last WINDOW_S WHOLE seconds. The second still being filled is left out: counting
        it made six buckets divided by five, and a healthy 1,000/s read as up to 1,200."""
        cur = int(now)
        return sum(v for sec, v in dq if cur - WINDOW_S <= sec < cur)

    def stats(self):
        """Measured send rate and how much of the last WINDOW_S was spent held back."""
        now = self.clock()
        with self._lock:
            self._trim(self._sent, now)
            self._trim(self._held, now)
            sent = self._window_sum(self._sent, now)
            held = self._window_sum(self._held, now)
        return {"rate_pps": round(sent / WINDOW_S, 1),
                "held_s_window": round(held, 3),
                "window_s": WINDOW_S}

    def persistently_held(self):
        return self.stats()["held_s_window"] >= HELD_LIMIT_S


class GmWatch:
    """Debounced grandmaster change detector. Feed it each polled clock id."""

    def __init__(self, confirm=GM_CONFIRM_POLLS):
        self.base = 0
        self.confirm = confirm
        self._cand = 0
        self._n = 0

    def update(self, gid):
        """True once, when a different non-zero id has been seen `confirm` times running."""
        gid = int(gid or 0)
        if not gid:
            self._cand, self._n = 0, 0     # an unreadable poll breaks the run: "twice running" means running
            return False
        if not self.base:
            self.base = gid
            return False
        if gid == self.base:
            self._cand, self._n = 0, 0
            return False
        if gid == self._cand:
            self._n += 1
        else:
            self._cand, self._n = gid, 1
        return self._n >= self.confirm

    def settle(self, gid):
        """While the clock is still settling after start: the id seen now IS the baseline."""
        gid = int(gid or 0)
        if gid:
            self.base = gid
        self._cand, self._n = 0, 0


class Recovery:
    """Counts recoveries across restarts and backs off between them.

    State lives in a small file so it survives the process exiting (the
    Supervisor restarts the add-on; that is the recovery). The delay doubles
    for each recovery in a short span, up to a cap, so a clock that keeps
    jumping cannot turn into a restart loop.
    """
    BASE_S, CAP_S, FORGET_S = 15.0, 300.0, 1800.0

    def __init__(self, path=None, clock=time.time):
        self.path = path or os.path.join(
            "/data" if os.path.isdir("/data") else tempfile.gettempdir(),
            "nax_rate_guard.json")
        self.clock = clock

    def _read(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
            return int(d.get("count", 0)), float(d.get("last", 0)), int(d.get("streak", 0))
        except Exception:
            return 0, 0.0, 0

    def count(self):
        return self._read()[0]

    def _age(self, last):
        """Seconds since the last recovery. A wall clock set backwards reads as "just now", never
        as a negative age (which once would have added an hour to the back-off)."""
        return max(0.0, self.clock() - last)

    def streak_now(self):
        _, last, streak = self._read()
        return streak if self._age(last) < self.FORGET_S else 0

    def record(self):
        count, _, _ = self._read()
        streak = self.streak_now() + 1
        try:
            tmp = self.path + ".tmp"       # whole file or the old one: a half-written state reads as "no recoveries"
            with open(tmp, "w") as f:
                json.dump({"count": count + 1, "last": self.clock(), "streak": streak}, f)
            os.replace(tmp, self.path)
        except Exception as e:
            print(f"[sender] could not save the recovery state to {self.path} ({e!r}); "
                  f"the back-off will not grow", flush=True)
        return count + 1

    def delay_at_start(self):
        """How long to wait before building the stream after a recovery exit."""
        _, last, _ = self._read()
        streak = self.streak_now()
        if not streak:
            return 0.0
        wait = min(self.CAP_S, self.BASE_S * (2 ** min(streak - 1, 16)))
        return min(self.CAP_S, max(0.0, wait - self._age(last)))
