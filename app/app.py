"""AirCast TV: a simple movie player for the TV.

Finds the videos on this computer, plays them on the AirPlay TV through mirror.py, and remembers
where each one was stopped. The window is Microsoft Edge in app mode pointed at a local page;
closing the window stops the movie and quits.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import plistlib
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

import appsetup  # noqa: E402
from version import VERSION  # noqa: E402

FROZEN = appsetup.FROZEN
APP = Path(__file__).resolve().parent
HOME = Path.home()
if FROZEN:  # packaged exe: code and page inside the bundle, everything else in %LOCALAPPDATA%\AirCast
    UI = Path(sys._MEIPASS) / "ui"  # noqa: SLF001
    STATE = appsetup.LOCAL / "AirCast"
    AIRCAST = STATE
    DATA = STATE / "data"
else:     # developer copy: run from the source folder
    AIRCAST = APP.parent
    UI = APP / "ui"
    STATE = AIRCAST
    DATA = APP / "data"
STATE.mkdir(parents=True, exist_ok=True)
os.environ["AIRCAST_HOME"] = str(STATE)
CONFIG = STATE / "config.json"
THUMBS = DATA / "thumbs"
SUBS = DATA / "subs"
UNPACK_TO = HOME / "Videos"
def known_folder(guid: str, fallback: Path) -> Path:
    """Where Windows really keeps a folder like Downloads (it may have been moved to OneDrive or another drive)."""
    if os.name != "nt":
        return fallback
    try:
        import ctypes  # noqa: PLC0415
        import uuid  # noqa: PLC0415
        from ctypes import wintypes  # noqa: PLC0415

        class GUID(ctypes.Structure):
            _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                        ("Data4", ctypes.c_ubyte * 8)]
        u = uuid.UUID(guid)
        g = GUID(u.fields[0], u.fields[1], u.fields[2], (ctypes.c_ubyte * 8)(*u.bytes[8:]))
        out = ctypes.c_wchar_p()
        if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(out)) == 0:
            p = Path(out.value)
            ctypes.windll.ole32.CoTaskMemFree(out)
            return p
    except Exception:  # noqa: BLE001
        pass
    return fallback


def search_roots() -> list[tuple[Path, int]]:
    roots = [(known_folder("374DE290-123F-4565-9164-39C4925E467B", HOME / "Downloads"), 3),
             (known_folder("18989B1D-99B5-455B-841C-AB7C74E4DDFC", HOME / "Videos"), 4),
             (known_folder("B4BFCC3A-DB2C-424C-B029-7FE99A87C641", HOME / "Desktop"), 2),
             (HOME / "Downloads", 3), (HOME / "Videos", 4), (HOME / "Movies", 3)]
    seen, out = set(), []
    for p, depth in roots:
        key = str(p).lower()
        if key not in seen and p.is_dir():
            seen.add(key)
            out.append((p, depth))
    return out


CLOUD_ONLY = 0x00400000 | 0x00001000  # RECALL_ON_DATA_ACCESS | OFFLINE: an online-only OneDrive file


def is_cloud_only(p: Path) -> bool:
    try:
        return bool(getattr(p.stat(), "st_file_attributes", 0) & CLOUD_ONLY)
    except OSError:
        return True
VIDEO_EXT = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".webm", ".ts", ".wmv"}
MIN_SIZE = 40 * 1024 * 1024  # skip clips and samples
SKIP_DIRS = {"node_modules", "$recycle.bin", "captures", "screen recordings", "screenshots"}  # Game Bar / Snipping Tool
PORT = int(os.environ.get("AIRCAST_PORT") or 8767)
OFFLINE = os.environ.get("AIRCAST_OFFLINE") == "1"  # testing: never touch the TV
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
QUALITY_STEPS = [("7M", "1920x1080", "Full picture"), ("4M", "1920x1080", "Lighter picture"), ("2500k", "1280x720", "Low picture")]

for d in (DATA, THUMBS, SUBS):
    d.mkdir(parents=True, exist_ok=True)
logging.basicConfig(filename=DATA / "app.log", level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("aircast")


# ---------------------------------------------------------------- small helpers

def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return default


def save_json(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def find_ffmpeg() -> str:
    local = STATE / "ffmpeg" / "ffmpeg.exe"
    if local.exists() and (STATE / "ffmpeg" / "ffprobe.exe").exists():
        return str(local)
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    base = Path(os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages"))
    for root, _dirs, files in os.walk(base):
        if "ffmpeg.exe" in files:
            return os.path.join(root, "ffmpeg.exe")
    raise RuntimeError("ffmpeg isn't installed on this computer.")


FFMPEG = None


def ffmpeg() -> str:
    global FFMPEG
    if FFMPEG is None:
        FFMPEG = find_ffmpeg()
    return FFMPEG


def ffprobe() -> str:
    return str(Path(ffmpeg()).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe"))


def clock(sec: float) -> str:
    sec = max(0, int(sec))
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def _zip_source(z: Path, m: zipfile.ZipInfo) -> str | None:
    """An ffmpeg 'subfile' URL for a video stored uncompressed inside a zip."""
    if m.compress_type != zipfile.ZIP_STORED:
        return None
    try:
        import struct  # noqa: PLC0415
        with open(z, "rb") as f:
            f.seek(m.header_offset)
            h = f.read(30)
        n, e = struct.unpack("<HH", h[26:30])
        off = m.header_offset + 30 + n + e
        return f"subfile,,start,{off},end,{off + m.file_size},,:{z}"
    except Exception:  # noqa: BLE001
        return None


def item_id(key: str) -> str:
    return hashlib.sha1(key.encode("utf-8", "replace")).hexdigest()[:12]


QUALITY = re.compile(r"\b(2160p|1080p|720p|480p|4k|uhd|web[- ]?dl|web[- ]?rip|webrip|blu[- ]?ray|brrip|bdrip|"
                     r"hdrip|dvdrip|x264|x265|h264|h265|hevc|10bit|hdr|dv|aac|ddp?5|complete)\b|\[|\(", re.I)


def parse_name(stem: str) -> dict:
    s = re.sub(r"[._]+", " ", stem).strip()
    m = re.search(r"\bS(\d{1,2})\s?E(\d{1,3})\b", s, re.I)
    if m:
        show = s[:m.start()].strip(" -")
        return {"title": show or s, "show": show or s, "season": int(m.group(1)), "episode": int(m.group(2))}
    y = re.search(r"\b(19[3-9]\d|20[0-4]\d)\b", s)
    if y and y.start() > 0:
        return {"title": s[:y.start()].strip(" -("), "year": int(y.group(1))}
    q = QUALITY.search(s)
    return {"title": (s[:q.start()] if q and q.start() > 0 else s).strip(" -")}


# ---------------------------------------------------------------- library

class Library:
    def __init__(self):
        self.meta = load_json(DATA / "meta.json", {})
        self.progress = load_json(DATA / "progress.json", {})
        self.extra = load_json(DATA / "extra.json", [])
        self.items: dict[str, dict] = {}
        self.lock = threading.RLock()
        self.scanning = False

    # -- scanning
    def scan(self) -> None:
        with self.lock:
            if self.scanning:
                return
            self.scanning = True
        try:
            found: dict[str, dict] = {}
            files = [Path(p) for p in self.extra if Path(p).exists()]
            roots = search_roots()
            log.info("scanning %s", ", ".join(str(r) for r, _ in roots))
            for root, depth in roots:
                files += self._walk(root, depth)
            seen_files: set[str] = set()
            for f in files:
                if str(f).lower() in seen_files:
                    continue
                seen_files.add(str(f).lower())
                if f.suffix.lower() == ".zip":
                    for it in self._zip_items(f):
                        found[it["id"]] = it
                elif f.suffix.lower() in VIDEO_EXT:
                    it = self._file_item(f)
                    if it:
                        found[it["id"]] = it
            # an unpacked episode replaces its zipped copy
            unpacked = {(i.get("show"), i.get("season"), i.get("episode")) for i in found.values()
                        if i["kind"] == "file" and i.get("episode")}
            found = {k: v for k, v in found.items() if not (v["kind"] == "zip" and
                     (v.get("show"), v.get("season"), v.get("episode")) in unpacked)}
            with self.lock:
                self.items = found
            save_json(DATA / "meta.json", self.meta)
        finally:
            self.scanning = False
        threading.Thread(target=self._make_thumbs, daemon=True).start()

    def _walk(self, root: Path, depth: int) -> list[Path]:
        out: list[Path] = []
        if not root.exists():
            return out
        base = len(root.parts)
        for dirpath, dirnames, filenames in os.walk(root):
            if len(Path(dirpath).parts) - base >= depth:
                dirnames[:] = []
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and d.lower() not in SKIP_DIRS]
            for n in filenames:
                p = Path(dirpath) / n
                if (p.suffix.lower() in VIDEO_EXT or p.suffix.lower() == ".zip") and not is_cloud_only(p):
                    out.append(p)  # (an online-only OneDrive file would start a big download just to look at it)
        return out

    def _file_item(self, f: Path) -> dict | None:
        try:
            st = f.stat()
        except OSError:
            return None
        if st.st_size < MIN_SIZE:
            return None
        key = str(f)
        info = self._probe(key, str(f), f"{st.st_size}:{int(st.st_mtime)}")
        if info is None:
            return None
        it = {"id": item_id(key), "key": key, "kind": "file", "path": key, "size": st.st_size, **parse_name(f.stem), **info}
        return it

    def _zip_items(self, z: Path) -> list[dict]:
        try:
            with zipfile.ZipFile(z) as zf:
                members = [m for m in zf.infolist() if Path(m.filename).suffix.lower() in VIDEO_EXT and m.file_size >= MIN_SIZE]
        except Exception:  # noqa: BLE001
            return []
        out = []
        st = z.stat()
        stored = sum(1 for m in members if m.compress_type == zipfile.ZIP_STORED)
        log.info("zip %s: %d videos, %d readable in place%s", z.name, len(members), stored,
                 "" if stored == len(members) else " (the rest are compressed and get unpacked on first play)")
        for m in members:
            key = f"{z}::{m.filename}"
            it = {"id": item_id(key), "key": key, "kind": "zip", "zip": str(z), "member": m.filename,
                  "size": m.file_size, "duration": 0, **parse_name(Path(m.filename).stem)}
            src = _zip_source(z, m)
            if src:  # stored (not compressed): ffmpeg can read it in place for a still and the running time
                it["src"] = src
                info = self._probe(key, src, f"{st.st_size}:{int(st.st_mtime)}")
                if info:
                    it.update(info)
            out.append(it)
        return out

    def _probe(self, key: str, src: str, stamp: str) -> dict | None:
        cached = self.meta.get(key)
        if cached and cached.get("stamp") == stamp:
            return cached["info"]
        try:
            ffprobe()
        except Exception:  # noqa: BLE001  no video tools yet: list it anyway, details come later
            return {"duration": 0, "audio": [], "subs": [], "hdr": False, "height": 0}
        try:
            out = subprocess.run([ffprobe(), "-v", "error", "-show_entries",
                                  "format=duration:stream=index,codec_type,codec_name,channels,width,height,color_transfer:stream_tags=language,title",
                                  "-of", "json", "--", src], capture_output=True, text=True, timeout=30,
                                 creationflags=NO_WINDOW).stdout
            j = json.loads(out)
        except Exception as e:  # noqa: BLE001
            log.warning("couldn't read %s: %s", src, e)
            return None
        streams = j.get("streams", [])
        video = next((s for s in streams if s.get("codec_type") == "video"), None)
        if not video:
            return None
        audio = [{"lang": (s.get("tags") or {}).get("language", ""), "channels": s.get("channels", 2)}
                 for s in streams if s.get("codec_type") == "audio"]
        subs = [{"lang": (s.get("tags") or {}).get("language", ""), "title": (s.get("tags") or {}).get("title", ""),
                 "text": s.get("codec_name") in ("subrip", "ass", "ssa", "mov_text", "webvtt", "text")}
                for s in streams if s.get("codec_type") == "subtitle"]
        info = {"duration": float(j.get("format", {}).get("duration") or 0), "audio": audio, "subs": subs,
                "hdr": video.get("color_transfer") in ("smpte2084", "arib-std-b67"),
                "height": video.get("height") or 0}
        self.meta[key] = {"stamp": stamp, "info": info}
        return info

    def _make_thumbs(self) -> None:
        with self.lock:
            if getattr(self, "_thumbing", False):
                return
            self._thumbing = True
        try:
            self._make_thumbs_inner()
        finally:
            self._thumbing = False

    def _make_thumbs_inner(self) -> None:
        for it in list(self.items.values()):
            src = it.get("path") or it.get("src")
            if not src:
                continue
            out = THUMBS / f"{it['id']}.jpg"
            if out.exists():
                continue
            at = max(30.0, it.get("duration", 0) * 0.12)
            if it.get("hdr"):
                vf = ("zscale=w=640:h=-2,zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=hable:desat=0,"
                      "zscale=t=bt709:m=bt709:r=tv,format=yuvj420p")
            else:
                vf = "scale=640:-2"
            t0 = time.time()
            try:
                r = subprocess.run([ffmpeg(), "-hide_banner", "-loglevel", "error", "-ss", str(at), "-i", src,
                                    "-frames:v", "1", "-vf", vf, "-q:v", "4", "-y", str(out)], timeout=180,
                                   capture_output=True, text=True, errors="replace", creationflags=NO_WINDOW)
                if not out.exists():
                    log.warning("no still for %s (ffmpeg exit %s): %s", it.get("title"), r.returncode, r.stderr.strip()[-400:])
                    if it.get("hdr"):  # retry without HDR tone-mapping, plain scale
                        subprocess.run([ffmpeg(), "-hide_banner", "-loglevel", "error", "-ss", str(at), "-i", src,
                                        "-frames:v", "1", "-vf", "scale=640:-2,format=yuvj420p", "-q:v", "4", "-y",
                                        str(out)], timeout=180, capture_output=True, creationflags=NO_WINDOW)
                else:
                    log.info("still for %s took %.1fs", it.get("title"), time.time() - t0)
            except Exception as e:  # noqa: BLE001
                log.warning("thumbnail failed for %s: %s", it.get("title"), e)

    # -- progress
    def set_progress(self, it: dict, pos: float, done: bool = False) -> None:
        dur = it.get("duration") or 0
        if dur and pos > dur - 120:
            done = True
        with self.lock:
            self.progress[it["key"]] = {"pos": 0 if done else round(pos, 1), "done": done, "at": time.time()}
            save_json(DATA / "progress.json", self.progress)

    def view(self) -> list[dict]:
        with self.lock:
            items = [dict(i) for i in self.items.values()]
        for i in items:
            p = self.progress.get(i["key"], {})
            i["pos"] = p.get("pos", 0)
            i["done"] = p.get("done", False)
            i["watched_at"] = p.get("at", 0)
            i["thumb"] = f"/thumbs/{i['id']}.jpg" if (THUMBS / f"{i['id']}.jpg").exists() else None
            i.pop("key", None)
            i.pop("src", None)
        return items

    def get(self, iid: str) -> dict | None:
        with self.lock:
            it = self.items.get(iid)
            return dict(it) if it else None

    def next_episode(self, it: dict) -> dict | None:
        if not it.get("episode"):
            return None
        with self.lock:
            same = [i for i in self.items.values() if i.get("show", "").lower() == it.get("show", "").lower()
                    and i.get("episode")]
        later = sorted((i for i in same if (i["season"], i["episode"]) > (it["season"], it["episode"])),
                       key=lambda i: (i["season"], i["episode"]))
        return dict(later[0]) if later else None

    def add_file(self, path: str) -> dict | None:
        p = Path(path)
        if str(p) not in self.extra:
            self.extra.append(str(p))
            save_json(DATA / "extra.json", self.extra)
        if p.suffix.lower() == ".zip":
            zitems = self._zip_items(p)
            log.info("opened zip %s: %d videos", p, len(zitems))
            if not zitems:
                return None
            with self.lock:
                for z in zitems:
                    self.items[z["id"]] = z
            save_json(DATA / "meta.json", self.meta)
            threading.Thread(target=self._make_thumbs, daemon=True).start()
            first = sorted(zitems, key=lambda i: (i.get("season") or 0, i.get("episode") or 0, i.get("title", "")))[0]
            return first
        it = self._file_item(p) if p.suffix.lower() in VIDEO_EXT else None
        if it:
            with self.lock:
                self.items[it["id"]] = it
            save_json(DATA / "meta.json", self.meta)
            threading.Thread(target=self._make_thumbs, daemon=True).start()
        return it


# ---------------------------------------------------------------- TV

class TV:
    def __init__(self):
        cfg = load_json(CONFIG, {})
        self.ip = cfg.get("default_tv") or cfg.get("tv") or ""  # empty until a TV is paired
        self.name = cfg.get("tv_name") or "TV"
        self.online: bool | None = None
        self.checked = 0.0
        self.fails = 0

    def check(self) -> None:
        if not self.ip:
            self.online, self.checked = None, time.time()
            return
        try:
            req = urllib.request.Request(f"http://{self.ip}:7000/info", headers={"User-Agent": "AirPlay/770.8.1"})
            d = plistlib.loads(urllib.request.urlopen(req, timeout=3).read())
            self.name = d.get("name") or self.name
            self.online, self.fails = True, 0
        except Exception:  # noqa: BLE001
            self.fails = getattr(self, "fails", 0) + 1
            if self.fails >= 2 or self.online is None:
                self.online = False if self.fails >= 2 else None
        self.checked = time.time() - (15 if self.fails == 1 else 0)  # retry a failure sooner
        if self.fails == 2 or (self.fails and self.fails % 15 == 0):
            self.relocate()

    def relocate(self) -> None:
        """The TV may have a new address (routers hand them out again after a restart): find it by name."""
        try:
            if os.name == "nt":
                asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
            aircast = _aircast()
            creds = aircast._load(aircast.CREDS_FILE)
            confs = asyncio.run(aircast.scan_all(5))
        except Exception as e:  # noqa: BLE001
            log.warning("relocate failed: %s", e)
            return
        old = self.ip
        for c in confs:
            entry = creds.get(c.identifier)
            if entry and (entry.get("address") == old or entry.get("name") == self.name) and str(c.address) != old:
                new = str(c.address)
                log.info("TV %s moved from %s to %s", c.name, old, new)
                entry["address"] = new
                aircast._save(aircast.CREDS_FILE, creds)
                cfg = load_json(CONFIG, {})
                cfg["default_tv"] = new
                save_json(CONFIG, cfg)
                self.ip, self.name = new, c.name
                self.fails, self.checked = 0, 0
                return


# ---------------------------------------------------------------- player

class Player:
    """Runs mirror.py for the chosen video and turns its output into a simple state."""

    def __init__(self, lib: Library, tv: TV):
        self.lib, self.tv = lib, tv
        self.lock = threading.RLock()
        self.proc: subprocess.Popen | None = None
        self.phase = "idle"   # idle, unpacking, preparing, connecting, playing, paused, ended, screen, error
        self.item: dict | None = None
        self.pos = 0.0
        self.start = 0.0
        self.message = ""
        self.percent = 0
        self.jump_to: float | None = None
        self._jump_timer: threading.Timer | None = None
        self._expect_exit = False
        self._gen = 0
        self.settings = load_json(DATA / "settings.json", {"subtitles": False})
        self.quality = 0
        self.spawn_lock = threading.Lock()
        self.standby_lock = threading.Lock()
        self.standby: dict | None = None
        self.checked_outside = False

    # -- public actions
    def play(self, iid: str, start: float | None = None, keep_quality: bool = False) -> None:
        if not keep_quality and (not self.item or self.item.get("id") != iid):
            self.quality = 0  # a new video gets a fresh try at full quality
        if not self.tv.ip:
            raise ValueError("Set up the TV first: press Pair at the top right.")
        it = self.lib.get(iid)
        if not it:
            raise ValueError("That video isn't on this computer any more.")
        if start is None:
            p = self.lib.progress.get(it["key"], {})
            start = max(0.0, p.get("pos", 0) - 5) if not p.get("done") else 0.0
        self._stop_proc()
        with self.lock:
            self._gen += 1
            gen = self._gen
            msg = self.message if keep_quality and "network" in self.message else ""
            self.item, self.start, self.pos, self.message, self.jump_to = it, start, start, msg, None
            self.phase = "preparing"
        threading.Thread(target=self._launch, args=(gen,), daemon=True).start()

    def pause(self) -> None:
        if self.phase in ("playing", "connecting"):
            self._remember()
            self._stop_proc()
            self.phase = "paused"
            self.message = f"Paused at {clock(self.pos)}"

    def resume(self) -> None:
        if self.item and self.phase in ("paused", "error", "ended"):
            self.play(self.item["id"], max(0.0, self.pos - 3), True)

    def stop(self) -> None:
        if self.item and self.phase in ("playing", "paused", "connecting"):
            self._remember()
        self._stop_proc()
        with self.lock:
            self._gen += 1
            self.phase, self.item, self.message, self.jump_to = "idle", None, "", None

    def nudge(self, delta: float) -> None:
        base = self.jump_to if self.jump_to is not None else self.pos
        self.seek(base + delta)

    def seek(self, to: float) -> None:
        if not self.item:
            return
        dur = self.item.get("duration") or 0
        to = max(0.0, min(to, dur - 5 if dur else to))
        self.jump_to = to
        if self._jump_timer:
            self._jump_timer.cancel()
        # wait a moment so several presses become one jump
        self._jump_timer = threading.Timer(1.1, self._do_jump)
        self._jump_timer.start()

    def screen(self) -> None:
        if not self.tv.ip:
            raise ValueError("Set up the TV first: press Pair at the top right.")
        self._stop_proc()
        with self.lock:
            self._gen += 1
            self.item, self.phase, self.message = None, "connecting", ""
        self._spawn([], self._gen, screen=True)

    def set_subtitles(self, on: bool) -> None:
        self.settings["subtitles"] = bool(on)
        save_json(DATA / "settings.json", self.settings)
        if self.item and self.phase in ("playing", "connecting"):
            self.play(self.item["id"], max(0.0, self.pos - 2), True)

    def state(self) -> dict:
        it = self.item
        nxt = self.lib.next_episode(it) if it and self.phase == "ended" else None
        return {"phase": self.phase, "pos": self.pos, "jump_to": self.jump_to, "message": self.message,
                "percent": self.percent, "settings": self.settings, "quality": QUALITY_STEPS[self.quality][2],
                "quality_level": self.quality,
                "item": _public(it), "next": _public(nxt),
                "tv": {"name": self.tv.name, "online": self.tv.online, "configured": bool(self.tv.ip)}}

    # -- internals
    def _do_jump(self) -> None:
        if self.item and self.jump_to is not None:
            self.play(self.item["id"], self.jump_to, True)

    def _remember(self) -> None:
        if self.item:
            self.lib.set_progress(self.item, self.pos)

    def _launch(self, gen: int) -> None:
        it = self.item
        try:
            if it["kind"] == "zip" and not it.get("src"):  # compressed zip: has to be unpacked first
                it = self._unpack(it, gen)
                if gen != self._gen:
                    return
            rate, size, _ = QUALITY_STEPS[self.quality]
            args = ["--file", it.get("path") or it["src"], "--start", f"{self.start:.2f}", "--bitrate", rate, "--size", size]
            audio = it.get("audio") or []
            if not audio:
                args += ["--audio-track", "-1"]
            else:
                eng = next((n for n, a in enumerate(audio) if a.get("lang", "").lower() in ("eng", "en")), 0)
                args += ["--audio-track", str(eng)]
            if self.settings.get("subtitles"):
                srt = self._subtitles(it, gen)
                if srt:
                    args += ["--subs", srt]
            if gen != self._gen:
                return
            self.phase = "connecting"
            self._spawn(args, gen)
        except Exception as e:  # noqa: BLE001
            log.exception("launch failed")
            if gen == self._gen:
                self.phase, self.message = "error", str(e) or "Something went wrong starting the video."

    def _unpack(self, it: dict, gen: int) -> dict:
        self.phase, self.percent = "unpacking", 0
        name = parse_name(Path(it["zip"]).stem)
        folder = UNPACK_TO / re.sub(r'[<>:"/\\|?*]', "", (name.get("show") or name["title"]) +
                                    (f" Season {name['season']}" if name.get("season") else "")).strip()
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / Path(it["member"]).name
        free = shutil.disk_usage(folder).free
        if free < it["size"] + 2 * 1024 ** 3:
            raise RuntimeError("There isn't enough free space on the computer to unpack this episode.")
        if not dest.exists() or dest.stat().st_size != it["size"]:
            part = dest.with_suffix(dest.suffix + ".part")
            with zipfile.ZipFile(it["zip"]) as zf, zf.open(it["member"]) as src, open(part, "wb") as out:
                done = 0
                while True:
                    if gen != self._gen:
                        out.close()
                        part.unlink(missing_ok=True)
                        return it
                    chunk = src.read(4 * 1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    done += len(chunk)
                    self.percent = int(done * 100 / max(1, it["size"]))
            os.replace(part, dest)
        new = self.lib.add_file(str(dest))
        if not new:
            raise RuntimeError("The unpacked file couldn't be read.")
        # carry the resume point over from the zipped copy
        old = self.lib.progress.pop(it["key"], None)
        if old:
            self.lib.progress[new["key"]] = old
        self.lib.extra.remove(str(dest)) if str(dest) in self.lib.extra and str(folder).startswith(str(UNPACK_TO)) else None
        save_json(DATA / "extra.json", self.lib.extra)
        with self.lib.lock:
            self.lib.items.pop(it["id"], None)
        self.item = new
        return new

    def _subtitles(self, it: dict, gen: int) -> str | None:
        subs = it.get("subs") or []
        text = [n for n, s in enumerate(subs) if s.get("text")]
        if not text:
            self.message = "This video has no subtitles."
            return None
        # prefer plain English over the hearing-impaired (SDH) track
        eng = [n for n in text if subs[n].get("lang", "").lower() in ("eng", "en")] or text
        plain = [n for n in eng if not re.search(r"sdh|hearing|forced", subs[n].get("title", ""), re.I)]
        n = (plain or eng)[0]
        out = SUBS / f"{it['id']}_{n}.srt"
        if not out.exists():
            self.phase = "preparing"
            self.message = "Getting the subtitles ready"
            subprocess.run([ffmpeg(), "-hide_banner", "-loglevel", "error", "-i", it.get("path") or it["src"], "-map", f"0:s:{n}",
                            "-c:s", "srt", "-y", str(out)], timeout=300, creationflags=NO_WINDOW)
            self.message = ""
        return str(out) if out.exists() and out.stat().st_size > 0 else None

    def _python(self) -> str:
        exe = sys.executable
        if exe.lower().endswith("pythonw.exe") and Path(exe[:-5] + ".exe").exists():
            exe = exe[:-5] + ".exe"
        return exe

    def _base_cmd(self) -> list[str]:
        tail = ["--tv", self.tv.ip, "--control", "--progress", "-v"]
        if FROZEN:
            return [str(appsetup.SELF_EXE), "--mirror", *tail]
        return [self._python(), "-u", str(AIRCAST / "mirror.py"), *tail]

    def warm_up(self) -> None:
        """Keep one mirror.py loaded and waiting, so pressing Play starts in a second or two."""
        if not self.tv.ip:
            return
        with self.standby_lock:
            sb = self.standby
            if sb and sb["proc"].poll() is None and sb["ip"] == self.tv.ip:
                return
            if sb:
                _kill(sb["proc"])
            proc = subprocess.Popen(self._base_cmd() + ["--standby"], cwd=str(AIRCAST), stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                    errors="replace", creationflags=NO_WINDOW)
            sb = {"proc": proc, "ip": self.tv.ip, "ready": threading.Event()}
            self.standby = sb

        def wait_ready():
            for line in proc.stdout:
                if line.startswith("@ready"):
                    sb["ready"].set()
                    return
                log.info("standby: %s", line.rstrip())
        threading.Thread(target=wait_ready, daemon=True).start()

    def _take_standby(self) -> subprocess.Popen | None:
        with self.standby_lock:
            sb, self.standby = self.standby, None
        if not sb or sb["ip"] != self.tv.ip or sb["proc"].poll() is not None:
            if sb:
                _kill(sb["proc"])
            return None
        # still warming up: waiting for it beats starting another from scratch
        if not sb["ready"].wait(timeout=20) or sb["proc"].poll() is not None:
            _kill(sb["proc"])
            return None
        return sb["proc"]

    def _spawn(self, args: list[str], gen: int, screen: bool = False) -> None:
        if not self.checked_outside:
            self.checked_outside = True
            if stop_other_casts():
                time.sleep(6)  # a cast was cut off without a goodbye; give the TV time to free its sound
        with self.spawn_lock:
            if gen != self._gen:
                return  # a newer request replaced this one
            self._stop_proc()
            proc = self._take_standby()
            self._expect_exit = False
            if proc:
                opts = _args_to_opts(args)
                log.info("starting (warm): %s", opts)
                proc.stdin.write(json.dumps(opts) + "\n")
                proc.stdin.flush()
            else:
                cmd = self._base_cmd() + args
                log.info("starting (cold): %s", cmd)
                proc = subprocess.Popen(cmd, cwd=str(AIRCAST), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                                        creationflags=NO_WINDOW)
            with self.lock:
                self.proc = proc
        threading.Thread(target=self._watch, args=(proc, gen, screen), daemon=True).start()
        threading.Timer(4.0, self.warm_up).start()  # get the next one ready

    def _watch(self, proc: subprocess.Popen, gen: int, screen: bool) -> None:
        tail: list[str] = []
        tv_closed = False
        for line in proc.stdout:
            line = line.rstrip()
            if not line:
                continue
            if line.startswith("@behind ") and gen == self._gen and self.item:
                if self.quality < len(QUALITY_STEPS) - 1:
                    self.quality += 1
                    log.info("network behind (%s s): stepping down to %s", line[8:], QUALITY_STEPS[self.quality][2])
                    self.message = "The network is slow, so the picture quality was lowered."
                    threading.Thread(target=self.play, args=(self.item["id"], max(0.0, self.pos - 3), True), daemon=True).start()
                continue
            if line.startswith(("@go", "@ready")):
                continue
            if line.startswith("@pos "):
                if gen == self._gen:
                    self.pos = self.start + float(line[5:]) - 0.7
                    if self.phase == "connecting":
                        self.phase = "playing"
                continue
            log.info("mirror: %s", line)
            tail = (tail + [line])[-15:]
            if line.startswith("Casting") and gen == self._gen:
                self.phase = "screen" if screen else "connecting"
                self.tv.online = True
            if "TV closed the video connection" in line:
                tv_closed = True
        proc.wait()
        if gen != self._gen or self._expect_exit:
            return
        text = "\n".join(tail)
        if self.item and self.phase in ("playing", "connecting"):
            dur = self.item.get("duration") or 0
            if dur and self.pos > dur - 90:
                self.lib.set_progress(self.item, dur, done=True)
                self.phase, self.message = "ended", ""
                return
            self._remember()
        if tv_closed:
            self.phase = "paused" if self.item else "idle"
            self.message = "The TV stopped showing the picture. Press Keep watching to carry on."
        elif re.search(r"not found|timed out|unreachable|refused|No route|getaddrinfo|ConnectionError|OSError", text, re.I):
            self.tv.online = False
            self.phase = "error"
            self.message = f"The {self.tv.name} TV isn't answering. Check that it's switched on, then try again."
        elif screen:
            self.phase, self.message = "idle", ""
        else:
            self.phase = "error"
            self.message = "The video stopped unexpectedly. Press Keep watching to try again."
            log.error("mirror exited:\n%s", text)

    def _stop_proc(self) -> None:
        with self.lock:
            proc, self.proc = self.proc, None
            if self._jump_timer:
                self._jump_timer.cancel()
        if not proc or proc.poll() is not None:
            return
        self._expect_exit = True
        try:  # ask nicely so the TV gets a proper goodbye and frees its sound
            proc.stdin.write("q\n")
            proc.stdin.flush()
            proc.wait(timeout=6)
        except Exception:  # noqa: BLE001
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, creationflags=NO_WINDOW)
        time.sleep(1.5)  # let the TV settle before anything new connects


def _kill(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            proc.stdin.write("q\n")
            proc.stdin.flush()
            proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, creationflags=NO_WINDOW)


def _args_to_opts(args: list[str]) -> dict:
    """['--file', x, '--audio-track', '1'] -> {'file': x, 'audio_track': 1} for a warm mirror.py."""
    out, i = {}, 0
    while i < len(args):
        key = args[i].lstrip("-").replace("-", "_")
        val = args[i + 1]
        out[key] = int(val) if key == "audio_track" else val
        i += 2
    return out


def stop_other_casts() -> bool:
    """Stop mirror.py runs started outside the app (e.g. from cast.bat), so two casts never fight."""
    if os.name != "nt":
        return False
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              "Get-CimInstance Win32_Process -Filter \"Name='python.exe' or Name='pythonw.exe'\" | "
                              "Where-Object { $_.CommandLine -like '*mirror.py*' -and $_.CommandLine -notlike '*--control*' } | "
                              "ForEach-Object { $_.ProcessId }"], capture_output=True, text=True, timeout=20,
                             creationflags=NO_WINDOW).stdout.split()
    except Exception:  # noqa: BLE001
        return False
    for pid in out:
        log.info("stopping outside cast pid %s", pid)
        subprocess.run(["taskkill", "/PID", pid, "/T", "/F"], capture_output=True, creationflags=NO_WINDOW)
    return bool(out)


def _public(it: dict | None) -> dict | None:
    if not it:
        return None
    keep = ("id", "kind", "title", "show", "season", "episode", "year", "duration", "subs", "audio")
    out = {k: it[k] for k in keep if k in it}
    out["thumb"] = f"/thumbs/{it['id']}.jpg" if (THUMBS / f"{it['id']}.jpg").exists() else None
    return out



# ---------------------------------------------------------------- pairing

class Pairing:
    """Find AirPlay TVs and pair with one: the TV shows a PIN, the user types it into the app."""

    def __init__(self, tv: TV, player: "Player"):
        self.tv, self.player = tv, player
        self.phase = "idle"   # idle, scanning, list, starting, waiting_pin, finishing, done, error
        self.tvs: list[dict] = []
        self.target: dict | None = None
        self.message = ""
        self._loop: asyncio.AbstractEventLoop | None = None
        self._pin: asyncio.Future | None = None
        self._task = None

    def state(self) -> dict:
        return {"phase": self.phase, "tvs": self.tvs, "target": self.target, "message": self.message}

    def _run(self, coro) -> None:
        def runner():
            if os.name == "nt":
                asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
            loop = asyncio.new_event_loop()
            self._loop = loop
            try:
                loop.run_until_complete(coro)
            except Exception as e:  # noqa: BLE001
                log.exception("pairing failed")
                self.phase, self.message = "error", f"Pairing didn't work: {e}"
            finally:
                loop.close()
                self._loop = None
        threading.Thread(target=runner, daemon=True).start()

    def scan(self) -> None:
        self.phase, self.message, self.tvs = "scanning", "", []
        self._run(self._scan())

    async def _scan(self) -> None:
        aircast = _aircast()
        creds = aircast._load(aircast.CREDS_FILE)
        confs = await aircast.scan_all(5)
        current = self.tv.ip
        found = []
        for c in confs:
            if not c.get_service(aircast.Protocol.AirPlay):
                continue
            found.append({"name": c.name, "address": str(c.address), "paired": c.identifier in creds,
                          "current": str(c.address) == current})
        found.sort(key=lambda t: (not t["current"], not t["paired"], t["name"]))
        self.tvs = found
        self.phase = "list"
        if not found:
            self.message = "No AirPlay TVs found. Check the TV is on and on the same WiFi."

    def start(self, address: str) -> None:
        self.player.stop()
        self.target = next((t for t in self.tvs if t["address"] == address), {"name": address, "address": address})
        self.phase, self.message = "starting", ""
        self._run(self._pair(address))

    async def _pair(self, address: str) -> None:
        aircast = _aircast()
        import pyatv  # noqa: PLC0415
        conf = await aircast.find_tv(address)
        loop = asyncio.get_running_loop()
        pairing = await pyatv.pair(conf, aircast.Protocol.AirPlay, loop)
        await pairing.begin()
        try:
            if pairing.device_provides_pin:
                self._pin = loop.create_future()
                self.phase = "waiting_pin"
                try:
                    pin = await asyncio.wait_for(self._pin, 120)
                except asyncio.TimeoutError:
                    self.phase, self.message = "error", "The code wasn't entered in time. Press Pair to try again."
                    return
                if pin is None:
                    self.phase = "idle"
                    return
                pairing.pin(int(pin))
            else:
                pairing.pin(1234)
            self.phase = "finishing"
            await pairing.finish()
            if not pairing.has_paired:
                self.phase, self.message = "error", "That code didn't match. Press Pair to try again."
                return
            creds = aircast._load(aircast.CREDS_FILE)
            creds[conf.identifier] = {"name": conf.name, "address": str(conf.address),
                                      "airplay": pairing.service.credentials}
            aircast._save(aircast.CREDS_FILE, creds)
            self.use(str(conf.address), conf.name)
            self.phase, self.message = "done", f"Paired with {conf.name}."
        finally:
            await pairing.close()

    def enter_pin(self, pin: str) -> None:
        if self._loop and self._pin and not self._pin.done():
            self._loop.call_soon_threadsafe(self._pin.set_result, pin)

    def cancel(self) -> None:
        if self._loop and self._pin and not self._pin.done():
            self._loop.call_soon_threadsafe(self._pin.set_result, None)
        self.phase, self.message = "idle", ""

    def use(self, address: str, name: str | None = None) -> None:
        """Make this TV the one AirCast plays on."""
        if address != self.tv.ip:
            self.player.stop()
        cfg = load_json(CONFIG, {})
        cfg["default_tv"] = address
        save_json(CONFIG, cfg)
        self.tv.ip = address
        if name:
            self.tv.name = name
        self.tv.online = None
        self.tv.checked = 0
        threading.Thread(target=self.player.warm_up, daemon=True).start()
        for t in self.tvs:
            t["current"] = t["address"] == address


def _aircast():
    sys.path.insert(0, str(AIRCAST))
    import aircast  # noqa: PLC0415
    return aircast


# ---------------------------------------------------------------- web server

LIB = Library()
TVBOX = TV()
PLAYER = Player(LIB, TVBOX)
PAIR = Pairing(TVBOX, PLAYER)
UPDATER = appsetup.Updater()
TOOLS = appsetup.Tools(STATE, find_ffmpeg)
LAST_PING = time.time()
BYE_AT = 0.0


def pick_file() -> str | None:
    import tkinter as tk  # noqa: PLC0415
    from tkinter import filedialog  # noqa: PLC0415
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    path = filedialog.askopenfilename(parent=root, title="Choose a movie to play on the TV",
                                      initialdir=str(known_folder("374DE290-123F-4565-9164-39C4925E467B", HOME / "Downloads")),
                                      filetypes=[("Movies and zip files", " ".join("*" + e for e in sorted(VIDEO_EXT | {".zip"}))),
                                                 ("All files", "*.*")])
    root.destroy()
    return path or None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # quiet
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, code: int = 200) -> None:
        self._send(code, json.dumps(data).encode(), "application/json")

    def do_GET(self):  # noqa: N802
        global LAST_PING
        path = unquote(urlparse(self.path).path)
        if path == "/api/state":
            LAST_PING = time.time()
            return self._json({**PLAYER.state(), "pair": PAIR.state(),
                               "app": {"version": VERSION, "update": UPDATER.state(), "tools": TOOLS.state()}})
        if path == "/api/library":
            return self._json({"items": LIB.view(), "scanning": LIB.scanning})
        if path.startswith("/thumbs/"):
            f = THUMBS / Path(path).name
            if f.exists():
                return self._send(200, f.read_bytes(), "image/jpeg")
            return self._send(404, b"", "text/plain")
        f = (UI / ("index.html" if path == "/" else path.lstrip("/"))).resolve()
        if UI.resolve() in f.parents and f.is_file():
            types = {".html": "text/html; charset=utf-8", ".css": "text/css", ".js": "text/javascript",
                     ".png": "image/png", ".svg": "image/svg+xml", ".ico": "image/x-icon"}
            return self._send(200, f.read_bytes(), types.get(f.suffix, "application/octet-stream"))
        self._send(404, b"Not found", "text/plain")

    def do_POST(self):  # noqa: N802
        global BYE_AT
        path = urlparse(self.path).path
        if path == "/api/bye":  # the window is closing
            BYE_AT = time.time()
            return self._json({"ok": True})
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}") if n else {}
        try:
            if path == "/api/play":
                PLAYER.play(body["id"], body.get("start"))
            elif path == "/api/pause":
                PLAYER.pause()
            elif path == "/api/resume":
                PLAYER.resume()
            elif path == "/api/stop":
                PLAYER.stop()
            elif path == "/api/nudge":
                PLAYER.nudge(float(body["delta"]))
            elif path == "/api/seek":
                PLAYER.seek(float(body["to"]))
            elif path == "/api/subtitles":
                PLAYER.set_subtitles(bool(body.get("on")))
            elif path == "/api/screen":
                PLAYER.screen()
            elif path == "/api/pair/scan":
                PAIR.scan()
            elif path == "/api/pair/start":
                PAIR.start(body["address"])
            elif path == "/api/pair/pin":
                PAIR.enter_pin(str(body["pin"]))
            elif path == "/api/pair/cancel":
                PAIR.cancel()
            elif path == "/api/pair/use":
                t = next((t for t in PAIR.tvs if t["address"] == body["address"]), {})
                PAIR.use(body["address"], t.get("name"))
            elif path == "/api/update/restart":
                UPDATER.restart.set()
            elif path == "/api/rescan":
                threading.Thread(target=LIB.scan, daemon=True).start()
            elif path == "/api/browse":
                chosen = pick_file()
                if not chosen:
                    return self._json({"ok": True, "item": None})
                it = LIB.add_file(chosen)
                if not it:
                    log.info("browse: nothing playable in %s", chosen)
                    return self._json({"ok": False, "error": "AirCast couldn't find a movie in that file."})
                return self._json({"ok": True, "item": {"id": it["id"], "title": it["title"]}})
            else:
                return self._json({"ok": False, "error": "unknown"}, 404)
            return self._json({"ok": True})
        except Exception as e:  # noqa: BLE001
            log.exception("POST %s failed", path)
            return self._json({"ok": False, "error": str(e)}, 400)


def find_edge() -> str | None:
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"), os.environ.get("LOCALAPPDATA")):
        if base:
            p = Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
            if p.exists():
                return str(p)
    return None


def open_window(url: str) -> subprocess.Popen | None:
    edge = find_edge()
    if not edge:
        import webbrowser  # noqa: PLC0415
        webbrowser.open(url)
        return None
    return subprocess.Popen([edge, f"--app={url}", f"--user-data-dir={DATA / 'window'}", "--window-size=1360,880",
                             "--no-first-run", "--no-default-browser-check", "--hide-crash-restore-bubble",
                             "--disable-features=Translate,msEdgeSidebarV2"])


def already_running() -> bool:
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/state", timeout=1)
        return True
    except Exception:  # noqa: BLE001
        return False


def background_jobs() -> None:
    threading.Thread(target=UPDATER.loop, daemon=True).start()
    if OFFLINE:
        TOOLS.ensure()
        LIB.scan()
        return
    TVBOX.check()
    global FFMPEG
    tools_ok = TOOLS.ensure()
    FFMPEG = None
    if tools_ok:
        threading.Thread(target=PLAYER.warm_up, daemon=True).start()
    LIB.scan()
    last_thumbs = time.time()
    while True:
        if PLAYER.phase in ("idle", "ended") and time.time() - last_thumbs > 300:
            last_thumbs = time.time()
            threading.Thread(target=LIB._make_thumbs, daemon=True).start()
        if PLAYER.phase in ("idle", "error", "ended", "paused") and time.time() - TVBOX.checked > 20:
            TVBOX.check()
        time.sleep(2)


def main() -> None:
    url = f"http://127.0.0.1:{PORT}/"
    reuse = "--reuse-window" in sys.argv
    if already_running():
        if not reuse:
            open_window(url)
        return
    server = None
    for _ in range(20):  # after a restart the old copy may still be letting go of the port
        try:
            server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
            break
        except OSError:
            time.sleep(0.5)
    if server is None:
        log.error("port %s is busy", PORT)
        return
    log.info("AirCast %s starting (%s)", VERSION, "exe" if FROZEN else "source")
    try:
        log.info("ffmpeg: %s | NVIDIA GPU: %s", find_ffmpeg(), bool(shutil.which("nvidia-smi")))
    except Exception as e:  # noqa: BLE001
        log.info("ffmpeg not found yet: %s", e)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=background_jobs, daemon=True).start()
    if "--no-window" in sys.argv:
        print(f"AirCast TV running at {url}")
        try:
            while not UPDATER.restart.is_set():
                time.sleep(1)
        except KeyboardInterrupt:
            pass
    else:
        win = None if reuse else open_window(url)
        t0 = time.time()
        handoff = win is None  # no window of our own: go by the page's heartbeat
        while not UPDATER.restart.is_set():
            if not handoff:
                if win.poll() is None:
                    time.sleep(1)
                    continue
                if time.time() - t0 >= 10:
                    break  # the window was closed
                handoff = True  # Edge handed the window to another process
            if time.time() - LAST_PING > 120:
                break
            if BYE_AT and time.time() - BYE_AT > 6 and LAST_PING < BYE_AT + 1:
                break  # window closed and no page came back (a reload pings again within a second)
            time.sleep(1)
    PLAYER.stop()
    if PLAYER.standby:
        _kill(PLAYER.standby["proc"])
    server.shutdown()
    server.server_close()
    if UPDATER.restart.is_set():
        log.info("restarting into the new version")
        UPDATER.relaunch()


if __name__ == "__main__":
    main()
