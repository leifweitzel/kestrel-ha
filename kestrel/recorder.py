"""Records a stream once a day and plays it back time-shifted.

- Recording: every day from START_TIME for DURATION_MIN minutes into REC_DIR,
  together with a small index (wall clock -> byte offset).
- Playback: GET /today.mp3 returns the latest recording from the beginning and
  keeps following the file while it is still growing. The playback is composed
  of up to three parts:
    part 1: start .. PART1_TO
    part 2: PART1_TO .. PART2_TO, only when the Home Assistant entity
            PART2_SWITCH is "on"; switching it off while it plays ends part 2
    part 3: PART3_FROM .. end of the recording. It follows part 2 whether part 2
            ran to its end, was skipped beforehand or was skipped while it
            played. Everything between PART2_TO and PART3_FROM (the news) is
            never sent. Without PART3_FROM the stream ends after part 2.
- Replay lock: after a stream has been delivered completely, the same player
  gets "410 Gone" instead of the recording from the beginning again. Callers
  that add a unique "?s=<value>" to the URL are locked per value for hours
  (so a player that keeps retrying the same URL is never restarted), while a
  new value starts a fresh playback. Without "s" the old 180 second lock applies.
- Cuts: CUTS ("17:30-17:35,18:00-18:10") are windows that are never sent (news), in
  every part. A weekend profile (WEEKEND_*) replaces start, duration, parts and cuts on
  Saturday and Sunday.
- Old recordings are deleted after KEEP_HOURS hours.
"""
import bisect
import json
import os
import re
import shutil
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

STREAM_URL = os.environ["STREAM_URL"]
START_TIME = os.environ.get("START_TIME", "18:00")
DURATION_MIN = int(os.environ.get("DURATION_MIN", "150"))
KEEP_HOURS = int(os.environ.get("KEEP_HOURS", "36"))
TZ = ZoneInfo(os.environ.get("TZ_NAME", "Europe/Berlin"))
DELAY = int(os.environ.get("DELAY_SECONDS", "0"))
PART1_TO = os.environ.get("PART1_TO", "")
PART2_TO = os.environ.get("PART2_TO", "")
PART3_FROM = os.environ.get("PART3_FROM", "")
if PART3_FROM in ("null", "None"):
    PART3_FROM = ""
PART2_SWITCH = os.environ.get("PART2_SWITCH", "")
CUTS = os.environ.get("CUTS", "")
# Optional weekend profile (Saturday/Sunday). Empty values fall back to the weekday ones.
WE = {
    "start": os.environ.get("WEEKEND_START_TIME", ""),
    "duration": os.environ.get("WEEKEND_DURATION_MIN", ""),
    "part1": os.environ.get("WEEKEND_PART1_TO", ""),
    "part2": os.environ.get("WEEKEND_PART2_TO", ""),
    "part3": os.environ.get("WEEKEND_PART3_FROM", ""),
    "cuts": os.environ.get("WEEKEND_CUTS", ""),
}
for _k, _v in WE.items():
    if _v in ("null", "None"):
        WE[_k] = ""
if CUTS in ("null", "None"):
    CUTS = ""
REC_DIR = os.environ.get("REC_DIR", "/media/kestrel")
PORT = int(os.environ.get("PORT", "8765"))
SUPERVISOR_TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
HA_API = os.environ.get("HA_API", "http://supervisor/core/api")
CHUNK = 16 * 1024
EVENING_PUBLIC_DIR = os.environ.get("MORNING_PUBLIC_DIR", "").replace("null", "")

state = {"recording": None}
state_lock = threading.Lock()

# Players treat a stream that ends as a dropout and reconnect. After a client has
# received everything it is entitled to, it gets "410 Gone" for a while instead
# of the recording from the beginning again.
FINISHED_LOCK_SECONDS = 180          # without ?s=
SESSION_LOCK_SECONDS = 6 * 3600      # with ?s=<unique value>
WAIT_FOR_PART3_SECONDS = 30 * 60
finished = {}


def log(msg):
    print(f"[{datetime.now(TZ):%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def now():
    return datetime.now(TZ)


def at(day, hms):
    parts = [int(x) for x in hms.split(":")]
    hh, mm = parts[0], parts[1]
    ss = parts[2] if len(parts) > 2 else 0
    return datetime(day.year, day.month, day.day, hh, mm, ss, tzinfo=TZ)


def profile(day):
    """Settings that apply to the recording of `day` (weekend profile on Sat/Sun)."""
    p = {"start": START_TIME, "duration": DURATION_MIN, "part1": PART1_TO, "part2": PART2_TO,
         "part3": PART3_FROM, "cuts": CUTS}
    if day.weekday() >= 5 and WE["start"]:
        p["start"] = WE["start"]
        if WE["duration"]:
            p["duration"] = int(WE["duration"])
        # the whole set of parts is replaced, an empty weekend value does not inherit
        p["part1"], p["part2"], p["part3"], p["cuts"] = WE["part1"], WE["part2"], WE["part3"], WE["cuts"]
    return p


def parse_cuts(day, text):
    """'17:30-17:35, 18:00-18:10' -> sorted list of (start_ts, end_ts).
    Wall clock of the recording, NOT shifted by DELAY (the news bulletins sit at the
    nominal full hour, the delay only matters for the part boundaries)."""
    out = []
    for item in re.split(r"[,;]", text or ""):
        m = re.fullmatch(r"\s*(\d{1,2}:\d{2}(?::\d{2})?)\s*-\s*(\d{1,2}:\d{2}(?::\d{2})?)\s*", item)
        if m:
            a = at(day, m.group(1)).timestamp()
            b = at(day, m.group(2)).timestamp()
            if b > a:
                out.append((a, b))
    return sorted(out)


def window_for(day):
    p = profile(day)
    start = at(day, p["start"])
    return start, start + timedelta(minutes=p["duration"])


def file_for(day):
    return os.path.join(REC_DIR, f"{day:%Y-%m-%d}.mp3")


REC_NAME = re.compile(r"^\d{4}-\d{2}-\d{2}\.(mp3|idx)$")  # only the daily recordings, no other files


def cleanup():
    cutoff = time.time() - KEEP_HOURS * 3600
    for name in os.listdir(REC_DIR):
        path = os.path.join(REC_DIR, name)
        if REC_NAME.match(name) and os.path.getmtime(path) < cutoff:
            os.remove(path)
            log(f"deleted {name}")


def record(path, end):
    """Records until `end` and reconnects after dropouts."""
    with open(path, "ab") as out, open(path[:-4] + ".idx", "a") as idx:
        last_idx = 0.0
        while now() < end:
            try:
                req = urllib.request.Request(STREAM_URL, headers={"User-Agent": "kestrel/0.2"})
                with urllib.request.urlopen(req, timeout=20) as resp:
                    log("connected")
                    while now() < end:
                        data = resp.read(CHUNK)
                        if not data:
                            break
                        out.write(data)
                        out.flush()
                        t = time.time()
                        if t - last_idx >= 1.0:
                            idx.write(f"{t:.1f} {out.tell()}\n")
                            idx.flush()
                            last_idx = t
            except Exception as exc:  # noqa: BLE001 - network errors must not end the recording
                log(f"connection error: {exc}")
            if now() < end:
                time.sleep(5)


def publish_evening(path):
    """Copies a finished recording to the public folder as abend.mp3 (same folder
    as the morning audio), so it can be played from outside the home network."""
    if not EVENING_PUBLIC_DIR or not path or not os.path.exists(path):
        return
    try:
        os.makedirs(EVENING_PUBLIC_DIR, exist_ok=True)
        target = os.path.join(EVENING_PUBLIC_DIR, "abend.mp3")
        tmp = target + ".tmp"
        shutil.copyfile(path, tmp)
        os.replace(tmp, target)
        log(f"evening recording published: {os.path.basename(path)} -> abend.mp3")
    except Exception as exc:  # noqa: BLE001 - publishing is optional
        log(f"publishing evening recording failed: {exc}")


def scheduler():
    while True:
        try:
            cleanup()
            today = now().date()
            start, end = window_for(today)
            if now() >= end:
                start, end = window_for(today + timedelta(days=1))
            if now() < start:
                time.sleep(min(30, max(1, (start - now()).total_seconds())))
                continue
            path = file_for(start.date())
            with state_lock:
                state["recording"] = path
            log(f"recording starts (late by {(now() - start).total_seconds():.0f}s)")
            record(path, end)
            log("recording finished")
            publish_evening(path)
        except Exception as exc:  # noqa: BLE001
            log(f"scheduler error: {exc}")
            time.sleep(10)
        finally:
            with state_lock:
                state["recording"] = None
        time.sleep(2)


def latest_file():
    files = sorted(f for f in os.listdir(REC_DIR) if re.match(r"^\d{4}-\d{2}-\d{2}\.mp3$", f))
    return os.path.join(REC_DIR, files[-1]) if files else None


def read_index(path):
    times, offsets = [], []
    try:
        with open(path[:-4] + ".idx") as f:
            for line in f:
                a, _, b = line.partition(" ")
                if b:
                    times.append(float(a))
                    offsets.append(int(b))
    except FileNotFoundError:
        pass
    return times, offsets


def is_active(path):
    with state_lock:
        return state["recording"] == path


def offset_at(path, ts):
    """Byte offset in the recording for wall clock `ts`, or None if not reached yet."""
    times, offsets = read_index(path)
    if not times:
        return None
    if ts <= times[0]:
        return 0
    i = bisect.bisect_left(times, ts)
    if i < len(times):
        return offsets[i]
    return None if is_active(path) else offsets[-1]


def wait_offset(path, ts, timeout):
    """Waits until the recording has reached wall clock `ts` and returns its offset."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        off = offset_at(path, ts)
        if off is not None:
            return off
        time.sleep(1)
    return None


def part2_wanted():
    if not PART2_SWITCH or not SUPERVISOR_TOKEN:
        return False
    try:
        req = urllib.request.Request(
            f"{HA_API}/states/{PART2_SWITCH}",
            headers={"Authorization": f"Bearer {SUPERVISOR_TOKEN}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.load(resp).get("state") == "on"
    except Exception as exc:  # noqa: BLE001
        log(f"switch not readable: {exc}")
        return False


def rec_day(path):
    return datetime.strptime(os.path.basename(path)[:10], "%Y-%m-%d").date()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        log("http " + fmt % args)

    def do_POST(self):
        if self.path == "/morning/build":
            try:
                import morning
                morning.build_now()
                body = b'{"ok": true}'
                code = 200
            except Exception as exc:  # noqa: BLE001
                body = json.dumps({"ok": False, "error": str(exc)}).encode()
                code = 500
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)

    def do_HEAD(self):
        self.serve(head=True)

    def do_GET(self):
        self.serve(head=False)

    def serve(self, head):
        path = urlsplit(self.path).path
        if path == "/status":
            return self.status(head)
        if path == "/today.mp3":
            return self.play(head)
        if path == "/full.mp3":
            return self.play(head, raw=True)
        self.send_error(404)

    def status(self, head):
        info = latest_file()
        body = json.dumps({
            "recording": state["recording"] is not None,
            "file": os.path.basename(info) if info else None,
            "bytes": os.path.getsize(info) if info else 0,
            "part2_wanted": part2_wanted(),
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def copy_range(self, f, target, start, stop_ts=None, keep_going=None):
        """Sends the recording from byte `start` up to wall clock `stop_ts`.

        While the stop position is not recorded yet, the file is followed
        live. stop_ts=None -> until the recording ends. `keep_going` is polled
        every two seconds; once it returns False the transfer ends (used to
        skip the second part while it is playing). Returns the byte position
        reached and whether the stop position was reached.
        """
        f.seek(start)
        pos = start
        stop = None
        idle = 0.0
        last_check = last_stop = 0.0
        while True:
            t = time.time()
            if keep_going and t - last_check >= 2.0:
                last_check = t
                if not keep_going():
                    return pos, False
            if stop is None and stop_ts is not None and t - last_stop >= 1.0:
                last_stop = t
                stop = offset_at(target, stop_ts)
            if stop is not None and pos >= stop:
                return pos, True
            want = CHUNK if stop is None else min(CHUNK, stop - pos)
            data = f.read(want)
            if data:
                self.wfile.write(data)
                pos += len(data)
                idle = 0.0
                continue
            if not is_active(target):
                return pos, stop is not None and pos >= stop
            time.sleep(0.5)
            idle += 0.5
            if idle > 120:
                return pos, False

    def copy_cut(self, f, target, pos, from_ts, stop_ts, cuts, keep_going=None):
        """Like copy_range, but leaves out the cut windows (news) lying between
        `from_ts` (wall clock of byte `pos`, 0 = start of the recording) and `stop_ts`."""
        todo = [c for c in cuts if c[1] > from_ts and (stop_ts is None or c[0] < stop_ts)]
        cur_from = from_ts
        for a, b in todo:
            if a > cur_from:
                pos, done = self.copy_range(f, target, pos, a, keep_going=keep_going)
                if not done:
                    return pos, False
            off = wait_offset(target, b, WAIT_FOR_PART3_SECONDS)
            if off is None:
                return pos, False
            pos = off
            cur_from = max(cur_from, b)
        return self.copy_range(f, target, pos, stop_ts, keep_going=keep_going)

    def play(self, head, raw=False):
        target = latest_file()
        if not target:
            return self.send_error(404, "no recording")
        client = self.client_address[0]
        session = (parse_qs(urlsplit(self.path).query).get("s") or [""])[0]
        key = (client, session)
        lock = SESSION_LOCK_SECONDS if session else FINISHED_LOCK_SECONDS
        if not raw and time.time() - finished.get(key, 0) < lock:
            return self.send_error(410, "already played")
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if head:
            return
        try:
            with open(target, "rb") as f:
                if raw:
                    self.copy_range(f, target, 0)
                    return
                day = rec_day(target)
                prof = profile(day)
                cuts = parse_cuts(day, prof["cuts"])
                p1 = at(day, prof["part1"]).timestamp() + DELAY if prof["part1"] else None
                p2 = at(day, prof["part2"]).timestamp() + DELAY if prof["part2"] else None
                p3 = at(day, prof["part3"]).timestamp() + DELAY if prof["part3"] else None
                if p1 is None:
                    self.copy_cut(f, target, 0, 0, None, cuts)
                    return
                pos, done = self.copy_cut(f, target, 0, 0, p1, cuts)
                if done:
                    proceed = True
                    if p2 is not None and part2_wanted():
                        pos, done2 = self.copy_range(f, target, pos, p2, keep_going=part2_wanted)
                        # ran to its end or was skipped by the switch: carry on;
                        # any other end (stalled recording) just ends the stream
                        proceed = done2 or not part2_wanted()
                    if proceed and p2 is not None and p3 is not None:
                        log("continuing with the program from " + prof["part3"])
                        off = wait_offset(target, p3, WAIT_FOR_PART3_SECONDS)
                        if off is not None:
                            self.copy_cut(f, target, off, p3, None, cuts)
                finished[key] = time.time()
        except (BrokenPipeError, ConnectionResetError):
            pass


def main():
    os.makedirs(REC_DIR, exist_ok=True)
    log(f"start: {START_TIME} for {DURATION_MIN} min, parts to {PART1_TO}/{PART2_TO}, part 3 from {PART3_FROM or '-'}, cuts {CUTS or '-'}, delay {DELAY}s")
    if WE["start"]:
        log(f"weekend: {WE['start']} for {WE['duration'] or DURATION_MIN} min, parts to {WE['part1']}/{WE['part2']}, part 3 from {WE['part3'] or '-'}, cuts {WE['cuts'] or '-'}")
    threading.Thread(target=scheduler, daemon=True).start()
    last = latest_file()
    if last and not is_active(last) and time.time() - os.path.getmtime(last) > 300:
        threading.Thread(target=publish_evening, args=(last,), daemon=True).start()
    import morning  # optional second job, enabled via MORNING_FEED
    threading.Thread(target=morning.run, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
