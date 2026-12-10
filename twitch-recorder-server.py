#!/usr/bin/env python3
"""Twitch Auto-Recorder local helper — streamlink on 127.0.0.1:8765 only."""

import http.server
import json
import re  # v6.57 (ad-break log lines); also re-imported below for v6.55
import sys
import os
import shutil
import subprocess
import tempfile
import threading
import socket  # v6.38: computer name for no-clobber Drive copies
import posixpath  # v6.65: macOS plist / Full Disk Access paths are POSIX data on every OS
import ntpath  # v6.38: Windows Drive for Desktop detection (unit-testable on any OS)
import time
import datetime  # v6.41: local timestamps in the Drive status file
import errno  # v6.68: EDEADLK from Google Drive on macOS
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

HOST = "127.0.0.1"
PORT = int(os.environ.get("TWITCH_RECORDER_PORT") or 8765)  # v6.35: env override for tests
HELPER_VERSION = "6.81"
REC_DIR = Path(
    os.environ.get("TWITCH_RECORDER_REC_DIR") or (Path.home() / "TwitchRecordings")
).expanduser()  # v6.35: env override for tests
HTML_NAME = "twitch-auto-recorder.html"
HERE = Path(__file__).resolve().parent

# GitHub auto-update (public repo). Install dir = directory of this running script
# (Application Support when installed via LaunchAgent / Desktop launcher).
UPDATE_REPO = "ewanders1-web/twitch-auto-recorder"
UPDATE_BRANCH = "main"
UPDATE_RAW_BASE = (
    f"https://raw.githubusercontent.com/{UPDATE_REPO}/{UPDATE_BRANCH}/"
)
UPDATE_FILES = (
    "twitch-auto-recorder.html",
    "twitch-recorder-server.py",
    "README-recorder.txt",
    "VERSION",
)
INSTALL_DIR = HERE

# Quick-fail window and backoff between early streamlink retries (went-live race).
QUICK_FAIL_SECS = 20
RETRY_BACKOFFS = (5, 15, 30)
# Mid-stream death: short backoff, then keep retrying with last value while wanted.
MID_RESUME_BACKOFFS = (3, 8, 15)
# After establish: no output growth for this long → kill + mid-resume (hung streamlink).
STALL_SECS = 90
# v6.57: Twitch ad breaks. streamlink 7+ always cuts Twitch ads out of the recording, so the
# file simply stops growing for the whole break (mid-rolls are often 90-180 s, pre-rolls on a
# fresh connection 15-90 s). That used to look like a hung streamlink: the 90 s stall check
# killed it mid-ad (new segment, a few seconds of the set lost at the cut) and the 20 s
# establish check killed every fresh start that sat in a pre-roll — and the retry got a new
# pre-roll. streamlink logs the pause ("Filtering out segments and pausing stream output",
# "Waiting for pre-roll ads to finish", "Detected advertisement break of N seconds"), so while
# that says an ad is running we wait for it (up to the ad length + slack, capped here) instead.
# 0 disables (old behavior). Env: TWITCH_RECORDER_AD_PAUSE_MAX_SECS.
try:
    AD_PAUSE_MAX_SECS = max(0, int(os.environ.get("TWITCH_RECORDER_AD_PAUSE_MAX_SECS", "480")))
except ValueError:
    AD_PAUSE_MAX_SECS = 480
AD_STATS = {"breaks": 0, "prerolls": 0, "stallsAvoided": 0, "lastAt": 0.0, "lastUser": "", "lastSecs": None}
# Mid-resume: consecutive establish failures before giving up (stream likely offline /
# page closed so Twitch poll cannot /api/stop). Auto-Rec can POST /api/record again if still live.
MAX_MID_QUICK_FAILS = 5
# v6.42: streamer ends and immediately restarts (new broadcast) → streamlink exits with
# "no playable streams" for a minute or more while Twitch spins the new one up. Instead of
# giving up after ~1 min, keep retrying with backoff for this long after a recording ends
# or a start quick-fails, while that streamer has Auto-Rec armed (or no page has reported in).
# 0 disables (old behavior). Env: TWITCH_RECORDER_RESTART_GRACE_SECS.
try:
    RESTART_GRACE_SECS = max(0.0, float(os.environ.get("TWITCH_RECORDER_RESTART_GRACE_SECS") or 480))
except ValueError:
    RESTART_GRACE_SECS = 480.0
RESTART_GRACE_BACKOFFS = (15, 20, 30)  # once normal retries are used up; caps at 30s
# v6.46: same window as status-file recorderPageOpen — after this, the page is gone
# and restart_grace_applies treats the helper as running alone.
PAGE_HEARTBEAT_STALE_SECS = float(os.environ.get("TWITCH_RECORDER_PAGE_STALE_SECS") or 120)
# v6.64: an OPEN recorder page that can't check Twitch (Connect failed after a reboot/wake before
# Wi-Fi was up, poll errors for minutes, no Client ID/Secret on this browser) used to switch the
# helper's own watching off just by heartbeating — nobody noticed a go-live. The page now reports
# ?tw=ok|wait|off|err|nocreds|user-off and the helper keeps watching armed streamers itself while
# the page says it can't see Twitch. TWITCH_RECORDER_SOLO_COVER_PAGE=0 restores the old behaviour.
SOLO_COVER_PAGE = str(os.environ.get("TWITCH_RECORDER_SOLO_COVER_PAGE") or "1").strip().lower() not in ("0", "false", "off", "no")
PAGE_TWITCH_STATES = ("ok", "wait", "off", "err", "nocreds", "user-off")
PAGE_TWITCH_COVER = ("off", "err", "nocreds")  # page can't see go-lives → helper watches
# v6.49: when the recorder page is closed/stale, the helper itself polls whether
# persisted Auto-Rec armed streamers are live and starts recording (same path as /api/record).
# Env: TWITCH_RECORDER_SOLO_WATCH_SECS (default 60; 0 disables). Startup delay gives the page
# a chance to reconnect after a reboot before the helper starts watching alone.
try:
    SOLO_WATCH_SECS = max(0.0, float(os.environ.get("TWITCH_RECORDER_SOLO_WATCH_SECS") or 60))
except ValueError:
    SOLO_WATCH_SECS = 60.0
try:
    SOLO_WATCH_STARTUP_DELAY_SECS = max(0.0, float(os.environ.get("TWITCH_RECORDER_SOLO_WATCH_STARTUP_SECS") or 75))
except ValueError:
    SOLO_WATCH_STARTUP_DELAY_SECS = 75.0
# Public Twitch web Client-ID (same family streamlink uses) — no user credentials needed.
TWITCH_GQL_URL = "https://gql.twitch.tv/gql"
TWITCH_GQL_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
# v6.48: the recorder page ends the restart grace early (POST /api/grace/release) once Twitch
# Helix has said the streamer is offline for this long while the helper is waiting. Real restarts
# usually come back within a minute or two; a normal stream end then reaches voice removal /
# Drive ~2.5 min after the end instead of 8. The page enforces the timing (Helix is only visible
# there); the helper just publishes this value in /api/health.graceOfflineSecs. With the page
# closed/stale there is no Helix signal and the full RESTART_GRACE_SECS still applies.
# Env: TWITCH_RECORDER_GRACE_OFFLINE_SECS (default 150; 0 = page never releases early).
try:
    GRACE_OFFLINE_SECS = max(0.0, float(os.environ.get("TWITCH_RECORDER_GRACE_OFFLINE_SECS") or 150))
except ValueError:
    GRACE_OFFLINE_SECS = 150.0
# Soft give-up sooner when streamlink stderr clearly says offline / no streams.
OFFLINE_STDERR_HINTS = (
    "no playable streams",
    "no streams found",
    "unable to find",
    "is offline",
    "offline",
    "404 client error",
    "failed to open playlist",
)
FILES_CAP = 50
DOWNLOAD_TYPES = {
    ".mp4": "video/mp4",
    ".mkv": "video/x-matroska",
    ".mov": "video/quicktime",
    ".ts": "video/mp2t",
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".webm": "video/webm",
    ".flac": "audio/flac",
}
# Music-only upload caps
MUSIC_UPLOAD_MAX_BYTES = 4 * 1024 * 1024 * 1024  # 4 GiB
MUSIC_UPLOAD_EXTS = {
    ".mp4", ".mkv", ".mov", ".ts", ".mp3", ".m4a", ".wav", ".webm", ".ogg", ".flac", ".m4v", ".aac",
}
# Refuse new /api/record when free space on recordings volume is below this.
DISK_BLOCK_BYTES = 512 * 1024 * 1024  # 512 MiB
# Warn via /api/health (HTML one-shot notify) when free space drops below this.
DISK_WARN_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
# Write-rate window for /api/status bps (bytes/sec).
BPS_WINDOW_SECS = 1.75
# Optional ffmpeg peak sample cadence (non-blocking background threads).
PEAK_SAMPLE_SECS = 1.8
# Tiny leftover after a failed establish (went-live race) — safe to delete.
SCRUB_MAX_BYTES = 8192

LOCK = threading.Lock()
# username -> {proc, file, startedAt, quality, pid, starting, retrying, want, attempt, gen, supervised, resumes,
#              bps, peak, level, size_samples, peak_at, peak_busy}
ACTIVE = {}
# username -> last error string (survives mid-stream death until next ok start)
LAST_ERROR = {}
# username -> generation; bumped on stop so a dying supervisor cannot reclaim
GEN = {}

# Music-only (demucs) async jobs: jobId -> {status, progress, progressPct, error, name, outputName, outputUrl, vocalsName, vocalsUrl, startedAt, finishedAt, redo}
MUSIC_JOBS = {}
MUSIC_JOBS_LOCK = threading.Lock()
# Keep done/error snapshots so a refreshed page can still see result once.
MUSIC_JOB_KEEP_FINISHED_SECS = 15 * 60
# v6.28: demucs is CPU/RAM heavy — run one at a time; extras stay queued (Auto Music mid-stream safe).
DEMUCS_MAX_CONCURRENT = 1
DEMUCS_SLOTS = threading.Semaphore(DEMUCS_MAX_CONCURRENT)
# v6.29: last orphan music-only-* / seamless-*.txt cleanup summary (for /api/health flash)
ORPHAN_TEMPS_LAST = {
    "dirs": 0,
    "files": 0,
    "bytes": 0,
    "at": None,
    "reason": None,
}
_ORPHAN_DISKWARN_DONE = False

# v6.32: schedule at most one idle auto-restart per process after apply_update
_auto_restart_scheduled = False

# Seamless join (ffmpeg concat) async jobs — same shape as music for UI reuse.
SEAMLESS_JOBS = {}
SEAMLESS_JOBS_LOCK = threading.Lock()
SEAMLESS_JOB_KEEP_FINISHED_SECS = 15 * 60
# username -> {segments: [basenames], at: epoch} after stop / give-up / supervisor exit
RECENT_SESSIONS = {}
RECENT_SESSIONS_KEEP_SECS = 6 * 60 * 60


def which_streamlink_system():
    return shutil.which("streamlink") or shutil.which("streamlink.exe")


def which_streamlink():
    """v6.59: the helper's own verified streamlink (newer Python) wins over the system copy."""
    try:
        priv = sl_private_bin()
    except Exception:
        priv = None
    return priv or which_streamlink_system()


def which_ffmpeg():
    """v6.66: a system ffmpeg first, else the helper's own verified portable copy (if it set one up)."""
    ff = which_ffmpeg_system()
    if ff:
        return ff
    try:
        return ff_private_bin()
    except Exception:
        return None


def which_demucs():
    """Return demucs CLI path, or 'python -m demucs' if importable, else None."""
    path = shutil.which("demucs") or shutil.which("demucs.exe")
    if path:
        return path
    try:
        import demucs  # noqa: F401
        return "python -m demucs"
    except ImportError:
        return None


def demucs_available():
    return bool(which_demucs())


def seamless_available():
    return bool(which_ffmpeg())


def is_seamless_export_name(name):
    """True if basename looks like a seamless join sibling (not a native segment)."""
    stem = Path(name or "").stem
    import re as _re
    return bool(_re.search(r"-seamless(?:-\d+)?$", stem))


def basename_of(path):
    if not path:
        return ""
    return Path(path).name


def remember_session_segments(username, segments, reason="stream-end"):
    """Stash finished segment basenames after stop/give-up for POST /api/seamless {username}.

    Safe to call while holding LOCK (does not re-enter LOCK).
    """
    segs = [s for s in (segments or []) if s and isinstance(s, str)]
    try:  # v6.53: session ended normally in this process — nothing to recover after a restart
        live_session_forget(username, segs)
    except Exception as e:
        log(f"live-session forget failed for {username}: {e}")
    if not segs:
        return
    RECENT_SESSIONS[username] = {"segments": list(segs), "at": time.time()}
    # v6.36: recording finalized → remove voice → split → send to Drive (if enabled)
    try:
        _on_session_finalized(username, segs, reason=reason)
    except Exception as e:
        log(f"pipeline trigger failed for {username}: {e}")


def prune_recent_sessions():
    now = time.time()
    dead = [
        u
        for u, info in list(RECENT_SESSIONS.items())
        if (now - float(info.get("at") or 0)) > RECENT_SESSIONS_KEEP_SECS
    ]
    for u in dead:
        RECENT_SESSIONS.pop(u, None)


def collect_session_segments_from_rec(rec):
    """Finished segments for a session slot (exclude tiny leftovers / empty)."""
    segs = []
    seen = set()
    for name in list(rec.get("sessionSegments") or []):
        if not name or name in seen:
            continue
        p = REC_DIR / name
        try:
            if p.is_file() and p.stat().st_size > SCRUB_MAX_BYTES:
                segs.append(name)
                seen.add(name)
        except OSError:
            continue
    cur = rec.get("file") or ""
    if cur:
        name = basename_of(cur)
        if name and name not in seen:
            try:
                if Path(cur).is_file() and file_size(cur) > SCRUB_MAX_BYTES:
                    segs.append(name)
                    seen.add(name)
            except OSError:
                pass
    return segs


def append_finished_segment_locked(rec, path):
    """Record a finished mid-resume segment basename on the ACTIVE slot. Caller holds LOCK."""
    if not rec or not path:
        return
    name = basename_of(path)
    if not name or is_music_export_name(name) or is_seamless_export_name(name):
        return
    try:
        if file_size(path) <= SCRUB_MAX_BYTES:
            return
    except OSError:
        return
    segs = rec.setdefault("sessionSegments", [])
    if name not in segs:
        segs.append(name)


# v6.51: a log line must never break the work it describes. On Windows, when the helper's output
# goes to a file or pipe (Start-Process / Task Scheduler / a launcher capturing it, or the auto-update
# self-test), Python writes it in the old Windows code page (cp1252) and raises on characters that
# page doesn't have (e.g. "→"). The success lines for Drive sends contain "→", so every part set and
# original that reached Drive was then marked "error" ('charmap' codec can't encode …), local parts were
# never cleared and the one-copy note said "error". A closed console / dead pipe raises OSError the same
# way. log() now falls back to an escaped copy of the line, or drops it, and never raises.
LOG_WRITE_ERRORS = [0]  # v6.51: lines that could not be written as-is (shown in /api/health.logWriteErrors)


def _harden_stdio():
    """v6.51: unknown characters become \\uXXXX instead of raising (stdout and stderr). Never raises."""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        try:
            if stream is not None and hasattr(stream, "reconfigure"):
                stream.reconfigure(errors="backslashreplace")
        except Exception:
            pass


def log(msg):
    line = f"[recorder] {msg}"
    try:
        print(line, flush=True)
        return
    except UnicodeEncodeError:
        pass
    except Exception:  # stdout closed / broken pipe / no console — never stop the caller
        LOG_WRITE_ERRORS[0] += 1
        return
    LOG_WRITE_ERRORS[0] += 1
    try:
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        print(line.encode(enc, "backslashreplace").decode(enc, "replace"), flush=True)
    except Exception:
        pass


def safe_username(raw):
    name = (raw or "").strip().lower()
    if not name or len(name) > 40:
        return None
    if not all(c.isalnum() or c == "_" for c in name):
        return None
    return name


def stamp_iso():
    # Include weekday so exports are easy to skim (Tue, Fri, Sun, …) in local time.
    return time.strftime("%a-%Y-%m-%dT%H-%M-%S")


def unique_recording_path(username, ext):
    """Pick username-Weekday-stamp.ext that does not already exist (avoid --force clobber)."""
    REC_DIR.mkdir(parents=True, exist_ok=True)
    stamp = stamp_iso()
    candidate = REC_DIR / f"{username}-{stamp}.{ext}"
    if not candidate.exists():
        return candidate
    n = 2
    while n < 1000:
        candidate = REC_DIR / f"{username}-{stamp}-{n}.{ext}"
        if not candidate.exists():
            return candidate
        n += 1
    # Extremely unlikely: fall back to millisecond suffix
    return REC_DIR / f"{username}-{stamp}-{int(time.time() * 1000) % 100000}.{ext}"


def scrub_failed_output(path):
    """Delete tiny leftover files from failed streamlink establish attempts."""
    if not path:
        return
    try:
        pth = Path(path)
        if not pth.is_file():
            return
        sz = pth.stat().st_size
        if sz > SCRUB_MAX_BYTES:
            return
        abspath = os.path.abspath(str(pth))
        with LOCK:
            for rec in ACTIVE.values():
                cur = rec.get("file") or ""
                if cur and os.path.abspath(cur) == abspath:
                    return
        pth.unlink()
        log(f"scrubbed failed output: {pth.name} ({sz}B)")
    except OSError:
        pass


def file_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def db_to_unit(db):
    """Map Peak level dB to 0-1 amplitude (cap at 1.0)."""
    try:
        db = float(db)
    except (TypeError, ValueError):
        return None
    if db > 0:
        db = 0.0
    amp = 10.0 ** (db / 20.0)
    if amp < 0:
        amp = 0.0
    if amp > 1.0:
        amp = 1.0
    return amp


def parse_ffmpeg_peak_db(stderr_text):
    """Pull Peak level dB from ffmpeg astats stderr."""
    import re as _re
    if not stderr_text:
        return None
    m = _re.search(
        r"Overall[\s\S]*?Peak level dB:\s*([-+]?[0-9]*\.?[0-9]+)",
        stderr_text,
        _re.I,
    )
    if not m:
        m = _re.search(
            r"Peak level dB:\s*([-+]?[0-9]*\.?[0-9]+)",
            stderr_text,
            _re.I,
        )
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def sample_file_peak(path):
    """ffmpeg astats sample of recent audio in path. Returns 0-1 or None."""
    ff = which_ffmpeg()
    if not ff or not path:
        return None
    try:
        if not os.path.isfile(path) or file_size(path) < 4096:
            return None
    except OSError:
        return None
    cmd = [
        ff,
        "-hide_banner",
        "-nostats",
        "-sseof",
        "-2",
        "-i",
        path,
        "-t",
        "1",
        "-vn",
        "-af",
        "astats=metadata=1:reset=1",
        "-f",
        "null",
        "-",
    ]
    env = os.environ.copy()
    env["PYTHONWARNINGS"] = "ignore"
    try:
        r = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            timeout=10,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    err = (r.stderr or b"").decode("utf-8", errors="replace")
    db = parse_ffmpeg_peak_db(err)
    return db_to_unit(db)


def touch_bps_locked(rec):
    """Update rec['bps'] from a short size-delta window. Caller holds LOCK."""
    path = rec.get("file") or ""
    sz = file_size(path) if path else 0
    now = time.time()
    samples = rec.setdefault("size_samples", [])
    prev_path = rec.get("_bps_path")
    if prev_path != path:
        samples.clear()
        rec["_bps_path"] = path
        rec["bps"] = 0.0
    samples.append((now, sz))
    cutoff = now - BPS_WINDOW_SECS
    samples[:] = [s for s in samples if s[0] >= cutoff - 0.25]
    if len(samples) >= 2:
        t0, s0 = samples[0]
        t1, s1 = samples[-1]
        dt = t1 - t0
        if dt >= 0.35:
            rec["bps"] = max(0.0, (s1 - s0) / dt)
        else:
            rec["bps"] = float(rec.get("bps") or 0.0)
    else:
        rec["bps"] = float(rec.get("bps") or 0.0)
    return sz


def schedule_peak_sample(username, path):
    """Spawn a daemon thread to sample peak; never blocks the HTTP thread."""
    if not which_ffmpeg() or not path:
        return

    def worker():
        peak = sample_file_peak(path)
        with LOCK:
            rec = ACTIVE.get(username)
            if not rec:
                return
            if (rec.get("file") or "") != path:
                rec["peak_busy"] = False
                return
            if peak is not None:
                rec["peak"] = peak
                rec["level"] = peak
            rec["peak_at"] = time.time()
            rec["peak_busy"] = False

    with LOCK:
        rec = ACTIVE.get(username)
        if not rec:
            return
        if rec.get("peak_busy"):
            return
        last = float(rec.get("peak_at") or 0.0)
        if time.time() - last < PEAK_SAMPLE_SECS:
            return
        rec["peak_busy"] = True
    t = threading.Thread(target=worker, daemon=True, name=f"peak-{username}")
    t.start()


def meter_loop():
    """Background: refresh bps windows and kick optional ffmpeg peak samples."""
    while True:
        time.sleep(0.5)
        to_sample = []
        with LOCK:
            for user, rec in list(ACTIVE.items()):
                touch_bps_locked(rec)
                path = rec.get("file") or ""
                if path and not rec.get("starting") and not rec.get("retrying"):
                    to_sample.append((user, path))
        for user, path in to_sample:
            schedule_peak_sample(user, path)


def disk_usage_for_rec_dir():
    """Return (free, total) bytes for the recordings volume, or (None, None)."""
    try:
        REC_DIR.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(str(REC_DIR))
        return int(usage.free), int(usage.total)
    except OSError:
        return None, None


def disk_status():
    free, total = disk_usage_for_rec_dir()
    if free is None:
        return {
            "diskFree": None,
            "diskTotal": None,
            "diskWarn": False,
            "diskBlock": False,
        }
    return {
        "diskFree": free,
        "diskTotal": total,
        "diskWarn": free < DISK_WARN_BYTES,
        "diskBlock": free < DISK_BLOCK_BYTES,
    }


def disk_block_error():
    free, _total = disk_usage_for_rec_dir()
    if free is None:
        return None
    if free >= DISK_BLOCK_BYTES:
        return None
    mb = free / (1024 * 1024)
    return (
        f"disk almost full ({mb:.0f} MB free under {REC_DIR}) — "
        f"free at least {DISK_BLOCK_BYTES // (1024 * 1024)} MB before recording"
    )


def _dir_byte_size(root):
    """Best-effort recursive size; ignores unreadable entries."""
    total = 0
    try:
        for p in Path(root).rglob("*"):
            try:
                if p.is_file():
                    total += int(p.stat().st_size)
            except OSError:
                continue
    except OSError:
        pass
    return total


def cleanup_orphan_temps(reason="startup"):
    """Delete leftover music-only-* work dirs and stale seamless-*.txt under REC_DIR.

    Never deletes user recordings or -music / -vocals / -seamless exports.
    Safe if REC_DIR is missing or empty.
    """
    global ORPHAN_TEMPS_LAST
    dirs_cleared = 0
    files_cleared = 0
    bytes_freed = 0
    try:
        if not REC_DIR.is_dir():
            ORPHAN_TEMPS_LAST = {
                "dirs": 0,
                "files": 0,
                "bytes": 0,
                "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "reason": reason,
            }
            return ORPHAN_TEMPS_LAST
        now = time.time()
        for p in list(REC_DIR.iterdir()):
            try:
                name = p.name
                # tempfile.mkdtemp(prefix="music-only-") work dirs only — never files/exports
                if p.is_dir() and name.startswith("music-only-"):
                    # v6.35: never remove the work dir of a live job (diskWarn runs mid-job)
                    if _is_active_work_path(p):
                        continue
                    size = _dir_byte_size(p)
                    shutil.rmtree(p, ignore_errors=True)
                    if not p.exists():
                        dirs_cleared += 1
                        bytes_freed += size
                    continue
                # leftover ffmpeg concat list files (prefix seamless-, suffix .txt)
                if (
                    p.is_file()
                    and name.startswith("seamless-")
                    and name.endswith(".txt")
                ):
                    try:
                        st = p.stat()
                        age = now - float(st.st_mtime)
                    except OSError:
                        continue
                    if age < 3600:
                        continue
                    size = int(st.st_size)
                    try:
                        p.unlink()
                    except OSError:
                        continue
                    files_cleared += 1
                    bytes_freed += size
            except OSError:
                continue
    except OSError as e:
        log(f"orphan cleanup ({reason}) skipped: {e}")
    try:
        d_removed, d_freed = cleanup_drive_temps(reason)
        files_cleared += d_removed
        bytes_freed += d_freed
    except Exception as e:
        log(f"drive temp cleanup ({reason}) skipped: {e}")
    ORPHAN_TEMPS_LAST = {
        "dirs": dirs_cleared,
        "files": files_cleared,
        "bytes": bytes_freed,
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "reason": reason,
    }
    if dirs_cleared or files_cleared:
        log(
            f"orphan cleanup ({reason}): {dirs_cleared} dirs, "
            f"{files_cleared} files, {bytes_freed} bytes freed"
        )
    else:
        log(f"orphan cleanup ({reason}): nothing to clear")
    return ORPHAN_TEMPS_LAST


def maybe_cleanup_orphan_temps_on_diskwarn(disk):
    """One cleanup per diskWarn episode (in addition to startup).

    v6.30: also cancel waiting (queued) demucs jobs once per episode so a long
    Auto Music backlog does not start as soon as one byte frees while still under
    warn. Running demucs is never killed.
    """
    global _ORPHAN_DISKWARN_DONE
    if not disk or not disk.get("diskWarn"):
        _ORPHAN_DISKWARN_DONE = False
        return None
    if _ORPHAN_DISKWARN_DONE:
        return None
    _ORPHAN_DISKWARN_DONE = True
    try:
        payload, _status = cancel_music_only({"waiting": True, "keepPipeline": True})
        cancelled = (payload or {}).get("cancelled") or []
        if cancelled:
            log(
                f"diskWarn: cancelled {len(cancelled)} waiting Music only job(s) "
                f"(running demucs kept)"
            )
    except Exception as e:
        log(f"diskWarn: cancel waiting Music failed: {e}")
    return cleanup_orphan_temps(reason="diskWarn")


def set_last_error(username, msg):
    if msg:
        LAST_ERROR[username] = str(msg)
    else:
        LAST_ERROR.pop(username, None)


def clear_errors(username=None):
    """Clear LAST_ERROR for one username, or all if username is None/empty."""
    if username:
        LAST_ERROR.pop(username, None)
        return {"ok": True, "cleared": username}
    LAST_ERROR.clear()
    return {"ok": True, "cleared": "all"}


def safe_rec_basename(raw_name):
    """Strict basename under REC_DIR only. No path traversal. None if unsafe.
    Does not require the file to exist (unlike resolve_download_path).
    """
    if not raw_name or not isinstance(raw_name, str):
        return None
    name = raw_name.strip()
    if not name or name in (".", "..") or chr(0) in name:
        return None
    if "/" in name or "\\" in name:
        return None
    if os.path.basename(name) != name:
        return None
    return name


def resolve_download_path(raw_name):
    """Strict basename under REC_DIR only. No path traversal. None if missing/unsafe."""
    name = safe_rec_basename(raw_name)
    if not name:
        return None
    try:
        rec_root = REC_DIR.resolve()
        target = (REC_DIR / name).resolve()
    except OSError:
        return None
    try:
        target.relative_to(rec_root)
    except ValueError:
        return None
    if not target.is_file():
        return None
    return target


def _sibling_audio_exts():
    """Known audio/video extensions for sibling discovery (DOWNLOAD_TYPES ∪ MUSIC_UPLOAD_EXTS)."""
    return set(DOWNLOAD_TYPES.keys()) | set(MUSIC_UPLOAD_EXTS)


def collect_native_sibling_paths(native_name):
    """Existing -music / -vocals / -seamless siblings for a native basename under REC_DIR.

    Matches numbered variants (-music-2, -seamless-3, …). Never returns the native itself.
    """
    name = safe_rec_basename(native_name)
    if not name:
        return []
    stem = Path(name).stem
    import re as _re
    pat = _re.compile(
        r"^" + _re.escape(stem) + r"-(music|vocals|seamless)(?:-\d+)?$",
    )
    exts = {e.lower() for e in _sibling_audio_exts()}
    found = []
    try:
        if not REC_DIR.is_dir():
            return []
        for p in REC_DIR.iterdir():
            try:
                if not p.is_file():
                    continue
            except OSError:
                continue
            if p.suffix.lower() not in exts:
                continue
            if pat.match(p.stem):
                found.append(p)
    except OSError as e:
        log(f"delete sibling scan failed: {e}")
    return found


def _delete_busy_for_candidates(candidates):
    """Return (busy_users, busy_music_names) for ACTIVE / in-flight Music inputs.

    candidates: list of Path under REC_DIR. Never mutates ACTIVE or MUSIC_JOBS.
    """
    cand_names = set()
    abs_cands = {}
    for p in candidates:
        try:
            cand_names.add(p.name)
            abs_cands[os.path.abspath(str(p))] = p.name
        except OSError:
            continue
    busy_users = []
    with LOCK:
        reap_locked()
        for user, rec in ACTIVE.items():
            f = rec.get("file") or ""
            if not f:
                continue
            try:
                af = os.path.abspath(f)
            except OSError:
                continue
            if af in abs_cands:
                busy_users.append(user)
    busy_users = sorted(set(busy_users))
    busy_music = []
    with MUSIC_JOBS_LOCK:
        for _jid, job in MUSIC_JOBS.items():
            if (job.get("status") or "") not in ("queued", "running"):
                continue
            jname = job.get("name") or ""
            if jname and jname in cand_names:
                busy_music.append(jname)
    busy_music = sorted(set(busy_music))
    return busy_users, busy_music


def _delete_one_primary(bn, with_siblings=True, already_deleted=None):
    """Delete one path-safe primary (+ optional siblings). Independent of other names.

    Returns dict:
      ok True  -> deleted:[...], bytesFreed:int
      ok False -> error:str, status:int (409/404), optional active/musicJobs
    already_deleted: set of basenames removed earlier in this multi request (mutated).

    v6.37: withSiblings on a native also removes Drive parts/<native_stem>/;
    deleting a -music primary removes Drive parts/<music_base_stem>/. Refuses 409
    while a Drive copy is mid-send for that exact base.
    """
    if already_deleted is None:
        already_deleted = set()
    # Already removed as a sibling of an earlier primary in this request
    if bn in already_deleted:
        return {"ok": True, "deleted": [], "bytesFreed": 0, "skippedAlreadyDeleted": True}

    candidates = []
    cand_names = set()

    def _add(path):
        if path is None:
            return
        try:
            key = path.name
            if key in cand_names or key in already_deleted:
                return
            if not path.is_file():
                return
            cand_names.add(key)
            candidates.append(path)
        except OSError:
            return

    primary = resolve_download_path(bn)
    if primary:
        _add(primary)
    if with_siblings and not is_music_export_name(bn) and not is_seamless_export_name(bn):
        for sib in collect_native_sibling_paths(bn):
            _add(sib)

    if not candidates:
        return {"ok": False, "error": "not found", "status": 404}

    busy_users, busy_music = _delete_busy_for_candidates(candidates)
    if busy_users:
        who = ", ".join(busy_users)
        return {
            "ok": False,
            "status": 409,
            "error": (
                f"still recording — cannot delete while active for {who}; "
                f"stop first or wait for the segment to finish"
            ),
            "active": busy_users,
        }
    if busy_music:
        return {
            "ok": False,
            "status": 409,
            "error": (
                "Music only / Demucs in progress for "
                + ", ".join(busy_music)
                + " — cancel waiting or wait for it to finish before deleting"
            ),
            "musicJobs": busy_music,
        }

    # v6.37: which Drive parts/<base>/ folder (if any) should go with this delete
    drive_base = None
    if is_music_export_name(bn):
        drive_base = music_base_stem(bn)
    elif with_siblings and not is_seamless_export_name(bn):
        drive_base = Path(bn).stem
    if drive_base and DELIVERY_STATE.get("busy") and DELIVERY_STATE.get("base") == drive_base:
        return {
            "ok": False,
            "status": 409,
            "error": (
                "Drive send in progress for this recording — "
                "wait for it to finish before deleting"
            ),
        }

    deleted = []
    bytes_freed = 0
    errors = []
    for p in candidates:
        try:
            sz = 0
            try:
                sz = int(p.stat().st_size)
            except OSError:
                pass
            p.unlink()
            deleted.append(p.name)
            already_deleted.add(p.name)
            bytes_freed += max(0, sz)
            log(f"delete removed {p.name} ({sz} bytes)")
        except OSError as e:
            errors.append(f"{p.name}: {e}")
            log(f"delete failed {p.name}: {e}")

    if not deleted:
        err = "; ".join(errors) if errors else "not found"
        return {"ok": False, "error": err, "status": 404}

    # v6.37: remove matching Drive parts folder; count bytes; drop waiting deliveries
    if drive_base:
        try:
            parts_freed = remove_drive_parts_for_delete(drive_base)
            bytes_freed += max(0, int(parts_freed or 0))
            if parts_freed:
                deleted.append(f"Drive parts/{drive_base}/")
        except Exception as e:
            errors.append(f"Drive parts/{drive_base}: {e}")
            log(f"delete Drive parts failed base={drive_base}: {e}")

    # v6.38: a deleted original that never reached Drive can't be sent any more — drop it
    for nm in list(deleted):
        try:
            forget_original_if_unsent(os.path.basename(str(nm)))
        except Exception:
            pass
    out = {"ok": True, "deleted": deleted, "bytesFreed": bytes_freed}
    if errors:
        out["errors"] = errors
    return out


def delete_recording_files(names, with_siblings=True):
    """Delete finished recording file(s) under REC_DIR.

    Path-safe (basenames only). Never deletes ACTIVE/growing files or an in-flight
    demucs/music-only input. When with_siblings and the request is a native, also
    removes -music / -vocals / -seamless siblings and Drive parts/<stem>/. When the
    request is a -music export, also removes Drive parts/<music_base_stem>/. Other
    sibling exports delete only that file. Refuses 409 while Drive copy is mid-send
    for that base.

    v6.34: multi-name requests process each primary independently (one ACTIVE /
    Music conflict does not block deleting other finished names). Response always
    includes deleted[] and failed:[{name,error}]; bytesFreed / freedBytes sum.

    Returns (payload, http_status).
    """
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, (list, tuple)):
        return {"ok": False, "error": "name or names required"}, 400

    # Unique safe basenames, preserve order
    seen = set()
    primaries = []
    unsafe = []
    for raw in names:
        bn = safe_rec_basename(raw)
        if not bn:
            if raw is not None and str(raw).strip():
                unsafe.append({"name": str(raw), "error": "unsafe name"})
            continue
        if bn in seen:
            continue
        seen.add(bn)
        primaries.append(bn)
    if not primaries and unsafe:
        return {
            "ok": False,
            "error": "name or names required",
            "deleted": [],
            "failed": unsafe,
            "bytesFreed": 0,
            "freedBytes": 0,
        }, 400
    if not primaries:
        return {"ok": False, "error": "name or names required"}, 400

    already_deleted = set()
    deleted = []
    failed = list(unsafe)
    bytes_freed = 0
    single = len(primaries) == 1 and not unsafe

    for bn in primaries:
        one = _delete_one_primary(bn, with_siblings=with_siblings, already_deleted=already_deleted)
        if one.get("ok"):
            for n in one.get("deleted") or []:
                if n not in deleted:
                    deleted.append(n)
            bytes_freed += int(one.get("bytesFreed") or 0)
        else:
            failed.append({
                "name": bn,
                "error": one.get("error") or "delete failed",
            })
            # Preserve single-name 409/404 shape for the existing History Delete button
            if single:
                status = int(one.get("status") or 404)
                payload = {"ok": False, "error": one.get("error") or "delete failed", "deleted": [], "failed": failed}
                if one.get("active") is not None:
                    payload["active"] = one["active"]
                if one.get("musicJobs") is not None:
                    payload["musicJobs"] = one["musicJobs"]
                payload["bytesFreed"] = 0
                payload["freedBytes"] = 0
                return payload, status

    if not deleted and failed:
        # Multi: none deleted — prefer 409 if any busy, else 404
        statuses = []
        for f in failed:
            err = (f.get("error") or "").lower()
            if "still recording" in err or "music only" in err or "demucs" in err:
                statuses.append(409)
            elif "unsafe" in err:
                statuses.append(400)
            else:
                statuses.append(404)
        status = 409 if 409 in statuses else (400 if all(s == 400 for s in statuses) else 404)
        err = failed[0]["error"] if len(failed) == 1 else (
            f"{len(failed)} failed — " + "; ".join(
                f"{x['name']}: {x['error']}" for x in failed[:5]
            )
        )
        return {
            "ok": False,
            "error": err,
            "deleted": [],
            "failed": failed,
            "bytesFreed": 0,
            "freedBytes": 0,
            "dir": str(REC_DIR),
        }, status

    payload = {
        "ok": True,
        "deleted": deleted,
        "failed": failed,
        "bytesFreed": bytes_freed,
        "freedBytes": bytes_freed,
        "dir": str(REC_DIR),
    }
    if failed:
        # Partial success — still ok:true so UI can drop deleted rows; surface failed
        payload["error"] = (
            f"Deleted {len(deleted)} file(s); {len(failed)} failed — "
            + "; ".join(f"{x['name']}: {x['error']}" for x in failed[:5])
        )
    return payload, 200


def api_delete_recordings(body):
    """POST /api/delete — {name} or {names}, optional withSiblings (default true).

    v6.34: multi-name deletes each primary independently (partial ok + failed[]).
    """
    if not isinstance(body, dict):
        return {"ok": False, "error": "invalid body"}, 400
    names = body.get("names")
    if names is None and body.get("name") is not None:
        names = [body.get("name")]
    if names is None:
        return {"ok": False, "error": "name or names required"}, 400
    with_siblings = body.get("withSiblings")
    if with_siblings is None:
        with_siblings = True
    else:
        with_siblings = bool(with_siblings)
    return delete_recording_files(names, with_siblings=with_siblings)


def reap_locked():
    """Drop finished streamlink processes. Caller must hold LOCK."""
    dead = []
    for user, rec in ACTIVE.items():
        # Supervisor owns lifecycle after establish (and early-fail retries).
        if rec.get("supervised"):
            continue
        # spawn / backoff wait in progress — keep slot so we never double-start
        if rec.get("starting") or rec.get("retrying"):
            if rec.get("proc") is None:
                continue
        proc = rec.get("proc")
        if proc is None:
            if not rec.get("starting") and not rec.get("retrying"):
                dead.append(user)
            continue
        code = proc.poll()
        if code is not None:
            # Supervisor owns early-fail retries; only reap unsupervised sessions.
            if rec.get("starting") or rec.get("retrying"):
                continue
            dead.append(user)
            err = f"streamlink exited mid-stream (code {code})"
            set_last_error(user, err)
            log(f"stream ended: {user} (exit {code}) file={rec.get('file')} — {err}")
    for user in dead:
        ACTIVE.pop(user, None)


def terminate_proc(proc):
    if proc is None:
        return
    if proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:
                pass
        except Exception:
            pass
    close_stderr_file(proc)


def stop_one_locked(username):
    rec = ACTIVE.get(username)
    if not rec:
        return {"ok": False, "error": f"not recording {username}"}
    rec["want"] = False
    GEN[username] = max(GEN.get(username, 0), rec.get("gen", 0)) + 1
    terminate_proc(rec.get("proc"))
    path = rec.get("file") or ""
    size = file_size(path) if path else 0
    segments = collect_session_segments_from_rec(rec)
    ACTIVE.pop(username, None)
    remember_session_segments(username, segments)
    log(f"stopped {username} file={path} size={size} segments={len(segments)}")
    return {
        "ok": True,
        "file": path,
        "size": size,
        "username": username,
        "segments": segments,
    }


def stop_all_locked():
    results = []
    for user in list(ACTIVE.keys()):
        results.append(stop_one_locked(user))
    return results


def build_cmd(username, quality):
    """Always write OGG audio for helper recordings (no mp4). Uses streamlink audio_only.

    With ffmpeg: --ffmpeg-fout ogg → unique_recording_path(..., "ogg").
    Without ffmpeg: ogg remux is impossible, so fall back to .ts only.
    UI may pass quality best|audio_only; both map to audio_only for reliable OGG.
    """
    wait_streamlink_upgrade()  # v6.55: don't launch a half-replaced streamlink
    sl = which_streamlink()
    ff = which_ffmpeg()
    # Supported OGG path is audio_only (video→ogg is unreliable / not wanted).
    sl_quality = "audio_only"
    if ff:
        out = unique_recording_path(username, "ogg")
        cmd = [
            sl,
        ] + (["--ffmpeg-ffmpeg", ff] if ff != which_ffmpeg_system() else []) + [  # v6.66: helper's own ffmpeg
            "--force",
            "--loglevel",
            "info",  # v6.57: ad-break lines ("pausing stream output") must reach stderr
            "--output",
            str(out),
            "--ffmpeg-fout",
            "ogg",
            f"twitch.tv/{username}",
            sl_quality,
        ]
    else:
        # streamlink cannot remux to ogg without ffmpeg — keep .ts fallback
        out = unique_recording_path(username, "ts")
        cmd = [sl, "--force", "--loglevel", "info", "--output", str(out), f"twitch.tv/{username}", sl_quality]
    return cmd, out


def spawn_streamlink(cmd):
    # Capture stderr to a temp file (avoid PIPE deadlock). Attached on the Popen for later.
    err_file = tempfile.TemporaryFile()
    env = os.environ.copy()
    # System Python on macOS is LibreSSL; urllib3 v2 prints a NotOpenSSLWarning that
    # is not the real streamlink failure. Keep it out of lastError.
    env["PYTHONWARNINGS"] = "ignore"
    popen_kw = {
        "stdout": subprocess.DEVNULL,
        "stderr": err_file,
        "stdin": subprocess.DEVNULL,
        "env": env,
    }
    if os.name == "nt":
        cf = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if cf:
            popen_kw["creationflags"] = cf
    log(f"starting {' '.join(cmd)}")
    proc = subprocess.Popen(cmd, **popen_kw)
    proc._stderr_file = err_file  # type: ignore[attr-defined]
    return proc


def close_stderr_file(proc):
    f = getattr(proc, "_stderr_file", None) if proc is not None else None
    if f is None:
        return
    try:
        f.close()
    except Exception:
        pass
    try:
        delattr(proc, "_stderr_file")
    except Exception:
        pass


def read_stderr_snippet(proc, limit=700):
    """Last ~limit chars of streamlink stderr, single-line for lastError."""
    f = getattr(proc, "_stderr_file", None) if proc is not None else None
    if f is None:
        return ""
    try:
        f.flush()
        f.seek(0)
        data = f.read() or b""
        if isinstance(data, bytes):
            text = data.decode("utf-8", errors="replace")
        else:
            text = str(data)
        skip = ("notopensslwarning", "urllib3", "warnings.warn", "currently the 'ssl' module")
        lines = []
        for ln in text.splitlines():
            s = ln.strip()
            if not s:
                continue
            low = s.lower()
            if any(x in low for x in skip):
                continue
            lines.append(s)
        if not lines:
            return ""
        joined = " | ".join(lines)
        if len(joined) > limit:
            joined = "…" + joined[-limit:]
        return joined
    except Exception:
        return ""


def with_stderr(err_msg, proc):
    snippet = read_stderr_snippet(proc)
    if not snippet:
        return err_msg
    return f"{err_msg} — {snippet}"


_AD_PAUSE_RE = re.compile(r"filtering out segments and pausing stream output", re.I)
_AD_RESUME_RE = re.compile(r"resuming stream output", re.I)
_AD_PREROLL_RE = re.compile(r"waiting for pre-roll ads to finish", re.I)
_AD_BREAK_RE = re.compile(r"detected advertisement break of (\d+) second", re.I)


def _stderr_tail_bytes(proc, limit=16384):
    """v6.57: last bytes of streamlink's stderr temp file without moving the shared offset.

    The child writes through the same open file, so a seek here could make it overwrite its
    own log. POSIX: os.pread. Elsewhere: short seek/read, then back to the end.
    """
    f = getattr(proc, "_stderr_file", None) if proc is not None else None
    if f is None:
        return b""
    try:
        fd = f.fileno()
        size = os.fstat(fd).st_size
        start = max(0, size - limit)
        if hasattr(os, "pread"):
            return os.pread(fd, size - start, start) or b""
        try:
            os.lseek(fd, start, os.SEEK_SET)
            return os.read(fd, size - start) or b""
        finally:
            os.lseek(fd, 0, os.SEEK_END)
    except Exception:
        return b""


def streamlink_ad_state(proc, text=None):
    """v6.57: is streamlink currently sitting in a Twitch ad (output paused on purpose)?

    Returns {inAd, preroll, breakSecs}. inAd: the last pause / pre-roll line has no
    "Resuming stream output" after it. breakSecs: the newest "advertisement break of N s".
    """
    if text is None:
        text = _stderr_tail_bytes(proc).decode("utf-8", errors="replace")
    last_pause = -1
    for m in _AD_PAUSE_RE.finditer(text):
        last_pause = m.start()
    last_pre = -1
    for m in _AD_PREROLL_RE.finditer(text):
        last_pre = m.start()
    last_resume = -1
    for m in _AD_RESUME_RE.finditer(text):
        last_resume = m.start()
    secs = None
    for m in _AD_BREAK_RE.finditer(text):
        try:
            secs = int(m.group(1))
        except ValueError:
            pass
    started = max(last_pause, last_pre)
    in_ad = started >= 0 and last_resume < started
    return {"inAd": bool(in_ad), "preroll": bool(in_ad and last_pre >= 0 and last_pre >= last_pause),
            "breakSecs": secs}


def ad_pause_allowance(state, base_secs):
    """v6.57: how long a no-growth gap may last while streamlink says an ad is playing."""
    if not AD_PAUSE_MAX_SECS or not state or not state.get("inAd"):
        return base_secs
    secs = state.get("breakSecs")
    if secs:
        want = int(secs) + max(45, base_secs)
    else:
        want = AD_PAUSE_MAX_SECS
    return max(base_secs, min(AD_PAUSE_MAX_SECS, want))


def _note_ad_break_locked(username, gen, state, since, preroll=False):
    """v6.57: mark rec['adBreak'] (shown on the page) and count it once per break."""
    rec = ACTIVE.get(username)
    if not rec or rec.get("gen") != gen:
        return False
    if rec.get("adBreak"):
        rec["adBreak"]["secs"] = state.get("breakSecs") or rec["adBreak"].get("secs")
        return False
    rec["adBreak"] = {"since": since, "secs": state.get("breakSecs"), "preroll": bool(preroll)}
    rec["adBreaks"] = int(rec.get("adBreaks") or 0) + 1
    AD_STATS["prerolls" if preroll else "breaks"] += 1
    AD_STATS["lastAt"] = time.time()
    AD_STATS["lastUser"] = username
    AD_STATS["lastSecs"] = state.get("breakSecs")
    return True


def _clear_ad_break_locked(username, gen):
    rec = ACTIVE.get(username)
    if rec and rec.get("gen") == gen and rec.get("adBreak"):
        rec.pop("adBreak", None)
        return True
    return False


def looks_offline_err(err_msg):
    low = (err_msg or "").lower()
    return any(h in low for h in OFFLINE_STDERR_HINTS)


def still_wanted(username, gen):
    with LOCK:
        rec = ACTIVE.get(username)
        return bool(rec and rec.get("want", True) and rec.get("gen") == gen)


def monitor_quick_fail(username, gen, proc, out_path):
    """Watch ~QUICK_FAIL_SECS. Return (ok, err_msg). ok means established."""
    t0 = time.time()
    deadline = t0 + QUICK_FAIL_SECS
    last_size = 0
    grew = False
    ad_checked_at = 0.0
    ad_noted = False
    while True:
        now = time.time()
        if now >= deadline and not grew and AD_PAUSE_MAX_SECS:
            # v6.57: nothing written yet — a Twitch pre-roll (or an ad on the first
            # playlist) holds streamlink's output back. Wait it out instead of retrying
            # into a brand-new pre-roll.
            if now - ad_checked_at >= 1.5:
                ad_checked_at = now
                st = streamlink_ad_state(proc)
                if st["inAd"] and proc.poll() is None:
                    deadline = max(deadline, min(t0 + ad_pause_allowance(st, QUICK_FAIL_SECS),
                                                 t0 + AD_PAUSE_MAX_SECS + QUICK_FAIL_SECS))
                    if not ad_noted:
                        ad_noted = True
                        with LOCK:
                            _note_ad_break_locked(username, gen, st, t0, preroll=True)
                        log(f"ad break: {username} — Twitch pre-roll ad before the stream"
                            + (f" ({st['breakSecs']} s)" if st.get("breakSecs") else "")
                            + f"; waiting up to {int(deadline - t0)} s instead of retrying")
        if time.time() >= deadline:
            break
        if not still_wanted(username, gen):
            terminate_proc(proc)
            return False, "stopped"
        code = proc.poll()
        if code is not None:
            sz = file_size(out_path)
            base = (
                f"streamlink exited quickly (code {code}, file={sz}B) — "
                "is the stream live / playlist ready?"
            )
            return False, with_stderr(base, proc)
        sz = file_size(out_path)
        if sz > last_size:
            if last_size > 0 or sz > 0:
                grew = True
            last_size = sz
        # Playlist is clearly flowing — treat as established early
        if grew and last_size > 0 and (time.time() - t0) >= 3:
            if ad_noted:
                with LOCK:
                    _clear_ad_break_locked(username, gen)
                log(f"ad break over: {username} — pre-roll finished after {int(time.time() - t0)} s, recording")
            return True, None
        time.sleep(0.5)
    code = proc.poll()
    if code is not None:
        sz = file_size(out_path)
        base = (
            f"streamlink exited within {QUICK_FAIL_SECS}s (code {code}, file={sz}B)"
        )
        return False, with_stderr(base, proc)
    sz = file_size(out_path)
    if sz <= 0 and not grew:
        terminate_proc(proc)
        if ad_noted:
            with LOCK:
                _clear_ad_break_locked(username, gen)
        return False, with_stderr(
            f"no output file growth within {int(deadline - t0)}s"
            + (" (Twitch pre-roll ad never ended)" if ad_noted else "")
            + " — retrying",
            proc,
        )
    if ad_noted:
        with LOCK:
            _clear_ad_break_locked(username, gen)
    return True, None


def interruptible_backoff(username, gen, seconds):
    """Sleep up to seconds; return False if stop/gen cancelled.

    v6.48: returns True early when the restart grace was released (graceRelease) so the
    supervisor finalizes right away instead of finishing a 30 s sleep. Callers that can be
    in grace must check grace_release_reason() after this returns True.
    """
    end = time.time() + seconds
    while time.time() < end:
        with LOCK:
            rec = ACTIVE.get(username)
            if not (rec and rec.get("want", True) and rec.get("gen") == gen):
                return False
            if rec.get("graceRelease"):
                return True
        time.sleep(0.25)
    return still_wanted(username, gen)


def grace_release_reason(username, gen):
    """v6.48: reason string if the page released this slot's restart grace, else None."""
    with LOCK:
        rec = ACTIVE.get(username)
        if rec and rec.get("gen") == gen and rec.get("graceRelease"):
            return str(rec.get("graceReleaseReason") or "restart grace released")
    return None


def clear_grace_release_locked(rec):
    """v6.48: new grace episode / re-established — forget any earlier release. Hold LOCK."""
    rec["graceRelease"] = False
    rec.pop("graceReleaseReason", None)


def release_restart_grace(username, reason=None):
    """v6.48: end the v6.42 stream-restart wait early for a slot currently in grace.

    Called by POST /api/grace/release when the recorder page has seen Twitch Helix report the
    streamer offline for GRACE_OFFLINE_SECS. Sets graceRelease and clears graceUntil; the
    supervisor notices within ~0.25 s (interruptible_backoff) or right after the try in flight,
    and finalizes exactly like a grace timeout (segments → seamless / voice removal / Drive).
    A try that establishes before that wins: the flag is cleared and recording continues.
    """
    u = safe_username(username)
    if not u:
        return {"ok": False, "error": "invalid username"}, 400
    why = " ".join(str(reason or "").split())[:200] or "Twitch says offline"
    now = time.time()
    with LOCK:
        rec = ACTIVE.get(u)
        if not rec:
            return {"ok": False, "error": f"not recording {u}"}, 400
        until = float(rec.get("graceUntil") or 0.0)
        if rec.get("graceRelease"):
            return {"ok": True, "released": True, "already": True,
                    "reason": str(rec.get("graceReleaseReason") or why), "username": u}, 200
        if not rec.get("retrying") or until <= now:
            return {"ok": False, "error": f"{u} is not waiting through a stream restart"}, 400
        rec["graceRelease"] = True
        rec["graceReleaseReason"] = why
        rec["graceUntil"] = 0.0
    log(f"restart grace released {u}: {why}")
    return {"ok": True, "released": True, "reason": why, "username": u}, 200


def mid_resume_backoff(resume_idx):
    """Backoff for mid-stream resume attempt resume_idx (0-based). Never gives up."""
    if resume_idx < len(MID_RESUME_BACKOFFS):
        return MID_RESUME_BACKOFFS[resume_idx]
    return MID_RESUME_BACKOFFS[-1]


def restart_grace_applies(username):
    """v6.42 / v6.46: keep retrying through a stream restart?

    True when:
      • no page has reported in since the helper started (helper running alone), or
      • the latest heartbeat lists this streamer as Auto-Rec armed, or
      • the page heartbeat is stale (v6.46: Chrome closed/crashed / tab gone — same
        PAGE_HEARTBEAT_STALE_SECS window as status-file recorderPageOpen). The helper is
        alone with whatever it is already recording, so keep trying instead of using a
        stale empty armed list that would drop the restart grace.

    False only while a fresh page heartbeat says this streamer is not armed.

    Takes STATUS_FILE_LOCK only — never call while holding LOCK.
    """
    if RESTART_GRACE_SECS <= 0:
        return False
    u = (username or "").lower()
    try:
        with STATUS_FILE_LOCK:
            seen_at = float(PAGE_SEEN.get("at") or 0.0)
            armed = [str(a).lower() for a in (PAGE_SEEN.get("armed") or [])]
    except NameError:  # defined later in the module; only during import
        return True
    if not seen_at:
        return True
    # v6.46: page closed/crashed — don't trust a stale armed list; keep trying
    try:
        stale = float(PAGE_HEARTBEAT_STALE_SECS)
    except (TypeError, ValueError, NameError):
        stale = 120.0
    if stale > 0 and (time.time() - seen_at) >= stale:
        return True
    return u in armed


def grace_backoff(idx):
    if idx < len(RESTART_GRACE_BACKOFFS):
        return RESTART_GRACE_BACKOFFS[idx]
    return RESTART_GRACE_BACKOFFS[-1]


def _clock_label(ts):
    """'9:14 PM' local (no %-I so Windows works)."""
    lt = time.localtime(ts)
    h = lt.tm_hour % 12 or 12
    return f"{h}:{lt.tm_min:02d} {'AM' if lt.tm_hour < 12 else 'PM'}"


def grace_wait_msg(username, until, err):
    base = (f"waiting for {username} to come back (stream ended or restarting) — "
            f"helper keeps trying until {_clock_label(until)}")
    return base + (f" — last try: {err}" if err else "")


def set_grace_until(username, gen, until):
    with LOCK:
        rec = ACTIVE.get(username)
        if rec and rec.get("gen") == gen:
            rec["graceUntil"] = float(until or 0.0)


def _drop_slot_finalize_claimed_locked(username, gen):
    """v6.54: record_supervisor drops a slot whose recording never got (re-)established
    (quick-fail give-up, streamlink won't start, stop/gen race). Caller holds LOCK.

    v6.53 hands a crash/reboot's cut-off segments to the *next* start_record of the same
    streamer (claim_orphan_segments) and clears their crash note right away. If that new
    recording then never establishes — Helix still said live for a minute after the stream
    ended, the stream really did end during the reboot, streamlink is broken — the slot used to
    be popped without finalizing, so the claimed segments were never sent: no original, no voice
    removal, no Drive parts, and no note left to recover them on the next start. Now they are
    finalized here exactly like a normal stream end. Returns the finalized segment names.
    """
    rec = ACTIVE.get(username)
    if not rec or rec.get("gen") != gen:
        return []
    try:
        segs = collect_session_segments_from_rec(rec)
    except Exception:
        segs = []
    ACTIVE.pop(username, None)
    if not segs:
        return []
    try:
        _live_note("finalized cut-off recording", username, segs,
                   "the resumed recording never started — original + voice removal + parts to Drive")
    except Exception:
        pass
    remember_session_segments(username, segs, reason=RECOVER_UNSTARTED_REASON)
    return segs


RECOVER_UNSTARTED_REASON = "recovered after helper/computer restart (resumed recording never started)"


def record_supervisor(username, quality, gen):
    """Background: spawn streamlink, retry early failures, then mid-stream auto-resume."""
    attempt = 0
    max_attempts = 1 + len(RETRY_BACKOFFS)
    first_fail_at = None  # v6.42 restart grace (start quick-fails)
    grace_idx = 0
    tries = 0
    while attempt < max_attempts:
        if not still_wanted(username, gen):
            with LOCK:
                _drop_slot_finalize_claimed_locked(username, gen)
            return
        with LOCK:
            rec = ACTIVE.get(username)
            if not rec or rec.get("gen") != gen:
                return
            rec["starting"] = True
            rec["retrying"] = attempt > 0
            rec["attempt"] = attempt
            rec["proc"] = None
            rec["pid"] = None
            rec["supervised"] = False
        try:
            cmd, out = build_cmd(username, quality)
            proc = spawn_streamlink(cmd)
        except OSError as e:
            err = f"failed to start streamlink: {e}"
            set_last_error(username, err)
            log(err)
            if attempt >= len(RETRY_BACKOFFS):
                with LOCK:
                    _drop_slot_finalize_claimed_locked(username, gen)
                return
            backoff = RETRY_BACKOFFS[attempt]
            attempt += 1
            with LOCK:
                rec = ACTIVE.get(username)
                if rec and rec.get("gen") == gen:
                    rec["starting"] = False
                    rec["retrying"] = True
            log(f"retry {username} in {backoff}s (attempt {attempt})")
            if not interruptible_backoff(username, gen, backoff):
                with LOCK:
                    _drop_slot_finalize_claimed_locked(username, gen)
                return
            continue

        started = time.strftime("%Y-%m-%dT%H:%M:%S")
        with LOCK:
            rec = ACTIVE.get(username)
            if not rec or rec.get("gen") != gen or not rec.get("want", True):
                terminate_proc(proc)
                if rec and rec.get("gen") == gen:
                    _drop_slot_finalize_claimed_locked(username, gen)
                return
            rec["proc"] = proc
            rec["file"] = str(out)
            rec["startedAt"] = started
            rec["quality"] = quality
            rec["pid"] = proc.pid
            rec["starting"] = True
            rec["retrying"] = attempt > 0

        tries += 1
        ok, err = monitor_quick_fail(username, gen, proc, out)
        if not still_wanted(username, gen):
            terminate_proc(proc)
            with LOCK:
                _drop_slot_finalize_claimed_locked(username, gen)
            return
        if ok:
            set_last_error(username, None)
            keep = False
            with LOCK:
                rec = ACTIVE.get(username)
                if rec and rec.get("gen") == gen:
                    rec["starting"] = False
                    rec["retrying"] = False
                    rec["graceUntil"] = 0.0
                    clear_grace_release_locked(rec)  # v6.48: came back — keep recording
                    rec["proc"] = proc
                    rec["file"] = str(out)
                    rec["pid"] = proc.pid
                    rec["supervised"] = True
                    rec.setdefault("resumes", 0)
                    if not rec.get("sessionStartedAt"):
                        rec["sessionStartedAt"] = started
                    keep = True
            if not keep:
                terminate_proc(proc)
                return
            log(f"recording {username} pid={proc.pid} -> {out}")
            live_session_touch(username, gen)  # v6.53: crash/reboot can't orphan this session
            # Keep ownership: watch for mid-stream death and auto-resume.
            watch_and_resume(username, quality, gen, proc)
            return

        terminate_proc(proc)
        failed_path = str(out)
        set_last_error(username, err or "streamlink quick-fail")
        log(f"quick-fail {username}: {err}")
        with LOCK:
            rec = ACTIVE.get(username)
            if rec and rec.get("gen") == gen and (rec.get("file") or "") == failed_path:
                rec["file"] = ""
        scrub_failed_output(failed_path)
        now = time.time()
        if first_fail_at is None:
            first_fail_at = now
        if attempt >= len(RETRY_BACKOFFS):
            # v6.42: stream restart / slow playlist — keep trying for the grace window
            until = first_fail_at + RESTART_GRACE_SECS
            released = grace_release_reason(username, gen)  # v6.48: Helix confirmed offline
            if now < until and not released and restart_grace_applies(username):
                backoff = grace_backoff(grace_idx)
                grace_idx += 1
                set_last_error(username, grace_wait_msg(username, until, err))
                with LOCK:
                    rec = ACTIVE.get(username)
                    if not rec or rec.get("gen") != gen:
                        return
                    rec["proc"] = None
                    rec["pid"] = None
                    rec["starting"] = False
                    rec["retrying"] = True
                    rec["graceUntil"] = until
                log(f"restart grace {username}: retry in {backoff}s (try {tries + 1}, until {_clock_label(until)})")
                if not interruptible_backoff(username, gen, backoff):
                    with LOCK:
                        _drop_slot_finalize_claimed_locked(username, gen)
                    return
                released = grace_release_reason(username, gen)
                if not released:
                    continue
            if released:
                # v6.48: same finalize as the grace deadline, just sooner
                set_last_error(username, f"stopped waiting for {username} to come back after {tries} tries — "
                                         f"{released}")
            elif grace_idx:
                set_last_error(username, f"stopped retrying {username} after {tries} tries over "
                                         f"{int(round((now - first_fail_at) / 60.0))} min — {err}")
            with LOCK:
                _drop_slot_finalize_claimed_locked(username, gen)
            log(f"gave up on {username} after {tries} attempts")
            return
        backoff = RETRY_BACKOFFS[attempt]
        attempt += 1
        with LOCK:
            rec = ACTIVE.get(username)
            if not rec or rec.get("gen") != gen:
                return
            rec["proc"] = None
            rec["pid"] = None
            rec["starting"] = False
            rec["retrying"] = True
            rec["attempt"] = attempt
        log(f"retry {username} in {backoff}s (attempt {attempt + 1}/{max_attempts})")
        if not interruptible_backoff(username, gen, backoff):
            with LOCK:
                _drop_slot_finalize_claimed_locked(username, gen)
            return

    with LOCK:
        _drop_slot_finalize_claimed_locked(username, gen)


def watch_and_resume(username, quality, gen, proc):
    """After establish: detect mid-stream exit/stall, keep segment, start new file while wanted.

    Gives up after MAX_MID_QUICK_FAILS consecutive establish failures (or sooner when
    stderr clearly says offline), so a closed recorder page cannot leave a forever-retrying
    supervisor after the broadcast ends. If the stream is still live, the HTML Auto-Rec
    poll can POST /api/record again.
    """
    resume_idx = 0
    consecutive_quick_fails = 0
    # v6.42: when the last segment ended; restart grace runs from here
    seg_ended_at = 0.0
    grace_ok = False
    grace_idx = 0
    with LOCK:
        rec0 = ACTIVE.get(username) or {}
        path0 = rec0.get("file") or ""
    last_size = file_size(path0)
    last_growth = time.time()
    ad_checked_at = 0.0  # v6.57
    ad_state = None
    ad_logged = False

    def in_grace():
        """v6.42: still inside the restart window for this ended segment?"""
        return grace_ok and time.time() < seg_ended_at + RESTART_GRACE_SECS

    def give_up_released(reason):
        """v6.48: page saw Helix offline long enough — finalize like a grace timeout."""
        mins = int(round((time.time() - seg_ended_at) / 60.0)) if seg_ended_at else 0
        give_up(
            f"stopped waiting for {username} to come back"
            + (f" after {mins} min" if mins else "")
            + f" — {reason}"
        )

    def grace_or_give_up(fails, last_err):
        """Out of normal retries: keep waiting through a restart, or give up. True = keep going."""
        nonlocal grace_ok
        released = grace_release_reason(username, gen)  # v6.48
        if released:
            give_up_released(released)
            return False
        if grace_ok:
            # re-check armed state (page may have turned Auto-Rec off meanwhile)
            grace_ok = restart_grace_applies(username)
        if in_grace():
            until = seg_ended_at + RESTART_GRACE_SECS
            set_last_error(username, grace_wait_msg(username, until, last_err))
            return True
        mins = int(round((time.time() - seg_ended_at) / 60.0)) if seg_ended_at else 0
        give_up(
            f"gave up after {fails} mid-resume fails"
            + (f" over {mins} min" if grace_idx and mins else "")
            + " — stream likely offline (Auto-Rec will restart if still live)"
            + (f" — {last_err}" if last_err else "")
        )
        return False

    def begin_mid_resume(err_msg):
        """Mark slot retrying after a finished segment; caller owns resume loop."""
        nonlocal seg_ended_at, grace_ok, grace_idx
        seg_ended_at = time.time()
        grace_idx = 0
        grace_ok = restart_grace_applies(username)  # outside LOCK
        set_last_error(username, err_msg)
        with LOCK:
            rec = ACTIVE.get(username)
            if not rec or rec.get("gen") != gen:
                return False
            # Prior file is finished — keep it for seamless join; clear active path.
            finished = rec.get("file") or ""
            append_finished_segment_locked(rec, finished)
            rec["file"] = ""
            rec["retrying"] = True
            rec["starting"] = False
            rec["proc"] = None
            rec["pid"] = None
            rec["supervised"] = True
            rec["resumes"] = int(rec.get("resumes") or 0) + 1
            rec["graceUntil"] = (seg_ended_at + RESTART_GRACE_SECS) if grace_ok else 0.0
            clear_grace_release_locked(rec)  # v6.48: fresh grace episode for this segment end
        return True

    def give_up(reason):
        set_last_error(username, reason)
        log(f"mid-resume give-up {username}: {reason}")
        terminate_proc(proc)
        with LOCK:
            rec = ACTIVE.get(username)
            if rec and rec.get("gen") == gen:
                segs = collect_session_segments_from_rec(rec)
                ACTIVE.pop(username, None)
                remember_session_segments(username, segs)

    while still_wanted(username, gen):
        code = proc.poll()
        if code is None:
            with LOCK:
                rec = ACTIVE.get(username)
                path = (rec.get("file") if rec else None) or ""
            sz = file_size(path)
            now = time.time()
            if sz > last_size:
                if ad_logged:
                    with LOCK:
                        _clear_ad_break_locked(username, gen)
                    if now - last_growth >= STALL_SECS:
                        AD_STATS["stallsAvoided"] += 1
                    log(f"ad break over: {username} — output resumed after {int(now - last_growth)} s")
                ad_logged = False
                ad_state = None
                last_size = sz
                last_growth = now
                # Growing is the best time to notice a nearly-full volume before
                # the next segment write fails opaquely.
                disk_err = disk_block_error()
                if disk_err:
                    give_up(disk_err + " — stopped mid-stream to avoid filling the disk")
                    return
                time.sleep(0.75)
                continue
            gap = now - last_growth
            if AD_PAUSE_MAX_SECS and gap >= min(15.0, STALL_SECS * 0.5) and now - ad_checked_at >= 3:
                # v6.57: a Twitch ad pauses output on purpose — read streamlink's log
                ad_checked_at = now
                ad_state = streamlink_ad_state(proc)
                if ad_state["inAd"]:
                    with LOCK:
                        fresh = _note_ad_break_locked(username, gen, ad_state, last_growth)
                    if fresh or not ad_logged:
                        ad_logged = True
                        log(f"ad break: {username} — Twitch ad"
                            + (f" ({ad_state['breakSecs']} s)" if ad_state.get("breakSecs") else "")
                            + ", streamlink paused output; not a stall (waiting up to "
                            + f"{ad_pause_allowance(ad_state, STALL_SECS)} s)")
                elif ad_logged:
                    with LOCK:
                        _clear_ad_break_locked(username, gen)
                    ad_logged = False
            limit = ad_pause_allowance(ad_state, STALL_SECS) if ad_state else STALL_SECS
            if gap < limit:
                time.sleep(0.75)
                continue
            in_ad = bool(ad_state and ad_state.get("inAd"))
            if in_ad:
                with LOCK:
                    _clear_ad_break_locked(username, gen)
            err = with_stderr(
                f"streamlink stalled (no file growth for {int(gap)}s"
                + (", longer than the Twitch ad break it reported" if in_ad else "")
                + ") — resuming",
                proc,
            )
            log(f"mid-stream stall: {username} size={sz}B — {err}")
            terminate_proc(proc)
            if not begin_mid_resume(err):
                return
            # Fall into shared resume loop below (same as exit path).
        else:
            # Finished segment stays on disk; clear ACTIVE proc and resume.
            err = with_stderr(
                f"streamlink exited mid-stream (code {code}) — resuming",
                proc,
            )
            log(f"mid-stream death: {username} (exit {code}) — {err}")
            close_stderr_file(proc)
            if not begin_mid_resume(err):
                return

        # Keep trying while wanted; stop after consecutive establish failures.
        while still_wanted(username, gen):
            if consecutive_quick_fails >= MAX_MID_QUICK_FAILS:
                backoff = grace_backoff(grace_idx)  # v6.42 restart grace
                grace_idx += 1
            else:
                backoff = mid_resume_backoff(resume_idx)
            log(f"mid-resume {username} in {backoff}s (resume #{resume_idx + 1})")
            if not interruptible_backoff(username, gen, backoff):
                break
            if not still_wanted(username, gen):
                break
            released = grace_release_reason(username, gen)  # v6.48: woke early on release
            if released:
                give_up_released(released)
                return

            with LOCK:
                rec = ACTIVE.get(username)
                if not rec or rec.get("gen") != gen:
                    return
                rec["starting"] = True
                rec["retrying"] = True
                rec["proc"] = None
                rec["pid"] = None

            disk_err = disk_block_error()
            if disk_err:
                give_up(disk_err + " — stopped mid-resume to avoid filling the disk")
                return

            try:
                cmd, out = build_cmd(username, quality)
                new_proc = spawn_streamlink(cmd)
            except OSError as e:
                err2 = f"failed to start streamlink (mid-resume): {e}"
                set_last_error(username, err2)
                log(err2)
                with LOCK:
                    rec = ACTIVE.get(username)
                    if rec and rec.get("gen") == gen:
                        rec["starting"] = False
                        rec["retrying"] = True
                resume_idx += 1
                consecutive_quick_fails += 1
                if consecutive_quick_fails >= MAX_MID_QUICK_FAILS:
                    if not grace_or_give_up(consecutive_quick_fails, err2):
                        return
                continue

            started = time.strftime("%Y-%m-%dT%H:%M:%S")
            with LOCK:
                rec = ACTIVE.get(username)
                if not rec or rec.get("gen") != gen or not rec.get("want", True):
                    terminate_proc(new_proc)
                    return
                rec["proc"] = new_proc
                rec["file"] = str(out)
                rec["startedAt"] = started
                rec["quality"] = quality
                rec["pid"] = new_proc.pid
                rec["starting"] = True
                rec["retrying"] = True

            ok, qerr = monitor_quick_fail(username, gen, new_proc, out)
            if not still_wanted(username, gen):
                terminate_proc(new_proc)
                break
            if ok:
                set_last_error(username, None)
                consecutive_quick_fails = 0
                with LOCK:
                    rec = ACTIVE.get(username)
                    if rec and rec.get("gen") == gen:
                        rec["starting"] = False
                        rec["retrying"] = False
                        rec["proc"] = new_proc
                        rec["file"] = str(out)
                        rec["pid"] = new_proc.pid
                        rec["supervised"] = True
                        rec["graceUntil"] = 0.0
                        clear_grace_release_locked(rec)  # v6.48: came back — keep recording
                        if not rec.get("sessionStartedAt"):
                            rec["sessionStartedAt"] = started
                log(f"recording {username} (segment resume) pid={new_proc.pid} -> {out}"
                    + (f" after {int(time.time() - seg_ended_at)}s restart wait" if grace_idx else ""))
                live_session_touch(username, gen)  # v6.53
                proc = new_proc
                resume_idx = 0
                grace_idx = 0
                last_size = file_size(out)
                last_growth = time.time()
                break  # back to outer watch loop

            terminate_proc(new_proc)
            failed_path = str(out)
            qerr = qerr or "streamlink quick-fail (mid-resume)"
            set_last_error(username, qerr)
            log(f"mid-resume quick-fail {username}: {qerr}")
            with LOCK:
                rec = ACTIVE.get(username)
                if rec and rec.get("gen") == gen:
                    rec["proc"] = None
                    rec["pid"] = None
                    rec["starting"] = False
                    rec["retrying"] = True
                    if (rec.get("file") or "") == failed_path:
                        rec["file"] = ""
            scrub_failed_output(failed_path)
            resume_idx += 1
            consecutive_quick_fails += 1
            # Soft stop: stderr says offline after 2 fails; hard stop at MAX.
            soft = looks_offline_err(qerr) and consecutive_quick_fails >= 2
            hard = consecutive_quick_fails >= MAX_MID_QUICK_FAILS
            if soft or hard:
                # v6.42: a restart looks exactly like "offline" for a minute or two
                if not grace_or_give_up(consecutive_quick_fails, qerr):
                    return
        else:
            # inner while exited without break → stop wanted false or gen mismatch
            break
        # If outer still_wanted is false, fall through to cleanup below

    # Stop / gen cancel: terminate and drop slot if still ours
    terminate_proc(proc)
    with LOCK:
        rec = ACTIVE.get(username)
        if rec and rec.get("gen") == gen:
            segs = collect_session_segments_from_rec(rec)
            ACTIVE.pop(username, None)
            remember_session_segments(username, segs)
    log(f"supervisor exit {username} gen={gen}")



def start_record(username, quality, started_by=None):
    sl = which_streamlink()
    if not sl:
        err = "streamlink not found — " + sl_install_hint()  # v6.66
        set_last_error(username, err)
        return {"ok": False, "error": err}
    quality = quality if quality in ("audio_only", "best") else "audio_only"
    disk_err = disk_block_error()
    if disk_err:
        set_last_error(username, disk_err)
        log(f"refuse record {username}: {disk_err}")
        return {"ok": False, "error": disk_err}
    by = (str(started_by).strip().lower() if started_by else "page") or "page"
    if by not in ("page", "helper"):
        by = "page"
    with LOCK:
        reap_locked()
        if username in ACTIVE:
            rec = ACTIVE[username]
            # Idempotent: already recording / starting / retrying — do not double-start
            return {
                "ok": True,
                "file": rec.get("file") or "",
                "pid": rec.get("pid"),
                "already": True,
                "retrying": bool(rec.get("retrying") or rec.get("starting")),
                "lastError": LAST_ERROR.get(username),
                "startedBy": rec.get("startedBy") or "page",
            }
        gen = GEN.get(username, 0) + 1
        GEN[username] = gen
        ACTIVE[username] = {
            "proc": None,
            "file": "",
            "startedAt": "",
            "sessionStartedAt": "",
            "quality": quality,
            "pid": None,
            "starting": True,
            "retrying": False,
            "want": True,
            "attempt": 0,
            "gen": gen,
            "supervised": False,
            "resumes": 0,
            "sessionSegments": [],
            "bps": 0.0,
            "peak": None,
            "level": None,
            "size_samples": [],
            "peak_at": 0.0,
            "peak_busy": False,
            "_bps_path": "",
            "startedBy": by,  # v6.49: "helper" when solo-watch started this
        }
    REC_DIR.mkdir(parents=True, exist_ok=True)
    try:  # v6.53: segments a crash/reboot cut off from this same broadcast join this session
        claimed = claim_orphan_segments(username)
    except Exception as e:
        claimed = []
        log(f"orphan claim failed for {username}: {e}")
    with LOCK:
        gen = ACTIVE[username]["gen"]
        if claimed:
            cur = ACTIVE[username].setdefault("sessionSegments", [])
            ACTIVE[username]["sessionSegments"] = [c for c in claimed if c not in cur] + cur
    if claimed:  # v6.54: re-note them under this run now, so a second crash before the new
        live_session_touch(username, gen)  # recording establishes can't lose them either
    t = threading.Thread(
        target=record_supervisor,
        args=(username, quality, gen),
        daemon=True,
        name=f"rec-{username}",
    )
    t.start()
    KEEP_AWAKE_WAKE.set()  # v6.40: hold sleep off right away
    return {
        "ok": True,
        "file": "",
        "pid": None,
        "retrying": True,
        "lastError": LAST_ERROR.get(username),
        "startedBy": by,
    }


def music_job_snapshot(job):
    """Public job fields for /api/health (and optional list)."""
    pct = job.get("progressPct")
    if pct is not None:
        try:
            pct = float(pct)
        except (TypeError, ValueError):
            pct = None
    return {
        "jobId": job.get("jobId"),
        "name": job.get("name"),
        "status": job.get("status") or "queued",
        "progress": job.get("progress") or "",
        "progressPct": pct,
        "error": job.get("error"),
        "outputName": job.get("outputName"),
        "vocalsName": job.get("vocalsName"),
        "redo": bool(job.get("redo")) if job.get("redo") is not None else None,
        "startedAt": job.get("startedAt"),
        "quality": job.get("quality"),  # v6.45 fast | better
        "qualityNote": job.get("qualityNote"),
        # v6.35: Drive / link jobs (absent keys = native History/Auto Music job)
        **_drive_job_extra(job),
    }


def _drive_job_extra(job):
    if job.get("source") not in ("drive", "link", "pipeline", "split"):
        return {}
    return {
        "segments": job.get("segments"),
        "base": job.get("base"),
        "partsCount": job.get("partsCount"),
        "partSecs": job.get("partSecs"),
        "deliveryStatus": job.get("deliveryStatus"),
        "musicName": job.get("musicName"),
        "source": job.get("source"),
        "displayName": job.get("displayName"),
        "srcPath": job.get("srcPath"),
        "fileId": job.get("fileId"),
        "outputPath": job.get("outputPath"),
        "outputUrl": job.get("outputUrl"),
        "outMode": job.get("outMode"),
        "phase": job.get("phase"),
        "info": job.get("info"),
        "leadingSilence": job.get("leadingSilence"),
        "keepSource": bool(job.get("keepSource")),
        "keptSourceName": job.get("keptSourceName"),
        "already": bool(job.get("already")),
        "finishedAt": job.get("finishedAt"),
    }


def music_jobs_for_health():
    """Queued/running jobs plus recently finished done/error (~15 min). Prunes older finished."""
    now = time.time()
    out = []
    dead = []
    with MUSIC_JOBS_LOCK:
        for jid, job in MUSIC_JOBS.items():
            st = job.get("status") or ""
            if st in ("done", "error", "cancelled"):
                finished_at = float(job.get("finishedAt") or 0.0)
                if finished_at and (now - finished_at) > MUSIC_JOB_KEEP_FINISHED_SECS:
                    dead.append(jid)
                    continue
            out.append(music_job_snapshot(job))
        for jid in dead:
            MUSIC_JOBS.pop(jid, None)
    return out


def music_demucs_queue_info():
    """Counts for UI: how many Music only jobs are running vs waiting on the demucs slot."""
    running = 0
    waiting = 0
    with MUSIC_JOBS_LOCK:
        for job in MUSIC_JOBS.values():
            st = job.get("status") or ""
            if st == "running":
                running += 1
            elif st == "queued":
                waiting += 1
    return {
        "maxConcurrent": DEMUCS_MAX_CONCURRENT,
        "running": running,
        "waiting": waiting,
    }


def disk_file_version():
    """Read INSTALL_DIR / VERSION (first line strip). Empty if missing/unreadable."""
    try:
        p = INSTALL_DIR / "VERSION"
        if p.is_file():
            return p.read_text(encoding="utf-8").strip().splitlines()[0].strip()
    except OSError:
        pass
    return ""


def local_helper_version():
    """Prefer in-process HELPER_VERSION (running process); fall back to disk VERSION."""
    ver = str(HELPER_VERSION or "").strip()
    if ver:
        return ver
    return disk_file_version()


def pending_restart_needed():
    """True when disk VERSION is non-empty and differs from running HELPER_VERSION.

    Signals that apply_update wrote new files while this old process is still alive.
    """
    disk = disk_file_version()
    if not disk:
        return False
    running = str(HELPER_VERSION or "").strip()
    return bool(running) and disk != running


def music_jobs_busy():
    """True if any demucs Music only job is queued or running."""
    info = music_demucs_queue_info()
    if DELIVERY_STATE.get("busy"):  # v6.36: mid-copy into Drive
        return True
    return (int(info.get("running") or 0) > 0) or (int(info.get("waiting") or 0) > 0)


def schedule_graceful_restart(reason="manual"):
    """Respond to the client first; after ~0.8s replace this process via os.execv."""

    def _restart():
        try:
            time.sleep(0.8)
            script = Path(__file__).resolve()
            os.chdir(str(INSTALL_DIR))
            argv = [sys.executable, str(script)] + list(sys.argv[1:])
            log(f"restarting helper ({reason}): execv {argv!r}")
            keep_awake_release()  # v6.40: don't leave an orphan caffeinate behind
            os.execv(sys.executable, argv)
        except Exception as e:
            log(f"restart exec failed ({reason}): {e}")
            os._exit(1)

    t = threading.Thread(target=_restart, daemon=True, name="helper-restart")
    t.start()
    log(f"scheduled graceful restart in ~0.8s ({reason})")


def restart_helper(force=False):
    """POST /api/restart. Refuse when ACTIVE or demucs busy unless force:true."""
    with LOCK:
        reap_locked()
        active = list(ACTIVE.keys())
    disk_ver = disk_file_version()
    if active and not force:
        return (
            {
                "ok": False,
                "error": "active recordings",
                "active": active,
                "pendingRestart": True,
                "version": HELPER_VERSION,
                "diskVersion": disk_ver,
            },
            409,
        )
    if music_jobs_busy() and not force:
        return (
            {
                "ok": False,
                "error": "music jobs running",
                "musicDemucsQueue": music_demucs_queue_info(),
                "pendingRestart": True,
                "version": HELPER_VERSION,
                "diskVersion": disk_ver,
            },
            409,
        )
    reason = "force" if force else "api"
    schedule_graceful_restart(reason=reason)
    return (
        {
            "ok": True,
            "restarting": True,
            "version": HELPER_VERSION,
            "diskVersion": disk_ver,
            "note": "Helper restarting shortly — expect a brief disconnect, then reconnect.",
        },
        200,
    )


def maybe_auto_restart_idle():
    """If disk VERSION != running and idle, schedule one graceful restart (health path)."""
    global _auto_restart_scheduled
    if _auto_restart_scheduled:
        return
    if not pending_restart_needed():
        return
    # v6.43: same busy rules as the unattended updater (recording incl. restart-grace wait,
    # Demucs/split queue, Drive copies + queued originals, seamless joins, uploads) and only
    # after the helper has been idle for AUTO_UPDATE_IDLE_SECS (after-stream steps can queue).
    busy = update_busy_reason()
    if busy:
        _auto_update_set(waitingFor=busy)
        return
    if not update_idle_settled():
        _auto_update_set(waitingFor="just finished work — waiting a few idle minutes")
        return
    disk = disk_file_version()
    if os.environ.get("TWITCH_RECORDER_RESTARTED_FOR") == disk:
        # v6.43: we already restarted once for this disk VERSION and still don't match
        # (VERSION file out of step with the script) — don't loop restarting.
        _auto_restart_scheduled = True
        log(f"auto-restart skipped: already restarted for disk v{disk} but running v{HELPER_VERSION} "
            "(VERSION file doesn't match the helper script)")
        _auto_update_set(lastError=f"VERSION file says {disk} but the helper script is {HELPER_VERSION}")
        return
    os.environ["TWITCH_RECORDER_RESTARTED_FOR"] = disk  # survives execv into the new process
    _auto_restart_scheduled = True
    _auto_update_set(state="restarting", waitingFor=None)
    log(
        "auto-restart scheduled (idle-after-update): "
        f"disk v{disk_file_version()} != running v{HELPER_VERSION}"
    )
    schedule_graceful_restart(reason="idle-after-update")


def _parse_version_tuple(s):
    """Best-effort numeric tuple for compare (6.25 -> (6, 25))."""
    import re as _re
    parts = _re.findall(r"\d+", str(s or ""))
    if not parts:
        return (0,)
    try:
        return tuple(int(x) for x in parts)
    except ValueError:
        return (0,)


def fetch_url_text(url, timeout=12):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": f"TwitchAutoRecorder/{HELPER_VERSION}"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return raw.decode("utf-8", errors="replace")


def fetch_url_bytes(url, timeout=30):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": f"TwitchAutoRecorder/{HELPER_VERSION}"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def fetch_remote_version():
    """Fetch remote VERSION; optionally parse HELPER_VERSION from server script."""
    ver = ""
    try:
        ver = fetch_url_text(UPDATE_RAW_BASE + "VERSION", timeout=12).strip().splitlines()[0].strip()
    except Exception as e:
        log(f"update check VERSION fetch failed: {e}")
    if not ver:
        try:
            py = fetch_url_text(UPDATE_RAW_BASE + "twitch-recorder-server.py", timeout=20)
            import re as _re
            m = _re.search(r'HELPER_VERSION\s*=\s*["\']([^"\']+)["\']', py)
            if m:
                ver = m.group(1).strip()
        except Exception as e:
            log(f"update check HELPER_VERSION parse failed: {e}")
            raise
    if not ver:
        raise RuntimeError("could not determine remote version")
    return ver


def check_update():
    local = local_helper_version()
    try:
        remote = fetch_remote_version()
    except Exception as e:
        return {
            "ok": False,
            "error": str(e),
            "localVersion": local,
            "remoteVersion": None,
            "updateAvailable": False,
            "repo": UPDATE_REPO,
            "rawBase": UPDATE_RAW_BASE,
        }
    available = _parse_version_tuple(remote) > _parse_version_tuple(local)
    out = {
        "ok": True,
        "localVersion": local,
        "remoteVersion": remote,
        "updateAvailable": available,
        "repo": UPDATE_REPO,
        "rawBase": UPDATE_RAW_BASE,
    }
    if available:
        out["files"] = list(UPDATE_FILES)
    return out


def atomic_write_bytes(dest: Path, data: bytes):
    """Write via temp file in same dir then os.replace (atomic on same volume)."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=dest.name + ".",
        suffix=".tmp",
        dir=str(dest.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(dest))
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


UPDATE_BACKUP_DIRNAME = ".update-backup"  # v6.43: previous install kept here (one generation)
UPDATE_SELFTEST_TIMEOUT = 45


def _validate_update_blobs(blobs, remote):
    """v6.43: refuse a download that would leave a broken helper. Returns the new version."""
    import re as _re
    py = blobs.get("twitch-recorder-server.py") or b""
    html = blobs.get(HTML_NAME) or b""
    ver_raw = (blobs.get("VERSION") or b"").decode("utf-8", errors="replace").strip()
    ver_file = ver_raw.splitlines()[0].strip() if ver_raw else ""
    if len(py) < 20000:
        raise RuntimeError(f"downloaded helper looks truncated ({len(py)} bytes) — not installed")
    try:
        compile(py, "twitch-recorder-server.py", "exec")
    except SyntaxError as e:
        raise RuntimeError(f"downloaded helper has a syntax error (line {e.lineno}: {e.msg}) — not installed")
    m = _re.search(rb'HELPER_VERSION\s*=\s*["\']([^"\']+)["\']', py)
    if not m:
        raise RuntimeError("downloaded helper has no HELPER_VERSION — not installed")
    py_ver = m.group(1).decode("utf-8", errors="replace").strip()
    if not ver_file:
        raise RuntimeError("downloaded VERSION file is empty — not installed")
    if py_ver != ver_file:
        # would make the helper think a restart is pending forever (disk != running)
        raise RuntimeError(f"downloaded files disagree (VERSION {ver_file} vs helper {py_ver}) — not installed")
    if remote and _parse_version_tuple(ver_file) != _parse_version_tuple(remote):
        raise RuntimeError(f"GitHub changed while downloading (VERSION {remote} then {ver_file}) — try again")
    if len(html) < 20000 or b"</html>" not in html[-4096:].lower():
        raise RuntimeError(f"downloaded {HTML_NAME} looks truncated ({len(html)} bytes) — not installed")
    return ver_file


def _selftest_downloaded_helper(py_bytes):
    """v6.43: run the downloaded helper with --self-test in a temp dir (no port, no threads,
    temp recordings dir) to catch import-time / basic runtime errors before swapping.
    Skipped for scripts that don't know --self-test (older than 6.43). Returns note string."""
    if b"--self-test" not in py_bytes:
        return "self-test skipped (downloaded helper predates --self-test)"
    tmp = Path(tempfile.mkdtemp(prefix="tar-update-selftest-"))
    try:
        script = tmp / "twitch-recorder-server.py"
        script.write_bytes(py_bytes)
        rec = tmp / "rec"
        rec.mkdir()
        env = dict(os.environ)
        env["TWITCH_RECORDER_REC_DIR"] = str(rec)
        env["TWITCH_RECORDER_PORT"] = "0"
        env["TWITCH_RECORDER_KEEP_AWAKE"] = "0"
        try:
            r = subprocess.run([sys.executable, str(script), "--self-test"], cwd=str(tmp), env=env,
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=UPDATE_SELFTEST_TIMEOUT,
                               creationflags=(getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0))
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"downloaded helper self-test hung (> {UPDATE_SELFTEST_TIMEOUT}s) — not installed")
        out = (r.stdout or b"").decode("utf-8", errors="replace")
        err = (r.stderr or b"").decode("utf-8", errors="replace").strip()
        if r.returncode != 0 or '"selfTest": "ok"' not in out:
            tail = (err or out).strip().splitlines()[-1:] or ["no output"]
            raise RuntimeError(f"downloaded helper failed its self-test (exit {r.returncode}: {tail[0][:200]}) — not installed")
        return "self-test ok"
    finally:
        shutil.rmtree(str(tmp), ignore_errors=True)


def _backup_install_files():
    """v6.43: copy the current UPDATE_FILES into INSTALL_DIR/.update-backup/ (replaces older backup)."""
    bdir = INSTALL_DIR / UPDATE_BACKUP_DIRNAME
    bdir.mkdir(parents=True, exist_ok=True)
    saved = []
    for name in UPDATE_FILES:
        src = INSTALL_DIR / name
        if src.is_file():
            atomic_write_bytes(bdir / name, src.read_bytes())
            saved.append(name)
    try:
        (bdir / "BACKUP-INFO.txt").write_text(
            f"Files from helper v{local_helper_version()} saved {time.strftime('%Y-%m-%d %H:%M:%S')} before an update.\n"
            "To roll back: stop the helper, copy these files back next to twitch-recorder-server.py, start it again.\n",
            encoding="utf-8")
    except OSError:
        pass
    return bdir, saved


def apply_update(source="manual"):
    """Download UPDATE_FILES into INSTALL_DIR. Never self-kill; always needsRestart.

    v6.43: download everything first, validate (compile + versions agree + html complete +
    --self-test of the new helper), back up the current files, then swap them in; if a write
    fails midway the backup is restored so the install dir never holds a half update.
    """
    local = local_helper_version()
    try:
        remote = fetch_remote_version()
    except Exception as e:
        return {
            "ok": False,
            "error": f"version check failed: {e}",
            "localVersion": local,
            "restarted": False,
            "needsRestart": False,
        }

    written = []
    blobs = {}
    try:
        for name in UPDATE_FILES:
            url = UPDATE_RAW_BASE + name
            data = fetch_url_bytes(url, timeout=45)
            if not data:
                raise RuntimeError(f"empty download: {name}")
            blobs[name] = data
        new_ver = _validate_update_blobs(blobs, remote)
        st_note = _selftest_downloaded_helper(blobs["twitch-recorder-server.py"])
        log(f"update v{new_ver} ({source}) downloaded + checked: {st_note}")
    except Exception as e:
        log(f"update ({source}) not installed: {e}")
        return {
            "ok": False,
            "error": str(e),
            "localVersion": local,
            "remoteVersion": remote,
            "written": written,
            "restarted": False,
            "needsRestart": False,
        }
    try:
        bdir, saved = _backup_install_files()
    except Exception as e:
        log(f"update ({source}) not installed — could not back up current files: {e}")
        return {"ok": False, "error": f"could not back up current files: {e}", "localVersion": local,
                "remoteVersion": remote, "written": [], "restarted": False, "needsRestart": False}
    try:
        # VERSION last: pendingRestart only flips once every other file is in place
        for name in sorted(UPDATE_FILES, key=lambda n: n == "VERSION"):
            dest = INSTALL_DIR / name
            atomic_write_bytes(dest, blobs[name])
            written.append(name)
            log(f"update wrote {dest} ({len(blobs[name])} bytes)")
    except Exception as e:
        restored = []
        for name in written:
            try:
                b = bdir / name
                if b.is_file():
                    atomic_write_bytes(INSTALL_DIR / name, b.read_bytes())
                    restored.append(name)
            except Exception as e2:
                log(f"update rollback of {name} failed: {e2}")
        log(f"update ({source}) write failed ({e}); restored {restored or 'nothing'} from {bdir}")
        return {
            "ok": False,
            "error": f"{e} (previous files restored)",
            "localVersion": local,
            "remoteVersion": remote,
            "written": [],
            "restarted": False,
            "needsRestart": False,
        }

    with LOCK:
        reap_locked()
        active = list(ACTIVE.keys())

    note = (
        "Update files written. Helper auto-restarts when no recordings / Music jobs "
        "are active, or use Restart helper / POST /api/restart. Then hard-refresh "
        "the recorder page."
    )
    if active:
        note = (
            f"Update written while recording {', '.join(active)} — process left running. "
            "Helper will auto-restart when recordings finish (and no Music jobs), "
            "or use Restart helper / POST /api/restart. Then hard-refresh the page."
        )
    _auto_update_set(lastAppliedAt=time.time(), lastAppliedVersion=remote, lastAppliedSource=source,
                     backupDir=str(bdir))
    STATUS_FILE_WAKE.set()

    return {
        "ok": True,
        "version": remote,
        "localVersion": local,
        "remoteVersion": remote,
        "written": written,
        "installDir": str(INSTALL_DIR),
        "backupDir": str(bdir),
        "active": active,
        "restarted": False,
        "needsRestart": True,
        "note": note,
    }


# ─── v6.43: HELPER UPDATES ITSELF UNATTENDED WHEN IDLE ───────────────
# Every release used to need someone to click Check for updates → Install update in the page,
# so a helper on a computer nobody looked at (Silver Bullet sat on 6.36) missed fixes. Now a
# background loop checks GitHub ~2 min after start and then every ~3 h; when a newer version is
# out and the "autoUpdate" pref is on (default) it waits until nothing is busy (see
# update_busy_reason) plus a few idle minutes, installs it through apply_update (validated,
# backed up) and restarts through the v6.32 deferred-safe restart. Never during a recording,
# a stream-restart grace wait, Demucs/split jobs, Drive copies or seamless joins.
def _env_secs(name, default, lo):
    try:
        return max(lo, float(os.environ.get(name) or default))
    except ValueError:
        return float(default)


AUTO_UPDATE_ENV_OFF = (os.environ.get("TWITCH_RECORDER_AUTO_UPDATE") or "").strip().lower() in (
    "0", "off", "false", "no")
AUTO_UPDATE_FIRST_SECS = _env_secs("TWITCH_RECORDER_AUTO_UPDATE_FIRST_SECS", 120, 1)
AUTO_UPDATE_EVERY_SECS = _env_secs("TWITCH_RECORDER_AUTO_UPDATE_SECS", 3 * 3600, 60)
AUTO_UPDATE_RETRY_SECS = _env_secs("TWITCH_RECORDER_AUTO_UPDATE_RETRY_SECS", 1800, 30)
AUTO_UPDATE_BUSY_SECS = _env_secs("TWITCH_RECORDER_AUTO_UPDATE_BUSY_SECS", 60, 1)
AUTO_UPDATE_IDLE_SECS = _env_secs("TWITCH_RECORDER_AUTO_UPDATE_IDLE_SECS", 300, 0)
AUTO_UPDATE_WAKE = threading.Event()
AUTO_UPDATE_LOCK = threading.Lock()
AUTO_UPDATE = {
    "state": "starting", "lastCheckAt": 0.0, "lastCheckSource": None, "lastResult": None,
    "lastError": None, "remoteVersion": None, "updateAvailable": False, "waitingFor": None,
    "nextCheckAt": 0.0, "lastAppliedAt": 0.0, "lastAppliedVersion": None, "lastAppliedSource": None,
    "backupDir": None, "lastBusyAt": 0.0, "checkNow": False,
    "noticedOutdatedVersion": None,  # v6.70: last remote logged while auto-update off
}
UPLOADS_INFLIGHT = [0]  # v6.43: POST /api/music-only-upload bodies being received


def _auto_update_set(**kw):
    with AUTO_UPDATE_LOCK:
        AUTO_UPDATE.update(kw)


def auto_update_enabled():
    if AUTO_UPDATE_ENV_OFF:
        return False
    with PIPELINE_LOCK:
        return PIPELINE.get("autoUpdate", True) is not False


def update_busy_reason():
    """Plain-English reason the helper must NOT install/restart right now, or None when idle.

    Reuses the v6.40 keep-awake busy check (recording incl. the v6.42 restart-grace wait — those
    stay in ACTIVE — Demucs/split queue, Drive copy in flight, seamless joins) and adds originals
    queued for Drive and uploads still arriving."""
    reason = _keep_awake_busy_reason()
    if not reason:
        with PIPELINE_LOCK:
            if any((d.get("status") in ("queued", "sending"))
                   for d in (PIPELINE.get("originals") or {}).values()):
                reason = "originals queued for Google Drive"
            elif any(d.get("status") == "sending" for d in PIPELINE["deliveries"].values()):
                reason = "sending to Google Drive"
    if not reason and UPLOADS_INFLIGHT[0] > 0:
        reason = "receiving an upload"
    if not reason and SL_UPGRADING.is_set():  # v6.55
        reason = "updating streamlink"
    if not reason and FF_SETUP_BUSY.is_set():  # v6.66
        reason = "setting up ffmpeg"
    if reason:
        _auto_update_set(lastBusyAt=time.time())
    return reason


def update_idle_settled(now=None):
    """True once nothing has been busy for AUTO_UPDATE_IDLE_SECS (after-stream steps can queue)."""
    now = time.time() if now is None else now
    with AUTO_UPDATE_LOCK:
        last = float(AUTO_UPDATE.get("lastBusyAt") or 0.0)
    with KEEP_AWAKE_LOCK:  # keep-awake loop samples busy every ~15 s even when we don't
        last = max(last, float(KEEP_AWAKE.get("lastBusyAt") or 0.0))
    return (now - last) >= AUTO_UPDATE_IDLE_SECS


def note_update_check(res, source):
    """Remember the outcome of any GitHub check (manual or unattended) for health/status."""
    now = time.time()
    ok = bool(res.get("ok"))
    with AUTO_UPDATE_LOCK:
        AUTO_UPDATE["lastCheckAt"] = now
        AUTO_UPDATE["lastCheckSource"] = source
        if ok:
            AUTO_UPDATE["remoteVersion"] = res.get("remoteVersion")
            AUTO_UPDATE["updateAvailable"] = bool(res.get("updateAvailable"))
            AUTO_UPDATE["lastResult"] = (f"v{res.get('remoteVersion')} available" if res.get("updateAvailable")
                                         else f"up to date (GitHub v{res.get('remoteVersion')})")
            AUTO_UPDATE["lastError"] = None
        else:
            AUTO_UPDATE["lastResult"] = "check failed"
            AUTO_UPDATE["lastError"] = f"update check failed: {res.get('error') or 'unknown'}"
    STATUS_FILE_WAKE.set()


def auto_update_tick(now=None):
    """One step of the unattended updater. Returns seconds until the next step.

    v6.70: when auto-update is OFF (pref or TWITCH_RECORDER_AUTO_UPDATE=0), still run the periodic
    GitHub version check on the same cadence and set state to "outdated-manual" when a newer
    version is available — never call apply_update from that path (Install update on the page).
    """
    now = time.time() if now is None else now
    # 1) files already on disk (manual install while busy, or our own apply) → restart when idle.
    #    Runs even with the pref off: same as the v6.32 health-path auto-restart, but works with
    #    the page closed.
    if pending_restart_needed():
        _auto_update_set(state="restart-pending")
        maybe_auto_restart_idle()
        return AUTO_UPDATE_BUSY_SECS
    enabled = auto_update_enabled()
    with AUTO_UPDATE_LOCK:
        last = float(AUTO_UPDATE.get("lastCheckAt") or 0.0)
        had_err = bool(AUTO_UPDATE.get("lastError")) and AUTO_UPDATE.get("lastResult") == "check failed"
        force = bool(AUTO_UPDATE.get("checkNow"))
        AUTO_UPDATE["checkNow"] = False
        available = bool(AUTO_UPDATE.get("updateAvailable"))
        remote = AUTO_UPDATE.get("remoteVersion")
    due_every = AUTO_UPDATE_RETRY_SECS if had_err else AUTO_UPDATE_EVERY_SECS
    if force or not last or now - last >= due_every or (
            available and _parse_version_tuple(remote) <= _parse_version_tuple(local_helper_version())):
        _auto_update_set(state="checking")
        res = check_update()
        note_update_check(res, "auto")
        if not res.get("ok"):
            log(f"auto-update: GitHub check failed ({res.get('error')}); retry in {int(AUTO_UPDATE_RETRY_SECS // 60)} min")
            _auto_update_set(state="error", waitingFor=None, nextCheckAt=now + AUTO_UPDATE_RETRY_SECS)
            return AUTO_UPDATE_RETRY_SECS
        available = bool(res.get("updateAvailable"))
        remote = res.get("remoteVersion")
        last = now
        if not available and enabled:
            log(f"auto-update: up to date (v{local_helper_version()}, GitHub v{remote})")
    # v6.70: off still checks; surface outdated-manual; NEVER install
    if not enabled:
        next_at = (last or now) + AUTO_UPDATE_EVERY_SECS
        if available:
            with AUTO_UPDATE_LOCK:
                noticed = AUTO_UPDATE.get("noticedOutdatedVersion")
            if noticed != remote:
                log(f"auto-update: off — v{remote} available (install from the page)")
                _auto_update_set(noticedOutdatedVersion=remote)
            _auto_update_set(state="outdated-manual", waitingFor=None, nextCheckAt=next_at)
            STATUS_FILE_WAKE.set()
        else:
            _auto_update_set(state="off", waitingFor=None, noticedOutdatedVersion=None, nextCheckAt=next_at)
        return max(1.0, next_at - now)
    if not available:
        _auto_update_set(state="up-to-date", waitingFor=None, nextCheckAt=last + AUTO_UPDATE_EVERY_SECS)
        return max(1.0, last + AUTO_UPDATE_EVERY_SECS - now)
    busy = update_busy_reason()
    if busy or not update_idle_settled(now):
        why = busy or "just finished work — waiting a few idle minutes"
        with AUTO_UPDATE_LOCK:
            prev = AUTO_UPDATE.get("waitingFor")
        if prev != why:
            log(f"auto-update: v{remote} available — waiting until idle ({why})")
        _auto_update_set(state="waiting-idle", waitingFor=why, nextCheckAt=last + AUTO_UPDATE_EVERY_SECS)
        return AUTO_UPDATE_BUSY_SECS
    log(f"auto-update: installing v{remote} (running v{HELPER_VERSION}, helper idle)")
    _auto_update_set(state="installing", waitingFor=None)
    res = apply_update(source="auto")
    if not res.get("ok"):
        err = res.get("error") or "unknown"
        log(f"auto-update: install of v{remote} failed — {err}; helper keeps running v{HELPER_VERSION}; "
            f"retry in {int(AUTO_UPDATE_RETRY_SECS // 60)} min")
        _auto_update_set(state="error", lastError=f"install failed: {err}", lastResult="install failed",
                         nextCheckAt=now + AUTO_UPDATE_RETRY_SECS)
        STATUS_FILE_WAKE.set()
        return AUTO_UPDATE_RETRY_SECS
    log(f"auto-update: v{remote} installed into {INSTALL_DIR} (backup in {res.get('backupDir')}); restarting when idle")
    _auto_update_set(state="restart-pending", lastResult=f"v{remote} installed", lastError=None,
                     updateAvailable=False)
    maybe_auto_restart_idle()
    return AUTO_UPDATE_BUSY_SECS


def auto_update_loop():
    AUTO_UPDATE_WAKE.wait(AUTO_UPDATE_FIRST_SECS)
    AUTO_UPDATE_WAKE.clear()
    while True:
        wait = AUTO_UPDATE_EVERY_SECS
        try:
            wait = auto_update_tick()
        except Exception as e:
            log(f"auto-update loop error: {e}")
            _auto_update_set(state="error", lastError=f"auto-update error: {e}")
            wait = AUTO_UPDATE_RETRY_SECS
        AUTO_UPDATE_WAKE.wait(max(1.0, float(wait)))
        AUTO_UPDATE_WAKE.clear()


def auto_update_snapshot():
    with AUTO_UPDATE_LOCK:
        a = dict(AUTO_UPDATE)
    pend = pending_restart_needed()
    return {
        "enabled": auto_update_enabled(),
        "envDisabled": AUTO_UPDATE_ENV_OFF,
        "state": ("restart-pending" if pend and a.get("state") not in ("restarting",) else a.get("state")),
        "lastCheckAt": a.get("lastCheckAt") or None,
        "lastCheckSource": a.get("lastCheckSource"),
        "lastResult": a.get("lastResult"),
        "lastError": a.get("lastError"),
        "remoteVersion": a.get("remoteVersion"),
        "updateAvailable": bool(a.get("updateAvailable")),
        "waitingFor": a.get("waitingFor"),
        "nextCheckAt": a.get("nextCheckAt") or None,
        "lastAppliedAt": a.get("lastAppliedAt") or None,
        "lastAppliedVersion": a.get("lastAppliedVersion"),
        "backupDir": a.get("backupDir"),
        "pendingRestart": pend,
        "runningVersion": HELPER_VERSION,
        "diskVersion": disk_file_version(),
        "intervalSecs": int(AUTO_UPDATE_EVERY_SECS),
        "idleSecs": int(AUTO_UPDATE_IDLE_SECS),
    }


def api_update_auto(body):
    """POST /api/update/auto {enabled?: bool, checkNow?: bool} → snapshot."""
    body = body if isinstance(body, dict) else {}
    if "enabled" in body:
        on = bool(body.get("enabled"))
        with PIPELINE_LOCK:
            PIPELINE["autoUpdate"] = on
        _pipeline_save()
        log(f"auto-update pref: {'on' if on else 'off'}")
        STATUS_FILE_WAKE.set()
    if body.get("checkNow"):
        _auto_update_set(checkNow=True)
    AUTO_UPDATE_WAKE.set()
    return {"ok": True, "autoUpdate": auto_update_snapshot()}, 200


import re  # v6.55

# ─── v6.55: KEEP STREAMLINK CURRENT ──────────────────────────────────
# Twitch changes its site/API every few months and older streamlink releases then stop finding
# the stream ("No playable streams found", 403s, integrity errors) — every recording attempt fails
# even though the stream is live, and nothing on a computer nobody looks at says why. The helper
# now checks the installed streamlink against PyPI (a few minutes after start, then every ~12 h)
# and, when it was installed with pip (venv, user or system site), upgrades it to the newest
# release that this computer's Python can run — only when nothing is recording / processing /
# sending, same idle rules as the v6.43 helper auto-update. After the upgrade it checks that
# `streamlink --version` reports the new version, that the Twitch plugin still handles twitch.tv
# URLs and that every command-line option the recorder uses still exists; if not, it puts the
# previous version back. Homebrew / pipx / Windows-installer copies are never touched — the
# helper just says how to update them. When the newest streamlink needs a newer Python than the
# computer has (e.g. macOS Command Line Tools Python 3.9 can't run streamlink 8), that is said
# too. A recording that starts while an upgrade is running waits for it (≤ 4 min).
SL_UPDATE_ENV_OFF = (os.environ.get("TWITCH_RECORDER_STREAMLINK_UPDATE") or "").strip().lower() in (
    "0", "off", "false", "no")
SL_UPDATE_FIRST_SECS = _env_secs("TWITCH_RECORDER_STREAMLINK_UPDATE_FIRST_SECS", 240, 1)
SL_UPDATE_EVERY_SECS = _env_secs("TWITCH_RECORDER_STREAMLINK_UPDATE_SECS", 12 * 3600, 60)
SL_UPDATE_RETRY_SECS = _env_secs("TWITCH_RECORDER_STREAMLINK_UPDATE_RETRY_SECS", 3600, 5)
SL_UPDATE_MAX_FAILS = 3  # per target version; then wait for a newer release (or a manual "check now")
SL_PYPI_URL = os.environ.get("TWITCH_RECORDER_STREAMLINK_PYPI_URL") or "https://pypi.org/pypi/streamlink/json"
SL_REQUIRED_OPTS = ("--output", "--force", "--ffmpeg-fout", "--json", "--loglevel")  # build_cmd + live probe
SL_UPDATE_WAKE = threading.Event()
SL_UPDATE_LOCK = threading.Lock()
SL_UPGRADING = threading.Event()  # set while pip is replacing streamlink
SL_UPDATE = {
    "state": "starting", "installed": None, "kind": None, "python": None, "pythonVersion": None,
    "latest": None, "latestCompatible": None, "latestRequiresPython": None, "installedReleasedAt": None,
    "lastCheckAt": 0.0, "lastResult": None, "lastError": None, "hint": None, "waitingFor": None,
    "nextCheckAt": 0.0, "lastUpgradeAt": 0.0, "lastUpgradeFrom": None, "lastUpgradeTo": None,
    "fails": {}, "checkNow": False,
}


def _sl_set(**kw):
    with SL_UPDATE_LOCK:
        SL_UPDATE.update(kw)


def streamlink_update_enabled():
    if SL_UPDATE_ENV_OFF:
        return False
    with PIPELINE_LOCK:
        return PIPELINE.get("streamlinkUpdate", True) is not False


def _sl_run(cmd, timeout=60, extra_env=None):
    """subprocess.run, UTF-8 safe (v6.51), no console window on Windows. Returns (rc, out)."""
    kw = {"capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace",
          "timeout": timeout, "stdin": subprocess.DEVNULL}
    env = os.environ.copy()
    env["PYTHONWARNINGS"] = "ignore"
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    if extra_env:
        env.update(extra_env)
    kw["env"] = env
    if os.name == "nt" and getattr(subprocess, "CREATE_NO_WINDOW", 0):
        kw["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        r = subprocess.run(cmd, **kw)
    except subprocess.TimeoutExpired:
        return 124, "timed out"
    except OSError as e:
        return 127, str(e)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def _sl_vtuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v or ""))) or (0,)


def streamlink_cli_version(sl=None):
    sl = sl or which_streamlink()
    if not sl:
        return None
    rc, out = _sl_run([sl, "--version"], timeout=45)
    m = re.search(r"streamlink\s+v?(\d+(?:\.\d+)+)", out or "", re.I)
    return m.group(1) if (rc == 0 and m) else None


def _sl_python_candidates(sl):
    cands = []
    try:
        p = Path(sl)
        if os.name == "nt":
            cands += [p.parent / "python.exe", p.parent.parent / "python.exe"]
        else:
            with open(p, "rb") as fh:
                first = fh.readline(400)
            if first.startswith(b"#!"):
                parts = first[2:].decode("utf-8", "replace").strip().split()
                if parts:
                    if os.path.basename(parts[0]) == "env" and len(parts) > 1:
                        w = shutil.which(parts[1])
                        if w:
                            cands.append(Path(w))
                    else:
                        cands.append(Path(parts[0]))
    except OSError:
        pass
    if sys.executable:
        cands.append(Path(sys.executable))
    seen, out = set(), []
    for c in cands:
        try:
            k = str(c)
            if k not in seen and c.is_file():
                seen.add(k)
                out.append(k)
        except OSError:
            continue
    return out


_SL_PROBE = ("import sys,site\nimport streamlink\n"
             "print('V='+streamlink.__version__)\nprint('F='+streamlink.__file__)\n"
             "print('P=%d.%d.%d'%tuple(sys.version_info[:3]))\n"
             "print('U='+(site.getusersitepackages() if hasattr(site,'getusersitepackages') else ''))\n")


def _sl_manual_hint(kind):
    return {
        "homebrew": "installed with Homebrew — update it with: brew upgrade streamlink",
        "pipx": "installed with pipx — update it with: pipx upgrade streamlink",
        "installer": "installed with the Streamlink Windows installer — install the newest one from "
                     "https://github.com/streamlink/windows-builds/releases (or: winget upgrade streamlink)",
        "externally-managed": "this Python refuses pip installs (externally managed) — update streamlink the way it "
                              "was installed (brew / pipx / your package manager)",
    }.get(kind, "streamlink wasn't installed with pip for a Python the helper can find — update it the way it "
                "was installed (e.g. pip install --upgrade streamlink)")


def streamlink_inspect(sl=None):
    """{installed, kind: pip|pip-user|homebrew|pipx|installer|other|missing, python, pythonVersion, hint}."""
    sl = sl or which_streamlink()
    if not sl:
        return {"installed": None, "kind": "missing", "python": None, "pythonVersion": None,
                "hint": "streamlink not found — pip install streamlink"}
    ver = streamlink_cli_version(sl)
    try:
        real = os.path.realpath(sl)
    except OSError:
        real = sl
    low = real.replace("\\", "/").lower()
    kind = None
    if "/cellar/" in low or "/homebrew/" in low or "linuxbrew" in low:
        kind = "homebrew"
    elif "/pipx/" in low:
        kind = "pipx"
    elif os.name == "nt" and "program files" in low and "/streamlink/" in low:
        kind = "installer"
    info = {"installed": ver, "kind": kind or "other", "python": None, "pythonVersion": None, "hint": None}
    if kind is None and ver:
        for py in _sl_python_candidates(sl):
            rc, out = _sl_run([py, "-c", _SL_PROBE], timeout=45)
            if rc != 0:
                continue
            kv = dict(ln.split("=", 1) for ln in (out or "").splitlines() if len(ln) > 2 and ln[1] == "=")
            if kv.get("V") != ver:
                continue
            rc2, _o2 = _sl_run([py, "-m", "pip", "--version"], timeout=60)
            if rc2 != 0:
                continue
            mod = os.path.realpath(kv.get("F") or "").replace("\\", "/").lower()
            usr = os.path.realpath(kv.get("U") or "").replace("\\", "/").lower() if kv.get("U") else ""
            info.update(python=py, pythonVersion=kv.get("P"),
                        kind="pip-user" if (usr and mod.startswith(usr.rstrip("/") + "/")) else "pip")
            break
    if info["kind"] not in ("pip", "pip-user"):
        info["hint"] = _sl_manual_hint(info["kind"])
    return info


def _py_satisfies(spec, pyver):
    """Tiny PEP 440 requires_python check (>=, >, <=, <, ==, !=, ~=, with .* wildcards)."""
    if not spec:
        return True
    pv = _sl_vtuple(pyver)
    for clause in str(spec).split(","):
        clause = clause.strip()
        if not clause:
            continue
        m = re.match(r"^(~=|==|!=|>=|<=|>|<)\s*([0-9][0-9.]*)(\.\*)?$", clause)
        if not m:
            continue  # unknown syntax — let pip decide
        op, v, wild = m.group(1), _sl_vtuple(m.group(2)), bool(m.group(3))
        n = len(v)
        a = pv[:n] + (0,) * max(0, n - len(pv[:n]))
        if op == "==":
            ok = a == v if wild else (pv + (0,) * 3)[:max(n, 3)] == (v + (0,) * 3)[:max(n, 3)]
        elif op == "!=":
            ok = a != v if wild else (pv + (0,) * 3)[:max(n, 3)] != (v + (0,) * 3)[:max(n, 3)]
        elif op == ">=":
            ok = a >= v
        elif op == ">":
            ok = a > v
        elif op == "<=":
            ok = a <= v
        elif op == "<":
            ok = a < v
        else:  # ~=
            ok = a >= v and pv[:max(1, n - 1)] == v[:max(1, n - 1)]
        if not ok:
            return False
    return True


def streamlink_latest(pyver=None, doc=None):
    """From PyPI JSON → {latest, latestRequiresPython, latestCompatible, releasedAt:{ver: iso}}."""
    if doc is None:
        doc = json.loads(fetch_url_text(SL_PYPI_URL, timeout=20))
    rels = doc.get("releases") if isinstance(doc, dict) else None
    if not isinstance(rels, dict):
        raise RuntimeError("PyPI: unexpected response")
    best = best_c = None
    req_of, when = {}, {}
    for ver, files in rels.items():
        if not re.fullmatch(r"\d+(?:\.\d+)*", str(ver)) or not isinstance(files, list):
            continue  # pre-releases / dev builds
        good = [f for f in files if isinstance(f, dict) and not f.get("yanked")]
        if not good:
            continue
        req = good[0].get("requires_python") or ""
        req_of[ver] = req
        when[ver] = str(good[0].get("upload_time") or good[0].get("upload_time_iso_8601") or "")[:10] or None
        if best is None or _sl_vtuple(ver) > _sl_vtuple(best):
            best = ver
        if (pyver is None or _py_satisfies(req, pyver)) and (best_c is None or _sl_vtuple(ver) > _sl_vtuple(best_c)):
            best_c = ver
    if not best:
        raise RuntimeError("PyPI: no streamlink releases listed")
    return {"latest": best, "latestRequiresPython": req_of.get(best) or None,
            "latestCompatible": best_c, "releasedAt": when}


def _sl_verify(expected, sl=None):
    """New streamlink works: version matches, Twitch plugin handles twitch.tv, our options exist."""
    sl = sl or which_streamlink()
    if not sl:
        return "streamlink disappeared after the upgrade"
    got = streamlink_cli_version(sl)
    if got != expected:
        return f"streamlink --version says {got or 'nothing'} (expected {expected})"
    rc, _o = _sl_run([sl, "--can-handle-url", "https://twitch.tv/twitch"], timeout=60)
    if rc != 0:
        return "the new streamlink's Twitch plugin doesn't handle twitch.tv URLs"
    rc, out = _sl_run([sl, "--help"], timeout=60)
    missing = [o for o in SL_REQUIRED_OPTS if o not in (out or "")]
    if rc != 0 or missing:
        return "the new streamlink lacks options the recorder uses: " + ", ".join(missing or ["--help failed"])
    return None


def _sl_pip_install(info, version):
    cmd = [info["python"], "-m", "pip", "install", "--upgrade", "--no-input", "--disable-pip-version-check",
           f"streamlink=={version}"]
    if info.get("kind") == "pip-user":
        cmd.insert(5, "--user")
    return _sl_run(cmd, timeout=900)


def streamlink_upgrade(info, target):
    """pip-upgrade to target, verify, roll back on failure. Returns (ok, message)."""
    old = info.get("installed")
    log(f"streamlink update: upgrading {old} → {target} with {info.get('python')} ({info.get('kind')})")
    SL_UPGRADING.set()
    try:
        rc, out = _sl_pip_install(info, target)
        if rc != 0:
            tail = _short(" ".join((out or "").split()[-60:]), 300)
            if "externally-managed" in (out or "").lower():
                return False, "externally-managed:" + tail
            if streamlink_cli_version() == old:
                return False, f"pip install failed (exit {rc}): {tail}"
            bad = f"pip install failed (exit {rc}) midway: {tail}"
        else:
            bad = _sl_verify(target)
            if not bad:
                return True, f"streamlink {old} → {target}"
        log(f"streamlink update: {bad} — putting {old} back")
        rrc, rout = _sl_pip_install(info, old) if old else (1, "no previous version known")
        back = streamlink_cli_version()
        if back == old:
            return False, f"{bad}; kept streamlink {old}"
        return False, (f"{bad}; ROLLBACK to {old} failed (exit {rrc}: {_short(rout, 160)}) — "
                       f"streamlink is now {back or 'not working'}; run: pip install streamlink=={old}")
    finally:
        SL_UPGRADING.clear()
        STATUS_FILE_WAKE.set()


def wait_streamlink_upgrade(max_secs=240):
    """A recording that starts while pip is swapping streamlink waits for it (bounded)."""
    if not SL_UPGRADING.is_set():
        return
    log("recording start waits for the streamlink upgrade to finish…")
    end = time.time() + max_secs
    while SL_UPGRADING.is_set() and time.time() < end:
        time.sleep(0.5)


# ---- v6.59: the helper's own streamlink on a newer Python -------------------------------------
# Twitch breaks old streamlink releases every few months, and the newest streamlink needs Python
# 3.10+. A Mac whose only Python is the Command Line Tools 3.9 (Silver Bullet) was stuck on
# streamlink 7.6.0 forever: v6.55 could only say "install a newer Python". Now, when that happens
# and "Keep streamlink up to date when idle" is on, the helper builds its own copy, once, when
# idle: a virtual environment with the newest streamlink, on a newer Python already on the computer
# (Homebrew, python.org, pyenv, Windows py launcher …) or, if there is none, on a standalone Python
# fetched with uv (Astral's installer: one checksum-verified download from GitHub, no admin, nothing
# installed system-wide). It lives in ~/.twitch-recorder/streamlink (Windows:
# %LOCALAPPDATA%\TwitchRecorder\streamlink). It is only switched on after the same checks as a v6.55
# upgrade (version, Twitch plugin, every option the recorder uses); from then on the normal v6.55
# pip updater keeps it current. The helper itself keeps running on the same Python as before, so
# a Mac's Full Disk Access for Drive is not affected. If the copy ever stops working the helper
# switches back to the system streamlink by itself.
SL_PRIVATE_ENV_OFF = (os.environ.get("TWITCH_RECORDER_PRIVATE_STREAMLINK") or "").strip().lower() in (
    "0", "off", "false", "no")
SL_PRIVATE_PY = (os.environ.get("TWITCH_RECORDER_PRIVATE_STREAMLINK_PYTHON") or "3.12").strip()
SL_PRIVATE_MIN_FREE = 800 * 1024 * 1024
SL_PRIVATE_KEY = "private-build"  # key in SL_UPDATE["fails"]
_SL_PRIV_CACHE = {"mtime": None, "bin": None}


def sl_private_root():
    d = (os.environ.get("TWITCH_RECORDER_PRIVATE_STREAMLINK_DIR") or "").strip()
    if d:
        return Path(d)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "TwitchRecorder" / "streamlink"
    return Path.home() / ".twitch-recorder" / "streamlink"


def _sl_venv_paths(venv):
    venv = Path(venv)
    if os.name == "nt":
        return venv / "Scripts" / "python.exe", venv / "Scripts" / "streamlink.exe"
    return venv / "bin" / "python", venv / "bin" / "streamlink"


def sl_private_info():
    """current.json of the private copy, or None. {dir, version, python, pythonVersion, how, at}."""
    cur = sl_private_root() / "current.json"
    try:
        doc = json.loads(cur.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) and doc.get("dir") else None
    except (OSError, ValueError):
        return None


def sl_private_bin():
    """Path of the verified private streamlink when it is switched on, else None (cheap: mtime cache)."""
    if SL_PRIVATE_ENV_OFF:
        return None
    cur = sl_private_root() / "current.json"
    try:
        mt = cur.stat().st_mtime
    except OSError:
        _SL_PRIV_CACHE.update(mtime=None, bin=None)
        return None
    if _SL_PRIV_CACHE.get("mtime") != mt:
        info = sl_private_info()
        b = None
        if info:
            _py, sl = _sl_venv_paths(sl_private_root() / str(info["dir"]))
            b = str(sl)
        _SL_PRIV_CACHE.update(mtime=mt, bin=b)
    b = _SL_PRIV_CACHE.get("bin")
    return b if (b and os.path.isfile(b)) else None


def sl_private_disable(reason):
    """Stop using the private copy (kept on disk as current.json.off for a look later)."""
    cur = sl_private_root() / "current.json"
    try:
        if cur.is_file():
            os.replace(str(cur), str(cur.with_name("current.json.off")))
            log(f"streamlink private copy switched off ({reason}) — using the system streamlink again")
    except OSError as e:
        log(f"streamlink private copy: could not switch off: {e}")
    _SL_PRIV_CACHE.update(mtime=None, bin=None)


def _sl_python_version(py):
    rc, out = _sl_run([py, "-c", "import sys,venv,ensurepip;print('PYV=%d.%d.%d'%tuple(sys.version_info[:3]))"],
                      timeout=45)
    m = re.search(r"PYV=(\d+\.\d+\.\d+)", out or "")
    return m.group(1) if (rc == 0 and m) else None


def _sl_python_search_list():
    import glob as _glob
    names = [f"python3.{m}" for m in range(20, 9, -1)] + ["python3"]
    cands = []
    for n in names:
        w = shutil.which(n)
        if w:
            cands.append(w)
    if os.name == "nt":
        la = os.environ.get("LOCALAPPDATA") or ""
        pf = os.environ.get("ProgramFiles") or r"C:\Program Files"
        pats = [os.path.join(la, "Programs", "Python", "Python3*", "python.exe"),
                os.path.join(pf, "Python3*", "python.exe")]
        for pat in pats:
            cands += sorted(_glob.glob(pat), reverse=True)
        w = shutil.which("python") or shutil.which("python.exe")
        if w:
            cands.append(w)
    else:
        home = str(Path.home())
        dirs = ["/opt/homebrew/bin", "/usr/local/bin", "/Library/Frameworks/Python.framework/Versions/Current/bin"]
        dirs += sorted(_glob.glob("/Library/Frameworks/Python.framework/Versions/3.*/bin"), reverse=True)
        dirs += sorted(_glob.glob(os.path.join(home, ".pyenv", "versions", "3.*", "bin")), reverse=True)
        for d in dirs:
            for n in names:
                c = os.path.join(d, n)
                if os.path.isfile(c):
                    cands.append(c)
    seen, out = set(), []
    for c in cands:
        try:
            real = os.path.realpath(c)
        except OSError:
            real = c
        low = real.replace("\\", "/").lower()
        if "/windowsapps/" in low:  # Microsoft Store alias stub — may pop the Store instead of running
            continue
        if real in seen or os.path.realpath(sys.executable or "") == real:
            continue
        seen.add(real)
        out.append(c)
    return out


def sl_find_newer_python(spec):
    """Newest Python on this computer that satisfies spec and has venv + ensurepip: (path, ver) or (None, None)."""
    best = (None, None)
    for c in _sl_python_search_list():
        v = _sl_python_version(c)
        if v and _py_satisfies(spec, v) and (best[1] is None or _sl_vtuple(v) > _sl_vtuple(best[1])):
            best = (c, v)
    return best


def _uv_asset(sysname=None, machine=None):
    import platform as _plat
    sysname = (sysname or _plat.system()).lower()
    machine = (machine or _plat.machine()).lower()
    arch = "aarch64" if machine in ("arm64", "aarch64", "armv8", "armv8l") else "x86_64"
    if sysname == "darwin":
        return f"uv-{arch}-apple-darwin.tar.gz"
    if sysname.startswith("win"):
        return f"uv-{arch}-pc-windows-msvc.zip"
    if sysname == "linux":
        return f"uv-{arch}-unknown-linux-gnu.tar.gz"
    return None


def _uv_extract(data, asset, dest_dir):
    """Write the uv binary from a release archive into dest_dir; returns its path."""
    import io as _io_uv
    want = "uv.exe" if asset.endswith(".zip") else "uv"
    blob = None
    if asset.endswith(".zip"):
        import zipfile as _zip
        with _zip.ZipFile(_io_uv.BytesIO(data)) as z:
            for n in z.namelist():
                if n.replace("\\", "/").rsplit("/", 1)[-1] == want:
                    blob = z.read(n)
                    break
    else:
        import tarfile as _tar
        with _tar.open(fileobj=_io_uv.BytesIO(data), mode="r:gz") as t:
            for m in t.getmembers():
                if m.isfile() and m.name.rsplit("/", 1)[-1] == want:
                    blob = t.extractfile(m).read()
                    break
    if not blob:
        raise RuntimeError(f"{want} not found in {asset}")
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    out = dest_dir / want
    tmp = dest_dir / (want + ".partial")
    tmp.write_bytes(blob)
    if os.name != "nt":
        os.chmod(str(tmp), 0o755)
    os.replace(str(tmp), str(out))
    return str(out)


def sl_get_uv(root, allow_path=True):
    """uv already on PATH or already fetched, else download the release for this computer (sha256-checked)."""
    import hashlib as _hl
    if allow_path:
        w = shutil.which("uv") or shutil.which("uv.exe")
        if w:
            return w
    mine = Path(root) / "uv" / ("uv.exe" if os.name == "nt" else "uv")
    if mine.is_file():
        rc, _o = _sl_run([str(mine), "--version"], timeout=30)
        if rc == 0:
            return str(mine)
    asset = _uv_asset()
    if not asset:
        raise RuntimeError("no uv download for this kind of computer")
    base = (os.environ.get("TWITCH_RECORDER_UV_BASE_URL")
            or "https://github.com/astral-sh/uv/releases/latest/download/").rstrip("/") + "/"
    want = fetch_url_text(base + asset + ".sha256", timeout=30).strip().split()[0].lower()
    if not re.fullmatch(r"[0-9a-f]{64}", want or ""):
        raise RuntimeError("uv checksum file looked wrong")
    data = fetch_url_bytes(base + asset, timeout=600)
    got = _hl.sha256(data).hexdigest()
    if got != want:
        raise RuntimeError(f"uv download checksum mismatch ({got[:12]}… ≠ {want[:12]}…) — not used")
    path = _uv_extract(data, asset, mine.parent)
    rc, out = _sl_run([path, "--version"], timeout=30)
    if rc != 0:
        raise RuntimeError(f"downloaded uv doesn't run: {_short(out, 160)}")
    log(f"streamlink private copy: fetched {(out or '').strip()} ({asset}, sha256 ok)")
    return path


def sl_private_build(spec, version, find_python=None, get_uv=None):
    """Build a fresh venv with streamlink==version on a Python matching spec; verify; switch to it.
    Returns (ok, message). Never touches the system streamlink; the old private copy stays until the
    new one is verified."""
    find_python = find_python or sl_find_newer_python
    get_uv = get_uv or sl_get_uv
    root = sl_private_root()
    root.mkdir(parents=True, exist_ok=True)
    try:
        free = shutil.disk_usage(str(root)).free
        if free < SL_PRIVATE_MIN_FREE:
            return False, f"only {free // 1048576} MB free in {root} (needs about {SL_PRIVATE_MIN_FREE // 1048576} MB)"
    except OSError:
        pass
    name = "venv-" + time.strftime("%Y%m%d-%H%M%S")
    venv = root / name
    py_path, py_ver = find_python(spec)
    if py_path:
        how = f"Python {py_ver} at {py_path}"
        rc, out = _sl_run([py_path, "-m", "venv", str(venv)], timeout=600)
    else:
        uv = get_uv(root)
        how = f"standalone Python {SL_PRIVATE_PY} (uv)"
        uv_env = {"UV_PYTHON_INSTALL_DIR": str(root / "python"), "UV_CACHE_DIR": str(root / "cache"),
                  "UV_NO_CONFIG": "1"}
        rc, out = _sl_run([uv, "venv", "--seed", "--managed-python", "--python", SL_PRIVATE_PY, str(venv)],
                          timeout=900, extra_env=uv_env)
    vpy, vsl = _sl_venv_paths(venv)

    def _fail(msg):
        shutil.rmtree(str(venv), ignore_errors=True)
        return False, msg
    if rc != 0 or not vpy.is_file():
        return _fail(f"couldn't make a Python environment with {how} (exit {rc}): "
                     f"{_short(' '.join((out or '').split()[-40:]), 240)}")
    pv = _sl_python_version(str(vpy)) or py_ver or "?"
    if not _py_satisfies(spec, pv):
        return _fail(f"{how} gave Python {pv}, streamlink {version} needs {spec}")
    rc, out = _sl_run([str(vpy), "-m", "pip", "install", "--no-input", "--disable-pip-version-check",
                       f"streamlink=={version}"], timeout=900)
    if rc != 0:
        return _fail(f"pip install streamlink=={version} failed (exit {rc}): "
                     f"{_short(' '.join((out or '').split()[-40:]), 240)}")
    bad = _sl_verify(version, sl=str(vsl))
    if bad:
        return _fail(bad)
    prev = sl_private_info()
    doc = {"dir": name, "version": version, "python": str(vpy), "pythonVersion": pv, "how": how,
           "at": time.time(), "helper": HELPER_VERSION}
    tmp = root / "current.json.partial"
    tmp.write_text(json.dumps(doc, indent=1), encoding="utf-8")
    os.replace(str(tmp), str(root / "current.json"))
    _SL_PRIV_CACHE.update(mtime=None, bin=None)
    # old copies (an earlier build) go once nothing points at them; a busy file on Windows just stays
    # earlier builds are no longer pointed at (built only when idle, so none is recording); a file that is
    # still busy on Windows just stays until the next build
    for d in root.glob("venv-*"):
        if d.name != name:
            shutil.rmtree(str(d), ignore_errors=True)
    if prev:
        log(f"streamlink private copy: replaced {prev.get('dir')} ({prev.get('version')})")
    shutil.rmtree(str(root / "cache"), ignore_errors=True)  # uv's download cache (~100 MB) isn't needed after
    return True, f"streamlink {version} on {how}"


def sl_private_snapshot():
    info = sl_private_info() if not SL_PRIVATE_ENV_OFF else None
    active = bool(sl_private_bin())
    return {"active": active, "dir": str(sl_private_root()), "envDisabled": SL_PRIVATE_ENV_OFF,
            "version": (info or {}).get("version"), "pythonVersion": (info or {}).get("pythonVersion"),
            "how": (info or {}).get("how"), "builtAt": (info or {}).get("at")}


def streamlink_update_tick(now=None):
    """One step of the streamlink updater. Returns seconds until the next step."""
    now = time.time() if now is None else now
    with SL_UPDATE_LOCK:
        last = float(SL_UPDATE.get("lastCheckAt") or 0.0)
        had_err = bool(SL_UPDATE.get("lastError")) and SL_UPDATE.get("state") == "error"
        had_err = had_err or SL_UPDATE.get("state") == "missing"  # v6.66: re-check hourly (was a 1 s no-op spin)
        force = bool(SL_UPDATE.get("checkNow"))
        SL_UPDATE["checkNow"] = False
    due = SL_UPDATE_RETRY_SECS if had_err else SL_UPDATE_EVERY_SECS
    if force or not last or now - last >= due:
        info = streamlink_inspect()
        if (not info.get("installed")) and sl_private_bin():  # v6.59: private copy broke → system one
            sl_private_disable("its streamlink --version failed")
            info = streamlink_inspect()
        try:
            lat = streamlink_latest(info.get("pythonVersion"))
            lerr = None
        except Exception as e:
            lat, lerr = {}, f"PyPI check failed: {e}"
        rel = (lat.get("releasedAt") or {})
        _sl_set(installed=info.get("installed"), kind=info.get("kind"), python=info.get("python"),
                pythonVersion=info.get("pythonVersion"), hint=info.get("hint"),
                latest=lat.get("latest"), latestCompatible=lat.get("latestCompatible"),
                latestRequiresPython=lat.get("latestRequiresPython"),
                installedReleasedAt=rel.get(info.get("installed") or ""),
                lastCheckAt=now, lastError=lerr)
        last = now
        if lerr:
            log(f"streamlink update: {lerr}; retry in {int(SL_UPDATE_RETRY_SECS // 60)} min")
            _sl_set(state="error", lastResult="check failed", nextCheckAt=now + SL_UPDATE_RETRY_SECS)
            STATUS_FILE_WAKE.set()
            return SL_UPDATE_RETRY_SECS
        if force:
            with SL_UPDATE_LOCK:
                SL_UPDATE["fails"] = {}
    with SL_UPDATE_LOCK:
        s = dict(SL_UPDATE)
    inst, best, kind = s.get("installed"), s.get("latestCompatible"), s.get("kind")
    nxt = last + SL_UPDATE_EVERY_SECS
    if kind == "missing" and sl_provision_allowed():
        if which_streamlink():  # installed meanwhile → look again first
            _sl_set(checkNow=True)
            return 1.0
        return _sl_missing_tick(s, now, last)  # v6.66
    if kind == "missing" or not inst:
        # a --version that failed/timed out (busy computer at boot) is re-checked within the hour
        _sl_set(state="missing", lastResult="streamlink not found" if kind == "missing" else
                "streamlink --version failed", waitingFor=None, nextCheckAt=last + SL_UPDATE_RETRY_SECS)
        return max(1.0, last + SL_UPDATE_RETRY_SECS - now)
    if not best or _sl_vtuple(inst) >= _sl_vtuple(best):
        res = f"up to date ({inst})"
        if s.get("latest") and _sl_vtuple(s["latest"]) > _sl_vtuple(inst):
            res = (f"{inst} is the newest this computer's Python {s.get('pythonVersion') or '?'} can run — "
                   f"streamlink {s['latest']} needs Python {s.get('latestRequiresPython') or 'newer'}")
        too_old = not res.startswith("up to date")
        if too_old and not SL_PRIVATE_ENV_OFF and streamlink_update_enabled() and not sl_private_bin():
            return _sl_private_tick(s, now, nxt, res)  # v6.59
        if s.get("lastResult") != res:
            log(f"streamlink update: {res}")
            STATUS_FILE_WAKE.set()
        _sl_set(state="python-too-old" if too_old else "up-to-date",
                lastResult=res, waitingFor=None, nextCheckAt=nxt)
        return max(1.0, nxt - now)
    if kind not in ("pip", "pip-user") or not streamlink_update_enabled():
        res = f"{inst} installed, {best} available"
        st2 = "outdated-manual" if kind not in ("pip", "pip-user") else "off"
        if s.get("lastResult") != res or s.get("state") != st2:
            log(f"streamlink update: {res} — " + (s.get("hint") or "automatic streamlink updates are off"))
        _sl_set(state=st2, lastResult=res, waitingFor=None, nextCheckAt=nxt)
        STATUS_FILE_WAKE.set()
        return max(1.0, nxt - now)
    fails = int((s.get("fails") or {}).get(best) or 0)
    if fails >= SL_UPDATE_MAX_FAILS:
        _sl_set(state="error", waitingFor=None, nextCheckAt=nxt,
                lastResult=f"{inst} installed, {best} available — automatic upgrade failed {fails}×")
        return max(1.0, nxt - now)
    busy = update_busy_reason()
    if busy or not update_idle_settled(now):
        why = busy or "just finished work — waiting a few idle minutes"
        if s.get("waitingFor") != why:
            log(f"streamlink update: {best} available (have {inst}) — waiting until idle ({why})")
        _sl_set(state="waiting-idle", waitingFor=why, lastResult=f"{inst} installed, {best} available",
                nextCheckAt=nxt)
        return AUTO_UPDATE_BUSY_SECS
    _sl_set(state="upgrading", waitingFor=None)
    ok, msg = streamlink_upgrade({"python": s.get("python"), "kind": kind, "installed": inst}, best)
    if ok:
        log(f"streamlink update: {msg} (verified: Twitch plugin + recorder options)")
        _sl_set(state="up-to-date", installed=best, lastResult=f"updated {msg}", lastError=None,
                lastUpgradeAt=time.time(), lastUpgradeFrom=inst, lastUpgradeTo=best, nextCheckAt=nxt,
                installedReleasedAt=None)
        return max(1.0, nxt - now)
    if msg.startswith("externally-managed:"):
        log(f"streamlink update: pip refused ({msg[19:]}) — {_sl_manual_hint('externally-managed')}")
        _sl_set(state="outdated-manual", kind="externally-managed", hint=_sl_manual_hint("externally-managed"),
                lastResult=f"{inst} installed, {best} available", lastError=None, nextCheckAt=nxt)
        return max(1.0, nxt - now)
    with SL_UPDATE_LOCK:
        SL_UPDATE.setdefault("fails", {})[best] = fails + 1
    log(f"streamlink update: upgrade to {best} failed — {msg}; retry in {int(SL_UPDATE_RETRY_SECS // 60)} min")
    _sl_set(state="error", lastError=f"streamlink upgrade to {best} failed: {msg}",
            lastResult=f"{inst} installed, {best} available", installed=streamlink_cli_version() or inst,
            nextCheckAt=now + SL_UPDATE_RETRY_SECS)
    STATUS_FILE_WAKE.set()
    return SL_UPDATE_RETRY_SECS


def _sl_private_tick(s, now, nxt, res):
    """v6.59: this computer's Python can't run the newest streamlink → build the helper's own copy when idle."""
    target = s.get("latest")
    fails = int((s.get("fails") or {}).get(SL_PRIVATE_KEY + ":" + str(target)) or 0)
    if fails >= SL_UPDATE_MAX_FAILS:
        _sl_set(state="python-too-old", lastResult=res, waitingFor=None, nextCheckAt=nxt)
        return max(1.0, nxt - now)
    busy = update_busy_reason()
    if busy or not update_idle_settled(now):
        why = busy or "just finished work — waiting a few idle minutes"
        if s.get("waitingFor") != why:
            log(f"streamlink update: {res} — will set up streamlink {target} on a newer Python when idle ({why})")
        _sl_set(state="private-waiting", waitingFor=why, lastResult=res, nextCheckAt=nxt)
        STATUS_FILE_WAKE.set()
        return AUTO_UPDATE_BUSY_SECS
    _sl_set(state="private-building", waitingFor=None)
    STATUS_FILE_WAKE.set()
    log(f"streamlink update: {res} — setting up streamlink {target} on a newer Python")
    try:
        ok, msg = sl_private_build(s.get("latestRequiresPython") or ">=3.10", target)
    except Exception as e:
        ok, msg = False, f"{type(e).__name__}: {e}"
    if ok:
        log(f"streamlink update: now using the helper's own {msg} (verified: Twitch plugin + recorder options)")
        info = streamlink_inspect()
        _sl_set(state="up-to-date", installed=info.get("installed") or target, kind=info.get("kind"),
                python=info.get("python"), pythonVersion=info.get("pythonVersion"), hint=info.get("hint"),
                latestCompatible=target, lastResult=f"updated to {msg}", lastError=None,
                lastUpgradeAt=time.time(), lastUpgradeFrom=s.get("installed"), lastUpgradeTo=target,
                installedReleasedAt=None, nextCheckAt=nxt)
        STATUS_FILE_WAKE.set()
        return max(1.0, nxt - now)
    with SL_UPDATE_LOCK:
        SL_UPDATE.setdefault("fails", {})[SL_PRIVATE_KEY + ":" + str(target)] = fails + 1
    log(f"streamlink update: couldn't set up streamlink {target} on a newer Python — {msg}; "
        f"still using {s.get('installed')}; retry in {int(SL_UPDATE_RETRY_SECS // 60)} min")
    _sl_set(state="python-too-old", lastResult=res, waitingFor=None,
            lastError=f"couldn't set up streamlink {target} on a newer Python: {msg}",
            nextCheckAt=now + SL_UPDATE_RETRY_SECS)
    STATUS_FILE_WAKE.set()
    return SL_UPDATE_RETRY_SECS


def streamlink_update_loop():
    SL_UPDATE_WAKE.wait(SL_UPDATE_FIRST_SECS)
    SL_UPDATE_WAKE.clear()
    while True:
        wait = SL_UPDATE_EVERY_SECS
        try:
            wait = streamlink_update_tick()
        except Exception as e:
            log(f"streamlink update loop error: {e}")
            _sl_set(state="error", lastError=f"streamlink update error: {e}")
            wait = SL_UPDATE_RETRY_SECS
        SL_UPDATE_WAKE.wait(max(1.0, float(wait)))
        SL_UPDATE_WAKE.clear()


def streamlink_update_snapshot():
    with SL_UPDATE_LOCK:
        s = dict(SL_UPDATE)
    s.pop("fails", None)
    s.pop("checkNow", None)
    s["enabled"] = streamlink_update_enabled()
    s["envDisabled"] = SL_UPDATE_ENV_OFF
    s["upgrading"] = SL_UPGRADING.is_set()
    s["lastCheckAt"] = s.get("lastCheckAt") or None
    s["nextCheckAt"] = s.get("nextCheckAt") or None
    s["lastUpgradeAt"] = s.get("lastUpgradeAt") or None
    s["outdated"] = bool(s.get("installed") and s.get("latestCompatible")
                         and _sl_vtuple(s["installed"]) < _sl_vtuple(s["latestCompatible"]))
    try:
        s["private"] = sl_private_snapshot()  # v6.59
    except Exception as e:
        s["private"] = {"active": False, "error": str(e)}
    return s


def streamlink_status_line(s):
    """One plain-English line for the Recorder status file / page."""
    if not s or not s.get("lastCheckAt"):
        return "streamlink: version not checked yet (first check a few minutes after the helper starts)"
    inst = s.get("installed")
    st = s.get("state")
    if not inst and st == "private-waiting":  # v6.66
        return (f"streamlink: NOT INSTALLED — the helper sets up its own streamlink {s.get('latest') or ''} "
                f"when idle ({s.get('waitingFor')})")
    if not inst and st == "private-building":
        return f"streamlink: NOT INSTALLED — setting up the helper's own streamlink {s.get('latest') or ''} now…"
    if st == "missing" or not inst:
        line = "streamlink: NOT WORKING — " + (s.get("hint") or "streamlink --version failed")
        if s.get("lastError") and "by itself" in str(s.get("lastError")):
            line += " — " + str(s["lastError"])
        return line
    line = f"streamlink {inst}"
    if s.get("installedReleasedAt"):
        line += f" (released {s['installedReleasedAt']})"
    if st == "up-to-date":
        line += " — up to date"
    elif st == "python-too-old":
        line += f" — newest for Python {s.get('pythonVersion') or '?'}; streamlink {s.get('latest')} needs Python " \
                f"{s.get('latestRequiresPython') or 'newer'}"
        if s.get("lastError") and "newer Python" in str(s.get("lastError")):
            line += f" — {s['lastError']}"
        elif s.get("enabled") is False or SL_PRIVATE_ENV_OFF:
            line += " (install a newer Python to get Twitch fixes)"
    elif st == "private-waiting":
        line += f" — streamlink {s.get('latest')} needs Python {s.get('latestRequiresPython') or 'newer'}; " \
                f"setting up its own copy on a newer Python when idle ({s.get('waitingFor')})"
    elif st == "private-building":
        line += f" — setting up streamlink {s.get('latest')} on a newer Python…"
    elif st == "waiting-idle":
        line += f" — {s.get('latestCompatible')} available, upgrading when idle ({s.get('waitingFor')})"
    elif st == "upgrading":
        line += f" — upgrading to {s.get('latestCompatible')}…"
    elif st == "outdated-manual":
        line += f" — OUTDATED, {s.get('latestCompatible')} available; {s.get('hint')}"
    elif st == "off":
        line += f" — OUTDATED, {s.get('latestCompatible')} available (automatic streamlink updates off)"
    elif st == "error":
        line += " — " + (s.get("lastError") or s.get("lastResult") or "check failed")
    pv = s.get("private") or {}
    if pv.get("active"):
        line += f" [helper's own copy, Python {pv.get('pythonVersion') or '?'}]"
    if s.get("lastUpgradeTo") and s.get("lastUpgradeFrom") == "none":  # v6.66: wasn't installed before
        line += f"; set up by the helper at {_iso_local(s.get('lastUpgradeAt'))}"
    elif s.get("lastUpgradeTo"):
        line += f"; last auto-upgrade {s.get('lastUpgradeFrom')} → {s['lastUpgradeTo']} at {_iso_local(s.get('lastUpgradeAt'))}"
    return line


def api_streamlink_update(body):
    """POST /api/streamlink/update {enabled?: bool, checkNow?: bool} → snapshot."""
    body = body if isinstance(body, dict) else {}
    if "enabled" in body:
        with PIPELINE_LOCK:
            PIPELINE["streamlinkUpdate"] = bool(body.get("enabled"))
        _pipeline_save()
        log(f"streamlink update pref: {'on' if body.get('enabled') else 'off'}")
        STATUS_FILE_WAKE.set()
    if body.get("checkNow"):
        _sl_set(checkNow=True)
    SL_UPDATE_WAKE.set()
    return {"ok": True, "streamlinkUpdate": streamlink_update_snapshot()}, 200


# ---- v6.66: the helper sets up missing streamlink / ffmpeg by itself -----------------------------
# A computer that never had streamlink or ffmpeg installed (ANDERSONSRIG: Windows, helper running,
# but no streamlink and no ffmpeg) could not record at all — the helper only said "pip install
# streamlink" on a screen nobody looks at, and armed streamers like lilypita were never recorded.
# Now, when idle (same rules as the other self-updates) and with no admin rights:
#   * streamlink missing → the v6.59 private copy is built anyway (venv with the newest streamlink on
#     the helper's own Python if it is new enough, another Python on the computer, or a uv-fetched
#     standalone Python), verified, and used;
#   * ffmpeg missing (Windows / Linux) → a portable static ffmpeg + ffprobe build (BtbN FFmpeg-Builds
#     on GitHub, newest release branch; the download is checked against the release's
#     checksums.sha256) is put in %LOCALAPPDATA%\TwitchRecorder\ffmpeg (Linux ~/.twitch-recorder/ffmpeg),
#     verified (ffmpeg -version + a 1-second OGG encode) and used; a system ffmpeg always wins.
#     macOS has no checksum-published static build, so a Mac just says "brew install ffmpeg".
# Env TWITCH_RECORDER_PROVISION_TOOLS=0 turns both off (TWITCH_RECORDER_PRIVATE_FFMPEG=0 just ffmpeg).
def _env_off(name):
    return (os.environ.get(name) or "").strip().lower() in ("0", "off", "false", "no")


TOOLS_PROVISION_ENV_OFF = _env_off("TWITCH_RECORDER_PROVISION_TOOLS")
FF_PRIVATE_ENV_OFF = TOOLS_PROVISION_ENV_OFF or _env_off("TWITCH_RECORDER_PRIVATE_FFMPEG")
FF_BASE_URL = (os.environ.get("TWITCH_RECORDER_FFMPEG_BASE_URL")
               or "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/").rstrip("/") + "/"
FF_SETUP_FIRST_SECS = _env_secs("TWITCH_RECORDER_FFMPEG_SETUP_FIRST_SECS", 300, 1)
FF_SETUP_RETRY_SECS = _env_secs("TWITCH_RECORDER_FFMPEG_SETUP_RETRY_SECS", 3600, 5)
FF_SETUP_CHECK_SECS = 15 * 60  # cheap PATH re-check while ffmpeg is present
FF_SETUP_MAX_FAILS = 3  # per asset; then wait for a newer build (or a helper restart)
FF_PRIVATE_MIN_FREE = 900 * 1024 * 1024  # ~200 MB download + ~250 MB unpacked + headroom
FF_SETUP_LOCK = threading.Lock()
FF_SETUP_WAKE = threading.Event()
FF_SETUP_BUSY = threading.Event()  # set while downloading / unpacking / verifying
FF_SETUP = {"state": "starting", "asset": None, "version": None, "lastCheckAt": 0.0, "nextCheckAt": 0.0,
            "lastResult": None, "lastError": None, "waitingFor": None, "installedAt": None, "fails": {}}
_FF_PRIV_CACHE = {"mtime": None, "bin": None}
_FF_PATH_ADDED = [None]  # private ffmpeg dir appended to PATH (demucs / streamlink children find it)


def _ff_set(**kw):
    with FF_SETUP_LOCK:
        FF_SETUP.update(kw)


def ff_private_root():
    d = (os.environ.get("TWITCH_RECORDER_PRIVATE_FFMPEG_DIR") or "").strip()
    if d:
        return Path(d)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "TwitchRecorder" / "ffmpeg"
    return Path.home() / ".twitch-recorder" / "ffmpeg"


def _ff_exe_names(nt=None):
    nt = (os.name == "nt") if nt is None else nt
    return ("ffmpeg.exe", "ffprobe.exe") if nt else ("ffmpeg", "ffprobe")


def _ff_path_without(path_str, d):
    if not d or not path_str:
        return path_str
    key = os.path.normcase(str(d).rstrip("\\/"))
    return os.pathsep.join(p for p in path_str.split(os.pathsep) if os.path.normcase(p.rstrip("\\/")) != key)


def _ff_path_add(d):
    d = str(d)
    cur = os.environ.get("PATH") or ""
    if os.path.normcase(d.rstrip("\\/")) not in [os.path.normcase(p.rstrip("\\/")) for p in cur.split(os.pathsep)]:
        os.environ["PATH"] = (cur + os.pathsep + d) if cur else d  # appended: a system ffmpeg still wins
    _FF_PATH_ADDED[0] = d


def which_ffmpeg_system():
    path = _ff_path_without(os.environ.get("PATH"), _FF_PATH_ADDED[0])
    return shutil.which("ffmpeg", path=path) or shutil.which("ffmpeg.exe", path=path)


def ff_private_info():
    try:
        doc = json.loads((ff_private_root() / "current.json").read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) and doc.get("dir") else None
    except (OSError, ValueError):
        return None


def ff_private_bin():
    """Path of the helper's own verified ffmpeg when it is switched on, else None (mtime cache)."""
    if FF_PRIVATE_ENV_OFF:
        return None
    cur = ff_private_root() / "current.json"
    try:
        mt = cur.stat().st_mtime
    except OSError:
        _FF_PRIV_CACHE.update(mtime=None, bin=None)
        return None
    if _FF_PRIV_CACHE.get("mtime") != mt:
        info = ff_private_info()
        b = str(ff_private_root() / str(info["dir"]) / _ff_exe_names()[0]) if info else None
        _FF_PRIV_CACHE.update(mtime=mt, bin=b)
    b = _FF_PRIV_CACHE.get("bin")
    if b and os.path.isfile(b):
        if _FF_PATH_ADDED[0] != os.path.dirname(b):
            _ff_path_add(os.path.dirname(b))
        return b
    return None


def ff_private_disable(reason):
    cur = ff_private_root() / "current.json"
    try:
        if cur.is_file():
            os.replace(str(cur), str(cur.with_name("current.json.off")))
            log(f"ffmpeg private copy switched off ({reason})")
    except OSError as e:
        log(f"ffmpeg private copy: could not switch off: {e}")
    _FF_PRIV_CACHE.update(mtime=None, bin=None)


def ff_platform(sysname=None, machine=None):
    """BtbN build name part for this computer: win64 / winarm64 / linux64 / linuxarm64, or None (macOS …)."""
    import platform as _plat
    sysname = (sysname or _plat.system()).lower()
    machine = (machine or _plat.machine()).lower()
    arm = machine in ("arm64", "aarch64", "armv8", "armv8l")
    if sysname.startswith("win"):
        return "winarm64" if arm else "win64"
    if sysname == "linux" and (arm or machine in ("x86_64", "amd64")):
        return "linuxarm64" if arm else "linux64"
    return None


def ff_pick_asset(checksums_text, plat):
    """From checksums.sha256 → (asset, sha256, version): newest nX.Y release-branch gpl build, else master."""
    ext = "zip" if plat.startswith("win") else "tar.xz"
    rx = re.compile(r"^ffmpeg-n(\d+(?:\.\d+)*)-latest-" + re.escape(plat) + r"-gpl-\1\." + re.escape(ext) + r"$")
    best, master = None, None
    for ln in (checksums_text or "").splitlines():
        parts = ln.strip().split()
        if len(parts) != 2 or not re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
            continue
        sha, name = parts[0].lower(), parts[1].lstrip("*")
        m = rx.match(name)
        if m and (best is None or _sl_vtuple(m.group(1)) > _sl_vtuple(best[2])):
            best = (name, sha, m.group(1))
        elif name == f"ffmpeg-master-latest-{plat}-gpl.{ext}":
            master = (name, sha, "master")
    return best or master or (None, None, None)


def _ff_download(url, dest, want_sha, timeout=900):
    """Stream url → dest (sha256 checked while writing). Raises on mismatch; never leaves a bad file."""
    import hashlib as _hl
    dest = Path(dest)
    tmp = dest.with_name(dest.name + ".partial")
    h = _hl.sha256()
    req = urllib.request.Request(url, headers={"User-Agent": f"TwitchAutoRecorder/{HELPER_VERSION}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp, open(tmp, "wb") as fh:
            end = time.time() + timeout
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                h.update(chunk)
                fh.write(chunk)
                if time.time() > end:
                    raise RuntimeError(f"download took longer than {int(timeout // 60)} min")
        got = h.hexdigest()
        if got != want_sha:
            raise RuntimeError(f"ffmpeg download checksum mismatch ({got[:12]}… ≠ {want_sha[:12]}…) — not used")
        os.replace(str(tmp), str(dest))
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return str(dest)


def _ff_extract(archive, asset, dest_dir):
    """Copy bin/ffmpeg(.exe) + bin/ffprobe(.exe) out of a BtbN archive into dest_dir. Returns ffmpeg path."""
    nt_names = asset.endswith(".zip")
    want = _ff_exe_names(nt_names)
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    got = {}

    def _take(name, fobj):
        out = dest_dir / name
        with open(out, "wb") as fh:
            shutil.copyfileobj(fobj, fh, 1 << 20)
        if os.name != "nt":
            os.chmod(str(out), 0o755)
        got[name] = str(out)
    if nt_names:
        import zipfile as _zip
        with _zip.ZipFile(str(archive)) as z:
            for n in z.namelist():
                parts = n.replace("\\", "/").split("/")
                if len(parts) >= 2 and parts[-2] == "bin" and parts[-1] in want and parts[-1] not in got:
                    with z.open(n) as src:
                        _take(parts[-1], src)
    else:
        import tarfile as _tar
        with _tar.open(str(archive), mode="r:*") as t:
            for m in t.getmembers():
                parts = m.name.split("/")
                if m.isfile() and len(parts) >= 2 and parts[-2] == "bin" and parts[-1] in want \
                        and parts[-1] not in got:
                    _take(parts[-1], t.extractfile(m))
    if want[0] not in got:
        raise RuntimeError(f"{want[0]} not found in {asset}")
    return got[want[0]]


def _ff_verify(ff):
    """Return (version, None) when this ffmpeg runs and can write OGG audio, else (None, problem)."""
    import tempfile as _tmpff
    rc, out = _sl_run([ff, "-hide_banner", "-version"], timeout=60)
    m = re.search(r"ffmpeg version (\S+)", out or "")
    if rc != 0 or not m:
        return None, f"ffmpeg -version failed (exit {rc}): {_short(out, 160)}"
    with _tmpff.TemporaryDirectory(prefix="tar-ffcheck-") as td:
        last = ""
        for codec in (["-c:a", "libvorbis", "-q:a", "5"], ["-c:a", "libopus", "-b:a", "128k"]):
            o = os.path.join(td, "check.ogg")
            rc, last = _sl_run([ff, "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi",
                                "-i", "sine=frequency=440:duration=1"] + codec + [o], timeout=120)
            if rc == 0 and os.path.isfile(o) and os.path.getsize(o) > 0:
                return m.group(1), None
        return None, f"ffmpeg can't write OGG audio: {_short(last, 160)}"


def ff_private_build(plat=None, fetch_text=None, download=None, verify=None):
    """Download + verify + switch to the helper's own ffmpeg. Returns (ok, message). Old copy stays until
    the new one is verified."""
    plat = plat or ff_platform()
    fetch_text = fetch_text or (lambda url: fetch_url_text(url, timeout=30))
    download = download or _ff_download
    verify = verify or _ff_verify
    if not plat:
        return False, "no portable ffmpeg for this kind of computer"
    root = ff_private_root()
    root.mkdir(parents=True, exist_ok=True)
    try:
        free = shutil.disk_usage(str(root)).free
        if free < FF_PRIVATE_MIN_FREE:
            return False, f"only {free // 1048576} MB free in {root} (needs about {FF_PRIVATE_MIN_FREE // 1048576} MB)"
    except OSError:
        pass
    asset, sha, ver = ff_pick_asset(fetch_text(FF_BASE_URL + "checksums.sha256"), plat)
    if not asset:
        return False, f"no {plat} ffmpeg build listed in checksums.sha256"
    _ff_set(asset=asset)
    arc = root / ("download-" + asset)
    name = "build-" + time.strftime("%Y%m%d-%H%M%S")
    bdir = root / name
    try:
        download(FF_BASE_URL + asset, arc, sha)
        ff = _ff_extract(arc, asset, bdir)
    except Exception as e:
        shutil.rmtree(str(bdir), ignore_errors=True)
        return False, f"{type(e).__name__}: {e}"
    finally:
        try:
            arc.unlink()
        except OSError:
            pass
    fver, bad = verify(ff)
    if bad:
        shutil.rmtree(str(bdir), ignore_errors=True)
        return False, bad
    prev = ff_private_info()
    doc = {"dir": name, "version": fver, "asset": asset, "sha256": sha, "at": time.time(), "helper": HELPER_VERSION}
    tmp = root / "current.json.partial"
    tmp.write_text(json.dumps(doc, indent=1), encoding="utf-8")
    os.replace(str(tmp), str(root / "current.json"))
    _FF_PRIV_CACHE.update(mtime=None, bin=None)
    for d in root.glob("build-*"):
        if d.name != name:
            shutil.rmtree(str(d), ignore_errors=True)  # a busy .exe on Windows just stays until next time
    if prev:
        log(f"ffmpeg private copy: replaced {prev.get('dir')} ({prev.get('version')})")
    return True, f"ffmpeg {fver} ({asset}, sha256 ok)"


def ffmpeg_setup_tick(now=None):
    """One step of the missing-ffmpeg setup. Returns seconds until the next step."""
    now = time.time() if now is None else now
    _ff_set(lastCheckAt=now)
    if which_ffmpeg_system():
        _ff_set(state="system", waitingFor=None, lastError=None, nextCheckAt=now + FF_SETUP_CHECK_SECS)
        return FF_SETUP_CHECK_SECS
    pb = ff_private_bin()
    if pb:
        with FF_SETUP_LOCK:
            known = FF_SETUP.get("state") == "private" and FF_SETUP.get("binChecked") == pb
        if not known:
            v, bad = _ff_verify(pb)
            if bad:
                ff_private_disable(bad)
                pb = None
            else:
                info = ff_private_info() or {}
                _ff_set(state="private", version=v, asset=info.get("asset"), installedAt=info.get("at"),
                        binChecked=pb, waitingFor=None, lastError=None)
        if pb:
            _ff_set(nextCheckAt=now + FF_SETUP_CHECK_SECS)
            return FF_SETUP_CHECK_SECS
    if FF_PRIVATE_ENV_OFF:
        _ff_set(state="off", waitingFor=None, nextCheckAt=now + FF_SETUP_CHECK_SECS,
                lastResult="ffmpeg not found (automatic ffmpeg setup off)")
        return FF_SETUP_CHECK_SECS
    plat = ff_platform()
    if not plat:
        hint = "brew install ffmpeg" if sys.platform == "darwin" else "install ffmpeg"
        _ff_set(state="unsupported", waitingFor=None, nextCheckAt=now + FF_SETUP_CHECK_SECS,
                lastResult=f"ffmpeg not found — {hint}")
        return FF_SETUP_CHECK_SECS
    with FF_SETUP_LOCK:
        fails = dict(FF_SETUP.get("fails") or {})
        asset = FF_SETUP.get("asset")
    if asset and int(fails.get(asset) or 0) >= FF_SETUP_MAX_FAILS:
        _ff_set(state="error", waitingFor=None, nextCheckAt=now + FF_SETUP_RETRY_SECS * 6)
        return FF_SETUP_RETRY_SECS * 6
    busy = update_busy_reason()
    if busy or not update_idle_settled(now):
        why = busy or "just finished work — waiting a few idle minutes"
        with FF_SETUP_LOCK:
            changed = FF_SETUP.get("waitingFor") != why
        if changed:
            log(f"ffmpeg setup: ffmpeg not found — will set up the helper's own copy when idle ({why})")
        _ff_set(state="waiting-idle", waitingFor=why, lastResult="ffmpeg not found",
                nextCheckAt=now + AUTO_UPDATE_BUSY_SECS)
        STATUS_FILE_WAKE.set()
        return AUTO_UPDATE_BUSY_SECS
    _ff_set(state="downloading", waitingFor=None)
    STATUS_FILE_WAKE.set()
    log(f"ffmpeg setup: ffmpeg not found — setting up a portable ffmpeg in {ff_private_root()}")
    FF_SETUP_BUSY.set()
    try:
        ok, msg = ff_private_build(plat)
    except Exception as e:
        ok, msg = False, f"{type(e).__name__}: {e}"
    finally:
        FF_SETUP_BUSY.clear()
    if ok:
        info = ff_private_info() or {}
        log(f"ffmpeg setup: now using the helper's own {msg}")
        _ff_set(state="private", version=info.get("version"), asset=info.get("asset"), installedAt=info.get("at"),
                binChecked=ff_private_bin(), lastResult=f"set up {msg}", lastError=None,
                nextCheckAt=now + FF_SETUP_CHECK_SECS)
        STATUS_FILE_WAKE.set()
        return FF_SETUP_CHECK_SECS
    with FF_SETUP_LOCK:
        a = FF_SETUP.get("asset") or "?"
        FF_SETUP.setdefault("fails", {})[a] = int((FF_SETUP.get("fails") or {}).get(a) or 0) + 1
    log(f"ffmpeg setup: couldn't set up ffmpeg — {msg}; retry in {int(FF_SETUP_RETRY_SECS // 60)} min")
    _ff_set(state="error", lastError=f"couldn't set up ffmpeg: {msg}", lastResult="ffmpeg not found",
            nextCheckAt=now + FF_SETUP_RETRY_SECS)
    STATUS_FILE_WAKE.set()
    return FF_SETUP_RETRY_SECS


def ffmpeg_setup_loop():
    FF_SETUP_WAKE.wait(FF_SETUP_FIRST_SECS)
    FF_SETUP_WAKE.clear()
    while True:
        wait = FF_SETUP_CHECK_SECS
        try:
            wait = ffmpeg_setup_tick()
        except Exception as e:
            log(f"ffmpeg setup loop error: {e}")
            _ff_set(state="error", lastError=f"ffmpeg setup error: {e}")
            wait = FF_SETUP_RETRY_SECS
        FF_SETUP_WAKE.wait(max(1.0, float(wait)))
        FF_SETUP_WAKE.clear()


def ffmpeg_setup_snapshot():
    with FF_SETUP_LOCK:
        s = dict(FF_SETUP)
    s.pop("fails", None)
    s.pop("binChecked", None)
    s["envDisabled"] = FF_PRIVATE_ENV_OFF
    s["busy"] = FF_SETUP_BUSY.is_set()
    s["dir"] = str(ff_private_root())
    try:
        s["path"] = which_ffmpeg()
        s["private"] = bool(s["path"]) and s["path"] == ff_private_bin()
    except Exception:
        s["path"], s["private"] = None, False
    return s


def ffmpeg_status_line(s):
    """One plain-English line for the Recorder status file."""
    s = s or {}
    st = s.get("state")
    if s.get("path") and s.get("private"):
        return f"ffmpeg {s.get('version') or ''}".rstrip() + f" — the helper's own copy ({s.get('asset') or '?'})"
    if s.get("path"):
        return "ffmpeg: installed"
    if st == "waiting-idle":
        return f"ffmpeg: NOT FOUND — the helper sets up its own copy when idle ({s.get('waitingFor')})"
    if st == "downloading":
        return "ffmpeg: NOT FOUND — downloading a portable ffmpeg now…"
    if st == "error":
        return "ffmpeg: NOT FOUND — " + (s.get("lastError") or "setup failed") + " (recordings are .ts until fixed)"
    if st in ("unsupported", "off"):
        return "ffmpeg: NOT FOUND — " + (s.get("lastResult") or "install ffmpeg") + " (recordings are .ts)"
    return "ffmpeg: NOT FOUND — first automatic setup check a few minutes after the helper starts"


def _sl_find_python_any(spec):
    """v6.66 (no streamlink at all): the helper's own Python first, if it is new enough, then the others."""
    exe = sys.executable or ""
    if exe and os.name == "nt" and os.path.basename(exe).lower() == "pythonw.exe":
        alt = os.path.join(os.path.dirname(exe), "python.exe")
        if os.path.isfile(alt):
            exe = alt
    if exe and "/windowsapps/" not in exe.replace("\\", "/").lower():
        v = _sl_python_version(exe)
        if v and _py_satisfies(spec, v):
            return exe, v
    return sl_find_newer_python(spec)


def sl_provision_allowed():
    return not (TOOLS_PROVISION_ENV_OFF or SL_PRIVATE_ENV_OFF or SL_UPDATE_ENV_OFF)


def _sl_missing_tick(s, now, last):
    """v6.66: streamlink isn't installed at all → build the helper's own copy when idle."""
    target = s.get("latest")
    key = SL_PRIVATE_KEY + ":missing:" + str(target)
    fails = int((s.get("fails") or {}).get(key) or 0)
    if not target or fails >= SL_UPDATE_MAX_FAILS:
        _sl_set(state="missing", lastResult="streamlink not found", waitingFor=None,
                nextCheckAt=last + SL_UPDATE_RETRY_SECS)
        return max(1.0, last + SL_UPDATE_RETRY_SECS - now)
    busy = update_busy_reason()
    if busy or not update_idle_settled(now):
        why = busy or "just finished work — waiting a few idle minutes"
        if s.get("waitingFor") != why:
            log(f"streamlink setup: streamlink not found — will set up streamlink {target} when idle ({why})")
        _sl_set(state="private-waiting", waitingFor=why, lastResult="streamlink not found",
                nextCheckAt=now + AUTO_UPDATE_BUSY_SECS)
        STATUS_FILE_WAKE.set()
        return AUTO_UPDATE_BUSY_SECS
    _sl_set(state="private-building", waitingFor=None)
    STATUS_FILE_WAKE.set()
    log(f"streamlink setup: streamlink not found — setting up the helper's own streamlink {target}")
    SL_UPGRADING.set()
    try:
        ok, msg = sl_private_build(s.get("latestRequiresPython") or ">=3.10", target, find_python=_sl_find_python_any)
    except Exception as e:
        ok, msg = False, f"{type(e).__name__}: {e}"
    finally:
        SL_UPGRADING.clear()
    if ok:
        log(f"streamlink setup: now using the helper's own {msg} (verified: Twitch plugin + recorder options)")
        info = streamlink_inspect()
        _sl_set(state="up-to-date", installed=info.get("installed") or target, kind=info.get("kind"),
                python=info.get("python"), pythonVersion=info.get("pythonVersion"), hint=info.get("hint"),
                latestCompatible=target, lastResult=f"set up {msg}", lastError=None,
                lastUpgradeAt=time.time(), lastUpgradeFrom="none", lastUpgradeTo=target,
                installedReleasedAt=None, nextCheckAt=now + SL_UPDATE_EVERY_SECS, lastCheckAt=now)
        STATUS_FILE_WAKE.set()
        return SL_UPDATE_EVERY_SECS
    with SL_UPDATE_LOCK:
        SL_UPDATE.setdefault("fails", {})[key] = fails + 1
    log(f"streamlink setup: couldn't set up streamlink {target} — {msg}; retry in {int(SL_UPDATE_RETRY_SECS // 60)} min")
    _sl_set(state="missing", lastResult="streamlink not found", waitingFor=None,
            lastError=f"couldn't set up streamlink {target} by itself: {msg}", nextCheckAt=now + SL_UPDATE_RETRY_SECS)
    STATUS_FILE_WAKE.set()
    return SL_UPDATE_RETRY_SECS


def sl_install_hint():
    """v6.66: what to tell the page / status file while streamlink is missing."""
    with SL_UPDATE_LOCK:
        st, err, why = SL_UPDATE.get("state"), SL_UPDATE.get("lastError"), SL_UPDATE.get("waitingFor")
    if st == "private-building":
        return "the helper is setting up its own streamlink now…"
    if st == "private-waiting":
        return f"the helper sets up its own streamlink when idle ({why})"
    if err and "by itself" in str(err):
        return "pip install streamlink (" + _short(str(err), 200) + ")"
    if sl_provision_allowed():
        return "pip install streamlink — or wait: the helper sets up its own copy a few minutes after it starts"
    return "pip install streamlink"


def _self_test_streamlink_update():
    """v6.55: requires_python check, PyPI pick, tick decisions (idle wait, upgrade, rollback, manual)."""
    assert _py_satisfies(">=3.10", "3.9.6") is False
    assert _py_satisfies(">=3.10", "3.12.1") is True
    assert _py_satisfies(">=3.9", "3.9.6") is True
    assert _py_satisfies(">=3.8, !=3.9.*, <4", "3.9.6") is False
    assert _py_satisfies("~=3.9", "3.13.0") is True and _py_satisfies("", "2.7.0") is True
    doc = {"releases": {
        "6.5.0": [{"requires_python": ">=3.8", "upload_time": "2024-01-01T00:00:00"}],
        "7.6.0": [{"requires_python": ">=3.9", "upload_time": "2025-09-08T17:20:57"}],
        "8.6.2": [{"requires_python": ">=3.10", "upload_time": "2026-10-07T19:50:40"}],
        "9.0.0b1": [{"requires_python": ">=3.10"}],
        "9.0.0": [{"requires_python": ">=3.10", "yanked": True}],
    }}
    lat = streamlink_latest("3.9.6", doc=doc)
    assert lat["latest"] == "8.6.2" and lat["latestCompatible"] == "7.6.0", lat
    assert streamlink_latest("3.12.0", doc=doc)["latestCompatible"] == "8.6.2"
    g = globals()
    saved = {k: g[k] for k in ("streamlink_inspect", "streamlink_latest", "streamlink_upgrade",
                               "update_busy_reason", "update_idle_settled", "streamlink_cli_version",
                               "sl_private_build")}
    g["sl_private_build"] = lambda *a, **k: (False, "self-test: no private build")  # v6.59: never build for real
    with SL_UPDATE_LOCK:
        saved_state = dict(SL_UPDATE)
        saved_state["fails"] = dict(SL_UPDATE.get("fails") or {})
    with PIPELINE_LOCK:
        saved_pref = PIPELINE.get("streamlinkUpdate", True)
        PIPELINE["streamlinkUpdate"] = True
    calls = []
    env = {"info": {"installed": "6.5.0", "kind": "pip-user", "python": "/x/python3", "pythonVersion": "3.12.1",
                    "hint": None},
           "busy": "recording whistleface", "ok": (True, "streamlink 6.5.0 → 8.6.2")}

    def _reset():
        with SL_UPDATE_LOCK:
            SL_UPDATE.update(state="starting", lastCheckAt=0.0, lastError=None, lastResult=None, fails={},
                             waitingFor=None, lastUpgradeTo=None, checkNow=False)
    try:
        g["streamlink_inspect"] = lambda sl=None: dict(env["info"])
        g["streamlink_latest"] = lambda pyver=None, doc=None: streamlink_latest_real(pyver, doc=doc_)
        streamlink_latest_real, doc_ = saved["streamlink_latest"], doc
        g["update_busy_reason"] = lambda: env["busy"]
        g["update_idle_settled"] = lambda now=None: True
        g["streamlink_cli_version"] = lambda sl=None: env["info"]["installed"]

        def _fake_up(info, target):
            calls.append((info.get("installed"), target, info.get("kind")))
            return env["ok"]
        g["streamlink_upgrade"] = _fake_up
        _reset()
        # recording → wait, never upgrade mid-stream
        assert streamlink_update_tick() == AUTO_UPDATE_BUSY_SECS
        assert SL_UPDATE["state"] == "waiting-idle" and not calls, SL_UPDATE
        assert "upgrading when idle" in streamlink_status_line(streamlink_update_snapshot())
        # idle → upgrade to newest compatible
        env["busy"] = None
        streamlink_update_tick()
        assert calls == [("6.5.0", "8.6.2", "pip-user")], calls
        assert SL_UPDATE["state"] == "up-to-date" and SL_UPDATE["lastUpgradeTo"] == "8.6.2", SL_UPDATE
        # failed upgrade (rolled back) → error, retry later, give up after SL_UPDATE_MAX_FAILS
        _reset()
        calls.clear()
        env["ok"] = (False, "pip install failed (exit 1): boom; kept streamlink 6.5.0")
        for _i in range(SL_UPDATE_MAX_FAILS + 2):
            with SL_UPDATE_LOCK:
                SL_UPDATE["lastCheckAt"] = 0.0
            streamlink_update_tick()
        assert len(calls) == SL_UPDATE_MAX_FAILS, calls
        assert SL_UPDATE["state"] == "error"
        # Python 3.9 can't run 8.x → no upgrade, clear explanation
        _reset()
        calls.clear()
        env["info"] = dict(env["info"], installed="7.6.0", pythonVersion="3.9.6")
        streamlink_update_tick()
        assert not calls and SL_UPDATE["state"] == "python-too-old", SL_UPDATE
        assert "needs Python >=3.10" in streamlink_status_line(streamlink_update_snapshot())
        # Homebrew copy → never touched, hint shown
        _reset()
        env["info"] = {"installed": "6.5.0", "kind": "homebrew", "python": None, "pythonVersion": None,
                       "hint": _sl_manual_hint("homebrew")}
        streamlink_update_tick()
        assert not calls and SL_UPDATE["state"] == "outdated-manual", SL_UPDATE
        assert "brew upgrade streamlink" in streamlink_status_line(streamlink_update_snapshot())
        # pref off → report only
        _reset()
        env["info"] = {"installed": "6.5.0", "kind": "pip", "python": "/x/py", "pythonVersion": "3.12.0", "hint": None}
        with PIPELINE_LOCK:
            PIPELINE["streamlinkUpdate"] = False
        streamlink_update_tick()
        assert not calls and SL_UPDATE["state"] == "off", SL_UPDATE
    finally:
        g.update(saved)
        with SL_UPDATE_LOCK:
            SL_UPDATE.clear()
            SL_UPDATE.update(saved_state)
        with PIPELINE_LOCK:
            PIPELINE["streamlinkUpdate"] = saved_pref
    # recording start doesn't wait when no upgrade is running
    t0 = time.time()
    wait_streamlink_upgrade(5)
    assert time.time() - t0 < 1


def _self_test_v659():
    """v6.59: private streamlink on a newer Python — uv asset names, pointer/fallback, tick decisions, build."""
    import tempfile as _tmp59
    assert _uv_asset("Darwin", "arm64") == "uv-aarch64-apple-darwin.tar.gz"
    assert _uv_asset("Darwin", "x86_64") == "uv-x86_64-apple-darwin.tar.gz"
    assert _uv_asset("Windows", "AMD64") == "uv-x86_64-pc-windows-msvc.zip"
    assert _uv_asset("Linux", "aarch64") == "uv-aarch64-unknown-linux-gnu.tar.gz"
    g = globals()
    names = ("streamlink_inspect", "streamlink_latest", "streamlink_upgrade", "update_busy_reason",
             "update_idle_settled", "streamlink_cli_version", "sl_private_build", "_sl_verify", "_sl_run")
    saved = {k: g[k] for k in names}
    with SL_UPDATE_LOCK:
        saved_state = dict(SL_UPDATE)
        saved_state["fails"] = dict(SL_UPDATE.get("fails") or {})
    with PIPELINE_LOCK:
        saved_pref = PIPELINE.get("streamlinkUpdate", True)
        PIPELINE["streamlinkUpdate"] = True
    prev_env = os.environ.get("TWITCH_RECORDER_PRIVATE_STREAMLINK_DIR")
    doc = {"releases": {"7.6.0": [{"requires_python": ">=3.9", "upload_time": "2025-09-08T00:00:00"}],
                        "8.6.2": [{"requires_python": ">=3.10", "upload_time": "2026-10-07T00:00:00"}]}}
    lat_real = saved["streamlink_latest"]
    try:
        with _tmp59.TemporaryDirectory(prefix="tar-slpriv-") as td:
            os.environ["TWITCH_RECORDER_PRIVATE_STREAMLINK_DIR"] = td
            _SL_PRIV_CACHE.update(mtime=None, bin=None)
            assert sl_private_bin() is None and which_streamlink() == which_streamlink_system()
            # pointer → private bin wins; missing file → ignored; disable → back to system
            venv = Path(td) / "venv-x"
            _vpy, vsl = _sl_venv_paths(venv)
            vsl.parent.mkdir(parents=True)
            vsl.write_text("#!/bin/sh\n", encoding="utf-8")
            (Path(td) / "current.json").write_text(json.dumps({"dir": "venv-x", "version": "8.6.2"}), encoding="utf-8")
            assert sl_private_bin() == str(vsl) and which_streamlink() == str(vsl)
            assert sl_private_snapshot()["active"] is True
            sl_private_disable("self-test")
            assert sl_private_bin() is None and (Path(td) / "current.json.off").is_file()
            shutil.rmtree(str(venv))
            # tick: Python 3.9 + newest needs 3.10 → wait while busy, build when idle, 3 failures max
            env = {"info": {"installed": "7.6.0", "kind": "pip", "python": "/x/py", "pythonVersion": "3.9.6",
                            "hint": None}, "busy": "recording whistleface", "ok": (True, "streamlink 8.6.2 on test")}
            calls = []
            g["streamlink_inspect"] = lambda sl=None: dict(env["info"])
            g["streamlink_latest"] = lambda pyver=None, doc=None: lat_real(pyver, doc=doc_)
            doc_ = doc
            g["update_busy_reason"] = lambda: env["busy"]
            g["update_idle_settled"] = lambda now=None: True
            g["streamlink_cli_version"] = lambda sl=None: env["info"]["installed"]
            g["streamlink_upgrade"] = lambda info, target: (_ for _ in ()).throw(AssertionError("no pip upgrade"))

            def _fake_build(spec, version, **kw):
                calls.append((spec, version))
                return env["ok"]
            g["sl_private_build"] = _fake_build

            def _reset():
                with SL_UPDATE_LOCK:
                    SL_UPDATE.update(state="starting", lastCheckAt=0.0, lastError=None, lastResult=None, fails={},
                                     waitingFor=None, lastUpgradeTo=None, checkNow=False)
            _reset()
            assert streamlink_update_tick() == AUTO_UPDATE_BUSY_SECS and not calls
            assert SL_UPDATE["state"] == "private-waiting", SL_UPDATE
            assert "newer Python when idle" in streamlink_status_line(streamlink_update_snapshot())
            env["busy"] = None
            streamlink_update_tick()
            assert calls == [(">=3.10", "8.6.2")], calls
            assert SL_UPDATE["state"] == "up-to-date" and SL_UPDATE["lastUpgradeTo"] == "8.6.2", SL_UPDATE
            _reset()
            calls.clear()
            env["ok"] = (False, "no network")
            for _i in range(SL_UPDATE_MAX_FAILS + 2):
                streamlink_update_tick()
            assert len(calls) == SL_UPDATE_MAX_FAILS, calls
            assert SL_UPDATE["state"] == "python-too-old"
            assert "couldn't set up streamlink 8.6.2" in streamlink_status_line(streamlink_update_snapshot())
            # pref off → no build, old hint
            _reset()
            calls.clear()
            with PIPELINE_LOCK:
                PIPELINE["streamlinkUpdate"] = False
            streamlink_update_tick()
            assert not calls and SL_UPDATE["state"] == "python-too-old"
            assert "install a newer Python" in streamlink_status_line(streamlink_update_snapshot())
            with PIPELINE_LOCK:
                PIPELINE["streamlinkUpdate"] = True
            # build path with fakes: found Python → venv → pip → verify → pointer switched; failure leaves nothing
            g["sl_private_build"] = saved["sl_private_build"]
            ran = []

            def _fake_run(cmd, timeout=60, extra_env=None):
                ran.append(cmd)
                if cmd[1:3] == ["-m", "venv"]:
                    py, sl = _sl_venv_paths(cmd[3])
                    py.parent.mkdir(parents=True, exist_ok=True)
                    py.write_text("", encoding="utf-8")
                    sl.write_text("", encoding="utf-8")
                    return 0, ""
                if "-c" in cmd:
                    return 0, "PYV=3.12.4"
                return 0, "ok"
            g["_sl_run"] = _fake_run
            g["_sl_verify"] = lambda expected, sl=None: None
            ok, msg = sl_private_build(">=3.10", "8.6.2", find_python=lambda spec: ("/opt/py3.12", "3.12.4"),
                                       get_uv=lambda root: (_ for _ in ()).throw(AssertionError("no uv")))
            assert ok and "Python 3.12.4" in msg, msg
            assert any(c[-1] == "streamlink==8.6.2" for c in ran), ran
            assert sl_private_bin() and sl_private_info()["version"] == "8.6.2"
            first = sl_private_info()["dir"]
            g["_sl_verify"] = lambda expected, sl=None: "the new streamlink's Twitch plugin doesn't handle twitch.tv URLs"
            time.sleep(1.1)
            ok, msg = sl_private_build(">=3.10", "8.6.3", find_python=lambda spec: ("/opt/py3.12", "3.12.4"))
            assert not ok and "Twitch plugin" in msg
            assert sl_private_info()["dir"] == first and len(list(Path(td).glob("venv-*"))) == 1
            # no newer Python → uv path with managed Python
            g["_sl_verify"] = lambda expected, sl=None: None
            ran.clear()

            def _fake_run_uv(cmd, timeout=60, extra_env=None):
                ran.append((cmd, extra_env))
                if len(cmd) > 1 and cmd[1] == "venv":
                    py, sl = _sl_venv_paths(cmd[-1])
                    py.parent.mkdir(parents=True, exist_ok=True)
                    py.write_text("", encoding="utf-8")
                    sl.write_text("", encoding="utf-8")
                    return 0, ""
                return _fake_run(cmd, timeout)
            g["_sl_run"] = _fake_run_uv
            time.sleep(1.1)
            ok, msg = sl_private_build(">=3.10", "8.6.2", find_python=lambda spec: (None, None),
                                       get_uv=lambda root: "/fake/uv")
            assert ok and "uv" in msg, msg
            uvc = [r for r in ran if r[0][0] == "/fake/uv"][0]
            assert "--managed-python" in uvc[0] and uvc[1]["UV_PYTHON_INSTALL_DIR"].startswith(td)
            assert len(list(Path(td).glob("venv-*"))) == 1
    finally:
        g.update(saved)
        if prev_env is None:
            os.environ.pop("TWITCH_RECORDER_PRIVATE_STREAMLINK_DIR", None)
        else:
            os.environ["TWITCH_RECORDER_PRIVATE_STREAMLINK_DIR"] = prev_env
        _SL_PRIV_CACHE.update(mtime=None, bin=None)
        with SL_UPDATE_LOCK:
            SL_UPDATE.clear()
            SL_UPDATE.update(saved_state)
        with PIPELINE_LOCK:
            PIPELINE["streamlinkUpdate"] = saved_pref


def _self_test_go_live_schedule():
    """v6.52: learned go-live windows from filenames, wrap past midnight, armed gating."""
    import tempfile as _tmp_gl
    global REC_DIR, PIPELINE_FILE
    prev_rec = REC_DIR
    prev_pf = PIPELINE_FILE
    with PIPELINE_LOCK:
        prev_hist = dict(PIPELINE.get("goLiveHistory") or {})
        prev_sched = PIPELINE.get("keepAwakeSchedule", True)
    with STATUS_FILE_LOCK:
        prev_page = dict(PAGE_SEEN)
    prev_cache = dict(KA_SCHED_CACHE)
    try:
        with _tmp_gl.TemporaryDirectory(prefix="tar-golive-") as td:
            REC_DIR = Path(td)
            PIPELINE_FILE = REC_DIR / ".drive-pipeline.json"  # never touch the real prefs file
            with PIPELINE_LOCK:
                PIPELINE["goLiveHistory"] = {}
                PIPELINE["keepAwakeSchedule"] = True
            now = time.time()
            # three past Fridays ~6:49-7:05 PM, one 1:10 AM restart segment (belongs to Friday night),
            # one lone Tuesday (not enough samples)
            fri = datetime.datetime.fromtimestamp(now).replace(hour=12, minute=0, second=0, microsecond=0)
            while fri.weekday() != 4:
                fri -= datetime.timedelta(days=1)
            for wk, (h, m) in enumerate(((18, 49), (19, 5), (18, 55))):
                d = fri - datetime.timedelta(days=7 * (wk + 1))
                t = d.replace(hour=h, minute=m)
                (REC_DIR / f"whistleface-{t.strftime('%a-%Y-%m-%dT%H-%M-%S')}.ogg").write_bytes(b"x" * KA_SCHED_MIN_BYTES)
            late = (fri - datetime.timedelta(days=6)).replace(hour=1, minute=10)  # Sat 1:10 AM
            (REC_DIR / f"whistleface-{late.strftime('%a-%Y-%m-%dT%H-%M-%S')}.ogg").write_bytes(b"x" * KA_SCHED_MIN_BYTES)
            (REC_DIR / f"whistleface-{late.strftime('%a-%Y-%m-%dT%H-%M-%S')}-music.ogg").write_bytes(b"x" * KA_SCHED_MIN_BYTES)
            tue = (fri - datetime.timedelta(days=10)).replace(hour=15)
            (REC_DIR / f"whistleface-{tue.strftime('%a-%Y-%m-%dT%H-%M-%S')}.ogg").write_bytes(b"x" * KA_SCHED_MIN_BYTES)
            (REC_DIR / "whistleface-Fri-2026-01-02T18-00-00.ogg").write_bytes(b"x")  # tiny crumb / too old
            starts = go_live_starts(now, force=True)
            assert len(starts.get("whistleface") or []) == 5, starts
            wins = learned_go_live_windows(["whistleface"], starts=starts, now=now)
            assert [w["weekdayName"] for w in wins] == ["Fri"], wins
            w = wins[0]
            assert w["samples"] == 3 and w["typical"] == "6:55 PM", w
            assert w["from"] == "4:49 PM" and w["to"] == "8:35 PM", w
            in_win = fri.replace(hour=17, minute=30).timestamp()
            out_win = fri.replace(hour=13, minute=0).timestamp()
            assert _window_bounds_now(w, in_win) and not _window_bounds_now(w, out_win)
            # history persisted so deleted files still count
            for f in list(REC_DIR.iterdir()):
                f.unlink()
            assert len(go_live_starts(now, force=True).get("whistleface") or []) == 5
            # armed gating: fresh page heartbeat with whistleface armed → reason; not armed → none
            with STATUS_FILE_LOCK:
                PAGE_SEEN["at"] = in_win
                PAGE_SEEN["armed"] = ["whistleface"]
            r = keep_awake_schedule_reason(in_win)
            assert r and "whistleface usually goes live Fri" in r, r
            assert keep_awake_schedule_reason(out_win) is None
            with STATUS_FILE_LOCK:
                PAGE_SEEN["armed"] = ["sweetdeesauce"]
            assert keep_awake_schedule_reason(in_win) is None
            with STATUS_FILE_LOCK:
                PAGE_SEEN["armed"] = ["whistleface"]
            with PIPELINE_LOCK:
                PIPELINE["keepAwakeSchedule"] = False
            assert keep_awake_schedule_reason(in_win) is None
            snap = keep_awake_schedule_snapshot(in_win)
            assert snap["enabled"] is False and snap["windows"], snap
    finally:
        REC_DIR = prev_rec
        PIPELINE_FILE = prev_pf
        with PIPELINE_LOCK:
            PIPELINE["goLiveHistory"] = prev_hist
            PIPELINE["keepAwakeSchedule"] = prev_sched
        with STATUS_FILE_LOCK:
            PAGE_SEEN.clear()
            PAGE_SEEN.update(prev_page)
        KA_SCHED_CACHE.clear()
        KA_SCHED_CACHE.update(prev_cache)


def self_test():
    """v6.43: `python twitch-recorder-server.py --self-test` — exercise the module without binding
    the port or starting threads (used by apply_update before swapping in a download)."""
    global _auto_restart_scheduled, SELF_TEST_MODE
    _auto_restart_scheduled = True  # a self-test must never restart anything
    SELF_TEST_MODE = True  # v6.72: never rewrite the real prefs file from a self-test
    _pipeline_load()
    h = health_payload()
    status_payload()
    render_status_text(build_status_doc())
    auto_update_snapshot()
    json.dumps(h)
    assert issubclass(Handler, http.server.BaseHTTPRequestHandler)
    # v6.46: stale page heartbeat → restart grace on; fresh empty armed → off; armed → on
    with STATUS_FILE_LOCK:
        prev_at, prev_armed = PAGE_SEEN.get("at"), list(PAGE_SEEN.get("armed") or [])
        PAGE_SEEN["at"] = time.time() - max(float(PAGE_HEARTBEAT_STALE_SECS), 1) - 5
        PAGE_SEEN["armed"] = []
    assert restart_grace_applies("whistleface") is True
    with STATUS_FILE_LOCK:
        PAGE_SEEN["at"] = time.time()
        PAGE_SEEN["armed"] = []
    assert restart_grace_applies("whistleface") is False
    with STATUS_FILE_LOCK:
        PAGE_SEEN["armed"] = ["whistleface"]
    assert restart_grace_applies("whistleface") is True
    with STATUS_FILE_LOCK:
        PAGE_SEEN["at"] = prev_at
        PAGE_SEEN["armed"] = prev_armed
    # v6.48: release a fake ACTIVE slot that is in restart grace (no streamlink)
    fake_u = "selftestgrace"
    with LOCK:
        prev_fake = ACTIVE.pop(fake_u, None)
        ACTIVE[fake_u] = {"proc": None, "file": "", "want": True, "gen": 987654,
                          "retrying": True, "starting": False, "supervised": True,
                          "graceUntil": time.time() + 300}
    try:
        res, st = release_restart_grace(fake_u, "self-test: Helix offline 150s")
        assert st == 200 and res.get("ok") and res.get("released"), res
        with LOCK:
            r = ACTIVE[fake_u]
            assert r.get("graceRelease") is True and float(r.get("graceUntil") or 0) == 0.0
        assert grace_release_reason(fake_u, 987654) == "self-test: Helix offline 150s"
        assert grace_release_reason(fake_u, 1) is None  # other generation untouched
        t0 = time.time()
        assert interruptible_backoff(fake_u, 987654, 30) is True
        assert time.time() - t0 < 2, "interruptible_backoff did not wake on graceRelease"
        res2, _ = release_restart_grace(fake_u, "again")
        assert res2.get("already") is True
        entry = [a for a in status_payload()["active"] if a["username"] == fake_u][0]
        assert entry["graceReleased"] is True and entry["graceUntil"] == 0.0
        with LOCK:
            clear_grace_release_locked(ACTIVE[fake_u])
            ACTIVE[fake_u]["graceUntil"] = time.time() - 1  # grace over → refuse
        res3, st3 = release_restart_grace(fake_u, "late")
        assert st3 == 400 and not res3.get("ok"), res3
        with LOCK:
            ACTIVE[fake_u]["graceUntil"] = time.time() + 300
            ACTIVE[fake_u]["retrying"] = False  # recording again → refuse
        res4, _ = release_restart_grace(fake_u, "live")
        assert not res4.get("ok"), res4
        res5, st5 = release_restart_grace("nobodyhere_xyz", "x")
        assert st5 == 400 and not res5.get("ok")
        res6, st6 = release_restart_grace("bad name!", "x")
        assert st6 == 400 and not res6.get("ok")
    finally:
        with LOCK:
            ACTIVE.pop(fake_u, None)
            if prev_fake is not None:
                ACTIVE[fake_u] = prev_fake
    assert "graceOfflineSecs" in health_payload()
    # v6.57: Twitch ad-break detection from streamlink's log
    _pre = "[cli][info] Opening stream: audio_only (hls)\n[plugins.twitch][info] Will skip ad segments\n" \
           "[plugins.twitch][info] Waiting for pre-roll ads to finish, be patient\n"
    st_a = streamlink_ad_state(None, _pre)
    assert st_a["inAd"] and st_a["preroll"] and st_a["breakSecs"] is None, st_a
    _mid = _pre + "[stream.hls][info] Resuming stream output\n[plugins.twitch][info] Detected advertisement " \
           "break of 120 seconds\n[stream.hls][info] Filtering out segments and pausing stream output\n"
    st_b = streamlink_ad_state(None, _mid)
    assert st_b["inAd"] and not st_b["preroll"] and st_b["breakSecs"] == 120, st_b
    st_c = streamlink_ad_state(None, _mid + "[stream.hls][info] Resuming stream output\n")
    assert not st_c["inAd"], st_c
    assert ad_pause_allowance(st_c, STALL_SECS) == STALL_SECS
    if AD_PAUSE_MAX_SECS:
        assert ad_pause_allowance(st_b, STALL_SECS) == min(AD_PAUSE_MAX_SECS, 120 + STALL_SECS)
        assert ad_pause_allowance(st_a, QUICK_FAIL_SECS) == AD_PAUSE_MAX_SECS
    import tempfile as _tmpf57
    with _tmpf57.TemporaryFile() as _tf:
        _tf.write(_mid.encode()); _tf.flush()
        class _P: pass
        _pp = _P(); _pp._stderr_file = _tf
        pos = _tf.tell()
        assert streamlink_ad_state(_pp)["inAd"]
        assert _tf.tell() == pos  # never moves the offset streamlink writes through
    assert "adPause" in health_payload()
    # v6.47: status_file_snapshot exposes local mirror + driveOk keys
    with STATUS_FILE_LOCK:
        prev_sf = dict(STATUS_FILE)
        STATUS_FILE.update(localLastWrittenAt=time.time(), localTxtPath="/tmp/fake-status.txt",
                           localError=None, lastWrittenAt=0.0, error="Google Drive for Desktop not found")
    snap = status_file_snapshot()
    for k in ("localLastWrittenAt", "localTxtPath", "localError", "driveOk"):
        assert k in snap, f"status_file_snapshot missing {k}"
    assert snap["driveOk"] is False
    assert snap["localTxtPath"] == "/tmp/fake-status.txt"
    da = drive_access_snapshot()
    assert da.get("ok") is False and da.get("kind") in ("missing", "fda", "other")
    # Local mirror write into a temp REC_DIR (Drive may fail; local must succeed)
    import tempfile
    global REC_DIR
    prev_rec = REC_DIR
    try:
        with tempfile.TemporaryDirectory(prefix="tar-status-") as td:
            REC_DIR = Path(td)
            with STATUS_FILE_LOCK:
                STATUS_FILE["error"] = None
                STATUS_FILE["localError"] = None
                STATUS_FILE["localLastWrittenAt"] = 0.0
                STATUS_FILE["localTxtPath"] = None
            write_status_file("self-test")
            folder, txt, js = status_local_paths()
            assert txt.is_file() and js.is_file(), "local status mirror not written"
            snap2 = status_file_snapshot()
            assert snap2.get("localLastWrittenAt"), "localLastWrittenAt not set after write"
            assert snap2.get("localTxtPath") == str(txt)
    finally:
        REC_DIR = prev_rec
        with STATUS_FILE_LOCK:
            STATUS_FILE.clear()
            STATUS_FILE.update(prev_sf)
    # v6.49: solo-watch persistence + stale/fresh decision (no network)
    import tempfile as _tmp_sw
    prev_rec2 = REC_DIR
    with SOLO_WATCH_LOCK:
        prev_sw = {
            "enabled": SOLO_WATCH.get("enabled"),
            "users": dict(SOLO_WATCH.get("users") or {}),
            "active": SOLO_WATCH.get("active"),
            "lastCheckAt": SOLO_WATCH.get("lastCheckAt"),
            "lastError": SOLO_WATCH.get("lastError"),
            "startedByHelper": list(SOLO_WATCH.get("startedByHelper") or []),
            "loggedWatching": SOLO_WATCH.get("loggedWatching"),
        }
    with STATUS_FILE_LOCK:
        prev_page = {"at": PAGE_SEEN.get("at"), "armed": list(PAGE_SEEN.get("armed") or [])}
    try:
        with _tmp_sw.TemporaryDirectory(prefix="tar-solo-") as td:
            REC_DIR = Path(td)
            with SOLO_WATCH_LOCK:
                SOLO_WATCH["enabled"] = True
                SOLO_WATCH["users"] = {}
                SOLO_WATCH["active"] = False
                SOLO_WATCH["startedByHelper"] = []
            # persist + reload
            solo_watch_set_armed_users(["whistleface", "SweetDeeSauce"], explicit_empty=False)
            solo_watch_remember_options("whistleface", quality="best", after_stream=True, send_original=False)
            assert _solo_watch_path().is_file(), "solo-watch json not written"
            with SOLO_WATCH_LOCK:
                SOLO_WATCH["users"] = {}
            solo_watch_load()
            with SOLO_WATCH_LOCK:
                assert "whistleface" in SOLO_WATCH["users"]
                assert SOLO_WATCH["users"]["whistleface"]["quality"] == "best"
                assert SOLO_WATCH["users"]["whistleface"]["sendOriginal"] is False
                assert "sweetdeesauce" in SOLO_WATCH["users"]
            # empty armed clears
            solo_watch_set_armed_users([], explicit_empty=True)
            with SOLO_WATCH_LOCK:
                assert SOLO_WATCH["users"] == {}
            solo_watch_set_armed_users(["whistleface"], explicit_empty=False)
            # decision: fresh page open → not run
            with STATUS_FILE_LOCK:
                PAGE_SEEN["at"] = time.time()
                PAGE_SEEN["armed"] = ["whistleface"]
            ok, why = solo_watch_should_run(now=time.time(), helper_started_at=time.time() - 999)
            assert ok is False and why == "page-open", (ok, why)
            # stale page + armed → run
            with STATUS_FILE_LOCK:
                PAGE_SEEN["at"] = time.time() - max(float(PAGE_HEARTBEAT_STALE_SECS), 1) - 5
            ok, why = solo_watch_should_run(now=time.time(), helper_started_at=time.time() - 999)
            assert ok is True and why == "page-closed", (ok, why)
            # disabled → not run
            solo_watch_set_enabled(False, save=True)
            ok, why = solo_watch_should_run(now=time.time(), helper_started_at=time.time() - 999)
            assert ok is False and why == "disabled", (ok, why)
            solo_watch_set_enabled(True, save=True)
            # never seen + within startup delay → not run
            with STATUS_FILE_LOCK:
                PAGE_SEEN["at"] = 0.0
            ok, why = solo_watch_should_run(now=time.time(), helper_started_at=time.time())
            assert ok is False and why == "startup-delay", (ok, why)
            # never seen + past startup delay → run
            ok, why = solo_watch_should_run(
                now=time.time(),
                helper_started_at=time.time() - max(float(SOLO_WATCH_STARTUP_DELAY_SECS), 1) - 5,
            )
            assert ok is True and why == "page-closed", (ok, why)
            # no armed → not run
            solo_watch_set_armed_users([], explicit_empty=True)
            ok, why = solo_watch_should_run(
                now=time.time(),
                helper_started_at=time.time() - 999,
            )
            assert ok is False and why == "no-armed", (ok, why)
            snap = solo_watch_snapshot()
            assert "enabled" in snap and "users" in snap and "active" in snap
            assert "startedByHelper" in snap and "lastCheckAt" in snap
            assert "soloWatch" in health_payload()
            assert page_heartbeat_is_stale(time.time()) is True  # PAGE_SEEN.at == 0
    finally:
        REC_DIR = prev_rec2
        with SOLO_WATCH_LOCK:
            SOLO_WATCH.clear()
            SOLO_WATCH.update(prev_sw)
        with STATUS_FILE_LOCK:
            PAGE_SEEN["at"] = prev_page["at"]
            PAGE_SEEN["armed"] = prev_page["armed"]
    # v6.50: one copy per stream — manifest matching (temp folder, no Drive needed)
    import tempfile as _tmp_oc
    with _tmp_oc.TemporaryDirectory(prefix="tar-onecopy-") as td:
        tgt = Path(td)
        u, st0 = parse_recording_stamp("whistleface-Fri-2026-10-16T19-02-13-music-part1of7.ogg")
        assert u == "whistleface" and st0, (u, st0)
        assert parse_recording_stamp("not-a-recording.ogg") == (None, None)
        assert find_other_copy(str(tgt), u, st0, 4 * 3600) == (None, None)
        md = _sent_manifest_dir(tgt)
        md.mkdir(parents=True)
        other = "whistleface-Fri-2026-10-16T19-02-41"
        parts = []
        for i in range(1, 3):
            nm = f"{other}-music-part{i}of2.ogg"
            (tgt / nm).write_bytes(b"x" * (100 + i))
            parts.append({"name": nm, "size": 100 + i})
        doc = {"kind": "twitch-recorder-sent-parts", "v": 1, "computer": "OtherBox-SelfTest",
               "base": other, "username": "whistleface", "startEpoch": st0 + 28,
               "durationSecs": 4 * 3600 - 60, "state": "sent", "parts": parts, "updatedAt": time.time()}
        (md / f"{other}__OtherBox-SelfTest.json").write_text(json.dumps(doc), encoding="utf-8")
        k, _d = find_other_copy(str(tgt), "whistleface", st0, 4 * 3600)
        assert k == "sent", k
        # ours is much longer (other missed ~40 min) → still send ours
        assert find_other_copy(str(tgt), "whistleface", st0, 4 * 3600 + 2400)[0] is None
        # different streamer / different day → not covered
        assert find_other_copy(str(tgt), "sweetdeesauce", st0, 4 * 3600)[0] is None
        assert find_other_copy(str(tgt), "whistleface", st0 + 2 * 86400, 4 * 3600)[0] is None
        # a part removed from Drive → not covered
        (tgt / parts[1]["name"]).unlink()
        assert find_other_copy(str(tgt), "whistleface", st0, 4 * 3600)[0] is None
        # fresh "sending" claim → wait; stale claim → ignore
        doc["state"] = "sending"
        (md / f"{other}__OtherBox-SelfTest.json").write_text(json.dumps(doc), encoding="utf-8")
        assert find_other_copy(str(tgt), "whistleface", st0, 4 * 3600)[0] == "sending"
        assert find_other_copy(str(tgt), "whistleface", st0, 4 * 3600,
                               now=time.time() + ONE_COPY_CLAIM_STALE_SECS + 5)[0] is None
        # our own manifest never covers us
        assert write_sent_manifest(str(tgt), "whistleface-Fri-2026-10-16T19-02-13", "sent",
                                   parts=[{"name": parts[0]["name"], "size": parts[0]["size"]}],
                                   duration=5 * 3600)
        assert (md / f"whistleface-Fri-2026-10-16T19-02-13__{computer_name()}.json").is_file()
        doc["state"] = "error"
        (md / f"{other}__OtherBox-SelfTest.json").write_text(json.dumps(doc), encoding="utf-8")
        assert find_other_copy(str(tgt), "whistleface", st0, 4 * 3600)[0] is None
        assert _covered_note({"computer": "PC", "parts": [1, 2], "durationSecs": 600}).startswith("Already in Drive from PC")
    _self_test_quality_one_copy()  # v6.74
    _self_test_cp1252_sends()  # v6.51
    _self_test_go_live_schedule()  # v6.52
    _self_test_orphan_recovery()  # v6.53
    _self_test_claimed_unstarted()  # v6.54
    _self_test_streamlink_update()  # v6.55
    _self_test_v656()  # v6.56
    _self_test_v658()  # v6.58
    _self_test_v659()  # v6.59
    _self_test_v660()  # v6.60
    _self_test_v661()  # v6.61
    _self_test_v663()  # v6.63
    _self_test_v664()  # v6.64
    _self_test_v665()  # v6.65
    _self_test_v666()  # v6.66
    _self_test_v667()  # v6.67
    _self_test_v668()  # v6.68
    _self_test_v669()  # v6.69
    _self_test_v670()  # v6.70
    _self_test_v671()  # v6.71
    _self_test_v675()  # v6.75
    _self_test_v677()  # v6.77
    _self_test_v678()  # v6.78
    _self_test_v679()  # v6.79
    _self_test_v680()  # v6.80
    _self_test_v681()  # v6.81
    _self_test_v672()  # v6.72
    _self_test_v673()  # v6.73
    print(json.dumps({"selfTest": "ok", "version": HELPER_VERSION}))
    return 0



def _self_test_quality_one_copy():
    """v6.74: a Fast set never covers All voices; Fast holds while a Demucs peer works; upgrade in place."""
    import tempfile as _tmp_q
    if not one_copy_enabled() or not quality_one_copy_enabled():
        return
    with _tmp_q.TemporaryDirectory(prefix="tar-qonecopy-") as td:
        tgt = Path(td)
        md = _sent_manifest_dir(tgt)
        md.mkdir(parents=True)
        st0 = parse_recording_stamp("whistleface-Tue-2026-11-10T09-00-00")[1]
        other = "whistleface-Tue-2026-11-10T09-00-20"
        names = [f"whistleface-2026-11-10-Tue-part {i} of 2.ogg" for i in (1, 2)]
        parts = []
        for i, nm in enumerate(names):
            (tgt / nm).write_bytes(b"f" * (200 + i))
            parts.append({"name": nm, "size": 200 + i})
        doc = {"kind": "twitch-recorder-sent-parts", "v": 1, "helperVersion": "6.74", "computer": "FastBox-SelfTest",
               "base": other, "username": "whistleface", "startEpoch": st0 + 20, "durationSecs": 7200,
               "state": "sent", "parts": parts, "updatedAt": time.time(), "voiceQuality": "fast"}
        mp = md / f"{other}__FastBox-SelfTest.json"
        mp.write_text(json.dumps(doc), encoding="utf-8")
        # Fast set: covers another Fast set and unknown-quality callers, never All voices / Talk only
        assert find_other_copy(str(tgt), "whistleface", st0, 7200, my_quality="fast")[0] == "sent"
        assert find_other_copy(str(tgt), "whistleface", st0, 7200)[0] == "sent"
        assert find_other_copy(str(tgt), "whistleface", st0, 7200, my_quality="better")[0] is None
        assert find_other_copy(str(tgt), "whistleface", st0, 7200, my_quality="talkonly")[0] is None
        # pre-v6.74 manifest (no voiceQuality) still covers, as before
        d0 = dict(doc)
        d0.pop("voiceQuality")
        mp.write_text(json.dumps(d0), encoding="utf-8")
        assert find_other_copy(str(tgt), "whistleface", st0, 7200, my_quality="better")[0] == "sent"
        # a fresh Fast "sending" claim never makes All voices wait
        d1 = dict(doc, state="sending")
        mp.write_text(json.dumps(d1), encoding="utf-8")
        assert find_other_copy(str(tgt), "whistleface", st0, 7200, my_quality="better")[0] is None
        assert find_other_copy(str(tgt), "whistleface", st0, 7200, my_quality="fast")[0] == "sending"
        # All voices covers Fast
        d2 = dict(doc, voiceQuality="better")
        mp.write_text(json.dumps(d2), encoding="utf-8")
        assert find_other_copy(str(tgt), "whistleface", st0, 7200, my_quality="fast")[0] == "sent"
        # upgrade-in-place: only a complete Fast set with exactly our names
        mp.write_text(json.dumps(doc), encoding="utf-8")
        up = fast_parts_to_upgrade(str(tgt), "whistleface-Tue-2026-11-10T09-00-00", "better", names,
                                   "whistleface", st0, 7200)
        assert up == {n.lower() for n in names}, up
        assert not fast_parts_to_upgrade(str(tgt), "x", "fast", names, "whistleface", st0, 7200)
        assert not fast_parts_to_upgrade(str(tgt), "x", "better", names[:1], "whistleface", st0, 7200)
        assert not fast_parts_to_upgrade(str(tgt), "x", "better", names, "sweetdeesauce", st0, 7200)
        src = tgt / "src.ogg"
        src.write_bytes(b"B" * 200)  # same size as the Fast part — must still replace
        dest, act = place_in_drive(src, tgt, names[0], force_replace=True)
        assert act == "replaced" and dest.read_bytes() == b"B" * 200
        assert place_in_drive(src, tgt, names[0])[1] == "skipped"
        # Demucs peer detection from status files
        sd = tgt / STATUS_SUBDIR
        now = time.time()
        peer = {"computer": "DemucsBox-SelfTest", "updatedAtEpoch": int(now), "helperVersion": "6.74",
                "recording": [], "recentRecordings": [{"name": "whistleface-Tue-2026-11-10T09-00-07.ogg"}],
                "voiceParts": {"quality": "better", "perUser": {}, "offFor": [], "qualityOneCopy": True},
                "drive": {"found": True, "autoSend": True, "oneCopyPerStream": True, "recentDeliveries": []}}
        pp = sd / "DemucsBox-SelfTest.json"
        pp.write_text(json.dumps(peer), encoding="utf-8")
        assert better_peer_for(str(tgt), "whistleface", st0, 7200, now=now) == "DemucsBox-SelfTest"
        assert better_peer_for(str(tgt), "sweetdeesauce", st0, 7200, now=now) is None
        assert better_peer_for(str(tgt), "whistleface", st0 + 86400, 7200, now=now) is None
        assert better_peer_for(str(tgt), "whistleface", st0, 7200, now=now + ORIGINAL_PEER_FRESH_SECS + 5) is None
        for bad in ({"helperVersion": "6.73"},
                    {"voiceParts": dict(peer["voiceParts"], quality="fast")},
                    {"voiceParts": dict(peer["voiceParts"], perUser={"whistleface": "fast"})},
                    {"voiceParts": dict(peer["voiceParts"], offFor=["whistleface"])},
                    {"drive": dict(peer["drive"], autoSend=False)},
                    {"drive": dict(peer["drive"], recentDeliveries=[
                        {"base": "whistleface-Tue-2026-11-10T09-00-07", "status": "error"}])}):
            pp.write_text(json.dumps(dict(peer, **bad)), encoding="utf-8")
            assert better_peer_for(str(tgt), "whistleface", st0, 7200, now=now) is None, bad
        assert _voice_rank("fast") < _voice_rank("better") == _voice_rank("talkonly")
        vp = voice_parts_snapshot()
        assert "quality" in vp and "offFor" in vp and vp["qualityOneCopy"] is True


def _self_test_cp1252_sends():
    """v6.51: with Windows-style cp1252 (strict) output, log() must not raise and a finished Drive send
    (parts + original) must stay "sent". Temp recordings dir + temp fake Drive; real state untouched."""
    import io as _io
    import tempfile as _tmp51
    global REC_DIR, DRIVE_PARTS_DIR, PIPELINE_FILE
    real_out = sys.stdout
    # 1) log() on a cp1252 stream and on a closed stream
    buf = _io.BytesIO()
    sys.stdout = _io.TextIOWrapper(buf, encoding="cp1252", errors="strict", write_through=True)
    try:
        log("self-test arrow → done")
        sys.stdout.flush()
        assert b"\\u2192" in buf.getvalue(), buf.getvalue()
        dead = _io.TextIOWrapper(_io.BytesIO(), encoding="utf-8")
        dead.close()
        sys.stdout = dead
        log("self-test closed stdout")  # must not raise
    finally:
        sys.stdout = real_out
    # 2) a full parts + original send while stdout is cp1252
    saved = {k: (os.environ.get(k)) for k in ("TWITCH_RECORDER_CLOUDSTORAGE", "TWITCH_RECORDER_DRIVE_VOLUMES")}
    prev_g = (REC_DIR, DRIVE_PARTS_DIR, PIPELINE_FILE)
    with PIPELINE_LOCK:
        prev_p = {k: (json.loads(json.dumps(PIPELINE.get(k))) if k in PIPELINE else None)
                  for k in ("deliveries", "originals", "target", "oneCopy")}
    try:
        with _tmp51.TemporaryDirectory(prefix="tar-cp1252-") as td:
            td = Path(td)
            REC_DIR = td / "rec"
            DRIVE_PARTS_DIR = REC_DIR / "Drive parts"
            PIPELINE_FILE = REC_DIR / ".drive-pipeline.json"
            my_drive = td / "CloudStorage" / "GoogleDrive-selftest@example.com" / "My Drive"
            tgt = my_drive / "Twitch"
            tgt.mkdir(parents=True)
            REC_DIR.mkdir(parents=True)
            os.environ["TWITCH_RECORDER_CLOUDSTORAGE"] = str(td / "CloudStorage")
            os.environ["TWITCH_RECORDER_DRIVE_VOLUMES"] = ""
            base = "selftestcp-Mon-2026-10-19T19-00-00"
            pdir = DRIVE_PARTS_DIR / base
            pdir.mkdir(parents=True)
            names = [f"{base}-music-part{i}of2.ogg" for i in (1, 2)]
            for nm in names:
                (pdir / nm).write_bytes(b"o" * 300)
            orig = f"{base}.ogg"
            (REC_DIR / orig).write_bytes(b"r" * 9000)
            with PIPELINE_LOCK:
                PIPELINE["deliveries"] = {}
                PIPELINE["originals"] = {}
                PIPELINE["target"] = os.path.realpath(str(tgt))
                PIPELINE["oneCopy"] = True
            register_delivery(base, f"{base}-music.ogg", pdir, names, 600.0, "stream")
            register_original(orig, "selftestcp", "stream")
            buf2 = _io.BytesIO()
            sys.stdout = _io.TextIOWrapper(buf2, encoding="cp1252", errors="strict", write_through=True)
            try:
                snap = deliver_one(base) or {}
                osnap = deliver_original(orig) or {}
            finally:
                sys.stdout = real_out
            assert snap.get("status") == "sent", snap
            assert snap.get("localPartsCleared") is True and not pdir.exists(), snap
            assert all((Path(PIPELINE["target"]) / nm).is_file() for nm in names)
            if one_copy_enabled():  # TWITCH_RECORDER_ONE_COPY=0 writes no note
                man = json.loads((_sent_manifest_dir(PIPELINE["target"]) / f"{base}__{computer_name()}.json")
                                 .read_text(encoding="utf-8"))
                assert man.get("state") == "sent", man
            assert osnap.get("status") == "sent", osnap
            assert (Path(PIPELINE["target"]) / ORIGINALS_SUBDIR / orig).is_file()
            assert (REC_DIR / orig).is_file()  # local original kept
    finally:
        sys.stdout = real_out
        REC_DIR, DRIVE_PARTS_DIR, PIPELINE_FILE = prev_g
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        with PIPELINE_LOCK:
            for k, v in prev_p.items():
                if v is None:
                    PIPELINE.pop(k, None)
                else:
                    PIPELINE[k] = v


def _pipeline_health_summary():
    with PIPELINE_LOCK:
        dels = list(PIPELINE["deliveries"].values())
        enabled = bool(PIPELINE["enabled"])
        origs = list((PIPELINE.get("originals") or {}).values())
        orig_on = bool(PIPELINE.get("origEnabled", True))
    return {
        "enabled": enabled,
        "originals": orig_on,  # v6.38
        "origWaiting": sum(1 for d in origs if d.get("status") in ("waiting", "queued")),
        "origErrors": sum(1 for d in origs if d.get("status") == "error"),
        "origGone": sum(1 for d in origs if d.get("status") == "gone"),  # v6.77 (not counted as failed)
        "computer": computer_name(),
        "waiting": sum(1 for d in dels if d.get("status") == "waiting"),
        "errors": sum(1 for d in dels if d.get("status") == "error"),
        "covered": sum(1 for d in dels if d.get("status") == "covered"),  # v6.50
        "oneCopy": one_copy_enabled(),  # v6.50
        "sendPriority": send_priority_setting(),  # v6.81
        "sending": bool(DELIVERY_STATE.get("busy")),
        "driveFound": bool(detect_drive_roots()),
        "voiceRetry": _pipeline_retry_snapshot(),  # v6.61
        "voiceFailed": voice_failed_count(),  # v6.78: streams whose voice removal failed (no parts)
        "voiceFailures": voice_failures_snapshot(10),  # v6.78
        "fastFallback": fast_fallback_enabled(),  # v6.78
        "missingParts": missing_parts_snapshot(),  # v6.79
    }


def health_payload():
    with LOCK:
        reap_locked()
        active = list(ACTIVE.keys())
        last_errors = dict(LAST_ERROR)
        retrying = [
            u for u, r in ACTIVE.items() if r.get("retrying") or r.get("starting")
        ]
    sl = which_streamlink()
    disk = disk_status()
    maybe_cleanup_orphan_temps_on_diskwarn(disk)
    prune_recent_sessions()
    orphan = ORPHAN_TEMPS_LAST or {}
    # v6.32: if update landed on disk and we are idle, schedule one auto-restart
    maybe_auto_restart_idle()
    disk_ver = disk_file_version()
    pending = pending_restart_needed()
    return {
        "ok": True,
        "version": HELPER_VERSION,
        "diskVersion": disk_ver,
        "pendingRestart": pending,
        "streamlink": bool(sl),
        "ffmpeg": bool(which_ffmpeg()),
        "ffprobe": bool(_which_ffprobe()),  # v6.81
        "ffprobeHint": ffprobe_hint(),  # v6.81: set when ffmpeg is present and ffprobe is not
        "seamless": seamless_available(),
        "demucs": demucs_available(),
        # v6.24: install hint for HTML sticky banner / Convert / History "Need demucs"
        "demucsHint": None if demucs_available() else "pip install demucs (first run downloads models)",
        "voiceQuality": voice_quality_snapshot(),  # v6.45 Fast (ffmpeg) / Better (demucs)
        # v6.48: page ends restart grace after Helix says offline this long (0 = never early)
        "graceOfflineSecs": GRACE_OFFLINE_SECS,
        "restartGraceSecs": RESTART_GRACE_SECS,
        # v6.57: Twitch ad breaks waited out instead of treated as a stall / failed start
        "adPause": {"maxSecs": AD_PAUSE_MAX_SECS, **{k: AD_STATS[k] for k in AD_STATS}},
        "recordingsDir": str(REC_DIR),
        "active": active,
        "lastErrors": last_errors,
        "retrying": retrying,
        "installHint": None if sl else sl_install_hint(),  # v6.66: says when the helper sets it up itself
        "ffmpegSetup": ffmpeg_setup_snapshot(),  # v6.66
        "diskFree": disk["diskFree"],
        "diskTotal": disk["diskTotal"],
        "diskWarn": disk["diskWarn"],
        "diskBlock": disk["diskBlock"],
        "musicJobs": music_jobs_for_health(),
        # v6.36: after-stream → Drive delivery state
        "drivePipeline": _pipeline_health_summary(),
        "driveDeliveries": deliveries_snapshot(40),
        "driveOriginals": originals_snapshot(60),  # v6.38
        "musicDemucsQueue": music_demucs_queue_info(),
        "keepAwake": keep_awake_snapshot(),  # v6.40
        "statusFile": status_file_snapshot(),  # v6.41
        "driveAccess": drive_access_snapshot(),  # v6.47: sticky banner when FDA/Drive blocks
        "driveMaterialize": drive_materialize_snapshot(),  # v6.68: Mac online-only Drive folders
        "autoUpdate": auto_update_snapshot(),  # v6.43
        "streamlinkUpdate": streamlink_update_snapshot(),  # v6.55
        "autostart": autostart_snapshot(),  # v6.56 (Windows only; null elsewhere)
        "soloWatch": solo_watch_snapshot(),  # v6.49
        "recoveredSessions": recovery_snapshot(),  # v6.53
        # v6.51: log lines the console/log file couldn't take as-is (Windows code page, closed pipe)
        "logWriteErrors": int(LOG_WRITE_ERRORS[0]),
        "logEncoding": str(getattr(sys.stdout, "encoding", None) or ""),
        "seamlessJobs": seamless_jobs_for_health(),
        "updateRepo": f"https://github.com/{UPDATE_REPO}",
        # v6.29: last orphan temp cleanup (UI one-shot flash when non-zero after reconnect)
        "orphanTempsCleared": int(orphan.get("dirs") or 0) + int(orphan.get("files") or 0),
        "orphanTempsBytes": int(orphan.get("bytes") or 0),
        "orphanTempsDirs": int(orphan.get("dirs") or 0),
        "orphanTempsFiles": int(orphan.get("files") or 0),
    }


def status_payload():
    with LOCK:
        reap_locked()
        items = []
        for user, rec in ACTIVE.items():
            sz = touch_bps_locked(rec)
            entry = {
                "username": user,
                "file": rec.get("file") or "",
                "startedAt": rec.get("startedAt") or "",
                "sessionStartedAt": rec.get("sessionStartedAt")
                or rec.get("startedAt")
                or "",
                "size": sz,
                "bps": float(rec.get("bps") or 0.0),
                "lastError": LAST_ERROR.get(user),
                "retrying": bool(rec.get("retrying") or rec.get("starting")),
                "resumes": int(rec.get("resumes") or 0),
                "sessionSegments": list(rec.get("sessionSegments") or []),
                # v6.42: >0 while waiting through a stream restart (epoch secs)
                "graceUntil": float(rec.get("graceUntil") or 0.0),
                # v6.48: page released the wait (Helix offline long enough); finalizing
                "graceReleased": bool(rec.get("graceRelease")),
                # v6.49: "helper" when solo-watch started this while the page was closed
                "startedBy": rec.get("startedBy") or "page",
                # v6.57: Twitch ad playing — streamlink paused output on purpose (not a stall)
                "adBreak": dict(rec["adBreak"]) if rec.get("adBreak") else None,
                "adBreaks": int(rec.get("adBreaks") or 0),
            }
            peak = rec.get("peak")
            level = rec.get("level")
            if peak is None:
                peak = level
            if peak is not None:
                try:
                    entry["peak"] = float(peak)
                    entry["level"] = float(peak if level is None else level)
                except (TypeError, ValueError):
                    pass
            items.append(entry)
    return {"active": items, "lastErrors": dict(LAST_ERROR)}



def music_base_stem(src_name):
    """Native stem for pairing: strip trailing -music / -vocals / -music-N / -vocals-N."""
    stem = Path(src_name).stem
    import re as _re
    m = _re.match(r"^(.*)-(music|vocals)(?:-(\d+))?$", stem)
    if m:
        return m.group(1)
    return stem


def music_output_name(src_name, out_ext):
    """same basename + -music before extension."""
    stem = music_base_stem(src_name)
    ext = out_ext if out_ext.startswith(".") else ("." + out_ext)
    return f"{stem}-music{ext}"


def vocals_output_name(src_name, out_ext):
    stem = music_base_stem(src_name)
    ext = out_ext if out_ext.startswith(".") else ("." + out_ext)
    return f"{stem}-vocals{ext}"


def is_music_export_name(name):
    """True if basename looks like a demucs sibling export (not a native recording)."""
    stem = Path(name or "").stem
    import re as _re
    return bool(_re.search(r"-(music|vocals)(?:-\d+)?$", stem))


def find_existing_sibling(src_name, kind):
    """Return Path of existing <stem>-{kind}.{ogg,mp3,m4a,wav} (prefer ogg), or None."""
    if kind not in ("music", "vocals"):
        return None
    stem = music_base_stem(src_name)
    for ext in (".ogg", ".mp3", ".m4a", ".wav"):
        p = REC_DIR / f"{stem}-{kind}{ext}"
        try:
            if p.is_file():
                return p
        except OSError:
            continue
    return None


def delete_music_siblings(src_name):
    """Delete prior -music / -vocals exports for redo. NEVER touches the native source."""
    stem = music_base_stem(src_name)
    removed = []
    for kind in ("music", "vocals"):
        for ext in (".ogg", ".mp3", ".m4a", ".wav"):
            p = REC_DIR / f"{stem}-{kind}{ext}"
            try:
                if not p.is_file():
                    continue
                # Extra safety: never delete the source path itself
                src = resolve_download_path(src_name)
                if src and p.resolve() == src.resolve():
                    continue
                p.unlink()
                removed.append(p.name)
                log(f"music-only redo removed {p.name}")
            except OSError as e:
                log(f"music-only redo could not remove {p.name}: {e}")
    return removed


def _set_music_job(job_id, **kwargs):
    with MUSIC_JOBS_LOCK:
        job = MUSIC_JOBS.get(job_id)
        if not job:
            return
        job.update(kwargs)


def _find_demucs_stem(work_dir, names):
    """Locate a demucs stem file under work_dir by basename prefixes (e.g. no_vocals, vocals)."""
    work = Path(work_dir)
    names_l = [n.lower() for n in names]
    candidates = []
    for p in work.rglob("*"):
        if not p.is_file():
            continue
        low = p.name.lower()
        stem_part = Path(low).stem
        if stem_part in names_l or any(low.startswith(n + ".") for n in names_l):
            candidates.append(p)
    if not candidates:
        return None
    candidates.sort(key=lambda p: (0 if p.suffix.lower() == ".wav" else 1, len(str(p))))
    return candidates[0]


def _find_no_vocals(work_dir):
    """Locate demucs no_vocals (instrumental) stem under work_dir."""
    found = _find_demucs_stem(work_dir, ("no_vocals", "instrumental"))
    if found:
        return found
    # fallback: any path containing no_vocals
    work = Path(work_dir)
    candidates = []
    for p in work.rglob("*"):
        if not p.is_file():
            continue
        if "no_vocals" in p.name.lower():
            candidates.append(p)
    if not candidates:
        return None
    candidates.sort(key=lambda p: (0 if p.suffix.lower() == ".wav" else 1, len(str(p))))
    return candidates[0]


def _find_vocals(work_dir):
    """Locate demucs vocals stem under work_dir (optional sibling export)."""
    return _find_demucs_stem(work_dir, ("vocals",))


def _remux_instrumental(wav_path, dest_path, normalize=False, job_id=None, progress=None):
    """Stem wav → OGG (v6.73: Opus 180k CBR, Vorbis fallback; normalize=True → -14 LUFS loudnorm);
    else copy wav. Returns final Path."""
    ff = which_ffmpeg()
    wav_path = Path(wav_path)
    dest_path = Path(dest_path)
    if not ff:
        final = dest_path.with_suffix(".wav")
        shutil.copy2(str(wav_path), str(final))
        return final
    out = dest_path.with_suffix(".ogg")
    try:
        dur = 0.0
        try:
            dur = float(probe_media(wav_path)["duration"] or 0)
        except Exception:
            pass
        res = encode_music_ogg(job_id, ["-i", str(wav_path)], out, dur, progress or (lambda *a, **k: None),
                               normalize=normalize)
        if res and Path(res).is_file() and Path(res).stat().st_size > 0:
            return Path(res)
    except _JobCancelled:
        raise
    except Exception as e:
        log(f"ffmpeg remux to .ogg failed: {str(e)[-400:]}")
        try:
            if out.is_file() and out.stat().st_size == 0:
                out.unlink()
        except OSError:
            pass
    final = dest_path.with_suffix(".wav")
    shutil.copy2(str(wav_path), str(final))
    return final


def _parse_demucs_progress_line(line):
    """Parse demucs/tqdm stdout line → (msg_or_None, demucs_pct_or_None)."""
    import re as _re

    s = (line or "").strip()
    if not s:
        return None, None
    # Prefer "XX%|" tqdm bar form, else bare "XX%"
    m = _re.search(r"(\d{1,3}(?:\.\d+)?)\s*%\s*\|", s)
    if not m:
        m = _re.search(r"(?<![.\d])(\d{1,3}(?:\.\d+)?)\s*%", s)
    pct = None
    if m:
        try:
            pct = float(m.group(1))
            if pct < 0:
                pct = 0.0
            elif pct > 100:
                pct = 100.0
        except ValueError:
            pct = None
    low = s.lower()
    msg = None
    if "separating" in low:
        msg = s if len(s) <= 120 else (s[:117] + "…")
    elif "download" in low or "downloading" in low or "fetch" in low:
        if pct is not None:
            msg = f"Downloading model… {pct:.0f}%"
        else:
            msg = "Downloading model…"
    elif pct is not None:
        msg = f"Demucs {pct:.0f}%"
    elif any(
        k in low
        for k in (
            "selected model",
            "loading",
            "torch",
            "cuda",
            "cpu",
            "info",
            "warning",
            "userwarning",
        )
    ):
        # Keep short status for useful setup lines; skip pure noise.
        if any(k in low for k in ("selected model", "loading")):
            msg = s if len(s) <= 100 else (s[:97] + "…")
        else:
            return None, None
    return msg, pct


def _map_demucs_pct_to_job(demucs_pct):
    """Map demucs 0–100 into job progressPct band ~5–88."""
    if demucs_pct is None:
        return None
    try:
        p = float(demucs_pct)
    except (TypeError, ValueError):
        return None
    if p < 0:
        p = 0.0
    elif p > 100:
        p = 100.0
    return round(5.0 + (p / 100.0) * 83.0, 1)


def _run_demucs(src_path, work_dir, progress_cb):
    """Run demucs streaming stdout+stderr line-by-line for progressPct updates.

    progress_cb(msg, pct=None) — pct is job-scale 0–100 (or None to hold last).
    Same CLI args as before; 6h timeout via wait(timeout=…) + kill.
    """
    demucs = which_demucs()
    if not demucs:
        raise RuntimeError(
            "demucs not installed — pip install demucs (first run downloads models)"
        )
    # Kick demucs phase (~5); finer % comes from tqdm parse.
    try:
        progress_cb("Running demucs (two-stems vocals / no_vocals)…", pct=5)
    except TypeError:
        progress_cb("Running demucs (two-stems vocals / no_vocals)…")
    cmd = demucs_cmd_base()  # v6.56: saves through soundfile/wave if torchaudio has no backend
    cmd += [
        "--two-stems=vocals",
        "-o",
        str(work_dir),
        str(src_path),
    ]
    timeout_secs = 3600 * 6
    # Binary + unbuffered so tqdm \r updates are visible before a newline.
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
    )
    last_lines = []
    last_demucs_pct = {"v": None}
    lines_lock = threading.Lock()

    def _emit(msg, demucs_pct=None):
        if demucs_pct is not None:
            last_demucs_pct["v"] = demucs_pct
        mapped = _map_demucs_pct_to_job(last_demucs_pct["v"])
        try:
            if mapped is not None:
                progress_cb(msg, pct=mapped)
            else:
                progress_cb(msg, pct=None)
        except TypeError:
            # Older callers that only take msg
            progress_cb(msg)

    def _handle_line(line):
        with lines_lock:
            last_lines.append(line)
            if len(last_lines) > 200:
                del last_lines[:-100]
        msg, demucs_pct = _parse_demucs_progress_line(line)
        if demucs_pct is not None:
            _emit(msg or f"Demucs {demucs_pct:.0f}%", demucs_pct)
        elif msg:
            _emit(msg, None)

    def reader():
        try:
            buf = ""
            while True:
                chunk = proc.stdout.read(256)
                if not chunk:
                    break
                if isinstance(chunk, bytes):
                    chunk = chunk.decode("utf-8", errors="replace")
                buf += chunk
                while True:
                    i_n = buf.find("\n")
                    i_r = buf.find("\r")
                    if i_n < 0 and i_r < 0:
                        break
                    if i_n < 0:
                        i = i_r
                    elif i_r < 0:
                        i = i_n
                    else:
                        i = min(i_n, i_r)
                    line = buf[:i]
                    skip = 1
                    if buf[i] == "\r" and i + 1 < len(buf) and buf[i + 1] == "\n":
                        skip = 2
                    buf = buf[i + skip :]
                    if line.strip():
                        _handle_line(line)
            if buf.strip():
                _handle_line(buf)
        except Exception as e:
            log(f"demucs progress reader: {e}")
        finally:
            try:
                if proc.stdout:
                    proc.stdout.close()
            except Exception:
                pass

    rt = threading.Thread(target=reader, daemon=True, name="demucs-progress")
    rt.start()
    try:
        rc = proc.wait(timeout=timeout_secs)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=15)
        except Exception:
            pass
        rt.join(timeout=2)
        raise RuntimeError(f"demucs timed out after {timeout_secs}s")
    rt.join(timeout=5)
    if rc != 0:
        with lines_lock:
            err = "".join(last_lines).strip()
        if len(err) > 800:
            err = err[-800:]
        log(f"demucs failed (exit {rc}): {err[-400:] or 'unknown'}")
        raise RuntimeError(friendly_demucs_error(err, "demucs") + f" (exit {rc})")  # v6.56: no raw traceback
    stem = _find_no_vocals(work_dir)
    if not stem:
        raise RuntimeError("demucs finished but no_vocals stem not found")
    return stem


def _unique_sibling_dest(src_name, kind):
    """Pick REC_DIR / <stem>-{kind}.ogg (or -{kind}-N) that does not already exist as ogg/mp3/m4a/wav."""
    if kind not in ("music", "vocals"):
        raise ValueError("kind must be music or vocals")
    stem = music_base_stem(src_name)

    def taken(base_stem):
        for ext in (".ogg", ".mp3", ".m4a", ".wav"):
            if (REC_DIR / f"{base_stem}{ext}").exists():
                return True
        return False

    if not taken(f"{stem}-{kind}"):
        return REC_DIR / f"{stem}-{kind}.ogg"
    n = 2
    while n < 1000:
        if not taken(f"{stem}-{kind}-{n}"):
            return REC_DIR / f"{stem}-{kind}-{n}.ogg"
        n += 1
    return REC_DIR / f"{stem}-{kind}-{int(time.time())}.ogg"


def _unique_music_dest(src_name):
    return _unique_sibling_dest(src_name, "music")


def _unique_vocals_dest(src_name):
    return _unique_sibling_dest(src_name, "vocals")


def _music_job_is_cancelled(job_id):
    """True if job missing, cancelRequested, or already status=cancelled."""
    with MUSIC_JOBS_LOCK:
        job = MUSIC_JOBS.get(job_id)
        if not job:
            return True
        if job.get("cancelRequested"):
            return True
        return (job.get("status") or "") == "cancelled"


def _finalize_cancelled_music_job(job_id):
    """Ensure cancelled terminal fields (idempotent if cancel API already set them)."""
    with MUSIC_JOBS_LOCK:
        job = MUSIC_JOBS.get(job_id)
        if not job:
            return
        if (job.get("status") or "") != "cancelled":
            job["status"] = "cancelled"
            job["progress"] = "Cancelled"
            job["progressPct"] = job.get("progressPct") if job.get("progressPct") is not None else 0
            job["finishedAt"] = time.time()
        elif not job.get("finishedAt"):
            job["finishedAt"] = time.time()
        job["cancelRequested"] = True


def music_only_worker(job_id, src_path):
    src_path = Path(src_path)
    work = None
    slot_held = False
    quality = _job_get(job_id, "quality") or "better"  # v6.45
    try:
        # v6.28: stay queued until a demucs slot is free (one at a time).
        # v6.29: waiting is interruptible — Cancel waiting / Clear waiting Music.
        # v6.45: Fast (ffmpeg) jobs wait in the same one-at-a-time line.
        _set_music_job(
            job_id,
            status="queued",
            progress=voice_wait_msg(quality),
            progressPct=0,
        )
        while True:
            if _music_job_is_cancelled(job_id):
                _finalize_cancelled_music_job(job_id)
                log(f"music-only cancelled (before slot) job={job_id}")
                return
            got = DEMUCS_SLOTS.acquire(timeout=0.5)
            if not got:
                continue
            slot_held = True
            # Cancelled while waiting — release immediately, never start demucs.
            if _music_job_is_cancelled(job_id):
                try:
                    DEMUCS_SLOTS.release()
                except Exception:
                    pass
                slot_held = False
                _finalize_cancelled_music_job(job_id)
                log(f"music-only cancelled (after slot) job={job_id}")
                return
            break
        _set_music_job(
            job_id, status="running", progress="Preparing…", progressPct=3
        )
        REC_DIR.mkdir(parents=True, exist_ok=True)
        # Prefer recordings dir for temp (same volume); fall back to system tmp.
        try:
            work = Path(tempfile.mkdtemp(prefix="music-only-", dir=str(REC_DIR)))
        except OSError:
            work = Path(tempfile.mkdtemp(prefix="music-only-"))
        _register_work_path(work)  # v6.35: protect from diskWarn orphan cleanup

        def progress(msg, pct=None):
            # pct=None → update text only (hold last progressPct).
            if pct is not None:
                _set_music_job(job_id, progress=msg, progressPct=pct)
            else:
                _set_music_job(job_id, progress=msg)

        if quality in ("fast", "talkonly"):
            # v6.45 Fast / v6.69 Talk only — chunked path via voice_removed_parts; -music only.
            info = probe_media(src_path)
            user = _streamer_from_name(src_path.name) or _job_get(job_id, "username")
            parts = voice_removed_parts(job_id, [src_path], work, info["duration"],
                                        progress, quality, pct_lo=5.0, pct_hi=88.0,
                                        streamer=user)
            tmp_out = encode_joined_ogg(job_id, parts, work / "out.ogg", info["duration"],
                                        progress, pct_lo=88.0, pct_hi=98.0)
            final = atomic_publish(tmp_out, _unique_music_dest(src_path.name))
            vocals_wav = None
            out_name = final.name
        else:
            # better — full vocal wipe; also export -vocals sibling
            stem_wav = _run_demucs(src_path, work, progress)
            vocals_wav = _find_vocals(work)
            progress("Encoding instrumental…", pct=90)
            # Native source is never overwritten — sibling -music / -vocals only.
            provisional = _unique_music_dest(src_path.name)
            final = _remux_instrumental(stem_wav, provisional, normalize=True)  # v6.73 leveled
            out_name = final.name
        url = "/api/download/" + urllib.parse.quote(out_name)
        vocals_name = None
        vocals_url = None
        if vocals_wav is not None:
            try:
                progress("Encoding vocals…", pct=95)
                v_prov = _unique_vocals_dest(src_path.name)
                v_final = _remux_instrumental(vocals_wav, v_prov)
                vocals_name = v_final.name
                vocals_url = "/api/download/" + urllib.parse.quote(vocals_name)
            except Exception as ve:
                log(f"music-only vocals remux skipped job={job_id}: {ve}")
        _set_music_job(
            job_id,
            status="done",
            progress="Done",
            progressPct=100,
            outputName=out_name,
            outputUrl=url,
            vocalsName=vocals_name,
            vocalsUrl=vocals_url,
            error=None,
            finishedAt=time.time(),
        )
        log(
            f"music-only done job={job_id} quality={_job_get(job_id, 'quality')} out={out_name}"
            + (f" vocals={vocals_name}" if vocals_name else "")
        )
    except _JobCancelled:
        _finalize_cancelled_music_job(job_id)
        log(f"music-only cancelled job={job_id}")
    except Exception as e:
        msg = str(e) or type(e).__name__
        log(f"music-only error job={job_id}: {msg}")
        # Leave last progressPct on error
        _set_music_job(
            job_id,
            status="error",
            progress="Error",
            error=msg,
            finishedAt=time.time(),
        )
    finally:
        if slot_held:
            try:
                DEMUCS_SLOTS.release()
            except Exception:
                pass
        if work is not None:
            try:
                shutil.rmtree(work, ignore_errors=True)
            except Exception:
                pass
            _unregister_work_path(work)


def start_music_only(raw_name, redo=False, quality=None):
    """Validate basename under REC_DIR, refuse if missing/recording, start background job.

    Native source is never deleted or overwritten. Output is always a sibling
    <stem>-music.* (and optionally <stem>-vocals.*).

    redo=False (default): if <stem>-music.* already exists, return already:true
    without re-running demucs.
    redo=True: delete prior -music / -vocals siblings, then re-run.

    Active/growing ACTIVE.file paths still return 409. Finished mid-resume
    segments (in sessionSegments, no longer the active path) are always eligible.
    """
    target = resolve_download_path(raw_name)
    if not target:
        return {"ok": False, "error": "not found"}, 404
    if is_voice_removed_name(target.name):
        return {
            "ok": False,
            "error": "pick the native recording — not a -music / -vocals / -novoice export",
        }, 400
    abspath = os.path.abspath(str(target))
    with LOCK:
        reap_locked()
        busy = any(
            (rec.get("file") or "")
            and os.path.abspath(rec.get("file") or "") == abspath
            for rec in ACTIVE.values()
        )
    if busy:
        return {
            "ok": False,
            "error": "still recording — stop first or wait for this segment to finish",
        }, 409

    existing_music = find_existing_sibling(target.name, "music")
    existing_vocals = find_existing_sibling(target.name, "vocals")
    if existing_music and not redo:
        out_name = existing_music.name
        payload = {
            "ok": True,
            "already": True,
            "outputName": out_name,
            "outputUrl": "/api/download/" + urllib.parse.quote(out_name),
        }
        if existing_vocals:
            payload["vocalsName"] = existing_vocals.name
            payload["vocalsUrl"] = (
                "/api/download/" + urllib.parse.quote(existing_vocals.name)
            )
        return payload, 200

    # Reuse in-flight job for the same native file (refresh / double-click).
    with MUSIC_JOBS_LOCK:
        for jid, job in MUSIC_JOBS.items():
            if (
                (job.get("name") or "") == target.name
                or target.name in (job.get("segments") or [])  # v6.36 stream pipeline covers it
            ) and (job.get("status") or "") in (
                "queued",
                "running",
            ):
                return {
                    "ok": True,
                    "jobId": jid,
                    "alreadyRunning": True,
                    "redo": bool(job.get("redo")),
                }, 200

    # v6.45/v6.69: Talk only / Better / Fast — only fail when none can run.
    eff_q, q_note = resolve_voice_quality(quality, username=_streamer_from_name(target.name))
    if not eff_q:
        return {
            "ok": False,
            "error": q_note,
            "demucs": demucs_available(),
        }, 400

    # v6.30: refuse new Music only / Demucs when disk almost full (diskBlock).
    # diskWarn alone still allows manual Music only / Convert; Auto Music is
    # soft-skipped client-side.
    disk_err = disk_block_error()
    if disk_err:
        free, _total = disk_usage_for_rec_dir()
        mb = (free or 0) / (1024 * 1024)
        return {
            "ok": False,
            "error": (
                f"disk almost full ({mb:.0f} MB free) — "
                f"free space before Music only / Demucs"
            ),
            "diskBlock": True,
        }, 507

    if redo:
        delete_music_siblings(target.name)

    job_id = uuid.uuid4().hex[:12]
    with MUSIC_JOBS_LOCK:
        ahead = sum(
            1
            for jid, job in MUSIC_JOBS.items()
            if (job.get("status") or "") in ("queued", "running")
        )
        MUSIC_JOBS[job_id] = {
            "jobId": job_id,
            "status": "queued",
            "progress": (
                voice_wait_msg(eff_q)
                if ahead
                else "Queued…"
            ),
            "progressPct": 0,
            "error": None,
            "name": target.name,
            "outputName": None,
            "outputUrl": None,
            "vocalsName": None,
            "vocalsUrl": None,
            "startedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "redo": bool(redo),
            "quality": eff_q,  # v6.45
            "qualityNote": q_note,
        }
    t = threading.Thread(
        target=music_only_worker,
        args=(job_id, str(target)),
        daemon=True,
        name=f"music-only-{job_id}",
    )
    t.start()
    log(
        f"music-only started job={job_id} file={target.name} redo={bool(redo)} quality={eff_q}"
        + (f" waitingBehind={ahead}" if ahead else "")
    )
    return {
        "ok": True,
        "jobId": job_id,
        "redo": bool(redo),
        "waitingBehind": bool(ahead),
        "queueAhead": int(ahead),
        "quality": eff_q,
        "qualityNote": q_note,
    }, 200


def music_only_status(job_id):
    if not job_id or not isinstance(job_id, str):
        return {"ok": False, "error": "invalid jobId"}, 400
    job_id = job_id.strip()
    if not job_id or "/" in job_id or "\\" in job_id or len(job_id) > 64:
        return {"ok": False, "error": "invalid jobId"}, 400
    with MUSIC_JOBS_LOCK:
        job = MUSIC_JOBS.get(job_id)
        if not job:
            return {"ok": False, "error": "job not found"}, 404
        pct = job.get("progressPct")
        if pct is not None:
            try:
                pct = float(pct)
            except (TypeError, ValueError):
                pct = None
        payload = {
            "ok": True,
            "jobId": job_id,
            "status": job.get("status") or "queued",
            "progress": job.get("progress") or "",
            "progressPct": pct,
            "error": job.get("error"),
            "name": job.get("name"),
            "outputName": job.get("outputName"),
            "outputUrl": job.get("outputUrl"),
            "vocalsName": job.get("vocalsName"),
            "vocalsUrl": job.get("vocalsUrl"),
        }
        payload.update(_drive_job_extra(job))
    return payload, 200


def cancel_music_only(body):
    """Cancel waiting (queued) Music only jobs — never kill a running demucs.

    Body:
      { "jobId": "..." } — cancel that job if still queued
      { "waiting": true } — cancel all currently queued jobs
    """
    if not isinstance(body, dict):
        body = {}
    job_id = body.get("jobId")
    waiting_all = bool(body.get("waiting"))
    if not waiting_all and not job_id:
        return {
            "ok": False,
            "error": "provide jobId or waiting:true",
            "cancelled": [],
            "skipped": [],
        }, 400

    cancelled = []
    skipped = []
    now = time.time()

    # v6.35: Drive / link jobs can be cancelled in any phase (download, chunk, encode).
    if job_id and not waiting_all:
        jid = str(job_id).strip()
        with MUSIC_JOBS_LOCK:
            is_drive = (MUSIC_JOBS.get(jid) or {}).get("source") in ("drive", "link")
        if is_drive:
            if cancel_drive_job(jid):
                return {"ok": True, "cancelled": [jid], "skipped": []}, 200
            return {"ok": True, "cancelled": [], "skipped": [{"jobId": jid, "reason": "not active"}]}, 200

    with MUSIC_JOBS_LOCK:
        if waiting_all:
            keep_pipe = bool(body.get("keepPipeline"))  # v6.36: auto pipeline pauses instead
            targets = [
                jid
                for jid, job in MUSIC_JOBS.items()
                if (job.get("status") or "") == "queued"
                and not (keep_pipe and job.get("source") == "pipeline")
            ]
        else:
            job_id = str(job_id).strip()
            if (
                not job_id
                or "/" in job_id
                or "\\" in job_id
                or len(job_id) > 64
            ):
                return {
                    "ok": False,
                    "error": "invalid jobId",
                    "cancelled": [],
                    "skipped": [],
                }, 400
            targets = [job_id]

        for jid in targets:
            job = MUSIC_JOBS.get(jid)
            if not job:
                skipped.append({"jobId": jid, "reason": "not found"})
                continue
            st = job.get("status") or ""
            if st == "queued":
                job["cancelRequested"] = True
                job["status"] = "cancelled"
                job["progress"] = "Cancelled"
                job["finishedAt"] = now
                cancelled.append(jid)
            elif st == "running":
                skipped.append({"jobId": jid, "reason": "already running"})
            elif st == "cancelled":
                skipped.append({"jobId": jid, "reason": "already cancelled"})
            elif st == "done":
                skipped.append({"jobId": jid, "reason": "already done"})
            elif st == "error":
                skipped.append({"jobId": jid, "reason": "already error"})
            else:
                skipped.append({"jobId": jid, "reason": f"status={st}"})

    if cancelled:
        log(
            f"music-only cancel: cancelled={cancelled}"
            + (f" skipped={skipped}" if skipped else "")
        )
    return {"ok": True, "cancelled": cancelled, "skipped": skipped}, 200


def seamless_job_snapshot(job):
    pct = job.get("progressPct")
    if pct is not None:
        try:
            pct = float(pct)
        except (TypeError, ValueError):
            pct = None
    return {
        "jobId": job.get("jobId"),
        "name": job.get("name"),
        "status": job.get("status") or "queued",
        "progress": job.get("progress") or "",
        "progressPct": pct,
        "error": job.get("error"),
        "outputName": job.get("outputName"),
        "names": list(job.get("names") or []),
        "startedAt": job.get("startedAt"),
    }


def seamless_jobs_for_health():
    now = time.time()
    out = []
    dead = []
    with SEAMLESS_JOBS_LOCK:
        for jid, job in SEAMLESS_JOBS.items():
            st = job.get("status") or ""
            if st in ("done", "error"):
                finished_at = float(job.get("finishedAt") or 0.0)
                if finished_at and (now - finished_at) > SEAMLESS_JOB_KEEP_FINISHED_SECS:
                    dead.append(jid)
                    continue
            out.append(seamless_job_snapshot(job))
        for jid in dead:
            SEAMLESS_JOBS.pop(jid, None)
    return out


def _set_seamless_job(job_id, **kwargs):
    with SEAMLESS_JOBS_LOCK:
        job = SEAMLESS_JOBS.get(job_id)
        if not job:
            return
        job.update(kwargs)


def _unique_seamless_dest(first_name):
    """<firstSegmentStem>-seamless.<ext> next to recordings; never overwrite natives."""
    stem = Path(first_name).stem
    ext = Path(first_name).suffix.lower() or ".ogg"
    if is_seamless_export_name(first_name):
        # Avoid -seamless-seamless
        import re as _re
        stem = _re.sub(r"-seamless(?:-\d+)?$", "", stem)
    base = f"{stem}-seamless{ext}"
    candidate = REC_DIR / base
    if not candidate.exists():
        return candidate
    n = 2
    while n < 1000:
        candidate = REC_DIR / f"{stem}-seamless-{n}{ext}"
        if not candidate.exists():
            return candidate
        n += 1
    return REC_DIR / f"{stem}-seamless-{int(time.time())}{ext}"


def _probe_same_codecs(paths):
    """Best-effort: True if ffmpeg can concat-copy; None if unknown."""
    # We try copy first and fall back — no probe required.
    return None


def _run_ffmpeg_concat(paths, dest, progress_cb):
    ff = which_ffmpeg()
    if not ff:
        raise RuntimeError("ffmpeg not installed — needed for seamless join")
    REC_DIR.mkdir(parents=True, exist_ok=True)
    list_path = None
    try:
        # concat demuxer list — paths are absolute under REC_DIR
        fd, list_name = tempfile.mkstemp(prefix="seamless-", suffix=".txt", dir=str(REC_DIR))
        os.close(fd)
        list_path = Path(list_name)
        lines = []
        for p in paths:
            # ffmpeg concat demuxer: escape single quotes
            ap = str(p.resolve()).replace("'", r"'\''")
            lines.append(f"file '{ap}'")
        list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        def run(copy_mode):
            cmd = [ff, "-hide_banner", "-y", "-f", "concat", "-safe", "0", "-i", str(list_path)]
            if copy_mode:
                progress_cb("Joining (stream copy)…")
                cmd += ["-c", "copy", str(dest)]
            else:
                progress_cb("Joining (remux/re-encode)…")
                # Prefer remux video + AAC audio; if that fails caller retries? Single remux attempt.
                cmd += ["-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(dest)]
            env = os.environ.copy()
            env["PYTHONWARNINGS"] = "ignore"
            return subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                timeout=None,
                env=env,
            )

        r = run(True)
        if r.returncode == 0 and dest.is_file() and dest.stat().st_size > 0:
            return dest
        err1 = (r.stderr or b"").decode("utf-8", errors="replace")[-600:]
        log(f"seamless copy failed: {err1}")
        try:
            if dest.exists():
                dest.unlink()
        except OSError:
            pass
        r2 = run(False)
        if r2.returncode == 0 and dest.is_file() and dest.stat().st_size > 0:
            return dest
        err2 = (r2.stderr or b"").decode("utf-8", errors="replace")[-600:]
        log(f"seamless remux failed: {err2}")
        try:
            if dest.exists():
                dest.unlink()
        except OSError:
            pass
        # Last resort: re-encode both streams so mismatched codecs still join.
        progress_cb("Joining (re-encode)…")
        cmd3 = [
            ff, "-hide_banner", "-y", "-f", "concat", "-safe", "0", "-i", str(list_path),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(dest),
        ]
        env = os.environ.copy()
        env["PYTHONWARNINGS"] = "ignore"
        r3 = subprocess.run(
            cmd3,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            timeout=None,
            env=env,
        )
        if r3.returncode == 0 and dest.is_file() and dest.stat().st_size > 0:
            return dest
        err3 = (r3.stderr or b"").decode("utf-8", errors="replace")[-600:]
        raise RuntimeError(f"ffmpeg concat failed: {err3 or err2 or err1 or 'unknown'}")
    finally:
        if list_path is not None:
            try:
                list_path.unlink()
            except OSError:
                pass


def seamless_worker(job_id, names):
    try:
        _set_seamless_job(
            job_id, status="running", progress="Preparing…", progressPct=5
        )
        paths = []
        for name in names:
            target = resolve_download_path(name)
            if not target:
                raise RuntimeError(f"not found: {name}")
            if is_music_export_name(name) or is_seamless_export_name(name):
                raise RuntimeError(f"skip export sibling: {name}")
            abspath = os.path.abspath(str(target))
            with LOCK:
                reap_locked()
                busy = any(
                    (rec.get("file") or "")
                    and os.path.abspath(rec.get("file") or "") == abspath
                    for rec in ACTIVE.values()
                )
            if busy:
                raise RuntimeError(
                    f"still recording — wait for segment to finish: {name}"
                )
            if target.stat().st_size <= SCRUB_MAX_BYTES:
                raise RuntimeError(f"segment too small / empty: {name}")
            paths.append(target)

        if len(paths) < 2:
            raise RuntimeError("need at least 2 finished segments to join")

        def progress(msg, pct=None):
            if pct is not None:
                _set_seamless_job(job_id, progress=msg, progressPct=pct)
            else:
                # Default join phase ~50 when ffmpeg reports status without pct
                _set_seamless_job(job_id, progress=msg, progressPct=50)

        dest = _unique_seamless_dest(paths[0].name)
        _run_ffmpeg_concat(paths, dest, progress)
        out_name = dest.name
        _set_seamless_job(
            job_id,
            status="done",
            progress="Done",
            progressPct=100,
            outputName=out_name,
            outputUrl="/api/download/" + urllib.parse.quote(out_name),
            error=None,
            finishedAt=time.time(),
        )
        log(f"seamless done job={job_id} out={out_name} n={len(paths)}")
    except Exception as e:
        msg = str(e) or type(e).__name__
        log(f"seamless error job={job_id}: {msg}")
        _set_seamless_job(
            job_id,
            status="error",
            progress="Error",
            error=msg,
            finishedAt=time.time(),
        )


def start_seamless(body):
    """Join finished segment files into <firstStem>-seamless.<ext>.

    Body: { "names": ["a.ogg", "b.ogg", ...] }
       or { "username": "foo" } using RECENT_SESSIONS / ACTIVE finished segments.
    Never overwrites native segment files. Requires ffmpeg.
    """
    body = body if isinstance(body, dict) else {}
    names = body.get("names")
    username = safe_username(body.get("username")) if body.get("username") else None

    if not names and username:
        prune_recent_sessions()
        with LOCK:
            reap_locked()
            rec = ACTIVE.get(username)
            if rec:
                # Finished only — exclude still-growing active file
                names = list(rec.get("sessionSegments") or [])
            else:
                info = RECENT_SESSIONS.get(username) or {}
                names = list(info.get("segments") or [])

    if not isinstance(names, list) or not names:
        return {"ok": False, "error": "names[] or username with session segments required"}, 400

    clean = []
    seen = set()
    for raw in names:
        if not isinstance(raw, str):
            continue
        name = raw.strip()
        if not name or name in seen:
            continue
        if "/" in name or "\\" in name:
            return {"ok": False, "error": f"invalid name: {name}"}, 400
        if is_music_export_name(name) or is_seamless_export_name(name):
            continue
        seen.add(name)
        clean.append(name)

    if len(clean) < 2:
        return {
            "ok": False,
            "error": "need at least 2 finished segment files to join (got %d)" % len(clean),
        }, 400

    # Validate all exist and none are actively recording
    for name in clean:
        target = resolve_download_path(name)
        if not target:
            return {"ok": False, "error": f"not found: {name}"}, 404
        abspath = os.path.abspath(str(target))
        with LOCK:
            reap_locked()
            busy = any(
                (rec.get("file") or "")
                and os.path.abspath(rec.get("file") or "") == abspath
                for rec in ACTIVE.values()
            )
        if busy:
            return {
                "ok": False,
                "error": f"still recording — wait for segment to finish: {name}",
            }, 409

    # Reuse in-flight job for the same ordered name list
    key = "|".join(clean)
    with SEAMLESS_JOBS_LOCK:
        for jid, job in SEAMLESS_JOBS.items():
            if (job.get("status") or "") in ("queued", "running"):
                if "|".join(job.get("names") or []) == key:
                    return {
                        "ok": True,
                        "jobId": jid,
                        "alreadyRunning": True,
                    }, 200

    if not seamless_available():
        return {
            "ok": False,
            "error": "ffmpeg not installed — needed for seamless join",
            "ffmpeg": False,
            "seamless": False,
        }, 400

    # If seamless sibling already exists for this set's first stem, return already
    first = clean[0]
    stem = Path(first).stem
    ext = Path(first).suffix.lower() or ".ogg"
    existing = REC_DIR / f"{stem}-seamless{ext}"
    if existing.is_file():
        return {
            "ok": True,
            "already": True,
            "outputName": existing.name,
            "outputUrl": "/api/download/" + urllib.parse.quote(existing.name),
        }, 200

    job_id = uuid.uuid4().hex[:12]
    with SEAMLESS_JOBS_LOCK:
        SEAMLESS_JOBS[job_id] = {
            "jobId": job_id,
            "status": "queued",
            "progress": "Queued…",
            "progressPct": 0,
            "error": None,
            "name": first,  # key for UI map (like musicJobs[name])
            "names": list(clean),
            "outputName": None,
            "outputUrl": None,
            "startedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
    t = threading.Thread(
        target=seamless_worker,
        args=(job_id, list(clean)),
        daemon=True,
        name=f"seamless-{job_id}",
    )
    t.start()
    log(f"seamless started job={job_id} n={len(clean)} first={first}")
    return {"ok": True, "jobId": job_id, "names": clean}, 200


def seamless_status(job_id):
    if not job_id or not isinstance(job_id, str):
        return {"ok": False, "error": "invalid jobId"}, 400
    job_id = job_id.strip()
    if not job_id or "/" in job_id or "\\" in job_id or len(job_id) > 64:
        return {"ok": False, "error": "invalid jobId"}, 400
    with SEAMLESS_JOBS_LOCK:
        job = SEAMLESS_JOBS.get(job_id)
        if not job:
            return {"ok": False, "error": "job not found"}, 404
        pct = job.get("progressPct")
        if pct is not None:
            try:
                pct = float(pct)
            except (TypeError, ValueError):
                pct = None
        payload = {
            "ok": True,
            "jobId": job_id,
            "status": job.get("status") or "queued",
            "progress": job.get("progress") or "",
            "progressPct": pct,
            "error": job.get("error"),
            "name": job.get("name"),
            "names": list(job.get("names") or []),
            "outputName": job.get("outputName"),
            "outputUrl": job.get("outputUrl"),
        }
    return payload, 200


def _unique_upload_name(original_name):
    """Save upload under REC_DIR with a safe unique basename."""
    import re as _re
    base = Path(original_name or "upload").name
    base = _re.sub(r"[^\w.\-]+", "_", base).strip("._") or "upload"
    if len(base) > 180:
        stem, ext = Path(base).stem[:140], Path(base).suffix[:20]
        base = stem + ext
    ext = Path(base).suffix.lower()
    if ext not in MUSIC_UPLOAD_EXTS:
        base = base + ".bin"
        # reject later by ext check
    dest = REC_DIR / base
    if not dest.exists():
        return dest
    stem = Path(base).stem
    suf = Path(base).suffix
    n = 2
    while n < 1000:
        dest = REC_DIR / f"{stem}-{n}{suf}"
        if not dest.exists():
            return dest
        n += 1
    return REC_DIR / f"{stem}-{int(time.time())}{suf}"


def parse_multipart_file(handler, max_bytes=MUSIC_UPLOAD_MAX_BYTES):
    """Parse multipart/form-data and return (filename, data_bytes) for field 'file'."""
    ctype = handler.headers.get("Content-Type") or ""
    if "multipart/form-data" not in ctype.lower():
        return None, "expected multipart/form-data"
    import re as _re
    m = _re.search(r"boundary=([^;\s]+)", ctype, _re.I)
    if not m:
        return None, "missing multipart boundary"
    boundary = m.group(1).strip().strip('"')
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except ValueError:
        length = 0
    if length <= 0:
        return None, "empty upload"
    if length > max_bytes + 1024 * 1024:  # allow multipart overhead
        return None, f"upload too large (max {max_bytes // (1024*1024)} MB)"
    raw = handler.rfile.read(length)
    if not raw:
        return None, "empty upload"
    delim = b"--" + boundary.encode("utf-8")
    parts = raw.split(delim)
    for part in parts:
        if not part or part in (b"--", b"--\r\n", b"\r\n"):
            continue
        if part.startswith(b"--"):
            continue
        if part.startswith(b"\r\n"):
            part = part[2:]
        elif part.startswith(b"\n"):
            part = part[1:]
        if part.endswith(b"\r\n"):
            part = part[:-2]
        elif part.endswith(b"\n"):
            part = part[:-1]
        if b"\r\n\r\n" in part:
            header_blob, body = part.split(b"\r\n\r\n", 1)
        elif b"\n\n" in part:
            header_blob, body = part.split(b"\n\n", 1)
        else:
            continue
        headers = header_blob.decode("utf-8", errors="replace")
        if "filename=" not in headers.lower():
            continue
        # Prefer name="file"
        name_m = _re.search(r'name="([^"]+)"', headers, _re.I)
        field = name_m.group(1) if name_m else ""
        fn_m = _re.search(r'filename="([^"]*)"', headers, _re.I)
        if not fn_m:
            fn_m = _re.search(r"filename=([^;\s]+)", headers, _re.I)
        filename = (fn_m.group(1) if fn_m else "").strip()
        if field and field != "file" and not filename:
            continue
        if body.endswith(b"\r\n"):
            body = body[:-2]
        elif body.endswith(b"\n"):
            body = body[:-1]
        if len(body) > max_bytes:
            return None, f"upload too large (max {max_bytes // (1024*1024)} MB)"
        if len(body) == 0:
            return None, "empty file"
        return {"filename": filename or "upload.bin", "data": body}, None
    return None, "no file field found (use form field name=file)"


def save_music_upload(filename, data):
    """Write upload bytes under REC_DIR; return Path or raise."""
    ext = Path(filename or "").suffix.lower()
    if ext not in MUSIC_UPLOAD_EXTS:
        raise ValueError(
            "unsupported type — use mp4/mkv/ts/mp3/m4a/wav/webm/ogg/flac/mov"
        )
    if not data:
        raise ValueError("empty file")
    if len(data) > MUSIC_UPLOAD_MAX_BYTES:
        raise ValueError(f"upload too large (max {MUSIC_UPLOAD_MAX_BYTES // (1024*1024)} MB)")
    REC_DIR.mkdir(parents=True, exist_ok=True)
    dest = _unique_upload_name(filename)
    # Ensure extension preserved/valid
    if dest.suffix.lower() not in MUSIC_UPLOAD_EXTS:
        dest = dest.with_suffix(ext)
        if dest.exists():
            dest = _unique_upload_name(dest.name)
    dest.write_bytes(data)
    return dest


# ─────────────────────────────────────────────────────────────────────────────
# v6.35: Google Drive → Music only (remove voiceover)
#   A) Drive for Desktop (~/Library/CloudStorage/GoogleDrive-*/, /Volumes/GoogleDrive)
#   B) Paste a public Drive link (drive.usercontent.google.com confirm=t flow)
# Both feed the same MUSIC_JOBS queue / DEMUCS_SLOTS (one demucs at a time).
# Demucs runs on ~10 min chunks (htdemucs, --two-stems=vocals, segment 7, -j 1);
# no_vocals stems are joined in order and encoded to OGG.
# ─────────────────────────────────────────────────────────────────────────────
import re as _re_drive
import urllib.error  # noqa: E402

DRIVE_INSTALL_URL = "https://www.google.com/drive/download/"
DRIVE_MEDIA_EXTS = set(MUSIC_UPLOAD_EXTS) | {
    ".opus", ".aif", ".aiff", ".wma", ".mpeg", ".mpg", ".3gp", ".caf", ".mka",
}
DRIVE_MUSIC_SUBFOLDER = "Music only"
DRIVE_OUTPUT_MODES = ("subfolder", "sibling", "recordings")
DRIVE_TMP_DIR = REC_DIR / ".drive-tmp"
DRIVE_HISTORY_FILE = REC_DIR / ".drive-history.json"
DRIVE_HISTORY_MAX = 200
DRIVE_HISTORY_LOCK = threading.Lock()
DEMUCS_CHUNK_SECS = max(5, int(os.environ.get("TWITCH_RECORDER_CHUNK_SECS") or 600))
DEMUCS_SEGMENT = "7"
DRIVE_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    f"(KHTML, like Gecko) TwitchAutoRecorder/{HELPER_VERSION}"
)
# Work dirs / temp files that belong to live jobs — orphan cleanup must skip them.
ACTIVE_WORK_PATHS = set()
ACTIVE_WORK_LOCK = threading.Lock()
# jobId -> running subprocess (Drive/link jobs only) so Cancel can stop it.
DRIVE_JOB_PROCS = {}
# Remember a failed MPS device so later chunks/jobs go straight to CPU.
_DEMUCS_DEVICE_STATE = {"mps_failed": False}
# Browser origins allowed to call Drive / reveal endpoints (Drive file names are private).
DRIVE_ALLOWED_ORIGINS = {
    "null",  # file:// page
    "https://ewanders1-web.github.io",
}


class _JobCancelled(Exception):
    pass


def _register_work_path(p):
    with ACTIVE_WORK_LOCK:
        ACTIVE_WORK_PATHS.add(os.path.abspath(str(p)))


def _unregister_work_path(p):
    with ACTIVE_WORK_LOCK:
        ACTIVE_WORK_PATHS.discard(os.path.abspath(str(p)))


def _is_active_work_path(p):
    with ACTIVE_WORK_LOCK:
        return os.path.abspath(str(p)) in ACTIVE_WORK_PATHS


def origin_allowed(origin):
    """Localhost / file:// / GitHub Pages only (or no Origin header, e.g. curl)."""
    if not origin:
        return True
    o = origin.strip().rstrip("/")
    if o in DRIVE_ALLOWED_ORIGINS:
        return True
    try:
        u = urllib.parse.urlparse(o)
    except ValueError:
        return False
    return u.scheme in ("http", "https") and (u.hostname or "") in ("127.0.0.1", "localhost")


# ── Drive for Desktop detection / safe paths ────────────────────────────────

def _cloudstorage_bases():
    env = os.environ.get("TWITCH_RECORDER_CLOUDSTORAGE")
    if env:
        return [Path(p).expanduser() for p in env.split(os.pathsep) if p.strip()]
    return [Path.home() / "Library" / "CloudStorage"]


def _legacy_drive_volumes():
    env = os.environ.get("TWITCH_RECORDER_DRIVE_VOLUMES")
    if env is not None:
        return [Path(p).expanduser() for p in env.split(os.pathsep) if p.strip()]
    return [Path("/Volumes/GoogleDrive")]


def windows_drive_candidates(env=None, is_dir=None, letters="DEFGHIJKLMNOPQRSTUVWXYZ"):
    """v6.38: Google Drive for Desktop locations on Windows (pure, unit-testable).

    * Streaming mode: a drive letter (G: by default, any letter) whose root holds
      "My Drive" and/or "Shared drives"  → root "G:\\".
    * Mirror / legacy Backup & Sync: %USERPROFILE%\\Google Drive (may itself contain
      "My Drive") and %USERPROFILE%\\My Drive.
    Returns [{label, path, account, kind, shortcuts}] using Windows path syntax.
    """
    env = os.environ if env is None else env
    is_dir = is_dir or os.path.isdir
    out = []
    for letter in letters:
        root = f"{letter}:\\"
        subs = [sc for sc in ("My Drive", "Shared drives") if is_dir(ntpath.join(root, sc))]
        if subs:
            out.append({"label": f"Google Drive ({letter}:)", "path": root, "account": "",
                        "kind": "windows-letter",
                        "shortcuts": [{"label": sc, "path": ntpath.join(root, sc)} for sc in subs]})
    prof = env.get("USERPROFILE") or ""
    if prof:
        gd = ntpath.join(prof, "Google Drive")
        if is_dir(gd):
            inner = ntpath.join(gd, "My Drive")
            md = inner if is_dir(inner) else gd
            out.append({"label": "Google Drive (folder)", "path": gd, "account": "", "kind": "windows-folder",
                        "shortcuts": [{"label": "My Drive", "path": md}]})
        mdf = ntpath.join(prof, "My Drive")
        if is_dir(mdf):
            out.append({"label": "Google Drive (My Drive folder)", "path": mdf, "account": "",
                        "kind": "windows-folder", "shortcuts": [{"label": "My Drive", "path": mdf}]})
    return out


def detect_drive_roots():
    """Return list of {label, path, account, kind, shortcuts:[{label,path}]} (real paths)."""
    roots = []
    seen = set()
    if os.name == "nt":  # v6.38
        try:
            for r in windows_drive_candidates():
                real = os.path.realpath(r["path"])
                if os.path.normcase(real) in seen:
                    continue
                seen.add(os.path.normcase(real))
                r["path"] = real
                r["shortcuts"] = [{"label": sc["label"], "path": os.path.realpath(sc["path"])} for sc in r["shortcuts"]]
                roots.append(r)
        except OSError:
            pass
    for base in _cloudstorage_bases():
        try:
            if not base.is_dir():
                continue
            children = sorted(base.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for child in children:
            try:
                if not child.name.startswith("GoogleDrive-") or not child.is_dir():
                    continue
                real = os.path.realpath(str(child))
            except OSError:
                continue
            if real in seen:
                continue
            seen.add(real)
            account = child.name[len("GoogleDrive-"):]
            roots.append(
                {
                    "label": f"Google Drive ({account})" if account else "Google Drive",
                    "path": real,
                    "account": account,
                    "kind": "cloudstorage",
                }
            )
    for vol in _legacy_drive_volumes():
        try:
            if not vol.is_dir():
                continue
            real = os.path.realpath(str(vol))
        except OSError:
            continue
        if real in seen:
            continue
        seen.add(real)
        roots.append({"label": "Google Drive (legacy volume)", "path": real, "account": "", "kind": "volume"})
    for r in roots:
        if r.get("shortcuts") is not None:
            continue  # v6.38: Windows candidates come with their shortcuts
        shortcuts = []
        for sub in ("My Drive", "Shared drives"):
            p = Path(r["path"]) / sub
            try:
                if p.is_dir():
                    shortcuts.append({"label": sub, "path": os.path.realpath(str(p))})
            except OSError:
                continue
        r["shortcuts"] = shortcuts
    return roots


def _path_within(real, root):
    try:
        # v6.38: normcase so Windows drive letters / case differences compare equal
        r = os.path.normcase(os.path.normpath(root))
        return os.path.normcase(os.path.commonpath([real, root])) == r
    except ValueError:
        return False


def validate_drive_path(raw, roots=None):
    """Resolve raw absolute path; must stay inside a detected Drive root.

    Rejects relative paths, '..' components, NUL, and symlinks that escape.
    Returns (real_path_str, root_dict, None) or (None, None, error).
    """
    if roots is None:
        roots = detect_drive_roots()
    if not roots:
        return None, None, "Google Drive for Desktop not found"
    if not isinstance(raw, str) or not raw.strip():
        return None, None, "path required"
    s = raw.strip()
    if "\x00" in s:
        return None, None, "invalid path"
    if s.startswith("~"):
        s = os.path.expanduser(s)
    if not os.path.isabs(s):
        return None, None, "absolute path required"
    if any(part == ".." for part in Path(s).parts):
        return None, None, "'..' is not allowed in Drive paths"
    try:
        real = os.path.realpath(s)
    except OSError:
        return None, None, "invalid path"
    for r in roots:
        if _path_within(real, r["path"]):
            return real, r, None
    return None, None, "path is outside Google Drive"


def _drive_output_path(src_real, mode):
    stem = music_base_stem(Path(src_real).name)
    name = f"{stem}-music.ogg"
    if mode == "sibling":
        return Path(src_real).parent / name
    if mode == "recordings":
        return REC_DIR / name
    return Path(src_real).parent / DRIVE_MUSIC_SUBFOLDER / name


def _norm_out_mode(mode):
    return mode if mode in DRIVE_OUTPUT_MODES else "subfolder"


def drive_status_payload():
    roots = detect_drive_roots()
    return {
        "ok": True,
        "found": bool(roots),
        "roots": roots,
        "installUrl": DRIVE_INSTALL_URL,
        "platform": sys.platform,
        "outputModes": list(DRIVE_OUTPUT_MODES),
        "musicSubfolder": DRIVE_MUSIC_SUBFOLDER,
        "recordingsDir": str(REC_DIR),
        "chunkSecs": DEMUCS_CHUNK_SECS,
        "demucs": demucs_available(),
        "ffmpeg": bool(which_ffmpeg()),
    }


def drive_list_payload(raw_path, out_mode="subfolder"):
    roots = detect_drive_roots()
    out_mode = _norm_out_mode(out_mode)
    if not roots:
        return {
            "ok": False,
            "found": False,
            "error": "Google Drive for Desktop not found",
            "installUrl": DRIVE_INSTALL_URL,
        }, 404
    if not raw_path:
        # Virtual top level: My Drive / Shared drives per account (or the account root).
        dirs = []
        for r in roots:
            if r["shortcuts"]:
                for sc in r["shortcuts"]:
                    lbl = sc["label"] if len(roots) == 1 else f'{sc["label"]} — {r["account"] or r["label"]}'
                    dirs.append({"name": lbl, "path": sc["path"]})
            else:
                dirs.append({"name": r["label"], "path": r["path"]})
        return {
            "ok": True,
            "found": True,
            "path": "",
            "crumbs": [{"name": "Google Drive", "path": ""}],
            "dirs": dirs,
            "files": [],
            "outMode": out_mode,
        }, 200
    real, root, err = validate_drive_path(raw_path, roots)
    if err:
        return {"ok": False, "error": err}, 400
    if not os.path.isdir(real):
        return {"ok": False, "error": "folder not found"}, 404
    dirs = []
    files = []
    try:
        it = list(os.scandir(real))
    except OSError as e:
        return {"ok": False, "error": f"cannot list folder: {e}"}, 500
    for entry in it:
        name = entry.name
        if name.startswith(".") or name.startswith("~$") or name == "Icon\r":
            continue
        try:
            full = os.path.join(real, name)
            if entry.is_symlink():
                target = os.path.realpath(full)
                if not any(_path_within(target, r["path"]) for r in roots):
                    continue  # symlink escapes Drive — hide it
            if entry.is_dir(follow_symlinks=True):
                dirs.append({"name": name, "path": os.path.realpath(full)})
                continue
            if not entry.is_file(follow_symlinks=True):
                continue
            if Path(name).suffix.lower() not in DRIVE_MEDIA_EXTS:
                continue
            st = entry.stat(follow_symlinks=True)
        except OSError:
            continue
        real_file = os.path.realpath(full)
        is_export = is_music_export_name(name)
        music_path = None
        if not is_export:
            try:
                cand = _drive_output_path(real_file, out_mode)
                if cand.is_file():
                    music_path = str(cand)
            except OSError:
                music_path = None
        files.append(
            {
                "name": name,
                "path": real_file,
                "size": int(st.st_size),
                "mtime": int(st.st_mtime),
                "isMusicExport": is_export,
                "musicPath": music_path,
            }
        )
    dirs.sort(key=lambda d: d["name"].lower())
    files.sort(key=lambda f: f["name"].lower())
    # Breadcrumbs: virtual top → root → each component.
    crumbs = [{"name": "Google Drive", "path": ""}]
    root_path = root["path"]
    crumbs.append({"name": root["label"], "path": root_path})
    rel = os.path.relpath(real, root_path)
    if rel != ".":
        acc = root_path
        for part in Path(rel).parts:
            acc = os.path.join(acc, part)
            crumbs.append({"name": part, "path": acc})
    return {
        "ok": True,
        "found": True,
        "path": real,
        "crumbs": crumbs,
        "dirs": dirs,
        "files": files,
        "outMode": out_mode,
    }, 200


# ── Drive link parsing / download ───────────────────────────────────────────

_DRIVE_ID_RE = r"[A-Za-z0-9_-]{10,}"
_DRIVE_HOSTS = ("drive.google.com", "docs.google.com", "drive.usercontent.google.com")


def parse_drive_file_id(url):
    """Extract a Drive file id from /file/d/<id>/, open?id=, uc?id= links (or a bare id)."""
    s = (url or "").strip() if isinstance(url, str) else ""
    if not s:
        return None, "paste a Google Drive file link"
    if _re_drive.fullmatch(r"[A-Za-z0-9_-]{25,}", s):
        return s, None
    if not _re_drive.match(r"^https?://", s, _re_drive.I):
        s = "https://" + s
    try:
        u = urllib.parse.urlparse(s)
    except ValueError:
        return None, "not a valid link"
    host = (u.hostname or "").lower()
    if host not in _DRIVE_HOSTS:
        return None, "not a Google Drive link (expected drive.google.com/file/d/…)"
    m = _re_drive.search(r"/file/(?:u/\d+/)?d/(" + _DRIVE_ID_RE + ")", u.path)
    if m:
        return m.group(1), None
    q = urllib.parse.parse_qs(u.query)
    for key in ("id",):
        vals = q.get(key) or []
        if vals and _re_drive.fullmatch(_DRIVE_ID_RE, vals[0]):
            return vals[0], None
    if "/folders/" in u.path:
        return None, (
            "that is a folder link — paste a link to a single file, "
            "or use Drive for Desktop to browse the folder"
        )
    return None, "could not find a file id in that link"


def _content_disposition_filename(cd):
    if not cd:
        return None
    m = _re_drive.search(r"filename\*\s*=\s*([^']*)''([^;]+)", cd, _re_drive.I)
    if m:
        try:
            return urllib.parse.unquote(m.group(2).strip().strip('"'), encoding=m.group(1) or "utf-8")
        except (LookupError, ValueError):
            pass
    m = _re_drive.search(r'filename\s*=\s*"([^"]+)"', cd, _re_drive.I)
    if m:
        return m.group(1)
    m = _re_drive.search(r"filename\s*=\s*([^;]+)", cd, _re_drive.I)
    if m:
        return m.group(1).strip()
    return None


def _safe_download_name(name, file_id):
    n = (name or "").replace("\x00", "").strip()
    n = n.replace("/", "_").replace("\\", "_").replace(":", "_")
    n = n.lstrip(".").strip()
    if not n:
        n = f"drive-{file_id}"
    if len(n) > 180:
        stem, ext = os.path.splitext(n)
        n = stem[: 180 - len(ext)] + ext
    return n


class DrivePrivateError(RuntimeError):
    pass


DRIVE_PRIVATE_MSG = (
    "This Drive file is private (Google asked to sign in). Either use Drive for Desktop "
    "(browse it above), or set the file's sharing to \"Anyone with the link\" and try again."
)


def _looks_like_signin(html, final_url):
    low = (html or "").lower()
    fu = (final_url or "").lower()
    if "accounts.google.com" in fu or "servicelogin" in fu:
        return True
    return any(
        k in low
        for k in (
            "accounts.google.com/servicelogin",
            "accounts.google.com/v3/signin",
            "<title>sign in",
            "sign in - google accounts",
            "you need access",
            "request access",
        )
    )


def _drive_confirm_url_from_html(html, file_id):
    """Parse the virus-scan warning form (download-form) or a confirm= token."""
    m = _re_drive.search(r'<form[^>]+id="download-form"[^>]*action="([^"]+)"', html or "", _re_drive.I)
    if not m:
        m = _re_drive.search(r'<form[^>]+action="([^"]+)"[^>]*id="download-form"', html or "", _re_drive.I)
    if m:
        action = m.group(1).replace("&amp;", "&")
        params = {}
        for im in _re_drive.finditer(r"<input[^>]+>", html, _re_drive.I):
            tag = im.group(0)
            nm = _re_drive.search(r'name="([^"]+)"', tag)
            vm = _re_drive.search(r'value="([^"]*)"', tag)
            if nm and 'type="hidden"' in tag.lower():
                params[nm.group(1)] = (vm.group(1) if vm else "").replace("&amp;", "&")
        params.setdefault("id", file_id)
        params.setdefault("export", "download")
        params.setdefault("confirm", "t")
        if action.startswith("/"):
            action = "https://drive.usercontent.google.com" + action
        return action + ("&" if "?" in action else "?") + urllib.parse.urlencode(params)
    m = _re_drive.search(r"confirm=([0-9A-Za-z_-]+)", html or "")
    if m:
        u = (
            "https://drive.usercontent.google.com/download?"
            + urllib.parse.urlencode({"id": file_id, "export": "download", "confirm": m.group(1)})
        )
        um = _re_drive.search(r'name="uuid"\s+value="([^"]+)"', html or "")
        if um:
            u += "&uuid=" + urllib.parse.quote(um.group(1))
        return u
    return None


def drive_open_download(file_id, timeout=60):
    """Open a streaming response for a public Drive file. Raises DrivePrivateError / RuntimeError."""
    base = os.environ.get("TWITCH_RECORDER_DRIVE_DL_BASE") or "https://drive.usercontent.google.com/download"
    url = base + "?" + urllib.parse.urlencode({"id": file_id, "export": "download", "confirm": "t"})
    tried = set()
    for _attempt in range(3):
        tried.add(url)
        req = urllib.request.Request(url, headers={"User-Agent": DRIVE_USER_AGENT})
        try:
            resp = urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read(200000).decode("utf-8", errors="replace")
            except Exception:
                pass
            if e.code in (401, 403) or _looks_like_signin(body, getattr(e, "url", "")):
                raise DrivePrivateError(DRIVE_PRIVATE_MSG)
            if e.code == 404:
                raise RuntimeError(
                    "Google Drive says the file was not found — check the link "
                    "(or it is private: use Drive for Desktop or \"Anyone with the link\")"
                )
            if e.code == 429:
                raise RuntimeError("Google Drive download quota exceeded for this file — try later or use Drive for Desktop")
            raise RuntimeError(f"Google Drive HTTP {e.code}")
        except urllib.error.URLError as e:
            raise RuntimeError(f"could not reach Google Drive: {getattr(e, 'reason', e)}")
        ctype = (resp.headers.get("Content-Type") or "").lower()
        final = resp.geturl() or ""
        if "accounts.google.com" in final.lower():
            resp.close()
            raise DrivePrivateError(DRIVE_PRIVATE_MSG)
        if not ctype.startswith("text/html"):
            return resp
        html = resp.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
        resp.close()
        if _looks_like_signin(html, final):
            raise DrivePrivateError(DRIVE_PRIVATE_MSG)
        low = html.lower()
        if "quota exceeded" in low or "too many users have viewed or downloaded" in low:
            raise RuntimeError("Google Drive download quota exceeded for this file — try later or use Drive for Desktop")
        nxt = _drive_confirm_url_from_html(html, file_id)
        if not nxt or nxt in tried:
            t = _re_drive.search(r"<title>([^<]{0,120})</title>", html, _re_drive.I)
            title = (t.group(1).strip() if t else "").replace("\n", " ")
            raise RuntimeError(
                "Google returned a web page instead of the file"
                + (f" ({title})" if title else "")
                + " — it may be private; use Drive for Desktop or \"Anyone with the link\""
            )
        url = nxt
    raise RuntimeError("Google Drive kept returning a confirmation page")


# ── job plumbing ─────────────────────────────────────────────────────────────

def _job_get(job_id, key, default=None):
    with MUSIC_JOBS_LOCK:
        job = MUSIC_JOBS.get(job_id) or {}
        return job.get(key, default)


def _check_cancel(job_id):
    if _music_job_is_cancelled(job_id):
        raise _JobCancelled()


def _job_run_proc(job_id, cmd, line_cb=None, env=None, timeout=6 * 3600):
    """Run a subprocess that Cancel can stop. Returns (rc, tail_text)."""
    _check_cancel(job_id)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        bufsize=0,
        env=env,
    )
    with MUSIC_JOBS_LOCK:
        DRIVE_JOB_PROCS[job_id] = proc
    tail = []

    def reader():
        buf = ""
        try:
            while True:
                chunk = proc.stdout.read(512)
                if not chunk:
                    break
                buf += chunk.decode("utf-8", errors="replace")
                while True:
                    idx = [i for i in (buf.find("\n"), buf.find("\r")) if i >= 0]
                    if not idx:
                        break
                    i = min(idx)
                    line, buf = buf[:i], buf[i + 1:]
                    if line.strip():
                        tail.append(line)
                        if len(tail) > 120:
                            del tail[:-60]
                        if line_cb:
                            try:
                                line_cb(line)
                            except Exception:
                                pass
            if buf.strip():
                tail.append(buf)
                if line_cb:
                    try:
                        line_cb(buf)
                    except Exception:
                        pass
        except Exception:
            pass

    rt = threading.Thread(target=reader, daemon=True, name=f"drive-proc-{job_id}")
    rt.start()
    started = time.time()
    try:
        while proc.poll() is None:
            if _music_job_is_cancelled(job_id):
                terminate_proc(proc)
                rt.join(timeout=2)
                raise _JobCancelled()
            if time.time() - started > timeout:
                terminate_proc(proc)
                raise RuntimeError(f"{Path(cmd[0]).name} timed out")
            time.sleep(0.3)
        rt.join(timeout=5)
    finally:
        with MUSIC_JOBS_LOCK:
            if DRIVE_JOB_PROCS.get(job_id) is proc:
                DRIVE_JOB_PROCS.pop(job_id, None)
    if proc.returncode != 0 and _music_job_is_cancelled(job_id):
        raise _JobCancelled()  # Cancel killed the process — not an error
    text = "\n".join(tail[-40:])
    return proc.returncode, text


def _which_ffprobe():
    ff = which_ffmpeg()
    if ff:
        cand = Path(ff).with_name("ffprobe" + (".exe" if ff.lower().endswith(".exe") else ""))
        if cand.is_file():
            return str(cand)
    return shutil.which("ffprobe") or shutil.which("ffprobe.exe")


def ffprobe_hint():
    """Plain-English line when ffmpeg is installed but ffprobe is not. None when nothing to say.

    v6.81: Demucs reports 'FFmpeg is not installed' when its ffprobe fallback is missing, which
    used to fail the first FLAC chunk of every job. Chunks now carry a real length, so voice
    removal still runs; this hint says ffprobe is still worth installing."""
    if _which_ffprobe() or not which_ffmpeg():
        return None
    return ("ffprobe: NOT FOUND next to ffmpeg. Voice removal still runs — Demucs chunks are written "
            "with a full FLAC length, so it does not need ffprobe. Install ffprobe from the same "
            "ffmpeg package (Mac: brew install ffmpeg) so Demucs can fall back to it on an odd file.")


# v6.80: ffprobe is optional. Some computers have a lone ffmpeg binary (Quiques-Mach-1:
# ~/bin/ffmpeg with no ffprobe next to it), so every after-stream voice removal failed with
# "ffprobe not found (install ffmpeg)" (6 streams Nov 17–20, no music parts sent). When ffprobe is
# missing, the same facts are read from `ffmpeg -i` (container, audio codec, channels, duration;
# a file with no Duration header is decoded once to find its length).
_RE_FFI_DUR = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_RE_FFI_INPUT = re.compile(r"Input #0,\s*([^\s]+?),?\s+from")
_RE_FFI_AUDIO = re.compile(r"Stream #0:\d+[^:]*:\s*Audio:\s*([A-Za-z0-9_]+)([^\n]*)")
_RE_FFI_TIME = re.compile(r"time=\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


def _ffmpeg_info_text(path, timeout=180):
    ff = which_ffmpeg()
    if not ff:
        raise RuntimeError("ffmpeg not found (install ffmpeg)")
    r = subprocess.run([ff, "-nostdin", "-hide_banner", "-i", str(path)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    return ff, (r.stderr or "")


def _parse_ffmpeg_info(txt):
    """Parse `ffmpeg -i` stderr → {duration, container, audioCodec, channels} (audioCodec None = no audio)."""
    dur = 0.0
    m = _RE_FFI_DUR.search(txt or "")
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    m = _RE_FFI_INPUT.search(txt or "")
    container = m.group(1).rstrip(",") if m else "?"
    m = _RE_FFI_AUDIO.search(txt or "")
    codec, ch = (None, 0)
    if m:
        codec = m.group(1)
        rest = m.group(2).lower()
        if " mono" in rest or ",mono" in rest:
            ch = 1
        elif "stereo" in rest:
            ch = 2
        else:
            mc = re.search(r"(\d+)\s*channels", rest) or re.search(r"\b(\d)\.(\d)\b", rest)
            if mc:
                ch = int(mc.group(1)) + (int(mc.group(2)) if mc.lastindex and mc.lastindex > 1 else 0)
    return {"duration": dur, "container": container, "audioCodec": codec, "channels": ch}


def _ffmpeg_decode_secs(ff, path, timeout=1800):
    """Length by decoding (files whose header has no Duration). 0.0 if unknown."""
    try:
        r = subprocess.run([ff, "-nostdin", "-hide_banner", "-i", str(path), "-vn", "-f", "null", "-"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return 0.0
    hits = _RE_FFI_TIME.findall(r.stderr or "")
    if not hits:
        return 0.0
    h, mi, se = hits[-1]
    return int(h) * 3600 + int(mi) * 60 + float(se)


def probe_media_ffmpeg(path):
    """probe_media without ffprobe (v6.80)."""
    ff, txt = _ffmpeg_info_text(path)
    info = _parse_ffmpeg_info(txt)
    if not info["audioCodec"]:
        tail = txt.strip()[-300:]
        raise RuntimeError("ffmpeg found no audio stream in this file" + (f" ({tail})" if tail else ""))
    if not info["duration"]:
        info["duration"] = _ffmpeg_decode_secs(ff, path)
    return {"duration": info["duration"], "container": info["container"] or "?",
            "audioCodec": info["audioCodec"] or "?"}


def probe_media(path):
    """ffprobe by content (never trusts the extension). Returns dict or raises.
    v6.80: falls back to `ffmpeg -i` when ffprobe is not installed."""
    fp = _which_ffprobe()
    if not fp:
        return probe_media_ffmpeg(path)
    r = subprocess.run(
        [fp, "-v", "error", "-show_entries",
         "format=duration,format_name:stream=codec_type,codec_name",
         "-of", "json", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,  # v6.51
    )
    try:
        data = json.loads(r.stdout or "{}")
    except ValueError:
        data = {}
    fmt = data.get("format") or {}
    audio = [s for s in (data.get("streams") or []) if s.get("codec_type") == "audio"]
    if r.returncode != 0 or not audio:
        err = (r.stderr or "").strip()[-300:]
        raise RuntimeError(
            "ffmpeg found no audio stream in this file" + (f" ({err})" if err else "")
        )
    try:
        dur = float(fmt.get("duration") or 0)
    except (TypeError, ValueError):
        dur = 0.0
    return {
        "duration": dur,
        "container": fmt.get("format_name") or "?",
        "audioCodec": audio[0].get("codec_name") or "?",
    }


def detect_leading_silence(path, max_scan=900):
    """Seconds of leading silence (info only), or 0."""
    ff = which_ffmpeg()
    if not ff:
        return 0.0
    try:
        r = subprocess.run(
            [ff, "-nostdin", "-hide_banner", "-t", str(max_scan), "-i", str(path),
             "-vn", "-af", "silencedetect=noise=-50dB:d=2", "-f", "null", "-"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600,  # v6.51
        )
    except (OSError, subprocess.TimeoutExpired):
        return 0.0
    txt = r.stderr or ""
    m_start = _re_drive.search(r"silence_start:\s*(-?[\d.]+)", txt)
    if not m_start or float(m_start.group(1)) > 0.05:
        return 0.0
    m_end = _re_drive.search(r"silence_end:\s*([\d.]+)", txt)
    if m_end:
        return float(m_end.group(1))
    return float(max_scan)  # silent for the whole scanned window


def _demucs_base_cmd():
    d = which_demucs()
    if not d:
        raise RuntimeError("demucs not installed — pip install demucs (first run downloads models)")
    return [sys.executable, "-m", "demucs"] if d == "python -m demucs" else [d]


def _demucs_devices():
    forced = (os.environ.get("TWITCH_RECORDER_DEMUCS_DEVICE") or "").strip()
    if forced:
        return [forced]
    if sys.platform == "darwin" and not _DEMUCS_DEVICE_STATE["mps_failed"]:
        return ["mps", "cpu"]
    # v6.38: Windows/Linux with an NVIDIA GPU — try CUDA first, CPU fallback on any failure
    if sys.platform != "darwin" and shutil.which("nvidia-smi") and not _DEMUCS_DEVICE_STATE.get("cuda_failed"):
        return ["cuda", "cpu"]
    return ["cpu"]


def _wait_disk_ok(job_id, progress):
    """Disk-low pause between chunks (cancellable). Never deletes anything."""
    paused = False
    while disk_block_error():
        if not paused:
            log(f"drive-music job={job_id}: paused — disk almost full")
            paused = True
        progress("Paused — disk almost full; free space to continue", None)
        _check_cancel(job_id)
        time.sleep(5)
    if paused:
        log(f"drive-music job={job_id}: disk recovered — resuming")


def flac_streaminfo_samples(path):
    """(sample_rate, total_samples) from a FLAC STREAMINFO block, or (None, None).

    total_samples is 0 when the header does not say how long the file is. ffmpeg's segment
    muxer writes that 0 on every chunk but the last, and the last chunk inherits the source
    file's length. Demucs loads via ffprobe first (FileNotFoundError there is reported as
    'FFmpeg is not installed' when ffprobe is missing) and then torchaudio, which rejects a
    FLAC whose sample count is 0."""
    try:
        with open(path, "rb") as fh:
            if fh.read(4) != b"fLaC":
                return None, None
            hdr = fh.read(4)
            if len(hdr) < 4 or (hdr[0] & 0x7F) != 0:
                return None, None
            blen = int.from_bytes(hdr[1:4], "big")
            info = fh.read(min(blen, 34))
        if len(info) < 18:
            return None, None
        word = int.from_bytes(info[10:18], "big")
        sr = (word >> 44) & ((1 << 20) - 1)
        total = word & ((1 << 36) - 1)
        return int(sr), int(total)
    except OSError:
        return None, None


def flac_header_needs_repair(path, max_secs):
    """True when this is a FLAC whose STREAMINFO has no sample count, or claims longer than this chunk.

    A file that is not FLAC (or whose header cannot be read) is left alone — the caller already
    failed the split if ffmpeg did not write chunks."""
    sr, total = flac_streaminfo_samples(path)
    if not sr:
        return False
    if total <= 0:
        return True
    try:
        limit = float(max_secs) + 5.0  # one FLAC frame past the cut is normal
    except (TypeError, ValueError):
        limit = 5.0
    return (total / float(sr)) > limit


def finalize_flac_chunk_headers(ff, chunks, chunk_secs, run):
    """Re-encode any chunk whose STREAMINFO length is missing or impossibly long.

    run(cmd, timeout) -> (rc, tail). A normal ffmpeg FLAC encode writes the real sample
    count back into the header, so Demucs can read the chunk with or without ffprobe.
    Returns how many chunks were rewritten."""
    fixed = 0
    for chunk in chunks:
        chunk = Path(chunk)
        if not flac_header_needs_repair(chunk, chunk_secs):
            continue
        tmp = chunk.with_name(chunk.stem + ".fixing.flac")
        cmd = [ff, "-nostdin", "-v", "error", "-y", "-i", str(chunk), "-c:a", "flac", str(tmp)]
        try:
            rc, tail = run(cmd, 1800)
            sr, total = flac_streaminfo_samples(tmp)
            if rc != 0 or not tmp.is_file() or tmp.stat().st_size <= 0 or not sr or total <= 0:
                raise RuntimeError(
                    f"flac header repair failed for {chunk.name}: {str(tail)[-300:]}")
            os.replace(tmp, chunk)
            fixed += 1
        finally:
            try:
                if tmp.is_file():
                    tmp.unlink()
            except OSError:
                pass
    if fixed:
        log(f"flac chunks: rewrote {fixed} header(s) the segment muxer left without a real length")
    return fixed


def segment_sources_to_flac(ff, srcs, chunks_dir, chunk_secs, run):
    """Split each source into ~chunk_secs FLAC chunks with a real STREAMINFO sample count.

    run(cmd, timeout) -> (rc, tail). The segment muxer is still the one decode pass; chunks
    whose headers are empty or claim the whole source are re-encoded so the length is filled in."""
    chunks_dir = Path(chunks_dir)
    chunks_dir.mkdir(parents=True, exist_ok=True)
    for si, one in enumerate(srcs):
        cmd = [ff, "-nostdin", "-v", "error", "-y", "-i", str(one), "-vn", "-map", "0:a:0",
               "-ac", "2", "-ar", "44100", "-c:a", "flac", "-f", "segment",
               "-segment_time", str(chunk_secs), "-reset_timestamps", "1",
               str(chunks_dir / f"s{si:03d}c%04d.flac")]
        rc, tail = run(cmd, 3 * 3600)
        if rc != 0:
            raise RuntimeError(f"ffmpeg split failed: {str(tail)[-400:]}")
    chunks = sorted(p for p in chunks_dir.glob("s*c*.flac") if p.is_file() and ".fixing." not in p.name)
    if not chunks:
        raise RuntimeError("ffmpeg split produced no chunks")
    finalize_flac_chunk_headers(ff, chunks, chunk_secs, run)
    return chunks


def chunked_demucs_no_vocals(job_id, src, work, duration, progress, pct_lo=20.0, pct_hi=90.0):
    """Split src (a path or list of paths, in order) into ~DEMUCS_CHUNK_SECS FLAC chunks,
    demucs each, return ordered no_vocals list."""
    srcs = list(src) if isinstance(src, (list, tuple)) else [src]
    ff = which_ffmpeg()
    if not ff:
        raise RuntimeError("ffmpeg not found")
    chunks_dir = Path(work) / "chunks"
    stems_dir = Path(work) / "stems"
    sep_dir = Path(work) / "sep"
    for d in (chunks_dir, stems_dir, sep_dir):
        d.mkdir(parents=True, exist_ok=True)
    est = max(1, int((duration or 0) // DEMUCS_CHUNK_SECS) + (1 if (duration or 0) % DEMUCS_CHUNK_SECS else 0))
    progress(f"Splitting into {DEMUCS_CHUNK_SECS // 60 or 1}-min chunks (~{est})…", pct_lo - 2)
    # v6.81: segment-muxer FLAC leaves the first chunks with total_samples=0 (Demucs then
    # needs ffprobe). Re-encode those so every chunk header carries its real length.
    chunks = segment_sources_to_flac(
        ff, srcs, chunks_dir, DEMUCS_CHUNK_SECS,
        lambda cmd, timeout=3 * 3600: _job_run_proc(job_id, cmd, timeout=timeout))
    n = len(chunks)
    base_cmd = demucs_cmd_base()  # v6.56
    span = pct_hi - pct_lo
    outs = []
    for i, chunk in enumerate(chunks):
        _check_cancel(job_id)
        _wait_disk_ok(job_id, progress)
        label = f"Demucs chunk {i + 1}/{n}"
        progress(f"{label}…", round(pct_lo + span * i / n, 1))
        out_dir = sep_dir / chunk.stem
        state = {"pct": 0.0}

        def on_line(line, i=i, label=label, state=state):
            _msg, p = _parse_demucs_progress_line(line)
            if p is not None and p >= state["pct"]:
                state["pct"] = p
                progress(f"{label} · {p:.0f}%", round(pct_lo + span * (i + p / 100.0) / n, 1))

        last_err = ""
        stem_wav = None
        for dev in _demucs_devices():
            shutil.rmtree(out_dir, ignore_errors=True)
            env = dict(os.environ)
            env["PYTORCH_ENABLE_MPS_FALLBACK"] = "1"
            cmd = base_cmd + [
                "-n", "htdemucs", "--two-stems=vocals", "--segment", DEMUCS_SEGMENT,
                "-j", "1", "-d", dev, "--clip-mode", "clamp",
                "--filename", "{stem}.{ext}", "-o", str(out_dir), str(chunk),
            ]
            state["pct"] = 0.0
            rc, tail = _job_run_proc(job_id, cmd, line_cb=on_line, env=env)
            cand = out_dir / "htdemucs" / "no_vocals.wav"
            if rc == 0 and cand.is_file():
                stem_wav = cand
                break
            last_err = tail[-500:]
            if dev == "cuda":
                _DEMUCS_DEVICE_STATE["cuda_failed"] = True
                progress(f"{label}: CUDA failed, retrying on CPU…", None)
            if dev == "mps":
                _DEMUCS_DEVICE_STATE["mps_failed"] = True
                log(f"drive-music job={job_id}: demucs on mps failed — falling back to cpu")
                progress(f"{label}: MPS failed, retrying on CPU…", None)
        # v6.61: one demucs run dying (memory pressure, a killed process, a sleep/wake blip) no longer
        # throws away hours of finished chunks — the same chunk is tried again on the CPU first.
        tries = 0
        while stem_wav is None and tries < DEMUCS_CHUNK_RETRIES and not _pipeline_error_is_permanent(last_err):
            tries += 1
            log(f"drive-music job={job_id}: demucs chunk {i + 1}/{n} failed — trying it again on cpu "
                f"(retry {tries}/{DEMUCS_CHUNK_RETRIES}): {(last_err or 'unknown')[-200:]}")
            progress(f"{label} failed — trying that chunk again…", None)
            _CHUNK_RETRY_STATS["retries"] += 1
            t_end = time.time() + DEMUCS_CHUNK_RETRY_PAUSE_SECS
            while time.time() < t_end:
                _check_cancel(job_id)
                time.sleep(0.5)
            shutil.rmtree(out_dir, ignore_errors=True)
            env = dict(os.environ)
            env["PYTORCH_ENABLE_MPS_FALLBACK"] = "1"
            cmd = base_cmd + [
                "-n", "htdemucs", "--two-stems=vocals", "--segment", DEMUCS_SEGMENT,
                "-j", "1", "-d", "cpu", "--clip-mode", "clamp",
                "--filename", "{stem}.{ext}", "-o", str(out_dir), str(chunk),
            ]
            state["pct"] = 0.0
            rc, tail = _job_run_proc(job_id, cmd, line_cb=on_line, env=env)
            cand = out_dir / "htdemucs" / "no_vocals.wav"
            if rc == 0 and cand.is_file():
                stem_wav = cand
                _CHUNK_RETRY_STATS["saved"] += 1
                log(f"drive-music job={job_id}: demucs chunk {i + 1}/{n} worked on retry {tries}")
            else:
                last_err = tail[-500:]
        if stem_wav is None:
            log(f"drive-music job={job_id}: demucs failed on chunk {i + 1}/{n}: {last_err or 'unknown'}")
            raise RuntimeError(friendly_demucs_error(last_err, f"demucs (chunk {i + 1}/{n})"))  # v6.56
        # Keep only no_vocals, as FLAC (saves ~45% disk on 4 h files).
        flac = stems_dir / f"{chunk.stem}.flac"
        rc, tail = _job_run_proc(
            job_id, [ff, "-nostdin", "-v", "error", "-y", "-i", str(stem_wav), "-c:a", "flac", str(flac)],
            timeout=1800,
        )
        if rc != 0 or not flac.is_file():
            raise RuntimeError(f"ffmpeg stem convert failed: {tail[-300:]}")
        shutil.rmtree(out_dir, ignore_errors=True)
        try:
            chunk.unlink()
        except OSError:
            pass
        outs.append(flac)
    return outs


def encode_joined_ogg(job_id, parts, out_path, duration, progress, pct_lo=90.0, pct_hi=99.0, codec_args=None):
    """Concat voice-removed (lossless FLAC) parts in order → OGG. v6.73: two-pass loudnorm to -14 LUFS /
    -1.5 dBTP (TWITCH_RECORDER_LOUDNORM=0 to skip) and Opus 48 kHz 180 kb/s CBR (Vorbis fallback)."""
    lst = Path(out_path).with_suffix(".txt")
    with open(lst, "w", encoding="utf-8") as fh:
        for p in parts:
            fh.write("file '" + str(p).replace("'", "'\\''") + "'\n")
    return encode_music_ogg(job_id, ["-f", "concat", "-safe", "0", "-i", str(lst)], out_path, duration,
                            progress, pct_lo=pct_lo, pct_hi=pct_hi, codec_args=codec_args)


# ─── v6.73: LOUDER, EVEN VOLUME + BETTER MUSIC ENCODE ───────────────────────────────────────────
# Every music-only file (Fast / All voices / Talk only; History, Drive, after-stream pipeline) is
# volume-leveled with ffmpeg's two-pass EBU R128 loudnorm: pass 1 measures the whole set, pass 2 applies
# one gain (linear mode whenever the peak ceiling allows it, otherwise loudnorm's gentle dynamic mode) to
# -14 LUFS integrated, -1.5 dBTP true peak (-1 overshot after lossy encoding in testing). After encoding,
# the true peak is checked; if it's still above -1 dBTP the file is re-encoded once a little quieter.
# If the measure pass fails (odd file, silence, old ffmpeg) the file is saved without leveling — logged.
# Encode: Opus stereo 48 kHz 180 kb/s CBR in .ogg (falls back to Vorbis q6 when libopus is missing).
# Env: TWITCH_RECORDER_LOUDNORM=0 → no volume leveling; TWITCH_RECORDER_MUSIC_CODEC=vorbis → old Vorbis q6.
LOUDNORM_ON = (os.environ.get("TWITCH_RECORDER_LOUDNORM") or "").strip().lower() not in ("0", "off", "false", "no")
LOUDNORM_I = -14.0
LOUDNORM_TP = -1.5
LOUDNORM_LRA = 11.0
LOUDNORM_TP_CEIL = -1.0  # measured on the encoded file; above this → one quieter re-encode
LOUDNORM_KEYS = ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")
MUSIC_OPUS_ARGS = ["-c:a", "libopus", "-b:a", "180k", "-vbr", "off", "-application", "audio",
                   "-ar", "48000", "-ac", "2"]
MUSIC_VORBIS_ARGS = ["-c:a", "libvorbis", "-q:a", "6", "-ar", "44100", "-ac", "2"]  # ≤ v6.72 default
MUSIC_CODEC_VORBIS = (os.environ.get("TWITCH_RECORDER_MUSIC_CODEC") or "").strip().lower() == "vorbis"


def music_codec_choices(codec_args=None):
    """Encoder arg lists to try in order (first that works wins)."""
    first = [MUSIC_VORBIS_ARGS, MUSIC_OPUS_ARGS] if MUSIC_CODEC_VORBIS else [MUSIC_OPUS_ARGS, MUSIC_VORBIS_ARGS]
    out = []
    for a in ([list(codec_args)] if codec_args else []) + first + [
            ["-c:a", "libvorbis", "-q:a", "5", "-ar", "48000"], ["-c:a", "libopus", "-b:a", "128k", "-ar", "48000"]]:
        if a not in out:
            out.append(a)
    return out


def parse_loudnorm_json(text):
    """The loudnorm print_format=json block from ffmpeg output → dict of floats, or None."""
    text = text or ""
    j = text.rfind("}")
    i = text.rfind("{", 0, j) if j >= 0 else -1
    if i < 0:
        return None
    try:
        raw = json.loads(text[i:j + 1])
    except ValueError:
        return None
    out = {}
    for k in LOUDNORM_KEYS:
        try:
            v = float(raw.get(k))
        except (TypeError, ValueError):
            return None
        if v != v or v in (float("inf"), float("-inf")):
            return None
        out[k] = v
    if out["input_i"] <= -70.0:  # silence / near-silence: nothing sensible to level
        return None
    return out


def loudnorm_measure(job_id, in_args, tp=LOUDNORM_TP, timeout=3 * 3600):
    """Pass 1: measure loudness of in_args (ffmpeg input args). Returns dict or None."""
    ff = which_ffmpeg()
    if not ff:
        return None
    cmd = [ff, "-nostdin", "-hide_banner", "-nostats", "-v", "info", *in_args, "-vn", "-map", "0:a:0",
           "-af", f"loudnorm=I={LOUDNORM_I:g}:TP={tp:g}:LRA={LOUDNORM_LRA:g}:print_format=json",
           "-f", "null", "-"]
    if job_id:
        rc, text = _job_run_proc(job_id, cmd, timeout=timeout)
    else:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout)
        rc, text = r.returncode, (r.stderr or "") + (r.stdout or "")
    if rc != 0:
        return None
    return parse_loudnorm_json(text)


def loudnorm_af(meas, tp=LOUDNORM_TP, extra_gain_db=0.0):
    """Pass 2 filter from pass-1 numbers (linear when possible). extra_gain_db < 0 → a touch quieter."""
    af = (f"loudnorm=I={LOUDNORM_I:g}:TP={tp:g}:LRA={LOUDNORM_LRA:g}"
          f":measured_I={meas['input_i']:.2f}:measured_TP={meas['input_tp']:.2f}"
          f":measured_LRA={meas['input_lra']:.2f}:measured_thresh={meas['input_thresh']:.2f}"
          f":offset={meas['target_offset']:.2f}:linear=true:print_format=none")
    if extra_gain_db:
        af += f",volume={extra_gain_db:.2f}dB"
    return af


def encode_music_ogg(job_id, in_args, out_path, duration, progress, pct_lo=90.0, pct_hi=99.0,
                     codec_args=None, normalize=True):
    """v6.73: (optional two-pass loudnorm) + encode in_args → out_path (.ogg). Returns Path."""
    ff = which_ffmpeg()
    if not ff:
        raise RuntimeError("ffmpeg not found")
    out_path = Path(out_path)
    dur_us = max(1.0, float(duration or 0)) * 1_000_000
    meas = None
    if normalize and LOUDNORM_ON:
        progress("Measuring loudness…", pct_lo)
        try:
            meas = loudnorm_measure(job_id, in_args)
        except _JobCancelled:
            raise
        except Exception as e:  # never fail the job over leveling
            log(f"loudnorm: measure failed ({e}) — saving without volume leveling")
            meas = None
        if meas is None:
            log("loudnorm: could not measure loudness — saving without volume leveling")
        else:
            log(f"loudnorm: measured {meas['input_i']:.1f} LUFS / {meas['input_tp']:.1f} dBTP → "
                f"{LOUDNORM_I:g} LUFS / {LOUDNORM_TP:g} dBTP")
    enc_lo = pct_lo + (pct_hi - pct_lo) * (0.35 if meas else 0.0)

    def run_encode(af):
        def on_line(line):
            if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                try:
                    v = float(line.split("=", 1)[1])
                except ValueError:
                    return
                frac = max(0.0, min(1.0, v / dur_us))
                progress(f"Encoding OGG · {frac * 100:.0f}%", round(enc_lo + (pct_hi - enc_lo) * frac, 1))

        last = ""
        for args in music_codec_choices(codec_args):
            args = list(args)
            if af and "-ar" not in args:
                args += ["-ar", "48000"]  # loudnorm works at 192 kHz internally — never write that out
            progress("Encoding OGG…", enc_lo)
            cmd = [ff, "-nostdin", "-v", "error", "-y", *in_args, "-vn", "-map", "0:a:0"]
            if af:
                cmd += ["-af", af]
            cmd += [*args, "-f", "ogg", "-progress", "pipe:1", "-nostats", str(out_path)]
            if job_id:
                rc, tail = _job_run_proc(job_id, cmd, line_cb=on_line, timeout=3 * 3600)
            else:
                r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                   errors="replace", timeout=3 * 3600)
                rc, tail = r.returncode, (r.stderr or "")
            if rc == 0 and out_path.is_file() and out_path.stat().st_size > 0:
                return out_path
            last = tail[-400:]
        if af:
            log(f"loudnorm: leveled encode failed ({last[-160:]}) — trying without volume leveling")
            return None
        raise RuntimeError(f"ffmpeg encode failed: {last}")

    if meas is None:
        return run_encode(None)
    res = run_encode(loudnorm_af(meas))
    if res is None:
        return run_encode(None)
    # The lossy encode can push true peak a little past the ceiling — check the real file once.
    try:
        progress("Checking volume…", pct_hi)
        got = loudnorm_measure(job_id, ["-i", str(out_path)])
    except _JobCancelled:
        raise
    except Exception as e:
        got = None
        log(f"loudnorm: post-check skipped ({e})")
    if got and got["input_tp"] > LOUDNORM_TP_CEIL:
        over = got["input_tp"] - LOUDNORM_TP
        log(f"loudnorm: encoded peak {got['input_tp']:.2f} dBTP > {LOUDNORM_TP_CEIL:g} — re-encoding "
            f"{over:.2f} dB quieter")
        res2 = run_encode(loudnorm_af(meas, extra_gain_db=-over))
        if res2 is not None:
            res = res2
    elif got:
        log(f"loudnorm: encoded {got['input_i']:.1f} LUFS / {got['input_tp']:.2f} dBTP")
    return res


# ─── v6.69: TALK-ONLY HYBRID VOICE REMOVAL ───────────────────────────────────
# After demucs two-stems, keep song vocals; remove only the DJ talking via ECAPA
# speaker embeddings (speechbrain spkrec-ecapa-voxceleb) matched to a per-streamer
# voiceprint. Proven on Skratch Bastid Clip C (cutoff 0.33) and Red Alert prototypes.
# v6.72: opt-in only (pick Talk only on the page or userVoiceQuality). Auto = All voices again.
# Was the v6.69 default when demucs is available (auto → talkonly). Falls back to Better (full wipe)
# then Fast. Voiceprints: ~/TwitchRecordings/.voiceprints/<streamer>.npz
# Opt-out of speechbrain auto-install: TWITCH_RECORDER_TALKONLY_AUTOINSTALL=0
# Cutoff: TWITCH_RECORDER_TALKONLY_CUTOFF (default 0.33)
# Model cache: ~/.twitch-recorder/ecapa_model (Windows: %LOCALAPPDATA%\TwitchRecorder\ecapa_model)

TALKONLY_WIN_SECS = 1.6
TALKONLY_HOP_SECS = 0.4
TALKONLY_SMOOTH_WINDOWS = 5  # ~2 s moving average
TALKONLY_RMS_GATE = 3e-3
TALKONLY_PAD_SECS = 0.3
TALKONLY_MERGE_GAP_SECS = 1.0
TALKONLY_MIN_SEG_SECS = 0.8
TALKONLY_XFADE_SECS = 0.05
TALKONLY_REFINE_COS = 0.55
TALKONLY_ENROLL_MIN = 8  # minimum seed windows for a usable voiceprint
try:
    TALKONLY_CUTOFF = float(os.environ.get("TWITCH_RECORDER_TALKONLY_CUTOFF") or "0.33")
except ValueError:
    TALKONLY_CUTOFF = 0.33
TALKONLY_AUTOINSTALL = os.environ.get("TWITCH_RECORDER_TALKONLY_AUTOINSTALL", "1") != "0"
# v6.81: a False probe used to stick until the helper restarted, so installing speechbrain
# later never turned Talk only on. True stays cached (it does not uninstall itself); a False
# answer is checked again after this many seconds, and every Talk only job forces a fresh probe.
TALKONLY_RECHECK_SECS = _env_secs("TWITCH_RECORDER_TALKONLY_RECHECK_SECS", 300, 0)
TALKONLY_STATE = {
    "speechbrain": None,  # True/False after probe
    "probedAt": 0.0,
    "installTried": False,
    "installError": None,
    "modelDir": None,
    "lastError": None,
}


class _TalkOnlyError(RuntimeError):
    """Talk-only path cannot run — caller should fall back to Better."""


def voiceprints_dir():
    d = REC_DIR / ".voiceprints"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return d


def ecapa_model_dir():
    env = os.environ.get("TWITCH_RECORDER_ECAPA_DIR")
    if env:
        return Path(env).expanduser()
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "TwitchRecorder" / "ecapa_model"
    return Path.home() / ".twitch-recorder" / "ecapa_model"


def talkonly_python():
    """Interpreter that should import torch + speechbrain (demucs' Python preferred)."""
    return demucs_python() or sys.executable


def _probe_speechbrain(py=None):
    py = py or talkonly_python()
    if not py:
        return False, "no Python for talk-only"
    try:
        r = subprocess.run(
            [py, "-c",
             "import torch,numpy; from speechbrain.inference.speaker import EncoderClassifier; print('ok')"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120, stdin=subprocess.DEVNULL, **_no_window_kw(),
        )
        if r.returncode == 0 and "ok" in (r.stdout or ""):
            return True, None
        err = ((r.stderr or r.stdout or "")[-300:]).strip() or f"exit {r.returncode}"
        return False, err
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)


def speechbrain_available(force=False):
    """True when torch + speechbrain import. A failed check is retried (v6.81) so installing
    speechbrain later is picked up without restarting the helper; a successful check stays
    cached until a Talk only job forces a new probe."""
    now = time.time()
    cached = TALKONLY_STATE.get("speechbrain")
    probed = float(TALKONLY_STATE.get("probedAt") or 0)
    if not force and cached is True:
        return True
    if not force and cached is False and (now - probed) < TALKONLY_RECHECK_SECS:
        return False
    ok, err = _probe_speechbrain()
    TALKONLY_STATE["speechbrain"] = ok
    TALKONLY_STATE["probedAt"] = time.time()
    if ok:
        TALKONLY_STATE["lastError"] = None
    else:
        TALKONLY_STATE["lastError"] = err
    return ok


def ensure_speechbrain(progress=None):
    """Install speechbrain into demucs' Python when missing (first talkonly job only).
    v6.72: only reached from a job that resolved to Talk only — Auto / All voices / Fast never
    install speechbrain or download the ECAPA model.
    v6.81: every job probes again, so a speechbrain installed after the helper started is used."""
    if speechbrain_available(force=True):
        return True
    if not TALKONLY_AUTOINSTALL:
        TALKONLY_STATE["installError"] = "auto-install disabled (TWITCH_RECORDER_TALKONLY_AUTOINSTALL=0)"
        return False
    py = talkonly_python()
    if not py:
        TALKONLY_STATE["installError"] = "no Python that can run demucs"
        return False
    if TALKONLY_STATE["installTried"]:
        return speechbrain_available(force=True)
    TALKONLY_STATE["installTried"] = True
    if progress:
        progress("Installing speechbrain for Talk only (one-time)…", None)
    log(f"talkonly: pip install speechbrain into {py}")
    try:
        r = subprocess.run(
            [py, "-m", "pip", "install", "--upgrade", "speechbrain", "soundfile"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=900, stdin=subprocess.DEVNULL, **_no_window_kw(),
        )
        if r.returncode != 0:
            TALKONLY_STATE["installError"] = ((r.stderr or r.stdout or "")[-400:]).strip()
            log(f"talkonly: speechbrain install failed: {TALKONLY_STATE['installError']}")
            return False
    except (OSError, subprocess.TimeoutExpired) as e:
        TALKONLY_STATE["installError"] = str(e)
        log(f"talkonly: speechbrain install error: {e}")
        return False
    ok = speechbrain_available(force=True)
    if ok:
        log("talkonly: speechbrain ready")
        TALKONLY_STATE["installError"] = None
    return ok


def talkonly_snapshot():
    sb = speechbrain_available()
    return {
        "available": bool(sb and demucs_available()),
        "speechbrain": sb,
        "demucs": demucs_available(),
        "autoInstall": TALKONLY_AUTOINSTALL,
        "installError": TALKONLY_STATE.get("installError"),
        "lastError": TALKONLY_STATE.get("lastError"),
        "cutoff": TALKONLY_CUTOFF,
        "voiceprintsDir": str(voiceprints_dir()),
        "modelDir": str(ecapa_model_dir()),
    }


def _streamer_from_name(name):
    u, _ = parse_recording_stamp(name)
    return (u or "").lower() or None


def user_voice_quality(username):
    """Optional per-streamer override from .drive-pipeline.json userVoiceQuality."""
    u = safe_username(username) if username else None
    if not u:
        return None
    with PIPELINE_LOCK:
        m = PIPELINE.get("userVoiceQuality") or {}
        return _norm_voice_quality(m.get(u))


def load_voiceprint(streamer):
    if not streamer:
        return None
    p = voiceprints_dir() / f"{streamer.lower()}.npz"
    if not p.is_file():
        return None
    try:
        # npz via numpy if available; else skip (worker will rewrite)
        import numpy as _np
        d = _np.load(str(p), allow_pickle=True)
        c = d["centroid"]
        n = float(d["n"]) if "n" in d.files else 0.0
        return {"centroid": c, "n": n, "path": str(p)}
    except Exception as e:
        log(f"talkonly: voiceprint load failed {p.name}: {e}")
        return None


def save_voiceprint(streamer, centroid, n=0, meta=None):
    if not streamer or centroid is None:
        return None
    try:
        import numpy as _np
        p = voiceprints_dir() / f"{streamer.lower()}.npz"
        payload = {"centroid": _np.asarray(centroid, dtype="float32"), "n": float(n),
                   "updatedAt": time.time(), "helper": HELPER_VERSION}
        if meta:
            payload["meta"] = str(meta)[:200]
        _np.savez(str(p), **payload)
        return str(p)
    except Exception as e:
        log(f"talkonly: voiceprint save failed: {e}")
        return None


def talkonly_smooth(scores, k=TALKONLY_SMOOTH_WINDOWS):
    """Moving average (uniform filter) without scipy."""
    if not scores:
        return []
    if k <= 1:
        return list(scores)
    n = len(scores)
    half = k // 2
    out = [0.0] * n
    # prefix sums for O(n)
    pref = [0.0]
    for x in scores:
        pref.append(pref[-1] + float(x))
    for i in range(n):
        a = max(0, i - half)
        b = min(n, i + half + 1)
        out[i] = (pref[b] - pref[a]) / (b - a)
    return out


def talkonly_mask_segments(times, scores, rms, cutoff=None,
                           pad=TALKONLY_PAD_SECS, merge_gap=TALKONLY_MERGE_GAP_SECS,
                           min_seg=TALKONLY_MIN_SEG_SECS, win=TALKONLY_WIN_SECS,
                           hop=TALKONLY_HOP_SECS, rms_gate=TALKONLY_RMS_GATE):
    """Build talk mask segments (start, end) in absolute seconds from window scores.
    Matches skratch render.py: smooth → gate → center 0.8s of each window → merge → pad."""
    cutoff = TALKONLY_CUTOFF if cutoff is None else float(cutoff)
    if not times:
        return []
    sm = talkonly_smooth(scores, TALKONLY_SMOOTH_WINDOWS)
    on = [(sm[i] > cutoff) and (float(rms[i]) > rms_gate) for i in range(len(sm))]
    # rasterize at 10 ms
    fr = 0.01
    last_t = float(times[-1]) + win
    n = int(last_t / fr) + 2
    m = [False] * n
    for ti, o in zip(times, on):
        if not o:
            continue
        # center 0.8 s of the 1.6 s window (ti+0.4 .. ti+1.2)
        a = int((float(ti) + 0.4) / fr)
        b = int((float(ti) + 1.2) / fr)
        a = max(0, a)
        b = min(n, b)
        for j in range(a, b):
            m[j] = True
    segs = []
    i = 0
    while i < n:
        if not m[i]:
            i += 1
            continue
        j = i
        while j < n and m[j]:
            j += 1
        segs.append((i * fr, j * fr))
        i = j
    mg = []
    for a, b in segs:
        if mg and a - mg[-1][1] < merge_gap:
            mg[-1] = (mg[-1][0], b)
        else:
            mg.append((a, b))
    out = []
    for a, b in mg:
        if b - a < min_seg:
            continue
        out.append((max(0.0, a - pad), b + pad))
    return out


def talkonly_render_mix(orig, no_vocals, sr, segments, xfade=TALKONLY_XFADE_SECS):
    """Crossfade orig→no_vocals on talk segments. orig/no_vocals are list-of-frames
    (each frame = (L,R) floats) or nested lists. Returns same shape as orig."""
    n = len(orig)
    if n == 0:
        return orig
    # Build gate 0..1 per sample
    g = [0.0] * n
    for a, b in segments:
        i0 = max(0, int(a * sr))
        i1 = min(n, int(b * sr))
        for i in range(i0, i1):
            g[i] = 1.0
    k = max(1, int(xfade * sr))
    if k > 1:
        # box smooth via prefix sums (O(n))
        pref = [0.0]
        for x in g:
            pref.append(pref[-1] + x)
        outg = [0.0] * n
        for i in range(n):
            a = max(0, i - k + 1)
            outg[i] = (pref[i + 1] - pref[a]) / (i - a + 1)
        g = outg
    # Mix: (1-g)*orig + g*no_vocals
    nv = no_vocals
    if len(nv) < n:
        nv = list(nv) + [orig[i] for i in range(len(nv), n)]
    mixed = []
    stereo = isinstance(orig[0], (list, tuple))
    for i in range(n):
        gi = g[i]
        if stereo:
            o = orig[i]
            v = nv[i] if i < len(nv) else o
            # pad nv channels
            if not isinstance(v, (list, tuple)):
                v = (v, v)
            if not isinstance(o, (list, tuple)):
                o = (o, o)
            mixed.append(((1 - gi) * float(o[0]) + gi * float(v[0]),
                          (1 - gi) * float(o[1]) + gi * float(v[1])))
        else:
            mixed.append((1 - gi) * float(orig[i]) + gi * float(nv[i] if i < len(nv) else orig[i]))
    return mixed


def _read_wav_f32_stereo(path):
    """Read wav → (sr, frames as list of (L,R) float -1..1). Prefer soundfile/numpy, else wave."""
    try:
        import numpy as _np
        import soundfile as _sf
        x, sr = _sf.read(str(path), dtype="float32", always_2d=True)
        if x.shape[1] == 1:
            x = _np.repeat(x, 2, axis=1)
        return int(sr), [(float(a), float(b)) for a, b in x[:, :2]]
    except Exception:
        pass
    import wave
    import struct
    with wave.open(str(path), "rb") as w:
        sr = w.getframerate()
        ch = w.getnchannels()
        sw = w.getsampwidth()
        n = w.getnframes()
        raw = w.readframes(n)
    if sw == 2:
        fmt = "<" + "h" * (len(raw) // 2)
        samples = struct.unpack(fmt, raw)
        scale = 32768.0
    elif sw == 4:
        fmt = "<" + "i" * (len(raw) // 4)
        samples = struct.unpack(fmt, raw)
        scale = 2147483648.0
    else:
        raise RuntimeError(f"unsupported wav sample width {sw}")
    frames = []
    if ch == 1:
        for s in samples:
            v = s / scale
            frames.append((v, v))
    else:
        for i in range(0, len(samples) - 1, ch):
            frames.append((samples[i] / scale, samples[i + 1] / scale))
    return sr, frames


def _write_wav_f32_stereo(path, sr, frames):
    try:
        import numpy as _np
        import soundfile as _sf
        arr = _np.asarray(frames, dtype="float32")
        if arr.ndim == 1:
            arr = _np.stack([arr, arr], axis=1)
        _sf.write(str(path), arr, sr, subtype="PCM_16")
        return
    except Exception:
        pass
    import wave
    import struct
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        buf = bytearray()
        for fr in frames:
            if isinstance(fr, (list, tuple)):
                l, r = float(fr[0]), float(fr[1])
            else:
                l = r = float(fr)
            for v in (l, r):
                i = int(max(-1.0, min(1.0, v)) * 32767.0)
                buf += struct.pack("<h", i)
        w.writeframes(bytes(buf))


# Embedded worker: runs under demucs' Python (torch + speechbrain + numpy).
_TALKONLY_WORKER = r'''
import json, sys, os, subprocess
import numpy as np
WIN, HOP = 1.6, 0.4
RMS_GATE = 3e-3
REFINE = 0.55
ENROLL_MIN = 8

def ffmpeg_mono16(path, ff):
    r = subprocess.run([ff, "-nostdin", "-v", "error", "-i", path, "-ac", "1", "-ar", "16000",
                        "-f", "f32le", "-"], capture_output=True, timeout=3600)
    if r.returncode != 0:
        raise RuntimeError("ffmpeg decode failed: " + (r.stderr[-200:].decode("utf-8", "replace")))
    return np.frombuffer(r.stdout, dtype=np.float32)

def windows(x, off=0.0):
    ts, rms, B = [], [], []
    t = 0.0
    sr = 16000
    need = int(WIN * sr)
    while t + WIN <= len(x) / sr:
        i = int(round(t * sr))
        s = x[i:i + need]
        if len(s) < need:
            break
        ts.append(off + t)
        rms.append(float(np.sqrt((s ** 2).mean())))
        B.append(s)
        t += HOP
    if not B:
        return np.zeros(0), np.zeros(0), np.zeros((0, need))
    return np.asarray(ts), np.asarray(rms), np.stack(B)

def main():
    job = json.load(open(sys.argv[1], encoding="utf-8"))
    ff = job["ffmpeg"]
    model_dir = job["modelDir"]
    os.makedirs(model_dir, exist_ok=True)
    import torch
    from speechbrain.inference.speaker import EncoderClassifier
    torch.set_num_threads(max(1, min(4, os.cpu_count() or 2)))
    enc = EncoderClassifier.from_hparams(
        "speechbrain/spkrec-ecapa-voxceleb", savedir=model_dir, run_opts={"device": "cpu"})
    all_t, all_rms, all_E = [], [], []
    for ch in job["chunks"]:
        x = ffmpeg_mono16(ch["vocals"], ff)
        ts, rms, B = windows(x, float(ch.get("offset") or 0))
        if len(B) == 0:
            continue
        E = []
        with torch.no_grad():
            for i in range(0, len(B), 64):
                batch = torch.from_numpy(B[i:i+64].copy())
                e = enc.encode_batch(batch).squeeze(1).numpy()
                E.append(e)
        E = np.concatenate(E)
        E /= (np.linalg.norm(E, axis=1, keepdims=True) + 1e-9)
        all_t.append(ts); all_rms.append(rms); all_E.append(E)
    if not all_E:
        raise SystemExit("no embeddings")
    t = np.concatenate(all_t); rms = np.concatenate(all_rms); E = np.concatenate(all_E)
    centroid = None
    vp = job.get("voiceprint")
    if vp and os.path.isfile(vp):
        try:
            d = np.load(vp)
            centroid = np.asarray(d["centroid"], dtype=np.float32)
            centroid = centroid / (np.linalg.norm(centroid) + 1e-9)
        except Exception:
            centroid = None
    # Seed enrollment when no voiceprint: energy peaks (intro/outro bias) as speech proxy
    if centroid is None:
        dur = float(t[-1] + WIN) if len(t) else 0
        energy = rms.copy()
        # boost first/last 5 minutes (DJ talk common there)
        for i, ti in enumerate(t):
            if ti < 300 or ti > max(0, dur - 300):
                energy[i] *= 1.5
        order = np.argsort(-energy)
        seed_idx = [i for i in order if rms[i] > RMS_GATE][:max(ENROLL_MIN * 3, 24)]
        if len(seed_idx) < ENROLL_MIN:
            raise SystemExit("enrollment failed: not enough speech-like windows")
        C = E[seed_idx].mean(0)
        C /= (np.linalg.norm(C) + 1e-9)
        # refine once with high cosine matches
        st = E @ C
        conf = (st > REFINE) & (rms > RMS_GATE)
        if conf.sum() >= ENROLL_MIN:
            C = E[conf].mean(0)
            C /= (np.linalg.norm(C) + 1e-9)
        centroid = C
        enrolled = "energy-vad"
    else:
        enrolled = "existing"
        st0 = E @ centroid
        conf = (st0 > REFINE) & (rms > RMS_GATE)
        if conf.sum() >= ENROLL_MIN:
            C = E[conf].mean(0)
            C /= (np.linalg.norm(C) + 1e-9)
            # blend with prior for stability
            centroid = 0.7 * centroid + 0.3 * C
            centroid /= (np.linalg.norm(centroid) + 1e-9)
            enrolled = "refined"
    st = E @ centroid
    out_vp = job.get("voiceprintOut") or vp
    if out_vp:
        os.makedirs(os.path.dirname(out_vp) or ".", exist_ok=True)
        np.savez(out_vp, centroid=centroid.astype(np.float32), n=float((st > REFINE).sum()),
                 enrolled=enrolled)
    # write scores for helper
    np.savez(job["scoresOut"], t=t, st=st.astype(np.float32), rms=rms.astype(np.float32),
             enrolled=enrolled)
    print(json.dumps({"ok": True, "windows": int(len(t)), "enrolled": enrolled,
                      "talkish": int((st > float(job.get("cutoff") or 0.33)).sum())}))
if __name__ == "__main__":
    main()
'''


def _run_talkonly_embeddings(job_id, chunks_meta, streamer, progress):
    """chunks_meta: [{vocals, offset, no_vocals, orig}]. Returns (scores dict, note)."""
    if not ensure_speechbrain(progress):
        raise _TalkOnlyError(
            TALKONLY_STATE.get("installError")
            or TALKONLY_STATE.get("lastError")
            or "speechbrain not available"
        )
    py = talkonly_python()
    ff = which_ffmpeg()
    if not ff:
        raise _TalkOnlyError("ffmpeg not found")
    work = Path(chunks_meta[0]["vocals"]).parent.parent if chunks_meta else Path(".")
    # put job files under stems parent
    base = Path(chunks_meta[0].get("work") or work)
    job_path = base / "talkonly-job.json"
    scores_path = base / "talkonly-scores.npz"
    vp_path = voiceprints_dir() / f"{(streamer or 'unknown').lower()}.npz"
    model_dir = ecapa_model_dir()
    TALKONLY_STATE["modelDir"] = str(model_dir)
    job = {
        "ffmpeg": ff,
        "modelDir": str(model_dir),
        "cutoff": TALKONLY_CUTOFF,
        "voiceprint": str(vp_path) if vp_path.is_file() else None,
        "voiceprintOut": str(vp_path),
        "scoresOut": str(scores_path),
        "chunks": [{"vocals": c["vocals"], "offset": c["offset"]} for c in chunks_meta],
    }
    job_path.write_text(json.dumps(job), encoding="utf-8")
    script = base / "talkonly_worker.py"
    script.write_text(_TALKONLY_WORKER, encoding="utf-8")
    progress("Talk only: ECAPA voiceprint / scoring…", None)
    rc, tail = _job_run_proc(
        job_id, [py, str(script), str(job_path)], timeout=3 * 3600,
    )
    if rc != 0 or not scores_path.is_file():
        raise _TalkOnlyError(f"ECAPA scoring failed: {(tail or '')[-300:]}")
    try:
        import numpy as _np
        d = _np.load(str(scores_path), allow_pickle=True)
        return {
            "t": [float(x) for x in d["t"]],
            "st": [float(x) for x in d["st"]],
            "rms": [float(x) for x in d["rms"]],
            "enrolled": str(d["enrolled"]) if "enrolled" in d.files else "",
        }, None
    except Exception as e:
        raise _TalkOnlyError(f"scores load failed: {e}")


def chunked_demucs_talkonly(job_id, src, work, duration, progress, streamer=None,
                            pct_lo=20.0, pct_hi=90.0):
    """Demucs two-stems per chunk, then mask only DJ talk; return ordered talk-only FLACs.
    On talk-only failure after demucs, returns no_vocals stems (Better) and sets qualityNote."""
    srcs = list(src) if isinstance(src, (list, tuple)) else [src]
    ff = which_ffmpeg()
    if not ff:
        raise RuntimeError("ffmpeg not found")
    if not demucs_available():
        raise _TalkOnlyError("demucs not installed")
    chunks_dir = Path(work) / "chunks"
    stems_dir = Path(work) / "stems"
    sep_dir = Path(work) / "sep"
    out_dir = Path(work) / "talkonly"
    for d in (chunks_dir, stems_dir, sep_dir, out_dir):
        d.mkdir(parents=True, exist_ok=True)
    est = max(1, int((duration or 0) // DEMUCS_CHUNK_SECS) + (1 if (duration or 0) % DEMUCS_CHUNK_SECS else 0))
    progress(f"Splitting into {DEMUCS_CHUNK_SECS // 60 or 1}-min chunks (~{est})…", pct_lo - 2)
    # v6.81: segment-muxer FLAC leaves the first chunks with total_samples=0 (Demucs then
    # needs ffprobe). Re-encode those so every chunk header carries its real length.
    chunks = segment_sources_to_flac(
        ff, srcs, chunks_dir, DEMUCS_CHUNK_SECS,
        lambda cmd, timeout=3 * 3600: _job_run_proc(job_id, cmd, timeout=timeout))
    n = len(chunks)
    base_cmd = demucs_cmd_base()
    span = max(1.0, (pct_hi - pct_lo) * 0.85)  # leave room for talkonly scoring/render
    demucs_hi = pct_lo + span
    meta = []
    nv_flacs = []
    for i, chunk in enumerate(chunks):
        _check_cancel(job_id)
        _wait_disk_ok(job_id, progress)
        label = f"Demucs chunk {i + 1}/{n}"
        progress(f"{label}…", round(pct_lo + span * i / n, 1))
        out_sep = sep_dir / chunk.stem
        state = {"pct": 0.0}

        def on_line(line, i=i, label=label, state=state):
            _msg, p = _parse_demucs_progress_line(line)
            if p is not None and p >= state["pct"]:
                state["pct"] = p
                progress(f"{label} · {p:.0f}%", round(pct_lo + span * (i + p / 100.0) / n, 1))

        last_err = ""
        stem_nv = stem_v = None
        for dev in _demucs_devices():
            shutil.rmtree(out_sep, ignore_errors=True)
            env = dict(os.environ)
            env["PYTORCH_ENABLE_MPS_FALLBACK"] = "1"
            cmd = base_cmd + [
                "-n", "htdemucs", "--two-stems=vocals", "--segment", DEMUCS_SEGMENT,
                "-j", "1", "-d", dev, "--clip-mode", "clamp",
                "--filename", "{stem}.{ext}", "-o", str(out_sep), str(chunk),
            ]
            state["pct"] = 0.0
            rc, tail = _job_run_proc(job_id, cmd, line_cb=on_line, env=env)
            cand_nv = out_sep / "htdemucs" / "no_vocals.wav"
            cand_v = out_sep / "htdemucs" / "vocals.wav"
            if rc == 0 and cand_nv.is_file() and cand_v.is_file():
                stem_nv, stem_v = cand_nv, cand_v
                break
            last_err = tail[-500:]
            if dev == "cuda":
                _DEMUCS_DEVICE_STATE["cuda_failed"] = True
                progress(f"{label}: CUDA failed, retrying on CPU…", None)
            if dev == "mps":
                _DEMUCS_DEVICE_STATE["mps_failed"] = True
                progress(f"{label}: MPS failed, retrying on CPU…", None)
        tries = 0
        while stem_nv is None and tries < DEMUCS_CHUNK_RETRIES and not _pipeline_error_is_permanent(last_err):
            tries += 1
            progress(f"{label} failed — trying that chunk again…", None)
            _CHUNK_RETRY_STATS["retries"] += 1
            t_end = time.time() + DEMUCS_CHUNK_RETRY_PAUSE_SECS
            while time.time() < t_end:
                _check_cancel(job_id)
                time.sleep(0.5)
            shutil.rmtree(out_sep, ignore_errors=True)
            env = dict(os.environ)
            env["PYTORCH_ENABLE_MPS_FALLBACK"] = "1"
            cmd = base_cmd + [
                "-n", "htdemucs", "--two-stems=vocals", "--segment", DEMUCS_SEGMENT,
                "-j", "1", "-d", "cpu", "--clip-mode", "clamp",
                "--filename", "{stem}.{ext}", "-o", str(out_sep), str(chunk),
            ]
            state["pct"] = 0.0
            rc, tail = _job_run_proc(job_id, cmd, line_cb=on_line, env=env)
            cand_nv = out_sep / "htdemucs" / "no_vocals.wav"
            cand_v = out_sep / "htdemucs" / "vocals.wav"
            if rc == 0 and cand_nv.is_file() and cand_v.is_file():
                stem_nv, stem_v = cand_nv, cand_v
                _CHUNK_RETRY_STATS["saved"] += 1
            else:
                last_err = tail[-500:]
        if stem_nv is None or stem_v is None:
            raise RuntimeError(friendly_demucs_error(last_err, f"demucs (chunk {i + 1}/{n})"))
        # Keep both stems as FLAC; keep original chunk for remix
        nv_flac = stems_dir / f"{chunk.stem}-nv.flac"
        v_flac = stems_dir / f"{chunk.stem}-v.flac"
        for src_wav, dest in ((stem_nv, nv_flac), (stem_v, v_flac)):
            rc, tail = _job_run_proc(
                job_id, [ff, "-nostdin", "-v", "error", "-y", "-i", str(src_wav),
                         "-c:a", "flac", str(dest)], timeout=1800,
            )
            if rc != 0 or not dest.is_file():
                raise RuntimeError(f"ffmpeg stem convert failed: {tail[-300:]}")
        shutil.rmtree(out_sep, ignore_errors=True)
        # offset: chunk index * DEMUCS_CHUNK_SECS (within concatenated timeline)
        # Approximate from sorted order; multi-source uses sXXXcYYYY naming
        offset = float(i * DEMUCS_CHUNK_SECS)
        meta.append({
            "orig": str(chunk),
            "no_vocals": str(nv_flac),
            "vocals": str(v_flac),
            "offset": offset,
            "work": str(work),
            "index": i,
        })
        nv_flacs.append(nv_flac)
    # Talk-only mask + render; on failure keep Better (no_vocals) stems
    try:
        scores, _ = _run_talkonly_embeddings(job_id, meta, streamer, progress)
        segs = talkonly_mask_segments(scores["t"], scores["st"], scores["rms"])
        progress(f"Talk only: rendering ({len(segs)} talk regions)…", demucs_hi)
        outs = []
        nmeta = len(meta)
        for j, ch in enumerate(meta):
            _check_cancel(job_id)
            sr_o, orig = _read_wav_f32_stereo(ch["orig"])
            sr_n, nv = _read_wav_f32_stereo(ch["no_vocals"])
            sr = sr_o or sr_n
            # segments relative to this chunk
            off = float(ch["offset"])
            dur_c = len(orig) / float(sr) if sr else 0
            local = []
            for a, b in segs:
                if b <= off or a >= off + dur_c:
                    continue
                local.append((max(0.0, a - off), min(dur_c, b - off)))
            mixed = talkonly_render_mix(orig, nv, sr, local)
            out_wav = out_dir / f"c{j:04d}.wav"
            _write_wav_f32_stereo(out_wav, sr, mixed)
            out_flac = out_dir / f"c{j:04d}.flac"
            rc, tail = _job_run_proc(
                job_id, [ff, "-nostdin", "-v", "error", "-y", "-i", str(out_wav),
                         "-c:a", "flac", str(out_flac)], timeout=1800,
            )
            if rc != 0 or not out_flac.is_file():
                raise _TalkOnlyError(f"talkonly encode failed: {tail[-200:]}")
            try:
                out_wav.unlink()
            except OSError:
                pass
            try:
                Path(ch["orig"]).unlink()
            except OSError:
                pass
            outs.append(out_flac)
            progress(f"Talk only render {j + 1}/{nmeta}",
                     round(demucs_hi + (pct_hi - demucs_hi) * (j + 1) / nmeta, 1))
        enrolled = scores.get("enrolled") or ""
        note = f"Talk only (cutoff {TALKONLY_CUTOFF}; voiceprint {enrolled or 'ok'})"
        _set_music_job(job_id, quality="talkonly", qualityNote=note)
        log(f"talkonly job={job_id} streamer={streamer} segs={len(segs)} enrolled={enrolled}")
        return outs
    except _TalkOnlyError as e:
        log(f"talkonly job={job_id}: falling back to Better — {e}")
        _set_music_job(job_id, quality="better",
                       qualityNote=f"Talk only failed ({e}) — used All voices (Better)")
        progress("Talk only unavailable — using All voices (Better)…", None)
        TALKONLY_STATE["lastError"] = str(e)
        return nv_flacs
    except Exception as e:
        log(f"talkonly job={job_id}: unexpected error, Better fallback — {e}")
        _set_music_job(job_id, quality="better",
                       qualityNote=f"Talk only failed ({e}) — used All voices (Better)")
        progress("Talk only error — using All voices (Better)…", None)
        TALKONLY_STATE["lastError"] = str(e)
        return nv_flacs


# ─── v6.45/v6.69: VOICE-REMOVAL QUALITY ─────
# One setting (Convert tab, saved in .drive-pipeline.json) drives History/Auto Music only,
# Convert upload, Drive → remove voice, Drive link, and the after-stream pipeline.
#   better   — demucs two-stems no_vocals (all voices wiped; "All voices") — v6.72 default via auto
#   talkonly — demucs two-stems + ECAPA: remove DJ talk, keep song vocals (opt-in since v6.72)
#   fast     — ffmpeg center-cancel (no demucs; stereo only)
#   auto     — All voices (Better) when demucs installed, else Fast
# Optional per-streamer override: userVoiceQuality in .drive-pipeline.json.
# Jobs share the one-at-a-time voice-removal slot.
# v6.72: better / All voices (default via auto) / talkonly (opt-in) / fast
VOICE_QUALITIES = ("auto", "talkonly", "better", "fast")
FAST_VOICE_AF = "pan=stereo|c0=0.5*c0+-0.5*c1|c1=0.5*c0+-0.5*c1,afftdn=nf=-25"


class _MonoAudioError(RuntimeError):
    pass


def _norm_voice_quality(q):
    q = str(q or "").strip().lower()
    if q in ("talkonly", "talk-only", "talk_only", "talk", "hybrid", "talk only"):
        return "talkonly"
    if q in ("better", "demucs", "high", "best", "all", "allvoices", "all-voices"):
        return "better"
    if q in ("fast", "ffmpeg", "quick"):
        return "fast"
    if q == "auto":
        return "auto"
    return None


def _migrate_voice_quality_v672():
    """v6.72: reset Talk only (v6.69 default) back to Auto = All voices, once. Caller holds/needs
    PIPELINE_LOCK-safe context. Returns True when something changed."""
    with PIPELINE_LOCK:
        if PIPELINE.get("voiceQualityV672") is True:
            return False
        changed = False
        if _norm_voice_quality(PIPELINE.get("voiceQuality")) == "talkonly":
            PIPELINE["voiceQuality"] = "auto"
            changed = True
        uvq = PIPELINE.get("userVoiceQuality") or {}
        for u in [k for k, v in uvq.items() if _norm_voice_quality(v) == "talkonly"]:
            del uvq[u]
            changed = True
        PIPELINE["userVoiceQuality"] = uvq
        PIPELINE["voiceQualityV672"] = True
    if changed:
        log("voice quality: v6.72 reset Talk only → Auto (All voices) for every streamer")
    return changed


def voice_quality_pref():
    with PIPELINE_LOCK:
        return _norm_voice_quality(PIPELINE.get("voiceQuality")) or "auto"


def resolve_voice_quality(requested=None, username=None):
    """→ (effective 'talkonly' | 'better' | 'fast' | None, note).
    v6.72: Auto = All voices (Better) when demucs is installed, else Fast. Talk only only when
    explicitly chosen (page or per-streamer override). Per-streamer override: userVoiceQuality in .drive-pipeline.json."""
    q = _norm_voice_quality(requested)
    if q is None and username:
        q = user_voice_quality(username)
    if q is None:
        q = voice_quality_pref()
    has_d = demucs_available()
    has_ff = bool(which_ffmpeg())
    if q == "auto":
        # v6.72: back to All voices (full Demucs wipe) for every streamer; Fast without demucs.
        q = "better" if has_d else "fast"
    if q == "talkonly":
        if has_d:
            return "talkonly", None
        if has_ff:
            return "fast", "Talk only needs demucs (not installed) — using Fast (ffmpeg)"
        return None, "demucs not installed and ffmpeg not found — install ffmpeg (Fast) or pip install demucs (Talk only / Better)"
    if q == "better":
        if has_d:
            return "better", None
        if has_ff:
            return "fast", "All voices (Better) needs demucs (not installed) — using Fast (ffmpeg)"
        return None, "demucs not installed and ffmpeg not found — install ffmpeg (Fast) or pip install demucs (Better)"
    if not has_ff:
        return None, "ffmpeg not found — install ffmpeg (needed for Fast voice removal)"
    return "fast", None


def voice_quality_snapshot():
    eff, note = resolve_voice_quality(None)
    snap = {"pref": voice_quality_pref(), "effective": eff, "note": note,
            "demucs": demucs_available(), "ffmpeg": bool(which_ffmpeg()),
            "talkonly": talkonly_snapshot()}  # v6.69
    return snap


def voice_wait_msg(quality):
    if quality == "fast":
        return "Waiting for voice removal (1 at a time)…"
    if quality == "talkonly":
        return "Waiting for Talk only (1 at a time)…"
    return "Waiting for demucs (1 at a time)…"


def is_voice_removed_name(name):
    """-music / -vocals exports, plus Twitchy Too -novoice outputs (never re-process those)."""
    if is_music_export_name(name):
        return True
    stem = Path(name or "").stem
    return bool(_re_drive.search(r"-novoice(?:-\d+)?$", stem))


def _audio_channels(path):
    fp = _which_ffprobe()
    if not fp:  # v6.80: ffmpeg-only computers
        try:
            return int(_parse_ffmpeg_info(_ffmpeg_info_text(path, timeout=120)[1])["channels"] or 0)
        except Exception:
            return 0
    try:
        r = subprocess.run(
            [fp, "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=channels",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,  # v6.51
        )
        return int((r.stdout or "").strip().splitlines()[0])
    except Exception:
        return 0


def fast_voice_reduce_parts(job_id, src, work, duration, progress, pct_lo=20.0, pct_hi=90.0):
    """Twitchy Too Fast path: ffmpeg center-cancel (+ light denoise) per source → ordered FLAC
    list (same shape as chunked_demucs_no_vocals, so encode/split/Drive steps are unchanged)."""
    srcs = list(src) if isinstance(src, (list, tuple)) else [src]
    ff = which_ffmpeg()
    if not ff:
        raise RuntimeError("ffmpeg not found")
    out_dir = Path(work) / "fast"
    out_dir.mkdir(parents=True, exist_ok=True)
    for one in srcs:
        if _audio_channels(one) == 1:
            raise _MonoAudioError(
                f"{Path(one).name}: mono audio — Fast (center-cancel) needs stereo; use Better (demucs)")
    durs = []
    for one in srcs:
        try:
            durs.append(float(probe_media(one)["duration"] or 0))
        except Exception:
            durs.append(0.0)
    total = sum(durs) or float(duration or 0) or 1.0
    span = pct_hi - pct_lo
    outs = []
    done_secs = 0.0
    for i, one in enumerate(srcs):
        _check_cancel(job_id)
        _wait_disk_ok(job_id, progress)
        n = len(srcs)
        label = "Fast voice removal" + (f" {i + 1}/{n}" if n > 1 else "")
        progress(f"{label} (ffmpeg center-cancel)…", round(pct_lo + span * done_secs / total, 1))
        flac = out_dir / f"s{i:03d}.flac"
        base_done = done_secs

        def on_line(line, base_done=base_done, label=label):
            if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                try:
                    v = float(line.split("=", 1)[1]) / 1_000_000.0
                except ValueError:
                    return
                frac = max(0.0, min(1.0, (base_done + v) / total))
                progress(f"{label} · {frac * 100:.0f}%", round(pct_lo + span * frac, 1))

        rc, tail = _job_run_proc(
            job_id,
            [ff, "-nostdin", "-v", "error", "-y", "-i", str(one), "-vn", "-map", "0:a:0",
             "-af", FAST_VOICE_AF, "-ac", "2", "-ar", "48000", "-c:a", "flac",  # v6.73: no 44.1k downsample
             "-progress", "pipe:1", "-nostats", str(flac)],
            line_cb=on_line, timeout=3 * 3600,
        )
        if rc != 0 or not flac.is_file() or flac.stat().st_size == 0:
            raise RuntimeError(f"ffmpeg vocal reduce failed: {tail[-400:]}")
        done_secs += durs[i]
        outs.append(flac)
    return outs


def voice_removed_parts(job_id, src, work, duration, progress, quality, pct_lo=20.0, pct_hi=90.0,
                        streamer=None):
    """Dispatch to Fast / Talk only / Better. Mono + Fast → demucs if installed.
    Talk only keeps song vocals; on failure falls back to Better (full wipe)."""
    if quality == "fast":
        try:
            return fast_voice_reduce_parts(job_id, src, work, duration, progress, pct_lo, pct_hi)
        except _MonoAudioError as e:
            if not demucs_available():
                raise RuntimeError(str(e))
            log(f"voice job={job_id}: {e} — switching to Better (demucs)")
            _set_music_job(job_id, quality="better", qualityNote="mono source — used Better (demucs)")
            progress("Mono audio — using Better (demucs) instead of Fast…", None)
            quality = "better"
    if quality == "talkonly":
        # streamer from arg, job, or source filename
        user = streamer or _job_get(job_id, "username") or _job_get(job_id, "streamer")
        if not user:
            srcs = list(src) if isinstance(src, (list, tuple)) else [src]
            if srcs:
                user = _streamer_from_name(Path(srcs[0]).name)
        try:
            return chunked_demucs_talkonly(
                job_id, src, work, duration, progress, streamer=user,
                pct_lo=pct_lo, pct_hi=pct_hi)
        except _TalkOnlyError as e:
            log(f"voice job={job_id}: talkonly unavailable — {e}; using Better")
            _set_music_job(job_id, quality="better",
                           qualityNote=f"Talk only unavailable ({e}) — used All voices (Better)")
            progress("Talk only unavailable — using All voices (Better)…", None)
            quality = "better"
    return chunked_demucs_no_vocals(job_id, src, work, duration, progress, pct_lo, pct_hi)


def atomic_publish(tmp_file, dest):
    """Write dest atomically (temp in dest folder, then rename) so Drive syncs one clean file.
    v6.68: a Mac "Resource deadlock avoided" from Google Drive is fixed + retried (drive_write_retry)."""
    return drive_write_retry(lambda: _atomic_publish_once(tmp_file, dest), dest)


def _atomic_publish_once(tmp_file, dest):
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.parent / f".{dest.name}.partial-{uuid.uuid4().hex[:6]}"
    try:
        same_dev = os.stat(tmp_file).st_dev == os.stat(dest.parent).st_dev
    except OSError:
        same_dev = False
    try:
        if same_dev:
            os.replace(tmp_file, part)
        else:
            with open(tmp_file, "rb") as src, open(part, "wb") as out:
                shutil.copyfileobj(src, out, length=4 * 1024 * 1024)
                out.flush()
                os.fsync(out.fileno())
        os.replace(part, dest)
    finally:
        try:
            if part.exists():
                part.unlink()
        except OSError:
            pass
    return dest


def _stage_copy(job_id, src, dest, progress, pct_lo=0.0, pct_hi=15.0):
    """Copy a Drive for Desktop file to local temp (reading triggers download of online-only files)."""
    try:
        total = os.stat(src).st_size
    except OSError as e:
        raise RuntimeError(f"cannot read source: {e}")
    progress("Reading from Drive (online-only files download first)…", pct_lo)
    done = 0
    last_emit = 0.0
    with open(src, "rb") as fin, open(dest, "wb") as fout:
        while True:
            _check_cancel(job_id)
            buf = fin.read(4 * 1024 * 1024)
            if not buf:
                break
            fout.write(buf)
            done += len(buf)
            now = time.time()
            if now - last_emit > 0.5:
                last_emit = now
                frac = (done / total) if total else 0
                progress(
                    f"Copying from Drive · {frac * 100:.0f}% ({done // 1048576} / {total // 1048576} MB)",
                    round(pct_lo + (pct_hi - pct_lo) * min(1.0, frac), 1),
                )
    if total and done != total:
        raise RuntimeError(
            f"Drive sync hiccup: read {done} of {total} bytes — try again (Drive for Desktop may still be downloading)"
        )
    return done


def _drive_download(job_id, file_id, progress, redo, pct_lo=0.0, pct_hi=15.0):
    """Stream a public Drive file to REC_DIR/.drive-tmp. Returns (path, filename)."""
    DRIVE_TMP_DIR.mkdir(parents=True, exist_ok=True)
    progress("Contacting Google Drive…", pct_lo)
    resp = drive_open_download(file_id)
    try:
        fname = _safe_download_name(
            _content_disposition_filename(resp.headers.get("Content-Disposition")), file_id
        )
        _set_music_job(job_id, displayName=fname)
        out_final = REC_DIR / music_output_name(fname, ".ogg")
        _set_music_job(job_id, outputPath=str(out_final), outputName=None)
        if out_final.exists() and not redo:
            raise FileExistsError(str(out_final))
        try:
            total = int(resp.headers.get("Content-Length") or 0)
        except ValueError:
            total = 0
        part = DRIVE_TMP_DIR / f"{job_id}-{file_id}.part"
        _register_work_path(part)
        try:
            _stream_to_part(job_id, resp, part, total, progress, pct_lo, pct_hi)
        except BaseException:
            try:
                part.unlink()
            except OSError:
                pass
            _unregister_work_path(part)
            raise
    finally:
        try:
            resp.close()
        except Exception:
            pass
    final = DRIVE_TMP_DIR / f"{job_id}-{fname}"
    os.replace(part, final)
    _unregister_work_path(part)
    _register_work_path(final)
    return final, fname


def _stream_to_part(job_id, resp, part, total, progress, pct_lo, pct_hi):
    done = 0
    last_emit = 0.0
    with open(part, "wb") as fh:
        while True:
            _check_cancel(job_id)
            buf = resp.read(1024 * 1024)
            if not buf:
                break
            fh.write(buf)
            done += len(buf)
            now = time.time()
            if now - last_emit > 0.5:
                last_emit = now
                if disk_block_error():
                    raise RuntimeError("disk almost full — download stopped")
                if total:
                    frac = done / total
                    progress(
                        f"Downloading · {frac * 100:.0f}% ({done // 1048576} / {total // 1048576} MB)",
                        round(pct_lo + (pct_hi - pct_lo) * min(1.0, frac), 1),
                    )
                else:
                    progress(f"Downloading · {done // 1048576} MB", None)
    if total and done != total:
        raise RuntimeError(f"download incomplete ({done} of {total} bytes) — try again")
    if done == 0:
        raise RuntimeError("Google Drive returned an empty file")


def _unique_rec_path(fname):
    """REC_DIR/<fname> (spaces kept), adding -2, -3… before the extension on collision."""
    base = _safe_download_name(fname, "file")
    dest = REC_DIR / base
    if not dest.exists():
        return dest
    stem, suf = os.path.splitext(base)
    for n in range(2, 1000):
        dest = REC_DIR / f"{stem}-{n}{suf}"
        if not dest.exists():
            return dest
    return REC_DIR / f"{stem}-{int(time.time())}{suf}"


def _record_drive_history(entry):
    with DRIVE_HISTORY_LOCK:
        items = _read_drive_history_locked()
        items = [e for e in items if e.get("outputPath") != entry.get("outputPath")]
        items.insert(0, entry)
        items = items[:DRIVE_HISTORY_MAX]
        try:
            REC_DIR.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(DRIVE_HISTORY_FILE, json.dumps(items, indent=1).encode("utf-8"))
        except Exception as e:
            log(f"drive history write failed: {e}")


def _read_drive_history_locked():
    try:
        data = json.loads(DRIVE_HISTORY_FILE.read_text(encoding="utf-8"))
        return [e for e in data if isinstance(e, dict)] if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def drive_history_payload():
    with DRIVE_HISTORY_LOCK:
        items = _read_drive_history_locked()
    out = []
    rec_real = os.path.realpath(str(REC_DIR))
    for e in items:
        p = e.get("outputPath") or ""
        try:
            st = os.stat(p)
        except OSError:
            continue
        in_rec = os.path.dirname(os.path.realpath(p)) == rec_real
        out.append(dict(e, size=int(st.st_size), mtime=int(st.st_mtime), inRecordings=in_rec,
                        outputName=os.path.basename(p)))
    return {"ok": True, "items": out}


def drive_music_worker(job_id):
    work = None
    slot_held = False
    dl_path = None
    source = _job_get(job_id, "source")
    redo = bool(_job_get(job_id, "redo"))
    keep_source = bool(_job_get(job_id, "keepSource"))

    def progress(msg, pct=None):
        if pct is not None:
            _set_music_job(job_id, progress=msg, progressPct=pct)
        else:
            _set_music_job(job_id, progress=msg)

    try:
        _check_cancel(job_id)
        REC_DIR.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix="music-only-", dir=str(REC_DIR)))
        _register_work_path(work)
        _set_music_job(job_id, status="running", phase="fetch")
        if source == "link":
            try:
                dl_path, fname = _drive_download(job_id, _job_get(job_id, "fileId"), progress, redo)
            except FileExistsError as fe:
                out = Path(str(fe))
                _set_music_job(
                    job_id, status="done", progress="Already done (check Redo to re-run)",
                    progressPct=100, outputPath=str(out), outputName=out.name, already=True,
                    finishedAt=time.time(),
                )
                return
            staged = dl_path
        else:
            src = Path(_job_get(job_id, "srcPath"))
            staged = work / "source.media"  # no extension: ffmpeg probes the content
            _stage_copy(job_id, src, staged, progress)
        _check_cancel(job_id)
        progress("Probing audio…", 16)
        info = probe_media(staged)
        lead = detect_leading_silence(staged)
        note = f"{info['container']} / {info['audioCodec']}, {info['duration'] / 60:.1f} min"
        if lead >= 1.0:
            note += f" · leading silence {lead:.0f}s (info only)"
        _set_music_job(job_id, info=note, leadingSilence=round(lead, 1), duration=info["duration"])
        log(f"drive-music job={job_id}: {note}")
        # One demucs at a time (shared with History / Auto Music). v6.45: Fast waits too.
        quality = _job_get(job_id, "quality") or "better"
        _set_music_job(job_id, status="queued", phase="wait",
                       progress=voice_wait_msg(quality))
        while True:
            _check_cancel(job_id)
            if DEMUCS_SLOTS.acquire(timeout=0.5):
                slot_held = True
                break
        _check_cancel(job_id)
        _set_music_job(job_id, status="running", phase="demucs" if quality != "fast" else "fast")
        parts = voice_removed_parts(job_id, staged, work, info["duration"], progress, quality)
        _check_cancel(job_id)
        _set_music_job(job_id, phase="encode")
        tmp_out = encode_joined_ogg(job_id, parts, work / "out.ogg", info["duration"], progress)
        _check_cancel(job_id)
        dest = Path(_job_get(job_id, "outputPath"))
        if dest.exists() and not redo:
            # Something else wrote the same -music name meanwhile — never clobber it.
            stem = dest.stem
            for n in range(2, 1000):
                cand = dest.with_name(f"{stem}-{n}{dest.suffix}")
                if not cand.exists():
                    dest = cand
                    break
        progress("Saving…", 99)
        atomic_publish(tmp_out, dest)
        kept = None
        if source == "link" and dl_path is not None:
            if keep_source:
                keep_dest = _unique_rec_path(dl_path.name.split("-", 1)[1])
                os.replace(dl_path, keep_dest)
                kept = keep_dest.name
            else:
                try:
                    dl_path.unlink()
                except OSError:
                    pass
        _record_drive_history({
            "outputPath": str(dest),
            "source": source,
            "srcName": _job_get(job_id, "displayName"),
            "srcPath": _job_get(job_id, "srcPath"),
            "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "info": _job_get(job_id, "info"),
            "keptSource": kept,
        })
        in_rec = os.path.dirname(os.path.realpath(str(dest))) == os.path.realpath(str(REC_DIR))
        _set_music_job(
            job_id, status="done", phase="done", progress="Done", progressPct=100,
            outputPath=str(dest), outputName=dest.name,
            outputUrl=("/api/download/" + urllib.parse.quote(dest.name)) if in_rec else None,
            keptSourceName=kept, error=None, finishedAt=time.time(),
        )
        log(f"drive-music done job={job_id} out={dest}")
    except _JobCancelled:
        _finalize_cancelled_music_job(job_id)
        log(f"drive-music cancelled job={job_id}")
    except Exception as e:
        msg = str(e) or type(e).__name__
        log(f"drive-music error job={job_id}: {msg}")
        _set_music_job(job_id, status="error", progress="Error", error=msg, finishedAt=time.time())
    finally:
        if slot_held:
            try:
                DEMUCS_SLOTS.release()
            except Exception:
                pass
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)
            _unregister_work_path(work)
        if dl_path is not None:
            _unregister_work_path(dl_path)
            st = _job_get(job_id, "status")
            # Downloaded source: delete unless Keep is on (then move it next to recordings).
            try:
                if dl_path.exists():
                    if keep_source and st != "cancelled":
                        os.replace(dl_path, _unique_rec_path(dl_path.name.split("-", 1)[1]))
                    else:
                        dl_path.unlink()
            except OSError:
                pass


def _new_drive_job(name, display, source, **extra):
    job_id = uuid.uuid4().hex[:12]
    job = {
        "jobId": job_id, "status": "queued", "progress": "Queued…", "progressPct": 0,
        "error": None, "name": name, "displayName": display, "source": source,
        "outputName": None, "outputUrl": None, "vocalsName": None, "vocalsUrl": None,
        "startedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    job.update(extra)
    with MUSIC_JOBS_LOCK:
        MUSIC_JOBS[job_id] = job
    threading.Thread(target=drive_music_worker, args=(job_id,), daemon=True,
                     name=f"drive-music-{job_id}").start()
    return job_id


def _drive_preflight(quality=None):
    if not which_ffmpeg():
        return {"ok": False, "error": "ffmpeg not found — install ffmpeg"}, 400
    if not resolve_voice_quality(quality)[0]:  # v6.45: Fast works without demucs
        return {"ok": False, "error": resolve_voice_quality(quality)[1],
                "demucs": demucs_available()}, 400
    if disk_block_error():
        free, _t = disk_usage_for_rec_dir()
        return {"ok": False, "diskBlock": True,
                "error": f"disk almost full ({(free or 0) / 1048576:.0f} MB free) — free space before Music only / Demucs"}, 507
    return None


def _inflight_job_for(name):
    with MUSIC_JOBS_LOCK:
        for jid, job in MUSIC_JOBS.items():
            if job.get("name") == name and (job.get("status") or "") in ("queued", "running"):
                return jid
    return None


def start_drive_music(body):
    """POST /api/drive/music {paths:[...], redo, outMode} — Drive for Desktop files."""
    body = body if isinstance(body, dict) else {}
    paths = body.get("paths")
    if isinstance(body.get("path"), str):
        paths = [body.get("path")]
    if not isinstance(paths, list) or not paths:
        return {"ok": False, "error": "no files selected"}, 400
    if len(paths) > 100:
        return {"ok": False, "error": "too many files (max 100 per request)"}, 400
    pre = _drive_preflight(body.get("quality"))
    if pre:
        return pre
    eff_q, q_note = resolve_voice_quality(body.get("quality"))  # v6.45
    redo = bool(body.get("redo"))
    mode = _norm_out_mode(body.get("outMode"))
    roots = detect_drive_roots()
    if not roots:
        return {"ok": False, "found": False, "error": "Google Drive for Desktop not found",
                "installUrl": DRIVE_INSTALL_URL}, 404
    started, skipped = [], []
    for raw in paths:
        real, _root, err = validate_drive_path(raw, roots)
        if err:
            skipped.append({"path": raw, "reason": err})
            continue
        name = os.path.basename(real)
        if not os.path.isfile(real):
            skipped.append({"path": real, "reason": "not a file"})
            continue
        if Path(name).suffix.lower() not in DRIVE_MEDIA_EXTS:
            skipped.append({"path": real, "reason": "not an audio/video file"})
            continue
        if is_voice_removed_name(name):
            skipped.append({"path": real, "reason": "already a -music / -vocals / -novoice export"})
            continue
        dest = _drive_output_path(real, mode)
        if mode != "recordings":
            # Output folder must also stay inside Drive (e.g. a "Music only" symlink).
            parent_real = os.path.realpath(str(dest.parent)) if dest.parent.exists() else os.path.realpath(os.path.dirname(real))
            if not any(_path_within(parent_real, r["path"]) for r in roots):
                skipped.append({"path": real, "reason": "output folder escapes Google Drive"})
                continue
        if dest.exists() and not redo:
            skipped.append({"path": real, "reason": "already", "outputPath": str(dest)})
            continue
        key = "drive:" + real
        jid = _inflight_job_for(key)
        if jid:
            skipped.append({"path": real, "reason": "already running", "jobId": jid})
            continue
        jid = _new_drive_job(key, name, "drive", srcPath=real, outputPath=str(dest),
                             outMode=mode, redo=redo, quality=eff_q, qualityNote=q_note)
        started.append({"path": real, "jobId": jid, "outputPath": str(dest)})
        log(f"drive-music queued job={jid} src={real} out={dest} redo={redo} quality={eff_q}")
    return {"ok": True, "started": started, "skipped": skipped, "quality": eff_q, "qualityNote": q_note}, 200


def start_drive_fetch(body):
    """POST /api/drive/fetch {url, keepSource, redo} — public Drive link."""
    body = body if isinstance(body, dict) else {}
    file_id, err = parse_drive_file_id(body.get("url"))
    if err:
        return {"ok": False, "error": err}, 400
    pre = _drive_preflight(body.get("quality"))
    if pre:
        return pre
    eff_q, q_note = resolve_voice_quality(body.get("quality"))  # v6.45
    key = "link:" + file_id
    jid = _inflight_job_for(key)
    if jid:
        return {"ok": True, "jobId": jid, "alreadyRunning": True, "fileId": file_id}, 200
    jid = _new_drive_job(key, f"Drive file {file_id[:10]}…", "link", fileId=file_id,
                         keepSource=bool(body.get("keepSource")), redo=bool(body.get("redo")),
                         outMode="recordings", quality=eff_q, qualityNote=q_note)
    log(f"drive-fetch queued job={jid} id={file_id} quality={eff_q}")
    return {"ok": True, "jobId": jid, "fileId": file_id, "quality": eff_q, "qualityNote": q_note}, 200


def cancel_drive_job(job_id):
    """Cancel a Drive/link job in any phase (download, copy, demucs chunk, encode)."""
    with MUSIC_JOBS_LOCK:
        job = MUSIC_JOBS.get(job_id)
        if not job or job.get("source") not in ("drive", "link"):
            return False
        if (job.get("status") or "") not in ("queued", "running"):
            return False
        job["cancelRequested"] = True
        job["progress"] = "Cancelling…"
        if (job.get("status") or "") == "queued" and job.get("phase") != "fetch":
            job["status"] = "cancelled"
            job["progress"] = "Cancelled"
            job["finishedAt"] = time.time()
        proc = DRIVE_JOB_PROCS.get(job_id)
    if proc is not None:
        try:
            terminate_proc(proc)
        except Exception:
            pass
    log(f"drive-music cancel requested job={job_id}")
    return True


def api_reveal(body):
    """POST /api/reveal {name | path, mode: reveal|open} — Finder reveal / open with default app."""
    body = body if isinstance(body, dict) else {}
    mode = "open" if body.get("mode") == "open" else "reveal"
    target = None
    if body.get("name"):
        target = resolve_download_path(body.get("name"))
    elif body.get("path"):
        raw = str(body.get("path"))
        real, _root, err = validate_drive_path(raw)
        if real is None and "\x00" not in raw and ".." not in Path(raw).parts:
            # Also allow files directly under ~/TwitchRecordings by absolute path.
            rp = os.path.realpath(raw)
            if os.path.dirname(rp) == os.path.realpath(str(REC_DIR)):
                real = rp
            elif _path_within(rp, os.path.realpath(str(DRIVE_PARTS_DIR))):
                real = rp  # v6.36: split parts
        target = Path(real) if real else None
    if target is None or not target.is_file():
        return {"ok": False, "error": "file not found"}, 404
    if mode == "open" and target.suffix.lower() not in DRIVE_MEDIA_EXTS:
        return {"ok": False, "error": "only audio/video files can be opened"}, 400
    if sys.platform == "darwin":
        cmd = ["open", "-R", str(target)] if mode == "reveal" else ["open", str(target)]
    elif os.name == "nt":
        cmd = ["explorer", "/select," + str(target)] if mode == "reveal" else ["explorer", str(target)]
    else:
        opener = shutil.which("xdg-open")
        if not opener:
            return {"ok": False, "error": "no file opener on this system"}, 501
        cmd = [opener, str(target.parent if mode == "reveal" else target)]
    try:
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as e:
        return {"ok": False, "error": f"could not open: {e}"}, 500
    return {"ok": True, "mode": mode, "path": str(target)}, 200


def cleanup_drive_temps(reason="startup"):
    """Remove leftover .drive-tmp downloads and stale .*.partial-* files (never live ones)."""
    removed = 0
    freed = 0
    try:
        if DRIVE_TMP_DIR.is_dir():
            for p in DRIVE_TMP_DIR.iterdir():
                if _is_active_work_path(p):
                    continue
                try:
                    sz = p.stat().st_size if p.is_file() else _dir_byte_size(p)
                    if p.is_dir():
                        shutil.rmtree(p, ignore_errors=True)
                    else:
                        p.unlink()
                    removed += 1
                    freed += sz
                except OSError:
                    continue
        now = time.time()
        for p in REC_DIR.glob(".*.partial-*"):
            try:
                if now - p.stat().st_mtime > 3600:
                    freed += p.stat().st_size
                    p.unlink()
                    removed += 1
            except OSError:
                continue
    except OSError:
        pass
    if removed:
        log(f"drive temp cleanup ({reason}): {removed} items, {freed} bytes")
    return removed, freed



# ─────────────────────────────────────────────────────────────────────────────
# v6.36: After stream ends → remove voice → split (<50 MB parts) → send to Drive
#   * Triggered server-side when a recording session finalizes (stop / give-up /
#     supervisor exit), so it works even if the recorder page is closed.
#   * Same Music-only queue + chunked Demucs as v6.35 (one demucs at a time).
#   * Parts: ~/TwitchRecordings/Drive parts/<base>/<base>-music-partNofM.ogg
#   * Delivery: atomic copy into a Drive for Desktop folder; "Waiting for Drive"
#     until Drive appears (checked periodically), then sent automatically.
# ─────────────────────────────────────────────────────────────────────────────
import math as _math_pipe

# v6.73: 47.5 MB target → a 4 h Opus 180k set is 7 equal parts (~34 min, ~46.6 MB each), still < 50 MB
PART_TARGET_BYTES = int(os.environ.get("TWITCH_RECORDER_PART_TARGET_BYTES") or 47_500_000)
PART_MAX_BYTES = int(os.environ.get("TWITCH_RECORDER_PART_MAX_BYTES") or 50 * 1000 * 1000)
PART_MIN_SECS = float(os.environ.get("TWITCH_RECORDER_PART_MIN_SECS") or 600)
DELIVERY_POLL_SECS = max(2, int(os.environ.get("TWITCH_RECORDER_DELIVERY_SECS") or 60))
DELIVERY_ERROR_RETRY_SECS = 300
PIPELINE_START_DELAY_SECS = float(os.environ.get("TWITCH_RECORDER_PIPELINE_DELAY") or 3)
DRIVE_PARTS_DIR = REC_DIR / "Drive parts"
PIPELINE_FILE = REC_DIR / ".drive-pipeline.json"
SELF_TEST_MODE = False  # v6.72: set by --self-test (no prefs-file writes from migrations)
PIPELINE_LOCK = threading.RLock()
PIPELINE = {"enabled": True, "users": {}, "target": "", "deliveries": {},
            "origEnabled": True, "origUsers": {}, "originals": {},  # v6.38 originals
            "keepAwake": True, "keepAwakeArmed": False,  # v6.40 keep computer awake
            "keepAwakeSchedule": True, "goLiveHistory": {},  # v6.52
            "userVoiceQuality": {}}  # v6.69 per-streamer talkonly|better|fast
DELIVERY_WAKE = threading.Event()
DELIVERY_STATE = {"busy": False, "force": set(), "base": None}  # v6.37: base while mid-copy
# v6.39: stale Drive .{name}.partial-{hex} under Auto-send target (+ Originals/)
DRIVE_PARTIAL_STALE_SECS = int(os.environ.get("TWITCH_RECORDER_DRIVE_PARTIAL_STALE_SECS") or 3600)
DRIVE_PARTIAL_IDLE_SECS = int(os.environ.get("TWITCH_RECORDER_DRIVE_PARTIAL_IDLE_SECS") or 300)
PIPELINE_SEEN = set()  # first-segment basenames already queued by this process
MUSIC_OGG_ARGS = None  # v6.73: music_codec_choices() — Opus 180k CBR first, Vorbis q6 fallback
AUTO_TARGET_NAMES = ("twitch", "twitchrecordings", "twitch recordings", "twitch-recordings")
DEFAULT_TARGET_REL = ("Twitch Recordings", "Music only")


def _pipeline_load():
    try:
        data = json.loads(PIPELINE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    with PIPELINE_LOCK:
        PIPELINE["enabled"] = data.get("enabled") is not False
        users = data.get("users") if isinstance(data.get("users"), dict) else {}
        PIPELINE["users"] = {str(k).lower(): bool(v) for k, v in users.items()}
        PIPELINE["target"] = data.get("target") if isinstance(data.get("target"), str) else ""
        dels = data.get("deliveries") if isinstance(data.get("deliveries"), dict) else {}
        for d in dels.values():
            if isinstance(d, dict) and d.get("status") == "sending":
                d["status"] = "waiting"  # helper stopped mid-copy — retry
        PIPELINE["deliveries"] = {k: v for k, v in dels.items() if isinstance(v, dict)}
        # v6.38: send-original prefs + per-file original deliveries
        PIPELINE["origEnabled"] = data.get("origEnabled") is not False
        ou = data.get("origUsers") if isinstance(data.get("origUsers"), dict) else {}
        PIPELINE["origUsers"] = {str(k).lower(): bool(v) for k, v in ou.items()}
        origs = data.get("originals") if isinstance(data.get("originals"), dict) else {}
        for d in origs.values():
            if isinstance(d, dict) and d.get("status") == "sending":
                d["status"] = "queued"
        PIPELINE["originals"] = {k: v for k, v in origs.items() if isinstance(v, dict)}
        # v6.40: keep-awake prefs (default: on while recording/processing; armed hold opt-in)
        PIPELINE["keepAwake"] = data.get("keepAwake") is not False
        PIPELINE["keepAwakeArmed"] = data.get("keepAwakeArmed") is True
        # v6.52: stay awake ahead of armed streamers' usual go-live times (default on)
        PIPELINE["keepAwakeSchedule"] = data.get("keepAwakeSchedule") is not False
        glh = data.get("goLiveHistory") if isinstance(data.get("goLiveHistory"), dict) else {}
        PIPELINE["goLiveHistory"] = {
            str(k).lower(): sorted({float(x) for x in v if isinstance(x, (int, float))})[-KA_SCHED_KEEP:]
            for k, v in glh.items() if isinstance(v, list) and safe_username(str(k).lower())}
        # v6.41: post this computer's status file into Drive (default on)
        PIPELINE["statusToDrive"] = data.get("statusToDrive") is not False
        # v6.43: install helper updates automatically when idle (default on)
        PIPELINE["autoUpdate"] = data.get("autoUpdate") is not False
        # v6.55: keep streamlink current (pip installs only; default on)
        PIPELINE["streamlinkUpdate"] = data.get("streamlinkUpdate") is not False
        # v6.49: mirror of solo-watch enabled (authoritative copy is .solo-watch.json)
        PIPELINE["soloWatch"] = data.get("soloWatch") is not False
        # v6.50: only one computer sends each stream's parts to Drive (default on)
        PIPELINE["oneCopy"] = data.get("oneCopy") is not False
        # v6.81: per-computer send priority. Missing / null = unset (name order, no Demucs hold).
        if "sendPriority" in data:
            PIPELINE["sendPriority"] = _coerce_send_priority(data.get("sendPriority"))
        else:
            PIPELINE["sendPriority"] = None
        # v6.45/v6.72: voice-removal quality (auto = All voices when demucs installed, else Fast)
        PIPELINE["voiceQuality"] = _norm_voice_quality(data.get("voiceQuality")) or "auto"
        # v6.69: optional per-streamer override {streamer: talkonly|better|fast}
        uvq = data.get("userVoiceQuality") if isinstance(data.get("userVoiceQuality"), dict) else {}
        PIPELINE["userVoiceQuality"] = {
            str(k).lower(): v for k, v in (
                (safe_username(str(k)), _norm_voice_quality(v)) for k, v in uvq.items()
            ) if k and v
        }
        # v6.72: one-time migration back to All voices for everyone — a saved Talk only
        # (global pref or per-streamer) from the v6.69–6.71 default era is reset; Talk only
        # chosen again after this sticks (voiceQualityV672 flag).
        PIPELINE["voiceQualityV672"] = data.get("voiceQualityV672") is True
        _migrated_vq = _migrate_voice_quality_v672()
        # v6.53: recording sessions in progress (a crash/reboot leaves them here → recovered)
        lsd = data.get("liveSessions") if isinstance(data.get("liveSessions"), dict) else {}
        PIPELINE["liveSessions"] = {str(k).lower(): v for k, v in lsd.items()
                                    if isinstance(v, dict) and isinstance(v.get("segments"), list)}
        # v6.44: after-stream jobs that were queued/running when the helper last stopped
        pj = data.get("pendingJobs") if isinstance(data.get("pendingJobs"), dict) else {}
        PIPELINE["pendingJobs"] = {str(k): v for k, v in pj.items()
                                   if isinstance(v, dict) and isinstance(v.get("segments"), list)}
        # v6.78: after-stream voice removal that failed / never started (shown until it works)
        vfd = data.get("voiceFailures") if isinstance(data.get("voiceFailures"), dict) else {}
        PIPELINE["voiceFailures"] = {str(k): v for k, v in vfd.items() if isinstance(v, dict) and v.get("name")}
        # v6.79: streams the missing-parts check already started here (never started twice)
        psw = data.get("partsSweep") if isinstance(data.get("partsSweep"), dict) else {}
        PIPELINE["partsSweep"] = {str(k): v for k, v in psw.items() if isinstance(v, dict)}
    if _migrated_vq and not SELF_TEST_MODE:  # v6.72: persist the Talk only → All voices reset now
        _pipeline_save()


def _pipeline_save():
    with PIPELINE_LOCK:
        blob = json.dumps(PIPELINE, indent=1).encode("utf-8")
    try:
        REC_DIR.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(PIPELINE_FILE, blob)
    except Exception as e:
        log(f"pipeline state write failed: {e}")


# ─── v6.40: KEEP THE COMPUTER AWAKE WHILE RECORDING / PROCESSING ─────
# A Mac or PC that idle-sleeps mid-stream loses the rest of the recording, and one that sleeps
# right after the stream never removes the voice or sends the parts to Drive. While anything is
# recording, Demucs/split jobs are queued or running, a seamless join runs, or a Drive copy is in
# flight (plus a short grace after the last of these), the helper holds an idle/system-sleep
# assertion: macOS `caffeinate -i -s -w <helper pid>` (dies with the helper), Windows
# SetThreadExecutionState(ES_CONTINUOUS|ES_SYSTEM_REQUIRED), Linux `systemd-inhibit` if present.
# The display is still allowed to sleep. Optional: also hold while the page reports Auto-Rec
# streamers (heartbeat on /api/health?armed=…), so a sleeping computer can't miss a go-live.
KEEP_AWAKE_GRACE_SECS = int(os.environ.get("TWITCH_RECORDER_KEEP_AWAKE_GRACE_SECS") or 600)
KEEP_AWAKE_ARMED_HOLD_SECS = int(os.environ.get("TWITCH_RECORDER_KEEP_AWAKE_ARMED_HOLD_SECS") or 240)
KEEP_AWAKE_TICK_SECS = float(os.environ.get("TWITCH_RECORDER_KEEP_AWAKE_TICK_SECS") or 15)
KEEP_AWAKE_ENV_OFF = (os.environ.get("TWITCH_RECORDER_KEEP_AWAKE") or "").strip().lower() in (
    "0", "off", "false", "no")
KEEP_AWAKE_WAKE = threading.Event()
KEEP_AWAKE_LOCK = threading.Lock()
KEEP_AWAKE = {"active": False, "reason": None, "since": None, "error": None,
              "lastBusyAt": 0.0, "lastBusyReason": None,
              "armedAt": 0.0, "armedUsers": [], "proc": None}
_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001


def keep_awake_method():
    """Which sleep-blocker this computer supports (None = unavailable / disabled by env)."""
    if KEEP_AWAKE_ENV_OFF:
        return None
    if os.name == "nt":
        return "windows"
    if sys.platform == "darwin":
        if shutil.which("caffeinate") or os.path.exists("/usr/bin/caffeinate"):
            return "caffeinate"
        return None
    if shutil.which("systemd-inhibit"):
        return "systemd-inhibit"
    return None


def note_armed_heartbeat(raw):
    """Page says these streamers have Auto-Rec on (comma list; empty = none armed)."""
    users = []
    for part in str(raw or "").split(","):
        u = safe_username(part)
        if u and u not in users:
            users.append(u)
        if len(users) >= 50:
            break
    with KEEP_AWAKE_LOCK:
        KEEP_AWAKE["armedUsers"] = users
        KEEP_AWAKE["armedAt"] = time.time() if users else 0.0


def _keep_awake_busy_reason():
    """Human reason the computer must stay awake right now, or None when idle."""
    with LOCK:
        reap_locked()
        rec = sorted(ACTIVE.keys())
    if rec:
        return "recording " + ", ".join(rec)
    info = music_demucs_queue_info()
    if int(info.get("running") or 0) > 0 or int(info.get("waiting") or 0) > 0:
        return "removing voice / splitting"
    if DELIVERY_STATE.get("busy"):
        return "sending to Google Drive"
    with SEAMLESS_JOBS_LOCK:
        if any((j.get("status") or "") in ("queued", "running") for j in SEAMLESS_JOBS.values()):
            return "joining segments"
    return None


def keep_awake_desired(now=None):
    now = time.time() if now is None else now
    with PIPELINE_LOCK:
        on = PIPELINE.get("keepAwake", True) is not False
        armed_on = bool(PIPELINE.get("keepAwakeArmed"))
    if not on:
        return None
    reason = _keep_awake_busy_reason()
    with KEEP_AWAKE_LOCK:
        if reason:
            KEEP_AWAKE["lastBusyAt"] = now
            KEEP_AWAKE["lastBusyReason"] = reason
            return reason
        last = float(KEEP_AWAKE.get("lastBusyAt") or 0.0)
        if last and now - last < KEEP_AWAKE_GRACE_SECS:
            # covers the gap between a stream ending and the after-stream jobs queueing
            return "just finished " + (KEEP_AWAKE.get("lastBusyReason") or "work") + " — waiting for after-stream steps"
        users = list(KEEP_AWAKE.get("armedUsers") or [])
        at = float(KEEP_AWAKE.get("armedAt") or 0.0)
    if armed_on and users and now - at < KEEP_AWAKE_ARMED_HOLD_SECS:
        return "Auto-Rec armed for " + ", ".join(users[:4]) + ("…" if len(users) > 4 else "")
    try:  # v6.52: usual go-live window for an armed streamer (learned from past recordings)
        return keep_awake_schedule_reason(now)
    except Exception as e:
        log(f"keep-awake schedule check failed: {e}")
        return None


# ─── v6.52: STAY AWAKE BEFORE ARMED STREAMERS' USUAL GO-LIVE TIMES ─────
# Keep-awake (v6.40) only held sleep off once a recording had started, or — opt-in — while the
# page was open with Auto-Rec armed. A Mac/PC left alone in the afternoon idle-slept before the
# evening stream and missed it entirely (solo-watch can't run on a sleeping computer). The helper
# already knows when each streamer usually goes live: every recording is named
# <user>-<Wkd>-YYYY-MM-DDTHH-MM-SS. From the last 8 weeks of recordings (plus a small history kept
# in .drive-pipeline.json so deleted files still count) it learns, per armed streamer and weekday,
# the usual first go-live time; on a weekday with at least 2 past streams it holds sleep off from
# ~2 h before the earliest usual start until ~1.5 h after the latest one. Starts before 5 AM count
# toward the previous evening's stream. Recording itself then takes over the hold. Only streamers
# that are Auto-Rec armed (fresh page heartbeat, else the persisted solo-watch list) count.
# Toggle keepAwakeSchedule (default on); env TWITCH_RECORDER_KEEP_AWAKE_SCHEDULE=0 hard-off.
KEEP_AWAKE_SCHEDULE_ENV_OFF = (os.environ.get("TWITCH_RECORDER_KEEP_AWAKE_SCHEDULE") or "").strip().lower() in (
    "0", "off", "false", "no")
KA_SCHED_LEAD_MINS = int(os.environ.get("TWITCH_RECORDER_KEEP_AWAKE_LEAD_MINS") or 120)
KA_SCHED_TAIL_MINS = int(os.environ.get("TWITCH_RECORDER_KEEP_AWAKE_TAIL_MINS") or 90)
KA_SCHED_LOOKBACK_DAYS = 56
KA_SCHED_MIN_DAYS = 2
KA_SCHED_MAX_SPREAD_MINS = 240  # starts scattered wider than this → use the median start only
KA_SCHED_DAY_SHIFT_MINS = 300  # a 1 AM start belongs to the previous evening's stream
KA_SCHED_CACHE_SECS = 600
KA_SCHED_MIN_BYTES = 1_000_000  # skip failed-establish crumbs
KA_SCHED_KEEP = 60
KA_SCHED_CACHE = {"at": 0.0, "starts": {}}
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def keep_awake_schedule_enabled():
    if KEEP_AWAKE_SCHEDULE_ENV_OFF:
        return False
    with PIPELINE_LOCK:
        return PIPELINE.get("keepAwake", True) is not False and PIPELINE.get("keepAwakeSchedule", True) is not False


def go_live_starts(now=None, force=False):
    """{user: [start epochs]} from recording filenames in REC_DIR + persisted history (cached)."""
    now = time.time() if now is None else now
    if not force and KA_SCHED_CACHE["at"] and now - KA_SCHED_CACHE["at"] < KA_SCHED_CACHE_SECS:
        return KA_SCHED_CACHE["starts"]
    cutoff = now - KA_SCHED_LOOKBACK_DAYS * 86400
    found = {}
    try:
        entries = list(os.scandir(REC_DIR))
    except OSError:
        entries = []
    for e in entries:
        if e.name.startswith("."):
            continue
        try:
            if not e.is_file() or e.stat().st_size < KA_SCHED_MIN_BYTES:
                continue
        except OSError:
            continue
        user, st = parse_recording_stamp(e.name)
        if user and st and cutoff <= st <= now + 60:
            found.setdefault(user, set()).add(float(int(st // 60) * 60))
    changed = False
    with PIPELINE_LOCK:
        hist = PIPELINE.setdefault("goLiveHistory", {})
        for user in set(found) | set(hist):
            old = {float(x) for x in hist.get(user) or []}
            merged = sorted(x for x in (old | found.get(user, set())) if x >= cutoff)[-KA_SCHED_KEEP:]
            if merged != sorted(old):
                changed = True
            if merged:
                hist[user] = merged
            else:
                hist.pop(user, None)
        starts = {u: list(v) for u, v in hist.items()}
    if changed:
        _pipeline_save()
    KA_SCHED_CACHE["at"] = now
    KA_SCHED_CACHE["starts"] = starts
    return starts


def _stream_day(ts):
    """(date of the stream evening, minutes since that evening's shifted midnight)."""
    dt = datetime.datetime.fromtimestamp(ts) - datetime.timedelta(minutes=KA_SCHED_DAY_SHIFT_MINS)
    return dt.date(), dt.hour * 60 + dt.minute


def _sched_clock_label(shifted_min):
    """v6.53: renamed — as `_clock_label` it replaced the restart-grace clock helper of the same
    name, so "helper keeps trying until …" showed a meaningless time."""
    m = int(shifted_min + KA_SCHED_DAY_SHIFT_MINS) % 1440
    h, mm = divmod(m, 60)
    return f"{(h % 12) or 12}:{mm:02d} {'AM' if h < 12 else 'PM'}"


def learned_go_live_windows(users, starts=None, now=None):
    """[{username, weekday, fromMin, toMin, typical, samples}] for weekdays with ≥2 past streams."""
    now = time.time() if now is None else now
    starts = go_live_starts(now) if starts is None else starts
    out = []
    for user in users:
        first = {}  # stream day -> earliest start minute (shifted)
        for ts in starts.get(user) or []:
            day, mins = _stream_day(ts)
            if day not in first or mins < first[day]:
                first[day] = mins
        by_wd = {}
        for day, mins in first.items():
            by_wd.setdefault(day.weekday(), []).append(mins)
        for wd, mins in sorted(by_wd.items()):
            if len(mins) < KA_SCHED_MIN_DAYS:
                continue
            mins.sort()
            med = mins[len(mins) // 2]
            lo, hi = mins[0], mins[-1]
            if hi - lo > KA_SCHED_MAX_SPREAD_MINS:
                lo = hi = med
            out.append({"username": user, "weekday": wd, "weekdayName": _WEEKDAYS[wd],
                        "fromMin": lo - KA_SCHED_LEAD_MINS, "toMin": hi + KA_SCHED_TAIL_MINS,
                        "from": _sched_clock_label(lo - KA_SCHED_LEAD_MINS),
                        "to": _sched_clock_label(hi + KA_SCHED_TAIL_MINS),
                        "typical": _sched_clock_label(med), "samples": len(mins)})
    return out


def _window_bounds_now(w, now):
    """(start, end) epochs of the occurrence of window w that contains now, else None."""
    today, _m = _stream_day(now)
    for off in (-1, 0, 1):
        day = today + datetime.timedelta(days=off)
        if day.weekday() != w["weekday"]:
            continue
        base = datetime.datetime.combine(day, datetime.time()) + datetime.timedelta(minutes=KA_SCHED_DAY_SHIFT_MINS)
        start = (base + datetime.timedelta(minutes=w["fromMin"])).timestamp()
        end = (base + datetime.timedelta(minutes=w["toMin"])).timestamp()
        if start <= now <= end:
            return start, end
    return None


def keep_awake_armed_users(now=None):
    """Auto-Rec armed streamers: the fresh page heartbeat, else the persisted solo-watch list."""
    now = time.time() if now is None else now
    with STATUS_FILE_LOCK:
        at = float(PAGE_SEEN.get("at") or 0.0)
        page_armed = list(PAGE_SEEN.get("armed") or [])
        page_tw = PAGE_SEEN.get("twitch")
    # v6.64: an unconfigured page (no Twitch creds, nobody armed) doesn't override the saved list
    if at and now - at <= PAGE_HEARTBEAT_STALE_SECS and not (page_tw == "nocreds" and not page_armed):
        return page_armed
    with SOLO_WATCH_LOCK:
        return list((SOLO_WATCH.get("users") or {}).keys())


def keep_awake_schedule_reason(now=None):
    now = time.time() if now is None else now
    if not keep_awake_schedule_enabled():
        return None
    users = keep_awake_armed_users(now)
    if not users:
        return None
    for w in learned_go_live_windows(users, now=now):
        if _window_bounds_now(w, now):
            return (f"{w['username']} usually goes live {w['weekdayName']} ~{w['typical']} "
                    f"— staying awake {w['from']}–{w['to']}")
    return None


def keep_awake_schedule_snapshot(now=None):
    now = time.time() if now is None else now
    users = keep_awake_armed_users(now)
    try:
        wins = learned_go_live_windows(users, now=now) if users else []
    except Exception as e:
        return {"enabled": keep_awake_schedule_enabled(), "error": str(e), "windows": []}
    return {"enabled": keep_awake_schedule_enabled(), "envOff": KEEP_AWAKE_SCHEDULE_ENV_OFF,
            "leadMins": KA_SCHED_LEAD_MINS, "tailMins": KA_SCHED_TAIL_MINS, "armedUsers": users,
            "windows": [{k: w[k] for k in ("username", "weekdayName", "from", "to", "typical", "samples")}
                        for w in wins],
            "activeNow": bool(any(_window_bounds_now(w, now) for w in wins))}


def _keep_awake_cmd(method):
    if method == "caffeinate":
        exe = shutil.which("caffeinate") or "/usr/bin/caffeinate"
        # -i idle sleep, -s system sleep on AC power; -w: exits on its own if the helper dies
        return [exe, "-i", "-s", "-w", str(os.getpid())]
    if method == "systemd-inhibit":
        return [shutil.which("systemd-inhibit") or "systemd-inhibit", "--what=idle:sleep",
                "--who=Twitch Auto-Recorder", "--why=Recording / processing a stream",
                "--mode=block", "sh", "-c",
                # exits on its own if the helper dies (same idea as caffeinate -w)
                f"while kill -0 {os.getpid()} 2>/dev/null; do sleep 5; done"]
    return None


def _keep_awake_stop_proc_locked():
    proc = KEEP_AWAKE.get("proc")
    KEEP_AWAKE["proc"] = None
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
    except Exception:
        pass


def _keep_awake_apply(reason):
    """Hold or release the sleep assertion. Call only from keep_awake_loop (Windows state is per-thread)."""
    method = keep_awake_method()
    want = bool(reason)
    err = None
    with KEEP_AWAKE_LOCK:
        was = bool(KEEP_AWAKE["active"])
        if method == "windows":
            try:
                import ctypes  # noqa: WPS433 (Windows only)
                flags = _ES_CONTINUOUS | (_ES_SYSTEM_REQUIRED if want else 0)
                if not ctypes.windll.kernel32.SetThreadExecutionState(flags):
                    err = "SetThreadExecutionState failed"
            except Exception as e:
                err = str(e) or type(e).__name__
        elif method in ("caffeinate", "systemd-inhibit"):
            proc = KEEP_AWAKE.get("proc")
            alive = proc is not None and proc.poll() is None
            if want and not alive:
                try:
                    KEEP_AWAKE["proc"] = subprocess.Popen(
                        _keep_awake_cmd(method), stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
                except Exception as e:
                    KEEP_AWAKE["proc"] = None
                    err = str(e) or type(e).__name__
            elif not want and (alive or proc is not None):
                _keep_awake_stop_proc_locked()
        elif want:
            err = "no sleep blocker on this computer"
        active = want and err is None and method is not None
        KEEP_AWAKE["active"] = active
        KEEP_AWAKE["error"] = err
        prev_reason = KEEP_AWAKE.get("reason")
        KEEP_AWAKE["reason"] = reason if active else None
        if active and not was:
            KEEP_AWAKE["since"] = time.time()
        elif not active:
            KEEP_AWAKE["since"] = None
    if active and not was:
        log(f"keep-awake ON via {method}: {reason}")
    elif was and not active:
        log("keep-awake OFF" + (f" ({err})" if err else " — computer may sleep normally"))
    elif active and reason != prev_reason:
        log(f"keep-awake still on: {reason}")
    elif err and want:
        log(f"keep-awake unavailable: {err}")


def keep_awake_release():
    """Drop the sleep blocker (restart / shutdown). Safe from any thread for caffeinate/inhibit."""
    with KEEP_AWAKE_LOCK:
        _keep_awake_stop_proc_locked()
        KEEP_AWAKE["active"] = False
        KEEP_AWAKE["reason"] = None
        KEEP_AWAKE["since"] = None


def keep_awake_loop():
    while True:
        try:
            _keep_awake_apply(keep_awake_desired())
        except Exception as e:
            log(f"keep-awake loop error: {e}")
        KEEP_AWAKE_WAKE.wait(KEEP_AWAKE_TICK_SECS)
        KEEP_AWAKE_WAKE.clear()


def keep_awake_snapshot():
    with PIPELINE_LOCK:
        on = PIPELINE.get("keepAwake", True) is not False
        armed_on = bool(PIPELINE.get("keepAwakeArmed"))
    with KEEP_AWAKE_LOCK:
        return {
            "supported": keep_awake_method() is not None,
            "method": keep_awake_method(),
            "enabled": on,
            "armedEnabled": armed_on,
            "active": bool(KEEP_AWAKE["active"]),
            "reason": KEEP_AWAKE.get("reason"),
            "since": KEEP_AWAKE.get("since"),
            "error": KEEP_AWAKE.get("error"),
            "armedUsers": list(KEEP_AWAKE.get("armedUsers") or []),
            "scheduleEnabled": keep_awake_schedule_enabled(),  # v6.52
            "schedule": keep_awake_schedule_snapshot(),
            "wake": wake_snapshot(),  # v6.58
        }


# ─── v6.58: WAKE A SLEEPING WINDOWS PC FOR ARMED STREAMERS' USUAL GO-LIVE TIMES ─────
# v6.52 keeps the computer awake from ~2 h before an armed streamer usually goes live, but only if
# it is still awake at that moment — a PC that idle-slept overnight (or in the afternoon) stayed
# asleep through whistleface's Tuesday-morning / Friday / Sunday stream and recorded nothing. On
# Windows the helper now registers one per-user Scheduled Task (no admin) whose one-shot triggers
# are the next learned window starts (next 8 days) with "Wake the computer to run this task" on.
# The task runs "<pythonw> twitch-recorder-server.py --wake": it resets the idle timer, pokes the
# helper (POST /api/keep-awake/wake → keep-awake + solo-watch re-check right away, so the v6.52 hold
# is in place long before Windows' 2-minute unattended-wake sleep), and starts the helper if it is
# not running. Re-registered every 15 min when the times change; removed when nothing is learned /
# armed or the go-live toggle is off. Windows' power plan must allow wake timers ("Allow wake timers"
# = Enable); the helper reads that setting (powercfg) and reports it, it never changes it. macOS can
# only schedule wakes as administrator (pmset), so on a Mac this is reported as unavailable.
WAKE_TASK = "TwitchRecorderWakeForStream"
WAKE_ENV_OFF = (os.environ.get("TWITCH_RECORDER_WAKE_FOR_STREAM") or "").strip().lower() in (
    "0", "off", "false", "no")
WAKE_HORIZON_DAYS = 8
WAKE_MAX_TRIGGERS = 24
WAKE_MIN_LEAD_SECS = 180  # a window starting in < 3 min: we're awake now, nothing to schedule
WAKE_REFRESH_SECS = max(60, int(os.environ.get("TWITCH_RECORDER_WAKE_REFRESH_SECS") or 900))
WAKE_LOCK = threading.Lock()
WAKE_STATE = {"task": None, "sig": None, "times": [], "registeredAt": None, "error": None,
              "wakeTimers": None, "wakeTimersCheckedAt": 0.0, "lastWakeAt": None, "lastWakeFrom": None,
              "checkedAt": None}
_PWR_SUB_SLEEP = "238c9fa8-0aad-41ed-83f4-97be242c8f20"
_PWR_RTCWAKE = "bd3b718a-0680-4d9d-8ab2-e1d2b4ac806d"
WAKE_TIMERS_HINT = ("Windows wake timers are off, so the PC can't wake itself for the stream: Control Panel → "
                    "Power Options → Change plan settings → Change advanced power settings → Sleep → "
                    "Allow wake timers → Enable (Plugged in).")


def wake_for_stream_enabled():
    return (not WAKE_ENV_OFF) and keep_awake_schedule_enabled()


def upcoming_wake_times(users, now=None, wins=None):
    """[(epoch, label)] of the next learned window starts for these streamers (sorted, merged)."""
    now = time.time() if now is None else now
    if not users:
        return []
    wins = learned_go_live_windows(users, now=now) if wins is None else wins
    today, _m = _stream_day(now)
    found = {}
    for w in wins:
        for off in range(-1, WAKE_HORIZON_DAYS + 1):
            day = today + datetime.timedelta(days=off)
            if day.weekday() != w["weekday"]:
                continue
            base = datetime.datetime.combine(day, datetime.time()) + datetime.timedelta(minutes=KA_SCHED_DAY_SHIFT_MINS)
            st = (base + datetime.timedelta(minutes=w["fromMin"])).replace(second=0, microsecond=0)
            ts = st.timestamp()
            if ts < now + WAKE_MIN_LEAD_SECS or ts > now + WAKE_HORIZON_DAYS * 86400:
                continue
            lab = (f"{_WEEKDAYS[st.weekday()]} {st.strftime('%b')} {st.day} "
                   f"{_sched_clock_label(st.hour * 60 + st.minute - KA_SCHED_DAY_SHIFT_MINS)}")
            key = int(ts // 60)
            if key in found:
                if w["username"] not in found[key][2]:
                    found[key][2].append(w["username"])
            else:
                found[key] = [ts, lab, [w["username"]]]
    out = []
    for ts, lab, us in sorted(found.values()):
        if out and ts - out[-1][0] < 1800:  # two wakes within 30 min: the first one covers both
            continue
        out.append((ts, f"{lab} ({', '.join(us)})"))
    return out[:WAKE_MAX_TRIGGERS]


def _xml_esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def wake_task_xml(times, pyw, script):
    """Task Scheduler 1.2 XML: one-shot TimeTriggers (local time) that wake the computer."""
    trig = "".join(
        "    <TimeTrigger>\n"
        f"      <StartBoundary>{datetime.datetime.fromtimestamp(ts).strftime('%Y-%m-%dT%H:%M:%S')}</StartBoundary>\n"
        "      <Enabled>true</Enabled>\n"
        "    </TimeTrigger>\n" for ts, _lab in times)
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <RegistrationInfo>\n"
        "    <Description>Twitch Auto-Recorder v6.58: wake this PC before armed streamers usually go live "
        "(made by the helper; updated automatically).</Description>\n"
        "  </RegistrationInfo>\n"
        "  <Triggers>\n" + trig + "  </Triggers>\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>LeastPrivilege</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <AllowHardTerminate>true</AllowHardTerminate>\n"
        "    <StartWhenAvailable>false</StartWhenAvailable>\n"
        "    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n"
        "    <IdleSettings>\n"
        "      <StopOnIdleEnd>false</StopOnIdleEnd>\n"
        "      <RestartOnIdle>false</RestartOnIdle>\n"
        "    </IdleSettings>\n"
        "    <AllowStartOnDemand>true</AllowStartOnDemand>\n"
        "    <Enabled>true</Enabled>\n"
        "    <Hidden>false</Hidden>\n"
        "    <RunOnlyIfIdle>false</RunOnlyIfIdle>\n"
        "    <WakeToRun>true</WakeToRun>\n"
        "    <ExecutionTimeLimit>PT10M</ExecutionTimeLimit>\n"
        "    <Priority>7</Priority>\n"
        "  </Settings>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        f"      <Command>{_xml_esc(pyw)}</Command>\n"
        f"      <Arguments>&quot;{_xml_esc(script)}&quot; --wake</Arguments>\n"
        f"      <WorkingDirectory>{_xml_esc(Path(script).parent)}</WorkingDirectory>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n")


def parse_wake_timers(text):
    """powercfg /query … RTCWAKE output → 'enabled' | 'disabled' | 'important-only' | None (AC value).
    Language independent: the last two 0x… values are the AC and DC indexes."""
    vals = re.findall(r":\s*0x([0-9a-fA-F]+)\s*$", text or "", flags=re.M)
    if len(vals) < 2:
        return None
    try:
        ac = int(vals[-2], 16)
    except ValueError:
        return None
    return {0: "disabled", 1: "enabled", 2: "important-only"}.get(ac)


def check_wake_timers(run=None):
    if os.name != "nt" and run is None:
        return None
    run = run or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                             errors="replace", timeout=30, **_no_window_kw()))
    try:
        r = run(["powercfg", "/query", "SCHEME_CURRENT", _PWR_SUB_SLEEP, _PWR_RTCWAKE])
        if getattr(r, "returncode", 1) != 0:
            return None
        return parse_wake_timers(getattr(r, "stdout", "") or "")
    except Exception:
        return None


def ensure_wake_task(times, run=None, tmpdir=None, script=None, pyw=None, force=False):
    """Register (times) or remove (no times) the wake task. Only touches schtasks when the set changed."""
    sig = "|".join(str(int(ts)) for ts, _l in times)
    with WAKE_LOCK:
        if not force and sig == WAKE_STATE.get("sig") and not WAKE_STATE.get("error"):
            WAKE_STATE["times"] = list(times)
            return dict(WAKE_STATE)
    run = run or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                             errors="replace", timeout=60, **_no_window_kw()))
    err, task = None, None
    if not times:
        had = WAKE_STATE.get("task") or WAKE_STATE.get("sig") is None
        if had:
            try:
                run(["schtasks", "/Delete", "/F", "/TN", WAKE_TASK])  # fine if it never existed
            except Exception:
                pass
            if WAKE_STATE.get("task"):
                log("wake: no upcoming go-live to wake for — wake task removed")
    else:
        script = str(script or Path(__file__).resolve())
        pyw = pyw or windowless_python()
        import tempfile as _tmp_w
        fd, xml_path = _tmp_w.mkstemp(prefix="twitch-wake-", suffix=".xml", dir=tmpdir)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(wake_task_xml(times, pyw, script).encode("utf-16"))  # BOM + UTF-16LE
            r = run(["schtasks", "/Create", "/F", "/TN", WAKE_TASK, "/XML", xml_path])
            if getattr(r, "returncode", 1) == 0:
                task = WAKE_TASK
                log("wake: this PC will wake for " + "; ".join(l for _t, l in times[:4])
                    + (" …" if len(times) > 4 else ""))
            else:
                err = "Scheduled Task: " + ((getattr(r, "stderr", "") or getattr(r, "stdout", "") or "failed").strip()[:200])
        except Exception as e:
            err = f"Scheduled Task: {e}"
        finally:
            try:
                os.unlink(xml_path)
            except OSError:
                pass
        if err:
            log(f"wake: could not register the wake task — {err}")
    with WAKE_LOCK:
        WAKE_STATE.update({"task": task, "sig": sig if not err else None, "times": list(times) if task else [],
                           "registeredAt": time.time() if task else WAKE_STATE.get("registeredAt"),
                           "error": err, "checkedAt": time.time()})
        return dict(WAKE_STATE)


def wake_schedule_tick(now=None, run=None):
    now = time.time() if now is None else now
    times = []
    if wake_for_stream_enabled():
        times = upcoming_wake_times(keep_awake_armed_users(now), now=now)
    st = ensure_wake_task(times, run=run)
    with WAKE_LOCK:
        if run is not None or now - float(WAKE_STATE.get("wakeTimersCheckedAt") or 0) > 6 * 3600:
            WAKE_STATE["wakeTimersCheckedAt"] = now
            do_check = True
        else:
            do_check = False
    if do_check:
        wt = check_wake_timers(run=run)
        with WAKE_LOCK:
            prev = WAKE_STATE.get("wakeTimers")
            WAKE_STATE["wakeTimers"] = wt
        if wt in ("disabled", "important-only") and prev != wt and times:
            log("wake: " + WAKE_TIMERS_HINT)
    return st


def wake_schedule_loop():
    time.sleep(60)
    while True:
        try:
            wake_schedule_tick()
        except Exception as e:
            with WAKE_LOCK:
                WAKE_STATE["error"] = str(e)[:240]
            log(f"wake: tick error: {e}")
        time.sleep(WAKE_REFRESH_SECS)


def note_woken(source="task"):
    """POST /api/keep-awake/wake (from the --wake task): hold sleep off + re-check streamers now."""
    with WAKE_LOCK:
        WAKE_STATE["lastWakeAt"] = time.time()
        WAKE_STATE["lastWakeFrom"] = source
    log(f"wake: woken by the scheduled wake ({source}) — re-checking keep-awake and armed streamers now")
    KEEP_AWAKE_WAKE.set()
    try:
        SOLO_WATCH_WAKE.set()
    except NameError:
        pass
    reason = None
    try:
        reason = keep_awake_desired()
    except Exception:
        pass
    return {"ok": True, "keepAwake": reason}


def wake_snapshot(now=None):
    now = time.time() if now is None else now
    with WAKE_LOCK:
        st = dict(WAKE_STATE)
    if os.name != "nt":
        return {"supported": False, "enabled": wake_for_stream_enabled(),
                "note": ("macOS only lets an administrator schedule wakes (pmset), so keep this Mac from "
                         "sleeping (System Settings → Energy / Battery) on stream days."
                         if sys.platform == "darwin" else "Windows only")}
    wt = st.get("wakeTimers")
    return {"supported": True, "enabled": wake_for_stream_enabled(), "envOff": WAKE_ENV_OFF,
            "task": st.get("task"), "next": [l for _t, l in (st.get("times") or [])][:6],
            "nextAt": (st.get("times") or [[None]])[0][0] if st.get("times") else None,
            "registeredAt": st.get("registeredAt"), "error": st.get("error"),
            "wakeTimers": wt,
            "wakeTimersHint": WAKE_TIMERS_HINT if wt in ("disabled", "important-only") else None,
            "lastWakeAt": st.get("lastWakeAt")}


def wake_main(post_fn=None, alive_fn=None, start_fn=None, sleep_fn=None, tries=6):
    """--wake (run by the wake task): reset the idle timer, poke the helper, start it if it's not running."""
    if os.name == "nt":
        try:
            import ctypes  # noqa: WPS433
            ctypes.windll.kernel32.SetThreadExecutionState(_ES_SYSTEM_REQUIRED)  # resets the idle timer once
        except Exception:
            pass
    sleep_fn = sleep_fn or time.sleep

    def _post():
        req = urllib.request.Request(f"http://{HOST}:{PORT}/api/keep-awake/wake", data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status == 200
    post_fn = post_fn or _post
    alive_fn = alive_fn or _helper_alive
    reached, started = False, False
    for i in range(max(1, tries)):
        try:
            if post_fn():
                reached = True
                break
        except Exception:
            pass
        if i == 1 and not started and not alive_fn():
            try:
                if start_fn:
                    start_fn()
                else:
                    logf = INSTALL_DIR / "helper.log"
                    out = open(logf, "ab")
                    try:
                        subprocess.Popen([windowless_python(), str(Path(__file__).resolve())], cwd=str(INSTALL_DIR),
                                         stdin=subprocess.DEVNULL, stdout=out, stderr=out, close_fds=True,
                                         **({"creationflags": 0x00000008 | 0x00000200 | 0x08000000}
                                            if os.name == "nt" else {}))
                    finally:
                        out.close()
                started = True
            except Exception:
                pass
        sleep_fn(10)
    if start_fn is None:
        try:
            with open(INSTALL_DIR / "helper.log", "a", encoding="utf-8") as fh:
                fh.write(f"[wake {time.strftime('%Y-%m-%d %H:%M:%S')}] scheduled wake for a usual go-live — "
                         f"helper {'reached' if reached else 'not reached'}{' (started it)' if started else ''}\n")
        except OSError:
            pass
    return 0 if reached else 1


def _self_test_v658():
    """v6.58: wake times from learned windows, task XML, register/remove, wake-timer parse, --wake."""
    import tempfile as _tmp58
    import xml.dom.minidom as _md
    prev_state = dict(WAKE_STATE)
    try:
        now = datetime.datetime(2026, 10, 27, 6, 30).timestamp()  # Tue 6:30 AM local
        # whistleface: Tue usual ~10:00 AM (window 8:00 AM–), Fri ~6:55 PM (window 4:49 PM–)
        wins = [{"username": "whistleface", "weekday": 1, "fromMin": 10 * 60 - 300 - 120, "toMin": 10 * 60 - 300 + 90},
                {"username": "whistleface", "weekday": 4, "fromMin": 18 * 60 + 49 - 300 - 120, "toMin": 19 * 60 + 5 - 300 + 90},
                {"username": "otherguy", "weekday": 1, "fromMin": 10 * 60 + 10 - 300 - 120, "toMin": 12 * 60 - 300}]
        t = upcoming_wake_times(["whistleface"], now=now, wins=wins)
        labs = [l for _ts, l in t]
        assert labs[0] == "Tue Oct 27 8:00 AM (whistleface)", labs
        assert "Fri Oct 30 4:49 PM (whistleface)" in labs, labs
        assert any(l.startswith("Tue Nov 3 8:00 AM") for l in labs), labs  # next week's Tuesday too
        assert all(now + WAKE_MIN_LEAD_SECS <= ts <= now + WAKE_HORIZON_DAYS * 86400 for ts, _l in t)
        assert len(labs) == len(set(int(ts) for ts, _l in t))
        # 8:10 is within 30 min of 8:00 → merged into one wake
        assert not any("8:10 AM" in l for l in labs), labs
        # inside today's window already (9 AM) → today's Tuesday not scheduled
        t2 = upcoming_wake_times(["whistleface"], now=datetime.datetime(2026, 10, 27, 9, 0).timestamp(), wins=wins[:2])
        assert t2 and t2[0][1].startswith("Fri Oct 30 4:49 PM"), t2
        assert upcoming_wake_times([], now=now, wins=wins) == []
        xml = wake_task_xml(t, r"C:\Py\pythonw.exe", r"C:\Users\Eric\Twitch & Co\twitch-recorder-server.py")
        dom = _md.parseString(xml.replace('encoding="UTF-16"', 'encoding="UTF-8"').encode("utf-8"))
        assert dom.getElementsByTagName("WakeToRun")[0].firstChild.data == "true"
        sb = [e.firstChild.data for e in dom.getElementsByTagName("StartBoundary")]
        assert len(sb) == len(t) and sb[0] == "2026-10-27T08:00:00", sb
        assert dom.getElementsByTagName("Arguments")[0].firstChild.data.endswith("--wake")
        assert "Twitch & Co" in dom.getElementsByTagName("Arguments")[0].firstChild.data
        calls = []

        class _R:
            def __init__(self, rc=0, out="", err=""):
                self.returncode, self.stdout, self.stderr = rc, out, err

        def run_ok(cmd):
            calls.append(list(cmd))
            if "/XML" in cmd:
                raw = Path(cmd[cmd.index("/XML") + 1]).read_bytes()
                assert raw[:2] in (b"\xff\xfe", b"\xfe\xff") and "WakeToRun" in raw.decode("utf-16")
            if cmd[0] == "powercfg":
                return _R(0, "Power Setting GUID: bd3b718a  (Allow wake timers)\n  Possible Setting Index: 000\n"
                             "Current AC Power Setting Index: 0x00000000\nCurrent DC Power Setting Index: 0x00000000\n")
            return _R(0)
        with _tmp58.TemporaryDirectory(prefix="tar-wake-") as td:
            WAKE_STATE.update({"task": None, "sig": None, "times": [], "error": None})
            st = ensure_wake_task(t, run=run_ok, tmpdir=td, script=r"C:\x\twitch-recorder-server.py", pyw="pythonw.exe")
            assert st["task"] == WAKE_TASK and calls[-1][:5] == ["schtasks", "/Create", "/F", "/TN", WAKE_TASK], calls
            assert not list(Path(td).iterdir())  # temp XML removed
            n = len(calls)
            ensure_wake_task(t, run=run_ok, tmpdir=td)  # unchanged → no schtasks call
            assert len(calls) == n
            ensure_wake_task([], run=run_ok, tmpdir=td)  # nothing to wake for → removed
            assert calls[-1][:2] == ["schtasks", "/Delete"] and WAKE_STATE["task"] is None
            n = len(calls)
            ensure_wake_task([], run=run_ok, tmpdir=td)
            assert len(calls) == n
            # schtasks refuses → error kept, retried next tick (sig cleared)
            st = ensure_wake_task(t, run=lambda c: (calls.append(c), _R(1, "", "ERROR: Access is denied."))[1], tmpdir=td)
            assert st["task"] is None and "Access is denied" in (st["error"] or "") and st["sig"] is None
        assert parse_wake_timers("Current AC Power Setting Index: 0x00000001\nCurrent DC Power Setting Index: 0x00000000\n") == "enabled"
        assert parse_wake_timers("Aktueller Wechselstrom-Einstellungsindex: 0x00000002\nAktueller Gleichstrom-Einstellungsindex: 0x00000000\n") == "important-only"
        assert parse_wake_timers("nothing here") is None
        assert check_wake_timers(run=run_ok) == "disabled"
        # --wake: helper answers on the 1st try; helper down → started once, then reached
        assert wake_main(post_fn=lambda: True, alive_fn=lambda: True, start_fn=lambda: None, sleep_fn=lambda s: None) == 0
        seq, starts = [False, False, False, True], []
        assert wake_main(post_fn=lambda: seq.pop(0), alive_fn=lambda: False, start_fn=lambda: starts.append(1),
                         sleep_fn=lambda s: None) == 0 and starts == [1]
        assert wake_main(post_fn=lambda: False, alive_fn=lambda: True, start_fn=lambda: starts.append(2),
                         sleep_fn=lambda s: None, tries=3) == 1 and starts == [1]
        r = note_woken("self-test")
        assert r["ok"] and WAKE_STATE["lastWakeAt"]
        KEEP_AWAKE_WAKE.clear()
        SOLO_WATCH_WAKE.clear()
        snap = wake_snapshot()
        json.dumps(snap)
        assert "supported" in snap
    finally:
        WAKE_STATE.clear()
        WAKE_STATE.update(prev_state)


def pipeline_enabled_for(username):
    u = (username or "").lower()
    with PIPELINE_LOCK:
        return bool(PIPELINE["enabled"]) and bool(PIPELINE["users"].get(u, True))


def set_pipeline_user_pref(username, on):
    u = safe_username(username) if username else None
    if not u:
        return
    with PIPELINE_LOCK:
        if PIPELINE["users"].get(u) == bool(on):
            return
        PIPELINE["users"][u] = bool(on)
    _pipeline_save()


def plan_split(size_bytes, duration):
    """Equal parts: count = ceil(size / 47.5 MB), capped so parts stay >= PART_MIN_SECS
    unless that would push a part over PART_MAX_BYTES (50 MB is the hard limit)."""
    try:
        size_bytes = float(size_bytes or 0)
        duration = float(duration or 0)
    except (TypeError, ValueError):
        return 1
    if size_bytes <= 0:
        return 1
    m = max(1, int(_math_pipe.ceil(size_bytes / PART_TARGET_BYTES)))
    if duration > 0 and PART_MIN_SECS > 0:
        cap = max(1, int(duration // PART_MIN_SECS))
        if m > cap and (size_bytes / cap) < PART_MAX_BYTES:
            m = cap
    return m


def _part_name(base, i, n):
    """v6.67: Eric's part names — <streamer>-<YYYY-MM-DD>-<Day>-part <i> of <n>.ogg
    (e.g. whistleface-2026-11-03-Tue-part 1 of 4.ogg). A base we can't read a streamer + date
    from (a renamed file) keeps the old <base>-music-part<i>of<n>.ogg. When the same streamer has
    another broadcast that day, the Drive send adds " (2)", " (3)"… — see drive_part_names()."""
    pre = pretty_part_prefix(base)
    if pre:
        return f"{pre}-part {i} of {n}.ogg"
    return f"{base}-music-part{i}of{n}.ogg"


# v6.67: short part names. Env TWITCH_RECORDER_PART_NAMES=classic keeps <base>-music-partNofM.ogg.
PART_NAMES_CLASSIC = (os.environ.get("TWITCH_RECORDER_PART_NAMES") or "").strip().lower() == "classic"
_WEEKDAYS_EN = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_PRETTY_PART_RE = _re_drive.compile(
    r"^(?P<pre>.+?)(?: \((?P<k>\d+)\))?-part (?P<i>\d+) of (?P<n>\d+)(?P<ext>\.[A-Za-z0-9]+)$")
# Drive-side recordings named like whistleface_20261009-234934
_ALT_STAMP_RE = _re_drive.compile(r"^(?P<user>[a-z0-9_]+?)_(?P<d>\d{8})-(?P<t>\d{6})")


def pretty_part_prefix(base):
    """'whistleface-2026-11-03-Tue' from a recording base, or None (unknown name / classic mode)."""
    if PART_NAMES_CLASSIC or not base:
        return None
    b = os.path.basename(str(base))
    user, ymd = None, None
    m = _REC_STAMP_RE.match(b)
    if m:
        user, ymd = m.group("user"), m.group("d")
    else:
        m = _ALT_STAMP_RE.match(b.lower())
        if m:
            d8 = m.group("d")
            user, ymd = m.group("user"), f"{d8[:4]}-{d8[4:6]}-{d8[6:]}"
    if not user or not ymd:
        return None
    try:
        wd = _WEEKDAYS_EN[time.strptime(ymd, "%Y-%m-%d").tm_wday]
    except ValueError:
        return None
    return f"{user}-{ymd}-{wd}"


def _with_day_slot(name, k):
    """'x-part 1 of 4.ogg' → 'x (k)-part 1 of 4.ogg' (k=1 → unchanged). Other names untouched."""
    m = _PRETTY_PART_RE.match(name)
    if not m or k <= 1:
        return name
    return f"{m.group('pre')} ({k})-part {m.group('i')} of {m.group('n')}{m.group('ext')}"


def drive_part_names(target, base, names, user=None, start=None, duration=None, sizes=None):
    """v6.67: Drive names for one stream's parts. Short names are per streamer+day, so a second
    broadcast that day (a restart, an evening set) must not land on — or replace — the first one's
    parts: if a name is already in Drive and the Sent-parts manifest that owns it is a different
    broadcast (or no manifest owns it), try ' (2)', ' (3)'… Same broadcast (this base, or another
    computer's copy of it) keeps the name so the existing same-size skip / -<Computer> rule applies."""
    names = list(names or [])
    if not names or not any(_PRETTY_PART_RE.match(n) for n in names):
        return names
    tgt = Path(target)
    if user is None or start is None:
        u2, s2 = parse_recording_stamp(base)
        user = user or u2
        start = start if start is not None else s2
    try:
        duration = float(duration or 0)
    except (TypeError, ValueError):
        duration = 0.0
    owners = {}
    for doc in _read_sent_manifests(tgt):
        for p in doc.get("parts") or []:
            if isinstance(p, dict) and p.get("name"):
                owners.setdefault(str(p["name"]).lower(), []).append(doc)

    def same_broadcast(doc):
        if doc.get("base") == base:
            return True
        if not user or not start or str(doc.get("username") or "").lower() != str(user).lower():
            return False
        try:
            o_start, o_dur = float(doc.get("startEpoch")), float(doc.get("durationSecs") or 0)
        except (TypeError, ValueError):
            return False
        a_end = start + max(duration, 60.0)
        b_end = o_start + max(o_dur, 60.0)
        overlap = min(a_end, b_end) - max(start, o_start)
        return overlap >= 0.5 * min(a_end - start, b_end - o_start)

    sizes = list(sizes or [])

    def taken_by_other(nm, idx):
        cands = [nm, _host_variant(nm)]
        for c in cands:
            try:
                if not (tgt / c).is_file():
                    continue
                # our own part from an interrupted send (same size) — place_in_drive skips it
                if idx < len(sizes) and sizes[idx] > 0 and (tgt / c).stat().st_size == sizes[idx]:
                    continue
            except OSError:
                continue
            docs = owners.get(c.lower()) or []
            if not docs or not any(same_broadcast(d) for d in docs):
                return True
        return False

    for k in range(1, 30):
        cand = [_with_day_slot(n, k) for n in names]
        if not any(taken_by_other(c, j) for j, c in enumerate(cand)):
            return cand
    return [f"{base}-{n}" for n in names]  # 29 broadcasts in one day: fall back to the unique base


def split_bounds(duration, m):
    """v6.73: exact equal source intervals [(start, length or None for 'to the end')]."""
    duration = max(0.0, float(duration or 0))
    m = max(1, int(m))
    out = []
    for i in range(m):
        a = duration * i / m
        out.append((a, None if i == m - 1 else duration * (i + 1) / m - a))
    return out


SPLIT_TAIL_MIN_SECS = 1.0  # a last part shorter than this is codec padding, not music — dropped


def _probe_secs(path):
    try:
        return float(probe_media(path)["duration"] or 0)
    except Exception:
        return -1.0


def split_music_for_drive(job_id, src, progress=None):
    """Cut a -music file into equal-length parts (<50 MB). Returns (parts_dir, [names], part_secs).
    v6.73: each part is cut from exact equal source intervals (no segment muxer → no tiny padding-only
    tail part); Opus and Vorbis sources are stream-copied (no second lossy encode)."""
    src = Path(src)
    ff = which_ffmpeg()
    if not ff:
        raise RuntimeError("ffmpeg not found")
    info = probe_media(src)
    dur = float(info["duration"] or 0)
    size = os.stat(src).st_size
    base = music_base_stem(src.name)
    copy_ok = info["audioCodec"] in ("vorbis", "opus") and "ogg" in (info["container"] or "")
    DRIVE_PARTS_DIR.mkdir(parents=True, exist_ok=True)
    m = plan_split(size, dur) if dur > 0 else 1
    for attempt in range(6):
        if progress:
            progress(f"Splitting into {m} part{'s' if m != 1 else ''} (~{dur / max(1, m) / 60:.0f} min each)…", None)
        tmp = DRIVE_PARTS_DIR / f".{base}.splitting-{uuid.uuid4().hex[:6]}"
        tmp.mkdir(parents=True)
        _register_work_path(tmp)
        try:
            for idx, (a, length) in enumerate(split_bounds(dur, m), 1):
                out = tmp / f"p{idx:03d}.ogg"
                last_tail = ""
                choices = [["-c", "copy"]] if copy_ok else []
                choices += music_codec_choices()
                for codec_args in choices:
                    cmd = [ff, "-nostdin", "-v", "error", "-y"]
                    if a > 0:
                        cmd += ["-ss", f"{a:.3f}"]
                    cmd += ["-i", str(src)]
                    if length is not None:
                        cmd += ["-t", f"{length:.3f}"]
                    cmd += ["-map", "0:a:0", "-vn", *codec_args, "-f", "ogg", str(out)]
                    if job_id:
                        rc, tail = _job_run_proc(job_id, cmd, timeout=3 * 3600)
                    else:
                        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                           errors="replace", timeout=3 * 3600)  # v6.51
                        rc, tail = r.returncode, (r.stderr or "")
                    if rc == 0 and out.is_file() and out.stat().st_size > 0:
                        break
                    last_tail = tail
                else:
                    raise RuntimeError(f"ffmpeg split failed: {last_tail[-400:]}")
                if progress and m > 1:
                    progress(f"Split part {idx} of {m}…", None)
            parts = sorted(p for p in tmp.glob("p*.ogg") if p.stat().st_size > 0)
            if not parts:
                raise RuntimeError("ffmpeg split produced no parts")
            # Never ship a padding-only sliver as its own "part M of M".
            while len(parts) > 1 and 0 <= _probe_secs(parts[-1]) < SPLIT_TAIL_MIN_SECS:
                log(f"split: dropped a near-empty last part ({parts[-1].stat().st_size} bytes) for {base}")
                parts[-1].unlink()
                parts.pop()
            biggest = max(p.stat().st_size for p in parts)
            if biggest >= PART_MAX_BYTES and attempt < 5:
                m += 1
                shutil.rmtree(tmp, ignore_errors=True)
                continue
            n = len(parts)
            names = []
            for i, p in enumerate(parts, 1):
                nm = _part_name(base, i, n)
                os.replace(p, tmp / nm)
                names.append(nm)
            out_dir = DRIVE_PARTS_DIR / base
            if out_dir.exists():
                shutil.rmtree(out_dir, ignore_errors=True)
            os.replace(tmp, out_dir)
            return out_dir, names, (dur / n if n else dur)
        finally:
            _unregister_work_path(tmp)
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)
    raise RuntimeError("could not split under the size limit")


def atomic_copy(src, dest):
    """Copy src → dest via a temp file in dest's folder + rename (source is kept).
    v6.68: a Mac "Resource deadlock avoided" from Google Drive is fixed + retried (drive_write_retry)."""
    return drive_write_retry(lambda: _atomic_copy_once(src, dest), dest)


def _atomic_copy_once(src, dest):
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.parent / f".{dest.name}.partial-{uuid.uuid4().hex[:6]}"
    try:
        with open(src, "rb") as fin, open(part, "wb") as fout:
            shutil.copyfileobj(fin, fout, length=4 * 1024 * 1024)
            fout.flush()
            os.fsync(fout.fileno())
        os.replace(part, dest)
    finally:
        try:
            if part.exists():
                part.unlink()
        except OSError:
            pass
    return dest


# ─── v6.68: MAC GOOGLE DRIVE "Resource deadlock avoided" (EDEADLK) ───────────────────────────────
# On macOS, Google Drive for Desktop is a File Provider: a Drive folder this Mac has never opened can be
# "online-only" (dataless). macOS's system default for a background process is NOT to download such
# folders/files when the process touches them — it fails the open() with EDEADLK ("[Errno 11] Resource
# deadlock avoided"). macbookpro hit exactly this: every original since 2026-11-03 failed with
# "Resource deadlock avoided: …/My Drive/Twitch/Originals/.<name>.partial-xxxx", 24 in a row, retried
# every 5 min forever, while small status files in another folder still went through.
# Now: (1) at start the helper asks macOS to download online-only Drive items for it
#     (setiopolicy_np IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES → ON, process-wide, inherited by ffmpeg /
#     demucs children); (2) a Drive write that still gets EDEADLK re-applies that (process + this thread),
#     lists the folder (and its parent) so macOS fetches the folder listing (only the listing — no big
#     files are pulled down), waits a few seconds and tries again (2 more tries); (3) if it still fails, the error is
#     plain English and says what to click (open the folder in Finder / Available offline), and
#     /api/health.driveMaterialize + the status file count it. Windows/Linux: no-op.
# Env TWITCH_RECORDER_MAC_MATERIALIZE=0 → don't change the macOS policy (retries still happen).
MAC_MATERIALIZE_ENV_OFF = (os.environ.get("TWITCH_RECORDER_MAC_MATERIALIZE") or "").strip().lower() in (
    "0", "off", "false", "no")
DRIVE_DEADLOCK_RETRIES = max(0, int(os.environ.get("TWITCH_RECORDER_DRIVE_DEADLOCK_RETRIES") or 2))
DRIVE_DEADLOCK_WAIT_SECS = max(0.0, float(os.environ.get("TWITCH_RECORDER_DRIVE_DEADLOCK_WAIT_SECS") or 4))
_IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES = 3  # <sys/resource.h>
_IOPOL_SCOPE_PROCESS = 0
_IOPOL_SCOPE_THREAD = 1
_IOPOL_MATERIALIZE_DATALESS_FILES_ON = 2
DRIVE_MATERIALIZE_LOCK = threading.Lock()
DRIVE_MATERIALIZE = {
    "supported": None, "enabled": False, "before": None, "after": None, "error": None, "at": None,
    "envDisabled": MAC_MATERIALIZE_ENV_OFF, "deadlocks": 0, "recovered": 0, "failed": 0,
    "lastDeadlockAt": None, "lastDeadlockFolder": None, "lastFailedAt": None,
}
_MAC_LIBC = None


class DriveDeadlockError(RuntimeError):
    """v6.68: Drive write still blocked by macOS EDEADLK after the fix + retries (message is the advice)."""


def _mac_libc():
    global _MAC_LIBC
    if _MAC_LIBC is None:
        import ctypes
        import ctypes.util
        lib = ctypes.CDLL(ctypes.util.find_library("c") or "/usr/lib/libSystem.B.dylib", use_errno=True)
        lib.getiopolicy_np.argtypes = [ctypes.c_int, ctypes.c_int]
        lib.getiopolicy_np.restype = ctypes.c_int
        lib.setiopolicy_np.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
        lib.setiopolicy_np.restype = ctypes.c_int
        _MAC_LIBC = lib
    return _MAC_LIBC


def mac_enable_dataless_materialization(scope=_IOPOL_SCOPE_PROCESS, libc=None, platform=None):
    """Ask macOS to download online-only (dataless) Drive items this process touches. True if ON."""
    plat = platform or sys.platform
    if plat != "darwin":
        with DRIVE_MATERIALIZE_LOCK:
            DRIVE_MATERIALIZE.update(supported=False, enabled=False)
        return False
    if MAC_MATERIALIZE_ENV_OFF:
        with DRIVE_MATERIALIZE_LOCK:
            DRIVE_MATERIALIZE.update(supported=True, enabled=False,
                                     error="disabled by TWITCH_RECORDER_MAC_MATERIALIZE=0")
        return False
    try:
        lib = libc if libc is not None else _mac_libc()
        T = _IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES
        before = int(lib.getiopolicy_np(T, scope))
        rc = int(lib.setiopolicy_np(T, scope, _IOPOL_MATERIALIZE_DATALESS_FILES_ON))
        err = None
        if rc != 0:
            try:
                import ctypes
                en = ctypes.get_errno() if libc is None else 0
            except Exception:
                en = 0
            err = f"setiopolicy_np failed (rc={rc}{', errno ' + str(en) if en else ''})"
        after = int(lib.getiopolicy_np(T, scope))
        ok = rc == 0 and after == _IOPOL_MATERIALIZE_DATALESS_FILES_ON
        if not ok and not err:
            err = f"policy still {after} after setting ON"
    except Exception as e:
        before = after = None
        ok, err = False, f"{type(e).__name__}: {e}"
    if scope == _IOPOL_SCOPE_PROCESS:
        with DRIVE_MATERIALIZE_LOCK:
            DRIVE_MATERIALIZE.update(supported=True, enabled=ok, before=before, after=after,
                                     error=err, at=time.time())
    return ok


def is_drive_deadlock(e):
    """EDEADLK ("Resource deadlock avoided"; errno 11 on macOS) from a File Provider (Drive) path."""
    return isinstance(e, OSError) and getattr(e, "errno", None) == errno.EDEADLK


def _short_drive_folder(folder):
    """'Twitch/Originals' style name for messages (POSIX or Windows path, any OS)."""
    parts = [x for x in re.split(r"[\\/]+", str(folder or "")) if x]
    return "/".join(parts[-2:]) if parts else str(folder)


def drive_deadlock_message(dest):
    folder = os.path.dirname(str(dest))
    short = _short_drive_folder(folder)
    with DRIVE_MATERIALIZE_LOCK:
        on = bool(DRIVE_MATERIALIZE.get("enabled"))
    return (f"Google Drive on this Mac wouldn't let the helper write into “{short}” yet — macOS said "
            "“Resource deadlock avoided”, which means that Drive folder is online-only on this Mac and "
            "macOS didn't download it for a background app"
            + (f" (the helper already asked macOS to allow that and tried {DRIVE_DEADLOCK_RETRIES + 1} times)"
               if on else "")
            + f". Fix: open the {short} folder in Finder once (or right-click it → Make available offline "
            "in Google Drive). The helper tries again every 5 min and sends everything waiting.")


def _drive_deadlock_nudge(folder):
    """Re-apply the materialize policy and make macOS fetch the folder before the next try."""
    if sys.platform == "darwin" and not MAC_MATERIALIZE_ENV_OFF:
        try:
            mac_enable_dataless_materialization(_IOPOL_SCOPE_PROCESS)
            mac_enable_dataless_materialization(_IOPOL_SCOPE_THREAD)
        except Exception:
            pass
    folder = Path(folder)
    for d in (folder.parent, folder):
        try:
            os.listdir(d)
        except OSError:
            pass
    # (no `fileproviderctl materialize` — on a folder it could pull every big recording down to this Mac)


def drive_write_retry(fn, dest, sleep=None):
    """Run one Drive write; on EDEADLK fix + retry DRIVE_DEADLOCK_RETRIES more times, then explain."""
    sleep = time.sleep if sleep is None else sleep
    attempt = 0
    while True:
        try:
            out = fn()
        except OSError as e:
            if not is_drive_deadlock(e):
                raise
            now = time.time()
            folder = os.path.dirname(str(dest))
            with DRIVE_MATERIALIZE_LOCK:
                DRIVE_MATERIALIZE["deadlocks"] = int(DRIVE_MATERIALIZE.get("deadlocks") or 0) + 1
                DRIVE_MATERIALIZE["lastDeadlockAt"] = now
                DRIVE_MATERIALIZE["lastDeadlockFolder"] = folder
            if attempt >= DRIVE_DEADLOCK_RETRIES:
                with DRIVE_MATERIALIZE_LOCK:
                    DRIVE_MATERIALIZE["failed"] = int(DRIVE_MATERIALIZE.get("failed") or 0) + 1
                    DRIVE_MATERIALIZE["lastFailedAt"] = now
                log(f"drive write {os.path.basename(str(dest))}: still 'Resource deadlock avoided' after "
                    f"{attempt + 1} tries — {folder} is online-only on this Mac")
                raise DriveDeadlockError(drive_deadlock_message(dest)) from e
            attempt += 1
            log(f"drive write {os.path.basename(str(dest))}: 'Resource deadlock avoided' (online-only Drive "
                f"folder) — asking macOS to download it, retry {attempt}/{DRIVE_DEADLOCK_RETRIES}")
            try:
                _drive_deadlock_nudge(folder)
            except Exception:
                pass
            sleep(DRIVE_DEADLOCK_WAIT_SECS * attempt)
            continue
        if attempt:
            with DRIVE_MATERIALIZE_LOCK:
                DRIVE_MATERIALIZE["recovered"] = int(DRIVE_MATERIALIZE.get("recovered") or 0) + 1
            log(f"drive write {os.path.basename(str(dest))}: worked after the online-only folder fix "
                f"(try {attempt + 1})")
        return out


def drive_materialize_snapshot():
    with DRIVE_MATERIALIZE_LOCK:
        d = dict(DRIVE_MATERIALIZE)
    for k in ("at", "lastDeadlockAt", "lastFailedAt"):
        d[k] = _iso_local(d.get(k)) if d.get(k) else None
    return d


def drive_materialize_status_line(m):
    """Status-file line (Mac only; None when nothing worth saying)."""
    if not m:
        return None
    n = int(m.get("deadlocks") or 0)
    if m.get("supported") is not True:
        if not n:
            return None  # Windows / Linux (or not set yet): nothing to say
        line = "Drive writes"
    elif m.get("enabled"):
        line = "Mac online-only Drive folders: helper allowed to download them (v6.68)"
    else:
        line = "Mac online-only Drive folders: NOT allowed — " + (m.get("error") or "unknown")
    if n:
        line += (f"; 'Resource deadlock avoided' {n}× ({int(m.get('recovered') or 0)} fixed by retry, "
                 f"{int(m.get('failed') or 0)} still failed), last {m.get('lastDeadlockAt')} in "
                 f"{_short_drive_folder(m.get('lastDeadlockFolder'))}")
    return line


def drive_permission_message():
    """macOS privacy (TCC) blocks background apps from File Provider folders until allowed."""
    exe = os.path.realpath(sys.executable or "python3")
    if os.name == "nt":  # v6.38
        return ("Windows refused access to the Google Drive folder (permission denied). Make sure Google "
                "Drive for Desktop is running and signed in, the target folder is not read-only, and no "
                "file with the same name is open — the helper retries every 5 min.")
    try:  # v6.56: name every path macOS may check (framework Python re-launches Python.app)
        paths = fda_paths()
        exe = paths[0]
        also = (f" (if it stays blocked, also add {paths[1]})" if len(paths) > 1 else "")
    except Exception:
        also = ""
    try:  # v6.60: launchd runs the /usr/bin/python3 shim → FDA can't apply; helper repairs it itself
        lp = launcher_snapshot()
        if lp.get("shim") or lp.get("repaired"):
            return ("macOS is blocking the helper from Google Drive (Operation not permitted). The helper's "
                    f"login item started it through {lp.get('plistProgram')} (Apple's python3 shim), which "
                    "Full Disk Access can't cover — the helper will repair this itself and relaunch when idle "
                    f"(or restart the helper). If it stays blocked, add {exe} under Full Disk Access{also}.")
    except Exception:
        pass
    return ("macOS is blocking the helper from Google Drive (Operation not permitted — Full Disk Access). "
            "Open System Settings → Privacy & Security → Full Disk Access, press +, add "
            f"{exe} (⌘⇧G to type the path){also} and turn it on — the helper re-checks every minute "
            "and sends everything waiting on its own.")


def _my_drive_dir(root):
    for sc in root.get("shortcuts") or []:
        if sc.get("label") == "My Drive":
            return sc["path"]
    return root["path"]


def resolve_delivery_target(roots=None, create=False):
    """Configured target, else an existing My Drive folder named like the recordings
    folder ("Twitch", "TwitchRecordings", …), else My Drive/Twitch Recordings/Music only."""
    if roots is None:
        roots = detect_drive_roots()
    if not roots:
        return None, "auto", "Google Drive for Desktop not found"
    with PIPELINE_LOCK:
        configured = PIPELINE.get("target") or ""
    if configured:
        real, _root, err = validate_drive_path(configured, roots)
        if err:
            return None, "configured", f"target folder: {err}"
        if create:
            os.makedirs(real, exist_ok=True)
        return real, "configured", None
    for r in roots:
        md = _my_drive_dir(r)
        try:
            for entry in sorted(os.scandir(md), key=lambda e: e.name.lower()):
                if entry.name.lower() in AUTO_TARGET_NAMES and entry.is_dir(follow_symlinks=True):
                    real = os.path.realpath(entry.path)
                    if any(_path_within(real, rr["path"]) for rr in roots):
                        return real, "auto", None
        except PermissionError:
            return None, "auto", drive_permission_message()
        except OSError:
            continue
    target = os.path.join(_my_drive_dir(roots[0]), *DEFAULT_TARGET_REL)
    if create:
        os.makedirs(target, exist_ok=True)
        target = os.path.realpath(target)
        if not any(_path_within(target, rr["path"]) for rr in roots):
            return None, "auto", "default target escapes Google Drive"
    return target, "auto-default", None


def _delivery_update(base, **kw):
    with PIPELINE_LOCK:
        d = PIPELINE["deliveries"].get(base)
        if d is None:
            return None
        d.update(kw)
        d["updatedAt"] = time.time()
        snap = dict(d)
    _pipeline_save()
    if "status" in kw:
        _sync_jobs_with_delivery(base, snap)
    return snap


def _sync_jobs_with_delivery(base, snap):
    """Keep finished pipeline/split job text in step with the delivery state (waiting → sent)."""
    n = len(snap.get("parts") or [])
    pl = "s" if n != 1 else ""
    st = snap.get("status")
    if st == "sent":
        msg = f"Sent to Drive ({n} part{pl})"
        if snap.get("localPartsCleared"):
            msg += " · local parts cleared"
    elif st == "error":
        msg = f"{n} parts ready — Drive send failed: {snap.get('error')}"
    elif st == "waiting":
        msg = f"Waiting for Drive ({n} part{pl} ready)"
        if (snap.get("fastDeferSince") or snap.get("priorityDeferSince")) and snap.get("note"):  # v6.74 / v6.81
            msg = snap.get("note")
    elif st == "covered":  # v6.50
        msg = snap.get("note") or "Already in Drive from another computer — skipped the duplicate"
    else:
        return
    with MUSIC_JOBS_LOCK:
        for job in MUSIC_JOBS.values():
            if job.get("base") == base and job.get("status") == "done" and job.get("source") in ("pipeline", "split"):
                job["progress"] = msg
                job["deliveryStatus"] = st


def _safe_drive_parts_base(base):
    """Return a single path-safe folder name under DRIVE_PARTS_DIR, or None."""
    if not base or not isinstance(base, str):
        return None
    b = base.strip()
    if not b or b in (".", "..") or chr(0) in b:
        return None
    if "/" in b or "\\" in b:
        return None
    if os.path.basename(b) != b:
        return None
    return b


def clear_local_drive_parts(base):
    """Remove ~/TwitchRecordings/Drive parts/<base>/ after a successful send (or on delete).

    Path-safe: only under DRIVE_PARTS_DIR, no traversal. Tolerates missing files.
    Never touches the full -music.ogg in REC_DIR. Returns bytes freed.
    """
    b = _safe_drive_parts_base(base)
    if not b:
        return 0
    try:
        parts_root = DRIVE_PARTS_DIR.resolve()
        target = (DRIVE_PARTS_DIR / b).resolve()
    except OSError:
        return 0
    try:
        target.relative_to(parts_root)
    except ValueError:
        log(f"drive parts clear refused (escape): base={b!r}")
        return 0
    if target == parts_root:
        return 0
    try:
        if not target.exists() or not target.is_dir():
            return 0
    except OSError:
        return 0
    bytes_freed = 0
    try:
        for dirpath, _dirnames, filenames in os.walk(str(target)):
            for fn in filenames:
                fp = Path(dirpath) / fn
                try:
                    bytes_freed += max(0, int(fp.stat().st_size))
                except OSError:
                    pass
        shutil.rmtree(str(target), ignore_errors=True)
        log(f"drive parts cleared base={b} freed={bytes_freed} bytes")
    except Exception as e:
        log(f"drive parts clear failed base={b}: {e}")
    return max(0, int(bytes_freed))


def clear_sent_local_drive_parts_backfill():
    """v6.37 startup: drop leftover Drive parts/<base>/ for deliveries already status=sent."""
    with PIPELINE_LOCK:
        bases = [
            b for b, d in PIPELINE["deliveries"].items()
            if isinstance(d, dict) and d.get("status") == "sent" and not d.get("localPartsCleared")
        ]
    if not bases:
        return
    total = 0
    for base in bases:
        freed = clear_local_drive_parts(base)
        total += freed
        _delivery_update(base, localPartsCleared=True, partsDir=None)
    log(f"drive parts sent-backfill: {len(bases)} delivery(ies), freed={total} bytes")


def remove_drive_parts_for_delete(base):
    """Clear Drive parts/<base>/ and update delivery state so UI does not claim parts ready.

    Waiting/error deliveries are dropped (parts gone — retry would need Re-split).
    Sent deliveries keep their history badge with localPartsCleared.
    Returns bytes freed.
    """
    b = _safe_drive_parts_base(base)
    if not b:
        return 0
    freed = clear_local_drive_parts(b)
    with PIPELINE_LOCK:
        d = PIPELINE["deliveries"].get(b)
        if d is not None:
            st = d.get("status")
            if st == "sent":
                d["localPartsCleared"] = True
                d["partsDir"] = None
                d["updatedAt"] = time.time()
            else:
                # waiting / error / anything else — parts no longer on disk
                PIPELINE["deliveries"].pop(b, None)
    _pipeline_save()
    return freed


def register_delivery(base, music_name, parts_dir, names, part_secs, source, voice_quality=None):
    sizes = []
    for nm in names:
        try:
            sizes.append(os.stat(Path(parts_dir) / nm).st_size)
        except OSError:
            sizes.append(0)
    now = time.time()
    with PIPELINE_LOCK:
        PIPELINE["deliveries"][base] = {
            "base": base, "musicName": music_name, "partsDir": str(parts_dir),
            "parts": list(names), "sizes": sizes, "partSecs": round(part_secs, 1),
            "status": "waiting", "target": None, "sentAt": None, "error": None,
            "source": source, "createdAt": now, "updatedAt": now, "lastAttempt": 0,
            "localPartsCleared": False,  # v6.37
            "voiceQuality": voice_quality,  # v6.74: fast | better | talkonly (None = unknown)
        }
        # keep the state file small
        if len(PIPELINE["deliveries"]) > 300:
            old = sorted(PIPELINE["deliveries"].values(), key=lambda d: d.get("updatedAt") or 0)
            for d in old[: len(old) - 300]:
                PIPELINE["deliveries"].pop(d.get("base"), None)
    _pipeline_save()


def deliver_one(base):
    """Copy one base's parts into the Drive target. Returns the delivery snapshot."""
    with PIPELINE_LOCK:
        d = PIPELINE["deliveries"].get(base)
        if not d:
            return None
        d = dict(d)
    # v6.37: already sent (local parts may already be cleared) — do not re-copy
    # v6.50: covered = another computer already put this stream in Drive
    if d.get("status") in ("sent", "covered"):
        return d
    roots = detect_drive_roots()
    if not roots:
        return _delivery_update(base, status="waiting", error=None, lastAttempt=time.time(),
                                note="Waiting for Drive (Drive for Desktop not found)")
    try:
        target, _kind, err = resolve_delivery_target(roots, create=True)
    except PermissionError:
        target, err = None, drive_permission_message()
    except OSError as e:
        target, err = None, f"cannot create target folder: {e}"
    if err or not target:
        return _delivery_update(base, status="error", error=err or "no target", lastAttempt=time.time())
    # v6.50: one copy per stream across computers (manual Split for Drive always sends)
    one_copy = one_copy_enabled()
    cov_user, cov_start = parse_recording_stamp(base)
    cov_dur = float(d.get("partSecs") or 0) * len(d.get("parts") or [])
    my_q = d.get("voiceQuality")  # v6.74
    if one_copy and d.get("source") == "stream":
        kind, doc = find_other_copy(target, cov_user, cov_start, cov_dur, my_quality=my_q)
        if kind == "sent":
            if d.get("fastDeferSince"):
                QUALITY_ONE_COPY_STATS["coveredAfterDefer"] += 1
            return mark_delivery_covered(base, doc, target)
        if kind == "sending":
            return _delivery_update(
                base, status="waiting", error=None, target=target, lastAttempt=time.time(),
                note=(f"{doc.get('computer') or 'Another computer'} is sending this stream to Drive right now — "
                      "checking again in a minute (this computer sends its own parts if that doesn't finish)"))
        # v6.74: a Fast (no Demucs) set waits while a computer with Demucs makes the All voices one
        if my_q == "fast" and FAST_DEFER_SECS > 0 and quality_one_copy_enabled():
            now_q = time.time()
            peer = better_peer_for(target, cov_user, cov_start, cov_dur, now=now_q)
            since = float(d.get("fastDeferSince") or 0)
            if peer and (not since or now_q - since < FAST_DEFER_SECS):
                if not since:
                    since = now_q
                    QUALITY_ONE_COPY_STATS["deferred"] += 1
                    log(f"one-copy quality: {base} is Fast (no Demucs here) — holding it while {peer} "
                        f"makes All voices parts (up to {FAST_DEFER_SECS / 60:.0f} min)")
                left = max(0.0, FAST_DEFER_SECS - (now_q - since))
                return _delivery_update(
                    base, status="waiting", error=None, target=target, lastAttempt=now_q, fastDeferSince=since,
                    fastDeferPeer=peer,
                    note=(f"Fast copy (no Demucs on this computer) — waiting for {peer} to send its All voices "
                          f"parts; sends this one if that hasn't happened in {left / 60:.0f} min"))
            if since:
                QUALITY_ONE_COPY_STATS["sentAfterDefer"] += 1
                log(f"one-copy quality: {base} sending the Fast copy after all "
                    f"({'hold ran out' if peer else 'no computer with Demucs is still on it'})")
        # v6.81: same-or-better quality, strictly higher send priority — hold the send the way
        # Fast holds for All voices. Unset priorities never take this branch.
        if my_q and _voice_rank(my_q):
            now_p = time.time()
            pp = higher_priority_part_peer(target, cov_user, cov_start, cov_dur, my_q, now=now_p)
            since_p = float(d.get("priorityDeferSince") or 0)
            action, pname, lim, left = priority_peer_decision(pp, (now_p - since_p) if since_p else 0)
            if action == "wait":
                if not since_p:
                    since_p = now_p
                    log(f"priority: {base} holding its parts for {pname} (higher send priority, "
                        f"up to {lim / 60:.0f} min)")
                how = "it is removing voice" if pp and pp[1] else "it is online and has this stream"
                return _delivery_update(
                    base, status="waiting", error=None, target=target, lastAttempt=now_p,
                    priorityDeferSince=since_p, priorityDeferPeer=pname,
                    note=(f"Higher send priority: waiting for {pname} to send this stream's parts "
                          f"({how}); this computer sends in {max(1, round(left / 60))} min if that doesn't happen"))
            if since_p:
                log(f"priority: {base} sending its parts "
                    f"({'hold ran out' if pname else 'the higher-priority computer is no longer on this stream'})")
    _delivery_update(base, status="sending", error=None, target=target, lastAttempt=time.time(), note=None)
    if one_copy:
        write_sent_manifest(target, base, "sending", duration=cov_dur, user=cov_user, start=cov_start, quality=my_q)
    DELIVERY_STATE["busy"] = True
    DELIVERY_STATE["base"] = base
    placed = []
    try:
        try:
            local_names = list(d.get("parts") or [])
            # v6.67: another broadcast the same day already owns these short names → " (2)"…
            lsizes = []
            for nm in local_names:
                try:
                    lsizes.append(int((Path(d["partsDir"]) / nm).stat().st_size))
                except (OSError, TypeError, KeyError):
                    lsizes.append(0)
            dnames = drive_part_names(target, base, local_names, user=cov_user, start=cov_start,
                                      duration=cov_dur, sizes=lsizes)
            if dnames != local_names:
                _delivery_update(base, driveNames=dnames)
                log(f"drive delivery base={base}: another broadcast that day has {local_names[0]!r} — "
                    f"sending as {dnames[0]!r}…")
            upgrade = set()
            if one_copy and d.get("source") == "stream":  # v6.74: replace another computer's Fast set
                upgrade = fast_parts_to_upgrade(target, base, my_q, dnames, cov_user, cov_start, cov_dur)
                if upgrade:
                    QUALITY_ONE_COPY_STATS["upgraded"] += 1
                    log(f"one-copy quality: {base} replacing another computer's Fast parts in Drive "
                        f"with these {my_q} parts ({len(upgrade)} files)")
            for nm, dnm in zip(local_names, dnames):
                src = Path(d["partsDir"]) / nm
                if not src.is_file():
                    raise RuntimeError(f"local part missing ({nm}) — use Split for Drive again")
                # v6.38: same name+size already in Drive → skip; different size → <name>-<Computer>
                # (a manual Re-split from this computer may replace its own earlier parts)
                dest, _act = place_in_drive(src, Path(target), dnm, allow_replace=(d.get("source") == "manual"),
                                            force_replace=(dnm.lower() in upgrade))
                try:
                    placed.append({"name": Path(dest).name, "size": int(src.stat().st_size)})
                except OSError:
                    placed.append({"name": Path(dest).name, "size": -1})
        except Exception as e:
            log(f"drive delivery error base={base}: {e}")
            msg = drive_permission_message() if isinstance(e, PermissionError) else (str(e) or type(e).__name__)
            if one_copy:  # v6.50: drop our "sending" claim so other computers don't wait on it
                write_sent_manifest(target, base, "error", parts=placed, duration=cov_dur, user=cov_user, start=cov_start,
                                    quality=my_q)
            return _delivery_update(base, status="error", error=msg)
        # Every part is in Drive. Mark sent first so a crash mid-clear does not leave status=waiting
        # with missing parts; v6.51: nothing after this point may turn a finished send into "error".
        snap = _delivery_update(base, status="sent", sentAt=time.time(), target=target, error=None)
        try:
            if one_copy:  # v6.50: tell the other computers this stream is in Drive
                write_sent_manifest(target, base, "sent", parts=placed, duration=cov_dur, user=cov_user, start=cov_start,
                                    quality=my_q)
            log(f"drive delivery sent base={base} parts={len(d.get('parts') or [])} → {target}")
            # v6.37: free local Drive parts after successful send (full -music.ogg kept)
            freed = clear_local_drive_parts(base)
            snap = _delivery_update(
                base, status="sent", localPartsCleared=True, partsDir=None,
            ) or snap
            if freed:
                log(f"drive parts post-send cleared base={base} freed={freed} bytes")
        except Exception as e:
            log(f"drive delivery base={base}: sent, but tidy-up after the send failed: {e}")
        return snap
    finally:
        DELIVERY_STATE["busy"] = False
        DELIVERY_STATE["base"] = None


def cleanup_drive_target_partials(target, reason="tick"):
    """Remove stale .{name}.partial-{hex} temps under the Auto-send Drive target
    and its Originals/ subfolder (one level each — not the whole Drive tree).

    Age rule: delete if mtime older than ~1 hour (match local REC_DIR cleanup).
    When delivery is not busy, also delete leftovers older than ~5 minutes.
    Never delete a partial that could belong to an in-flight atomic_copy.
    PermissionError/OSError (e.g. macOS FDA) are soft — log and continue.
    """
    removed = 0
    freed = 0
    if not target:
        return removed, freed
    root = Path(target)
    dirs = [root]
    try:
        originals = root / ORIGINALS_SUBDIR
        if originals.is_dir():
            dirs.append(originals)
        status_dir = root / STATUS_SUBDIR  # v6.41
        if status_dir.is_dir():
            dirs.append(status_dir)
            sent_dir = status_dir / SENT_MANIFEST_SUBDIR  # v6.50
            if sent_dir.is_dir():
                dirs.append(sent_dir)
    except OSError as e:
        log(f"drive target partial cleanup ({reason}): Originals check skipped: {e}")
    now = time.time()
    busy = bool(DELIVERY_STATE.get("busy"))
    min_age = DRIVE_PARTIAL_STALE_SECS if busy else DRIVE_PARTIAL_IDLE_SECS
    for d in dirs:
        try:
            for p in d.glob(".*.partial-*"):
                try:
                    if not p.is_file():
                        continue
                    st = p.stat()
                    age = now - float(st.st_mtime)
                    if age < min_age:
                        continue
                    sz = int(st.st_size)
                    p.unlink()
                    removed += 1
                    freed += sz
                except (PermissionError, OSError) as e:
                    log(f"drive target partial cleanup ({reason}): skip {p.name}: {e}")
                    continue
        except (PermissionError, OSError) as e:
            log(f"drive target partial cleanup ({reason}): scan {d}: {e}")
            continue
    if removed:
        log(f"drive target partial cleanup ({reason}): {removed} items, {freed} bytes")
    return removed, freed


def maybe_cleanup_drive_target_partials(reason="tick"):
    """Resolve Auto-send target (no create) and sweep stale .partial-* temps."""
    try:
        roots = detect_drive_roots()
        if not roots:
            return 0, 0
        target, _kind, err = resolve_delivery_target(roots, create=False)
        if err or not target:
            return 0, 0
        return cleanup_drive_target_partials(target, reason=reason)
    except (PermissionError, OSError) as e:
        log(f"drive target partial cleanup ({reason}) skipped: {e}")
        return 0, 0
    except Exception as e:
        log(f"drive target partial cleanup ({reason}) skipped: {e}")
        return 0, 0


def delivery_loop():
    """Deliver waiting parts whenever Drive for Desktop is (or becomes) available."""
    while True:
        DELIVERY_WAKE.wait(DELIVERY_POLL_SECS)
        DELIVERY_WAKE.clear()
        try:
            # v6.39: sweep stale Drive .partial-* under delivery target (+ Originals/)
            maybe_cleanup_drive_target_partials(reason="tick")
            forced = set(DELIVERY_STATE["force"])
            DELIVERY_STATE["force"].clear()
            now = time.time()
            # v6.38: originals first (they are queued before Demucs starts)
            orig_todo = originals_due(forced, now)
            if orig_todo:
                if not detect_drive_roots():
                    for name in orig_todo:
                        _orig_update(name, status="waiting", lastAttempt=now,
                                     note="Waiting for Drive (Drive for Desktop not found)")
                else:
                    for name in orig_todo:
                        deliver_original(name)
            with PIPELINE_LOCK:
                todo = []
                for base, d in PIPELINE["deliveries"].items():
                    st = d.get("status")
                    if st == "waiting" or base in forced or "*" in forced and st in ("waiting", "error"):
                        todo.append(base)
                    elif st == "error" and now - float(d.get("lastAttempt") or 0) > DELIVERY_ERROR_RETRY_SECS:
                        todo.append(base)
            if not todo:
                continue
            if not detect_drive_roots():
                for base in todo:
                    if base in forced:
                        _delivery_update(base, status="waiting", note="Waiting for Drive (Drive for Desktop not found)",
                                         lastAttempt=now)
                continue
            for base in todo:
                deliver_one(base)
        except Exception as e:
            log(f"delivery loop error: {e}")


def request_delivery(base=None):
    DELIVERY_STATE["force"].add(base or "*")
    DELIVERY_WAKE.set()


def deliveries_snapshot(limit=60):
    with PIPELINE_LOCK:
        items = sorted(PIPELINE["deliveries"].values(), key=lambda d: d.get("updatedAt") or 0, reverse=True)
        out = []
        for d in items[:limit]:
            out.append({k: d.get(k) for k in (
                "base", "musicName", "parts", "sizes", "partSecs", "status", "target",
                "sentAt", "error", "note", "source", "createdAt", "updatedAt",
                "localPartsCleared", "coveredBy", "driveNames")})
    return out


def pipeline_status_payload():
    roots = detect_drive_roots()
    target, kind, err = resolve_delivery_target(roots, create=False) if roots else (None, "auto", "Google Drive for Desktop not found")
    with PIPELINE_LOCK:
        prefs = {"enabled": PIPELINE["enabled"], "users": dict(PIPELINE["users"]), "target": PIPELINE["target"],
                 "origEnabled": bool(PIPELINE.get("origEnabled", True)),
                 "origUsers": dict(PIPELINE.get("origUsers") or {}),
                 "statusToDrive": PIPELINE.get("statusToDrive", True) is not False,
                 "autoUpdate": PIPELINE.get("autoUpdate", True) is not False,  # v6.43
                 "voiceQuality": _norm_voice_quality(PIPELINE.get("voiceQuality")) or "auto",  # v6.45/v6.69
                 "userVoiceQuality": dict(PIPELINE.get("userVoiceQuality") or {}),  # v6.69
                 "oneCopy": PIPELINE.get("oneCopy", True) is not False,  # v6.50
                 "sendPriority": send_priority_setting()}  # v6.81: null when unset
    return {
        "ok": True, "driveFound": bool(roots), "prefs": prefs,
        "resolvedTarget": target, "targetKind": kind, "targetError": err,
        "defaultTargetHint": 'a My Drive folder named "Twitch" (or TwitchRecordings) if present, else My Drive/Twitch Recordings/Music only',
        "partTargetBytes": PART_TARGET_BYTES, "partMaxBytes": PART_MAX_BYTES, "partMinSecs": PART_MIN_SECS,
        "deliveries": deliveries_snapshot(200),
        "originals": originals_snapshot(200),  # v6.38
        "originalsFolder": (os.path.join(target, ORIGINALS_SUBDIR) if target else None),
        "computer": computer_name(),
        "statusFile": status_file_snapshot(),  # v6.41
        "voiceQuality": voice_quality_snapshot(),  # v6.45
        "oneCopy": one_copy_enabled(),  # v6.50
        "voiceFailures": voice_failures_snapshot(50),  # v6.78
        "missingParts": missing_parts_snapshot(),  # v6.79
    }


def api_pipeline_prefs(body):
    body = body if isinstance(body, dict) else {}
    new_priority = None
    set_priority = False
    if "sendPriority" in body:  # v6.81: validate before any other pref is applied
        try:
            new_priority = _coerce_send_priority(body.get("sendPriority"), strict=True)
        except ValueError as e:
            return {"ok": False, "error": str(e)}, 400
        set_priority = True
    changed = False
    with PIPELINE_LOCK:
        if "enabled" in body:
            PIPELINE["enabled"] = bool(body.get("enabled"))
            changed = True
        users = body.get("users")
        if isinstance(users, dict):
            for k, v in users.items():
                u = safe_username(k)
                if u:
                    PIPELINE["users"][u] = bool(v)
                    changed = True
        if "origEnabled" in body:  # v6.38
            PIPELINE["origEnabled"] = bool(body.get("origEnabled"))
            changed = True
        if "keepAwake" in body:  # v6.40
            PIPELINE["keepAwake"] = bool(body.get("keepAwake"))
            changed = True
            KEEP_AWAKE_WAKE.set()
        if "keepAwakeArmed" in body:  # v6.40
            PIPELINE["keepAwakeArmed"] = bool(body.get("keepAwakeArmed"))
            changed = True
            KEEP_AWAKE_WAKE.set()
        if "keepAwakeSchedule" in body:  # v6.52
            PIPELINE["keepAwakeSchedule"] = bool(body.get("keepAwakeSchedule"))
            changed = True
            KEEP_AWAKE_WAKE.set()
        if "statusToDrive" in body:  # v6.41
            PIPELINE["statusToDrive"] = bool(body.get("statusToDrive"))
            changed = True
            STATUS_FILE_WAKE.set()
        if "voiceQuality" in body:  # v6.45 / v6.69 talkonly
            vq = _norm_voice_quality(body.get("voiceQuality"))
            if vq and PIPELINE.get("voiceQuality") != vq:
                log(f"voice quality pref: {vq}")
            if vq:
                PIPELINE["voiceQuality"] = vq
                changed = True
        uvq = body.get("userVoiceQuality")  # v6.69
        if isinstance(uvq, dict):
            cur = PIPELINE.setdefault("userVoiceQuality", {})
            for k, v in uvq.items():
                u = safe_username(k)
                q = _norm_voice_quality(v) if v not in (None, "", False) else None
                if not u:
                    continue
                if q is None:
                    if u in cur:
                        del cur[u]
                        changed = True
                elif cur.get(u) != q:
                    cur[u] = q
                    changed = True
                    log(f"voice quality override {u}={q}")
        if "autoUpdate" in body:  # v6.43
            on = bool(body.get("autoUpdate"))
            if PIPELINE.get("autoUpdate", True) is not on:
                log(f"auto-update pref: {'on' if on else 'off'}")
                AUTO_UPDATE_WAKE.set()
                STATUS_FILE_WAKE.set()
            PIPELINE["autoUpdate"] = on
            changed = True
        if "streamlinkUpdate" in body:  # v6.55
            on = bool(body.get("streamlinkUpdate"))
            if PIPELINE.get("streamlinkUpdate", True) is not on:
                log(f"streamlink update pref: {'on' if on else 'off'}")
                SL_UPDATE_WAKE.set()
                STATUS_FILE_WAKE.set()
            PIPELINE["streamlinkUpdate"] = on
            changed = True
        if "oneCopy" in body:  # v6.50: only one computer sends each stream to Drive
            on = bool(body.get("oneCopy"))
            if PIPELINE.get("oneCopy", True) is not on:
                log(f"one-copy pref: {'on' if on else 'off'}")
                STATUS_FILE_WAKE.set()
            PIPELINE["oneCopy"] = on
            changed = True
        if set_priority:  # v6.81
            if PIPELINE.get("sendPriority") != new_priority:
                log(f"send priority: {new_priority if new_priority is not None else 'not set'}")
                STATUS_FILE_WAKE.set()
            PIPELINE["sendPriority"] = new_priority
            changed = True
        if "soloWatch" in body:  # v6.49: keep watching when page closed
            # Persist on SOLO_WATCH (dedicated file); also mirror into PIPELINE for status dumps
            on = bool(body.get("soloWatch"))
            PIPELINE["soloWatch"] = on
            changed = True
            try:
                solo_watch_set_enabled(on, save=True)
            except Exception as e:
                log(f"solo watch pref failed: {e}")
        ousers = body.get("origUsers")
        if isinstance(ousers, dict):
            for k, v in ousers.items():
                u = safe_username(k)
                if u:
                    PIPELINE.setdefault("origUsers", {})[u] = bool(v)
                    changed = True
    if "target" in body:
        t = body.get("target") or ""
        if t:
            real, _root, err = validate_drive_path(str(t))
            if err:
                return {"ok": False, "error": f"target folder: {err}"}, 400
            if not os.path.isdir(real):
                return {"ok": False, "error": "target folder not found"}, 404
            t = real
        with PIPELINE_LOCK:
            PIPELINE["target"] = t
        changed = True
        request_delivery(None)
    if changed:
        _pipeline_save()
    return pipeline_status_payload(), 200


def _pipeline_progress(job_id):
    def progress(msg, pct=None):
        if pct is not None:
            _set_music_job(job_id, progress=msg, progressPct=pct)
        else:
            _set_music_job(job_id, progress=msg)
    return progress


def _split_and_deliver(job_id, music_path, source, progress, pct=95):
    _set_music_job(job_id, phase="split")
    progress("Splitting for Drive…", pct)
    parts_dir, names, part_secs = split_music_for_drive(job_id, music_path, progress)
    base = music_base_stem(Path(music_path).name)
    register_delivery(base, Path(music_path).name, parts_dir, names, part_secs, source,
                      voice_quality=_job_get(job_id, "quality"))  # v6.74
    _set_music_job(job_id, phase="deliver", base=base, partsCount=len(names), partSecs=round(part_secs, 1),
                   outputPath=str(Path(parts_dir) / names[0]))
    progress(f"{len(names)} parts ready — sending to Drive…", 99)
    snap = deliver_one(base) or {}
    st = snap.get("status")
    if st == "sent":
        msg = f"Sent to Drive ({len(names)} part{'s' if len(names) != 1 else ''})"
        if snap.get("localPartsCleared"):
            msg += " · local parts cleared"
    elif st == "error":
        msg = f"{len(names)} parts ready — Drive send failed: {snap.get('error')}"
    elif st == "covered":  # v6.50
        msg = snap.get("note") or "Already in Drive from another computer — skipped the duplicate"
    elif (snap.get("fastDeferSince") or snap.get("priorityDeferSince")) and snap.get("note"):  # v6.74 / v6.81
        msg = snap.get("note")
    else:
        msg = f"Waiting for Drive ({len(names)} part{'s' if len(names) != 1 else ''} ready)"
    return base, names, part_secs, st, msg


def _pipeline_attempt(job_id):
    """One try at original-wait → voice removal → encode → split → Drive. Raises on failure
    (v6.61: pipeline_worker decides whether to try again)."""
    work = None
    slot_held = False
    progress = _pipeline_progress(job_id)
    segs = list(_job_get(job_id, "segments") or [])
    redo = bool(_job_get(job_id, "redo"))
    try:
        _check_cancel(job_id)
        paths = []
        for s in segs:
            p = REC_DIR / s
            try:
                if p.is_file() and p.stat().st_size > SCRUB_MAX_BYTES:
                    paths.append(p)
            except OSError:
                continue
        if not paths:
            raise RuntimeError("no finished segments on disk")
        wait_for_originals(job_id, [p.name for p in paths], progress)  # v6.38: original → Drive first
        existing = find_existing_sibling(paths[0].name, "music") if len(paths) == 1 else None
        made = _job_get(job_id, "musicMade")  # v6.61: an earlier try already finished voice removal
        if made and (REC_DIR / basename_of(made)).is_file():
            music_path = REC_DIR / basename_of(made)
            _set_music_job(job_id, status="running", info="reused the -music file from the earlier try")
        elif existing and not redo:
            music_path = existing
            _set_music_job(job_id, status="running", info="reused existing -music file")
        else:
            infos = [probe_media(p) for p in paths]
            total = sum(float(i["duration"] or 0) for i in infos)
            lead = detect_leading_silence(paths[0])
            note = f"{len(paths)} segment{'s' if len(paths) != 1 else ''}, {total / 60:.1f} min"
            if lead >= 1.0:
                note += f" · leading silence {lead:.0f}s (info only)"
            _set_music_job(job_id, info=note, duration=total)
            # v6.50: another computer already sent this stream's parts → skip hours of voice removal
            cov = one_copy_precheck(_job_get(job_id, "username"), paths[0].name, total,
                                    quality=(_job_get(job_id, "quality")
                                             or resolve_voice_quality(None, username=_job_get(job_id, "username"))[0]))
            if cov:
                _finish_covered_pipeline(job_id, segs, paths[0].name, cov[0], cov[1])
                return
            # Disk-low pause (Auto): wait while under diskWarn instead of starting demucs.
            paused = False
            while disk_status().get("diskWarn"):
                if not paused:
                    log(f"pipeline job={job_id}: paused — disk low")
                    paused = True
                _set_music_job(job_id, status="queued", progress="Paused — disk low (<2 GB free); waiting for space…")
                _check_cancel(job_id)
                time.sleep(5)
            quality = _job_get(job_id, "quality") or resolve_voice_quality(None)[0] or "better"  # v6.45
            _set_music_job(job_id, status="queued", phase="wait", progress=voice_wait_msg(quality))
            # v6.81: don't start Demucs while a higher-priority computer that has this stream is on it
            cov = _wait_priority_demucs(job_id, _job_get(job_id, "username"), paths[0].name,
                                        total, quality, progress)
            if cov:
                _finish_covered_pipeline(job_id, segs, paths[0].name, cov[0], cov[1])
                return
            _set_music_job(job_id, status="queued", phase="wait", progress=voice_wait_msg(quality))
            while True:
                _check_cancel(job_id)
                if DEMUCS_SLOTS.acquire(timeout=0.5):
                    slot_held = True
                    break
            _check_cancel(job_id)
            _set_music_job(job_id, status="running", phase="demucs" if quality != "fast" else "fast")
            work = Path(tempfile.mkdtemp(prefix="music-only-", dir=str(REC_DIR)))
            _register_work_path(work)
            parts = voice_removed_parts(job_id, paths, work, total, progress, quality, pct_lo=5.0, pct_hi=85.0,
                                        streamer=_job_get(job_id, "username"))
            _set_music_job(job_id, phase="encode")
            tmp_out = encode_joined_ogg(job_id, parts, work / "out.ogg", total, progress,
                                        pct_lo=85.0, pct_hi=94.0, codec_args=MUSIC_OGG_ARGS)
            if redo and len(paths) == 1:
                delete_music_siblings(paths[0].name)
            dest = _unique_music_dest(paths[0].name)
            atomic_publish(tmp_out, dest)
            music_path = dest
            _set_music_job(job_id, outputName=dest.name, musicMade=dest.name,  # v6.61
                           outputUrl="/api/download/" + urllib.parse.quote(dest.name))
            _pending_job_note(segs[0], musicMade=dest.name)
            # Free the demucs slot before split/delivery so the next job can start.
            DEMUCS_SLOTS.release()
            slot_held = False
            shutil.rmtree(work, ignore_errors=True)
            _unregister_work_path(work)
            work = None
        _set_music_job(job_id, outputName=Path(music_path).name,
                       outputUrl="/api/download/" + urllib.parse.quote(Path(music_path).name))
        base, names, part_secs, st, msg = _split_and_deliver(job_id, music_path, "stream", progress)
        tries = int(_job_get(job_id, "autoRetries") or 0)
        if tries:
            msg += f" (worked on automatic try {tries + 1})"
            with PIPELINE_LOCK:
                PIPELINE_RETRY_STATS["recovered"] = int(PIPELINE_RETRY_STATS.get("recovered") or 0) + 1
        _set_music_job(job_id, status="done", phase="done", progress=msg, progressPct=100,
                       deliveryStatus=st, error=None, finishedAt=time.time(), retryAt=None)
        log(f"pipeline done job={job_id} music={Path(music_path).name} parts={len(names)} delivery={st}")
        resolve_voice_failure(segs[0] if segs else None,  # v6.78
                              "fast" if _job_get(job_id, "fastFallback") else "done")
    finally:
        if slot_held:
            try:
                DEMUCS_SLOTS.release()
            except Exception:
                pass
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)
            _unregister_work_path(work)


# ─── v6.61: AFTER-STREAM VOICE REMOVAL TRIES AGAIN BY ITSELF ─────────────────────────────────────
# A 4-hour stream is ~24 demucs runs. One of them dying (macOS memory pressure killing it, a sleep /
# wake blip, Drive for Desktop briefly locking a file, ffmpeg hiccup) used to fail the whole job:
# every finished chunk was thrown away, the job was marked "error", and that stream never got its
# music-only parts in Drive unless someone pressed Retry. Now (1) a failed chunk is tried once more on
# the CPU before giving up, and (2) a failed after-stream job waits and starts again on its own
# (10 min, then 1 h), keeping the -music file if voice removal had already finished. Errors that a
# retry can't fix (ffmpeg missing, torchaudio has no audio backend, recording gone) stop at once.
# The retry count is kept in .drive-pipeline.json pendingJobs, so a helper restart doesn't reset it.
def _parse_retry_delays(raw, default=(600.0, 3600.0)):
    out = []
    for x in str(raw or "").replace(";", ",").split(","):
        x = x.strip()
        if not x:
            continue
        try:
            out.append(max(0.0, float(x)))
        except ValueError:
            return tuple(default)
    return tuple(out) if out else tuple(default)


PIPELINE_RETRY_DELAYS = _parse_retry_delays(os.environ.get("TWITCH_RECORDER_PIPELINE_RETRY_SECS"))
try:
    PIPELINE_RETRIES = max(0, int(os.environ.get("TWITCH_RECORDER_PIPELINE_RETRIES") or 2))
except ValueError:
    PIPELINE_RETRIES = 2
try:
    DEMUCS_CHUNK_RETRIES = max(0, int(os.environ.get("TWITCH_RECORDER_DEMUCS_CHUNK_RETRIES") or 1))
except ValueError:
    DEMUCS_CHUNK_RETRIES = 1
DEMUCS_CHUNK_RETRY_PAUSE_SECS = _env_secs("TWITCH_RECORDER_DEMUCS_CHUNK_RETRY_PAUSE_SECS", 20, 0)
PIPELINE_RETRY_STATS = {"scheduled": 0, "recovered": 0, "gaveUp": 0, "permanent": 0,
                        "lastError": None, "lastAt": 0.0, "lastName": None}
_CHUNK_RETRY_STATS = {"retries": 0, "saved": 0}
_PERMANENT_PIPELINE_ERRORS = (
    "no finished segments on disk", "ffmpeg not found", "ffmpeg not installed",
    "no audio backend", "appropriate backend", "torchcodec", "could not save its audio file",
    "mono audio", "demucs not installed", "demucs is not installed",
)


def _pipeline_error_is_permanent(msg):
    low = str(msg or "").lower()
    return any(h in low for h in _PERMANENT_PIPELINE_ERRORS)


def _pipeline_retry_delay(n):
    """Seconds to wait before automatic try n+1 (n = retries already used, 0-based)."""
    if not PIPELINE_RETRY_DELAYS:
        return 600.0
    return float(PIPELINE_RETRY_DELAYS[min(n, len(PIPELINE_RETRY_DELAYS) - 1)])


def _pending_job_note(first, **kw):
    """Add fields to an existing pendingJobs entry (no-op when there isn't one). Never raises."""
    if not first:
        return
    try:
        with PIPELINE_LOCK:
            ent = (PIPELINE.get("pendingJobs") or {}).get(first)
            if not isinstance(ent, dict):
                return
            ent.update(kw)
        _pipeline_save()
    except Exception as e:
        log(f"pipeline pending-note failed: {e}")


def _pending_job_field(first, key, default=None):
    with PIPELINE_LOCK:
        ent = (PIPELINE.get("pendingJobs") or {}).get(first)
        return ent.get(key, default) if isinstance(ent, dict) else default


def _fmt_clock(ts):
    try:
        return time.strftime("%I:%M %p", time.localtime(ts)).lstrip("0")
    except Exception:
        return ""


def pipeline_worker(job_id):
    segs = list(_job_get(job_id, "segments") or [])
    first = segs[0] if segs else None
    retries = int(_pending_job_field(first, "errorRetries", 0) or 0)  # survives a helper restart
    made = _pending_job_field(first, "musicMade")
    if made and not _job_get(job_id, "musicMade"):
        _set_music_job(job_id, musicMade=made)
    _set_music_job(job_id, autoRetries=retries)
    keep_pending = False
    fallback_req = None  # v6.78
    try:
        while True:
            try:
                _pipeline_attempt(job_id)
                return
            except _JobCancelled:
                _finalize_cancelled_music_job(job_id)
                log(f"pipeline cancelled job={job_id}")
                return
            except Exception as e:
                msg = str(e) or type(e).__name__
                log(f"pipeline error job={job_id}: {msg}")
                permanent = _pipeline_error_is_permanent(msg)
                if permanent or retries >= PIPELINE_RETRIES:
                    with PIPELINE_LOCK:
                        PIPELINE_RETRY_STATS["permanent" if permanent else "gaveUp"] += 1
                        PIPELINE_RETRY_STATS.update(lastError=msg[:300], lastAt=time.time(), lastName=first)
                    if retries and not permanent:
                        msg = f"{msg} (failed {retries + 1} times — press Retry to try again)"
                    q_used = _job_get(job_id, "quality")
                    was_fb = bool(_job_get(job_id, "fastFallback"))
                    fb_ok = (not was_fb) and fast_fallback_allowed(q_used, msg)
                    raw_msg = msg
                    if fb_ok:
                        msg = f"{msg} — trying Fast (ffmpeg) voice removal instead so parts still reach Drive"
                    _set_music_job(job_id, status="error", progress="Error", error=msg,
                                   finishedAt=time.time(), retryAt=None)
                    try:  # v6.78: keep the failure visible after the job leaves memory
                        note_voice_failure(first, _job_get(job_id, "username"), segs, raw_msg, q_used,
                                           fallback=("fast-failed" if was_fb else ("fast-queued" if fb_ok else None)))
                    except Exception as e2:
                        log(f"voice failure note failed: {e2}")
                    if fb_ok:
                        fallback_req = (_job_get(job_id, "username"), list(segs))
                    return
                delay = _pipeline_retry_delay(retries)
                retries += 1
                at = time.time() + delay
                with PIPELINE_LOCK:
                    PIPELINE_RETRY_STATS["scheduled"] += 1
                    PIPELINE_RETRY_STATS.update(lastError=msg[:300], lastAt=time.time(), lastName=first)
                _pending_job_note(first, errorRetries=retries, lastError=msg[:300], retryAt=at)
                short = msg if len(msg) <= 160 else msg[:157] + "…"
                wait_msg = (f"Voice removal failed ({short}) — trying again by itself at {_fmt_clock(at)} "
                            f"(try {retries + 1} of {PIPELINE_RETRIES + 1})")
                _set_music_job(job_id, status="queued", phase="retry-wait", progress=wait_msg,
                               lastError=msg, retryAt=at, autoRetries=retries, error=None)
                log(f"pipeline job={job_id}: retry {retries}/{PIPELINE_RETRIES} in {delay:.0f}s")
                keep_pending = True  # a restart during the wait resumes the job
                try:
                    while time.time() < at:
                        _check_cancel(job_id)
                        time.sleep(0.5)
                except _JobCancelled:
                    keep_pending = False
                    _finalize_cancelled_music_job(job_id)
                    log(f"pipeline cancelled job={job_id} (while waiting to retry)")
                    return
                keep_pending = False
                _set_music_job(job_id, status="queued", phase="wait", retryAt=None,
                               progress=f"Trying voice removal again (try {retries + 1} of {PIPELINE_RETRIES + 1})…")
    finally:
        # v6.44: job reached an end state in this process — no resume needed after a restart
        if not keep_pending:
            try:
                _pending_job_drop(first)
            except Exception:
                pass
        if fallback_req:  # v6.78: queued only after the old pending entry is gone (fresh retries)
            _start_fast_fallback(*fallback_req)


# ─── v6.78: VOICE-REMOVAL FAILURES STAY VISIBLE + ONE FAST FALLBACK ───────────────────────────────
# Nov 13–15: Quiques-Mach-1 (Demucs) sent the originals of 6 streams to Drive/Originals but not one
# music part set, and its status file still said "0 part sets waiting, 0 failed": a failed (or
# never-started) after-stream voice-removal job only lived in memory for ~15 min (MUSIC_JOBS), so
# nothing in Drive or on a reopened page said the parts were missing. And because that computer
# still advertised All voices, the Fast-only computers (v6.74) held their own parts up to 3 h for
# parts that never came. Now:
#   • a job that ends in error (after its automatic retries) or never starts is kept in
#     .drive-pipeline.json voiceFailures (7 days) → status file line "Voice removal FAILED …",
#     /api/health drivePipeline.voiceFailed / voiceFailures, the page's Drive box (Try again /
#     Dismiss) and a one-time notification;
#   • the status file also lists it as a failed part set (recentDeliveries status error), so a
#     Fast computer holding its parts for this one (v6.74) sends them right away;
#   • when All voices / Talk only (Demucs) is what failed, the stream is done once more with Fast
#     (ffmpeg) voice removal so music-only parts still reach Drive; a Demucs computer's All voices
#     set still replaces those same-named Fast parts (v6.74). Env TWITCH_RECORDER_FAST_FALLBACK=0
#     turns the fallback off (failures are still shown).
#   • a later successful / covered run of the same stream clears the entry by itself.
FAST_FALLBACK_ENV_OFF = (os.environ.get("TWITCH_RECORDER_FAST_FALLBACK") or "").strip() == "0"
VOICE_FAIL_KEEP_SECS = 7 * 86400
VOICE_FAIL_MAX = 60
VOICE_FAIL_STATS = {"failed": 0, "fallbackQueued": 0, "fallbackSent": 0, "fallbackFailed": 0}
_NO_FALLBACK_HINTS = ("no finished segments on disk", "ffmpeg not found", "ffmpeg not installed",
                      "mono audio", "no segments", "voice removal unavailable")


def fast_fallback_enabled():
    return not FAST_FALLBACK_ENV_OFF


def fast_fallback_allowed(quality, msg):
    """Should a failed All voices / Talk only job be done once more with Fast (ffmpeg)?"""
    if not fast_fallback_enabled() or str(quality or "") not in ("better", "talkonly"):
        return False
    low = str(msg or "").lower()
    if any(h in low for h in _NO_FALLBACK_HINTS) or "cancel" in low:
        return False
    return bool(which_ffmpeg())


def _voice_fail_prune_locked(now):
    vf = PIPELINE.setdefault("voiceFailures", {})
    for k in [k for k, v in vf.items()
              if not isinstance(v, dict) or now - float(v.get("at") or 0) > VOICE_FAIL_KEEP_SECS]:
        vf.pop(k, None)
    if len(vf) > VOICE_FAIL_MAX:
        for v in sorted(vf.values(), key=lambda x: float(x.get("at") or 0))[: len(vf) - VOICE_FAIL_MAX]:
            vf.pop(v.get("name"), None)
    return vf


def note_voice_failure(first, username, segs, error, quality, fallback=None, now=None):
    """Remember that this stream's after-stream voice removal failed / never started. Never raises."""
    if not first:
        return None
    now = time.time() if now is None else now
    try:
        with PIPELINE_LOCK:
            vf = _voice_fail_prune_locked(now)
            prev = vf.get(first) if isinstance(vf.get(first), dict) else {}
            ent = {"name": first, "base": music_base_stem(first), "username": (username or prev.get("username") or ""),
                   "segments": [basename_of(x) for x in (segs or prev.get("segments") or []) if x][:40],
                   "error": str(error or "unknown")[:400], "quality": quality or prev.get("quality"),
                   "firstAt": prev.get("firstAt") or now, "at": now,
                   "count": int(prev.get("count") or 0) + 1,
                   "fallback": fallback if fallback is not None else prev.get("fallback"),
                   "resolved": None}
            vf[first] = ent
            VOICE_FAIL_STATS["failed"] += 1
            if fallback == "fast-queued":
                VOICE_FAIL_STATS["fallbackQueued"] += 1
            elif fallback == "fast-failed":
                VOICE_FAIL_STATS["fallbackFailed"] += 1
            snap = dict(ent)
        _pipeline_save()
        log(f"voice removal FAILED for {first}: {snap['error'][:200]}"
            + (f" (fallback: {fallback})" if fallback else ""))
        STATUS_FILE_WAKE.set()
        return snap
    except Exception as e:
        log(f"voice failure note failed: {e}")
        return None


def resolve_voice_failure(first, how):
    """A later run of this stream worked ('done'), was covered by another computer ('covered') or
    the Fast fallback sent parts ('fast'). Fast keeps a resolved entry (shown, not counted)."""
    if not first:
        return
    try:
        with PIPELINE_LOCK:
            vf = PIPELINE.get("voiceFailures") or {}
            ent = vf.get(first)
            if not isinstance(ent, dict) or ent.get("resolved"):
                return
            if how == "fast":
                ent.update(resolved="fast", resolvedAt=time.time(), fallback="fast-sent")
                VOICE_FAIL_STATS["fallbackSent"] += 1
            else:
                vf.pop(first, None)
        _pipeline_save()
        STATUS_FILE_WAKE.set()
    except Exception as e:
        log(f"voice failure resolve failed: {e}")


def _start_fast_fallback(username, segs):
    try:
        jid, err = start_stream_pipeline(username, segs, reason="Fast fallback (All voices failed)",
                                         quality="fast", fallback=True)
    except Exception as e:
        jid, err = None, str(e)
    if jid:
        log(f"voice removal: Fast fallback queued job={jid} for {segs[:1]}")
    else:
        log(f"voice removal: Fast fallback not started for {segs[:1]}: {err}")
        first = segs[0] if segs else None
        with PIPELINE_LOCK:
            ent = (PIPELINE.get("voiceFailures") or {}).get(first)
            if isinstance(ent, dict):
                ent["fallback"] = "fast-not-started"
                ent["error"] = (str(ent.get("error") or "") + f" · Fast fallback did not start: {err}")[:400]
        _pipeline_save()
    return jid


def voice_failures_snapshot(limit=20, include_resolved=True, now=None):
    now = time.time() if now is None else now
    with PIPELINE_LOCK:
        items = [dict(v) for v in (PIPELINE.get("voiceFailures") or {}).values() if isinstance(v, dict)]
    items = [v for v in items if now - float(v.get("at") or 0) <= VOICE_FAIL_KEEP_SECS
             and (include_resolved or not v.get("resolved"))]
    items.sort(key=lambda v: float(v.get("at") or 0), reverse=True)
    with MUSIC_JOBS_LOCK:
        busy = {j.get("name") for j in MUSIC_JOBS.values()
                if (j.get("status") or "") in ("queued", "running") and j.get("source") == "pipeline"}
    out = []
    for v in items[:limit]:
        out.append({"name": v.get("name"), "base": v.get("base"), "username": v.get("username"),
                    "error": v.get("error"), "quality": v.get("quality"), "at": v.get("at"),
                    "atIso": _iso_local(v.get("at")), "count": v.get("count"), "fallback": v.get("fallback"),
                    "resolved": v.get("resolved"), "working": v.get("name") in busy})
    return out


def voice_failed_count(now=None):
    return sum(1 for v in voice_failures_snapshot(VOICE_FAIL_MAX, include_resolved=False, now=now)
               if not v.get("working"))


def voice_failure_line(v):
    """One status-file line for a failed stream."""
    q = {"better": "All voices", "talkonly": "Talk only", "fast": "Fast"}.get(v.get("quality") or "", "")
    fb = {"fast-queued": "Fast fallback queued", "fast-failed": "Fast fallback failed too",
          "fast-sent": "Fast parts sent instead", "fast-not-started": "Fast fallback did not start"}.get(
        v.get("fallback") or "", "")
    if v.get("resolved") == "fast":
        head = f"  parts {v.get('base')}: {q or 'voice removal'} failed — Fast (ffmpeg) parts sent instead"
        return head + f" ({_short(v.get('error'), 160)})"
    line = f"  parts {v.get('base')}: voice removal FAILED" + (f" ({q})" if q else "")
    if v.get("atIso"):
        line += f" at {v['atIso']}"
    if v.get("working"):
        line += " — trying again now"
    elif fb:
        line += f" — {fb}"
    return line + f" — {_short(v.get('error'), 240)}"


def api_pipeline_voice(body):
    """POST /api/pipeline/voice {name, action: retry|dismiss} (v6.78)."""
    body = body if isinstance(body, dict) else {}
    name = basename_of(str(body.get("name") or ""))
    act = str(body.get("action") or "retry").strip().lower()
    with PIPELINE_LOCK:
        ent = (PIPELINE.get("voiceFailures") or {}).get(name)
        ent = dict(ent) if isinstance(ent, dict) else None
    if not ent:
        return {"ok": False, "error": "no failed voice removal with that name"}, 404
    if act == "dismiss":
        with PIPELINE_LOCK:
            (PIPELINE.get("voiceFailures") or {}).pop(name, None)
        _pipeline_save()
        STATUS_FILE_WAKE.set()
        return {"ok": True, "dismissed": True, "name": name}, 200
    if act != "retry":
        return {"ok": False, "error": "action must be retry or dismiss"}, 400
    segs = [s for s in (ent.get("segments") or [name]) if (REC_DIR / s).is_file()]
    if not segs:
        return {"ok": False, "error": "the recording is no longer in ~/TwitchRecordings"}, 404
    PIPELINE_SEEN.discard(segs[0])
    jid, err = start_stream_pipeline(ent.get("username") or "", segs, reason="Try again (after failure)")
    if not jid:
        return {"ok": False, "error": err or "could not start"}, 409
    return {"ok": True, "jobId": jid, "name": name,
            "already": err == "already running"}, 200


# v6.80: streams whose voice removal failed only because ffprobe was missing are tried again by
# themselves once ffmpeg-only probing works (~2 min after the helper starts, one call each, once).
FFPROBE_RETRY_DELAY_SECS = _env_secs("TWITCH_RECORDER_FFPROBE_RETRY_DELAY_SECS", 120, 0)


def ffprobe_failures_to_retry():
    with PIPELINE_LOCK:
        vf = dict(PIPELINE.get("voiceFailures") or {})
    out = []
    for name, ent in vf.items():
        if not isinstance(ent, dict) or ent.get("resolved") or ent.get("ffprobeRetried"):
            continue
        if "ffprobe not found" in str(ent.get("error") or "").lower():
            out.append(name)
    return out


def retry_ffprobe_failures():
    """Re-queue failed streams whose only problem was the missing ffprobe. Returns names started."""
    if not which_ffmpeg():
        return []
    started = []
    for name in ffprobe_failures_to_retry():
        with PIPELINE_LOCK:
            ent = (PIPELINE.get("voiceFailures") or {}).get(name)
            if isinstance(ent, dict):
                ent["ffprobeRetried"] = time.time()
        _pipeline_save()
        try:
            res, code = api_pipeline_voice({"name": name, "action": "retry"})
        except Exception as e:
            res, code = {"error": str(e)}, 500
        if code == 200:
            started.append(name)
            log(f"v6.80: voice removal re-queued for {name} (was: ffprobe not found)")
        else:
            log(f"v6.80: could not re-queue {name}: {res.get('error')}")
    return started


def _ffprobe_retry_later():
    time.sleep(FFPROBE_RETRY_DELAY_SECS)
    try:
        retry_ffprobe_failures()
    except Exception as e:
        log(f"ffprobe-failure retry failed: {e}")


def _self_test_v680():
    """v6.80: ffmpeg -i parsing replaces ffprobe; ffprobe-only failures are picked for one retry."""
    sample = (
        "Input #0, ogg, from '/Users/x/TwitchRecordings/a.ogg':\n"
        "  Duration: 03:58:12.48, start: 0.000000, bitrate: 160 kb/s\n"
        "  Stream #0:0: Audio: opus, 48000 Hz, stereo, fltp\n"
        "At least one output file must be specified\n")
    i = _parse_ffmpeg_info(sample)
    assert abs(i["duration"] - (3 * 3600 + 58 * 60 + 12.48)) < 0.01, i
    assert i["container"] == "ogg" and i["audioCodec"] == "opus" and i["channels"] == 2, i
    i = _parse_ffmpeg_info("Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'b.m4a':\n  Duration: N/A, bitrate: N/A\n"
                           "  Stream #0:0[0x1](und): Audio: aac (LC) (mp4a / 0x6134706D), 44100 Hz, mono, fltp\n")
    assert i["duration"] == 0.0 and i["audioCodec"] == "aac" and i["channels"] == 1, i
    assert i["container"].startswith("mov"), i
    i = _parse_ffmpeg_info("Input #0, wav, from 'c.wav':\n  Duration: 00:00:01.00\n"
                           "  Stream #0:0: Audio: pcm_s16le ([1][0][0][0] / 0x0001), 44100 Hz, 5.1, s16\n")
    assert i["channels"] == 6 and i["audioCodec"] == "pcm_s16le", i
    assert _parse_ffmpeg_info("Input #0, png_pipe, from 'x.png':\n  Stream #0:0: Video: png\n")["audioCodec"] is None
    with PIPELINE_LOCK:
        prev = json.loads(json.dumps(PIPELINE.get("voiceFailures"))) if "voiceFailures" in PIPELINE else None
        PIPELINE["voiceFailures"] = {
            "a.ogg": {"name": "a.ogg", "error": "ffprobe not found (install ffmpeg) (failed 3 times)"},
            "b.ogg": {"name": "b.ogg", "error": "demucs crashed"},
            "c.ogg": {"name": "c.ogg", "error": "ffprobe not found", "ffprobeRetried": 1.0},
            "d.ogg": {"name": "d.ogg", "error": "ffprobe not found", "resolved": "fast"},
        }
    try:
        assert ffprobe_failures_to_retry() == ["a.ogg"], ffprobe_failures_to_retry()
    finally:
        with PIPELINE_LOCK:
            if prev is None:
                PIPELINE.pop("voiceFailures", None)
            else:
                PIPELINE["voiceFailures"] = prev


def _self_test_v681():
    """v6.81: send priority (higher first, name breaks ties; unset = today's name order),
    a top-priority computer that is offline or late, Fast never outranks All voices,
    FLAC chunk headers the segment muxer leaves empty get a real sample count,
    and a cached 'no speechbrain' answer is checked again."""
    import tempfile as _tmp81
    # synthetic STREAMINFO: 0 samples needs repair; a short honest header does not;
    # a header that claims the whole source (last segment-muxer chunk) needs repair.
    def pack(sr, total, ch=2, bps=16):
        word = ((int(sr) << 44) | ((ch - 1) << 41) | ((bps - 1) << 36)
                | (int(total) & ((1 << 36) - 1)))
        info = bytearray(34)
        info[0:2] = (4096).to_bytes(2, "big")
        info[2:4] = (4096).to_bytes(2, "big")
        info[10:18] = word.to_bytes(8, "big")
        return b"fLaC" + bytes([0x80, 0, 0, 34]) + bytes(info)

    with _tmp81.TemporaryDirectory(prefix="tar-681-hdr-") as td:
        td = Path(td)
        z, ok, huge = td / "z.flac", td / "ok.flac", td / "huge.flac"
        z.write_bytes(pack(44100, 0))
        ok.write_bytes(pack(44100, 44100 * 10))
        huge.write_bytes(pack(44100, 44100 * 25))
        assert flac_streaminfo_samples(z) == (44100, 0)
        assert flac_streaminfo_samples(ok) == (44100, 441000)
        assert flac_header_needs_repair(z, 10)
        assert not flac_header_needs_repair(ok, 10)
        assert flac_header_needs_repair(huge, 10)  # 25s claimed, chunk cap is 10s
        assert not flac_header_needs_repair(huge, 600)

    # ffprobe hint when ffmpeg is present and ffprobe is not
    saved_fp, saved_ff = globals()["_which_ffprobe"], globals()["which_ffmpeg"]
    try:
        globals()["_which_ffprobe"] = lambda: None
        globals()["which_ffmpeg"] = lambda: "/usr/bin/ffmpeg"
        hint = ffprobe_hint()
        assert hint and "ffprobe" in hint and "NOT FOUND" in hint, hint
        globals()["_which_ffprobe"] = lambda: "/usr/bin/ffprobe"
        assert ffprobe_hint() is None
    finally:
        globals()["_which_ffprobe"], globals()["which_ffmpeg"] = saved_fp, saved_ff

    # speechbrain: a False answer expires; a Talk only job forces a new probe
    prev_state = dict(TALKONLY_STATE)
    prev_probe = globals()["_probe_speechbrain"]
    prev_ttl = TALKONLY_RECHECK_SECS
    calls = []
    try:
        globals()["TALKONLY_RECHECK_SECS"] = 300
        TALKONLY_STATE["speechbrain"] = None
        TALKONLY_STATE["probedAt"] = 0
        TALKONLY_STATE["installTried"] = True

        def fake_no(py=None):
            calls.append("no")
            return False, "missing"

        globals()["_probe_speechbrain"] = fake_no
        assert speechbrain_available() is False and calls == ["no"]
        assert speechbrain_available() is False and calls == ["no"]  # cached
        TALKONLY_STATE["probedAt"] = time.time() - 301

        def fake_yes(py=None):
            calls.append("yes")
            return True, None

        globals()["_probe_speechbrain"] = fake_yes
        assert speechbrain_available() is True and calls[-1] == "yes"
        n = len(calls)
        assert speechbrain_available() is True and len(calls) == n  # True stays cached
        assert ensure_speechbrain() is True and len(calls) == n + 1  # a job probes again
        TALKONLY_STATE["speechbrain"] = False
        TALKONLY_STATE["probedAt"] = time.time()
        assert speechbrain_available() is False and len(calls) == n + 1
        assert speechbrain_available(force=True) is True  # installing later, no restart
    finally:
        globals()["_probe_speechbrain"] = prev_probe
        globals()["TALKONLY_RECHECK_SECS"] = prev_ttl
        TALKONLY_STATE.clear()
        TALKONLY_STATE.update(prev_state)

    # priority ordering, including a top computer that is offline or late
    prev_pri = send_priority_setting()
    prev_vq = voice_quality_pref()
    prev_demucs = globals()["demucs_available"]
    prev_probe_media = globals()["probe_media"]
    global REC_DIR, DRIVE_PARTS_DIR, PIPELINE_FILE
    prev_g = (REC_DIR, DRIVE_PARTS_DIR, PIPELINE_FILE)
    with PIPELINE_LOCK:
        prev_p = {k: (json.loads(json.dumps(PIPELINE.get(k))) if k in PIPELINE else None)
                  for k in ("sendPriority", "voiceQuality", "oneCopy", "originals")}
    try:
        with _tmp81.TemporaryDirectory(prefix="tar-681-") as td:
            td = Path(td)
            REC_DIR = td / "rec"
            DRIVE_PARTS_DIR = REC_DIR / "Drive parts"
            PIPELINE_FILE = REC_DIR / ".drive-pipeline.json"
            REC_DIR.mkdir(parents=True)
            status = td / "Twitch" / STATUS_SUBDIR
            status.mkdir(parents=True)
            (td / "Twitch" / ORIGINALS_SUBDIR).mkdir(parents=True)
            now = time.time()
            user = "selftest681"
            rec = f"{user}-Sat-2026-11-07T21-02-46.ogg"
            _u, start = parse_recording_stamp(rec)
            assert start, rec

            def write_peer(filename, doc):
                (status / filename).write_text(json.dumps(doc), encoding="utf-8")

            def base_peer(computer, priority, **extra):
                doc = {
                    "computer": computer, "updatedAtEpoch": now, "helperVersion": "6.81",
                    "sendPriority": priority,
                    "autoRecArmed": [user], "recording": [],
                    "recentRecordings": [{"name": rec}],
                    "voiceParts": {"quality": "fast", "perUser": {}, "offFor": [], "qualityOneCopy": True},
                    "drive": {"found": True, "autoSend": True, "oneCopyPerStream": True, "recentDeliveries": []},
                    "voiceRemoval": {"running": 0, "active": []},
                    "missingParts": {"enabled": True, "pending": [
                        {"username": user, "startEpoch": start, "durationSecs": 3600}], "started": []},
                }
                doc.update(extra)
                return doc

            with PIPELINE_LOCK:
                PIPELINE["sendPriority"] = None
                PIPELINE["voiceQuality"] = "fast"
                PIPELINE["oneCopy"] = True
                PIPELINE["originals"] = {}
            # unset everywhere: name order (000-… is ahead only when our name sorts after it)
            write_peer("000-peer681.json", base_peer("000-peer681", None))
            ahead, _busy = _peer_missing_parts_view(str(td / "Twitch"), user, start, 3600, now)
            slot, first, first_pri = original_send_slot(str(td / "Twitch"), user, now=now)
            if computer_name().lower() > "000-peer681":
                assert ahead == 1, ahead
                assert slot == 1 and first == "000-peer681" and not first_pri, (slot, first, first_pri)
            # our priority beats an alphabetically-earlier computer that has none
            with PIPELINE_LOCK:
                PIPELINE["sendPriority"] = 100
            ahead, _busy = _peer_missing_parts_view(str(td / "Twitch"), user, start, 3600, now)
            slot, first, _fp = original_send_slot(str(td / "Twitch"), user, now=now)
            assert ahead == 0 and slot == 0 and first == computer_name(), (ahead, slot, first)
            # a higher priority is first even when its name sorts later; two peers → we are third
            write_peer("zzz-high.json", base_peer("zzz-high", 200))
            write_peer("mmm-mid.json", base_peer("mmm-mid", 150))
            slot, first, first_pri = original_send_slot(str(td / "Twitch"), user, now=now)
            assert slot == 2 and first == "zzz-high" and first_pri == 200, (slot, first, first_pri)
            ahead, _busy = _peer_missing_parts_view(str(td / "Twitch"), user, start, 3600, now)
            assert ahead == 2, ahead
            # top priority offline (status quiet ~15 min) → next computer is us, nobody ahead
            for fn, comp, pri in (("zzz-high.json", "zzz-high", 200), ("mmm-mid.json", "mmm-mid", 150)):
                write_peer(fn, base_peer(comp, pri, updatedAtEpoch=now - PRIORITY_QUIET_SECS - 30))
            write_peer("000-peer681.json", base_peer("000-peer681", None,
                                                     updatedAtEpoch=now - PRIORITY_QUIET_SECS - 30))
            slot, first, _fp = original_send_slot(str(td / "Twitch"), user, now=now)
            ahead, _busy = _peer_missing_parts_view(str(td / "Twitch"), user, start, 3600, now)
            assert slot == 0 and first == computer_name() and ahead == 0, (slot, first, ahead)
            # quality still wins: a Fast computer with a huge priority is not ahead of All voices
            globals()["demucs_available"] = lambda: True
            with PIPELINE_LOCK:
                PIPELINE["voiceQuality"] = "better"
                PIPELINE["sendPriority"] = 10
            write_peer("fast-boss.json", base_peer("fast-boss", 999, updatedAtEpoch=now))
            ahead, _busy = _peer_missing_parts_view(str(td / "Twitch"), user, start, 3600, now)
            assert ahead == 0, ahead
            assert higher_priority_part_peer(str(td / "Twitch"), user, start, 3600, "better", now=now) is None
            # same quality, higher priority, has the stream → hold; actively removing voice → long hold
            write_peer("mac-mini.json", base_peer(
                "Mac-mini", 40, updatedAtEpoch=now,
                voiceParts={"quality": "better", "perUser": {}, "offFor": [], "qualityOneCopy": True}))
            peer = higher_priority_part_peer(str(td / "Twitch"), user, start, 3600, "better", now=now)
            assert peer == ("Mac-mini", False), peer
            action, name, limit, left = priority_peer_decision(peer, 0)
            assert action == "wait" and name == "Mac-mini" and limit == PRIORITY_START_GRACE_SECS and left > 0
            assert priority_peer_decision(peer, PRIORITY_START_GRACE_SECS + 1)[0] == "go"  # late: grace ran out
            write_peer("mac-mini.json", base_peer(
                "Mac-mini", 40, updatedAtEpoch=now,
                voiceParts={"quality": "better", "perUser": {}, "offFor": [], "qualityOneCopy": True},
                voiceRemoval={"running": 1, "active": [
                    {"username": user, "name": rec, "status": "running", "phase": "demucs"}]}))
            peer = higher_priority_part_peer(str(td / "Twitch"), user, start, 3600, "better", now=now)
            assert peer == ("Mac-mini", True), peer
            assert priority_peer_decision(peer, PRIORITY_START_GRACE_SECS + 5)[0] == "wait"
            assert priority_peer_decision(peer, PRIORITY_DEMUCS_HOLD_SECS + 1)[0] == "go"
            # holding for us is not "actively removing voice"
            write_peer("mac-mini.json", base_peer(
                "Mac-mini", 40, updatedAtEpoch=now,
                voiceParts={"quality": "better", "perUser": {}, "offFor": [], "qualityOneCopy": True},
                voiceRemoval={"running": 0, "active": [
                    {"username": user, "name": rec, "status": "queued", "phase": "priority-hold"}]}))
            assert higher_priority_part_peer(str(td / "Twitch"), user, start, 3600, "better", now=now) == ("Mac-mini", False)
            # failed delivery, or a quiet status, does not block
            write_peer("mac-mini.json", base_peer(
                "Mac-mini", 40, updatedAtEpoch=now,
                voiceParts={"quality": "better", "perUser": {}, "offFor": [], "qualityOneCopy": True},
                drive={"found": True, "autoSend": True, "oneCopyPerStream": True,
                       "recentDeliveries": [{"base": rec, "status": "error"}]}))
            assert higher_priority_part_peer(str(td / "Twitch"), user, start, 3600, "better", now=now) is None
            write_peer("mac-mini.json", base_peer(
                "Mac-mini", 40, updatedAtEpoch=now - PRIORITY_QUIET_SECS - 5,
                voiceParts={"quality": "better", "perUser": {}, "offFor": [], "qualityOneCopy": True}))
            assert higher_priority_part_peer(str(td / "Twitch"), user, start, 3600, "better", now=now) is None
            # equal priority (including both unset) does not hold Demucs
            with PIPELINE_LOCK:
                PIPELINE["sendPriority"] = 40
            write_peer("mac-mini.json", base_peer(
                "Mac-mini", 40, updatedAtEpoch=now,
                voiceParts={"quality": "better", "perUser": {}, "offFor": [], "qualityOneCopy": True}))
            assert higher_priority_part_peer(str(td / "Twitch"), user, start, 3600, "better", now=now) is None
            with PIPELINE_LOCK:
                PIPELINE["sendPriority"] = None
            write_peer("mac-mini.json", base_peer(
                "Mac-mini", None, updatedAtEpoch=now,
                voiceParts={"quality": "better", "perUser": {}, "offFor": [], "qualityOneCopy": True}))
            assert higher_priority_part_peer(str(td / "Twitch"), user, start, 3600, "better", now=now) is None
            assert priority_peer_decision(None, 0)[0] == "go"

            # originals gate: higher computer online → held; offline → send now; late → send after the stagger
            # (drop the Fast high-priority peer so it is not the one that wins the original line)
            try:
                (status / "fast-boss.json").unlink()
            except OSError:
                pass
            if originals_one_copy_enabled():
                globals()["probe_media"] = lambda _p: {"duration": 3600.0}
                oname = rec
                (REC_DIR / oname).write_bytes(b"r" * 5000)
                with PIPELINE_LOCK:
                    PIPELINE["sendPriority"] = 10
                    PIPELINE["oneCopy"] = True
                    PIPELINE["originals"] = {}
                write_peer("mac-mini.json", base_peer("Mac-mini", 40, updatedAtEpoch=now))
                register_original(oname, user, "stream")
                with PIPELINE_LOCK:
                    d = dict(PIPELINE["originals"][oname])
                r = original_one_copy_gate(oname, d, str(td / "Twitch"), REC_DIR / oname, now=now)
                assert r and r.get("skip") and r["snap"]["status"] == "held", r
                assert "Mac-mini" in (r["snap"].get("note") or "") and "send priority 40" in r["snap"]["note"]
                with PIPELINE_LOCK:
                    d2 = dict(PIPELINE["originals"][oname])
                r2 = original_one_copy_gate(oname, d2, str(td / "Twitch"), REC_DIR / oname,
                                            now=now + ORIGINAL_STAGGER_SECS + 5)
                assert isinstance(r2, dict) and not r2.get("skip"), r2  # late: stagger ran out, send ours
                # top computer offline → this one sends immediately
                write_peer("mac-mini.json", base_peer("Mac-mini", 40,
                                                      updatedAtEpoch=now - PRIORITY_QUIET_SECS - 30))
                with PIPELINE_LOCK:
                    PIPELINE["originals"] = {}
                register_original(oname, user, "stream")
                with PIPELINE_LOCK:
                    d3 = dict(PIPELINE["originals"][oname])
                r3 = original_one_copy_gate(oname, d3, str(td / "Twitch"), REC_DIR / oname, now=now)
                assert isinstance(r3, dict) and not r3.get("skip"), r3

            # status file shows the priority (and "not set")
            with PIPELINE_LOCK:
                PIPELINE["sendPriority"] = 40
            doc = build_status_doc(now)
            assert doc.get("sendPriority") == 40, doc.get("sendPriority")
            txt = render_status_text(doc)
            assert "Send priority: 40" in txt, txt
            with PIPELINE_LOCK:
                PIPELINE["sendPriority"] = None
            doc = build_status_doc(now)
            assert doc.get("sendPriority") is None
            assert "Send priority: not set" in render_status_text(doc)
            assert "active" in (doc.get("voiceRemoval") or {})

            # real ffmpeg: production splitter writes chunks whose headers Demucs can read without ffprobe
            ff = which_ffmpeg()
            if ff:
                src = td / "src.flac"
                r = subprocess.run(
                    [ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                     "-i", "sine=frequency=440:sample_rate=44100:duration=25",
                     "-ac", "2", "-c:a", "flac", str(src)],
                    capture_output=True, timeout=60)
                assert r.returncode == 0 and src.is_file(), r.stderr
                raw_dir = td / "raw"
                raw_dir.mkdir()
                r = subprocess.run(
                    [ff, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
                     "-vn", "-map", "0:a:0", "-ac", "2", "-ar", "44100", "-c:a", "flac",
                     "-f", "segment", "-segment_time", "10", "-reset_timestamps", "1",
                     str(raw_dir / "c%04d.flac")],
                    capture_output=True, timeout=60)
                assert r.returncode == 0, r.stderr
                raw = sorted(raw_dir.glob("c*.flac"))
                assert len(raw) >= 2, raw
                if any(flac_header_needs_repair(c, 10) for c in raw):
                    ripped = td / "ripped"
                    ripped.mkdir()
                    for c in raw:
                        (ripped / c.name).write_bytes(c.read_bytes())

                    def run(cmd, timeout=1800):
                        rr = subprocess.run(cmd, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
                        return rr.returncode, (rr.stderr or b"").decode("utf-8", "replace")[-400:]

                    finalize_flac_chunk_headers(ff, sorted(ripped.glob("*.flac")), 10, run)
                    for c in ripped.glob("*.flac"):
                        assert not flac_header_needs_repair(c, 10), (c.name, flac_streaminfo_samples(c))

                def run2(cmd, timeout=1800):
                    rr = subprocess.run(cmd, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
                    return rr.returncode, (rr.stderr or b"").decode("utf-8", "replace")[-400:]

                chunks = segment_sources_to_flac(ff, [src], td / "chunks", 10, run2)
                assert len(chunks) >= 2, chunks
                total = 0.0
                src_sr, src_n = flac_streaminfo_samples(src)
                for c in chunks:
                    sr, n = flac_streaminfo_samples(c)
                    assert sr and n and not flac_header_needs_repair(c, 10), (c.name, sr, n)
                    total += n / float(sr)
                assert abs(total - (src_n / float(src_sr))) < 1.0, (total, src_n, src_sr)
    finally:
        globals()["demucs_available"] = prev_demucs
        globals()["probe_media"] = prev_probe_media
        REC_DIR, DRIVE_PARTS_DIR, PIPELINE_FILE = prev_g
        with PIPELINE_LOCK:
            for k, v in prev_p.items():
                if v is None:
                    PIPELINE.pop(k, None)
                else:
                    PIPELINE[k] = v


def _self_test_v678():
    """v6.78: failed voice removal is remembered, shown, peers see it, Fast fallback once, resolve."""
    import tempfile as _tmp78
    global REC_DIR, DRIVE_PARTS_DIR, PIPELINE_FILE, FAST_FALLBACK_ENV_OFF
    prev_g = (REC_DIR, DRIVE_PARTS_DIR, PIPELINE_FILE, FAST_FALLBACK_ENV_OFF)
    with PIPELINE_LOCK:
        prev_p = {k: (json.loads(json.dumps(PIPELINE.get(k))) if k in PIPELINE else None)
                  for k in ("voiceFailures", "pendingJobs")}
    prev_stats = dict(VOICE_FAIL_STATS)
    try:
        with _tmp78.TemporaryDirectory(prefix="tar-678-") as td:
            td = Path(td)
            REC_DIR = td / "rec"
            DRIVE_PARTS_DIR = REC_DIR / "Drive parts"
            PIPELINE_FILE = REC_DIR / ".drive-pipeline.json"
            REC_DIR.mkdir(parents=True)
            FAST_FALLBACK_ENV_OFF = False
            name = "selftest678-Sun-2026-11-15T18-41-35.ogg"
            (REC_DIR / name).write_bytes(b"v" * 5000)
            with PIPELINE_LOCK:
                PIPELINE["voiceFailures"] = {}
            # fallback decision
            has_ff = bool(which_ffmpeg())
            assert fast_fallback_allowed("better", "demucs exited with code -9") is has_ff
            assert fast_fallback_allowed("talkonly", "x") is has_ff
            assert not fast_fallback_allowed("fast", "ffmpeg crashed")
            assert not fast_fallback_allowed("better", "no finished segments on disk")
            assert not fast_fallback_allowed("better", "ffmpeg not installed")
            FAST_FALLBACK_ENV_OFF = True
            assert not fast_fallback_allowed("better", "demucs exited with code -9")
            FAST_FALLBACK_ENV_OFF = False
            # a failure is kept, counted and shown (status doc, text, health)
            snap = note_voice_failure(name, "selftest678", [name], "demucs exited with code -9", "better",
                                      fallback="fast-queued")
            assert snap and snap["base"] == "selftest678-Sun-2026-11-15T18-41-35" and snap["count"] == 1
            assert voice_failed_count() == 1
            hs = _pipeline_health_summary()
            assert hs["voiceFailed"] == 1 and hs["voiceFailures"][0]["name"] == name, hs
            doc = build_status_doc()
            d = doc["drive"]
            assert d["voiceFailed"] == 1 and d["voiceFailures"][0]["fallback"] == "fast-queued"
            syn = [x for x in d["recentDeliveries"] if x.get("voiceFailed")]
            assert syn and syn[0]["status"] == "error" and syn[0]["base"] == snap["base"], d["recentDeliveries"]
            txt = render_status_text(doc)
            assert "Voice removal FAILED for 1 stream" in txt and "Fast fallback queued" in txt, txt
            assert txt.count(f"parts {snap['base']}:") == 1, txt  # synthetic row not printed twice
            # a peer holding Fast parts for this stream sees the failure (v6.74 _peer_delivery_failed)
            u, st = parse_recording_stamp(name)
            assert _peer_delivery_failed(doc, "selftest678", st, 4 * 3600)
            json.dumps(doc)
            # persisted
            saved = json.loads(PIPELINE_FILE.read_text(encoding="utf-8"))
            assert name in saved.get("voiceFailures", {})
            # the Fast fallback sent parts → resolved, not counted, still shown
            resolve_voice_failure(name, "fast")
            assert voice_failed_count() == 0
            txt = render_status_text(build_status_doc())
            assert "Fast (ffmpeg) parts sent instead" in txt and "Voice removal FAILED" not in txt, txt
            assert not [x for x in build_status_doc()["drive"]["recentDeliveries"] if x.get("voiceFailed")]
            # a second failure (e.g. Fast failed too) re-opens it; a normal success clears it
            note_voice_failure(name, "selftest678", [name], "ffmpeg crashed", "fast", fallback="fast-failed")
            assert voice_failed_count() == 1
            assert "Fast fallback failed too" in render_status_text(build_status_doc())
            resolve_voice_failure(name, "done")
            assert voice_failed_count() == 0 and not voice_failures_snapshot()
            # covered by another computer clears too; prune drops old entries
            note_voice_failure(name, "selftest678", [name], "x", "better")
            resolve_voice_failure(name, "covered")
            assert not voice_failures_snapshot()
            note_voice_failure(name, "selftest678", [name], "x", "better", now=time.time() - VOICE_FAIL_KEEP_SECS - 10)
            assert not voice_failures_snapshot()
            note_voice_failure("other678-Sun-2026-11-15T10-00-00.ogg", "other678", [], "y", None)
            with PIPELINE_LOCK:
                assert name not in PIPELINE["voiceFailures"]
            # API: unknown 404, dismiss, retry with the recording gone → 404
            assert api_pipeline_voice({"name": "nope.ogg"})[1] == 404
            assert api_pipeline_voice({"name": "other678-Sun-2026-11-15T10-00-00.ogg", "action": "bogus"})[1] == 400
            assert api_pipeline_voice({"name": "other678-Sun-2026-11-15T10-00-00.ogg"})[1] == 404  # file gone
            p, c = api_pipeline_voice({"name": "other678-Sun-2026-11-15T10-00-00.ogg", "action": "dismiss"})
            assert c == 200 and p["dismissed"] and not voice_failures_snapshot()
            # pending job keeps the fallback flag across a restart
            _pending_job_put(name, "selftest678", [name], False, "t", fallback=True)
            assert _pending_job_field(name, "fastFallback") is True
            _pending_job_put(name, "selftest678", [name], False, "t")
            assert _pending_job_field(name, "fastFallback") is True
            _pending_job_drop(name)
    finally:
        REC_DIR, DRIVE_PARTS_DIR, PIPELINE_FILE, FAST_FALLBACK_ENV_OFF = prev_g
        VOICE_FAIL_STATS.clear()
        VOICE_FAIL_STATS.update(prev_stats)
        with PIPELINE_LOCK:
            for k, v in prev_p.items():
                if v is None:
                    PIPELINE.pop(k, None)
                else:
                    PIPELINE[k] = v


# ─── v6.79: MISSING MUSIC PARTS CHECK — A SAFETY NET ACROSS COMPUTERS ─────────────────────────────
# Nov 11–17: no helper put a single voice-removed part set into Drive. Every Sent-parts manifest
# came from ANDERSONSRIG, whose status file stopped on Nov 10 (computer off). Quiques-Mach-1 (Demucs)
# recorded whistleface Fri/Sat/Sun, dj_sweettooth, sweetdeesauce and lilypita and sent their
# originals, but never their parts; macbookpro and Silver Bullet recorded most of the same streams
# and did not send parts either. Each computer only ever looked at its own after-stream job, so a
# stream nobody delivered just stayed without music. Now every helper (v6.79+) looks, every ~10 min,
# at the stream recordings in ~/TwitchRecordings that ended 4 h to 3 days ago and that this computer
# did not already process (no -music file, no Drive send / covered / failed entry, no job queued):
# if no computer's music parts for that broadcast are in the Drive target (Sent-parts manifests, or
# part files named after that streamer + day, including hand-made ones), it removes the voice →
# splits → sends the parts itself, the normal after-stream way (All voices with Demucs, else Fast;
# the v6.50/v6.74 one-copy checks still run right before sending). Computers that see the same
# missing stream take turns: each lists it in its status file (missingParts.pending), a Demucs
# computer goes first, then by name, the next one waits 1 h more; nobody starts while another
# computer that recorded the stream is still removing voice (up to 12 h). One stream at a time,
# only when no other voice removal is queued here, never for a streamer whose "remove voice → Drive"
# is off on this computer, at most once per stream. Env TWITCH_RECORDER_MISSING_PARTS=0 turns it
# off; TWITCH_RECORDER_MISSING_PARTS_AFTER_SECS (default 14400) / _MAX_AGE_SECS (259200) /
# _SLOT_SECS (3600) tune it.
MISSING_PARTS_ENV_OFF = (os.environ.get("TWITCH_RECORDER_MISSING_PARTS") or "").strip().lower() in (
    "0", "off", "false", "no")
MISSING_PARTS_AFTER_SECS = _env_secs("TWITCH_RECORDER_MISSING_PARTS_AFTER_SECS", 4 * 3600, 0)
MISSING_PARTS_MAX_AGE_SECS = _env_secs("TWITCH_RECORDER_MISSING_PARTS_MAX_AGE_SECS", 3 * 86400, 3600)
MISSING_PARTS_SLOT_SECS = _env_secs("TWITCH_RECORDER_MISSING_PARTS_SLOT_SECS", 3600, 0)
MISSING_PARTS_TICK_SECS = _env_secs("TWITCH_RECORDER_MISSING_PARTS_TICK_SECS", 600, 5)
MISSING_PARTS_GAP_SECS = 45 * 60  # segments of one broadcast closer than this = one stream
MISSING_PARTS_MIN_UPTIME_SECS = 15 * 60  # let resume / crash recovery / the page act first
MISSING_PARTS_PEER_BUSY_MAX_SECS = 12 * 3600
MISSING_PARTS_MIN_VERSION = (6, 79)
MISSING_PARTS_KEEP_SECS = 7 * 86400
_MISSING_PARTS_EXTS = (".ogg", ".ts", ".mp4", ".m4a", ".mkv", ".webm", ".aac", ".flv", ".opus")
MISSING_PARTS_STATE = {"lastCheckAt": 0.0, "pending": [], "lastError": None, "started": 0}


def missing_parts_enabled():
    return not MISSING_PARTS_ENV_OFF


def _local_stream_groups(now=None):
    """This computer's finished stream recordings, grouped into broadcasts (segments < 45 min apart)."""
    now = time.time() if now is None else now
    by_user = {}
    try:
        items = list(REC_DIR.iterdir())
    except OSError:
        return []
    for p in items:
        nm = p.name
        if nm.startswith(".") or p.suffix.lower() not in _MISSING_PARTS_EXTS:
            continue
        if is_music_export_name(nm) or is_seamless_export_name(nm):
            continue
        u, st = parse_recording_stamp(nm)
        if not u or not st:
            continue
        try:
            s = p.stat()
            if not p.is_file() or s.st_size <= SCRUB_MAX_BYTES:
                continue
        except OSError:
            continue
        by_user.setdefault(u.lower(), []).append((float(st), float(s.st_mtime), nm))
    groups = []
    for u, files in by_user.items():
        files.sort()
        cur = None
        for st, mt, nm in files:
            if cur and st - cur["end"] <= MISSING_PARTS_GAP_SECS:
                cur["segments"].append(nm)
                cur["end"] = max(cur["end"], mt)
                continue
            cur = {"username": u, "segments": [nm], "start": st, "end": max(mt, st)}
            groups.append(cur)
    for g in groups:
        g["durationSecs"] = max(60.0, g["end"] - g["start"])
        g["base"] = music_base_stem(g["segments"][0])
    groups.sort(key=lambda g: g["start"])
    return groups


def _group_handled_here(g):
    """True when this computer already processed / is processing / gave up on this broadcast."""
    segs = set(g.get("segments") or [])
    if segs & PIPELINE_SEEN:
        return True
    bases = {music_base_stem(s) for s in segs}
    with PIPELINE_LOCK:
        if segs & set((PIPELINE.get("pendingJobs") or {}).keys()):
            return True
        if segs & set((PIPELINE.get("partsSweep") or {}).keys()):
            return True
        if bases & set((PIPELINE.get("deliveries") or {}).keys()):
            return True
        for v in (PIPELINE.get("voiceFailures") or {}).values():
            if isinstance(v, dict) and (v.get("name") in segs or segs & set(v.get("segments") or [])):
                return True
    with MUSIC_JOBS_LOCK:
        for j in MUSIC_JOBS.values():
            if j.get("name") in segs or segs & set(j.get("segments") or []):
                return True
    for s in segs:
        if find_existing_sibling(s, "music"):
            return True
    return False


def _part_name_prefixes(user, start):
    """Lower-case Drive name prefixes a music part set of this broadcast may have (local + UTC day)."""
    out = set()
    u = str(user or "").lower()
    lt = time.localtime(start)
    out.add(f"{u}-{time.strftime('%Y-%m-%d', lt)}-{_WEEKDAYS_EN[lt.tm_wday]}".lower())  # v6.67 (+ "Hybrid")
    for tm in (lt, time.gmtime(start)):  # whistleface_20261114-161033-music-part1of3 (UTC or local)
        out.add(f"{u}_{time.strftime('%Y%m%d', tm)}-")
    return out


def drive_music_parts_for(target, user, start, duration, names=None):
    """('sent'|'sending'|'named', who) when music parts for this broadcast are (being) put in Drive by
    any computer or by hand; (None, None) when Drive has none."""
    kind, doc = find_other_copy(target, user, start, duration)
    if kind:
        return kind, doc.get("computer")
    pres = _part_name_prefixes(user, start)
    if names is None:
        try:
            names = [p.name for p in Path(target).iterdir()]
        except OSError:
            names = []
    owners = None
    for nm in names:
        low = str(nm).lower()
        if "part" not in low or not any(low.startswith(px) for px in pres):
            continue
        if owners is None:
            owners = {}
            for d in _read_sent_manifests(target):
                for p in d.get("parts") or []:
                    if isinstance(p, dict) and p.get("name"):
                        owners.setdefault(str(p["name"]).lower(), []).append(d)
        docs = owners.get(low) or []
        if docs and not any(_manifest_same_broadcast(d, user, start, duration) for d in docs):
            continue  # that name belongs to another broadcast the same day
        return "named", nm
    return None, None


def _manifest_same_broadcast(doc, user, start, duration):
    try:
        o_start, o_dur = float(doc.get("startEpoch")), float(doc.get("durationSecs") or 0)
    except (TypeError, ValueError):
        return False
    if str(doc.get("username") or "").lower() != str(user).lower():
        return False
    a_end, b_end = start + max(duration, 60.0), o_start + max(o_dur, 60.0)
    return min(a_end, b_end) - max(start, o_start) >= 0.5 * min(a_end - start, b_end - o_start)


def _my_parts_rank_key(user):
    q = resolve_voice_quality(None, username=user)[0]
    # v6.81: quality, then send priority (higher first), then name. Priority 0 everywhere
    # keeps the v6.79 order (Demucs first, then computer name).
    return (-_voice_rank(q), -my_send_priority(), computer_name().lower())


def _peer_missing_parts_view(target, user, start, duration, now=None):
    """(peers ahead of us in line for this broadcast, name of a peer still removing voice for it)."""
    now = time.time() if now is None else now
    mine = my_computer_names()
    me_key = _my_parts_rank_key(user)
    ahead, busy = 0, None
    try:
        folder = Path(target) / STATUS_SUBDIR
        paths = sorted(folder.glob("*.json"))
    except OSError:
        return 0, None
    for p in paths:
        if p.name.startswith("."):
            continue
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        comp = str(doc.get("computer") or "")
        if not comp or comp.lower() in mine:
            continue
        pri = _doc_send_priority(doc)
        # v6.81: a computer with a send priority (or us, when we have one) is "quiet" after
        # ~15 min. With every priority unset, the v6.79 20 min window is unchanged.
        window = PRIORITY_QUIET_SECS if (my_send_priority() != 0 or pri != 0) else ORIGINAL_PEER_FRESH_SECS
        if not _peer_status_fresh(doc, now, window):
            continue
        vr = doc.get("voiceRemoval") or {}
        if int(vr.get("running") or 0) > 0 and _peer_has_stream(doc, user, start, duration):
            busy = busy or comp
        if _parse_version_tuple(str(doc.get("helperVersion") or "0")) < MISSING_PARTS_MIN_VERSION:
            continue
        mp = doc.get("missingParts") or {}
        if not isinstance(mp, dict) or not mp.get("enabled"):
            continue
        for x in mp.get("started") or []:  # it already started voice removal for this broadcast
            if (isinstance(x, dict) and x.get("result") == "started"
                    and now - float(x.get("at") or 0) < MISSING_PARTS_PEER_BUSY_MAX_SECS
                    and _manifest_same_broadcast(x, user, start, duration)):
                busy = busy or comp
        same = False
        for x in mp.get("pending") or []:
            if not isinstance(x, dict) or str(x.get("username") or "").lower() != str(user).lower():
                continue
            if _manifest_same_broadcast({"username": x.get("username"), "startEpoch": x.get("startEpoch"),
                                         "durationSecs": x.get("durationSecs")}, user, start, duration):
                same = True
                break
        if not same:
            continue
        q = (doc.get("voiceParts") or {}).get("perUser", {}).get(str(user).lower()) or \
            (doc.get("voiceParts") or {}).get("quality")
        if (-_voice_rank(q), -pri, comp.lower()) < me_key:
            ahead += 1
    return ahead, busy


def _pipeline_jobs_busy():
    with MUSIC_JOBS_LOCK:
        return any((j.get("status") or "") in ("queued", "running") and j.get("source") == "pipeline"
                   for j in MUSIC_JOBS.values())


def _parts_sweep_prune_locked(now):
    ps = PIPELINE.setdefault("partsSweep", {})
    for k in [k for k, v in ps.items()
              if not isinstance(v, dict) or now - float(v.get("at") or 0) > MISSING_PARTS_KEEP_SECS]:
        ps.pop(k, None)
    return ps


def missing_parts_tick(now=None, uptime=None, start_fn=None, target=None):
    """One check. Returns {pending, started}. Starts at most one stream's voice removal."""
    now = time.time() if now is None else now
    uptime = (now - HELPER_STARTED_AT) if uptime is None else uptime
    out = {"pending": [], "started": None, "skipped": None}
    if MISSING_PARTS_STATE.get("pending"):  # an early return below leaves nothing stale behind
        MISSING_PARTS_STATE["pending"] = []
    if not missing_parts_enabled():
        out["skipped"] = "off"
        return out
    if uptime < MISSING_PARTS_MIN_UPTIME_SECS:
        out["skipped"] = "starting up"
        return out
    with PIPELINE_LOCK:
        if not PIPELINE.get("enabled", True):
            out["skipped"] = "auto-send off"
            return out
    if target is None:
        roots = detect_drive_roots()
        if not roots:
            out["skipped"] = "no Drive"
            return out
        target, _k, err = resolve_delivery_target(roots, create=False)
        if err or not target:
            out["skipped"] = "no Drive target"
            return out
    try:
        drive_names = [p.name for p in Path(target).iterdir()]
    except OSError as e:
        out["skipped"] = f"cannot list Drive target: {e}"
        return out
    with LOCK:
        active = set(ACTIVE.keys())
    with ORPHAN_LOCK:
        orphan = set(ORPHAN_SESSIONS.keys())
    busy_here = _pipeline_jobs_busy()
    start_fn = start_fn or start_stream_pipeline
    for g in _local_stream_groups(now):
        u = g["username"]
        age = now - g["end"]
        if age < MISSING_PARTS_AFTER_SECS or age > MISSING_PARTS_MAX_AGE_SECS:
            continue
        if u in active or u in orphan or not pipeline_enabled_for(u):
            continue
        if _group_handled_here(g):
            continue
        kind, _who = drive_music_parts_for(target, u, g["start"], g["durationSecs"], names=drive_names)
        if kind:
            continue
        ahead, busy_peer = _peer_missing_parts_view(target, u, g["start"], g["durationSecs"], now)
        due = g["end"] + MISSING_PARTS_AFTER_SECS + ahead * MISSING_PARTS_SLOT_SECS
        wait = None
        if busy_peer and now < g["end"] + MISSING_PARTS_PEER_BUSY_MAX_SECS:
            wait = f"{busy_peer} is still removing voice"
        elif now < due:
            wait = f"{ahead} computer(s) ahead — this one starts at {_fmt_clock(due)}"
        elif busy_here or out["started"]:
            wait = "after the voice removal running here"
        ent = {"base": g["base"], "username": u, "startEpoch": g["start"],
               "durationSecs": round(g["durationSecs"], 1), "endedAt": _iso_local(g["end"]),
               "segments": list(g["segments"]), "dueAt": _iso_local(due), "waiting": wait}
        if wait:
            out["pending"].append(ent)
            continue
        first = g["segments"][0]
        hrs = age / 3600.0
        with PIPELINE_LOCK:
            _parts_sweep_prune_locked(now)[first] = {
                "name": first, "base": g["base"], "username": u, "segments": list(g["segments"]),
                "startEpoch": g["start"], "durationSecs": round(g["durationSecs"], 1),
                "at": now, "atIso": _iso_local(now), "endedAt": _iso_local(g["end"]), "jobId": None,
                "result": "started"}
        try:
            jid, err = start_fn(u, list(g["segments"]),
                                reason=f"missing-parts check — no music parts in Drive {hrs:.0f} h after the stream")
        except Exception as e:
            jid, err = None, str(e)
        with PIPELINE_LOCK:
            rec = (PIPELINE.get("partsSweep") or {}).get(first) or {}
            rec.update(jobId=jid, result="started" if jid else f"not started: {err}")
        _pipeline_save()
        if jid:
            MISSING_PARTS_STATE["started"] = int(MISSING_PARTS_STATE.get("started") or 0) + 1
            log(f"missing-parts check: {g['base']} has no music parts in Drive {hrs:.1f} h after the stream "
                f"— removing voice here (job={jid})")
            out["started"] = dict(ent, jobId=jid)
            busy_here = True
        else:
            log(f"missing-parts check: could not start {g['base']}: {err}")
            if err != "already running":
                note_voice_failure(first, u, g["segments"], f"missing-parts check could not start voice removal: {err}", None)
    MISSING_PARTS_STATE.update(lastCheckAt=now, pending=out["pending"][:12], lastError=None)
    STATUS_FILE_WAKE.set()
    return out


def missing_parts_loop():
    time.sleep(max(5.0, MISSING_PARTS_MIN_UPTIME_SECS))
    while True:
        try:
            missing_parts_tick()
        except Exception as e:
            MISSING_PARTS_STATE["lastError"] = str(e)[:240]
            log(f"missing-parts check failed: {e}")
        time.sleep(MISSING_PARTS_TICK_SECS)


def missing_parts_snapshot(now=None):
    now = time.time() if now is None else now
    with PIPELINE_LOCK:
        started = [dict(v) for v in (PIPELINE.get("partsSweep") or {}).values()
                   if isinstance(v, dict) and now - float(v.get("at") or 0) <= MISSING_PARTS_KEEP_SECS]
    started.sort(key=lambda v: float(v.get("at") or 0), reverse=True)
    pend = [{k: x.get(k) for k in ("base", "username", "startEpoch", "durationSecs", "endedAt", "dueAt", "waiting")}
            for x in (MISSING_PARTS_STATE.get("pending") or [])]
    return {"enabled": missing_parts_enabled(), "afterSecs": MISSING_PARTS_AFTER_SECS,
            "lastCheckAt": _iso_local(MISSING_PARTS_STATE.get("lastCheckAt")) if MISSING_PARTS_STATE.get("lastCheckAt") else None,
            "pending": pend[:12],
            "started": [{k: v.get(k) for k in ("base", "username", "startEpoch", "durationSecs", "at", "atIso",
                                               "endedAt", "jobId", "result")}
                        for v in started[:8]],
            "lastError": MISSING_PARTS_STATE.get("lastError")}


def missing_parts_lines(mp):
    """Status-file lines (empty when there is nothing to say)."""
    if not isinstance(mp, dict) or not mp.get("enabled"):
        return []
    L = []
    pend, started = mp.get("pending") or [], mp.get("started") or []
    if pend:
        L.append(f"Music parts MISSING in Drive for {len(pend)} stream{'s' if len(pend) != 1 else ''} this computer "
                 f"recorded (no computer sent them {float(mp.get('afterSecs') or 0) / 3600:.0f} h+ after the stream) "
                 "— this computer makes them itself when it is its turn:")
        for x in pend[:6]:
            L.append(f"  parts {x.get('base')}: missing — waiting ({x.get('waiting')})")
    for x in [x for x in started if time.time() - float(x.get("at") or 0) < 86400][:4]:
        L.append(f"  parts {x.get('base')}: missing-parts check started voice removal at {x.get('atIso')}"
                 + ("" if x.get("result") == "started" else f" — {x.get('result')}"))
    return L


def _self_test_v679():
    """v6.79: missing-parts check — finds this computer's streams with no music parts anywhere in
    Drive, takes turns with peers, starts one voice removal, never twice, respects every guard."""
    import tempfile as _tmp79
    global REC_DIR, DRIVE_PARTS_DIR, PIPELINE_FILE, MISSING_PARTS_ENV_OFF
    prev_g = (REC_DIR, DRIVE_PARTS_DIR, PIPELINE_FILE, MISSING_PARTS_ENV_OFF)
    keys = ("deliveries", "partsSweep", "voiceFailures", "pendingJobs", "enabled", "users")
    with PIPELINE_LOCK:
        prev_p = {k: (json.loads(json.dumps(PIPELINE.get(k))) if k in PIPELINE else None) for k in keys}
    prev_state = json.loads(json.dumps(MISSING_PARTS_STATE))
    prev_seen = set(PIPELINE_SEEN)
    try:
        with _tmp79.TemporaryDirectory(prefix="tar-679-") as td:
            td = Path(td)
            REC_DIR = td / "rec"
            DRIVE_PARTS_DIR = REC_DIR / "Drive parts"
            PIPELINE_FILE = REC_DIR / ".drive-pipeline.json"
            target = td / "My Drive" / "Twitch"
            (target / STATUS_SUBDIR).mkdir(parents=True)
            REC_DIR.mkdir(parents=True)
            MISSING_PARTS_ENV_OFF = False
            with PIPELINE_LOCK:
                PIPELINE.update(deliveries={}, partsSweep={}, voiceFailures={}, pendingJobs={}, enabled=True, users={})
            now = time.time()

            def rec_name(user, st):
                lt = time.localtime(st)
                return f"{user}-{_WEEKDAYS_EN[lt.tm_wday]}-{time.strftime('%Y-%m-%dT%H-%M-%S', lt)}.ogg"

            def put(user, st, end):
                nm = rec_name(user, st)
                (REC_DIR / nm).write_bytes(b"r" * 20000)
                os.utime(REC_DIR / nm, (end, end))
                return nm

            s1 = now - 9 * 3600
            a1 = put("selftest679", s1, s1 + 2 * 3600)  # first segment
            a2 = put("selftest679", s1 + 2 * 3600 + 600, now - 4.5 * 3600)  # restart 10 min later → same stream
            young = put("young679", now - 3 * 3600, now - 1800)  # ended 30 min ago → not yet
            old = put("old679", now - 5 * 86400, now - 5 * 86400 + 3600)  # too old
            (REC_DIR / "selftest679-x-music.ogg").write_bytes(b"m" * 20000)  # not a recording
            groups = _local_stream_groups(now)
            g = [x for x in groups if x["username"] == "selftest679"]
            assert len(g) == 1 and g[0]["segments"] == [a1, a2], groups
            assert g[0]["base"] == Path(a1).stem
            calls = []

            def fake_start(u, segs, reason=""):
                calls.append((u, list(segs), reason))
                return f"job{len(calls)}", None

            # guards: env off, starting up
            MISSING_PARTS_ENV_OFF = True
            assert missing_parts_tick(now, uptime=10 ** 6, start_fn=fake_start, target=str(target))["skipped"] == "off"
            MISSING_PARTS_ENV_OFF = False
            assert missing_parts_tick(now, uptime=60, start_fn=fake_start, target=str(target))["skipped"] == "starting up"
            assert not calls
            # "remove voice → Drive" off for this streamer → leave it alone
            set_pipeline_user_pref("selftest679", False)
            r = missing_parts_tick(now, uptime=10 ** 6, start_fn=fake_start, target=str(target))
            assert not calls and not r["pending"], r
            set_pipeline_user_pref("selftest679", True)
            # Drive already has parts named after that streamer + day (any computer / by hand) → covered
            pre = pretty_part_prefix(Path(a1).stem)
            hand = target / f"{pre} - Hybrid Part 1 of 2.ogg"
            hand.write_bytes(b"p" * 100)
            r = missing_parts_tick(now, uptime=10 ** 6, start_fn=fake_start, target=str(target))
            assert not calls and not r["pending"], r
            hand.unlink()
            # ...but a same-day set that a manifest says is ANOTHER broadcast does not count
            other = target / f"{pre}-part 1 of 1.ogg"
            other.write_bytes(b"p" * 100)
            write_sent_manifest(str(target), "selftest679-Xxx-other", "sent",
                                parts=[{"name": other.name, "size": 100}], duration=1800,
                                user="selftest679", start=s1 - 6 * 3600, quality="better")
            mpath = target / STATUS_SUBDIR / SENT_MANIFEST_SUBDIR / f"selftest679-Xxx-other__{computer_name()}.json"
            mdoc = json.loads(mpath.read_text(encoding="utf-8"))
            mdoc["computer"] = "otherbox679"
            mpath.write_text(json.dumps(mdoc), encoding="utf-8")
            assert drive_music_parts_for(str(target), "selftest679", g[0]["start"], g[0]["durationSecs"]) == (None, None)
            # a peer (v6.79, All voices) that lists the same stream as pending and is ahead in line → wait
            peer = {"computer": "000peer679", "updatedAtEpoch": int(now), "helperVersion": "6.79",
                    "voiceParts": {"quality": "better", "perUser": {}}, "voiceRemoval": {"running": 0},
                    "missingParts": {"enabled": True, "pending": [{"username": "selftest679", "startEpoch": g[0]["start"],
                                                                     "durationSecs": g[0]["durationSecs"]}],
                                     "started": []}}
            ppath = target / STATUS_SUBDIR / "000peer679.json"
            ppath.write_text(json.dumps(peer), encoding="utf-8")
            r = missing_parts_tick(now, uptime=10 ** 6, start_fn=fake_start, target=str(target))
            assert not calls and len(r["pending"]) == 1 and "ahead" in (r["pending"][0]["waiting"] or ""), r
            snap = missing_parts_snapshot(now)
            assert snap["pending"][0]["base"] == g[0]["base"]
            doc = build_status_doc()
            assert doc["missingParts"]["pending"], doc.get("missingParts")
            txt = render_status_text(doc)
            assert "Music parts MISSING in Drive for 1 stream" in txt and f"parts {g[0]['base']}: missing" in txt, txt
            json.dumps(doc)
            # its turn comes one slot later
            r = missing_parts_tick(g[0]["end"] + MISSING_PARTS_AFTER_SECS + MISSING_PARTS_SLOT_SECS + 5,
                                   uptime=10 ** 6, start_fn=fake_start, target=str(target))
            assert len(calls) == 1 and calls[0][1] == [a1, a2], calls  # one slot (1 h) after the peer ahead
            calls.clear()
            with PIPELINE_LOCK:
                PIPELINE["partsSweep"] = {}
            # a peer that already started it (or is still removing voice for it) → wait
            peer["missingParts"] = {"enabled": True, "pending": [],
                                    "started": [{"username": "selftest679", "startEpoch": g[0]["start"],
                                                 "durationSecs": g[0]["durationSecs"], "at": now - 60, "result": "started"}]}
            ppath.write_text(json.dumps(peer), encoding="utf-8")
            r = missing_parts_tick(now, uptime=10 ** 6, start_fn=fake_start, target=str(target))
            assert not calls and "still removing voice" in (r["pending"][0]["waiting"] or ""), r
            peer["missingParts"] = {"enabled": True, "pending": [], "started": []}
            peer["voiceRemoval"] = {"running": 1}
            peer["recentRecordings"] = [{"name": rec_name("selftest679", s1 + 30)}]
            ppath.write_text(json.dumps(peer), encoding="utf-8")
            r = missing_parts_tick(now, uptime=10 ** 6, start_fn=fake_start, target=str(target))
            assert not calls and r["pending"], r
            ppath.unlink()
            # nobody has it → start it here, exactly once, both segments, nothing else
            r = missing_parts_tick(now, uptime=10 ** 6, start_fn=fake_start, target=str(target))
            assert len(calls) == 1 and calls[0][0] == "selftest679" and calls[0][1] == [a1, a2], calls
            assert "missing-parts check" in calls[0][2] and r["started"]["jobId"] == "job1"
            assert not any(c[0] in ("young679", "old679") for c in calls)
            r = missing_parts_tick(now + 700, uptime=10 ** 6, start_fn=fake_start, target=str(target))
            assert len(calls) == 1, calls  # never twice
            saved = json.loads(PIPELINE_FILE.read_text(encoding="utf-8"))
            assert a1 in saved.get("partsSweep", {})
            snap = missing_parts_snapshot(now)
            assert snap["started"][0]["base"] == g[0]["base"] and snap["started"][0]["result"] == "started"
            assert "missing-parts check started voice removal" in "\n".join(missing_parts_lines(snap))
            # handled here already (a -music file / a delivery entry) → never picked up
            with PIPELINE_LOCK:
                PIPELINE["partsSweep"] = {}
            (REC_DIR / f"{Path(a1).stem}-music.ogg").write_bytes(b"m" * 20000)
            r = missing_parts_tick(now, uptime=10 ** 6, start_fn=fake_start, target=str(target))
            assert len(calls) == 1 and not r["pending"], r
            (REC_DIR / f"{Path(a1).stem}-music.ogg").unlink()
            with PIPELINE_LOCK:
                PIPELINE["deliveries"] = {Path(a1).stem: {"base": Path(a1).stem, "status": "covered"}}
            r = missing_parts_tick(now, uptime=10 ** 6, start_fn=fake_start, target=str(target))
            assert len(calls) == 1 and not r["pending"], r
            # a start that fails is kept visible (v6.78 failure list)
            with PIPELINE_LOCK:
                PIPELINE["deliveries"] = {}

            def bad_start(u, segs, reason=""):
                return None, "ffmpeg not installed"
            missing_parts_tick(now, uptime=10 ** 6, start_fn=bad_start, target=str(target))
            assert any(v["name"] == a1 for v in voice_failures_snapshot()), voice_failures_snapshot()
            assert "missingParts" in _pipeline_health_summary()
            assert not missing_parts_lines({"enabled": False, "pending": [{"base": "x"}]})
    finally:
        REC_DIR, DRIVE_PARTS_DIR, PIPELINE_FILE, MISSING_PARTS_ENV_OFF = prev_g
        MISSING_PARTS_STATE.clear()
        MISSING_PARTS_STATE.update(prev_state)
        PIPELINE_SEEN.clear()
        PIPELINE_SEEN.update(prev_seen)
        with PIPELINE_LOCK:
            for k, v in prev_p.items():
                if v is None:
                    PIPELINE.pop(k, None)
                else:
                    PIPELINE[k] = v


def _pipeline_retry_snapshot():
    with PIPELINE_LOCK:
        out = dict(PIPELINE_RETRY_STATS)
    out.update(maxRetries=PIPELINE_RETRIES, delays=list(PIPELINE_RETRY_DELAYS),
               chunkRetries=DEMUCS_CHUNK_RETRIES, chunkRetriesUsed=_CHUNK_RETRY_STATS["retries"],
               chunksSaved=_CHUNK_RETRY_STATS["saved"])
    with MUSIC_JOBS_LOCK:
        out["waiting"] = [{"name": j.get("name"), "retryAt": j.get("retryAt"), "tries": j.get("autoRetries"),
                           "lastError": (j.get("lastError") or "")[:200]}
                          for j in MUSIC_JOBS.values()
                          if j.get("phase") == "retry-wait" and (j.get("status") or "") == "queued"]
    return out


def split_worker(job_id):
    progress = _pipeline_progress(job_id)
    try:
        _set_music_job(job_id, status="running")
        src = REC_DIR / _job_get(job_id, "musicName")
        base, names, part_secs, st, msg = _split_and_deliver(job_id, src, "manual", progress, pct=10)
        _set_music_job(job_id, status="done", phase="done", progress=msg, progressPct=100,
                       deliveryStatus=st, error=None, finishedAt=time.time())
    except _JobCancelled:
        _finalize_cancelled_music_job(job_id)
    except Exception as e:
        _set_music_job(job_id, status="error", progress="Error", error=str(e) or type(e).__name__,
                       finishedAt=time.time())


def _new_job(name, display, source, target, **extra):
    job_id = uuid.uuid4().hex[:12]
    job = {
        "jobId": job_id, "status": "queued", "progress": "Queued…", "progressPct": 0,
        "error": None, "name": name, "displayName": display, "source": source,
        "outputName": None, "outputUrl": None, "vocalsName": None, "vocalsUrl": None,
        "startedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    job.update(extra)
    with MUSIC_JOBS_LOCK:
        MUSIC_JOBS[job_id] = job
    threading.Thread(target=target, args=(job_id,), daemon=True, name=f"{source}-{job_id}").start()
    return job_id


# ─── v6.44: RESUME AFTER-STREAM JOBS INTERRUPTED BY A HELPER RESTART ─────
# Voice removal runs for hours after a stream. If the helper quits mid-job (crash, reboot, power
# blip, macOS killing it, manual restart) the job used to vanish from memory and that stream was
# never voice-removed or sent to Drive. Queued/running stream jobs are now persisted in
# .drive-pipeline.json and re-queued on startup (max PIPELINE_RESUME_MAX tries, newer than
# PIPELINE_RESUME_MAX_AGE_SECS). Finished, cancelled or failed jobs are dropped from the list.
PIPELINE_RESUME_MAX = int(os.environ.get("TWITCH_RECORDER_PIPELINE_RESUME_MAX") or 3)
PIPELINE_RESUME_MAX_AGE_SECS = int(os.environ.get("TWITCH_RECORDER_PIPELINE_RESUME_MAX_AGE_SECS") or 3 * 86400)
PIPELINE_RESUME_DELAY_SECS = float(os.environ.get("TWITCH_RECORDER_PIPELINE_RESUME_DELAY") or 20)


def _pending_job_put(first, username, segs, redo, reason, fallback=False):
    with PIPELINE_LOCK:
        pj = PIPELINE.setdefault("pendingJobs", {})
        prev = pj.get(first) if isinstance(pj.get(first), dict) else {}
        pj[first] = {"segments": list(segs), "username": username, "redo": bool(redo),
                     "reason": reason, "queuedAt": prev.get("queuedAt") or time.time(),
                     "attempts": int(prev.get("attempts") or 0) + 1}
        if fallback or prev.get("fastFallback"):  # v6.78: a restart keeps the Fast fallback
            pj[first]["fastFallback"] = True
        for k in ("errorRetries", "lastError", "musicMade"):  # v6.61: keep the auto-retry state
            if prev.get(k) is not None:
                pj[first][k] = prev.get(k)
    _pipeline_save()


def _pending_job_drop(first):
    if not first:
        return
    with PIPELINE_LOCK:
        pj = PIPELINE.get("pendingJobs") or {}
        if first not in pj:
            return
        pj.pop(first, None)
    _pipeline_save()


def resume_pending_pipeline_jobs(now=None):
    """Startup: re-queue stream jobs interrupted by the last helper stop. Returns resumed names."""
    now = now or time.time()
    with PIPELINE_LOCK:
        items = list((PIPELINE.get("pendingJobs") or {}).items())
    resumed, dropped = [], []
    for first, ent in items:
        segs = [basename_of(x) for x in (ent.get("segments") or []) if isinstance(x, str)]
        on_disk = [x for x in segs if x and (REC_DIR / x).is_file()]
        age = now - float(ent.get("queuedAt") or 0)
        if (not on_disk or int(ent.get("attempts") or 0) >= PIPELINE_RESUME_MAX
                or age > PIPELINE_RESUME_MAX_AGE_SECS):
            dropped.append(first)
            continue
        user = ent.get("username") or ""
        fb = bool(ent.get("fastFallback"))  # v6.78
        jid, err = start_stream_pipeline(user, on_disk, redo=bool(ent.get("redo")),
                                         reason="resumed after helper restart",
                                         quality="fast" if fb else None, fallback=fb)
        if jid:
            resumed.append(first)
        else:
            log(f"pipeline resume skipped {first}: {err}")
            if err == "no segments":
                dropped.append(first)
    for d in dropped:
        log(f"pipeline resume: dropping stale pending job {d}")
        _pending_job_drop(d)
    if resumed:
        log(f"pipeline resume: re-queued {len(resumed)} interrupted job(s): {resumed}")
    return resumed


def start_stream_pipeline(username, segments, redo=False, reason="stream-end", quality=None, fallback=False):
    segs = [basename_of(s) for s in (segments or []) if s]
    segs = [s for s in segs if s and not is_music_export_name(s) and not is_seamless_export_name(s)]
    if not segs:
        return None, "no segments"
    first = segs[0]
    with MUSIC_JOBS_LOCK:
        for jid, job in MUSIC_JOBS.items():
            if (job.get("status") or "") in ("queued", "running") and (
                job.get("name") == first or first in (job.get("segments") or [])
            ):
                return jid, "already running"
    if not which_ffmpeg():
        return None, "ffmpeg not installed"
    if quality == "fast" and fallback:  # v6.78: Fast fallback after All voices / Talk only failed
        eff_q, q_note = "fast", "All voices failed on this computer — Fast (ffmpeg) fallback"
    else:
        eff_q, q_note = resolve_voice_quality(None, username=username)  # v6.72: All voices default
    if not eff_q:
        return None, q_note or "voice removal unavailable"
    PIPELINE_SEEN.add(first)
    # name = first segment so History / Auto Music see it as that recording's Music-only job
    jid = _new_job(first, first, "pipeline", pipeline_worker, segments=segs, username=username,
                   redo=bool(redo), reason=reason, quality=eff_q, qualityNote=q_note,
                   fastFallback=bool(fallback))
    try:
        _pending_job_put(first, username, segs, redo, reason, fallback=bool(fallback))
    except Exception as e:
        log(f"pipeline pending-save failed: {e}")
    log(f"pipeline queued job={jid} user={username} segments={segs} quality={eff_q} ({reason})")
    return jid, None


def _on_session_finalized(username, segments, reason="stream-end"):
    """Called from remember_session_segments (maybe holding LOCK) — never blocks."""
    segs = [s for s in (segments or []) if s]
    if not segs or not (pipeline_enabled_for(username) or original_enabled_for(username)):
        return
    if segs[0] in PIPELINE_SEEN:
        return
    PIPELINE_SEEN.add(segs[0])

    def run():
        time.sleep(PIPELINE_START_DELAY_SECS)  # let streamlink finish flushing
        # v6.38: 1) original(s) → Drive straight away (local copy is never touched)
        if original_enabled_for(username):
            queued = [n for n in segs if register_original(n, username, "stream")]
            if queued:
                log(f"originals queued for Drive user={username}: {queued}")
                request_delivery(None)
        # 2) then remove voice → split → parts to Drive (the job waits for the originals)
        if not pipeline_enabled_for(username):
            return
        jid, err = start_stream_pipeline(username, segs, reason=reason)
        if err and not jid:
            log(f"pipeline not started for {username}: {err}")
            if err != "already running":  # v6.78: keep it visible (status file / page)
                note_voice_failure(segs[0], username, segs, f"voice removal did not start: {err}", None)

    threading.Thread(target=run, daemon=True, name=f"pipeline-trigger-{username}").start()


# ─── v6.53: RECOVER RECORDINGS CUT OFF BY A HELPER CRASH / REBOOT / POWER LOSS ─────
# The after-stream steps (original → Drive, voice removal, ~35-min parts → Drive) only started when
# a recording session ended *inside the same helper process* (v6.44 only resumes jobs that had
# already been queued). If the helper was killed, crashed, or the computer rebooted / lost power /
# was force-restarted for Windows updates mid-stream, the segments recorded so far were never
# processed or sent — and when Auto-Rec / solo-watch picked the still-live stream back up, the new
# session's parts only covered the part after the restart. Now every established segment is noted
# in .drive-pipeline.json (liveSessions); a normal end clears it. On the next start:
#   • if the same streamer is recorded again within ~1 h of the cut-off segment's last write, the
#     old segments are put in front of the new session, so the parts cover the whole broadcast;
#   • otherwise, ~5 min after start (time for the page / solo-watch to reconnect), the cut-off
#     segments are finalized on their own — original + voice removal + parts to Drive as usual.
# Files still being written (a surviving streamlink) are waited on, never merged mid-write.
# Nothing is deleted. Entries older than 3 days, or whose files are gone / already processed, drop.
LIVE_RECOVER_DELAY_SECS = _env_secs("TWITCH_RECORDER_RECOVER_DELAY_SECS", 300, 0)
LIVE_RECOVER_MERGE_GAP_SECS = _env_secs("TWITCH_RECORDER_RECOVER_MERGE_GAP_SECS", 3600, 0)
LIVE_RECOVER_QUIET_SECS = _env_secs("TWITCH_RECORDER_RECOVER_QUIET_SECS", 120, 0)
LIVE_RECOVER_MAX_AGE_SECS = _env_secs("TWITCH_RECORDER_RECOVER_MAX_AGE_SECS", 3 * 86400, 60)
LIVE_RECOVER_TICK_SECS = _env_secs("TWITCH_RECORDER_RECOVER_TICK_SECS", 30, 1)
LIVE_RECOVER_LOG = []  # last few recover actions (shown in /api/health.recoveredSessions)
ORPHAN_SESSIONS = {}  # username -> entry from the previous process (claimed / finalized here)
ORPHAN_LOCK = threading.Lock()
MY_RUN_ID = f"{os.getpid()}-{int(time.time())}"


def _live_note(action, username, segs, detail=""):
    LIVE_RECOVER_LOG.append({"at": time.time(), "action": action, "username": username,
                             "segments": list(segs)[:20], "detail": detail})
    del LIVE_RECOVER_LOG[:-10]
    log(f"recover: {action} {username} {list(segs)}" + (f" — {detail}" if detail else ""))
    STATUS_FILE_WAKE.set()


def live_session_touch(username, gen):
    """Persist this session's segments (finished + current) so a crash can't orphan them."""
    try:
        with LOCK:
            rec = ACTIVE.get(username)
            if not rec or rec.get("gen") != gen:
                return
            names = [n for n in (rec.get("sessionSegments") or []) if n]
            cur = basename_of(rec.get("file") or "")
            if cur and cur not in names:
                names.append(cur)
            started = rec.get("sessionStartedAt") or ""
        names = [n for n in names if not is_music_export_name(n) and not is_seamless_export_name(n)]
        if not names:
            return
        with PIPELINE_LOCK:
            ls = PIPELINE.setdefault("liveSessions", {})
            ls[username] = {"segments": names, "run": MY_RUN_ID, "gen": gen,
                            "sessionStartedAt": started, "updatedAt": time.time()}
        _pipeline_save()
    except Exception as e:
        log(f"live-session note failed for {username}: {e}")


def live_session_forget(username, segs):
    """Session finalized normally. May run while LOCK is held → save on a side thread."""
    def run():
        with PIPELINE_LOCK:
            ls = PIPELINE.get("liveSessions") or {}
            ent = ls.get(username)
            if not ent or ent.get("run") != MY_RUN_ID:
                return
            if segs and not (set(ent.get("segments") or []) & set(segs)):
                return  # a newer session for this streamer already took the slot
            ls.pop(username, None)
        _pipeline_save()
    threading.Thread(target=run, daemon=True, name=f"live-forget-{username}").start()


def load_orphan_sessions():
    """Startup (after _pipeline_load): sessions a previous helper process never finished."""
    with PIPELINE_LOCK:
        ls = PIPELINE.get("liveSessions") if isinstance(PIPELINE.get("liveSessions"), dict) else {}
        found = {str(u).lower(): dict(e) for u, e in ls.items()
                 if isinstance(e, dict) and e.get("run") != MY_RUN_ID and safe_username(str(u).lower())
                 and isinstance(e.get("segments"), list)}
    with ORPHAN_LOCK:
        ORPHAN_SESSIONS.clear()
        ORPHAN_SESSIONS.update(found)
    if found:
        log(f"recover: {len(found)} recording session(s) were cut off when the helper last stopped — "
            + ", ".join(f"{u} ({len(e['segments'])} segment(s))" for u, e in found.items()))
    return list(found)


def _orphan_drop_persisted(username, ent):
    with PIPELINE_LOCK:
        ls = PIPELINE.get("liveSessions") or {}
        cur = ls.get(username)
        if cur and cur.get("run") == ent.get("run"):
            ls.pop(username, None)
    _pipeline_save()


def _orphan_files(ent):
    """[(name, size, mtime)] of the orphan's segments still on disk (crumbs skipped)."""
    out = []
    for n in ent.get("segments") or []:
        n = basename_of(n)
        if not n or is_music_export_name(n) or is_seamless_export_name(n):
            continue
        try:
            st = (REC_DIR / n).stat()
        except OSError:
            continue
        if st.st_size > SCRUB_MAX_BYTES:
            out.append((n, int(st.st_size), float(st.st_mtime)))
    return out


def _orphan_already_handled(username, names):
    if not names:
        return "no segments on disk"
    first = names[0]
    if first in PIPELINE_SEEN:
        return "already queued"
    with PIPELINE_LOCK:
        if first in (PIPELINE.get("pendingJobs") or {}):
            return "already queued"
        if music_base_stem(first) in (PIPELINE.get("deliveries") or {}):
            return "already processed"
    with MUSIC_JOBS_LOCK:
        for job in MUSIC_JOBS.values():
            if job.get("name") == first or first in (job.get("segments") or []):
                return "already queued"
    return None


def claim_orphan_segments(username, now=None):
    """A new session for `username` starts: hand back the cut-off segments of the same broadcast
    (quiet for LIVE_RECOVER_QUIET_SECS, last write within LIVE_RECOVER_MERGE_GAP_SECS)."""
    now = time.time() if now is None else now
    u = (username or "").lower()
    with ORPHAN_LOCK:
        ent = ORPHAN_SESSIONS.get(u)
    if not ent:
        return []
    files = _orphan_files(ent)
    names = [f[0] for f in files]
    if _orphan_already_handled(u, names):
        return []
    last = max(f[2] for f in files)
    if now - last < LIVE_RECOVER_QUIET_SECS:
        return []  # still being written (a surviving streamlink) — recovery loop handles it later
    if now - last > LIVE_RECOVER_MERGE_GAP_SECS:
        return []  # an older broadcast — finalized on its own by the recovery loop
    with ORPHAN_LOCK:
        if ORPHAN_SESSIONS.get(u) is not ent:
            return []
        ORPHAN_SESSIONS.pop(u, None)
    _orphan_drop_persisted(u, ent)
    _live_note("joined to new recording", u, names,
               f"cut off {int((now - last) / 60)} min ago; parts will cover the whole stream")
    return names


def recover_orphan_sessions(now=None, uptime=None, finalize=None):
    """Recovery tick: finalize cut-off sessions nobody picked back up. Returns [(user, action)]."""
    now = time.time() if now is None else now
    uptime = (now - HELPER_STARTED_AT) if uptime is None else uptime
    finalize = finalize or (lambda u, segs: remember_session_segments(
        u, segs, reason="recovered after helper/computer restart"))
    done = []
    with ORPHAN_LOCK:
        items = list(ORPHAN_SESSIONS.items())
    for u, ent in items:
        files = _orphan_files(ent)
        names = [f[0] for f in files]
        why = _orphan_already_handled(u, names)
        last = max((f[2] for f in files), default=0.0)
        if not why and now - last > LIVE_RECOVER_MAX_AGE_SECS:
            why = "older than 3 days"
        if why:
            with ORPHAN_LOCK:
                ORPHAN_SESSIONS.pop(u, None)
            _orphan_drop_persisted(u, ent)
            log(f"recover: dropping cut-off session {u}: {why}")
            done.append((u, "dropped"))
            continue
        if now - last < LIVE_RECOVER_QUIET_SECS:
            continue  # still growing — wait
        if uptime < LIVE_RECOVER_DELAY_SECS:
            with LOCK:
                recording_now = u in ACTIVE
            if not recording_now:
                continue  # give the page / solo-watch time to pick a still-live stream back up
        with LOCK:
            rec = ACTIVE.get(u)
            active_segs = set(rec.get("sessionSegments") or []) if rec else set()
        if active_segs & set(names):
            with ORPHAN_LOCK:
                ORPHAN_SESSIONS.pop(u, None)
            _orphan_drop_persisted(u, ent)
            done.append((u, "joined"))
            continue
        with ORPHAN_LOCK:
            if ORPHAN_SESSIONS.get(u) is not ent:
                continue
            ORPHAN_SESSIONS.pop(u, None)
        _orphan_drop_persisted(u, ent)
        _live_note("finalized cut-off recording", u, names,
                   "original + voice removal + parts to Drive (as if the stream had ended normally)")
        try:
            finalize(u, names)
        except Exception as e:
            log(f"recover: finalize failed for {u}: {e}")
        done.append((u, "finalized"))
    return done


def orphan_recovery_loop():
    while True:
        with ORPHAN_LOCK:
            pending = bool(ORPHAN_SESSIONS)
        if not pending:
            return
        time.sleep(LIVE_RECOVER_TICK_SECS)
        try:
            recover_orphan_sessions()
        except Exception as e:
            log(f"recover tick failed: {e}")


def recovery_snapshot():
    with ORPHAN_LOCK:
        pend = {u: len(e.get("segments") or []) for u, e in ORPHAN_SESSIONS.items()}
    return {"pending": pend, "recent": [dict(x) for x in LIVE_RECOVER_LOG[-5:]]}


def _self_test_orphan_recovery():
    """v6.53: cut-off sessions are joined to a new recording or finalized on their own."""
    import tempfile as _tmp_or
    global REC_DIR, PIPELINE_FILE
    prev_rec, prev_pf = REC_DIR, PIPELINE_FILE
    with PIPELINE_LOCK:
        prev_ls = dict(PIPELINE.get("liveSessions") or {})
    with ORPHAN_LOCK:
        prev_or = dict(ORPHAN_SESSIONS)
    prev_log = list(LIVE_RECOVER_LOG)
    try:
        with _tmp_or.TemporaryDirectory(prefix="tar-recover-") as td:
            REC_DIR = Path(td)
            PIPELINE_FILE = REC_DIR / ".drive-pipeline.json"
            now = time.time()
            a = "whistleface-Fri-2026-10-16T19-00-00.ogg"
            b = "whistleface-Fri-2026-10-16T20-10-00.ogg"
            for n in (a, b):
                (REC_DIR / n).write_bytes(b"x" * (SCRUB_MAX_BYTES + 10))
                os.utime(REC_DIR / n, (now - 600, now - 600))
            with PIPELINE_LOCK:
                PIPELINE["liveSessions"] = {
                    "whistleface": {"segments": [a, b], "run": "old-run", "gen": 1, "updatedAt": now - 900},
                    "ghostuser": {"segments": ["ghostuser-Fri-2026-10-16T19-00-00.ogg"], "run": "old-run"},
                    "mine": {"segments": [a], "run": MY_RUN_ID},  # this process — not an orphan
                }
            assert sorted(load_orphan_sessions()) == ["ghostuser", "whistleface"]
            # still being written → no merge
            os.utime(REC_DIR / b, (now - 30, now - 30))
            assert claim_orphan_segments("whistleface", now=now) == []
            os.utime(REC_DIR / b, (now - 600, now - 600))
            # too long ago for the same broadcast → no merge
            assert claim_orphan_segments("whistleface", now=now + 2 * 3600) == []
            # same broadcast → joined in order, persisted entry cleared
            assert claim_orphan_segments("whistleface", now=now) == [a, b]
            with PIPELINE_LOCK:
                assert "whistleface" not in PIPELINE["liveSessions"]
            assert claim_orphan_segments("whistleface", now=now) == []
            # finalize path: before the delay nothing happens; after it the session is finalized
            with ORPHAN_LOCK:
                ORPHAN_SESSIONS["whistleface"] = {"segments": [a, b], "run": "old-run"}
            got = []
            r = recover_orphan_sessions(now=now, uptime=10, finalize=lambda u, s: got.append((u, s)))
            assert ("ghostuser", "dropped") in r and not got, (r, got)  # files gone → dropped
            r = recover_orphan_sessions(now=now, uptime=LIVE_RECOVER_DELAY_SECS + 1,
                                        finalize=lambda u, s: got.append((u, s)))
            assert got == [("whistleface", [a, b])] and r == [("whistleface", "finalized")], (r, got)
            assert recovery_snapshot()["pending"] == {}
            # already processed (delivery exists) → dropped, not re-sent
            with ORPHAN_LOCK:
                ORPHAN_SESSIONS["whistleface"] = {"segments": [a], "run": "old-run"}
            with PIPELINE_LOCK:
                prev_del = PIPELINE["deliveries"].get(music_base_stem(a))
                PIPELINE["deliveries"][music_base_stem(a)] = {"status": "sent"}
            try:
                got.clear()
                r = recover_orphan_sessions(now=now, uptime=9999, finalize=lambda u, s: got.append((u, s)))
                assert r == [("whistleface", "dropped")] and not got, (r, got)
            finally:
                with PIPELINE_LOCK:
                    if prev_del is None:
                        PIPELINE["deliveries"].pop(music_base_stem(a), None)
                    else:
                        PIPELINE["deliveries"][music_base_stem(a)] = prev_del
        # restart-grace clock label is a wall-clock time again (v6.52 had shadowed it)
        lbl = _clock_label(time.mktime((2026, 10, 16, 21, 14, 0, 0, 0, -1)))
        assert lbl == "9:14 PM", lbl
        assert "until 9:14 PM" in grace_wait_msg("x", time.mktime((2026, 10, 16, 21, 14, 0, 0, 0, -1)), None)
    finally:
        REC_DIR, PIPELINE_FILE = prev_rec, prev_pf
        with PIPELINE_LOCK:
            PIPELINE["liveSessions"] = prev_ls
        with ORPHAN_LOCK:
            ORPHAN_SESSIONS.clear()
            ORPHAN_SESSIONS.update(prev_or)
        LIVE_RECOVER_LOG[:] = prev_log


def _self_test_claimed_unstarted():
    """v6.54: claimed cut-off segments are finalized when the resumed recording never starts,
    and are re-noted (liveSessions, this run) as soon as they are claimed."""
    import tempfile as _tmp_cu
    global REC_DIR, PIPELINE_FILE, RETRY_BACKOFFS, spawn_streamlink, remember_session_segments
    prev = (REC_DIR, PIPELINE_FILE, RETRY_BACKOFFS, spawn_streamlink, remember_session_segments)
    with PIPELINE_LOCK:
        prev_ls = dict(PIPELINE.get("liveSessions") or {})
    with ORPHAN_LOCK:
        prev_or = dict(ORPHAN_SESSIONS)
    prev_log = list(LIVE_RECOVER_LOG)
    u = "selftestclaim"
    got = []
    try:
        with _tmp_cu.TemporaryDirectory(prefix="tar-claim-") as td:
            REC_DIR = Path(td)
            PIPELINE_FILE = REC_DIR / ".drive-pipeline.json"
            now = time.time()
            a = f"{u}-Fri-2026-10-23T19-00-00.ogg"
            (REC_DIR / a).write_bytes(b"x" * (SCRUB_MAX_BYTES + 10))
            os.utime(REC_DIR / a, (now - 600, now - 600))
            with ORPHAN_LOCK:
                ORPHAN_SESSIONS.clear()
                ORPHAN_SESSIONS[u] = {"segments": [a], "run": "old-run"}
            with PIPELINE_LOCK:
                PIPELINE["liveSessions"] = {u: {"segments": [a], "run": "old-run"}}

            def _no_streamlink(cmd):
                raise OSError("self-test: streamlink unavailable")
            spawn_streamlink = _no_streamlink
            RETRY_BACKOFFS = ()  # give up on the first failed start
            remember_session_segments = lambda user, segs, reason="stream-end": got.append((user, list(segs), reason))
            with LOCK:
                ACTIVE.pop(u, None)
                gen = GEN.get(u, 0) + 1
                GEN[u] = gen
                ACTIVE[u] = {"proc": None, "file": "", "want": True, "gen": gen, "starting": True,
                             "retrying": False, "supervised": False, "sessionSegments": [],
                             "sessionStartedAt": ""}
            claimed = claim_orphan_segments(u)
            assert claimed == [a], claimed
            with LOCK:
                ACTIVE[u]["sessionSegments"] = list(claimed)
            live_session_touch(u, gen)
            with PIPELINE_LOCK:
                ent = dict((PIPELINE.get("liveSessions") or {}).get(u) or {})
            assert ent.get("run") == MY_RUN_ID and ent.get("segments") == [a], ent  # re-noted
            record_supervisor(u, "audio_only", gen)  # streamlink fails → slot dropped
            with LOCK:
                assert u not in ACTIVE
            assert got == [(u, [a], RECOVER_UNSTARTED_REASON)], got
            # no claimed segments → plain drop, nothing finalized
            got.clear()
            with LOCK:
                gen = GEN.get(u, 0) + 1
                GEN[u] = gen
                ACTIVE[u] = {"proc": None, "file": "", "want": True, "gen": gen, "starting": True,
                             "retrying": False, "supervised": False, "sessionSegments": []}
            record_supervisor(u, "audio_only", gen)
            with LOCK:
                assert u not in ACTIVE
            assert got == [], got
            # a slot of another generation is never touched
            with LOCK:
                ACTIVE[u] = {"gen": 99, "sessionSegments": [a]}
                assert _drop_slot_finalize_claimed_locked(u, 98) == [] and u in ACTIVE
                ACTIVE.pop(u, None)
    finally:
        REC_DIR, PIPELINE_FILE, RETRY_BACKOFFS, spawn_streamlink, remember_session_segments = prev
        with LOCK:
            ACTIVE.pop(u, None)
        LAST_ERROR.pop(u, None) if isinstance(globals().get("LAST_ERROR"), dict) else None
        with PIPELINE_LOCK:
            PIPELINE["liveSessions"] = prev_ls
        with ORPHAN_LOCK:
            ORPHAN_SESSIONS.clear()
            ORPHAN_SESSIONS.update(prev_or)
        LIVE_RECOVER_LOG[:] = prev_log


def api_pipeline_split(body):
    body = body if isinstance(body, dict) else {}
    target = resolve_download_path(body.get("name"))
    if not target:
        return {"ok": False, "error": "not found in ~/TwitchRecordings"}, 404
    if not is_music_export_name(target.name) or "-vocals" in target.stem:
        return {"ok": False, "error": "pick a -music file"}, 400
    if not which_ffmpeg():
        return {"ok": False, "error": "ffmpeg not found"}, 400
    key = "split:" + target.name
    jid = _inflight_job_for(key)
    if jid:
        return {"ok": True, "jobId": jid, "alreadyRunning": True}, 200
    jid = _new_job(key, target.name, "split", split_worker, musicName=target.name)
    return {"ok": True, "jobId": jid}, 200


def api_pipeline_deliver(body):
    body = body if isinstance(body, dict) else {}
    base = body.get("base")
    if base:
        with PIPELINE_LOCK:
            if base not in PIPELINE["deliveries"]:
                return {"ok": False, "error": "no parts for that recording — use Split for Drive"}, 404
    found = bool(detect_drive_roots())
    request_delivery(base or None)
    return {"ok": True, "driveFound": found,
            "message": "sending…" if found else "Waiting for Drive — Drive for Desktop not found"}, 200


# ─────────────────────────────────────────────────────────────────────────────
# v6.38: Send the ORIGINAL recording to Drive too (before Demucs)
#   * The local original in ~/TwitchRecordings is never deleted or moved.
#   * Copy goes to <Drive target>/Originals/<name> (atomic temp → rename), as-is,
#     any size. Same target, Waiting-for-Drive / retry and permission messaging
#     as the parts. Queued the moment a recording finalizes; the voice-removal job
#     waits (up to ORIGINAL_WAIT_SECS) until the originals are sent / waiting.
#   * No-clobber across computers (Mac + Windows backup): a file already in Drive
#     with the same name AND size counts as sent (skipped); same name but a
#     different size is written as <stem>-<ComputerName><ext> instead of replacing.
# ─────────────────────────────────────────────────────────────────────────────
ORIGINALS_SUBDIR = "Originals"
ORIGINAL_WAIT_SECS = float(os.environ.get("TWITCH_RECORDER_ORIGINAL_WAIT_SECS") or 1800)


def _clean_computer_name(raw):
    raw = str(raw or "").strip().split(".")[0]
    clean = "".join(ch if (ch.isalnum() or ch in "-_") else "-" for ch in raw).strip("-_")
    return clean[:40]


# ─────────────────────────────────────────────────────────────────────────────
# v6.75: stable computer name. On a Mac, socket.gethostname() follows the network —
# the same helper flipped between "Erics-14-Silver-Bullet" (its Bonjour name) and
# "mac" (a name handed out by the router), so it wrote two status files, saw its own
# Sent manifests as "another computer", and took turns with itself for originals.
# Now the name is picked once (macOS: scutil LocalHostName, the Sharing name that
# doesn't change with Wi-Fi; Windows: COMPUTERNAME; else hostname), saved in
# REC_DIR/.computer-identity.json, and every other name this computer has gone by is
# kept as an alias: its manifests count as ours and its stale status files are
# removed from Recorder status. TWITCH_RECORDER_COMPUTER_NAME still overrides.
# ─────────────────────────────────────────────────────────────────────────────
COMPUTER_IDENTITY_FILE = ".computer-identity.json"
_IDENTITY = {"name": None, "aliases": [], "path": None}
_IDENTITY_LOCK = threading.Lock()


def _mac_local_hostname():
    if sys.platform != "darwin":
        return ""
    for key in ("LocalHostName", "ComputerName"):
        try:
            r = subprocess.run(["scutil", "--get", key], capture_output=True, timeout=5,
                               stdin=subprocess.DEVNULL)
            v = _clean_computer_name((r.stdout or b"").decode("utf-8", errors="replace"))
            if r.returncode == 0 and v:
                return v
        except Exception:
            pass
    return ""


def _network_computer_name():
    """The name this computer reports right now (may change with the network on a Mac)."""
    try:
        return _clean_computer_name(os.environ.get("COMPUTERNAME") or socket.gethostname())
    except Exception:
        return ""


def _identity_save_locked():
    if globals().get("SELF_TEST_MODE"):
        return
    try:
        path = Path(_IDENTITY["path"])
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"name": _IDENTITY["name"], "aliases": _IDENTITY["aliases"],
                                   "savedBy": HELPER_VERSION}, indent=1) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


def _identity_locked():
    path = str(Path(REC_DIR) / COMPUTER_IDENTITY_FILE)
    if _IDENTITY["name"] and _IDENTITY["path"] == path:
        return _IDENTITY
    _IDENTITY.update(name=None, aliases=[], path=path)
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(doc, dict):
            _IDENTITY["name"] = _clean_computer_name(doc.get("name")) or None
            _IDENTITY["aliases"] = [a for a in (_clean_computer_name(x) for x in (doc.get("aliases") or []))
                                    if a][:20]
    except (OSError, ValueError):
        pass
    if not _IDENTITY["name"]:
        net = _network_computer_name()
        stable = (_clean_computer_name(os.environ.get("COMPUTERNAME")) or _mac_local_hostname() or net
                  or "computer")
        _IDENTITY["name"] = stable
        if net and net.lower() != stable.lower():
            _IDENTITY["aliases"] = [net]
        _identity_save_locked()
    return _IDENTITY


def computer_name():
    env = _clean_computer_name(os.environ.get("TWITCH_RECORDER_COMPUTER_NAME"))
    if env:
        return env
    with _IDENTITY_LOCK:
        return _identity_locked()["name"]


def computer_aliases():
    """Other names this computer has gone by (lower-case not applied)."""
    with _IDENTITY_LOCK:
        ident = _identity_locked()
        net = _network_computer_name()
        me = (_clean_computer_name(os.environ.get("TWITCH_RECORDER_COMPUTER_NAME")) or ident["name"]).lower()
        if net and net.lower() != me and net.lower() not in {a.lower() for a in ident["aliases"]}:
            ident["aliases"] = (ident["aliases"] + [net])[-20:]
            _identity_save_locked()
        out = [a for a in ident["aliases"] if a.lower() != me]
        if me != ident["name"].lower():
            out.append(ident["name"])  # env override: the saved name is ours too
        return out


def my_computer_names():
    """Lower-case set: current name + aliases (for 'is this manifest / status file mine?')."""
    return {computer_name().lower()} | {a.lower() for a in computer_aliases()}


def remove_alias_status_files(folder):
    """v6.75: delete this computer's own status files written under an old name."""
    removed = []
    try:
        folder = Path(folder)
        for alias in computer_aliases():
            for ext in (".json", ".txt"):
                p = folder / f"{alias}{ext}"
                if not p.is_file():
                    continue
                if ext == ".json":
                    try:
                        doc = json.loads(p.read_text(encoding="utf-8"))
                        if str((doc or {}).get("computer") or "").lower() != alias.lower():
                            break  # not a status file this computer wrote — leave both alone
                    except (OSError, ValueError):
                        break
                try:
                    p.unlink()
                    removed.append(p.name)
                except OSError:
                    pass
    except Exception:
        pass
    return removed


def _host_variant(name):
    stem, ext = os.path.splitext(name)
    return f"{stem}-{computer_name()}{ext}"


def place_in_drive(src, dest_dir, name, allow_replace=False, force_replace=False):
    """Copy src into dest_dir/name without clobbering another computer's file.

    Returns (dest_path, action) with action in copied | skipped | renamed | replaced.
    v6.74: force_replace overwrites dest_dir/name (another computer's Fast part being upgraded).
    """
    src = Path(src)
    dest_dir = Path(dest_dir)
    size = src.stat().st_size
    if force_replace:
        dest = dest_dir / name
        atomic_copy(src, dest)
        return dest, "replaced"
    for i, nm in enumerate((name, _host_variant(name))):
        dest = dest_dir / nm
        try:
            exists = dest.is_file()
            same = exists and dest.stat().st_size == size
        except OSError:
            exists, same = False, False
        if same:
            return dest, "skipped"  # identical name + size already in Drive (other computer / earlier run)
        if not exists:
            atomic_copy(src, dest)
            return dest, ("copied" if i == 0 else "renamed")
        if allow_replace and i == 0:
            atomic_copy(src, dest)
            return dest, "replaced"
    # both names taken by different-size files: replace our own host-named copy
    dest = dest_dir / _host_variant(name)
    atomic_copy(src, dest)
    return dest, "replaced"


# ─── v6.50: ONE COPY PER STREAM ACROSS COMPUTERS ─────────────────────────────
# The same stream is recorded on several computers as a backup (Mac, PC, Twitch rig). Each used to
# remove the voice and send its own full set of parts, so Drive got two or three sets (the later ones
# as …-<Computer>.ogg). Now a computer that sends a stream's parts also drops a small manifest in
# <Drive target>/Recorder status/Sent parts/<base>__<computer>.json ("sending" while copying, "sent"
# with the exact Drive names + sizes when done). Before voice removal, and again right before sending,
# a computer reads those manifests: when another computer already has a complete set in Drive for the
# same streamer and overlapping time that is at least as long as ours (within max(3 min, 2 %)), this
# computer skips the duplicate (status "covered"). A shorter set — that computer missed part of the
# stream — never blocks a longer one, a missing/renamed part file means "not covered", and a fresh
# "sending" claim just makes us wait (it goes stale after 30 min). Manual Split for Drive always
# sends. Originals → Drive are unchanged. Settings toggle oneCopy (default on); env
# TWITCH_RECORDER_ONE_COPY=0 hard-off.
SENT_MANIFEST_SUBDIR = "Sent parts"
ONE_COPY_CLAIM_STALE_SECS = float(os.environ.get("TWITCH_RECORDER_ONE_COPY_CLAIM_SECS") or 1800)
ONE_COPY_TOL_SECS = float(os.environ.get("TWITCH_RECORDER_ONE_COPY_TOL_SECS") or 180)
ONE_COPY_ENV_OFF = (os.environ.get("TWITCH_RECORDER_ONE_COPY") or "").strip() == "0"
_REC_STAMP_RE = _re_drive.compile(
    r"^(?P<user>[a-z0-9_]+)-(?:[A-Za-z]{3}-)?(?P<d>\d{4}-\d{2}-\d{2})T(?P<t>\d{2}-\d{2}-\d{2})")


def one_copy_enabled():
    if ONE_COPY_ENV_OFF:
        return False
    with PIPELINE_LOCK:
        return PIPELINE.get("oneCopy", True) is not False


def parse_recording_stamp(name):
    """(username, start epoch) from username-Wkd-YYYY-MM-DDTHH-MM-SS…; (None, None) if not ours."""
    m = _REC_STAMP_RE.match(os.path.basename(str(name or "")))
    if not m:
        return None, None
    try:
        st = time.strptime(m.group("d") + " " + m.group("t"), "%Y-%m-%d %H-%M-%S")
        return m.group("user"), float(time.mktime(st))
    except (ValueError, OverflowError):
        return m.group("user"), None


def _sent_manifest_dir(target):
    return Path(target) / STATUS_SUBDIR / SENT_MANIFEST_SUBDIR


def write_sent_manifest(target, base, state, parts=None, duration=None, user=None, start=None, quality=None):
    """Write <target>/Recorder status/Sent parts/<base>__<computer>.json. Soft: never raises.
    v6.74: voiceQuality (fast | better | talkonly) so a Fast set never blocks an All voices one."""
    try:
        if user is None or start is None:
            u2, s2 = parse_recording_stamp(base)
            user = user or u2
            start = start if start is not None else s2
        doc = {"kind": "twitch-recorder-sent-parts", "v": 1, "helperVersion": HELPER_VERSION,
               "computer": computer_name(), "base": base, "username": user, "startEpoch": start,
               "startedAt": _iso_local(start) if start else None,
               "durationSecs": round(float(duration or 0), 1), "state": state,
               "parts": list(parts or []), "updatedAt": time.time()}
        if quality:
            doc["voiceQuality"] = str(quality)
        d = _sent_manifest_dir(target)
        d.mkdir(parents=True, exist_ok=True)
        _status_atomic_write(d / f"{base}__{computer_name()}.json",
                             json.dumps(doc, indent=1).encode("utf-8"))
        return True
    except Exception as e:
        log(f"one-copy: manifest write failed base={base}: {e}")
        return False


def _read_sent_manifests(target):
    out = []
    d = _sent_manifest_dir(target)
    try:
        if not d.is_dir():
            return out
        for p in d.glob("*.json"):
            if p.name.startswith("."):
                continue
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(doc, dict) and doc.get("kind") == "twitch-recorder-sent-parts":
                out.append(doc)
    except OSError as e:
        log(f"one-copy: cannot read {d}: {e}")
    return out


def _manifest_parts_present(target, doc):
    """Every part the other computer listed is still in the target with the same size."""
    parts = doc.get("parts") or []
    if not parts:
        return False
    for p in parts:
        if not isinstance(p, dict):
            return False
        nm = os.path.basename(str(p.get("name") or ""))
        if not nm or nm in (".", ".."):
            return False
        try:
            if (Path(target) / nm).stat().st_size != int(p.get("size")):
                return False
        except (OSError, TypeError, ValueError):
            return False
    return True


def find_other_copy(target, user, start, duration, now=None, my_quality=None):
    """('sent', doc) when another computer's complete set in Drive covers this stream,
    ('sending', doc) when another computer is sending one right now, else (None, None).
    v6.74: with my_quality, a lower-quality set (Fast from a computer without Demucs) never covers
    an All voices / Talk only one."""
    try:
        duration = float(duration or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if not target or not user or not start or duration <= 0:
        return None, None
    now = time.time() if now is None else now
    me = computer_name().lower()
    mine = my_computer_names()  # v6.75: old names of this computer count as me
    tol = max(ONE_COPY_TOL_SECS, 0.02 * duration)
    sending = (None, None)
    for doc in _read_sent_manifests(target):
        if str(doc.get("computer") or "").lower() in mine:
            continue
        if str(doc.get("username") or "").lower() != str(user).lower():
            continue
        try:
            o_start = float(doc.get("startEpoch"))
            o_dur = float(doc.get("durationSecs"))
        except (TypeError, ValueError):
            continue
        if o_dur + tol < duration:
            continue  # theirs is shorter (missed part of the stream) — ours is worth sending
        overlap = min(start + duration, o_start + o_dur) - max(start, o_start)
        if overlap < 0.5 * duration:
            continue  # a different broadcast
        if my_quality and not _doc_covers_quality(doc, my_quality):
            continue  # v6.74: theirs is Fast, ours removes every voice — ours is worth sending
        st = doc.get("state")
        if st == "sent" and _manifest_parts_present(target, doc):
            return "sent", doc
        if st == "sending" and now - float(doc.get("updatedAt") or 0) < ONE_COPY_CLAIM_STALE_SECS:
            sending = ("sending", doc)
    return sending


def _covered_note(doc):
    comp = doc.get("computer") or "another computer"
    n = len(doc.get("parts") or [])
    mins = float(doc.get("durationSecs") or 0) / 60
    return (f"Already in Drive from {comp} ({n} part{'s' if n != 1 else ''}, {mins:.0f} min) — "
            "skipped the duplicate")


def _covered_by(doc):
    return {"computer": doc.get("computer"), "base": doc.get("base"),
            "parts": len(doc.get("parts") or []), "durationSecs": doc.get("durationSecs"),
            "partNames": [p.get("name") for p in (doc.get("parts") or []) if isinstance(p, dict)][:40]}


def mark_delivery_covered(base, doc, target):
    note = _covered_note(doc)
    snap = _delivery_update(base, status="covered", coveredBy=_covered_by(doc), note=note,
                            target=target, error=None, lastAttempt=time.time())
    log(f"one-copy: {base} already in Drive from {doc.get('computer')} ({doc.get('base')}) — not sending duplicate parts")
    freed = clear_local_drive_parts(base)  # full -music.ogg is kept; Re-split for Drive can send anyway
    snap = _delivery_update(base, localPartsCleared=True, partsDir=None) or snap
    if freed:
        log(f"one-copy: cleared local parts base={base} freed={freed} bytes")
    STATUS_FILE_WAKE.set()
    return snap


def register_covered_delivery(base, doc, target):
    """Pre-voice-removal skip: record a delivery entry so History / status file show why."""
    now = time.time()
    with PIPELINE_LOCK:
        prev = PIPELINE["deliveries"].get(base)
        if prev and prev.get("status") in ("sent", "sending"):
            return dict(prev)
        PIPELINE["deliveries"][base] = {
            "base": base, "musicName": None, "partsDir": None, "parts": [], "sizes": [], "partSecs": 0,
            "status": "covered", "target": target, "sentAt": None, "error": None,
            "note": _covered_note(doc), "coveredBy": _covered_by(doc), "source": "stream",
            "createdAt": now, "updatedAt": now, "lastAttempt": now, "localPartsCleared": True,
        }
        snap = dict(PIPELINE["deliveries"][base])
    _pipeline_save()
    STATUS_FILE_WAKE.set()
    return snap


def one_copy_precheck(username, first_name, duration, quality=None):
    """Before voice removal: (doc, target) when another computer already sent this stream."""
    if not one_copy_enabled():
        return None
    try:
        roots = detect_drive_roots()
        if not roots:
            return None
        target, _kind, err = resolve_delivery_target(roots, create=False)
        if err or not target:
            return None
        u, start = parse_recording_stamp(first_name)
        user = (username or u or "").lower()
        kind, doc = find_other_copy(target, user, start, duration, my_quality=quality)
        if kind == "sent":
            return doc, target
    except Exception as e:
        log(f"one-copy precheck skipped: {e}")
    return None


# ─── v6.74: ONE COPY PER STREAM KNOWS ABOUT VOICE-REMOVAL QUALITY ─────────────────────────────────
# Nov 3–9: every part set in Drive/Twitch came from ANDERSONSRIG, which has no Demucs, so the helper
# fell back to Fast (ffmpeg) voice removal there. Fast finishes ~10 min after the stream; the Demucs
# computers (Quiques-Mach-1, Silver Bullet) take longer, then read ANDERSONSRIG's "Sent parts" manifest
# and skipped their All voices parts as "covered". So Drive only ever got the Fast copy even though
# full All voices removal is the default. Now (1) each Sent-parts manifest says which voice removal
# made it (voiceQuality), and a Fast set never covers / never makes an All voices or Talk only
# computer wait; (2) a Fast computer holds its finished parts ("waiting", up to 3 h) while a live
# v6.74+ computer with Demucs that recorded the same stream and auto-sends parts for that streamer is
# still working, then skips as covered once that set lands — or sends anyway if that computer goes
# quiet (status file > 20 min old), its send fails, or the hold runs out; (3) if the Fast set was
# already sent, the All voices set replaces those same-named parts in Drive instead of adding a
# second "-<Computer>" set. Manifests from helpers before v6.74 (no voiceQuality) still count as
# covering, as before. Env TWITCH_RECORDER_QUALITY_ONE_COPY=0 turns all of this off;
# TWITCH_RECORDER_FAST_DEFER_SECS (default 10800, 0 = never hold) sets the Fast hold.
QUALITY_ONE_COPY_ENV_OFF = (os.environ.get("TWITCH_RECORDER_QUALITY_ONE_COPY") or "").strip() == "0"
FAST_DEFER_SECS = _env_secs("TWITCH_RECORDER_FAST_DEFER_SECS", 3 * 3600, 0)
QUALITY_ONE_COPY_MIN_VERSION = (6, 74)
_VOICE_RANK = {"fast": 1, "better": 2, "talkonly": 2}
QUALITY_ONE_COPY_STATS = {"deferred": 0, "coveredAfterDefer": 0, "sentAfterDefer": 0, "upgraded": 0}


def quality_one_copy_enabled():
    return (not QUALITY_ONE_COPY_ENV_OFF) and one_copy_enabled()


def _voice_rank(q):
    return _VOICE_RANK.get(str(q or "").strip().lower(), 0)


def _doc_covers_quality(doc, my_quality):
    """Does another computer's Sent-parts manifest count as covering a set of my_quality?"""
    if not quality_one_copy_enabled():
        return True
    theirs = doc.get("voiceQuality")
    if not theirs or not _voice_rank(my_quality):
        return True  # pre-v6.74 manifest / unknown quality: keep the v6.50 behaviour
    return _voice_rank(theirs) >= _voice_rank(my_quality)


def _peer_has_stream(doc, user, start, duration):
    """The peer status doc shows a recording of this streamer that overlaps our stream."""
    u = str(user or "").lower()
    lo = float(start) - max(ONE_COPY_TOL_SECS, 0.02 * duration) - 3600.0
    hi = float(start) + max(float(duration or 0), 60.0)
    names = [r.get("file") for r in (doc.get("recording") or []) if isinstance(r, dict)]
    names += [r.get("name") for r in (doc.get("recentRecordings") or []) if isinstance(r, dict)]
    for nm in names:
        pu, ps = parse_recording_stamp(nm or "")
        if pu and ps and pu.lower() == u and lo <= ps <= hi:
            return True
    return False


def _peer_delivery_failed(doc, user, start, duration):
    for x in ((doc.get("drive") or {}).get("recentDeliveries") or []):
        if not isinstance(x, dict) or x.get("status") != "error":
            continue
        pu, ps = parse_recording_stamp(x.get("base") or "")
        if pu and ps and pu.lower() == str(user).lower() and abs(ps - float(start)) < max(1800.0, 0.5 * duration):
            return True
    return False


def better_peer_for(target, user, start, duration, now=None):
    """Name of a live v6.74+ computer that will send All voices / Talk only parts for this stream,
    else None. Read from the other computers' status files in <target>/Recorder status."""
    if not target or not user or not start:
        return None
    now = time.time() if now is None else now
    me = computer_name().lower()
    mine = my_computer_names()  # v6.75: old names of this computer count as me
    u = str(user).lower()
    try:
        folder = Path(target) / STATUS_SUBDIR
        for p in sorted(folder.glob("*.json")):
            if p.name.startswith("."):
                continue
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(doc, dict):
                continue
            comp = str(doc.get("computer") or "")
            if not comp or comp.lower() in mine:
                continue
            try:
                if now - float(doc.get("updatedAtEpoch") or 0) >= ORIGINAL_PEER_FRESH_SECS:
                    continue
            except (TypeError, ValueError):
                continue
            if _parse_version_tuple(str(doc.get("helperVersion") or "0")) < QUALITY_ONE_COPY_MIN_VERSION:
                continue
            vq = doc.get("voiceParts") or {}
            if not isinstance(vq, dict) or not vq.get("qualityOneCopy"):
                continue
            q = (vq.get("perUser") or {}).get(u) or vq.get("quality")
            if _voice_rank(q) < 2:
                continue
            if u in [str(x).lower() for x in (vq.get("offFor") or [])]:
                continue
            drv = doc.get("drive") or {}
            if not drv.get("autoSend") or not drv.get("oneCopyPerStream") or not drv.get("found"):
                continue
            if not _peer_has_stream(doc, u, start, float(duration or 0)):
                continue
            if _peer_delivery_failed(doc, u, start, float(duration or 0)):
                continue
            return comp
    except OSError:
        pass
    return None


# ─── v6.81: PER-COMPUTER SEND PRIORITY ────────────────────────────────────────────────────────────
# Originals were ordered by computer name A→Z, so Erics-14-Silver-Bullet (a laptop, often in a
# backpack) sent before Quiques-Mach-1, and the M4 Mac mini ('Mac-mini') was not first. Voice
# removal had no computer order at all: every machine started Demucs together and the first
# finished set won. sendPriority is a whole number on this computer (POST /api/pipeline/prefs
# {"sendPriority": 40}, or blank to leave it unset). Higher sends first, then computer name.
# Unset on every computer is priority 0 for everyone, which is exactly today's name order for
# originals and no Demucs hold. A computer that is off, asleep, or whose status file is older
# than ~15 min is not in line. A lower computer waits 20 min for a higher one that has the stream
# but has not started voice removal, and up to 6 h while that computer is actually removing voice,
# then does the work itself. Quality still wins: Talk only / All voices outrank Fast.
PRIORITY_QUIET_SECS = _env_secs("TWITCH_RECORDER_PRIORITY_QUIET_SECS", 15 * 60, 30)
PRIORITY_START_GRACE_SECS = _env_secs("TWITCH_RECORDER_PRIORITY_START_GRACE_SECS", 20 * 60, 0)
PRIORITY_DEMUCS_HOLD_SECS = _env_secs("TWITCH_RECORDER_PRIORITY_DEMUCS_HOLD_SECS", 6 * 3600, 0)
PRIORITY_MIN_VERSION = (6, 81)


def _coerce_send_priority(raw, strict=False):
    """None clears / unset. An int is a priority (higher sends first). strict raises ValueError."""
    if raw is None or raw is False or raw == "":
        return None
    if isinstance(raw, bool) or (isinstance(raw, float) and not float(raw).is_integer()):
        if strict:
            raise ValueError("sendPriority must be a whole number, or null to clear it")
        return None
    try:
        n = int(raw)
    except (TypeError, ValueError):
        if strict:
            raise ValueError("sendPriority must be a whole number, or null to clear it")
        return None
    if n < -100000 or n > 100000:
        if strict:
            raise ValueError("sendPriority must be between -100000 and 100000")
        return None
    return n


def send_priority_setting():
    """This computer's saved priority, or None when it was never set."""
    with PIPELINE_LOCK:
        return _coerce_send_priority(PIPELINE.get("sendPriority"))


def my_send_priority():
    """0 when unset, so every computer with no priority still sorts by name."""
    return send_priority_setting() or 0


def _doc_send_priority(doc):
    if not isinstance(doc, dict):
        return 0
    return _coerce_send_priority(doc.get("sendPriority")) or 0


def send_order_key(priority, name):
    """Higher priority first, then computer name A→Z. All zeros = name order."""
    try:
        pri = int(priority or 0)
    except (TypeError, ValueError):
        pri = 0
    return (-pri, str(name or "").lower())


def _peer_status_fresh(doc, now, window):
    try:
        return now - float(doc.get("updatedAtEpoch") or 0) < float(window)
    except (TypeError, ValueError):
        return False


def _peer_processing_stream(doc, user, start, duration):
    """True when the peer's status lists a voice-removal job for this broadcast (not merely holding)."""
    vr = doc.get("voiceRemoval") if isinstance(doc, dict) else None
    if not isinstance(vr, dict):
        return False
    u = str(user or "").lower()
    for j in vr.get("active") or []:
        if not isinstance(j, dict):
            continue
        if str(j.get("phase") or "") == "priority-hold":
            continue
        if str(j.get("status") or "") not in ("queued", "running"):
            continue
        if str(j.get("username") or "").lower() == u and u:
            return True
        nm = j.get("name")
        if nm and _peer_has_stream({"recording": [], "recentRecordings": [{"name": nm}]},
                                   user, start, float(duration or 0)):
            return True
    return False


def voice_removal_active_snapshot():
    """Jobs this computer is removing voice for (other computers read this). Priority-hold is listed
    so a peer can see we have not started Demucs yet."""
    out = []
    with MUSIC_JOBS_LOCK:
        jobs = list(MUSIC_JOBS.values())
    for j in jobs:
        st = j.get("status") or ""
        if st not in ("queued", "running"):
            continue
        out.append({
            "username": j.get("username") or j.get("streamer") or None,
            "name": j.get("name"),
            "quality": j.get("quality"),
            "phase": j.get("phase"),
            "status": st,
            "source": j.get("source"),
        })
        if len(out) >= 8:
            break
    return out


def _iter_status_docs(target):
    try:
        folder = Path(target) / STATUS_SUBDIR
        paths = sorted(folder.glob("*.json"))
    except OSError:
        return
    for p in paths:
        if p.name.startswith("."):
            continue
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict):
            yield doc


def higher_priority_part_peer(target, user, start, duration, my_quality, now=None):
    """(computer, actively_removing_voice) for the highest-priority live peer that should make
    this stream's parts instead of us, or None.

    A peer counts only when it is v6.81+, status is fresher than ~15 min, its send priority is
    strictly higher, it has this stream, it will auto-send one copy, it has not already failed
    this broadcast, and its voice-removal quality is at least as good as ours (Fast never blocks
    All voices / Talk only). Equal priorities — including everyone unset — return None, so Demucs
    is not held back when no priority is set."""
    if not target or not user or not start or not _voice_rank(my_quality):
        return None
    now = time.time() if now is None else now
    mine = my_computer_names()
    my_pri = my_send_priority()
    u = str(user).lower()
    best = None  # (order key, name, active)
    try:
        duration = float(duration or 0)
    except (TypeError, ValueError):
        duration = 0.0
    for doc in _iter_status_docs(target):
        comp = str(doc.get("computer") or "")
        if not comp or comp.lower() in mine:
            continue
        if not _peer_status_fresh(doc, now, PRIORITY_QUIET_SECS):
            continue
        if _parse_version_tuple(str(doc.get("helperVersion") or "0")) < PRIORITY_MIN_VERSION:
            continue
        pri = _doc_send_priority(doc)
        if pri <= my_pri:
            continue
        vq = doc.get("voiceParts") or {}
        if not isinstance(vq, dict):
            continue
        q = (vq.get("perUser") or {}).get(u) or vq.get("quality")
        if _voice_rank(q) < _voice_rank(my_quality):
            continue
        if u in [str(x).lower() for x in (vq.get("offFor") or [])]:
            continue
        drv = doc.get("drive") or {}
        if not drv.get("autoSend") or not drv.get("oneCopyPerStream") or not drv.get("found"):
            continue
        if not _peer_has_stream(doc, u, start, duration):
            continue
        if _peer_delivery_failed(doc, u, start, duration):
            continue
        active = _peer_processing_stream(doc, u, start, duration)
        key = send_order_key(pri, comp)
        if best is None or key < best[0]:
            best = (key, comp, active)
    if not best:
        return None
    return best[1], best[2]


def priority_peer_decision(peer, waited_secs):
    """('wait'|'go', name or None, limit_secs, seconds_left).

    No peer → go. Peer online but not yet removing voice → wait up to PRIORITY_START_GRACE_SECS.
    Peer actually removing voice → wait up to PRIORITY_DEMUCS_HOLD_SECS. Past the limit → go."""
    if not peer:
        return "go", None, 0.0, 0.0
    name, active = peer[0], bool(peer[1])
    limit = PRIORITY_DEMUCS_HOLD_SECS if active else PRIORITY_START_GRACE_SECS
    left = float(limit) - float(waited_secs or 0)
    if left <= 0 or limit <= 0:
        return "go", name, float(limit), 0.0
    return "wait", name, float(limit), left


def _delivery_target_now():
    try:
        roots = detect_drive_roots()
        if not roots:
            return None
        target, _kind, err = resolve_delivery_target(roots, create=False)
        if err or not target:
            return None
        return target
    except Exception:
        return None


def _finish_covered_pipeline(job_id, segs, first_name, doc, cov_target):
    cbase = music_base_stem(first_name)
    snap = register_covered_delivery(cbase, doc, cov_target)
    cmsg = (snap or {}).get("note") or "Already in Drive from another computer — skipped"
    _set_music_job(job_id, status="done", phase="done", progress=cmsg, progressPct=100,
                   deliveryStatus="covered", base=cbase, error=None, finishedAt=time.time(),
                   retryAt=None)
    log(f"pipeline skipped job={job_id}: {cmsg}")
    resolve_voice_failure(segs[0] if segs else None, "covered")
    return cmsg


def _wait_priority_demucs(job_id, username, first_name, duration, quality, progress):
    """Hold heavy Demucs while a higher-priority computer that has this stream is online.

    Returns a (doc, target) from one_copy_precheck when that computer's parts land during the
    wait, else None (start here). Fast jobs are not held — they are cheap, and the Fast send
    hold still waits for an All voices set. No hold at all when one-copy is off or nobody has
    a higher send priority (today's behavior)."""
    if str(quality or "") not in ("better", "talkonly") or not one_copy_enabled():
        return None
    user, start = parse_recording_stamp(first_name)
    user = (username or user or "").lower()
    if not user or not start:
        return None
    since = time.time()
    told = False
    while True:
        _check_cancel(job_id)
        target = _delivery_target_now()
        cov = one_copy_precheck(user, first_name, duration, quality=quality) if target else None
        if cov:
            return cov
        peer = higher_priority_part_peer(target, user, start, duration, quality) if target else None
        action, name, _limit, left = priority_peer_decision(peer, time.time() - since)
        if action == "go":
            if told:
                why = (f"hold for {name} ran out" if name
                       else "no higher-priority computer is still on this stream")
                log(f"priority: starting voice removal for {user} here ({why})")
            return None
        if not told:
            told = True
            how = "removing voice" if peer and peer[1] else "online with this stream"
            log(f"priority: holding Demucs for {user} while {name} (higher send priority) is {how}")
        mins = max(1, int(round(left / 60.0)))
        progress(f"Waiting for {name} (higher send priority) to remove voice — "
                 f"this computer starts in about {mins} min if that one goes quiet or stalls", None)
        _set_music_job(job_id, status="queued", phase="priority-hold",
                       progress=f"Waiting for {name} (higher send priority)")
        STATUS_FILE_WAKE.set()
        nap_end = time.time() + min(20.0, max(1.0, left))
        while time.time() < nap_end:
            _check_cancel(job_id)
            time.sleep(0.4)


def fast_parts_to_upgrade(target, base, my_quality, names, user, start, duration):
    """Lower-case Drive names of another computer's same-broadcast Fast set that our better set may
    replace in place — only when that set is complete in Drive and has exactly our names."""
    if not quality_one_copy_enabled() or _voice_rank(my_quality) < 2 or not names:
        return set()
    want = {str(n).lower() for n in names}
    me = computer_name().lower()
    mine = my_computer_names()  # v6.75: old names of this computer count as me
    try:
        duration = float(duration or 0)
    except (TypeError, ValueError):
        duration = 0.0
    for doc in _read_sent_manifests(target):
        if str(doc.get("computer") or "").lower() in mine or doc.get("state") != "sent":
            continue
        if not doc.get("voiceQuality") or _voice_rank(doc.get("voiceQuality")) >= _voice_rank(my_quality):
            continue
        if str(doc.get("username") or "").lower() != str(user or "").lower():
            continue
        try:
            o_start, o_dur = float(doc.get("startEpoch")), float(doc.get("durationSecs") or 0)
        except (TypeError, ValueError):
            continue
        overlap = min(start + duration, o_start + o_dur) - max(start, o_start)
        if overlap < 0.5 * max(duration, 60.0):
            continue
        theirs = {os.path.basename(str(x.get("name") or "")).lower()
                  for x in (doc.get("parts") or []) if isinstance(x, dict)}
        if theirs == want and _manifest_parts_present(target, doc):
            return theirs
    return set()


def voice_parts_snapshot():
    """v6.74: what this computer's after-stream parts will be (read by the other computers)."""
    eff = resolve_voice_quality(None)[0]
    with PIPELINE_LOCK:
        uvq = dict(PIPELINE.get("userVoiceQuality") or {})
        off = sorted(k for k, v in (PIPELINE.get("users") or {}).items() if not v)
    per = {}
    for u in uvq:
        q = resolve_voice_quality(None, username=u)[0]
        if q and q != eff:
            per[str(u).lower()] = q
    return {"quality": eff, "perUser": per, "offFor": off,
            "qualityOneCopy": quality_one_copy_enabled(),
            "fastDeferSecs": FAST_DEFER_SECS, "stats": dict(QUALITY_ONE_COPY_STATS)}


# ─── v6.71: ONE COPY PER STREAM FOR ORIGINALS ────────────────────────────────
# v6.50 stopped duplicate voice-removed PARTS, but every recording computer still copied its own
# ~0.4–0.9 GB original into Drive/Originals (Nov 7 whistleface: three 660 MB copies from three
# computers, a fourth one failing on macbookpro). All copies finish within seconds of each other, so
# besides the v6.50-style manifest check (<target>/Recorder status/Sent originals/<name>__<computer>.json)
# the computers now take turns: each live helper (status file < 20 min old, v6.71+, watching or
# recording this streamer) gets a slot by computer name; slot 0 sends right away, slot N
# waits N × ~2.5 min ("held" — voice removal does NOT wait for it) and then skips when an
# earlier computer's original that covers the whole of ours (within max(3 min, 2 %)) is in Drive
# with the listed size. A shorter or missing copy never blocks ours, a fresh "sending" claim makes us
# wait (stale after 20 min), and "Send original now" / manual sends always copy. The local original
# is never touched. Same Settings toggle as parts (oneCopy); env TWITCH_RECORDER_ONE_COPY_ORIGINALS=0
# turns only this part off; TWITCH_RECORDER_ORIGINAL_STAGGER_SECS (default 150) sets the slot length.
# v6.81: when any computer has a sendPriority, the line is higher priority first and then name,
# and a status older than ~15 min is out of the line. All priorities unset keeps this name order.
SENT_ORIG_MANIFEST_SUBDIR = "Sent originals"
ORIG_ONE_COPY_ENV_OFF = (os.environ.get("TWITCH_RECORDER_ONE_COPY_ORIGINALS") or "").strip() == "0"
ORIGINAL_STAGGER_SECS = float(os.environ.get("TWITCH_RECORDER_ORIGINAL_STAGGER_SECS") or 150)
ORIGINAL_CLAIM_STALE_SECS = float(os.environ.get("TWITCH_RECORDER_ORIGINAL_CLAIM_SECS") or 1200)
ORIGINAL_PEER_FRESH_SECS = 20 * 60
ORIGINAL_ONE_COPY_MIN_VERSION = (6, 71)
ORIG_ONE_COPY_STATS = {"covered": 0, "held": 0, "sentAfterHold": 0}


def originals_one_copy_enabled():
    return (not ORIG_ONE_COPY_ENV_OFF) and one_copy_enabled()


def _sent_orig_manifest_dir(target):
    return Path(target) / STATUS_SUBDIR / SENT_ORIG_MANIFEST_SUBDIR


def write_original_manifest(target, name, state, drive_name, size, info):
    """<target>/Recorder status/Sent originals/<stem>__<computer>.json. Soft: never raises."""
    try:
        doc = {"kind": "twitch-recorder-sent-original", "v": 1, "helperVersion": HELPER_VERSION,
               "computer": computer_name(), "name": name, "username": info.get("user"),
               "startEpoch": info.get("start"), "startedAt": _iso_local(info.get("start")),
               "durationSecs": round(float(info.get("duration") or 0), 1), "state": state,
               "driveName": drive_name, "size": size, "updatedAt": time.time()}
        d = _sent_orig_manifest_dir(target)
        d.mkdir(parents=True, exist_ok=True)
        _status_atomic_write(d / f"{Path(name).stem}__{computer_name()}.json",
                             json.dumps(doc, indent=1).encode("utf-8"))
        return True
    except Exception as e:
        log(f"one-copy originals: manifest write failed {name}: {e}")
        return False


def _read_original_manifests(target):
    out = []
    d = _sent_orig_manifest_dir(target)
    try:
        if not d.is_dir():
            return out
        for p in d.glob("*.json"):
            if p.name.startswith("."):
                continue
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(doc, dict) and doc.get("kind") == "twitch-recorder-sent-original":
                out.append(doc)
    except OSError as e:
        log(f"one-copy originals: cannot read {d}: {e}")
    return out


def _orig_manifest_present(target, doc):
    nm = os.path.basename(str(doc.get("driveName") or ""))
    if not nm or nm in (".", ".."):
        return False
    try:
        return (Path(target) / ORIGINALS_SUBDIR / nm).stat().st_size == int(doc.get("size"))
    except (OSError, TypeError, ValueError):
        return False


def find_other_original(target, user, start, duration, now=None):
    """('sent', doc) when another computer's original covering ALL of ours is in Drive,
    ('sending', doc) when one is being copied right now, else (None, None)."""
    try:
        duration = float(duration or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if not target or not user or not start or duration <= 0:
        return None, None
    now = time.time() if now is None else now
    me = computer_name().lower()
    mine = my_computer_names()  # v6.75: old names of this computer count as me
    tol = max(ONE_COPY_TOL_SECS, 0.02 * duration)
    end = start + duration
    sending = (None, None)
    for doc in _read_original_manifests(target):
        if str(doc.get("computer") or "").lower() in mine:
            continue
        if str(doc.get("username") or "").lower() != str(user).lower():
            continue
        try:
            o_start = float(doc.get("startEpoch"))
            o_end = o_start + float(doc.get("durationSecs"))
        except (TypeError, ValueError):
            continue
        if o_start > start + tol or o_end < end - tol:
            continue  # theirs misses part of what we have — ours is worth sending
        st = doc.get("state")
        if st == "sent" and _orig_manifest_present(target, doc):
            return "sent", doc
        if st == "sending" and now - float(doc.get("updatedAt") or 0) < ORIGINAL_CLAIM_STALE_SECS:
            sending = ("sending", doc)
    return sending


def _peer_watches_user(doc, user):
    u = str(user or "").lower()
    if not u:
        return False
    for r in doc.get("recording") or []:
        if isinstance(r, dict) and str(r.get("username") or "").lower() == u:
            return True
    if u in [str(x).lower() for x in (doc.get("autoRecArmed") or [])]:
        return True
    sw = doc.get("soloWatch") or {}
    if isinstance(sw, dict) and u in [str(x).lower() for x in (sw.get("users") or [])]:
        return True
    for o in ((doc.get("drive") or {}).get("recentOriginals") or []):
        if isinstance(o, dict) and str(o.get("name") or "").lower().startswith(u + "-"):
            return True
    return False


def original_send_slot(target, user, now=None):
    """(slot, first_computer, first_priority): my place among live v6.71+ helpers that watch
    this streamer. v6.81: higher sendPriority first, then name. All priorities unset (0) is
    name order, and a peer stays in line for 20 min — same as v6.71. Once anyone has a
    non-zero priority, a status older than ~15 min drops out of line."""
    now = time.time() if now is None else now
    me = computer_name()
    mine = my_computer_names()  # v6.75
    peers = []  # (priority, name, fresh_within_quiet_window)
    try:
        for doc in _iter_status_docs(target):
            comp = str(doc.get("computer") or "")
            if not comp or comp.lower() in mine:
                continue
            if not _peer_status_fresh(doc, now, ORIGINAL_PEER_FRESH_SECS):
                continue
            if _parse_version_tuple(str(doc.get("helperVersion") or "0")) < ORIGINAL_ONE_COPY_MIN_VERSION:
                continue  # older helpers always send — waiting on them saves nothing
            if not _peer_watches_user(doc, user):
                continue
            peers.append((_doc_send_priority(doc), comp,
                          _peer_status_fresh(doc, now, PRIORITY_QUIET_SECS)))
    except OSError:
        pass
    my_pri = my_send_priority()
    if my_pri != 0 or any(pri != 0 for pri, _comp, _quiet in peers):
        peers = [p for p in peers if p[2]]
    order = [(my_pri, me)] + [(pri, comp) for pri, comp, _quiet in peers]
    order.sort(key=lambda t: send_order_key(t[0], t[1]))
    idx = next(i for i, (_pri, name) in enumerate(order) if name.lower() == me.lower())
    return idx, order[0][1], order[0][0]


def _orig_duration(name, d, src):
    dur = d.get("durationSecs")
    if dur:
        return float(dur)
    try:
        dur = float(probe_media(src).get("duration") or 0)
    except Exception:
        dur = 0.0
    if dur > 0:
        _orig_update(name, durationSecs=round(dur, 1))
    return dur


def original_one_copy_gate(name, d, target, src, now=None):
    """None = send without manifests; {'skip': True, 'snap': …} = not now / not needed;
    otherwise a dict (user/start/duration) — send and write the manifest."""
    if not originals_one_copy_enabled() or d.get("source") != "stream":
        return None
    user, start = parse_recording_stamp(name)
    user = (d.get("username") or user or "").lower()
    if not user or not start:
        return None
    dur = _orig_duration(name, d, src)
    if dur <= 0:
        return None
    now = time.time() if now is None else now
    info = {"user": user, "start": start, "duration": dur}
    kind, doc = find_other_original(target, user, start, dur, now=now)
    if kind == "sent":
        comp = doc.get("computer") or "another computer"
        note = (f"Already in Drive from {comp} ({float(doc.get('durationSecs') or 0) / 60:.0f} min, "
                f"{doc.get('driveName')}) — skipped the duplicate; the local original is kept")
        ORIG_ONE_COPY_STATS["covered"] += 1
        log(f"one-copy originals: {name} already in Drive from {comp} ({doc.get('driveName')}) — not copying")
        snap = _orig_update(name, status="covered", note=note, error=None, holdUntil=None,
                            coveredBy={"computer": comp, "name": doc.get("driveName"),
                                       "durationSecs": doc.get("durationSecs")},
                            lastAttempt=now)
        STATUS_FILE_WAKE.set()
        return {"skip": True, "snap": snap}
    if kind == "sending":
        comp = doc.get("computer") or "another computer"
        snap = _orig_update(name, status="held", holdUntil=now + 60, lastAttempt=now, error=None,
                            note=f"{comp} is copying this stream's original to Drive right now — "
                                 "checking again in a minute (sends ours if theirs doesn't finish)")
        return {"skip": True, "snap": snap}
    if d.get("status") != "held":  # first look: take a turn if earlier computers might send it
        slot, first, first_pri = original_send_slot(target, user, now=now)
        if slot > 0 and ORIGINAL_STAGGER_SECS > 0:
            wait = slot * ORIGINAL_STAGGER_SECS
            ORIG_ONE_COPY_STATS["held"] += 1
            pri_bit = f" (send priority {first_pri})" if first_pri else ""
            log(f"one-copy originals: {name} slot {slot} — letting {first}{pri_bit} send first ({wait:.0f}s)")
            snap = _orig_update(name, status="held", holdUntil=now + wait, lastAttempt=now, error=None,
                                note=f"Letting {first}{pri_bit} send this original first — this computer sends "
                                     f"in about {max(1, round(wait / 60))} min if it's not in Drive by then")
            STATUS_FILE_WAKE.set()
            return {"skip": True, "snap": snap}
    else:
        ORIG_ONE_COPY_STATS["sentAfterHold"] += 1
    write_original_manifest(target, name, "sending", None, None, info)
    return info


def _self_test_v675():
    """v6.75: stable computer name — saved once, network name kept as alias, alias files removed."""
    import tempfile as _tmp75
    global REC_DIR
    prev_rec, prev_mode = REC_DIR, globals().get("SELF_TEST_MODE")
    prev_env = os.environ.pop("TWITCH_RECORDER_COMPUTER_NAME", None)
    prev_net, prev_mac = globals()["_network_computer_name"], globals()["_mac_local_hostname"]
    with _IDENTITY_LOCK:
        prev_ident = dict(_IDENTITY, aliases=list(_IDENTITY["aliases"]))
    try:
        with _tmp75.TemporaryDirectory(prefix="tar-675-") as td:
            REC_DIR = Path(td) / "rec"
            globals()["SELF_TEST_MODE"] = False  # allow the identity save into the temp dir
            net = {"v": "mac"}
            globals()["_network_computer_name"] = lambda: net["v"]
            if not os.environ.get("COMPUTERNAME"):
                globals()["_mac_local_hostname"] = lambda: "Erics-14-Silver-Bullet"
                with _IDENTITY_LOCK:
                    _IDENTITY.update(name=None, aliases=[], path=None)
                assert computer_name() == "Erics-14-Silver-Bullet", computer_name()
                assert my_computer_names() == {"erics-14-silver-bullet", "mac"}, my_computer_names()
                saved = json.loads((REC_DIR / COMPUTER_IDENTITY_FILE).read_text())
                assert saved["name"] == "Erics-14-Silver-Bullet" and saved["aliases"] == ["mac"], saved
                # network name changes back and forth → name never changes
                net["v"] = "Erics-14-Silver-Bullet"
                assert computer_name() == "Erics-14-Silver-Bullet"
                net["v"] = "dhcp-12"
                assert "dhcp-12" in my_computer_names() and computer_name() == "Erics-14-Silver-Bullet"
                # reload from disk (fresh process)
                globals()["_mac_local_hostname"] = lambda: "Somethingelse"
                with _IDENTITY_LOCK:
                    _IDENTITY.update(name=None, aliases=[], path=None)
                assert computer_name() == "Erics-14-Silver-Bullet"
                # alias status files: own removed, a different computer's file with that name kept
                folder = Path(td) / "status"
                folder.mkdir()
                (folder / "mac.json").write_text(json.dumps({"computer": "mac"}))
                (folder / "mac.txt").write_text("x")
                (folder / "dhcp-12.json").write_text(json.dumps({"computer": "Other-PC"}))
                (folder / "dhcp-12.txt").write_text("x")
                gone = remove_alias_status_files(folder)
                assert sorted(gone) == ["mac.json", "mac.txt"], gone
                assert (folder / "dhcp-12.json").is_file() and (folder / "dhcp-12.txt").is_file()
                # env override wins, saved name still counts as mine
                os.environ["TWITCH_RECORDER_COMPUTER_NAME"] = "Custom Name"
                assert computer_name() == "Custom-Name"
                assert "erics-14-silver-bullet" in my_computer_names()
                os.environ.pop("TWITCH_RECORDER_COMPUTER_NAME", None)
    finally:
        REC_DIR = prev_rec
        globals()["SELF_TEST_MODE"] = prev_mode
        globals()["_network_computer_name"], globals()["_mac_local_hostname"] = prev_net, prev_mac
        if prev_env is not None:
            os.environ["TWITCH_RECORDER_COMPUTER_NAME"] = prev_env
        else:
            os.environ.pop("TWITCH_RECORDER_COMPUTER_NAME", None)
        with _IDENTITY_LOCK:
            _IDENTITY.clear()
            _IDENTITY.update(prev_ident)


def _self_test_v671():
    """v6.71: originals one copy per stream — covered / held / slot / shorter never blocks."""
    import tempfile as _tmp71
    global REC_DIR, DRIVE_PARTS_DIR, PIPELINE_FILE
    prev_g = (REC_DIR, DRIVE_PARTS_DIR, PIPELINE_FILE)
    with PIPELINE_LOCK:
        prev_p = {k: (json.loads(json.dumps(PIPELINE.get(k))) if k in PIPELINE else None)
                  for k in ("originals", "oneCopy")}
    prev_probe = globals()["probe_media"]
    try:
        with _tmp71.TemporaryDirectory(prefix="tar-671-") as td:
            td = Path(td)
            REC_DIR = td / "rec"
            DRIVE_PARTS_DIR = REC_DIR / "Drive parts"
            PIPELINE_FILE = REC_DIR / ".drive-pipeline.json"
            REC_DIR.mkdir(parents=True)
            tgt = td / "Twitch"
            (tgt / ORIGINALS_SUBDIR).mkdir(parents=True)
            (tgt / STATUS_SUBDIR).mkdir(parents=True)
            globals()["probe_media"] = lambda _p: {"duration": 3600.0}
            with PIPELINE_LOCK:
                PIPELINE["oneCopy"] = True
                PIPELINE["originals"] = {}
            if not originals_one_copy_enabled():
                return
            name = "selftest671-Sat-2026-11-07T21-02-46.ogg"
            (REC_DIR / name).write_bytes(b"r" * 5000)
            _u, st = parse_recording_stamp(name)
            now = time.time()

            def reg():
                with PIPELINE_LOCK:
                    PIPELINE["originals"] = {}
                register_original(name, "selftest671", "stream")
                with PIPELINE_LOCK:
                    return dict(PIPELINE["originals"][name])

            # alone → send (writes "sending" manifest)
            d = reg()
            info = original_one_copy_gate(name, d, str(tgt), REC_DIR / name, now=now)
            assert isinstance(info, dict) and not info.get("skip"), info
            mine = _sent_orig_manifest_dir(tgt) / f"{Path(name).stem}__{computer_name()}.json"
            assert json.loads(mine.read_text())["state"] == "sending"
            mine.unlink()
            # live v6.71 peer "AAA-Peer" sorts first and watches the streamer → held
            peer = {"computer": "AAA-Peer", "updatedAtEpoch": now, "helperVersion": "6.71",
                    "autoRecArmed": ["selftest671"], "recording": []}
            (tgt / STATUS_SUBDIR / "AAA-Peer.json").write_text(json.dumps(peer))
            if computer_name().lower() > "aaa-peer":
                d = reg()
                r = original_one_copy_gate(name, d, str(tgt), REC_DIR / name, now=now)
                assert r and r.get("skip") and r["snap"]["status"] == "held", r
                assert originals_due(set(), now) == []
                assert originals_due(set(), now + ORIGINAL_STAGGER_SECS + 1) == [name]
                # old peer doesn't count
                peer["helperVersion"] = "6.70"
                (tgt / STATUS_SUBDIR / "AAA-Peer.json").write_text(json.dumps(peer))
                assert original_send_slot(str(tgt), "selftest671", now=now)[0] == 0
                # stale peer doesn't count
                peer.update(helperVersion="6.71", updatedAtEpoch=now - 3600)
                (tgt / STATUS_SUBDIR / "AAA-Peer.json").write_text(json.dumps(peer))
                assert original_send_slot(str(tgt), "selftest671", now=now)[0] == 0
            # peer's covering original in Drive → covered (local kept)
            other = "selftest671-Sat-2026-11-07T21-02-32.ogg"
            (tgt / ORIGINALS_SUBDIR / other).write_bytes(b"o" * 7000)
            md = _sent_orig_manifest_dir(tgt)
            md.mkdir(parents=True, exist_ok=True)
            man = {"kind": "twitch-recorder-sent-original", "computer": "AAA-Peer", "username": "selftest671",
                   "startEpoch": st - 14, "durationSecs": 3610.0, "state": "sent", "driveName": other,
                   "size": 7000, "updatedAt": now}
            (md / "x__AAA-Peer.json").write_text(json.dumps(man))
            d = reg()
            r = original_one_copy_gate(name, d, str(tgt), REC_DIR / name, now=now)
            assert r and r.get("skip") and r["snap"]["status"] == "covered", r
            assert (REC_DIR / name).is_file()
            # manual send always copies
            d = dict(d, source="manual")
            assert original_one_copy_gate(name, d, str(tgt), REC_DIR / name, now=now) is None
            # their copy changed size → not covered
            (tgt / ORIGINALS_SUBDIR / other).write_bytes(b"o" * 10)
            assert find_other_original(str(tgt), "selftest671", st, 3600.0, now=now)[0] is None
            (tgt / ORIGINALS_SUBDIR / other).write_bytes(b"o" * 7000)
            # theirs is shorter (missed the last 20 min) → ours still sends
            man["durationSecs"] = 2400.0
            (md / "x__AAA-Peer.json").write_text(json.dumps(man))
            assert find_other_original(str(tgt), "selftest671", st, 3600.0, now=now)[0] is None
            # fresh "sending" claim → wait; stale claim → ignored
            man.update(durationSecs=3610.0, state="sending", updatedAt=now)
            (md / "x__AAA-Peer.json").write_text(json.dumps(man))
            assert find_other_original(str(tgt), "selftest671", st, 3600.0, now=now)[0] == "sending"
            assert find_other_original(str(tgt), "selftest671", st, 3600.0,
                                       now=now + ORIGINAL_CLAIM_STALE_SECS + 5)[0] is None
            # a covered original is never re-queued by the delivery loop
            with PIPELINE_LOCK:
                PIPELINE["originals"][name]["status"] = "covered"
            assert name not in originals_due(set(), now + 99999)
            assert drive_stuck_counts()["originals"] == 0
    finally:
        globals()["probe_media"] = prev_probe
        REC_DIR, DRIVE_PARTS_DIR, PIPELINE_FILE = prev_g
        with PIPELINE_LOCK:
            for k, v in prev_p.items():
                if v is None:
                    PIPELINE.pop(k, None)
                else:
                    PIPELINE[k] = v


def _self_test_v677():
    """v6.77: an original whose local file is gone stops retrying (gone), re-checks, comes back."""
    import tempfile as _tmp77
    global REC_DIR, DRIVE_PARTS_DIR, PIPELINE_FILE, ORIGINAL_GONE_ENV_OFF
    prev_g = (REC_DIR, DRIVE_PARTS_DIR, PIPELINE_FILE, ORIGINAL_GONE_ENV_OFF)
    with PIPELINE_LOCK:
        prev_p = {k: (json.loads(json.dumps(PIPELINE.get(k))) if k in PIPELINE else None)
                  for k in ("originals",)}
    prev_kicks = set(DELIVERY_STATE["force"])
    try:
        with _tmp77.TemporaryDirectory(prefix="tar-677-") as td:
            td = Path(td)
            REC_DIR = td / "rec"
            DRIVE_PARTS_DIR = REC_DIR / "Drive parts"
            PIPELINE_FILE = REC_DIR / ".drive-pipeline.json"
            REC_DIR.mkdir(parents=True)
            ORIGINAL_GONE_ENV_OFF = False
            name = "selftest677-Fri-2026-11-13T10-00-00.ogg"
            (REC_DIR / name).write_bytes(b"g" * 3000)
            (REC_DIR / "other-file.ogg").write_bytes(b"x")
            with PIPELINE_LOCK:
                PIPELINE["originals"] = {}
            assert register_original(name, "selftest677", "stream")["status"] == "queued"
            (REC_DIR / name).unlink()  # deleted in Finder
            t0 = time.time()
            with PIPELINE_LOCK:
                d0 = dict(PIPELINE["originals"][name])
            # first checks: still "error" (grace period / check count not reached)
            r = _original_missing_update(name, d0, t0)
            assert r["status"] == "error" and r["missingChecks"] == 1, r
            r = _original_missing_update(name, r, t0 + 300)
            r = _original_missing_update(name, r, t0 + 600)
            assert r["status"] == "error" and r["missingChecks"] == 3, r  # 3 checks but < 30 min
            assert drive_stuck_counts()["originals"] == 1
            # unmounted / empty folder never marks gone
            (REC_DIR / "other-file.ogg").unlink()
            for f in REC_DIR.iterdir():
                if f.is_file():
                    f.unlink()
            r = _original_missing_update(name, r, t0 + ORIGINAL_GONE_GRACE_SECS + 1)
            assert r["status"] == "error", r
            (REC_DIR / "other-file.ogg").write_bytes(b"x")
            r = _original_missing_update(name, r, t0 + ORIGINAL_GONE_GRACE_SECS + 2)
            assert r["status"] == "gone" and r["error"] is None and r.get("goneAt"), r
            # terminal: not due on the 5-min error retry, not counted as failed / stuck
            assert name not in originals_due(set(), t0 + ORIGINAL_GONE_GRACE_SECS + 900)
            assert name not in originals_due({"*"}, t0 + ORIGINAL_GONE_GRACE_SECS + 900)
            assert drive_stuck_counts()["originals"] == 0
            hs = _pipeline_health_summary()
            assert hs["origErrors"] == 0 and hs["origGone"] == 1, hs
            # low-frequency re-check, or a named Check again
            assert name in originals_due(set(), t0 + ORIGINAL_GONE_GRACE_SECS + ORIGINAL_GONE_RECHECK_SECS + 10)
            assert name in originals_due({name}, t0 + ORIGINAL_GONE_GRACE_SECS + 900)
            r = deliver_original(name)  # still missing → stays gone
            assert r["status"] == "gone", r
            payload, code = api_pipeline_original({"name": name, "action": "recheck"})
            assert code == 200 and payload["ok"] and payload["found"] is False, payload
            # opt-out: gone entries go back to the 5-min retry and nothing new turns gone
            ORIGINAL_GONE_ENV_OFF = True
            assert name in originals_due(set(), time.time() + DELIVERY_ERROR_RETRY_SECS + 5)
            with PIPELINE_LOCK:
                dd = dict(PIPELINE["originals"][name], status="error", missingChecks=50, missingSince=1.0)
            assert _original_missing_update(name, dd, time.time())["status"] == "error"
            _orig_update(name, status="gone")
            ORIGINAL_GONE_ENV_OFF = False
            # the file comes back → Check again queues it and resets the counters
            (REC_DIR / name).write_bytes(b"g" * 3000)
            payload, code = api_pipeline_original({"name": name, "action": "recheck"})
            assert code == 200 and payload["found"] is True and payload["original"]["status"] == "queued", payload
            with PIPELINE_LOCK:
                d = PIPELINE["originals"][name]
                assert not d.get("missingChecks") and not d.get("goneAt"), d
            # a re-registered (restored) file is queued again even when it was gone
            _orig_update(name, status="gone")
            assert register_original(name, "selftest677", "stream")["status"] == "queued"
            # Dismiss forgets an unsent entry; unknown names are 404
            _orig_update(name, status="gone")
            payload, code = api_pipeline_original({"name": name, "action": "dismiss"})
            assert code == 200 and payload["dismissed"], payload
            with PIPELINE_LOCK:
                assert name not in PIPELINE["originals"]
            assert api_pipeline_original({"name": name, "action": "recheck"})[1] == 404
    finally:
        REC_DIR, DRIVE_PARTS_DIR, PIPELINE_FILE, ORIGINAL_GONE_ENV_OFF = prev_g
        DELIVERY_STATE["force"].clear()
        DELIVERY_STATE["force"].update(prev_kicks)
        with PIPELINE_LOCK:
            for k, v in prev_p.items():
                if v is None:
                    PIPELINE.pop(k, None)
                else:
                    PIPELINE[k] = v


def original_enabled_for(username):
    u = (username or "").lower()
    with PIPELINE_LOCK:
        return bool(PIPELINE.get("origEnabled", True)) and bool((PIPELINE.get("origUsers") or {}).get(u, True))


def set_original_user_pref(username, on):
    u = safe_username(username) if username else None
    if not u:
        return
    with PIPELINE_LOCK:
        users = PIPELINE.setdefault("origUsers", {})
        if users.get(u) == bool(on):
            return
        users[u] = bool(on)
    _pipeline_save()


# ---- v6.77: originals whose local file is gone stop retrying forever -------------------------------
# Before v6.77 an original whose file was deleted / moved outside the page (Finder, Explorer) stayed
# "error: local original is missing" and was retried every 5 min forever (macbookpro showed 4 of them
# every cycle, counted as failed in health / status file). Now, once the file is confirmed missing on
# ORIGINAL_GONE_CHECKS checks spread over at least ORIGINAL_GONE_GRACE_SECS — and ~/TwitchRecordings
# itself is there and not empty (an unmounted / disconnected folder never marks anything gone) — the
# original becomes "gone": terminal, not retried, not counted as failed. "Check again" on the page
# re-checks at once; the helper also re-checks quietly every ORIGINAL_GONE_RECHECK_SECS, and a file
# that comes back is sent normally. "Dismiss" forgets the entry. Env TWITCH_RECORDER_MARK_GONE_ORIGINALS=0
# keeps the old behaviour (error + retry every 5 min).
ORIGINAL_GONE_ENV_OFF = (os.environ.get("TWITCH_RECORDER_MARK_GONE_ORIGINALS") or "").strip() == "0"
ORIGINAL_GONE_CHECKS = max(1, int(float(os.environ.get("TWITCH_RECORDER_GONE_CHECKS") or 3)))
ORIGINAL_GONE_GRACE_SECS = float(os.environ.get("TWITCH_RECORDER_GONE_GRACE_SECS") or 1800)
ORIGINAL_GONE_RECHECK_SECS = float(os.environ.get("TWITCH_RECORDER_GONE_RECHECK_SECS") or 6 * 3600)
ORIGINAL_GONE_NOTE = "Local file gone — not sent (deleted or moved from ~/TwitchRecordings)"


def mark_gone_originals_enabled():
    return not ORIGINAL_GONE_ENV_OFF


def _rec_dir_looks_mounted(missing_name=None):
    """True when REC_DIR exists and holds at least one other entry (not an empty / unmounted folder)."""
    try:
        if not REC_DIR.is_dir():
            return False
        for e in os.scandir(str(REC_DIR)):  # helper state files (.drive-pipeline.json …) don't count
            if e.name != missing_name and not e.name.startswith("."):
                return True
    except OSError:
        return False
    return False


def _original_missing_update(name, d, now):
    """Local file not there: count the check; mark "gone" once confirmed (v6.77)."""
    checks = int(d.get("missingChecks") or 0) + 1
    since = float(d.get("missingSince") or 0) or now
    if d.get("status") == "gone":  # quiet re-check: still gone
        return _orig_update(name, lastAttempt=now, missingChecks=checks, missingSince=since)
    if (mark_gone_originals_enabled() and checks >= ORIGINAL_GONE_CHECKS
            and now - since >= ORIGINAL_GONE_GRACE_SECS and _rec_dir_looks_mounted(name)):
        log(f"drive original gone: {name} — local file missing on {checks} checks since "
            f"{_iso_local(since)}; not retrying (re-checks every {ORIGINAL_GONE_RECHECK_SECS / 3600:.0f} h)")
        return _orig_update(name, status="gone", error=None, note=ORIGINAL_GONE_NOTE, lastAttempt=now,
                            missingChecks=checks, missingSince=since, goneAt=now, holdUntil=None)
    return _orig_update(name, status="error", error="local original is missing (deleted?)",
                        lastAttempt=now, missingChecks=checks, missingSince=since)


def recheck_original(name, dismiss=False):
    """v6.77: page "Check again" / "Dismiss" for an original whose local file is gone."""
    name = basename_of(name)
    with PIPELINE_LOCK:
        d = (PIPELINE.get("originals") or {}).get(name) if name else None
        d = dict(d) if d else None
    if not d:
        return {"ok": False, "error": "that original is not in the Drive send list"}, 404
    if dismiss:
        if d.get("status") == "sent":
            return {"ok": False, "error": "already in Drive — nothing to dismiss"}, 409
        forget_original_if_unsent(name)
        return {"ok": True, "dismissed": True, "name": name}, 200
    if (REC_DIR / name).is_file():
        snap = _orig_update(name, status="queued", error=None, note="File is back — sending",
                            missingChecks=0, missingSince=None, goneAt=None)
        request_delivery(name)
        return {"ok": True, "found": True, "driveFound": bool(detect_drive_roots()), "original": snap}, 200
    snap = _orig_update(name, lastAttempt=time.time())
    return {"ok": True, "found": False, "original": snap,
            "message": f"{name} is still not in ~/TwitchRecordings — nothing to send"}, 200


def _orig_update(name, **kw):
    with PIPELINE_LOCK:
        d = PIPELINE.setdefault("originals", {}).get(name)
        if d is None:
            return None
        d.update(kw)
        d["updatedAt"] = time.time()
        snap = dict(d)
    _pipeline_save()
    return snap


def _file_is_recording(path):
    try:
        ap = os.path.abspath(str(path))
    except OSError:
        return False
    with LOCK:
        for rec in ACTIVE.values():
            f = rec.get("file") or ""
            if f and os.path.abspath(f) == ap:
                return True
    return False


def register_original(name, username=None, source="stream", force=False):
    """Queue one finished native recording for copy to Drive/Originals. Idempotent."""
    name = basename_of(name)
    if not name or is_music_export_name(name) or is_seamless_export_name(name):
        return None
    p = REC_DIR / name
    try:
        size = p.stat().st_size
    except OSError:
        return None
    now = time.time()
    with PIPELINE_LOCK:
        origs = PIPELINE.setdefault("originals", {})
        d = origs.get(name)
        if d and not force and d.get("status") in ("queued", "sending", "sent", "waiting", "held", "covered"):
            return dict(d)
        if d and d.get("status") == "sent" and force and d.get("size") == size:
            return dict(d)  # already in Drive, unchanged
        origs[name] = {
            "name": name, "base": Path(name).stem, "username": username or name.split("-")[0],
            "size": size, "status": "queued", "target": None, "dest": None, "action": None,
            "sentAt": None, "error": None, "note": "Queued — sending before voice removal",
            "source": source, "createdAt": (d or {}).get("createdAt") or now, "updatedAt": now,
            "lastAttempt": 0, "computer": computer_name(),
        }
        if len(origs) > 400:
            old = sorted(origs.values(), key=lambda x: x.get("updatedAt") or 0)
            for x in old[: len(old) - 400]:
                origs.pop(x.get("name"), None)
        snap = dict(origs[name])
    _pipeline_save()
    return snap


def deliver_original(name):
    """Copy one original into <target>/Originals. Never touches the local file."""
    with PIPELINE_LOCK:
        d = (PIPELINE.get("originals") or {}).get(name)
        if not d:
            return None
        d = dict(d)
    if d.get("status") == "sent":
        return d
    src = REC_DIR / name
    if not src.is_file():
        return _original_missing_update(name, d, time.time())  # v6.77: "gone" once confirmed
    if d.get("missingChecks") or d.get("status") == "gone":  # v6.77: the file is back
        log(f"drive original: {name} is back in {REC_DIR} — sending")
        d = _orig_update(name, missingChecks=0, missingSince=None, goneAt=None,
                         status="queued", note=None) or d
    if _file_is_recording(src):
        return _orig_update(name, status="waiting", note="Still recording — will send when it finishes",
                            lastAttempt=time.time())
    roots = detect_drive_roots()
    if not roots:
        return _orig_update(name, status="waiting", error=None, lastAttempt=time.time(),
                            note="Waiting for Drive (Drive for Desktop not found)")
    try:
        target, _kind, err = resolve_delivery_target(roots, create=True)
    except PermissionError:
        target, err = None, drive_permission_message()
    except OSError as e:
        target, err = None, f"cannot create target folder: {e}"
    if err or not target:
        return _orig_update(name, status="error", error=err or "no target", lastAttempt=time.time())
    dest_dir = Path(target) / ORIGINALS_SUBDIR
    # v6.71: one copy per stream for originals too (another computer may already have sent it)
    oc = None
    try:
        oc = original_one_copy_gate(name, d, target, src)
    except Exception as e:
        log(f"one-copy originals: check skipped for {name}: {e}")
    if isinstance(oc, dict) and oc.get("skip"):
        return oc.get("snap")
    _orig_update(name, status="sending", error=None, target=str(dest_dir), lastAttempt=time.time(),
                 note=None, holdUntil=None)
    DELIVERY_STATE["busy"] = True
    DELIVERY_STATE["base"] = Path(name).stem
    try:
        try:
            dest, action = place_in_drive(src, dest_dir, name)
            size = src.stat().st_size
        except Exception as e:
            log(f"drive original error {name}: {e}")
            msg = drive_permission_message() if isinstance(e, PermissionError) else (str(e) or type(e).__name__)
            if oc:
                write_original_manifest(target, name, "error", None, None, oc)
            return _orig_update(name, status="error", error=msg)
        # v6.51: the copy is in Drive — a failing log line can no longer mark it "error"
        snap = _orig_update(name, status="sent", sentAt=time.time(), dest=str(dest), action=action,
                            size=size, error=None)
        if oc:
            write_original_manifest(target, name, "sent", Path(dest).name, size, oc)
        log(f"drive original {action}: {name} → {dest}")
        return snap
    finally:
        DELIVERY_STATE["busy"] = False
        DELIVERY_STATE["base"] = None


def originals_due(forced, now):
    with PIPELINE_LOCK:
        todo = []
        for name, d in (PIPELINE.get("originals") or {}).items():
            st = d.get("status")
            if st in ("queued", "waiting") or name in forced or ("*" in forced and st in ("error", "held")):
                todo.append(name)
            elif st == "error" and now - float(d.get("lastAttempt") or 0) > DELIVERY_ERROR_RETRY_SECS:
                todo.append(name)
            elif st == "held" and now >= float(d.get("holdUntil") or 0):  # v6.71
                todo.append(name)
            elif st == "gone":  # v6.77: terminal — only a quiet low-frequency re-check
                every = ORIGINAL_GONE_RECHECK_SECS if mark_gone_originals_enabled() else DELIVERY_ERROR_RETRY_SECS
                if now - float(d.get("lastAttempt") or 0) > every:
                    todo.append(name)
    return todo


def originals_snapshot(limit=60):
    with PIPELINE_LOCK:
        items = sorted((PIPELINE.get("originals") or {}).values(),
                       key=lambda d: d.get("updatedAt") or 0, reverse=True)
        return [{k: d.get(k) for k in (
            "name", "base", "username", "size", "status", "target", "dest", "action", "sentAt",
            "error", "note", "source", "computer", "createdAt", "updatedAt",
            "holdUntil", "coveredBy", "durationSecs", "goneAt", "missingSince")} for d in items[:limit]]


def forget_original_if_unsent(name):
    with PIPELINE_LOCK:
        origs = PIPELINE.get("originals") or {}
        d = origs.get(name)
        if d is None or d.get("status") == "sent":
            return
        origs.pop(name, None)
    _pipeline_save()


def wait_for_originals(job_id, names, progress):
    """Hold the voice-removal job until its originals are sent / waiting / failed."""
    deadline = time.time() + ORIGINAL_WAIT_SECS
    announced = False
    while time.time() < deadline:
        with PIPELINE_LOCK:
            origs = PIPELINE.get("originals") or {}
            pending = [n for n in names if (origs.get(n) or {}).get("status") in ("queued", "sending")]
        if not pending:
            return
        if not announced:
            progress("Sending the original to Drive first…", 2)
            _set_music_job(job_id, phase="original")
            announced = True
            request_delivery(None)
        _check_cancel(job_id)
        time.sleep(1)
    log(f"pipeline job={job_id}: originals still sending after {ORIGINAL_WAIT_SECS:.0f}s — continuing")


def api_pipeline_original(body):
    body = body if isinstance(body, dict) else {}
    act = str(body.get("action") or "").strip().lower()
    if act in ("recheck", "dismiss"):  # v6.77: originals whose local file is gone
        return recheck_original(body.get("name"), dismiss=(act == "dismiss"))
    target = resolve_download_path(body.get("name"))
    if not target:
        return {"ok": False, "error": "not found in ~/TwitchRecordings"}, 404
    if is_music_export_name(target.name) or is_seamless_export_name(target.name):
        return {"ok": False, "error": "pick an original recording (not a -music / seamless export)"}, 400
    if _file_is_recording(target):
        return {"ok": False, "error": "still recording — it is sent automatically when it finishes"}, 409
    snap = register_original(target.name, source="manual", force=True)
    if not snap:
        return {"ok": False, "error": "could not queue that file"}, 400
    if snap.get("status") != "sent":
        _orig_update(target.name, status="queued")
    found = bool(detect_drive_roots())
    request_delivery(target.name)
    return {"ok": True, "driveFound": found, "original": snap,
            "message": "sending…" if found else "Waiting for Drive — Drive for Desktop not found"}, 200


def files_payload():
    REC_DIR.mkdir(parents=True, exist_ok=True)
    with LOCK:
        reap_locked()
        active_paths = {}
        for user, rec in ACTIVE.items():
            path = rec.get("file") or ""
            if path:
                active_paths[os.path.abspath(path)] = user
    entries = []
    try:
        names = list(REC_DIR.iterdir())
    except OSError as e:
        return {"ok": False, "error": str(e), "files": []}
    for p in names:
        # v6.35: hide dotfiles (.drive-history.json, .partial temps, .DS_Store)
        if p.name.startswith("."):
            continue
        try:
            if not p.is_file():
                continue
            st = p.stat()
        except OSError:
            continue
        abspath = os.path.abspath(str(p))
        recording = abspath in active_paths
        entries.append(
            {
                "name": p.name,
                "path": str(p),
                "size": int(st.st_size),
                "mtime": int(st.st_mtime),
                "recording": recording,
                "url": "/api/download/" + urllib.parse.quote(p.name),
            }
        )
    entries.sort(key=lambda e: e["mtime"], reverse=True)
    entries = entries[:FILES_CAP]
    return {"ok": True, "dir": str(REC_DIR), "files": entries}


# ─── v6.41: STATUS FILE IN GOOGLE DRIVE (REMOTE HEARTBEAT) ─────
# Eric records on several computers (and one of them can't run anything but the helper), and
# nobody can tell from outside whether a given helper is up, armed, recording or stuck on a
# Drive send. Every few minutes — and right away when something changes (a recording starts or
# stops, a delivery is sent or fails) — the helper writes a small status file for THIS computer
# into the Drive target via Drive for Desktop:
#   <Drive target>/Recorder status/<computer>.txt   (plain-English summary)
#   <Drive target>/Recorder status/<computer>.json  (same facts, machine-readable)
# Anyone (or any assistant) with Drive access can read them; a file that stops updating means
# that computer is off, asleep, offline, or its helper isn't running. Writes are atomic
# (temp + rename) and never block recording; failures are soft and show in /api/health.
STATUS_SUBDIR = "Recorder status"
STATUS_FILE_INTERVAL_SECS = max(30, int(os.environ.get("TWITCH_RECORDER_STATUS_SECS") or 300))
STATUS_FILE_TICK_SECS = max(1.0, float(os.environ.get("TWITCH_RECORDER_STATUS_TICK_SECS") or 15))
STATUS_FILE_MIN_GAP_SECS = max(0.0, float(os.environ.get("TWITCH_RECORDER_STATUS_MIN_GAP_SECS") or 20))
STATUS_FILE_WAKE = threading.Event()
STATUS_FILE_LOCK = threading.Lock()
STATUS_FILE = {"lastWrittenAt": 0.0, "lastAttemptAt": 0.0, "folder": None, "txtPath": None,
               "jsonPath": None, "error": None, "sig": None, "writes": 0,
               # v6.47: local mirror under REC_DIR (no FDA) + Drive write tracked separately
               "localLastWrittenAt": 0.0, "localTxtPath": None, "localError": None}
PAGE_SEEN = {"at": 0.0, "armed": []}
HELPER_STARTED_AT = time.time()

# ─── v6.49: HELPER SOLO-WATCH WHEN THE RECORDER PAGE IS CLOSED ─────────
# Persist the last Auto-Rec armed list (+ per-streamer /api/record options) so a reboot
# or closed Chrome tab does not leave the helper idle while an armed streamer goes live.
def _solo_watch_path():
    return REC_DIR / ".solo-watch.json"

SOLO_WATCH_LOCK = threading.Lock()
SOLO_WATCH = {
    "enabled": True,  # default on; older pages that never send the toggle stay on
    "users": {},  # username -> {quality, afterStream, sendOriginal}
    "active": False,  # True while the background loop considers the page gone
    "lastCheckAt": 0.0,
    "lastError": None,
    "startedByHelper": [],  # usernames this process started via solo-watch (still ACTIVE)
    "loggedWatching": False,
}
SOLO_WATCH_WAKE = threading.Event()


def _solo_default_opts(username=None):
    u = (username or "").lower()
    with PIPELINE_LOCK:
        after = bool(PIPELINE.get("enabled", True)) and bool(PIPELINE.get("users", {}).get(u, True))
        send_o = bool(PIPELINE.get("origEnabled", True)) and bool(
            (PIPELINE.get("origUsers") or {}).get(u, True)
        )
    return {"quality": "audio_only", "afterStream": after, "sendOriginal": send_o}


def _solo_normalize_opts(opts, username=None):
    base = _solo_default_opts(username)
    if not isinstance(opts, dict):
        return base
    q = opts.get("quality")
    base["quality"] = q if q in ("audio_only", "best") else "audio_only"
    if "afterStream" in opts:
        base["afterStream"] = bool(opts.get("afterStream"))
    if "sendOriginal" in opts:
        base["sendOriginal"] = bool(opts.get("sendOriginal"))
    return base


def solo_watch_load():
    """Load ~/TwitchRecordings/.solo-watch.json (armed list + options + enabled)."""
    try:
        data = json.loads(_solo_watch_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    users = {}
    raw_users = data.get("users") if isinstance(data.get("users"), dict) else {}
    for k, v in raw_users.items():
        u = safe_username(k)
        if not u:
            continue
        users[u] = _solo_normalize_opts(v if isinstance(v, dict) else {}, u)
        if len(users) >= 50:
            break
    with SOLO_WATCH_LOCK:
        # missing key = default on (older pages / first run)
        SOLO_WATCH["enabled"] = data.get("enabled") is not False
        SOLO_WATCH["users"] = users
    if users:
        log(f"solo watch: loaded {len(users)} armed streamer(s) from disk — "
            + ", ".join(list(users.keys())[:8]) + ("…" if len(users) > 8 else ""))


def solo_watch_save_locked():
    """Caller holds SOLO_WATCH_LOCK. Atomic temp+rename like .drive-pipeline.json."""
    blob = json.dumps({
        "enabled": bool(SOLO_WATCH.get("enabled", True)),
        "users": dict(SOLO_WATCH.get("users") or {}),
        "updatedAt": time.time(),
    }, indent=1).encode("utf-8")
    try:
        REC_DIR.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(_solo_watch_path(), blob)
    except Exception as e:
        log(f"solo watch state write failed: {e}")


def solo_watch_set_enabled(on, save=True):
    on = bool(on)
    with SOLO_WATCH_LOCK:
        if SOLO_WATCH.get("enabled") is on:
            return False
        SOLO_WATCH["enabled"] = on
        if save:
            solo_watch_save_locked()
    log(f"solo watch: {'on' if on else 'OFF'} (keep recording armed streamers if the page is closed)")
    SOLO_WATCH_WAKE.set()
    STATUS_FILE_WAKE.set()
    return True


def solo_watch_remember_options(username, quality=None, after_stream=None, send_original=None):
    """Remember last /api/record options for a streamer (used when the page is gone).

    Only updates (or adds) when the streamer is already in the persisted armed list or
    the latest page heartbeat lists them as Auto-Rec armed — a manual Start on someone
    not armed must not enroll them for solo-watch.
    """
    u = safe_username(username)
    if not u:
        return
    with STATUS_FILE_LOCK:
        page_armed = [str(a).lower() for a in (PAGE_SEEN.get("armed") or [])]
    with SOLO_WATCH_LOCK:
        users = dict(SOLO_WATCH.get("users") or {})
        if u not in users and u not in page_armed:
            return
        cur = dict(users.get(u) or _solo_default_opts(u))
        if quality in ("audio_only", "best"):
            cur["quality"] = quality
        if after_stream is not None:
            cur["afterStream"] = bool(after_stream)
        if send_original is not None:
            cur["sendOriginal"] = bool(send_original)
        users[u] = cur
        SOLO_WATCH["users"] = users
        solo_watch_save_locked()


def solo_watch_set_armed_users(usernames, explicit_empty=False):
    """Update persisted armed list from a fresh page heartbeat.

    Non-empty list replaces the set of users (options kept when already known).
    Explicit empty (page said armed= with nobody) clears the list — user turned Auto-Rec off.
    """
    cleaned = []
    for part in usernames or []:
        u = safe_username(part)
        if u and u not in cleaned:
            cleaned.append(u)
        if len(cleaned) >= 50:
            break
    with SOLO_WATCH_LOCK:
        prev = dict(SOLO_WATCH.get("users") or {})
        if not cleaned and explicit_empty:
            if not prev:
                return False
            SOLO_WATCH["users"] = {}
            solo_watch_save_locked()
            changed = True
        elif cleaned:
            next_users = {}
            for u in cleaned:
                next_users[u] = dict(prev.get(u) or _solo_default_opts(u))
            if next_users == prev:
                return False
            SOLO_WATCH["users"] = next_users
            solo_watch_save_locked()
            changed = True
        else:
            return False
    if changed:
        SOLO_WATCH_WAKE.set()
        STATUS_FILE_WAKE.set()
    return changed


def page_heartbeat_is_stale(now=None):
    """True when no fresh page heartbeat (never seen, or older than PAGE_HEARTBEAT_STALE_SECS)."""
    now = time.time() if now is None else now
    with STATUS_FILE_LOCK:
        seen_at = float(PAGE_SEEN.get("at") or 0.0)
    if not seen_at:
        return True
    try:
        stale = float(PAGE_HEARTBEAT_STALE_SECS)
    except (TypeError, ValueError):
        stale = 120.0
    if stale <= 0:
        return False
    return (now - seen_at) >= stale


def solo_watch_should_run(now=None, helper_started_at=None):
    """Decision logic for the background loop (no network). Self-test covers this.

    Active when: enabled, interval > 0, page heartbeat stale (or never seen), a persisted
    armed list exists, and the startup delay has elapsed (so a rebooting page can reconnect).
    """
    now = time.time() if now is None else now
    started = HELPER_STARTED_AT if helper_started_at is None else float(helper_started_at)
    with SOLO_WATCH_LOCK:
        enabled = SOLO_WATCH.get("enabled") is not False
        users = list((SOLO_WATCH.get("users") or {}).keys())
    if not enabled:
        return False, "disabled"
    if SOLO_WATCH_SECS <= 0:
        return False, "env-off"
    if not users:
        return False, "no-armed"
    if (now - started) < SOLO_WATCH_STARTUP_DELAY_SECS:
        # Only gate on startup delay when the page has never reported in (reboot race).
        with STATUS_FILE_LOCK:
            seen_at = float(PAGE_SEEN.get("at") or 0.0)
        if not seen_at:
            return False, "startup-delay"
    if not page_heartbeat_is_stale(now):
        # v6.64: the page is open but says it can't see Twitch → keep watching anyway
        with STATUS_FILE_LOCK:
            tw = PAGE_SEEN.get("twitch")
        if SOLO_COVER_PAGE and tw in PAGE_TWITCH_COVER:
            return True, "page-cant-see-twitch"
        return False, "page-open"
    return True, "page-closed"


def solo_watch_snapshot():
    with SOLO_WATCH_LOCK:
        users = sorted((SOLO_WATCH.get("users") or {}).keys())
        started = list(SOLO_WATCH.get("startedByHelper") or [])
        return {
            "enabled": SOLO_WATCH.get("enabled") is not False,
            "active": bool(SOLO_WATCH.get("active")),
            "users": users,
            "lastCheckAt": float(SOLO_WATCH.get("lastCheckAt") or 0.0) or None,
            "lastError": SOLO_WATCH.get("lastError"),
            "startedByHelper": started,
            "intervalSecs": SOLO_WATCH_SECS,
            "startupDelaySecs": SOLO_WATCH_STARTUP_DELAY_SECS,
            "reason": SOLO_WATCH.get("reason"),  # v6.64: page-closed / page-cant-see-twitch / page-open …
            "coverPage": SOLO_COVER_PAGE,  # v6.64
        }


def twitch_gql_is_live(username):
    """Lightweight live check via Twitch public GQL (no user credentials). Returns True/False.
    Raises on transport/parse errors so the caller can back off."""
    u = safe_username(username)
    if not u:
        return False
    body = json.dumps({
        "query": (
            "query($login:String!){ user(login:$login){ id login stream { id type } } }"
        ),
        "variables": {"login": u},
    }).encode("utf-8")
    req = urllib.request.Request(
        TWITCH_GQL_URL,
        data=body,
        headers={
            "Client-ID": TWITCH_GQL_CLIENT_ID,
            "Content-Type": "application/json",
            "User-Agent": f"TwitchAutoRecorder/{HELPER_VERSION}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise RuntimeError("gql: unexpected response")
    if data.get("errors"):
        # Soft: treat GraphQL errors as not-live rather than crashing the loop
        err0 = data["errors"][0] if isinstance(data["errors"], list) and data["errors"] else {}
        msg = (err0.get("message") if isinstance(err0, dict) else None) or "gql error"
        raise RuntimeError(f"gql: {msg}")
    user = ((data.get("data") or {}).get("user") if isinstance(data.get("data"), dict) else None)
    if not user:
        return False
    stream = user.get("stream") if isinstance(user, dict) else None
    return bool(stream and (stream.get("id") or stream.get("type")))


def twitch_streamlink_is_live(username):
    """Fallback live probe: streamlink --json (no credentials). True/False; raises on hard fail."""
    u = safe_username(username)
    sl = which_streamlink()
    if not u or not sl:
        return False
    try:
        r = subprocess.run(
            [sl, "--json", f"https://twitch.tv/{u}"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45,  # v6.51
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError("streamlink probe timed out") from e
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "")[:200].lower()
        if any(h in err for h in ("no playable streams", "no streams found", "is offline", "offline")):
            return False
        raise RuntimeError(f"streamlink probe failed (exit {r.returncode})")
    try:
        data = json.loads(r.stdout or "{}")
    except ValueError as e:
        raise RuntimeError("streamlink --json parse failed") from e
    streams = data.get("streams") if isinstance(data, dict) else None
    return bool(streams)


def streamer_is_live_public(username):
    """Prefer GQL; fall back to streamlink --json. Returns (live:bool, method:str)."""
    try:
        return bool(twitch_gql_is_live(username)), "gql"
    except Exception as gql_err:
        try:
            return bool(twitch_streamlink_is_live(username)), "streamlink"
        except Exception as sl_err:
            raise RuntimeError(f"gql: {gql_err}; streamlink: {sl_err}") from sl_err


def _solo_already_busy(username):
    """True if recording / starting / in restart grace — never double-start."""
    u = (username or "").lower()
    with LOCK:
        reap_locked()
        rec = ACTIVE.get(u)
        if not rec:
            return False
        if rec.get("want"):
            return True
        if float(rec.get("graceUntil") or 0) > time.time():
            return True
        return True  # any ACTIVE slot for this user


def solo_watch_start_user(username, opts):
    """Start via the same path as /api/record (supervisor, pipeline prefs, dedupe)."""
    u = safe_username(username)
    if not u:
        return None
    opts = _solo_normalize_opts(opts, u)
    # Mirror page /api/record: stamp pipeline prefs before start
    set_pipeline_user_pref(u, bool(opts.get("afterStream")))
    set_original_user_pref(u, bool(opts.get("sendOriginal")))
    result = start_record(u, opts.get("quality") or "audio_only", started_by="helper")
    if result.get("ok") and not result.get("already"):
        with SOLO_WATCH_LOCK:
            started = list(SOLO_WATCH.get("startedByHelper") or [])
            if u not in started:
                started.append(u)
            SOLO_WATCH["startedByHelper"] = started
        STATUS_FILE_WAKE.set()
        log(f"solo watch: {u} live — starting recording")
    return result


def solo_watch_prune_started():
    with LOCK:
        active = set(ACTIVE.keys())
    with SOLO_WATCH_LOCK:
        started = [u for u in (SOLO_WATCH.get("startedByHelper") or []) if u in active]
        SOLO_WATCH["startedByHelper"] = started


def solo_watch_tick():
    """One solo-watch cycle. Quiet on errors (backoff via lastError)."""
    solo_watch_prune_started()
    now = time.time()
    should, reason = solo_watch_should_run(now)
    with STATUS_FILE_LOCK:
        page_tw = PAGE_SEEN.get("twitch")
    with SOLO_WATCH_LOCK:
        was_active = bool(SOLO_WATCH.get("active"))
        prev_reason = SOLO_WATCH.get("reason")
        SOLO_WATCH["active"] = bool(should)
        SOLO_WATCH["reason"] = reason  # v6.64
        users = dict(SOLO_WATCH.get("users") or {})
        if should and (not was_active or reason != prev_reason):
            names = ", ".join(sorted(users.keys())[:8])
            more = "…" if len(users) > 8 else ""
            if reason == "page-cant-see-twitch":
                log(f"solo watch: recorder page is open but {page_twitch_label(page_tw)} — "
                    f"helper watching {names}{more} itself")
            else:
                log(f"solo watch: page closed — watching {names}{more}")
            SOLO_WATCH["loggedWatching"] = True
        elif not should and was_active:
            log(f"solo watch: idle ({reason})")
            SOLO_WATCH["loggedWatching"] = False
    if not should:
        return
    SOLO_WATCH_WAKE.clear()
    err = None
    for u, opts in list(users.items()):
        if _solo_already_busy(u):
            continue
        try:
            live, method = streamer_is_live_public(u)
            with SOLO_WATCH_LOCK:
                SOLO_WATCH["lastCheckAt"] = time.time()
                SOLO_WATCH["lastError"] = None
            if not live:
                continue
            log(f"solo watch: {u} live ({method}) — starting recording")
            solo_watch_start_user(u, opts)
        except Exception as e:
            err = str(e)[:240]
            with SOLO_WATCH_LOCK:
                SOLO_WATCH["lastCheckAt"] = time.time()
                # Don't spam: only log when the error text changes
                prev = SOLO_WATCH.get("lastError")
                SOLO_WATCH["lastError"] = err
            if err != prev:
                log(f"solo watch: live-check failed for {u}: {err}")
            # Back off the rest of this tick on transport errors
            break
    STATUS_FILE_WAKE.set()


def solo_watch_loop():
    """Background: every SOLO_WATCH_SECS when the page is gone, check armed streamers."""
    # Startup delay before first decision (page reconnect race after reboot)
    deadline = time.time() + SOLO_WATCH_STARTUP_DELAY_SECS
    while time.time() < deadline:
        SOLO_WATCH_WAKE.wait(timeout=min(5.0, max(0.5, deadline - time.time())))
        SOLO_WATCH_WAKE.clear()
        # If the page already heartbeated, no need to sit out the full delay for "page-open"
        with STATUS_FILE_LOCK:
            if float(PAGE_SEEN.get("at") or 0.0):
                break
    while True:
        try:
            solo_watch_tick()
        except Exception as e:
            log(f"solo watch: tick error: {e}")
            with SOLO_WATCH_LOCK:
                SOLO_WATCH["lastError"] = str(e)[:240]
        interval = SOLO_WATCH_SECS if SOLO_WATCH_SECS > 0 else 60.0
        SOLO_WATCH_WAKE.wait(timeout=max(5.0, interval))
        SOLO_WATCH_WAKE.clear()


def status_file_enabled():
    with PIPELINE_LOCK:
        return PIPELINE.get("statusToDrive", True) is not False


def _clean_page_version(raw):
    """v6.63: the page's own version from the heartbeat (?page=6.63); None when absent/garbage."""
    v = str(raw or "").strip()
    if not v or len(v) > 16 or not re.match(r"^\d+(\.\d+){0,3}$", v):
        return None
    return v


def page_version_outdated(page_version, helper_version=None):
    """v6.63: True when the open recorder page is an older build than this helper."""
    pv = _clean_page_version(page_version)
    if not pv:
        return False
    return _parse_version_tuple(pv) < _parse_version_tuple(helper_version or HELPER_VERSION)


def _clean_page_twitch(raw):
    """v6.64: the page's Twitch live-check state from the heartbeat (?tw=…); None when absent (older page)."""
    v = str(raw or "").strip().lower()
    return v if v in PAGE_TWITCH_STATES else None


def page_twitch_label(state):
    """v6.64: plain words for the page's Twitch state (status file / log)."""
    return {
        "off": "not connected to Twitch",
        "err": "its Twitch checks keep failing",
        "nocreds": "no Twitch Client ID/Secret in this browser",
    }.get(state or "", state or "")


def note_page_seen(raw_armed, page_version=None, page_twitch=None):
    users = []
    for part in str(raw_armed or "").split(","):
        u = safe_username(part)
        if u and u not in users:
            users.append(u)
        if len(users) >= 50:
            break
    with STATUS_FILE_LOCK:
        changed = users != PAGE_SEEN.get("armed")
        PAGE_SEEN["at"] = time.time()
        PAGE_SEEN["armed"] = users
        pv = _clean_page_version(page_version)  # v6.63
        if pv and pv != PAGE_SEEN.get("version"):
            PAGE_SEEN["version"] = pv
            changed = True
        tw = _clean_page_twitch(page_twitch)  # v6.64 (None = page too old to say)
        if tw != PAGE_SEEN.get("twitch"):
            changed = True
        PAGE_SEEN["twitch"] = tw
    # v6.49: persist armed list for solo-watch (empty = user cleared Auto-Rec — clear disk too)
    # v6.64: …except from a page with no Twitch setup at all (another browser / the Pages link
    # opened fresh): its empty list says nothing about what this computer should record.
    try:
        solo_watch_set_armed_users(users, explicit_empty=not (tw == "nocreds" and not users))
    except Exception as e:
        log(f"solo watch armed sync failed: {e}")
    if changed:
        STATUS_FILE_WAKE.set()
        SOLO_WATCH_WAKE.set()


def _iso_local(ts):
    try:
        if not ts:
            return None
        return datetime.datetime.fromtimestamp(float(ts)).astimezone().isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _short(text, limit=300):
    t = str(text or "")
    return t if len(t) <= limit else t[: limit - 1] + "…"


def _status_change_sig():
    """Cheap fingerprint of the things worth an immediate status write (no Drive I/O)."""
    with LOCK:
        reap_locked()
        active = tuple(sorted((u, basename_of(r.get("file") or ""), bool(r.get("retrying") or r.get("starting")))
                              for u, r in ACTIVE.items()))
        errs = tuple(sorted(LAST_ERROR.keys()))
    with PIPELINE_LOCK:
        dels = tuple(sorted((k, d.get("status")) for k, d in PIPELINE["deliveries"].items()))
        origs = tuple(sorted((k, d.get("status")) for k, d in (PIPELINE.get("originals") or {}).items()))
    q = music_demucs_queue_info()
    with STATUS_FILE_LOCK:
        armed = tuple(PAGE_SEEN.get("armed") or [])
    au = auto_update_snapshot()  # v6.43
    sw = solo_watch_snapshot()  # v6.49
    return repr((active, errs, dels, origs, int(q.get("running") or 0), int(q.get("waiting") or 0),
                 armed, pending_restart_needed(), au.get("enabled"), au.get("state"), au.get("lastError"),
                 au.get("remoteVersion"), sw.get("enabled"), sw.get("active"), tuple(sw.get("users") or [])))


def _drive_access_kind(err):
    """Classify a Drive write/resolve error for UI banners (fda / missing / other)."""
    e = str(err or "").lower()
    if "full disk access" in e or "operation not permitted" in e:
        return "fda"
    if "google drive for desktop not found" in e:
        return "missing"
    if "not found" in e and "drive" in e:
        return "missing"
    return "other"


def drive_access_snapshot():
    """v6.56: base snapshot + exact Full Disk Access path(s), settings link and the stuck backlog."""
    snap = _drive_access_snapshot_base()
    try:
        snap.update(drive_access_extra(snap.get("kind")))
    except Exception as e:
        snap["extraError"] = str(e)
    return snap


def _drive_access_snapshot_base():
    """Whether Drive status/delivery writes can succeed. Prefer STATUS_FILE.error from
    write_status_file (the real probe); when no error yet, refresh from Drive roots + target."""
    with STATUS_FILE_LOCK:
        err = STATUS_FILE.get("error")
        last = float(STATUS_FILE.get("lastWrittenAt") or 0.0)
    if err:
        return {"ok": False, "error": err, "kind": _drive_access_kind(err)}
    roots = detect_drive_roots()
    if not roots:
        return {"ok": False, "error": "Google Drive for Desktop not found", "kind": "missing"}
    try:
        target, _kind, terr = resolve_delivery_target(roots, create=False)
    except PermissionError:
        msg = drive_permission_message()
        return {"ok": False, "error": msg, "kind": _drive_access_kind(msg)}
    except Exception as e:
        msg = str(e) or type(e).__name__
        return {"ok": False, "error": msg, "kind": _drive_access_kind(msg)}
    if terr or not target:
        msg = terr or "Drive target unavailable"
        return {"ok": False, "error": msg, "kind": _drive_access_kind(msg)}
    # Drive found + writable path resolved; lastWrittenAt may still be 0 before first write
    return {"ok": True, "error": None, "kind": "ok"}


def status_local_paths():
    """Local Recorder status mirror under REC_DIR (no Full Disk Access needed)."""
    folder = REC_DIR / STATUS_SUBDIR
    name = computer_name()
    return folder, folder / f"{name}.txt", folder / f"{name}.json"


def build_status_doc(now=None):
    now = time.time() if now is None else now
    with LOCK:
        reap_locked()
        active_items = [(u, dict(r)) for u, r in ACTIVE.items()]
        last_errors = dict(LAST_ERROR)
    disk = disk_status()
    with STATUS_FILE_LOCK:
        page_at = float(PAGE_SEEN.get("at") or 0.0)
        armed = list(PAGE_SEEN.get("armed") or [])
        page_ver = PAGE_SEEN.get("version")  # v6.63
        page_tw = PAGE_SEEN.get("twitch")  # v6.64
    page_open = bool(page_at) and now - page_at < PAGE_HEARTBEAT_STALE_SECS  # v6.46
    recording = []
    for u, a in sorted(active_items):
        path = a.get("file") or ""
        recording.append({
            "username": u,
            "file": basename_of(path),
            "startedAt": a.get("sessionStartedAt") or a.get("startedAt") or "",
            "bytes": int(file_size(path) or 0) if path else 0,
            "segments": len(a.get("sessionSegments") or []) + 1,
            "retrying": bool(a.get("retrying") or a.get("starting")),
            "waitingForRestartUntil": _iso_local(a.get("graceUntil")) if float(a.get("graceUntil") or 0) > now else None,
        })
    dels = deliveries_snapshot(6)
    origs = originals_snapshot(6)
    with PIPELINE_LOCK:
        all_dels = list(PIPELINE["deliveries"].values())
        all_origs = list((PIPELINE.get("originals") or {}).values())
        pipe_on = bool(PIPELINE.get("enabled", True))
        orig_on = bool(PIPELINE.get("origEnabled", True))
    roots = detect_drive_roots()
    target, _kind, terr = resolve_delivery_target(roots, create=False) if roots else (None, "auto", "Google Drive for Desktop not found")
    recent = []
    try:
        for f in (files_payload().get("files") or []):
            if f.get("recording"):
                continue
            recent.append({"name": f.get("name"), "bytes": int(f.get("size") or 0),
                           "modifiedAt": _iso_local(f.get("mtime"))})
            if len(recent) >= 8:
                break
    except Exception:
        pass
    q = music_demucs_queue_info()
    ka = keep_awake_snapshot()
    au = auto_update_snapshot()  # v6.43
    vfails = voice_failures_snapshot(12, now=now)  # v6.78
    vfails_open = [v for v in vfails if not v.get("resolved") and not v.get("working")]
    doc = {
        "computer": computer_name(),
        "computerAliases": computer_aliases(),  # v6.75: older names of this same computer
        "updatedAt": _iso_local(now),
        "updatedAtEpoch": int(now),
        "nextUpdateBy": _iso_local(now + STATUS_FILE_INTERVAL_SECS),
        "staleAfterSecs": STATUS_FILE_INTERVAL_SECS * 3,
        "helperVersion": HELPER_VERSION,
        "diskVersion": disk_file_version(),
        "pendingRestart": pending_restart_needed(),
        "helperStartedAt": _iso_local(HELPER_STARTED_AT),
        "platform": sys.platform,
        "streamlink": bool(which_streamlink()),
        "ffmpeg": bool(which_ffmpeg()),
        "ffprobe": bool(_which_ffprobe()),  # v6.81
        "ffprobeHint": ffprobe_hint(),  # v6.81
        "demucs": demucs_available(),
        "diskFreeBytes": disk.get("diskFree"),
        "diskWarn": bool(disk.get("diskWarn")),
        "diskBlock": bool(disk.get("diskBlock")),
        "recorderPageOpen": page_open,
        "recorderPageLastSeen": _iso_local(page_at) if page_at else None,
        "autoRecArmed": armed if page_open else [],
        # v6.63: which build the open page runs (an old tab misses page-side fixes until reloaded)
        "recorderPageVersion": page_ver if page_open else None,
        "recorderPageOutdated": bool(page_open and page_version_outdated(page_ver)),
        # v6.64: can the open page see Twitch go-lives? (ok/wait/off/err/nocreds/user-off; None = old page)
        "recorderPageTwitch": page_tw if page_open else None,
        "recording": recording,
        "lastErrors": {u: _short(e) for u, e in last_errors.items()},
        "sendPriority": send_priority_setting(),  # v6.81: null = not set (name order)
        "voiceRemoval": {"running": int(q.get("running") or 0), "waiting": int(q.get("waiting") or 0),
                         "active": voice_removal_active_snapshot()},  # v6.81: which stream is in Demucs
        "voiceParts": voice_parts_snapshot(),  # v6.74: other computers read this (Fast vs All voices)
        "missingParts": missing_parts_snapshot(now),  # v6.79: other computers read pending/started (take turns)
        "drive": {
            "found": bool(roots),
            "target": target,
            "targetError": terr,
            "autoSend": pipe_on,
            "sendOriginals": orig_on,
            "oneCopyPerStream": one_copy_enabled(),  # v6.50
            "partsSkippedAsDuplicate": sum(1 for d in all_dels if d.get("status") == "covered"),
            "partsWaiting": sum(1 for d in all_dels if d.get("status") == "waiting"),
            "partsSending": sum(1 for d in all_dels if d.get("status") == "sending"),
            "partsErrors": sum(1 for d in all_dels if d.get("status") == "error"),
            "originalsWaiting": sum(1 for d in all_origs if d.get("status") in ("waiting", "queued")),
            "originalsErrors": sum(1 for d in all_origs if d.get("status") == "error"),
            "originalsOneCopy": originals_one_copy_enabled(),  # v6.71
            "originalsSkippedAsDuplicate": sum(1 for d in all_origs if d.get("status") == "covered"),
            "originalsHeld": sum(1 for d in all_origs if d.get("status") == "held"),
            "originalsGone": sum(1 for d in all_origs if d.get("status") == "gone"),  # v6.77
            "markGoneOriginals": mark_gone_originals_enabled(),  # v6.77
            "voiceFailed": len(vfails_open),  # v6.78
            "voiceFailures": vfails[:6],  # v6.78
            "fastFallback": fast_fallback_enabled(),  # v6.78
            "recentDeliveries": [{
                "base": d.get("base"), "status": d.get("status"), "parts": len(d.get("parts") or []),
                "sentAt": _iso_local(d.get("sentAt")), "note": _short(d.get("note"), 200),
                "error": _short(d.get("error"), 300) or None} for d in dels] + [
                # v6.78: failed voice removal = a failed part set (Fast peers stop holding for us)
                {"base": v.get("base"), "status": "error", "parts": 0, "sentAt": None, "note": "",
                 "error": _short("Voice removal failed: " + str(v.get("error") or ""), 300), "voiceFailed": True}
                for v in vfails_open if v.get("base") not in {d.get("base") for d in dels}],
            "recentOriginals": [{
                "name": o.get("name"), "status": o.get("status"),
                "sentAt": _iso_local(o.get("sentAt")), "note": _short(o.get("note"), 200),
                "error": _short(o.get("error"), 300) or None} for o in origs],
        },
        # v6.53: recordings cut off by a helper crash / reboot and what happened to them
        "recovered": [f"{_iso_local(x.get('at'))} {x.get('username')}: {x.get('action')} "
                      f"({len(x.get('segments') or [])} segment(s))" for x in LIVE_RECOVER_LOG[-3:]],
        "recoverPending": sorted(ORPHAN_SESSIONS.keys()),
        "keepAwake": {"active": bool(ka.get("active")), "reason": ka.get("reason"),
                      "supported": bool(ka.get("supported")), "error": ka.get("error"),
                      # v6.52: learned go-live windows (ready check can see them)
                      "scheduleEnabled": bool(ka.get("scheduleEnabled")),
                      "goLiveWindows": [f"{w['username']} {w['weekdayName']} {w['from']}–{w['to']}"
                                        for w in ((ka.get("schedule") or {}).get("windows") or [])],
                      # v6.58: scheduled wake from sleep (Windows)
                      "wake": ka.get("wake")},
        # v6.43: unattended helper updates (ready check can see on/off, last check, last error)
        "autoUpdate": {"enabled": au.get("enabled"), "state": au.get("state"),
                       "lastCheckAt": _iso_local(au.get("lastCheckAt")), "lastResult": au.get("lastResult"),
                       "lastError": _short(au.get("lastError"), 300) or None,
                       "remoteVersion": au.get("remoteVersion"),
                       "updateAvailable": bool(au.get("updateAvailable")),  # v6.70
                       "waitingFor": au.get("waitingFor"),
                       "lastAppliedVersion": au.get("lastAppliedVersion"),
                       "lastAppliedAt": _iso_local(au.get("lastAppliedAt"))},
        # v6.55: installed vs newest streamlink (outdated streamlink = Twitch recordings fail)
        "streamlinkUpdate": {k: v for k, v in streamlink_update_snapshot().items()
                             if k in ("enabled", "state", "installed", "kind", "pythonVersion", "latest",
                                      "latestCompatible", "latestRequiresPython", "installedReleasedAt",
                                      "outdated", "hint", "waitingFor", "lastResult", "lastError",
                                      "lastUpgradeFrom", "lastUpgradeTo", "private")},
        "streamlinkLine": streamlink_status_line(streamlink_update_snapshot()),
        "ffmpegLine": ffmpeg_status_line(ffmpeg_setup_snapshot()),  # v6.66
        "driveMaterialize": drive_materialize_snapshot(),  # v6.68
        "driveMaterializeLine": drive_materialize_status_line(drive_materialize_snapshot()),  # v6.68
        "recentRecordings": recent,
        # v6.49: helper watching armed streamers while the recorder page is closed
        "soloWatch": solo_watch_snapshot(),
    }
    # v6.47: local mirror path + Drive write error so the local JSON is useful when Drive is blocked
    local_folder, local_txt, _local_js = status_local_paths()
    with STATUS_FILE_LOCK:
        drive_err = STATUS_FILE.get("error")
    doc["statusLocalPath"] = str(local_txt)
    doc["driveStatusError"] = drive_err
    doc["driveAccess"] = drive_access_snapshot()
    return doc


def _fmt_mb(n):
    try:
        v = float(n)
    except (TypeError, ValueError):
        return "?"
    if v >= 1e9:
        return f"{v / 1e9:.1f} GB"
    return f"{v / 1e6:.0f} MB"


def render_status_text(doc):
    L = []
    L.append(f"Twitch Auto-Recorder status — {doc['computer']}")
    L.append(f"Updated {doc['updatedAt']} (rewritten every {STATUS_FILE_INTERVAL_SECS // 60} min while the helper runs;"
             f" if this is more than {doc['staleAfterSecs'] // 60} min old, this computer is off, asleep, offline,"
             " or the helper isn't running)")
    ver = f"Helper v{doc['helperVersion']}"
    if doc.get("pendingRestart"):
        ver += f" (v{doc.get('diskVersion')} installed, restart pending)"
    ver += f", running since {doc.get('helperStartedAt')}"
    L.append(ver)
    if doc.get("computerAliases"):  # v6.75
        L.append("Same computer, older names (their status files are removed, their Drive sends count as this "
                 "computer's): " + ", ".join(doc["computerAliases"]))
    tools = [("streamlink", doc["streamlink"]), ("ffmpeg", doc["ffmpeg"]),
             ("ffprobe", bool(doc.get("ffprobe"))), ("demucs", doc["demucs"])]
    L.append("Tools: " + ", ".join(f"{n} {'ok' if ok else 'MISSING'}" for n, ok in tools))
    if doc.get("ffprobeHint"):  # v6.81
        L.append(doc["ffprobeHint"])
    sp = doc.get("sendPriority", None)
    if "sendPriority" in doc:  # v6.81
        if sp is None:
            L.append("Send priority: not set — originals go in computer-name order, and every computer "
                     "that has the stream removes voice (same as before)")
        else:
            L.append(f"Send priority: {sp} — a higher number sends this computer's original and music parts "
                     f"first when it is online and has the stream. A lower one steps in if this one is off, "
                     f"asleep, missing the stream, quiet for {int(PRIORITY_QUIET_SECS // 60)} min, or holds "
                     f"past {int(PRIORITY_START_GRACE_SECS // 60)} min without starting "
                     f"({int(PRIORITY_DEMUCS_HOLD_SECS // 3600)} h while it is removing voice)")
    if doc.get("streamlinkLine"):  # v6.55
        L.append(doc["streamlinkLine"])
    if doc.get("ffmpegLine"):  # v6.66
        L.append(doc["ffmpegLine"])
    disk = f"Disk free: {_fmt_mb(doc.get('diskFreeBytes'))}"
    if doc.get("diskBlock"):
        disk += " — ALMOST FULL, new recordings blocked"
    elif doc.get("diskWarn"):
        disk += " — low"
    L.append(disk)
    if doc.get("recorderPageOpen"):
        armed = doc.get("autoRecArmed") or []
        pv = doc.get("recorderPageVersion")  # v6.63
        pv_txt = ""
        if pv and doc.get("recorderPageOutdated"):
            how = ("it reloads itself when idle, or refresh it" if not page_version_outdated(pv, "6.63")
                   else "refresh it once — pages older than v6.63 don't reload themselves")
            pv_txt = f" (page v{pv} is OLDER than helper v{doc['helperVersion']} — {how})"
        elif pv:
            pv_txt = f" (page v{pv})"
        L.append("Recorder page: open" + pv_txt + "; Auto-Rec armed for " + (", ".join(armed) if armed else "nobody"))
        ptw = doc.get("recorderPageTwitch")  # v6.64
        sw = doc.get("soloWatch") or {}
        if ptw in PAGE_TWITCH_COVER:
            if sw.get("active") and sw.get("users"):
                who = ", ".join((sw.get("users") or [])[:8])
                L.append(f"  ⚠ the page can't check Twitch ({page_twitch_label(ptw)}) — helper watching {who} on its own")
            else:
                L.append(f"  ⚠ the page can't check Twitch ({page_twitch_label(ptw)}) — open it and Connect")
        elif ptw == "user-off":
            L.append("  the page was Disconnected from Twitch by hand — Auto-Rec is not checking for go-lives")
    else:
        seen = doc.get("recorderPageLastSeen")
        sw = doc.get("soloWatch") or {}
        sw_users = sw.get("users") or []
        if sw.get("enabled") is not False and sw_users:
            who = ", ".join(sw_users[:8]) + ("…" if len(sw_users) > 8 else "")
            L.append("Recorder page: NOT open" + (f" (last seen {seen})" if seen else "") +
                     f" — helper watching {who} on its own")
        elif sw.get("enabled") is False:
            L.append("Recorder page: NOT open" + (f" (last seen {seen})" if seen else "") +
                     " — solo watch OFF (Auto-Rec will not start without the page)")
        else:
            L.append("Recorder page: NOT open" + (f" (last seen {seen})" if seen else "") +
                     " — no armed streamers persisted for solo watch")
    rec = doc.get("recording") or []
    if rec:
        for r in rec:
            L.append(f"RECORDING {r['username']} since {r['startedAt']} — {r['file']}, {_fmt_mb(r['bytes'])}"
                     + (f", segment {r['segments']}" if r.get("segments", 1) > 1 else "")
                     + (" (waiting for the stream to come back, until " + r["waitingForRestartUntil"][11:16] + ")"
                        if r.get("retrying") and r.get("waitingForRestartUntil")
                        else (" (reconnecting)" if r.get("retrying") else "")))
    else:
        L.append("Recording: nothing right now")
    for u, e in (doc.get("lastErrors") or {}).items():
        L.append(f"Last error for {u}: {e}")
    vr = doc.get("voiceRemoval") or {}
    if vr.get("running") or vr.get("waiting"):
        L.append(f"Voice removal: {vr.get('running', 0)} running, {vr.get('waiting', 0)} waiting")
    d = doc.get("drive") or {}
    if not d.get("found"):
        L.append("Google Drive: Drive for Desktop not found")
    else:
        L.append(f"Google Drive target: {d.get('target') or '?'}" + (f" — {d['targetError']}" if d.get("targetError") else ""))
    # v6.47: one clear line for local mirror + Drive status-write problems (FDA / missing Drive)
    local_p = doc.get("statusLocalPath")
    drive_werr = doc.get("driveStatusError")
    if local_p or drive_werr:
        line = "Status file: "
        if local_p:
            line += f"local mirror {local_p}"
        if drive_werr:
            line += ("; " if local_p else "") + f"Drive write FAILED — {drive_werr}"
        elif local_p:
            line += " (also posted to Drive when reachable)"
        L.append(line)
    if doc.get("driveMaterializeLine"):  # v6.68
        L.append(doc["driveMaterializeLine"])
    L.append(f"Drive sends: {d.get('partsWaiting', 0)} part sets waiting, {d.get('partsErrors', 0)} failed;"
             f" {d.get('originalsWaiting', 0)} originals waiting, {d.get('originalsErrors', 0)} failed"
             + (f", {d.get('originalsGone')} local file gone (not retried)" if d.get("originalsGone") else ""))
    if d.get("voiceFailed"):  # v6.78
        n_vf = int(d.get("voiceFailed") or 0)
        L.append(f"Voice removal FAILED for {n_vf} stream{'s' if n_vf != 1 else ''} — no music-only parts from "
                 "this computer for them (Try again in the recorder page's Drive box)")
    for v in d.get("voiceFailures") or []:
        if v.get("working") and not v.get("resolved"):
            continue
        L.append(voice_failure_line(v))
    L.extend(missing_parts_lines(doc.get("missingParts")))  # v6.79
    if "oneCopyPerStream" in d:  # v6.50
        L.append("One copy per stream: " + (
            "on — this computer skips voice removal / parts when another computer already sent that stream"
            if d.get("oneCopyPerStream") else "OFF — this computer sends its own parts for every stream"))
    vp = doc.get("voiceParts") or {}  # v6.74
    if vp.get("quality") == "fast":
        L.append("Voice removal for parts: Fast (ffmpeg — Demucs not installed here)"
                 + (" — holds its parts while a computer with Demucs sends All voices parts for the same stream"
                    if vp.get("qualityOneCopy") and float(vp.get("fastDeferSecs") or 0) > 0 else ""))
    elif vp.get("quality"):
        L.append("Voice removal for parts: " + {"better": "All voices (Demucs)", "talkonly": "Talk only"}.get(
            vp.get("quality"), str(vp.get("quality"))) + (" — a Fast copy from another computer never blocks it"
                                                        if vp.get("qualityOneCopy") else ""))
    for x in d.get("recentDeliveries") or []:
        if x.get("voiceFailed"):  # v6.78: already listed above
            continue
        line = f"  parts {x['base']}: {x['status']}"
        if x.get("sentAt"):
            line += f" at {x['sentAt']}"
        if x.get("error"):
            line += f" — {x['error']}"
        elif x.get("note") and x.get("status") != "sent":
            line += f" — {x['note']}"
        L.append(line)
    for x in d.get("recentOriginals") or []:
        line = f"  original {x['name']}: {x['status']}"
        if x.get("sentAt"):
            line += f" at {x['sentAt']}"
        if x.get("error"):
            line += f" — {x['error']}"
        elif x.get("note") and x.get("status") != "sent":
            line += f" — {x['note']}"
        L.append(line)
    au = doc.get("autoUpdate") or {}  # v6.43
    if au:
        if not au.get("enabled"):
            # v6.70: when a newer version was found, say so clearly (Install update on the page)
            if au.get("updateAvailable") and au.get("remoteVersion"):
                line = (f"Helper auto-update: OFF — v{au.get('remoteVersion')} available; "
                        "Install update in the recorder page")
            else:
                line = "Helper auto-update: OFF (updates only via Check for updates → Install update)"
        else:
            line = "Helper auto-update: on"
            st = au.get("state")
            if st == "waiting-idle":
                line += f" — v{au.get('remoteVersion')} available, installing when idle ({au.get('waitingFor')})"
            elif st == "restart-pending":
                line += " — update installed, restarting when idle" + (
                    f" ({au.get('waitingFor')})" if au.get("waitingFor") else "")
            elif st in ("installing", "restarting", "checking"):
                line += f" — {st}"
        if au.get("lastCheckAt"):
            line += f"; last checked {au['lastCheckAt']}" + (f" ({au['lastResult']})" if au.get("lastResult") else "")
        else:
            line += "; not checked yet (first check ~2 min after the helper starts)"
        L.append(line)
        if au.get("lastError"):
            L.append(f"Helper auto-update problem: {au['lastError']}")
        if au.get("lastAppliedVersion"):
            L.append(f"Last auto-installed: v{au['lastAppliedVersion']} at {au.get('lastAppliedAt')}")
    ka = doc.get("keepAwake") or {}
    if ka.get("active"):
        L.append(f"Keeping the computer awake: {ka.get('reason')}")
    elif ka.get("error"):
        L.append(f"Keep awake problem: {ka.get('error')}")
    if ka.get("goLiveWindows"):  # v6.52
        L.append("Stays awake before usual go-live: " + "; ".join(ka["goLiveWindows"]))
    elif ka.get("scheduleEnabled") is False:
        L.append("Stay awake before usual go-live times: OFF")
    wk = ka.get("wake") or {}
    if wk.get("supported"):  # v6.58
        if wk.get("next"):
            L.append("Wakes from sleep for: " + "; ".join(wk["next"][:4]))
        if wk.get("error"):
            L.append(f"Wake-from-sleep problem: {wk['error']}")
        if wk.get("wakeTimersHint") and wk.get("next"):
            L.append(wk["wakeTimersHint"])
    if doc.get("recoverPending"):  # v6.53
        L.append("Cut-off recording waiting to be recovered: " + ", ".join(doc["recoverPending"]))
    for x in doc.get("recovered") or []:
        L.append(f"Recovered after restart: {x}")
    rr = doc.get("recentRecordings") or []
    if rr:
        L.append("Recent files in TwitchRecordings:")
        for f in rr:
            L.append(f"  {f['name']} — {_fmt_mb(f['bytes'])}, {f.get('modifiedAt')}")
    return "\n".join(L) + "\n"


def _status_atomic_write(dest, data):
    """Temp named like atomic_copy (.{name}.partial-{hex}) so the v6.39 sweep can clean leftovers."""
    dest = Path(dest)
    part = dest.parent / f".{dest.name}.partial-{uuid.uuid4().hex[:6]}"
    try:
        with open(part, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(part, dest)
    finally:
        try:
            if part.exists():
                part.unlink()
        except OSError:
            pass


def write_status_file(reason="tick"):
    """Build status once → always mirror under REC_DIR/Recorder status/ → try Drive.

    Returns True only when the Drive write succeeded (callers that care about Drive).
    Local fields update even when Drive is blocked (FDA / missing Drive).
    STATUS_FILE.error stays the Drive error so UI / ready check see the block.
    """
    now = time.time()
    with STATUS_FILE_LOCK:
        STATUS_FILE["lastAttemptAt"] = now
    doc = build_status_doc(now)
    doc["reason"] = reason
    local_folder, local_txt, local_js = status_local_paths()
    doc["statusLocalPath"] = str(local_txt)
    with STATUS_FILE_LOCK:
        doc["driveStatusError"] = STATUS_FILE.get("error")
    doc["driveAccess"] = drive_access_snapshot()

    # ── local mirror (no FDA needed) ──
    try:
        local_folder.mkdir(parents=True, exist_ok=True)
        _status_atomic_write(local_txt, render_status_text(doc).encode("utf-8"))
        _status_atomic_write(local_js, (json.dumps(doc, indent=1, ensure_ascii=False) + "\n").encode("utf-8"))
        remove_alias_status_files(local_folder)  # v6.75
        with STATUS_FILE_LOCK:
            STATUS_FILE.update(localLastWrittenAt=now, localTxtPath=str(local_txt), localError=None)
    except Exception as e:
        local_err = f"could not write local status mirror: {e}"
        with STATUS_FILE_LOCK:
            if local_err != STATUS_FILE.get("localError"):
                log(f"status file local ({reason}): {local_err}")
            STATUS_FILE["localError"] = local_err

    # ── Drive write (same folder layout as before) ──
    err = None
    try:
        roots = detect_drive_roots()
        if not roots:
            err = "Google Drive for Desktop not found"
        else:
            target, _kind, terr = resolve_delivery_target(roots, create=True)
            if terr or not target:
                err = terr or "Drive target unavailable"
            else:
                folder = Path(target) / STATUS_SUBDIR
                folder.mkdir(parents=True, exist_ok=True)
                name = computer_name()
                txt = folder / f"{name}.txt"
                js = folder / f"{name}.json"
                doc["driveStatusError"] = None
                doc["driveAccess"] = {"ok": True, "error": None, "kind": "ok"}
                _status_atomic_write(txt, render_status_text(doc).encode("utf-8"))
                _status_atomic_write(js, (json.dumps(doc, indent=1, ensure_ascii=False) + "\n").encode("utf-8"))
                gone = remove_alias_status_files(folder)  # v6.75: same computer, old name
                if gone:
                    log(f"status file: removed this computer's old-name status files from Drive: {', '.join(gone)}")
                with STATUS_FILE_LOCK:
                    STATUS_FILE.update(lastWrittenAt=now, folder=str(folder), txtPath=str(txt),
                                       jsonPath=str(js), error=None, writes=int(STATUS_FILE["writes"]) + 1)
                return True
    except PermissionError:
        err = drive_permission_message()
    except OSError as e:
        err = f"could not write status file: {e}"
    except Exception as e:
        err = f"status file error: {e}"
    with STATUS_FILE_LOCK:
        if err != STATUS_FILE.get("error"):
            log(f"status file ({reason}): {err}")
        STATUS_FILE["error"] = err
    return False



def status_file_loop():
    """Write on start, on meaningful change (min gap), and at least every STATUS_FILE_INTERVAL_SECS."""
    first = True
    while True:
        try:
            if status_file_enabled():
                now = time.time()
                sig = _status_change_sig()
                with STATUS_FILE_LOCK:
                    last_ok = float(STATUS_FILE["lastWrittenAt"] or 0.0)
                    last_try = float(STATUS_FILE["lastAttemptAt"] or 0.0)
                    prev_sig = STATUS_FILE.get("sig")
                    had_err = bool(STATUS_FILE.get("error"))
                changed = sig != prev_sig
                if first:
                    go = True
                elif had_err:
                    # after a failure (e.g. Drive missing / macOS Full Disk Access), retry on the interval
                    go = now - last_try >= STATUS_FILE_INTERVAL_SECS
                else:
                    go = (now - last_ok >= STATUS_FILE_INTERVAL_SECS
                          or (changed and now - last_ok >= STATUS_FILE_MIN_GAP_SECS))
                if go:
                    reason = "helper started" if first else ("change" if changed else "heartbeat")
                    write_status_file(reason)
                    with STATUS_FILE_LOCK:
                        STATUS_FILE["sig"] = sig
                    first = False
        except Exception as e:
            log(f"status file loop error: {e}")
        STATUS_FILE_WAKE.wait(STATUS_FILE_TICK_SECS)
        STATUS_FILE_WAKE.clear()


def status_file_snapshot():
    with STATUS_FILE_LOCK:
        last = STATUS_FILE["lastWrittenAt"] or None
        err = STATUS_FILE.get("error")
        local_last = STATUS_FILE.get("localLastWrittenAt") or None
        return {
            "enabled": status_file_enabled(),
            "intervalSecs": STATUS_FILE_INTERVAL_SECS,
            "lastWrittenAt": last,
            "folder": STATUS_FILE.get("folder"),
            "txtPath": STATUS_FILE.get("txtPath"),
            "error": err,
            "computer": computer_name(),
            # v6.47: local REC_DIR mirror (always when statusToDrive on)
            "localLastWrittenAt": local_last or None,
            "localTxtPath": STATUS_FILE.get("localTxtPath"),
            "localError": STATUS_FILE.get("localError"),
            "driveOk": bool(last) and not err,
        }


def reaper_loop():
    while True:
        time.sleep(1.5)
        with LOCK:
            reap_locked()


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        log(f"{self.address_string()} {fmt % args}")

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Max-Age", "86400")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def send_json(self, obj, status=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_text(self, text, status=200, content_type="text/plain; charset=utf-8"):
        body = text.encode("utf-8") if isinstance(text, str) else text
        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_file_download(self, filepath):
        """Stream a recording from REC_DIR as Content-Disposition: attachment."""
        try:
            size = filepath.stat().st_size
            fh = open(filepath, "rb")
        except OSError:
            self.send_json({"ok": False, "error": "not found"}, status=404)
            return
        ctype = DOWNLOAD_TYPES.get(filepath.suffix.lower(), "application/octet-stream")
        # Keep filename ASCII-safe for Content-Disposition; recordings use [a-z0-9_-]+ stamps.
        fname = filepath.name.replace('"', "")
        self.send_response(200)
        self._cors()
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
        self.end_headers()
        try:
            shutil.copyfileobj(fh, self.wfile, length=256 * 1024)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            fh.close()

    def read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html", "/twitch-auto-recorder.html"):
            html_path = HERE / HTML_NAME
            if not html_path.is_file():
                msg = (
                    f"404: {HTML_NAME} not found next to twitch-recorder-server.py "
                    f"(looked in {HERE}). Copy the HTML file next to the helper and retry."
                )
                self.send_text(msg, status=404)
                return
            try:
                data = html_path.read_bytes()
            except OSError as e:
                self.send_text(f"Could not read {HTML_NAME}: {e}", status=500)
                return
            # v6.63: never let the browser reuse an old copy after an auto-update
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if path == "/api/health":
            # v6.40: ?armed=a,b — page heartbeat of Auto-Rec streamers (keep-awake while armed)
            # v6.49: ?soloWatch=0|1 — Settings toggle; persisted so it works with the page closed
            try:
                q = urllib.parse.parse_qs(parsed.query or "", keep_blank_values=True)
                if "armed" in q:
                    note_armed_heartbeat(q.get("armed", [""])[0])
                    note_page_seen(q.get("armed", [""])[0], (q.get("page") or [""])[0],
                                   (q.get("tw") or [""])[0])  # v6.41 status file; v6.63 page version; v6.64 Twitch state
                if "soloWatch" in q:
                    raw_sw = (q.get("soloWatch") or ["1"])[0]
                    on = str(raw_sw).strip().lower() not in ("0", "false", "off", "no")
                    solo_watch_set_enabled(on, save=True)
            except Exception as e:
                log(f"armed heartbeat parse failed: {e}")
            self.send_json(health_payload())
            return
        if path == "/api/update/check":
            res = check_update()
            note_update_check(res, "page")  # v6.43
            res["autoUpdate"] = auto_update_snapshot()
            self.send_json(res)
            return
        if path == "/api/update/auto":  # v6.43
            self.send_json({"ok": True, "autoUpdate": auto_update_snapshot()})
            return
        if path == "/api/streamlink/update":  # v6.55
            self.send_json({"ok": True, "streamlinkUpdate": streamlink_update_snapshot()})
            return
        if path == "/api/status":
            self.send_json(status_payload())
            return
        if path == "/api/files":
            self.send_json(files_payload())
            return
        if path == "/api/pipeline/status":
            if not origin_allowed(self.headers.get("Origin")):
                self.send_json({"ok": False, "error": "origin not allowed"}, status=403)
                return
            self.send_json(pipeline_status_payload())
            return
        if path.startswith("/api/drive/"):
            # v6.35: Drive endpoints expose private file names — local pages only.
            if not origin_allowed(self.headers.get("Origin")):
                self.send_json({"ok": False, "error": "origin not allowed"}, status=403)
                return
            qs = urllib.parse.parse_qs(parsed.query)
            if path == "/api/drive/status":
                self.send_json(drive_status_payload())
                return
            if path == "/api/drive/list":
                payload, status = drive_list_payload(
                    (qs.get("path") or [""])[0], (qs.get("outMode") or ["subfolder"])[0]
                )
                self.send_json(payload, status=status)
                return
            if path == "/api/drive/history":
                self.send_json(drive_history_payload())
                return
        if path.startswith("/api/music-only/"):
            job_id = path[len("/api/music-only/") :]
            job_id = urllib.parse.unquote(job_id)
            payload, status = music_only_status(job_id)
            self.send_json(payload, status=status)
            return
        if path.startswith("/api/seamless/"):
            job_id = path[len("/api/seamless/") :]
            job_id = urllib.parse.unquote(job_id)
            payload, status = seamless_status(job_id)
            self.send_json(payload, status=status)
            return
        if path.startswith("/api/download/"):
            raw = path[len("/api/download/") :]
            name = urllib.parse.unquote(raw)
            target = resolve_download_path(name)
            if not target:
                self.send_json({"ok": False, "error": "not found"}, status=404)
                return
            # Fixed Content-Length would truncate a still-growing file — refuse clearly.
            abspath = os.path.abspath(str(target))
            with LOCK:
                reap_locked()
                busy = any(
                    (rec.get("file") or "")
                    and os.path.abspath(rec.get("file") or "") == abspath
                    for rec in ACTIVE.values()
                )
            if busy:
                self.send_json(
                    {
                        "ok": False,
                        "error": "still recording — stop first or wait for this segment to finish",
                    },
                    status=409,
                )
                return
            self.send_file_download(target)
            return
        self.send_json({"ok": False, "error": f"not found: {path}"}, status=404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/api/update":
            result = apply_update(source="page")
            self.send_json(result, status=200 if result.get("ok") else 400)
            return
        if path == "/api/update/auto":  # v6.43: {enabled?, checkNow?}
            if not origin_allowed(self.headers.get("Origin")):
                self.send_json({"ok": False, "error": "origin not allowed"}, status=403)
                return
            payload, status = api_update_auto(self.read_json())
            self.send_json(payload, status=status)
            return
        if path == "/api/streamlink/update":  # v6.55: {enabled?, checkNow?}
            if not origin_allowed(self.headers.get("Origin")):
                self.send_json({"ok": False, "error": "origin not allowed"}, status=403)
                return
            payload, status = api_streamlink_update(self.read_json())
            self.send_json(payload, status=status)
            return
        if path == "/api/keep-awake/wake":  # v6.58: the --wake task after a scheduled wake
            if not origin_allowed(self.headers.get("Origin")):
                self.send_json({"ok": False, "error": "origin not allowed"}, status=403)
                return
            self.read_json()
            self.send_json(note_woken("task"))
            return
        if path in ("/api/drive/access/check", "/api/drive/access/open-settings"):  # v6.56
            if not origin_allowed(self.headers.get("Origin")):
                self.send_json({"ok": False, "error": "origin not allowed"}, status=403)
                return
            self.read_json()
            if path.endswith("/check"):
                self.send_json(drive_access_recheck("page"))
            else:
                self.send_json(open_fda_settings())
            return
        if path == "/api/restart":
            body = self.read_json()
            force = bool((body or {}).get("force")) if isinstance(body, dict) else False
            result, status = restart_helper(force=force)
            self.send_json(result, status=status)
            return
        if path == "/api/record":
            body = self.read_json()
            username = safe_username(body.get("username"))
            if not username:
                self.send_json({"ok": False, "error": "invalid username"}, status=400)
                return
            quality = body.get("quality") or "audio_only"
            if "afterStream" in body:  # v6.36: per-streamer "remove voice → Drive" pref
                set_pipeline_user_pref(username, bool(body.get("afterStream")))
            if "sendOriginal" in body:  # v6.38: per-streamer "send original to Drive" pref
                set_original_user_pref(username, bool(body.get("sendOriginal")))
            # v6.49: remember start options so solo-watch can reuse them with the page closed
            try:
                solo_watch_remember_options(
                    username,
                    quality=quality if quality in ("audio_only", "best") else "audio_only",
                    after_stream=body.get("afterStream") if "afterStream" in body else None,
                    send_original=body.get("sendOriginal") if "sendOriginal" in body else None,
                )
            except Exception as e:
                log(f"solo watch remember options failed: {e}")
            result = start_record(username, quality, started_by="page")
            self.send_json(result, status=200 if result.get("ok") else 400)
            return
        if path == "/api/stop":
            body = self.read_json()
            username = safe_username(body.get("username"))
            if not username:
                self.send_json({"ok": False, "error": "invalid username"}, status=400)
                return
            with LOCK:
                reap_locked()
                result = stop_one_locked(username)
            self.send_json(result, status=200 if result.get("ok") else 400)
            return
        if path == "/api/grace/release":  # v6.48: {username, reason?}
            body = self.read_json()
            body = body if isinstance(body, dict) else {}
            payload, status = release_restart_grace(body.get("username"), body.get("reason"))
            self.send_json(payload, status=status)
            return
        if path == "/api/stop-all":
            with LOCK:
                results = stop_all_locked()
            self.send_json({"ok": True, "stopped": results})
            return
        if path == "/api/errors/clear":
            body = self.read_json()
            raw_user = (body or {}).get("username") if isinstance(body, dict) else None
            if raw_user:
                username = safe_username(raw_user)
                if not username:
                    self.send_json({"ok": False, "error": "invalid username"}, status=400)
                    return
                with LOCK:
                    result = clear_errors(username)
            else:
                with LOCK:
                    result = clear_errors(None)
            self.send_json(result)
            return
        if path == "/api/delete":
            body = self.read_json()
            payload, status = api_delete_recordings(body if isinstance(body, dict) else {})
            self.send_json(payload, status=status)
            return
        if path in ("/api/pipeline/prefs", "/api/pipeline/split", "/api/pipeline/deliver", "/api/pipeline/original",
                    "/api/pipeline/voice"):
            if not origin_allowed(self.headers.get("Origin")):
                self.send_json({"ok": False, "error": "origin not allowed"}, status=403)
                return
            body = self.read_json()
            if path == "/api/pipeline/prefs":
                payload, status = api_pipeline_prefs(body)
            elif path == "/api/pipeline/split":
                payload, status = api_pipeline_split(body)
            elif path == "/api/pipeline/original":
                payload, status = api_pipeline_original(body)
            elif path == "/api/pipeline/voice":  # v6.78
                payload, status = api_pipeline_voice(body)
            else:
                payload, status = api_pipeline_deliver(body)
            self.send_json(payload, status=status)
            return
        if path in ("/api/drive/music", "/api/drive/fetch", "/api/reveal"):
            if not origin_allowed(self.headers.get("Origin")):
                self.send_json({"ok": False, "error": "origin not allowed"}, status=403)
                return
            body = self.read_json()
            if path == "/api/drive/music":
                payload, status = start_drive_music(body)
            elif path == "/api/drive/fetch":
                payload, status = start_drive_fetch(body)
            else:
                payload, status = api_reveal(body)
            self.send_json(payload, status=status)
            return
        if path == "/api/music-only/cancel":
            body = self.read_json()
            payload, status = cancel_music_only(body if isinstance(body, dict) else {})
            self.send_json(payload, status=status)
            return
        if path == "/api/music-only":
            body = self.read_json()
            name = (body or {}).get("name") if isinstance(body, dict) else None
            redo = bool((body or {}).get("redo")) if isinstance(body, dict) else False
            quality = (body or {}).get("quality") if isinstance(body, dict) else None  # v6.45
            payload, status = start_music_only(name, redo=redo, quality=quality)
            self.send_json(payload, status=status)
            return
        if path == "/api/seamless":
            body = self.read_json()
            payload, status = start_seamless(body)
            self.send_json(payload, status=status)
            return
        if path == "/api/music-only-upload":
            up_quality = (urllib.parse.parse_qs(parsed.query or "").get("quality") or [None])[0]  # v6.45
            with AUTO_UPDATE_LOCK:
                UPLOADS_INFLIGHT[0] += 1  # v6.43: don't auto-restart mid-upload
            try:
                parsed, err = parse_multipart_file(self)
            finally:
                with AUTO_UPDATE_LOCK:
                    UPLOADS_INFLIGHT[0] -= 1
            if err:
                self.send_json({"ok": False, "error": err}, status=400)
                return
            try:
                dest = save_music_upload(parsed["filename"], parsed["data"])
            except ValueError as e:
                self.send_json({"ok": False, "error": str(e)}, status=400)
                return
            except OSError as e:
                self.send_json({"ok": False, "error": f"save failed: {e}"}, status=500)
                return
            if not resolve_voice_quality(up_quality)[0]:
                self.send_json(
                    {
                        "ok": False,
                        "error": resolve_voice_quality(up_quality)[1],
                        "demucs": demucs_available(),
                        "savedName": dest.name,
                        "savedAs": dest.name,
                        "path": str(dest),
                    },
                    status=400,
                )
                return
            # v6.30: refuse Demucs start on diskBlock (file already saved above)
            disk_err = disk_block_error()
            if disk_err:
                free, _total = disk_usage_for_rec_dir()
                mb = (free or 0) / (1024 * 1024)
                self.send_json(
                    {
                        "ok": False,
                        "error": (
                            f"disk almost full ({mb:.0f} MB free) — "
                            f"free space before Music only / Demucs"
                        ),
                        "diskBlock": True,
                        "savedName": dest.name,
                        "savedAs": dest.name,
                        "path": str(dest),
                    },
                    status=507,
                )
                return
            payload, status = start_music_only(dest.name, redo=False, quality=up_quality)
            if payload.get("ok"):
                payload = dict(payload)
                payload["savedName"] = dest.name
                payload["savedAs"] = dest.name
                payload["path"] = str(dest)
                payload["name"] = dest.name
                payload["uploaded"] = True
            else:
                # Still expose where the upload landed even if demucs start failed
                payload = dict(payload) if isinstance(payload, dict) else {"ok": False}
                payload["savedName"] = dest.name
                payload["savedAs"] = dest.name
                payload["path"] = str(dest)
            self.send_json(payload, status=status)
            return
        self.send_json({"ok": False, "error": f"not found: {path}"}, status=404)


# ─── v6.56: macOS Full Disk Access for Google Drive (loud failure + auto backlog retry) ──────────
# Why there is no silent workaround: Google Drive for Desktop on current macOS keeps BOTH stream and
# mirror mode under ~/Library/CloudStorage (a File Provider folder). macOS only lets a background
# process such as the LaunchAgent helper's python write there with Full Disk Access; copying via
# Finder / AppleScript needs a different privacy approval (Automation) that a background helper
# can't ask for either. So the helper makes the block loud, shows the exact path to add, re-checks
# on its own once a minute and sends the backlog as soon as the block is lifted.
FDA_SETTINGS_URL = "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"
DRIVE_ACCESS_PROBE_SECS = max(15, int(os.environ.get("TWITCH_RECORDER_DRIVE_PROBE_SECS") or 60))
DRIVE_ACCESS_LOCK = threading.Lock()
DRIVE_ACCESS = {"lastProbeAt": 0.0, "lastProbeOk": None, "lastProbeError": None, "lastProbeKind": None,
                "blockedSince": 0.0, "restoredAt": 0.0, "lastKick": None}


def _mac_path_real(p):
    """v6.65: resolve a macOS (POSIX) path without letting Windows' os.path rewrite it.

    On Windows os.path.realpath('/Library/...') becomes 'C:\\Library\\...' — that broke the
    v6.56 self-test on Windows PCs and blocked auto-updates. POSIX-looking paths (leading '/') use
    posixpath; they are only resolved against the real filesystem on macOS/Linux."""
    p = str(p)
    if p.startswith("/"):
        if os.name == "nt" or os.path is not posixpath:
            return posixpath.normpath(p)
        try:
            return posixpath.realpath(p)
        except OSError:
            return posixpath.normpath(p)
    try:
        return os.path.realpath(p)
    except OSError:
        return p


def _mac_join(base, *parts):
    """v6.65: join onto a POSIX base with '/', never '\\'."""
    base = str(base)
    return posixpath.join(base, *parts) if base.startswith("/") else os.path.join(base, *parts)


def fda_paths(executable=None, base_prefix=None, exists=None):
    """Paths to add under Full Disk Access (pure-ish, unit-testable).

    First the real python binary (e.g. …/Python3.framework/Versions/3.9/bin/python3.9); for a
    framework Python also its Python.app, because that stub re-launches Python.app and macOS may
    check either one."""
    exists = exists or os.path.exists
    exe = _mac_path_real(executable or sys.executable or "python3")  # v6.65
    out = [exe]
    if executable is None:  # v6.60: the binary launchd really runs (plist ProgramArguments[0]) first
        try:
            lp = launcher_snapshot()
            if lp.get("shim") and lp.get("realInterpreter"):
                out = [lp["realInterpreter"]] + [x for x in out if x != lp["realInterpreter"]]
            elif lp.get("plistProgram"):
                rp = _mac_path_real(lp["plistProgram"])  # v6.65
                out = [rp] + [x for x in out if x != rp]
        except Exception:
            pass
    pre = base_prefix if base_prefix is not None else getattr(sys, "base_prefix", "") or ""
    if pre:
        app = _mac_join(pre, "Resources", "Python.app")  # v6.65
        if exists(app) and app not in out:
            out.append(app)
    return out


# ─── v6.60: macOS LaunchAgent must run the REAL python, never the /usr/bin/python3 shim ──────────
# /usr/bin/python3 is Apple's xcode-select shim; it execs CommandLineTools' python3.9, but macOS TCC
# attributes the launchd job to the shim, so Full Disk Access granted to python3.9 / Python.app does
# not apply and Google Drive writes fail with EPERM. The helper repairs its own plist on startup.
LAUNCH_AGENT_LABEL = "com.ewanders.twitch-recorder"
LAUNCHER_FIX_ENV_OFF = (os.environ.get("TWITCH_RECORDER_FIX_LAUNCHER") or "").strip().lower() in (
    "0", "false", "no", "off")
LAUNCHER_STATE = {"plistPath": None, "plistProgram": None, "realInterpreter": None,
                  "shim": False, "repaired": False, "kickScheduled": False, "error": None}
LAUNCHER_LOCK = threading.Lock()


def is_python_shim(path):
    """True for /usr/bin/python3 (xcode-select tool shim) or anything else under /usr/bin."""
    if not path:
        return False
    p = str(path)
    if p.startswith("/"):  # v6.65: plist values are POSIX paths — never os.path (ntpath on Windows)
        p = posixpath.normpath(p)
    if p.startswith("/usr/bin/"):
        return True
    rp = _mac_path_real(p)
    base = posixpath.basename(rp) if rp.startswith("/") else os.path.basename(rp)
    return rp.startswith("/usr/bin/") or "xcode_select" in base


def real_interpreter(executable=None, base_executable=None, exists=None):
    """The real python binary to put in a LaunchAgent (never a shim); None if unknown."""
    exists = exists or os.path.exists
    cands = []
    for c in (base_executable if base_executable is not None else getattr(sys, "_base_executable", None),
              executable if executable is not None else sys.executable):
        if c:
            cands.append(_mac_path_real(c))  # v6.65
    if base_executable is None and executable is None:
        pre = getattr(sys, "base_prefix", "") or ""
        if pre:
            v = f"{sys.version_info[0]}.{sys.version_info[1]}"
            cands.append(_mac_join(pre, "bin", f"python{v}"))  # v6.65
    for c in cands:
        if c and not is_python_shim(c) and exists(c):
            return c
    return None


def find_launch_agent_plist(home=None):
    d = Path(home or Path.home()) / "Library" / "LaunchAgents"
    p = d / f"{LAUNCH_AGENT_LABEL}.plist"
    if p.exists():
        return p
    try:
        import plistlib
        for f in sorted(d.glob("*.plist")):
            try:
                with open(f, "rb") as fh:
                    doc = plistlib.load(fh)
                if any("twitch-recorder-server" in str(a) for a in (doc.get("ProgramArguments") or [])):
                    return f
            except Exception:
                continue
    except OSError:
        pass
    return None


def repair_launch_agent_plist(plist_path, real=None, log_fn=None):
    """Rewrite ProgramArguments[0] if it is a shim. Returns dict(plistProgram, realInterpreter, shim, repaired, label)."""
    import plistlib
    plist_path = Path(plist_path)
    with open(plist_path, "rb") as fh:
        doc = plistlib.load(fh)
    args = list(doc.get("ProgramArguments") or [])
    prog = args[0] if args else None
    real = real or real_interpreter()
    out = {"plistProgram": prog, "realInterpreter": real, "shim": is_python_shim(prog),
           "repaired": False, "label": doc.get("Label") or LAUNCH_AGENT_LABEL}
    if out["shim"] and real and not is_python_shim(real):
        bak = plist_path.with_name(plist_path.name + ".bak")
        if not bak.exists():
            shutil.copy2(plist_path, bak)
        args[0] = real
        doc["ProgramArguments"] = args
        tmp = plist_path.with_name(f".{plist_path.name}.tmp-{uuid.uuid4().hex[:6]}")
        with open(tmp, "wb") as fh:
            plistlib.dump(doc, fh)
        os.replace(tmp, plist_path)
        out.update(repaired=True, plistProgram=real, shim=False, previous=prog)
        if log_fn:
            log_fn(f"launcher: LaunchAgent ran {prog} (xcode-select shim — macOS Full Disk Access "
                   f"can't apply); now runs {real} (backup {bak.name}); takes effect on next launch")
    return out


def launcher_snapshot():
    with LAUNCHER_LOCK:
        d = dict(LAUNCHER_STATE)
    return {k: d.get(k) for k in ("plistProgram", "realInterpreter", "shim", "repaired")}


def launcher_startup_repair():
    """macOS: fix the LaunchAgent once at startup; relaunch via launchctl if Drive is FDA-blocked and idle."""
    if sys.platform != "darwin":
        return
    try:
        pl = find_launch_agent_plist()
        if not pl:
            with LAUNCHER_LOCK:
                LAUNCHER_STATE.update(realInterpreter=real_interpreter())
            return
        if LAUNCHER_FIX_ENV_OFF:
            import plistlib
            with open(pl, "rb") as fh:
                prog = (plistlib.load(fh).get("ProgramArguments") or [None])[0]
            with LAUNCHER_LOCK:
                LAUNCHER_STATE.update(plistPath=str(pl), plistProgram=prog,
                                      realInterpreter=real_interpreter(), shim=is_python_shim(prog))
            return
        r = repair_launch_agent_plist(pl, log_fn=log)
        with LAUNCHER_LOCK:
            LAUNCHER_STATE.update(plistPath=str(pl), **{k: r[k] for k in
                                  ("plistProgram", "realInterpreter", "shim", "repaired")})
        if r["repaired"]:
            threading.Thread(target=_launcher_kick_loop, args=(r["label"],), daemon=True,
                             name="launcher-kick").start()
    except Exception as e:
        with LAUNCHER_LOCK:
            LAUNCHER_STATE["error"] = str(e)
        log(f"launcher repair failed: {e}")


def _launcher_kick_loop(label):
    """After a repair: once Drive is FDA-blocked and the helper is idle, respawn via launchd (fresh TCC)."""
    time.sleep(90)  # let the first Drive probe run
    for _ in range(24 * 60):
        try:
            if _drive_access_snapshot_base().get("kind") != "fda":
                return  # Drive fine → next natural relaunch picks the fix up
            if not update_busy_reason():
                with LAUNCHER_LOCK:
                    LAUNCHER_STATE["kickScheduled"] = True
                log(f"launcher: Drive blocked by Full Disk Access and helper idle — relaunching via launchd")
                subprocess.Popen(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{label}"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return
        except Exception as e:
            log(f"launcher kick: {e}")
        time.sleep(60)


def _self_test_v663():
    """v6.63: page version from the heartbeat is cleaned, compared, and shown in the status doc/text."""
    assert _clean_page_version("6.63") == "6.63"
    assert _clean_page_version(" 6.9 ") == "6.9"
    for bad in ("", None, "abc", "6.63<script>", "1" * 20, "6..1"):
        assert _clean_page_version(bad) is None, bad
    assert page_version_outdated("6.58", "6.63") is True
    assert page_version_outdated("6.63", "6.63") is False
    assert page_version_outdated("6.64", "6.63") is False
    assert page_version_outdated("6.9", "6.10") is True  # numeric, not string, compare
    assert page_version_outdated(None, "6.63") is False
    with STATUS_FILE_LOCK:
        prev = dict(PAGE_SEEN)
    prev_users = None
    with SOLO_WATCH_LOCK:
        prev_users = dict(SOLO_WATCH.get("users") or {})
    global solo_watch_save_locked
    real_save = solo_watch_save_locked
    solo_watch_save_locked = lambda: None  # don't touch the real solo-watch file
    try:
        note_page_seen("whistleface", "6.58")
        with STATUS_FILE_LOCK:
            assert PAGE_SEEN.get("version") == "6.58"
        note_page_seen("whistleface", "junk!")  # garbage keeps the last good value
        with STATUS_FILE_LOCK:
            assert PAGE_SEEN.get("version") == "6.58"
        doc = {"computer": "T", "updatedAt": "x", "staleAfterSecs": 900, "helperVersion": "6.63",
               "helperStartedAt": "x", "streamlink": True, "ffmpeg": True, "demucs": True,
               "recorderPageOpen": True, "autoRecArmed": ["whistleface"],
               "recorderPageVersion": "6.58", "recorderPageOutdated": True}
        txt = "\n".join(render_status_text(doc).splitlines()[:8])
        assert "page v6.58 is OLDER than helper v6.63" in txt, txt
        doc["recorderPageVersion"], doc["recorderPageOutdated"] = "6.63", False
        txt = "\n".join(render_status_text(doc).splitlines()[:8])
        assert "(page v6.63)" in txt and "OLDER" not in txt, txt
    finally:
        solo_watch_save_locked = real_save
        with STATUS_FILE_LOCK:
            PAGE_SEEN.clear()
            PAGE_SEEN.update(prev)
        with SOLO_WATCH_LOCK:
            SOLO_WATCH["users"] = prev_users


def _self_test_v664():
    """v6.64: an open page that can't see Twitch no longer switches the helper's own watching off."""
    global solo_watch_save_locked, SOLO_COVER_PAGE
    for raw, want in (("ok", "ok"), ("ERR", "err"), (" off ", "off"), ("nocreds", "nocreds"),
                      ("user-off", "user-off"), ("wait", "wait"), ("", None), (None, None), ("<x>", None)):
        assert _clean_page_twitch(raw) == want, (raw, _clean_page_twitch(raw))
    with STATUS_FILE_LOCK:
        prev = dict(PAGE_SEEN)
    with SOLO_WATCH_LOCK:
        prev_sw = {k: SOLO_WATCH.get(k) for k in ("users", "enabled", "reason", "active")}
    real_save = solo_watch_save_locked
    prev_cover = SOLO_COVER_PAGE
    solo_watch_save_locked = lambda: None
    try:
        SOLO_COVER_PAGE = True
        with SOLO_WATCH_LOCK:
            SOLO_WATCH["enabled"] = True
        t = time.time()
        old = t - 999
        note_page_seen("whistleface", "6.64", "ok")
        assert solo_watch_should_run(now=t, helper_started_at=old) == (False, "page-open")
        note_page_seen("whistleface", "6.64", "wait")  # still connecting — page covers
        assert solo_watch_should_run(now=t, helper_started_at=old) == (False, "page-open")
        note_page_seen("whistleface", "6.63", "")  # older page: unknown → old behaviour
        assert solo_watch_should_run(now=t, helper_started_at=old) == (False, "page-open")
        for st in ("off", "err", "nocreds"):
            note_page_seen("whistleface", "6.64", st)
            assert solo_watch_should_run(now=t, helper_started_at=old) == (True, "page-cant-see-twitch"), st
        note_page_seen("whistleface", "6.64", "user-off")  # Disconnect pressed on purpose
        assert solo_watch_should_run(now=t, helper_started_at=old) == (False, "page-open")
        SOLO_COVER_PAGE = False
        note_page_seen("whistleface", "6.64", "off")
        assert solo_watch_should_run(now=t, helper_started_at=old) == (False, "page-open")
        SOLO_COVER_PAGE = True
        # a fresh, unconfigured page (no creds, no streamers) must not wipe the persisted armed list
        note_page_seen("", "6.64", "nocreds")
        with SOLO_WATCH_LOCK:
            assert "whistleface" in (SOLO_WATCH.get("users") or {}), SOLO_WATCH.get("users")
        assert solo_watch_should_run(now=t, helper_started_at=old) == (True, "page-cant-see-twitch")
        # …but a configured page that turned Auto-Rec off for everyone still clears it
        note_page_seen("", "6.64", "ok")
        with SOLO_WATCH_LOCK:
            assert not (SOLO_WATCH.get("users") or {}), SOLO_WATCH.get("users")
        doc = {"computer": "T", "updatedAt": "x", "staleAfterSecs": 900, "helperVersion": "6.64",
               "helperStartedAt": "x", "streamlink": True, "ffmpeg": True, "demucs": True,
               "recorderPageOpen": True, "autoRecArmed": ["whistleface"], "recorderPageVersion": "6.64",
               "recorderPageTwitch": "off",
               "soloWatch": {"active": True, "users": ["whistleface"], "enabled": True}}
        txt = render_status_text(doc)
        assert "can't check Twitch (not connected to Twitch) — helper watching whistleface" in txt, txt
        doc["recorderPageTwitch"] = "ok"
        assert "can't check Twitch" not in render_status_text(doc)
        assert "coverPage" in solo_watch_snapshot()
    finally:
        solo_watch_save_locked = real_save
        SOLO_COVER_PAGE = prev_cover
        with STATUS_FILE_LOCK:
            PAGE_SEEN.clear()
            PAGE_SEEN.update(prev)
        with SOLO_WATCH_LOCK:
            for k, v in prev_sw.items():
                SOLO_WATCH[k] = v


def _self_test_v661():
    """v6.61: a failed demucs chunk is retried; a failed after-stream job waits and tries again,
    keeps its retry count in pendingJobs, gives up after the limit, and stops at once on errors a
    retry can't fix. Temp recordings dir; no real demucs / ffmpeg runs."""
    global REC_DIR, PIPELINE_FILE, PIPELINE_RETRY_DELAYS, _pipeline_attempt, _job_run_proc
    global which_ffmpeg, demucs_cmd_base, _demucs_devices, DEMUCS_CHUNK_RETRY_PAUSE_SECS
    import tempfile as _tmp661
    assert _parse_retry_delays("") == (600.0, 3600.0)
    assert _parse_retry_delays("5, 30") == (5.0, 30.0)
    assert _parse_retry_delays("x") == (600.0, 3600.0)
    assert _pipeline_error_is_permanent("no finished segments on disk")
    assert _pipeline_error_is_permanent("Voice removal could not save its audio file (torchaudio has no audio backend …)")
    assert not _pipeline_error_is_permanent("demucs (chunk 3/24) failed: Killed: 9")
    prev = (REC_DIR, PIPELINE_FILE, PIPELINE_RETRY_DELAYS, _pipeline_attempt, _job_run_proc,
            which_ffmpeg, demucs_cmd_base, _demucs_devices, DEMUCS_CHUNK_RETRY_PAUSE_SECS)
    with PIPELINE_LOCK:
        prev_pj = dict(PIPELINE.get("pendingJobs") or {})
        prev_stats = dict(PIPELINE_RETRY_STATS)
    try:
        with _tmp661.TemporaryDirectory(prefix="tar-661-") as td:
            REC_DIR = Path(td)
            PIPELINE_FILE = REC_DIR / ".drive-pipeline.json"
            PIPELINE_RETRY_DELAYS = (0.0, 0.0)
            DEMUCS_CHUNK_RETRY_PAUSE_SECS = 0.0
            # (1) chunk retry: first demucs run dies, the retry on cpu works
            calls = {"demucs": 0}

            def fake_proc(job_id, cmd, line_cb=None, env=None, timeout=None):
                if "segment" in cmd:
                    out = Path(cmd[-1].replace("%04d", "0000"))
                    out.write_bytes(b"f")
                    return 0, ""
                if "--two-stems=vocals" in cmd:
                    calls["demucs"] += 1
                    if calls["demucs"] == 1:
                        return -9, "Killed: 9"
                    o = Path(cmd[cmd.index("-o") + 1]) / "htdemucs"
                    o.mkdir(parents=True, exist_ok=True)
                    (o / "no_vocals.wav").write_bytes(b"w")
                    return 0, ""
                Path(cmd[-1]).write_bytes(b"c")
                return 0, ""
            _job_run_proc = fake_proc
            which_ffmpeg = lambda: "ffmpeg"
            demucs_cmd_base = lambda: ["demucs"]
            _demucs_devices = lambda: ["cpu"]
            jid = uuid.uuid4().hex[:12]
            with MUSIC_JOBS_LOCK:
                MUSIC_JOBS[jid] = {"jobId": jid, "status": "running"}
            work = REC_DIR / "work"
            work.mkdir()
            src = REC_DIR / "x.ogg"
            src.write_bytes(b"x")
            outs = chunked_demucs_no_vocals(jid, src, work, 60, lambda *a, **k: None)
            assert len(outs) == 1 and calls["demucs"] == 2, (outs, calls)
            # (2) job retry: fail, then succeed
            seq = {"n": 0}
            first = "selftest661-Fri-2026-10-30T19-00-00.ogg"

            def attempt(job_id, plan):
                seq["n"] += 1
                if plan[seq["n"] - 1]:
                    raise RuntimeError(plan[seq["n"] - 1])
                _set_music_job(job_id, status="done", phase="done", progress="Sent to Drive (1 part)")

            def run(plan):
                seq["n"] = 0
                j = uuid.uuid4().hex[:12]
                with MUSIC_JOBS_LOCK:
                    MUSIC_JOBS[j] = {"jobId": j, "status": "queued", "segments": [first], "name": first}
                with PIPELINE_LOCK:
                    PIPELINE.setdefault("pendingJobs", {})[first] = {"segments": [first], "attempts": 1,
                                                                    "queuedAt": time.time()}
                globals()["_pipeline_attempt"] = lambda job_id: attempt(job_id, plan)
                pipeline_worker(j)
                with MUSIC_JOBS_LOCK:
                    job = dict(MUSIC_JOBS.pop(j))
                with PIPELINE_LOCK:
                    left = first in (PIPELINE.get("pendingJobs") or {})
                return job, left
            job, left = run(["demucs (chunk 2/24) failed: Killed: 9", None])
            assert job["status"] == "done" and seq["n"] == 2 and job["autoRetries"] == 1 and not left, job
            job, left = run(["boom", "boom", "boom", None])
            assert job["status"] == "error" and seq["n"] == 3 and "failed 3 times" in job["error"] and not left, job
            job, left = run(["ffmpeg not found", None])
            assert job["status"] == "error" and seq["n"] == 1, job
            # pendingJobs keeps the retry count across a re-put (helper restart → resume)
            with PIPELINE_LOCK:
                PIPELINE.setdefault("pendingJobs", {})[first] = {"segments": [first], "attempts": 1,
                                                                "errorRetries": 1, "musicMade": "m.ogg"}
            _pending_job_put(first, "selftest661", [first], False, "resumed after helper restart")
            with PIPELINE_LOCK:
                ent = dict(PIPELINE["pendingJobs"][first])
            assert ent["errorRetries"] == 1 and ent["musicMade"] == "m.ogg" and ent["attempts"] == 2, ent
            snap = _pipeline_retry_snapshot()
            assert snap["maxRetries"] == PIPELINE_RETRIES and snap["scheduled"] >= 3 and snap["gaveUp"] >= 1, snap
            with MUSIC_JOBS_LOCK:
                MUSIC_JOBS.pop(jid, None)
    finally:
        (REC_DIR, PIPELINE_FILE, PIPELINE_RETRY_DELAYS, _pipeline_attempt, _job_run_proc,
         which_ffmpeg, demucs_cmd_base, _demucs_devices, DEMUCS_CHUNK_RETRY_PAUSE_SECS) = prev
        with PIPELINE_LOCK:
            PIPELINE["pendingJobs"] = prev_pj
            PIPELINE_RETRY_STATS.clear(); PIPELINE_RETRY_STATS.update(prev_stats)


def _self_test_v660():
    """v6.60: shim detection + plist rewrite on a temp plist."""
    import plistlib
    import tempfile
    assert is_python_shim("/usr/bin/python3")
    assert not is_python_shim("/Library/Developer/CommandLineTools/Library/Frameworks/Python3.framework/Versions/3.9/bin/python3.9")
    assert not is_python_shim(None)
    real = "/opt/fake/Versions/3.9/bin/python3.9"
    assert real_interpreter(executable="/usr/bin/python3", base_executable=real,
                            exists=lambda p: True) == real
    assert real_interpreter(executable="/usr/bin/python3", base_executable="/usr/bin/python3",
                            exists=lambda p: True) is None
    with tempfile.TemporaryDirectory() as td:
        pl = Path(td) / "Library" / "LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"
        pl.parent.mkdir(parents=True)
        doc = {"Label": LAUNCH_AGENT_LABEL, "RunAtLoad": True, "KeepAlive": True,
               "ProgramArguments": ["/usr/bin/python3", "/x/twitch-recorder-server.py"],
               "EnvironmentVariables": {"A": "1"}}
        with open(pl, "wb") as fh:
            plistlib.dump(doc, fh)
        assert find_launch_agent_plist(home=td) == pl
        r = repair_launch_agent_plist(pl, real=real)
        assert r["repaired"] and r["plistProgram"] == real and not r["shim"], r
        with open(pl, "rb") as fh:
            nd = plistlib.load(fh)
        assert nd["ProgramArguments"] == [real, "/x/twitch-recorder-server.py"], nd
        assert nd["RunAtLoad"] is True and nd["KeepAlive"] is True and nd["EnvironmentVariables"] == {"A": "1"}
        bak = pl.with_name(pl.name + ".bak")
        with open(bak, "rb") as fh:
            assert plistlib.load(fh)["ProgramArguments"][0] == "/usr/bin/python3"
        r2 = repair_launch_agent_plist(pl, real=real)
        assert not r2["repaired"] and not r2["shim"], r2
        with open(bak, "rb") as fh:  # backup written once
            assert plistlib.load(fh)["ProgramArguments"][0] == "/usr/bin/python3"
    with LAUNCHER_LOCK:
        saved = dict(LAUNCHER_STATE)
        LAUNCHER_STATE.update(plistProgram="/usr/bin/python3", realInterpreter=real, shim=True)
    try:
        msg = drive_permission_message()
        if sys.platform == "darwin" or os.name != "nt":
            ps = fda_paths()
            assert ps[0] == real, ps
            assert "repair" in msg, msg
    finally:
        with LAUNCHER_LOCK:
            LAUNCHER_STATE.clear(); LAUNCHER_STATE.update(saved)


def _self_test_v665():
    """v6.65: macOS plist / Full Disk Access path logic must give the same answers when os.path is
    ntpath (Windows). A Windows helper runs this self-test on every downloaded update; v6.64's
    v6.56 FDA test failed there ('C:\\Library\\...') and blocked auto-update."""
    pre = "/Library/Developer/CommandLineTools/Library/Frameworks/Python3.framework/Versions/3.9"
    real = "/opt/fake/Versions/3.9/bin/python3.9"
    saved_path = os.path
    try:
        for mod in (ntpath, saved_path):
            os.path = mod
            ps = fda_paths(pre + "/bin/python3.9", pre, exists=lambda p: True)
            assert ps == [pre + "/bin/python3.9", pre + "/Resources/Python.app"], (mod.__name__, ps)
            assert is_python_shim("/usr/bin/python3") and is_python_shim("/usr/bin/../bin/python3")
            assert not is_python_shim(pre + "/bin/python3.9"), mod.__name__
            assert real_interpreter(executable="/usr/bin/python3", base_executable=real,
                                    exists=lambda p: True) == real, mod.__name__
            assert real_interpreter(executable="/usr/bin/python3", base_executable="/usr/bin/python3",
                                    exists=lambda p: True) is None
    finally:
        os.path = saved_path



def _self_test_v667():
    """v6.67: short Drive part names + a second same-day broadcast gets ' (2)' instead of colliding."""
    import tempfile as _tmp67
    assert pretty_part_prefix("whistleface-Tue-2026-11-03T10-08-45") == "whistleface-2026-11-03-Tue"
    assert pretty_part_prefix("whistleface-2026-11-06T19-02-13") == "whistleface-2026-11-06-Fri"
    assert pretty_part_prefix("whistleface_20261009-234934") == "whistleface-2026-10-09-Fri"
    assert pretty_part_prefix("my renamed set") is None
    assert _part_name("whistleface-Tue-2026-11-03T10-08-45", 1, 4) == "whistleface-2026-11-03-Tue-part 1 of 4.ogg"
    assert _part_name("my renamed set", 2, 3) == "my renamed set-music-part2of3.ogg"
    assert _with_day_slot("whistleface-2026-11-03-Tue-part 1 of 4.ogg", 2) == \
        "whistleface-2026-11-03-Tue (2)-part 1 of 4.ogg"
    assert _with_day_slot("x-music-part1of2.ogg", 2) == "x-music-part1of2.ogg"
    with _tmp67.TemporaryDirectory() as td:
        tgt = Path(td)
        b1, b2 = "whistleface-Sun-2026-10-11T23-49-35", "whistleface-Sun-2026-10-11T23-58-10"
        n1 = [_part_name(b1, i, 2) for i in (1, 2)]
        assert drive_part_names(tgt, b1, n1) == n1  # empty Drive
        for nm in n1:
            (tgt / nm).write_bytes(b"x" * 10)
        u1, s1 = parse_recording_stamp(b1)
        write_sent_manifest(tgt, b1, "sent", parts=[{"name": n, "size": 10} for n in n1],
                            duration=300, user=u1, start=s1)
        assert drive_part_names(tgt, b1, n1) == n1  # our own resend keeps the names
        u2, s2 = parse_recording_stamp(b2)  # starts after b1's 5 min ended → different broadcast
        n2 = [_part_name(b2, i, 2) for i in (1, 2)]
        assert n2 == n1
        got = drive_part_names(tgt, b2, n2, user=u2, start=s2, duration=3600)
        assert got == [_with_day_slot(n, 2) for n in n2], got
        # another computer's copy of the SAME broadcast keeps the name (normal -<Computer>/skip rule)
        assert drive_part_names(tgt, "whistleface-Sun-2026-10-11T23-50-01", n1, duration=280) == n1
        # a file nobody's manifest owns is never replaced — next slot
        (tgt / "whistleface-2026-10-12-Mon-part 1 of 1.ogg").write_bytes(b"y")
        assert drive_part_names(tgt, "whistleface-Mon-2026-10-12T10-00-00",
                                ["whistleface-2026-10-12-Mon-part 1 of 1.ogg"]) == \
            ["whistleface-2026-10-12-Mon (2)-part 1 of 1.ogg"]
        # an interrupted send of ours (same size, no manifest yet) keeps the name — no duplicate set
        assert drive_part_names(tgt, "whistleface-Mon-2026-10-12T10-00-00",
                                ["whistleface-2026-10-12-Mon-part 1 of 1.ogg"], sizes=[1]) == \
            ["whistleface-2026-10-12-Mon-part 1 of 1.ogg"]
        # classic names pass straight through
        assert drive_part_names(tgt, "x", ["x-music-part1of1.ogg"]) == ["x-music-part1of1.ogg"]


def _self_test_v670():
    """v6.70: auto-update OFF still checks GitHub; sets outdated-manual; never installs."""
    saved = dict(AUTO_UPDATE)
    prev_check = check_update
    prev_apply = apply_update
    apply_calls = []
    with PIPELINE_LOCK:
        prev_au = PIPELINE.get("autoUpdate", True)
        PIPELINE["autoUpdate"] = False
    try:
        def fake_check_newer():
            return {
                "ok": True,
                "localVersion": HELPER_VERSION,
                "remoteVersion": "99.0",
                "updateAvailable": True,
                "repo": UPDATE_REPO,
                "rawBase": UPDATE_RAW_BASE,
            }

        def fake_check_same():
            return {
                "ok": True,
                "localVersion": HELPER_VERSION,
                "remoteVersion": HELPER_VERSION,
                "updateAvailable": False,
                "repo": UPDATE_REPO,
                "rawBase": UPDATE_RAW_BASE,
            }

        def fake_apply(source="manual"):
            apply_calls.append(source)
            return {"ok": True, "version": "99.0"}

        globals()["check_update"] = fake_check_newer
        globals()["apply_update"] = fake_apply
        _auto_update_set(
            lastCheckAt=0.0, checkNow=True, updateAvailable=False, remoteVersion=None,
            state="off", lastError=None, lastResult=None, noticedOutdatedVersion=None,
            waitingFor=None, nextCheckAt=0.0)
        auto_update_tick()
        assert AUTO_UPDATE.get("updateAvailable") is True, AUTO_UPDATE
        assert AUTO_UPDATE.get("remoteVersion") == "99.0", AUTO_UPDATE
        assert AUTO_UPDATE.get("state") == "outdated-manual", AUTO_UPDATE
        assert AUTO_UPDATE.get("lastCheckAt"), AUTO_UPDATE
        assert not apply_calls, apply_calls
        # second tick (not due) must not install either
        auto_update_tick()
        assert AUTO_UPDATE.get("state") == "outdated-manual"
        assert not apply_calls, apply_calls
        snap = auto_update_snapshot()
        assert snap["enabled"] is False and snap["updateAvailable"] and snap["state"] == "outdated-manual", snap
        assert snap["remoteVersion"] == "99.0"
        doc = build_status_doc()
        au = doc.get("autoUpdate") or {}
        assert au.get("updateAvailable") and au.get("remoteVersion") == "99.0" and au.get("state") == "outdated-manual", au
        text = render_status_text(doc)
        assert "OFF — v99.0 available" in text and "Install update" in text, text
        # up to date while off → state off, still no install
        globals()["check_update"] = fake_check_same
        _auto_update_set(checkNow=True, lastCheckAt=0.0, noticedOutdatedVersion="99.0")
        auto_update_tick()
        assert AUTO_UPDATE.get("state") == "off", AUTO_UPDATE
        assert AUTO_UPDATE.get("updateAvailable") is False
        assert not apply_calls, apply_calls
    finally:
        globals()["check_update"] = prev_check
        globals()["apply_update"] = prev_apply
        with PIPELINE_LOCK:
            PIPELINE["autoUpdate"] = prev_au
        with AUTO_UPDATE_LOCK:
            AUTO_UPDATE.clear()
            AUTO_UPDATE.update(saved)


def _self_test_v673():
    """v6.73: loudnorm numbers parse + pass-2 filter (linear, measured values, -14 LUFS / -1.5 dBTP);
    Opus 180k CBR first with Vorbis fallback; a 4 h set plans 7 parts under 50 MB; split intervals are
    exact and equal with no padding-only tail. Pure logic — no ffmpeg run, no files touched."""
    sample = ('[Parsed_loudnorm_0 @ 0x1]\n{\n\t"input_i" : "-18.71",\n\t"input_tp" : "-4.36",\n'
              '\t"input_lra" : "3.80",\n\t"input_thresh" : "-28.90",\n\t"output_i" : "-14.0",\n'
              '\t"target_offset" : "0.12"\n}\n')
    m = parse_loudnorm_json(sample)
    assert m and m["input_i"] == -18.71 and m["input_tp"] == -4.36 and m["target_offset"] == 0.12, m
    assert parse_loudnorm_json("no json here") is None
    assert parse_loudnorm_json(sample.replace('"-18.71"', '"-inf"')) is None  # silence → skip leveling
    af = loudnorm_af(m)
    assert af.startswith("loudnorm=I=-14:TP=-1.5:LRA=11:") and "measured_I=-18.71" in af and "linear=true" in af, af
    assert loudnorm_af(m, extra_gain_db=-0.5).endswith(",volume=-0.50dB")
    assert LOUDNORM_TP == -1.5 and LOUDNORM_I == -14.0
    ch = music_codec_choices()
    assert ch[0][:2] == ["-c:a", "libopus"] and "180k" in ch[0] and ["-vbr", "off"] == ch[0][4:6] and "48000" in ch[0]
    assert any(c[:2] == ["-c:a", "libvorbis"] for c in ch)  # no libopus → Vorbis still works
    size4h = int(4 * 3600 * 181017 / 8)  # measured Opus 180k container rate
    n = plan_split(size4h, 4 * 3600)
    assert n == 7 and size4h / n < PART_MAX_BYTES, n
    b = split_bounds(4 * 3600, 7)
    assert len(b) == 7 and b[0][0] == 0 and b[-1][1] is None
    assert all(abs(x[1] - 4 * 3600 / 7) < 1e-6 for x in b[:-1])
    assert abs(b[-1][0] - 6 * 4 * 3600 / 7) < 1e-6
    assert split_bounds(100, 1) == [(0.0, None)]
    assert SPLIT_TAIL_MIN_SECS >= 0.5


def _self_test_v672():
    """v6.72: All voices is the default again for every streamer (whistleface included); Talk only
    stays selectable; Fast without demucs; saved Talk only (global / per-streamer) migrates once;
    Auto / All voices never install speechbrain."""
    import tempfile as _tmp72
    global PIPELINE_FILE
    saved_demucs = demucs_available
    saved_ff = which_ffmpeg
    saved_ensure = ensure_speechbrain
    prev_pf = PIPELINE_FILE
    with PIPELINE_LOCK:
        prev = {k: (dict(PIPELINE[k]) if isinstance(PIPELINE.get(k), dict) else PIPELINE.get(k))
                for k in ("voiceQuality", "userVoiceQuality", "voiceQualityV672")}
    calls = []
    try:
        globals()["demucs_available"] = lambda: True
        globals()["which_ffmpeg"] = lambda: "/usr/bin/ffmpeg"
        globals()["ensure_speechbrain"] = lambda progress=None: calls.append(1) or False
        with PIPELINE_LOCK:
            PIPELINE["voiceQuality"] = "auto"
            PIPELINE["userVoiceQuality"] = {}
        for u in (None, "whistleface", "redalert", "lilypita"):
            eff, note = resolve_voice_quality(None, username=u)
            assert eff == "better", (u, eff, note)
            eff, note = resolve_voice_quality("auto", username=u)
            assert eff == "better", (u, eff, note)
        assert voice_quality_snapshot()["effective"] == "better"
        assert resolve_voice_quality("talkonly", username="whistleface")[0] == "talkonly"
        assert resolve_voice_quality("hybrid")[0] == "talkonly"
        globals()["demucs_available"] = lambda: False
        assert resolve_voice_quality(None, username="whistleface")[0] == "fast"
        eff, note = resolve_voice_quality("better")
        assert eff == "fast" and note and "demucs" in note.lower(), (eff, note)
        globals()["demucs_available"] = lambda: True
        assert not calls, "speechbrain install must not run for Auto / All voices"
        # Migration: saved Talk only (v6.69–6.71 default era) → Auto, once; later choice sticks
        with _tmp72.TemporaryDirectory(prefix="tar-v672-") as td:
            PIPELINE_FILE = Path(td) / ".drive-pipeline.json"
            PIPELINE_FILE.write_text(json.dumps({
                "voiceQuality": "talkonly",
                "userVoiceQuality": {"whistleface": "talkonly", "skratchbastid": "fast"}}),
                encoding="utf-8")
            _pipeline_load()
            with PIPELINE_LOCK:
                assert PIPELINE["voiceQuality"] == "auto", PIPELINE["voiceQuality"]
                assert PIPELINE["userVoiceQuality"] == {"skratchbastid": "fast"}, PIPELINE["userVoiceQuality"]
                assert PIPELINE["voiceQualityV672"] is True
            assert resolve_voice_quality(None, username="whistleface")[0] == "better"
            PIPELINE_FILE.write_text(json.dumps({
                "voiceQuality": "talkonly", "voiceQualityV672": True,
                "userVoiceQuality": {"whistleface": "talkonly"}}), encoding="utf-8")
            _pipeline_load()
            with PIPELINE_LOCK:
                assert PIPELINE["voiceQuality"] == "talkonly"
                assert PIPELINE["userVoiceQuality"] == {"whistleface": "talkonly"}
            assert resolve_voice_quality(None, username="whistleface")[0] == "talkonly"
            # _migrate is a no-op once flagged
            assert _migrate_voice_quality_v672() is False
    finally:
        globals()["demucs_available"] = saved_demucs
        globals()["which_ffmpeg"] = saved_ff
        globals()["ensure_speechbrain"] = saved_ensure
        PIPELINE_FILE = prev_pf
        with PIPELINE_LOCK:
            for k, v in prev.items():
                if v is None:
                    PIPELINE.pop(k, None)
                else:
                    PIPELINE[k] = v


def _self_test_v669():
    """v6.69: Talk only — quality resolution, mask/render attenuates talk vs keeps music vocals,
    voiceprint path, Better fallback note. No demucs/speechbrain network calls."""
    import tempfile as _tmp69
    import wave as _wave69
    import struct as _struct69
    import math as _math69
    # Quality aliases + auto prefers talkonly when demucs present
    assert _norm_voice_quality("talkonly") == "talkonly"
    assert _norm_voice_quality("talk-only") == "talkonly"
    assert _norm_voice_quality("hybrid") == "talkonly"
    assert _norm_voice_quality("all") == "better"
    saved_demucs = demucs_available
    saved_ff = which_ffmpeg
    try:
        globals()["demucs_available"] = lambda: True
        globals()["which_ffmpeg"] = lambda: "/usr/bin/ffmpeg"
        with PIPELINE_LOCK:
            prev_q = PIPELINE.get("voiceQuality")
            prev_uvq = dict(PIPELINE.get("userVoiceQuality") or {})
            PIPELINE["voiceQuality"] = "auto"
            PIPELINE["userVoiceQuality"] = {}
        eff, note = resolve_voice_quality(None)
        assert eff == "better", (eff, note)  # v6.72: auto = All voices again
        eff, note = resolve_voice_quality("talkonly")
        assert eff == "talkonly", (eff, note)  # still selectable
        eff, note = resolve_voice_quality("better")
        assert eff == "better"
        eff, note = resolve_voice_quality("fast")
        assert eff == "fast"
        with PIPELINE_LOCK:
            PIPELINE["userVoiceQuality"] = {"whistleface": "better"}
        eff, note = resolve_voice_quality(None, username="whistleface")
        assert eff == "better", (eff, note)
        eff, note = resolve_voice_quality(None, username="skratchbastid")
        assert eff == "better", (eff, note)  # v6.72
        with PIPELINE_LOCK:
            PIPELINE["userVoiceQuality"] = {"skratchbastid": "talkonly"}
        eff, note = resolve_voice_quality(None, username="skratchbastid")
        assert eff == "talkonly", (eff, note)  # explicit per-streamer opt-in still works
        with PIPELINE_LOCK:
            PIPELINE["voiceQuality"] = prev_q or "auto"
            PIPELINE["userVoiceQuality"] = prev_uvq
        # No demucs → auto falls to fast
        globals()["demucs_available"] = lambda: False
        eff, note = resolve_voice_quality("auto")
        assert eff == "fast", (eff, note)
        eff, note = resolve_voice_quality("talkonly")
        assert eff == "fast" and note and "demucs" in note.lower(), (eff, note)
    finally:
        globals()["demucs_available"] = saved_demucs
        globals()["which_ffmpeg"] = saved_ff

    # Mask builder: high scores in talk region only
    times = [i * 0.4 for i in range(50)]  # 0..19.6 s
    scores = [0.7 if 4.0 <= t <= 8.0 else 0.1 for t in times]
    rms = [0.05] * len(times)
    segs = talkonly_mask_segments(times, scores, rms, cutoff=0.33)
    assert segs, segs
    # talk region ~4-8 should be covered (with pad)
    assert any(a <= 5.0 <= b for a, b in segs), segs
    assert not any(a <= 12.0 <= b for a, b in segs), segs

    # Synthetic stereo: talk half loud center-ish noise, music half sustained tone in both
    # Render with mask on first half → first half closer to no_vocals, second closer to orig
    sr = 8000
    n = sr * 4  # 4 seconds
    import random as _rnd69
    _rnd69.seed(69)
    orig, nv = [], []
    for i in range(n):
        t = i / sr
        # original: talk (noise) 0-2s + music tone 2-4s
        if t < 2.0:
            talk = (_rnd69.random() * 0.6 - 0.3)
            o = (talk, talk * 0.9)
            # no_vocals for talk region is near silence
            v = (talk * 0.05, talk * 0.05)
        else:
            tone = 0.3 * _math69.sin(2 * _math69.pi * 440 * t)
            o = (tone, tone * 0.95)
            v = (tone * 0.98, tone * 0.93)  # music kept almost same in no_vocals? actually no_vocals removes vocals
            # For music-vocal test: no_vocals is quieter (vocals removed), orig has vocals.
            # Talk-only should KEEP orig in music region → mixed ≈ orig
            v = (tone * 0.2, tone * 0.2)
        orig.append(o)
        nv.append(v)
    segs = [(0.0, 2.0)]  # remove talk half
    mixed = talkonly_render_mix(orig, nv, sr, segs)

    def rms_range(frames, a, b):
        i0, i1 = int(a * sr), int(b * sr)
        s = 0.0
        for fr in frames[i0:i1]:
            s += (float(fr[0]) ** 2 + float(fr[1]) ** 2) * 0.5
        return (s / max(1, i1 - i0)) ** 0.5

    # Talk region: mixed should be much quieter than orig (attenuated toward nv)
    assert rms_range(mixed, 0.2, 1.8) < 0.45 * rms_range(orig, 0.2, 1.8), (
        rms_range(mixed, 0.2, 1.8), rms_range(orig, 0.2, 1.8))
    # Music region: mixed should stay close to orig (song vocals kept)
    mo, mm = rms_range(orig, 2.2, 3.8), rms_range(mixed, 2.2, 3.8)
    assert abs(mo - mm) / max(mo, 1e-6) < 0.15, (mo, mm)

    # Round-trip wav write/read + voiceprint dir
    with _tmp69.TemporaryDirectory() as td:
        td = Path(td)
        # point REC_DIR-relative voiceprints via save using a temp — save_voiceprint uses voiceprints_dir()
        # Just exercise mask→render→wav
        wav = td / "mix.wav"
        _write_wav_f32_stereo(wav, sr, mixed)
        sr2, frames2 = _read_wav_f32_stereo(wav)
        assert sr2 == sr and len(frames2) == len(mixed)
        # voiceprint save/load when numpy present
        try:
            import numpy as _np69
            c = _np69.ones(16, dtype="float32")
            c /= _np69.linalg.norm(c)
            # temporarily use td as REC_DIR for voiceprints
            global REC_DIR
            prev_rec = REC_DIR
            try:
                # voiceprints_dir uses REC_DIR — monkeypatch
                globals()["REC_DIR"] = td
                p = save_voiceprint("whistleface", c, n=12, meta="self-test")
                assert p and Path(p).is_file()
                loaded = load_voiceprint("whistleface")
                assert loaded and float(_np69.linalg.norm(loaded["centroid"])) > 0.9
            finally:
                globals()["REC_DIR"] = prev_rec
        except ImportError:
            pass

    snap = talkonly_snapshot()
    assert "available" in snap and "cutoff" in snap and snap["cutoff"] == TALKONLY_CUTOFF
    assert voice_wait_msg("talkonly").startswith("Waiting for Talk only")
    json.dumps(voice_quality_snapshot())


def _self_test_v668():
    """v6.68: Mac Drive EDEADLK — policy call (fake libc), retry recovers, gives plain advice, real copy."""
    import tempfile as _tmp68
    saved = dict(DRIVE_MATERIALIZE)
    try:
        class _FakeLibc:
            def __init__(self, rc=0, stick=True):
                self.pol = {0: 0, 1: 0}
                self.rc, self.stick, self.calls = rc, stick, []

            def getiopolicy_np(self, t, scope):
                assert t == 3
                return self.pol[scope]

            def setiopolicy_np(self, t, scope, pol):
                self.calls.append((t, scope, pol))
                if self.rc == 0 and self.stick:
                    self.pol[scope] = pol
                return self.rc
        assert mac_enable_dataless_materialization(platform="linux") is False
        assert DRIVE_MATERIALIZE["supported"] is False
        fl = _FakeLibc()
        if not MAC_MATERIALIZE_ENV_OFF:
            assert mac_enable_dataless_materialization(libc=fl, platform="darwin") is True
            assert fl.calls == [(3, 0, 2)], fl.calls
            assert DRIVE_MATERIALIZE["enabled"] is True and DRIVE_MATERIALIZE["before"] == 0
            assert DRIVE_MATERIALIZE["after"] == 2
            assert mac_enable_dataless_materialization(libc=_FakeLibc(rc=-1), platform="darwin") is False
            assert "setiopolicy_np failed" in (DRIVE_MATERIALIZE["error"] or "")
            assert mac_enable_dataless_materialization(libc=_FakeLibc(stick=False), platform="darwin") is False

            class _Broken:
                def getiopolicy_np(self, *a):
                    raise AttributeError("no such symbol")
            assert mac_enable_dataless_materialization(libc=_Broken(), platform="darwin") is False
            DRIVE_MATERIALIZE.update(enabled=True, error=None)
        assert is_drive_deadlock(OSError(errno.EDEADLK, "Resource deadlock avoided"))
        assert not is_drive_deadlock(OSError(errno.EACCES, "nope"))
        assert not is_drive_deadlock(PermissionError(errno.EPERM, "Operation not permitted"))
        assert _short_drive_folder("/Users/EA/Library/CloudStorage/GoogleDrive-x/My Drive/Twitch/Originals") == \
            "Twitch/Originals"
        assert _short_drive_folder(r"H:\My Drive\Twitch\Originals") == "Twitch/Originals"
        with _tmp68.TemporaryDirectory() as td:
            td = Path(td)
            src = td / "whistleface-Tue-2026-11-03T10-04-17.ogg"
            src.write_bytes(b"OggS" + b"x" * 5000)
            orig_dir = td / "Drive" / "Twitch" / "Originals"
            DRIVE_MATERIALIZE.update(deadlocks=0, recovered=0, failed=0)
            # 1) Drive refuses twice with EDEADLK, then works → copied, counted as recovered
            fails = {"n": 2}
            real_once = _atomic_copy_once
            slept = []

            def flaky():
                if fails["n"]:
                    fails["n"] -= 1
                    raise OSError(errno.EDEADLK, "Resource deadlock avoided",
                                  str(orig_dir / f".{src.name}.partial-abc123"))
                return real_once(src, orig_dir / src.name)
            out = drive_write_retry(flaky, orig_dir / src.name, sleep=slept.append)
            assert Path(out).read_bytes() == src.read_bytes()
            assert len(slept) == 2 and slept[1] >= slept[0], slept
            assert DRIVE_MATERIALIZE["deadlocks"] == 2 and DRIVE_MATERIALIZE["recovered"] == 1
            assert not list(orig_dir.glob(".*.partial-*"))
            # 2) never works → DriveDeadlockError with plain advice (not a raw "[Errno 11]")
            calls = {"n": 0}

            def always():
                calls["n"] += 1
                raise OSError(errno.EDEADLK, "Resource deadlock avoided")
            try:
                drive_write_retry(always, orig_dir / "x.ogg", sleep=lambda s: None)
                raise AssertionError("expected DriveDeadlockError")
            except DriveDeadlockError as e:
                msg = str(e)
            assert calls["n"] == DRIVE_DEADLOCK_RETRIES + 1
            assert "Twitch/Originals" in msg and "Finder" in msg and "[Errno" not in msg, msg
            assert DRIVE_MATERIALIZE["failed"] == 1
            # 3) other errors pass straight through, no retries
            try:
                drive_write_retry(lambda: (_ for _ in ()).throw(PermissionError(errno.EPERM, "x")),
                                  orig_dir / "y.ogg", sleep=lambda s: (_ for _ in ()).throw(AssertionError))
                raise AssertionError("expected PermissionError")
            except PermissionError:
                pass
            # 4) the real atomic_copy + place_in_drive path still works (and atomic_publish)
            d2, act = place_in_drive(src, td / "Drive" / "Twitch" / "Originals2", src.name)
            assert act == "copied" and Path(d2).stat().st_size == src.stat().st_size
            tmpf = td / "tmp.ogg"
            tmpf.write_bytes(b"abc")
            assert Path(atomic_publish(tmpf, td / "Drive" / "pub" / "m.ogg")).read_bytes() == b"abc"
            # 5) status line + health json
            DRIVE_MATERIALIZE.update(supported=True)
            line = drive_materialize_status_line(drive_materialize_snapshot())
            assert line and "5×" in line and "1 fixed by retry" in line and "1 still failed" in line, line
            assert drive_materialize_status_line({"supported": False}) is None
            json.dumps(drive_materialize_snapshot())
            txt = render_status_text(build_status_doc())
            assert ("Mac online-only Drive folders" in txt), txt[:400]
    finally:
        with DRIVE_MATERIALIZE_LOCK:
            DRIVE_MATERIALIZE.clear()
            DRIVE_MATERIALIZE.update(saved)


def _self_test_v666():
    """v6.66: missing streamlink / ffmpeg are set up by the helper itself — asset pick, archive unpack,
    checksum-checked download, pointer + PATH, tick decisions (idle wait, build, failure cap, opt-out).
    Never touches the network, never runs a downloaded binary, never builds anything for real."""
    import tempfile as _tmp66
    import io as _io66
    import zipfile as _zip66
    import tarfile as _tar66
    import hashlib as _hl66
    assert ff_platform("Windows", "AMD64") == "win64" and ff_platform("Windows", "ARM64") == "winarm64"
    assert ff_platform("Linux", "x86_64") == "linux64" and ff_platform("Linux", "aarch64") == "linuxarm64"
    assert ff_platform("Darwin", "arm64") is None and ff_platform("Darwin", "x86_64") is None
    a1, a2, a3, a4 = ("1" * 64, "2" * 64, "3" * 64, "4" * 64)
    sums = "\n".join([f"{a1}  ffmpeg-master-latest-win64-gpl.zip", f"{a2}  ffmpeg-n8.1-latest-win64-gpl-8.1.zip",
                      f"{a3}  ffmpeg-n9.0-latest-win64-gpl-9.0.zip", f"{a4}  ffmpeg-n9.0-latest-win64-gpl-shared-9.0.zip",
                      f"{a4}  ffmpeg-n9.0-latest-linux64-gpl-9.0.tar.xz", "junk line"])
    assert ff_pick_asset(sums, "win64") == ("ffmpeg-n9.0-latest-win64-gpl-9.0.zip", a3, "9.0")
    assert ff_pick_asset(sums, "linux64") == ("ffmpeg-n9.0-latest-linux64-gpl-9.0.tar.xz", a4, "9.0")
    assert ff_pick_asset(f"{a1}  ffmpeg-master-latest-winarm64-gpl.zip", "winarm64")[2] == "master"
    assert ff_pick_asset(sums, "winarm64") == (None, None, None)
    assert _ff_exe_names(True) == ("ffmpeg.exe", "ffprobe.exe") and _ff_exe_names(False) == ("ffmpeg", "ffprobe")
    # PATH helpers under Windows path rules (ntpath), whatever OS this runs on
    saved_path_mod, saved_sep = os.path, os.pathsep
    try:
        os.path = ntpath
        os.pathsep = ";"
        p = r"C:\Windows;C:\Users\eric1\AppData\Local\TwitchRecorder\ffmpeg\build-1\;C:\Tools"
        assert _ff_path_without(p, r"c:\users\eric1\appdata\local\twitchrecorder\ffmpeg\build-1") == \
            r"C:\Windows;C:\Tools"
    finally:
        os.path, os.pathsep = saved_path_mod, saved_sep
    g = globals()
    names = ("which_ffmpeg_system", "ff_platform", "update_busy_reason", "update_idle_settled", "ff_private_build",
             "_ff_verify", "streamlink_inspect", "streamlink_latest", "sl_private_build", "which_streamlink",
             "TOOLS_PROVISION_ENV_OFF", "FF_PRIVATE_ENV_OFF")
    saved = {k: g[k] for k in names}
    with FF_SETUP_LOCK:
        saved_ff = dict(FF_SETUP)
        saved_ff["fails"] = dict(FF_SETUP.get("fails") or {})
    with SL_UPDATE_LOCK:
        saved_sl = dict(SL_UPDATE)
        saved_sl["fails"] = dict(SL_UPDATE.get("fails") or {})
    prev_dir = os.environ.get("TWITCH_RECORDER_PRIVATE_FFMPEG_DIR")
    prev_PATH = os.environ.get("PATH")
    prev_added = _FF_PATH_ADDED[0]
    try:
        with _tmp66.TemporaryDirectory(prefix="tar-ffpriv-") as td:
            os.environ["TWITCH_RECORDER_PRIVATE_FFMPEG_DIR"] = os.path.join(td, "ff")
            g["FF_PRIVATE_ENV_OFF"] = False
            _FF_PRIV_CACHE.update(mtime=None, bin=None)
            assert ff_private_bin() is None
            # archives as BtbN lays them out: <top>/bin/ffmpeg(.exe), ffprobe(.exe), plus docs
            zbuf = _io66.BytesIO()
            with _zip66.ZipFile(zbuf, "w") as z:
                z.writestr("ffmpeg-n9.0-latest-win64-gpl-9.0/bin/ffmpeg.exe", b"MZ-ffmpeg")
                z.writestr("ffmpeg-n9.0-latest-win64-gpl-9.0/bin/ffprobe.exe", b"MZ-ffprobe")
                z.writestr("ffmpeg-n9.0-latest-win64-gpl-9.0/doc/ffmpeg.exe.html", b"no")
            zpath = Path(td) / "w.zip"
            zpath.write_bytes(zbuf.getvalue())
            out = _ff_extract(zpath, "ffmpeg-n9.0-latest-win64-gpl-9.0.zip", Path(td) / "zx")
            assert Path(out).name == "ffmpeg.exe" and Path(out).read_bytes() == b"MZ-ffmpeg"
            assert (Path(td) / "zx" / "ffprobe.exe").read_bytes() == b"MZ-ffprobe"
            tpath = Path(td) / "l.tar.xz"  # gz inside: some Pythons (e.g. macOS CLT) may lack lzma; "r:*" reads both
            with _tar66.open(str(tpath), "w:gz") as t:
                for nm, data in (("x/bin/ffmpeg", b"ELF-ffmpeg"), ("x/bin/ffprobe", b"ELF-ffprobe"),
                                 ("x/man/ffmpeg", b"no")):
                    ti = _tar66.TarInfo(nm)
                    ti.size = len(data)
                    t.addfile(ti, _io66.BytesIO(data))
            out = _ff_extract(tpath, "ffmpeg-n9.0-latest-linux64-gpl-9.0.tar.xz", Path(td) / "tx")
            assert Path(out).read_bytes() == b"ELF-ffmpeg" and (Path(td) / "tx" / "ffprobe").is_file()
            bad = Path(td) / "bad.zip"
            with _zip66.ZipFile(str(bad), "w") as z:
                z.writestr("x/README.txt", b"no")
            try:
                _ff_extract(bad, "x.zip", Path(td) / "bx")
                raise AssertionError("archive without ffmpeg accepted")
            except RuntimeError:
                pass
            # checksum-checked streaming download (file:// URL, no network)
            plat = "win64" if os.name == "nt" else "linux64"
            arc = zpath if os.name == "nt" else tpath
            asset = "ffmpeg-n9.0-latest-win64-gpl-9.0.zip" if os.name == "nt" else \
                "ffmpeg-n9.0-latest-linux64-gpl-9.0.tar.xz"
            sha = _hl66.sha256(arc.read_bytes()).hexdigest()
            url = arc.resolve().as_uri()
            _ff_download(url, Path(td) / "dl.bin", sha)
            assert (Path(td) / "dl.bin").read_bytes() == arc.read_bytes()
            try:
                _ff_download(url, Path(td) / "dl2.bin", "0" * 64)
                raise AssertionError("checksum mismatch accepted")
            except RuntimeError as e:
                assert "checksum mismatch" in str(e)
            assert not (Path(td) / "dl2.bin").exists() and not (Path(td) / "dl2.bin.partial").exists()
            # full build with fakes: pick → download (real, file://) → unpack → verify → pointer + PATH
            fetched = []

            def _fake_text(u):
                fetched.append(u)
                return f"{sha}  {asset}\n"

            def _fake_dl(u, dest, want):
                assert u.endswith(asset) and want == sha
                return _ff_download(url, dest, want)
            ok, msg = ff_private_build(plat, fetch_text=_fake_text, download=_fake_dl,
                                       verify=lambda ff: ("9.0-test", None))
            assert ok and "sha256 ok" in msg and fetched[0].endswith("checksums.sha256"), msg
            pb = ff_private_bin()
            assert pb and os.path.isfile(pb) and ff_private_info()["version"] == "9.0-test"
            assert _FF_PATH_ADDED[0] == os.path.dirname(pb)
            assert os.path.dirname(pb) in (os.environ.get("PATH") or "").split(os.pathsep)
            assert not list(Path(os.environ["TWITCH_RECORDER_PRIVATE_FFMPEG_DIR"]).glob("download-*"))
            g["which_ffmpeg_system"] = lambda: None
            assert which_ffmpeg() == pb
            g["which_ffmpeg_system"] = lambda: "/usr/bin/ffmpeg"
            assert which_ffmpeg() == "/usr/bin/ffmpeg"  # a system ffmpeg always wins
            first = ff_private_info()["dir"]
            time.sleep(1.1)
            ok, msg = ff_private_build(plat, fetch_text=_fake_text, download=_fake_dl,
                                       verify=lambda ff: (None, "ffmpeg can't write OGG audio: test"))
            assert not ok and "OGG" in msg and ff_private_info()["dir"] == first
            assert len(list(Path(os.environ["TWITCH_RECORDER_PRIVATE_FFMPEG_DIR"]).glob("build-*"))) == 1
            ok, msg = ff_private_build("x", fetch_text=lambda u: "", download=_fake_dl,
                                       verify=lambda ff: ("x", None))
            assert not ok and "no x ffmpeg build" in msg
            ff_private_disable("self-test")
            assert ff_private_bin() is None
            g["_ff_verify"] = lambda ff: (_ for _ in ()).throw(AssertionError("self-test ran an ffmpeg"))
            # tick decisions: system → nothing; missing + busy → wait; idle → build; failures capped; mac → hint
            g["which_ffmpeg_system"] = lambda: "/usr/bin/ffmpeg"
            g["ff_private_build"] = lambda *a, **k: (_ for _ in ()).throw(AssertionError("built with system ffmpeg"))
            assert ffmpeg_setup_tick() == FF_SETUP_CHECK_SECS and FF_SETUP["state"] == "system"
            g["which_ffmpeg_system"] = lambda: None
            g["ff_platform"] = lambda *a: "win64"
            env = {"busy": "recording lilypita", "res": (True, "ffmpeg 9.0 (test)")}
            builds = []
            g["update_busy_reason"] = lambda: env["busy"]
            g["update_idle_settled"] = lambda now=None: True

            def _fake_build(plat=None, **kw):
                builds.append(plat)
                _ff_set(asset="ffmpeg-n9.0-latest-win64-gpl-9.0.zip")
                return env["res"]
            g["ff_private_build"] = _fake_build
            with FF_SETUP_LOCK:
                FF_SETUP.update(state="starting", fails={}, asset=None, lastError=None, waitingFor=None)
            assert ffmpeg_setup_tick() == AUTO_UPDATE_BUSY_SECS and not builds
            assert FF_SETUP["state"] == "waiting-idle"
            assert "when idle (recording lilypita)" in ffmpeg_status_line(ffmpeg_setup_snapshot())
            env["busy"] = None
            env["res"] = (False, "no network")
            for _i in range(FF_SETUP_MAX_FAILS + 2):
                ffmpeg_setup_tick()
            assert len(builds) == FF_SETUP_MAX_FAILS and FF_SETUP["state"] == "error", (builds, FF_SETUP)
            assert "couldn't set up ffmpeg: no network" in ffmpeg_status_line(ffmpeg_setup_snapshot())
            with FF_SETUP_LOCK:
                FF_SETUP.update(fails={})
            env["res"] = (True, "ffmpeg 9.0 (test)")
            assert ffmpeg_setup_tick() == FF_SETUP_CHECK_SECS and FF_SETUP["state"] == "private"
            g["FF_PRIVATE_ENV_OFF"] = True
            builds.clear()
            ffmpeg_setup_tick()
            assert not builds and FF_SETUP["state"] == "off"
            g["FF_PRIVATE_ENV_OFF"] = False
            g["ff_platform"] = lambda *a: None
            ffmpeg_setup_tick()
            assert not builds and FF_SETUP["state"] == "unsupported"
            json.dumps(ffmpeg_setup_snapshot())
            # streamlink not installed at all → helper's own copy when idle (v6.59 build, own Python first)
            doc = {"releases": {"8.6.2": [{"requires_python": ">=3.10", "upload_time": "2026-10-07T00:00:00"}]}}
            lat_real = saved["streamlink_latest"]
            g["streamlink_latest"] = lambda pyver=None, doc=None, _d=doc: lat_real(pyver, doc=_d)
            sl_env = {"have": None, "busy": "sending to Google Drive", "res": (True, "streamlink 8.6.2 on test")}
            slb = []
            g["which_streamlink"] = lambda: sl_env["have"]
            g["streamlink_inspect"] = lambda sl=None: (
                {"installed": None, "kind": "missing", "python": None, "pythonVersion": None,
                 "hint": "streamlink not found — pip install streamlink"} if not sl_env["have"] else
                {"installed": "8.6.2", "kind": "pip", "python": "/v/python", "pythonVersion": "3.12.4", "hint": None})
            g["update_busy_reason"] = lambda: sl_env["busy"]

            def _fake_slb(spec, version, find_python=None, **kw):
                slb.append((spec, version, find_python))
                if sl_env["res"][0]:
                    sl_env["have"] = "/v/streamlink"
                return sl_env["res"]
            g["sl_private_build"] = _fake_slb
            g["TOOLS_PROVISION_ENV_OFF"] = False

            def _reset_sl():
                with SL_UPDATE_LOCK:
                    SL_UPDATE.update(state="starting", lastCheckAt=0.0, lastError=None, lastResult=None, fails={},
                                     waitingFor=None, lastUpgradeTo=None, checkNow=False, installed=None,
                                     kind=None)
            if sl_provision_allowed():
                _reset_sl()
                assert streamlink_update_tick() == AUTO_UPDATE_BUSY_SECS and not slb
                assert SL_UPDATE["state"] == "private-waiting", SL_UPDATE
                assert "sets up its own streamlink 8.6.2 when idle" in streamlink_status_line(streamlink_update_snapshot())
                assert "sets up its own streamlink when idle" in sl_install_hint()
                sl_env["busy"] = None
                sl_env["res"] = (False, "no Python 3.10+ and uv download failed")
                streamlink_update_tick()
                assert len(slb) == 1 and slb[0][2] is _sl_find_python_any, slb
                assert SL_UPDATE["state"] == "missing" and "by itself" in str(SL_UPDATE["lastError"])
                assert "by itself" in streamlink_status_line(streamlink_update_snapshot())
                assert "pip install streamlink (" in sl_install_hint()
                now0 = time.time()
                for k in range(1, SL_UPDATE_MAX_FAILS + 2):  # re-checked hourly, at most 3 tries per version
                    streamlink_update_tick(now=now0 + k * (SL_UPDATE_RETRY_SECS + 1))
                assert len(slb) == SL_UPDATE_MAX_FAILS, slb
                assert SL_UPDATE["state"] == "missing"
                _reset_sl()
                slb.clear()
                sl_env["res"] = (True, "streamlink 8.6.2 on test")
                streamlink_update_tick()
                assert len(slb) == 1 and SL_UPDATE["state"] == "up-to-date" and SL_UPDATE["installed"] == "8.6.2"
                assert SL_UPDATE["lastUpgradeTo"] == "8.6.2", SL_UPDATE
            # opt-out: TWITCH_RECORDER_PROVISION_TOOLS=0 → old behaviour (state missing, nothing built)
            g["TOOLS_PROVISION_ENV_OFF"] = True
            sl_env["have"] = None
            slb.clear()
            _reset_sl()
            streamlink_update_tick()
            assert not slb and SL_UPDATE["state"] == "missing"
            assert sl_install_hint() == "pip install streamlink"
            # the helper's own Python is tried first when streamlink is missing
            g["TOOLS_PROVISION_ENV_OFF"] = saved["TOOLS_PROVISION_ENV_OFF"]
            spec_any = ">=%d.%d" % sys.version_info[:2]
            exe, v = _sl_find_python_any(spec_any) if "/windowsapps/" not in (sys.executable or "").replace(
                "\\", "/").lower() else (None, None)
            if exe:
                assert _py_satisfies(spec_any, v)
    finally:
        g.update(saved)
        if prev_dir is None:
            os.environ.pop("TWITCH_RECORDER_PRIVATE_FFMPEG_DIR", None)
        else:
            os.environ["TWITCH_RECORDER_PRIVATE_FFMPEG_DIR"] = prev_dir
        if prev_PATH is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = prev_PATH
        _FF_PATH_ADDED[0] = prev_added
        _FF_PRIV_CACHE.update(mtime=None, bin=None)
        with FF_SETUP_LOCK:
            FF_SETUP.clear()
            FF_SETUP.update(saved_ff)
        with SL_UPDATE_LOCK:
            SL_UPDATE.clear()
            SL_UPDATE.update(saved_sl)


def drive_stuck_counts():
    with PIPELINE_LOCK:
        origs = list((PIPELINE.get("originals") or {}).values())
        dels = list(PIPELINE["deliveries"].values())
    return {"originals": sum(1 for d in origs if d.get("status") in ("error", "waiting")),
            "parts": sum(1 for d in dels if d.get("status") in ("error", "waiting"))}


def drive_access_probe():
    """Really try a write in the Drive target: (ok, error, kind). Leaves nothing behind."""
    roots = detect_drive_roots()
    if not roots:
        return False, "Google Drive for Desktop not found", "missing"
    try:
        target, _kind, terr = resolve_delivery_target(roots, create=True)
        if terr or not target:
            msg = terr or "Drive target unavailable"
            return False, msg, _drive_access_kind(msg)
        probe = Path(target) / f".tar-access-check-{os.getpid()}"
        probe.write_bytes(b"ok")
        try:
            probe.unlink()
        except OSError:
            pass
        return True, None, "ok"
    except PermissionError:
        msg = drive_permission_message()
        return False, msg, _drive_access_kind(msg)
    except OSError as e:
        msg = str(e) or type(e).__name__
        if getattr(e, "errno", None) in (1, 13):  # EPERM / EACCES
            msg = drive_permission_message()
        return False, msg, _drive_access_kind(msg)


def _drive_blocked_now():
    """True when the last status write or any stuck original/part failed on a Drive permission block."""
    with STATUS_FILE_LOCK:
        err = STATUS_FILE.get("error")
    if err and _drive_access_kind(err) == "fda":
        return True
    with PIPELINE_LOCK:
        items = list((PIPELINE.get("originals") or {}).values()) + list(PIPELINE["deliveries"].values())
    return any(d.get("status") == "error" and _drive_access_kind(d.get("error")) == "fda" for d in items)


def drive_access_recheck(source="auto"):
    """Probe Drive now. When it works and something was stuck, clear the old error and send the
    backlog (place_in_drive skips files already in Drive with the same name+size → no duplicates)."""
    was_blocked = _drive_blocked_now()
    ok, err, kind = drive_access_probe()
    now = time.time()
    kicked = None
    with DRIVE_ACCESS_LOCK:
        prev_ok = DRIVE_ACCESS.get("lastProbeOk")
        DRIVE_ACCESS.update(lastProbeAt=now, lastProbeOk=ok, lastProbeError=err, lastProbeKind=kind)
        if not ok and (prev_ok is not False or not DRIVE_ACCESS.get("blockedSince")):
            DRIVE_ACCESS["blockedSince"] = now
    if ok:
        with STATUS_FILE_LOCK:
            had = STATUS_FILE.get("error")
            STATUS_FILE["error"] = None
            if had:
                STATUS_FILE["lastWrittenAt"] = 0.0  # status loop writes on its next pass
        stuck = drive_stuck_counts()
        if was_blocked or had or stuck["originals"] or stuck["parts"]:
            kicked = dict(stuck)
            with DRIVE_ACCESS_LOCK:
                if was_blocked or had:
                    DRIVE_ACCESS["restoredAt"] = now
                    DRIVE_ACCESS["blockedSince"] = 0.0
                DRIVE_ACCESS["lastKick"] = {"at": now, "source": source, **stuck}
            if was_blocked or had:
                log(f"drive access OK again ({source}) — retrying {stuck['originals']} original(s) and "
                    f"{stuck['parts']} part set(s) waiting for Drive")
            request_delivery(None)
    elif source != "auto":
        log(f"drive access check ({source}): still blocked — {err}")
    return {"ok": ok, "error": err, "kind": kind, "kicked": kicked, "access": drive_access_snapshot()}


def drive_access_loop():
    """Re-check once a minute while Drive is blocked so the backlog goes out minutes after access works."""
    time.sleep(20)
    while True:
        try:
            if _drive_blocked_now():
                with DRIVE_ACCESS_LOCK:
                    last = float(DRIVE_ACCESS.get("lastProbeAt") or 0.0)
                if time.time() - last >= DRIVE_ACCESS_PROBE_SECS:
                    drive_access_recheck("auto")
        except Exception as e:
            log(f"drive access loop: {e}")
        time.sleep(15)


def drive_access_extra(kind):
    """Extra fields for /api/health.driveAccess (banner: exact path, settings link, backlog)."""
    with DRIVE_ACCESS_LOCK:
        da = dict(DRIVE_ACCESS)
    out = {"platform": sys.platform, "lastProbeAt": da.get("lastProbeAt") or None,
           "blockedSince": da.get("blockedSince") or None, "restoredAt": da.get("restoredAt") or None,
           "lastKick": da.get("lastKick"), "stuck": drive_stuck_counts(),
           "probeEverySecs": DRIVE_ACCESS_PROBE_SECS}
    if kind == "fda" or sys.platform == "darwin":
        paths = fda_paths()
        out.update(fdaPath=paths[0], fdaPaths=paths, settingsUrl=FDA_SETTINGS_URL)
    if sys.platform == "darwin" or kind == "fda":
        out["launcher"] = launcher_snapshot()  # v6.60
    return out


def open_fda_settings(reveal=True):
    """macOS: open Privacy & Security → Full Disk Access and show the python to add in Finder."""
    if sys.platform != "darwin":
        return {"ok": False, "error": "Full Disk Access is a macOS setting"}
    opened = []
    try:
        subprocess.Popen(["open", FDA_SETTINGS_URL], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        opened.append("settings")
        if reveal:
            subprocess.Popen(["open", "-R", fda_paths()[0]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            opened.append("finder")
    except OSError as e:
        return {"ok": False, "error": str(e), "opened": opened}
    return {"ok": True, "opened": opened, "fdaPaths": fda_paths(), "settingsUrl": FDA_SETTINGS_URL}


# ─── v6.56: demucs can save without a torchaudio audio backend ───────────────────────────────────
# demucs saves vocals.wav / no_vocals.wav with torchaudio.save. On the Mac torchaudio had no backend
# ("Couldn't find appropriate backend to handle uri …"), newer torchaudio wants TorchCodec. demucs now
# runs through a tiny launcher that keeps torchaudio.save but falls back to soundfile, then to the
# standard-library wave writer (16/24-bit / float WAV) — nothing extra to install.
DEMUCS_SAVE_SHIM = r'''
import sys
def _tar_patch():
    try:
        import torchaudio as _ta
    except Exception:
        return
    _orig = getattr(_ta, "save", None)
    _said = []
    def _wave_write(path, arr, sr, bits, encoding):
        import wave, numpy as np
        a = np.asarray(arr, dtype="float32")
        if a.ndim == 1:
            a = a[None, :]
        a = a.T  # frames x channels
        enc = str(encoding or "").upper()
        if bits == 24:
            v = np.ascontiguousarray((np.clip(a, -1.0, 1.0 - 1.0 / 8388608) * 8388608.0).astype("<i4"))
            raw = v.view("u1").reshape(-1, 4)[:, :3].tobytes()
            width = 3
        else:
            v = np.ascontiguousarray((np.clip(a, -1.0, 1.0 - 1.0 / 32768) * 32768.0).astype("<i2"))
            raw = v.tobytes()
            width = 2
        # (wave can't write float WAV; 16/24-bit PCM is plenty for the instrumental)
        with wave.open(str(path), "wb") as w:
            w.setnchannels(a.shape[1]); w.setsampwidth(width); w.setframerate(int(sr)); w.writeframes(raw)
    def _save(uri, src, sample_rate, *a, **kw):
        err = None
        if _orig is not None:
            try:
                return _orig(uri, src, sample_rate, *a, **kw)
            except Exception as e:
                err = e
        arr = src.detach().cpu().float().numpy() if hasattr(src, "detach") else src
        bits = kw.get("bits_per_sample"); enc = kw.get("encoding")
        try:
            import soundfile as sf
            sub = "PCM_24" if bits == 24 else ("FLOAT" if "FLOAT" in str(enc or "").upper() else "PCM_16")
            sf.write(str(uri), arr.T if getattr(arr, "ndim", 1) == 2 else arr, int(sample_rate), subtype=sub)
            how = "soundfile"
        except Exception as e2:
            if not str(uri).lower().endswith(".wav"):
                raise err or e2
            _wave_write(uri, arr, sample_rate, bits, enc)
            how = "wave"
        if not _said:
            _said.append(1)
            sys.stderr.write("[twitch-recorder] torchaudio could not save (%s) - saved with %s instead\n"
                             % (str(err or "no torchaudio.save").splitlines()[0][:160], how))
    _ta.save = _save
_tar_patch()
from demucs.separate import main as _main
sys.argv = ["demucs"] + sys.argv[1:]
_main()
'''
_DEMUCS_PY_CACHE = {}


def demucs_python(demucs=None):
    """Interpreter that can import demucs (the demucs script's own Python, else this one), or None."""
    demucs = demucs if demucs is not None else which_demucs()
    if not demucs:
        return None
    if demucs == "python -m demucs":
        return sys.executable
    if demucs in _DEMUCS_PY_CACHE:
        return _DEMUCS_PY_CACHE[demucs]
    found = None
    for py in _sl_python_candidates(demucs):
        try:
            r = subprocess.run([py, "-c", "import demucs.separate"], capture_output=True, timeout=120,
                               stdin=subprocess.DEVNULL, **_no_window_kw())
            if r.returncode == 0:
                found = py
                break
        except (OSError, subprocess.TimeoutExpired):
            continue
    _DEMUCS_PY_CACHE[demucs] = found
    return found


def demucs_cmd_base():
    """[python, -c, shim] when demucs' Python is known (saves through a backend fallback), else the CLI."""
    d = which_demucs()
    if not d:
        raise RuntimeError("demucs not installed — pip install demucs (first run downloads models)")
    if os.environ.get("TWITCH_RECORDER_DEMUCS_SHIM", "1") != "0":
        py = demucs_python(d)
        if py:
            return [py, "-c", DEMUCS_SAVE_SHIM]
    return [sys.executable, "-m", "demucs"] if d == "python -m demucs" else [d]


def friendly_demucs_error(tail, where="demucs"):
    """Short, plain message for the page instead of a raw traceback tail."""
    t = str(tail or "").strip()
    low = t.lower()
    if "appropriate backend" in low or "torchcodec" in low or "no audio i/o backend" in low:
        py = demucs_python() or sys.executable
        return (f"Voice removal could not save its audio file (torchaudio has no audio backend on this computer). "
                f"Fix: {py} -m pip install soundfile — then Retry.")
    if "out of memory" in low or "mps backend out of memory" in low:
        return f"{where}: ran out of memory — close other apps and Retry (Settings → voice quality Fast uses less)."
    lines = [ln.strip() for ln in t.splitlines() if ln.strip()]
    last = lines[-1] if lines else "unknown error"
    return f"{where} failed: {last[-300:]}"


def _no_window_kw():
    return {"creationflags": 0x08000000} if os.name == "nt" else {}  # CREATE_NO_WINDOW


# ─── v6.56: Windows helper starts on login and is restarted if it stops ──────────────────────────
# The helper registers itself (no admin needed): a Startup-folder launcher + a per-user Scheduled
# Task every 5 minutes, both starting "<pythonw> twitch-recorder-server.py --watchdog". The watchdog
# (one at a time) checks http://127.0.0.1:8765/api/health every 30 s and starts the helper hidden
# when it has been unreachable twice in a row (backoff up to 5 min if it keeps crashing).
AUTOSTART_TASK = "TwitchRecorderHelperWatchdog"
AUTOSTART_STARTUP_NAME = "Twitch Recorder helper.vbs"
WATCHDOG_LOCK_PORT = int(os.environ.get("TWITCH_RECORDER_WATCHDOG_PORT") or (PORT + 1000))
WATCHDOG_CHECK_SECS = max(5, int(os.environ.get("TWITCH_RECORDER_WATCHDOG_SECS") or 30))
AUTOSTART_STATE = {"enabled": None, "startup": None, "task": None, "watchdog": None, "error": None, "checkedAt": 0.0}


def autostart_enabled():
    if os.environ.get("TWITCH_RECORDER_AUTOSTART", "1") == "0":
        return False
    with PIPELINE_LOCK:
        return PIPELINE.get("autostart", True) is not False


def windowless_python(exe=None):
    exe = exe or sys.executable or "python"
    p = Path(exe)
    if p.name.lower() == "python.exe":
        w = p.with_name("pythonw.exe")
        if w.is_file():
            return str(w)
    return str(exe)


def autostart_launcher_vbs(pyw, script):
    """Startup-folder VBScript: start the watchdog hidden (no console window)."""
    def q(s):
        return '""' + str(s).replace('"', '') + '""'
    return ('\' Twitch Auto-Recorder v6.56: start the helper watchdog at login (made by the helper)\r\n'
            'CreateObject("WScript.Shell").Run "' + q(pyw) + ' ' + q(script) + ' --watchdog", 0, False\r\n')


def autostart_task_cmd(pyw, script):
    tr = f'"{pyw}" "{script}" --watchdog'
    return ["schtasks", "/Create", "/F", "/TN", AUTOSTART_TASK, "/SC", "MINUTE", "/MO", "5", "/TR", tr]


def ensure_windows_autostart(startup_dir=None, run=None, script=None, pyw=None):
    """Idempotent. Returns AUTOSTART_STATE-like dict. Never raises."""
    st = {"enabled": autostart_enabled(), "startup": None, "task": None, "error": None, "checkedAt": time.time()}
    if os.name != "nt" and startup_dir is None:
        st["error"] = "Windows only"
        return st
    if not st["enabled"]:
        return st
    script = str(script or Path(__file__).resolve())
    pyw = pyw or windowless_python()
    run = run or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=60, **_no_window_kw()))
    try:
        sd = Path(startup_dir) if startup_dir else (Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
                                                     / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup")
        sd.mkdir(parents=True, exist_ok=True)
        f = sd / AUTOSTART_STARTUP_NAME
        body = autostart_launcher_vbs(pyw, script)
        if not f.is_file() or f.read_text(encoding="utf-8", errors="replace") != body:
            f.write_text(body, encoding="utf-8")
            log(f"autostart: Startup launcher written → {f}")
        st["startup"] = str(f)
    except Exception as e:
        st["error"] = f"Startup folder: {e}"
    try:
        r = run(autostart_task_cmd(pyw, script))
        st["task"] = AUTOSTART_TASK if getattr(r, "returncode", 1) == 0 else None
        if st["task"] is None:
            st["error"] = (st["error"] + "; " if st["error"] else "") + "Scheduled Task: " + (
                (getattr(r, "stderr", "") or getattr(r, "stdout", "") or "failed").strip()[:200])
    except Exception as e:
        st["error"] = (st["error"] + "; " if st["error"] else "") + f"Scheduled Task: {e}"
    return st


def _helper_alive(timeout=4):
    try:
        with urllib.request.urlopen(f"http://{HOST}:{PORT}/api/health", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def start_watchdog_detached():
    """Start a hidden watchdog next to a running helper (it exits at once if one is already running)."""
    if os.name != "nt" or not autostart_enabled():
        return False
    try:
        subprocess.Popen([windowless_python(), str(Path(__file__).resolve()), "--watchdog"],
                         cwd=str(INSTALL_DIR), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True,
                         creationflags=0x00000008 | 0x00000200 | 0x08000000)  # DETACHED|NEW_GROUP|NO_WINDOW
        return True
    except Exception as e:
        log(f"autostart: could not start watchdog: {e}")
        return False


def watchdog_decide(fails, alive, restarts_recent):
    """(new_fails, start_now, sleep_secs). Two misses in a row → start; back off if it keeps dying."""
    if alive:
        return 0, False, WATCHDOG_CHECK_SECS
    fails += 1
    if fails < 2:
        return fails, False, WATCHDOG_CHECK_SECS
    backoff = min(300, WATCHDOG_CHECK_SECS * (2 ** max(0, restarts_recent - 1))) if restarts_recent else WATCHDOG_CHECK_SECS
    return 0, True, max(WATCHDOG_CHECK_SECS, backoff)


def watchdog_main(max_loops=None, alive_fn=None, start_fn=None, sleep_fn=None):
    """--watchdog: single instance (lock port), restarts the helper when it is unreachable."""
    import socket as _sock
    lock = _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM)
    try:
        lock.bind(("127.0.0.1", WATCHDOG_LOCK_PORT))
        lock.listen(1)
    except OSError:
        return 0  # another watchdog is already running
    alive_fn = alive_fn or _helper_alive
    sleep_fn = sleep_fn or time.sleep
    logf = INSTALL_DIR / "helper.log"

    def _start():
        args = [windowless_python(), str(Path(__file__).resolve())]
        out = open(logf, "ab")
        try:
            subprocess.Popen(args, cwd=str(INSTALL_DIR), stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                             close_fds=True, **({"creationflags": 0x00000008 | 0x00000200 | 0x08000000}
                                                if os.name == "nt" else {}))
        finally:
            out.close()
    log_starts = start_fn is None  # self-test passes its own start_fn: don't touch the real log
    start_fn = start_fn or _start
    fails, starts, loops = 0, [], 0
    try:
        sleep_fn(5)
        while max_loops is None or loops < max_loops:
            loops += 1
            now = time.time()
            starts = [t for t in starts if now - t < 1800]
            fails, go, wait = watchdog_decide(fails, alive_fn(), len(starts))
            if go:
                try:
                    start_fn()
                    starts.append(now)
                    try:
                        if not log_starts:
                            raise OSError("self-test")
                        with open(logf, "a", encoding="utf-8") as fh:
                            fh.write(f"[watchdog {time.strftime('%Y-%m-%d %H:%M:%S')}] helper unreachable — started it again\n")
                    except OSError:
                        pass
                except Exception:
                    pass
            sleep_fn(wait)
    finally:
        lock.close()
    return 0


def autostart_loop():
    """Windows: register login start + watchdog once at start and every 6 h (repairs a deleted entry)."""
    time.sleep(10)
    while True:
        try:
            st = ensure_windows_autostart()
            AUTOSTART_STATE.update(st)
            AUTOSTART_STATE["watchdog"] = start_watchdog_detached()
            if st.get("error") and st.get("enabled"):
                log(f"autostart: {st['error']}")
        except Exception as e:
            AUTOSTART_STATE["error"] = str(e)
        time.sleep(6 * 3600)


def autostart_snapshot():
    if os.name != "nt":
        return None
    return dict(AUTOSTART_STATE, enabled=autostart_enabled())


def _self_test_v656():
    """v6.56: FDA paths + Drive block → recheck → backlog sent once; demucs save fallback; Windows autostart."""
    import tempfile as _tmp
    global REC_DIR, DRIVE_PARTS_DIR, PIPELINE_FILE
    # Fix 1a: exact paths for Full Disk Access (CLT Python 3.9 layout)
    pre = "/Library/Developer/CommandLineTools/Library/Frameworks/Python3.framework/Versions/3.9"
    ps = fda_paths(pre + "/bin/python3.9", pre, exists=lambda p: True)
    assert ps[0].endswith("/Versions/3.9/bin/python3.9") and ps[1].endswith("/Resources/Python.app"), ps
    assert _drive_access_kind("macOS is blocking the helper from Google Drive (Operation not permitted)") == "fda"
    # Fix 1b: blocked Drive → stuck original → access returns → recheck kicks backlog → sent once, no dup
    saved = {k: os.environ.get(k) for k in ("TWITCH_RECORDER_CLOUDSTORAGE", "TWITCH_RECORDER_DRIVE_VOLUMES")}
    prev_g = (REC_DIR, DRIVE_PARTS_DIR, PIPELINE_FILE)
    with PIPELINE_LOCK:
        prev_p = {k: (json.loads(json.dumps(PIPELINE.get(k))) if k in PIPELINE else None)
                  for k in ("deliveries", "originals", "target", "oneCopy")}
    with STATUS_FILE_LOCK:
        prev_sf = dict(STATUS_FILE)
    prev_da = dict(DRIVE_ACCESS)
    real_req = globals()["request_delivery"]
    kicks = []
    try:
        with _tmp.TemporaryDirectory(prefix="tar-656-") as td:
            td = Path(td)
            REC_DIR = td / "rec"
            DRIVE_PARTS_DIR = REC_DIR / "Drive parts"
            PIPELINE_FILE = REC_DIR / ".drive-pipeline.json"
            tgt = td / "CloudStorage" / "GoogleDrive-selftest@example.com" / "My Drive" / "Twitch"
            (tgt / ORIGINALS_SUBDIR).mkdir(parents=True)
            REC_DIR.mkdir(parents=True)
            os.environ["TWITCH_RECORDER_CLOUDSTORAGE"] = str(td / "CloudStorage")
            os.environ["TWITCH_RECORDER_DRIVE_VOLUMES"] = ""
            orig = "selftestfda-Fri-2026-10-23T19-00-00.ogg"
            (REC_DIR / orig).write_bytes(b"f" * 4000)
            with PIPELINE_LOCK:
                PIPELINE["deliveries"] = {}
                PIPELINE["originals"] = {}
                PIPELINE["target"] = os.path.realpath(str(tgt))
            register_original(orig, "selftestfda", "stream")
            globals()["request_delivery"] = lambda base=None: kicks.append(base)
            can_block = hasattr(os, "geteuid") and os.geteuid() != 0
            if can_block:
                os.chmod(tgt / ORIGINALS_SUBDIR, 0o500)
                os.chmod(tgt, 0o500)
                try:
                    snap = deliver_original(orig) or {}
                    assert snap.get("status") == "error" and _drive_access_kind(snap.get("error")) == "fda", snap
                    assert _drive_blocked_now()
                    r = drive_access_recheck("self-test")
                    assert r["ok"] is False and r["kind"] == "fda" and not kicks, r
                    assert drive_access_extra("fda")["stuck"]["originals"] == 1
                finally:
                    os.chmod(tgt, 0o755)
                    os.chmod(tgt / ORIGINALS_SUBDIR, 0o755)
            else:
                _orig_update(orig, status="error", error=drive_permission_message(), lastAttempt=time.time())
            r = drive_access_recheck("self-test")
            assert r["ok"] is True and kicks and r["kicked"]["originals"] == 1, r
            assert not list(tgt.glob(".tar-access-check-*"))  # probe leaves nothing behind
            todo = originals_due({"*"}, time.time())
            assert orig in todo, todo
            for nm in todo:
                deliver_original(nm)
            dest = tgt / ORIGINALS_SUBDIR / orig
            assert dest.is_file() and dest.stat().st_size == 4000
            # a second retry (e.g. the next kick) must not create a second copy
            _orig_update(orig, status="error", error="x")
            deliver_original(orig)
            assert len(list((tgt / ORIGINALS_SUBDIR).iterdir())) == 1, list((tgt / ORIGINALS_SUBDIR).iterdir())
    finally:
        globals()["request_delivery"] = real_req
        REC_DIR, DRIVE_PARTS_DIR, PIPELINE_FILE = prev_g
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        with PIPELINE_LOCK:
            for k, v in prev_p.items():
                if v is None:
                    PIPELINE.pop(k, None)
                else:
                    PIPELINE[k] = v
        with STATUS_FILE_LOCK:
            STATUS_FILE.clear()
            STATUS_FILE.update(prev_sf)
        DRIVE_ACCESS.clear()
        DRIVE_ACCESS.update(prev_da)
    # Fix 2: the demucs launcher saves WAV when torchaudio.save has no backend
    compile(DEMUCS_SAVE_SHIM, "<demucs-shim>", "exec")
    m = friendly_demucs_error("RuntimeError: Couldn't find appropriate backend to handle uri /x/vocals.wav and format None.")
    assert "soundfile" in m and "Traceback" not in m and len(m) < 400, m
    assert friendly_demucs_error("a\nValueError: boom").endswith("ValueError: boom")
    try:
        import numpy as _np  # noqa: F401
        has_np = True
    except ImportError:
        has_np = False
    if has_np:
        with _tmp.TemporaryDirectory(prefix="tar-656d-") as td:
            td = Path(td)
            fake = td / "fake"
            (fake / "torchaudio").mkdir(parents=True)
            (fake / "demucs").mkdir(parents=True)
            (fake / "torchaudio" / "__init__.py").write_text(
                "def save(uri, src, sr, **kw):\n"
                "    raise RuntimeError(\"Couldn't find appropriate backend to handle uri %s and format None.\" % uri)\n")
            (fake / "demucs" / "__init__.py").write_text("")
            (fake / "demucs" / "separate.py").write_text(
                "import sys, numpy as np, torchaudio as ta\n"
                "def main():\n"
                "    out = sys.argv[sys.argv.index('-o') + 1]\n"
                "    a = np.zeros((2, 4410), dtype='float32'); a[0, :100] = 0.5\n"
                "    ta.save(out + '/vocals.wav', a, 44100, bits_per_sample=16)\n"
                "    ta.save(out + '/no_vocals.wav', a, 44100, bits_per_sample=24)\n")
            env = dict(os.environ, PYTHONPATH=str(fake))
            r = subprocess.run([sys.executable, "-c", DEMUCS_SAVE_SHIM, "-o", str(td)], capture_output=True,
                               text=True, env=env, timeout=120)
            assert r.returncode == 0, r.stderr[-800:]
            import wave as _wave
            for nm, w in (("vocals.wav", 2), ("no_vocals.wav", 3)):
                with _wave.open(str(td / nm), "rb") as wf:
                    assert wf.getnchannels() == 2 and wf.getsampwidth() == w and wf.getnframes() == 4410, nm
            assert "saved with" in r.stderr, r.stderr
    # Fix 3: Windows autostart files + watchdog decisions (simulated; no registry / schtasks touched)
    with _tmp.TemporaryDirectory(prefix="tar-656w-") as td:
        calls = []

        class _R:
            returncode = 0
            stdout = "SUCCESS"
            stderr = ""
        st = ensure_windows_autostart(startup_dir=td, run=lambda c: calls.append(c) or _R(),
                                      script=r"C:\Users\x\AppData\Local\TwitchRecorder\twitch-recorder-server.py",
                                      pyw=r"C:\Python312\pythonw.exe")
        body = (Path(td) / AUTOSTART_STARTUP_NAME).read_text(encoding="utf-8")
        assert '--watchdog", 0, False' in body and "pythonw.exe" in body, body
        assert st["task"] == AUTOSTART_TASK and calls and "/SC" in calls[0] and "MINUTE" in calls[0], (st, calls)
        st2 = ensure_windows_autostart(startup_dir=td, run=lambda c: _R(), script="s.py", pyw="p.exe")
        assert st2["startup"]

        class _Bad:
            returncode = 1
            stdout = ""
            stderr = "ERROR: Access is denied."
        st3 = ensure_windows_autostart(startup_dir=td, run=lambda c: _Bad(), script="s.py", pyw="p.exe")
        assert st3["startup"] and st3["task"] is None and "Access is denied" in (st3["error"] or ""), st3
    assert watchdog_decide(0, True, 0) == (0, False, WATCHDOG_CHECK_SECS)
    assert watchdog_decide(0, False, 0)[1] is False  # one miss (e.g. restart in progress) → wait
    f, go, _w = watchdog_decide(1, False, 0)
    assert go and f == 0
    assert watchdog_decide(1, False, 4)[2] > WATCHDOG_CHECK_SECS  # keeps crashing → back off
    started, alive_seq = [], iter([False, False, True, True])
    global WATCHDOG_LOCK_PORT
    prev_port = WATCHDOG_LOCK_PORT
    import socket as _s
    probe = _s.socket()
    probe.bind(("127.0.0.1", 0))
    WATCHDOG_LOCK_PORT = probe.getsockname()[1]
    probe.close()
    try:
        watchdog_main(max_loops=4, alive_fn=lambda: next(alive_seq), start_fn=lambda: started.append(1),
                      sleep_fn=lambda s: None)
        assert started == [1], started
        # second instance while the lock is held exits at once
        hold = _s.socket()
        hold.bind(("127.0.0.1", WATCHDOG_LOCK_PORT))
        hold.listen(1)
        try:
            assert watchdog_main(max_loops=3, alive_fn=lambda: False, start_fn=lambda: started.append(2),
                                 sleep_fn=lambda s: None) == 0 and started == [1]
        finally:
            hold.close()
    finally:
        WATCHDOG_LOCK_PORT = prev_port


def main():
    REC_DIR.mkdir(parents=True, exist_ok=True)
    # v6.68: let macOS download online-only Google Drive folders this helper writes into (no EDEADLK)
    if sys.platform == "darwin":
        try:
            ok = mac_enable_dataless_materialization()
            m = drive_materialize_snapshot()
            log("mac online-only Drive folders: " + ("helper may download them (policy ON, was "
                f"{m.get('before')})" if ok else f"not changed — {m.get('error')}"))
        except Exception as e:
            log(f"mac online-only Drive policy failed: {e}")
    # v6.29: clear orphan music-only-* temp dirs left by mid-demucs crashes
    try:
        cleanup_orphan_temps(reason="startup")
    except Exception as e:
        log(f"orphan cleanup startup failed: {e}")
    threading.Thread(target=reaper_loop, daemon=True).start()
    # v6.36: after-stream Drive delivery state + periodic "Waiting for Drive" retry
    _pipeline_load()
    # v6.37: free leftover local Drive parts for deliveries already sent (v6.36 leftovers)
    try:
        clear_sent_local_drive_parts_backfill()
    except Exception as e:
        log(f"drive parts sent-backfill failed: {e}")
    # v6.39: sweep stale Drive .partial-* under Auto-send target (+ Originals/)
    try:
        maybe_cleanup_drive_target_partials(reason="startup")
    except Exception as e:
        log(f"drive target partial cleanup startup failed: {e}")
    threading.Thread(target=delivery_loop, daemon=True, name="drive-delivery").start()
    request_delivery(None)
    # v6.53: recordings a crash / reboot / power loss cut off → join the next session or finalize
    try:
        if load_orphan_sessions():
            threading.Thread(target=orphan_recovery_loop, daemon=True, name="orphan-recovery").start()
    except Exception as e:
        log(f"recover load failed: {e}")

    # v6.79: streams nobody sent music parts for → make them here (safety net across computers)
    if missing_parts_enabled():
        threading.Thread(target=missing_parts_loop, daemon=True, name="missing-parts").start()

    # v6.80: voice removals that failed only for a missing ffprobe → try them again once
    threading.Thread(target=_ffprobe_retry_later, daemon=True, name="ffprobe-retry").start()

    # v6.44: re-queue voice-removal/split jobs a crash/reboot/restart interrupted
    def _resume_later():
        time.sleep(PIPELINE_RESUME_DELAY_SECS)
        try:
            resume_pending_pipeline_jobs()
        except Exception as e:
            log(f"pipeline resume failed: {e}")
    threading.Thread(target=_resume_later, daemon=True, name="pipeline-resume").start()
    threading.Thread(target=meter_loop, daemon=True, name="meter").start()
    # v6.40: keep the computer from sleeping while recording / removing voice / sending to Drive
    threading.Thread(target=keep_awake_loop, daemon=True, name="keep-awake").start()
    # v6.41: write <Drive target>/Recorder status/<computer>.txt + .json every few minutes
    threading.Thread(target=status_file_loop, daemon=True, name="status-file").start()
    # v6.49: keep watching armed streamers when the recorder page is closed
    try:
        solo_watch_load()
    except Exception as e:
        log(f"solo watch load failed: {e}")
    threading.Thread(target=solo_watch_loop, daemon=True, name="solo-watch").start()
    httpd = http.server.ThreadingHTTPServer((HOST, PORT), Handler)
    # v6.43: unattended GitHub update check (~2 min after start, then every ~3 h; installs when idle)
    threading.Thread(target=auto_update_loop, daemon=True, name="auto-update").start()
    # v6.55: keep streamlink current (PyPI check a few min after start, then every ~12 h; upgrades when idle)
    threading.Thread(target=streamlink_update_loop, daemon=True, name="streamlink-update").start()
    # v6.66: no ffmpeg → set up a checksum-verified portable copy when idle (Windows / Linux)
    threading.Thread(target=ffmpeg_setup_loop, daemon=True, name="ffmpeg-setup").start()
    # v6.56: re-check a blocked Drive every minute and send the backlog once access works
    threading.Thread(target=drive_access_loop, daemon=True, name="drive-access").start()
    launcher_startup_repair()  # v6.60: LaunchAgent → real python, not the /usr/bin/python3 shim
    # v6.56: Windows — start on login + watchdog that restarts the helper if it stops
    if os.name == "nt":
        threading.Thread(target=autostart_loop, daemon=True, name="autostart").start()
        # v6.58: wake the PC from sleep before armed streamers' usual go-live times
        threading.Thread(target=wake_schedule_loop, daemon=True, name="wake-schedule").start()
    sl = which_streamlink()
    ff = which_ffmpeg()
    html_path = HERE / HTML_NAME
    log(f"helper v{HELPER_VERSION} listening on http://{HOST}:{PORT}/  (localhost only)")
    log(f"recordings dir: {REC_DIR}")
    log(f"streamlink: {sl or 'NOT FOUND — ' + sl_install_hint()}")
    log(f"ffmpeg: {ff or 'not found (will write .ts; seamless join needs ffmpeg)'}"
        + (" [helper's own copy]" if ff and ff != which_ffmpeg_system() else "")
        + ("" if ff or FF_PRIVATE_ENV_OFF or not ff_platform() else
           f" — the helper sets up its own portable ffmpeg when idle (~{int(FF_SETUP_FIRST_SECS)}s)"))
    log(f"seamless: {'ready' if ff else 'unavailable (install ffmpeg)'}")
    dm = which_demucs()
    log(f"demucs: {dm or 'NOT FOUND — pip install demucs (Music only)'}")
    try:
        _droots = detect_drive_roots()
        log("google drive: " + (", ".join(r["path"] for r in _droots) if _droots else "Drive for Desktop not found (paste-a-link still works)"))
    except Exception as e:
        log(f"google drive detect failed: {e}")
    _ka = keep_awake_method()
    log("keep awake: " + (f"{_ka} (while recording / removing voice / sending to Drive)" if _ka else "unavailable on this computer"))
    log(f"html: {html_path if html_path.is_file() else 'MISSING — ' + HTML_NAME + ' not next to this script'}")
    if AUTO_UPDATE_ENV_OFF:
        log("auto-update: disabled by TWITCH_RECORDER_AUTO_UPDATE=0")
    else:
        log(f"auto-update: {'on' if auto_update_enabled() else 'OFF (Settings; still checks GitHub, Install update on the page)'} — first GitHub check in "
            f"{int(AUTO_UPDATE_FIRST_SECS)}s, then every {AUTO_UPDATE_EVERY_SECS / 3600:g} h; installs only when idle and auto-update is on")
    if SL_UPDATE_ENV_OFF:
        log("streamlink update: disabled by TWITCH_RECORDER_STREAMLINK_UPDATE=0 (version still reported)")
    else:
        log(f"streamlink update: {'on' if streamlink_update_enabled() else 'OFF (Settings)'} — PyPI check in "
            f"{int(SL_UPDATE_FIRST_SECS)}s, then every {SL_UPDATE_EVERY_SECS / 3600:g} h; upgrades pip installs only when idle")
    sw = solo_watch_snapshot()
    if SOLO_WATCH_SECS <= 0:
        log("solo watch: disabled by TWITCH_RECORDER_SOLO_WATCH_SECS=0")
    else:
        log(f"solo watch: {'on' if sw.get('enabled') else 'OFF'} — when the page is closed, check armed "
            f"streamers every {int(SOLO_WATCH_SECS)}s"
            + (f" (persisted: {', '.join(sw.get('users') or [])})" if sw.get("users") else " (no armed list yet)"))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log("shutting down…")
        with LOCK:
            stop_all_locked()
        keep_awake_release()
        httpd.server_close()
        log("bye")


if __name__ == "__main__":
    _harden_stdio()  # v6.51: Windows cp1252 output can't make log lines raise
    if "--self-test" in sys.argv[1:]:  # v6.43: used by apply_update before swapping in a download
        sys.exit(self_test())
    if "--watchdog" in sys.argv[1:]:  # v6.56: Windows login start / crash restart
        sys.exit(watchdog_main())
    if "--wake" in sys.argv[1:]:  # v6.58: run by the wake-for-stream Scheduled Task
        sys.exit(wake_main())
    main()
