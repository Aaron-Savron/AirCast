"""Everything the packaged AirCast.exe does that the developer copy doesn't need:

- installs itself to %LOCALAPPDATA%\\Programs\\AirCast with Start menu (and Desktop) shortcuts
- fetches ffmpeg on first run if the computer doesn't have it
- checks GitHub releases and swaps in a newer AirCast.exe, used from the next start (or on Restart)
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

try:
    from version import REPO, VERSION
except ImportError:  # pragma: no cover
    from app.version import REPO, VERSION  # type: ignore

log = logging.getLogger("aircast")

FROZEN = bool(getattr(sys, "frozen", False))
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
LOCAL = Path(os.environ.get("LOCALAPPDATA") or Path.home())
INSTALL_DIR = LOCAL / "Programs" / "AirCast"
EXE_NAME = "AirCast.exe"
FFMPEG_ZIP = "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip"
UA = {"User-Agent": f"AirCast/{VERSION}"}

# The exe that started this process. After an update swap the new build takes the original name and this one is
# renamed to AirCast.old.exe; engine processes keep using this copy so they match the running code.
SELF_EXE = Path(sys.executable)


def fresh_env() -> dict:
    """Environment for launching a separate AirCast instance (not a helper of this one)."""
    env = dict(os.environ)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def launch_detached(args: list[str]) -> None:
    flags = 0x00000008 | 0x00000200 if os.name == "nt" else 0  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(args, env=fresh_env(), creationflags=flags, close_fds=True)


def parse_version(v: str) -> tuple:
    out = []
    for part in v.strip().lstrip("vV").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        out.append(int(digits or 0))
    return tuple(out)


# ---------------------------------------------------------------- install

def _shortcut(lnk: Path, target: Path) -> None:
    ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:AC_LNK);"
          "$s.TargetPath=$env:AC_TARGET;$s.WorkingDirectory=$env:AC_DIR;$s.IconLocation=$env:AC_TARGET+',0';"
          "$s.Description='Play movies on the TV';$s.Save()")
    env = dict(os.environ, AC_LNK=str(lnk), AC_TARGET=str(target), AC_DIR=str(target.parent))
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], env=env,
                   capture_output=True, timeout=30, creationflags=NO_WINDOW)


def make_shortcuts(target: Path) -> None:
    start_menu = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    if start_menu.parent.exists():
        _shortcut(start_menu / "AirCast TV.lnk", target)
    try:  # a Desktop icon too, unless the Desktop is synced to OneDrive
        desktop = subprocess.run(["powershell", "-NoProfile", "-Command", "[Environment]::GetFolderPath('Desktop')"],
                                 capture_output=True, text=True, timeout=20, creationflags=NO_WINDOW).stdout.strip()
        if desktop and "onedrive" not in desktop.lower() and Path(desktop).is_dir():
            _shortcut(Path(desktop) / "AirCast TV.lnk", target)
    except Exception:  # noqa: BLE001
        pass


def ensure_installed() -> None:
    """Run from wherever it was downloaded: copy to the install folder, add shortcuts, start from there."""
    if not FROZEN or "--no-install" in sys.argv:
        return
    here = SELF_EXE.resolve()
    target = INSTALL_DIR / EXE_NAME
    try:
        (INSTALL_DIR / "AirCast.old.exe").unlink(missing_ok=True)  # left over from an update
    except OSError:
        pass
    if here.parent == INSTALL_DIR.resolve():
        if not (Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs/AirCast TV.lnk").exists():
            threading.Thread(target=make_shortcuts, args=(target,), daemon=True).start()
        return
    INSTALL_DIR.mkdir(parents=True, exist_ok=True)
    try:
        if target.exists():
            old = INSTALL_DIR / "AirCast.old.exe"
            old.unlink(missing_ok=True)
            target.rename(old)  # works even while that copy is running
        import shutil  # noqa: PLC0415
        shutil.copy2(here, target)
    except OSError as e:
        log.warning("install failed, running from %s: %s", here, e)
        return
    make_shortcuts(target)
    launch_detached([str(target)])
    sys.exit(0)


# ---------------------------------------------------------------- ffmpeg

class Tools:
    """Makes sure ffmpeg and ffprobe are available, downloading them once if needed."""

    def __init__(self, state_dir: Path, finder):
        self.dir = state_dir / "ffmpeg"
        self.finder = finder
        self.phase = "checking"  # checking, ok, downloading, failed
        self.pct = 0
        self.message = ""

    def state(self) -> dict:
        return {"phase": self.phase, "pct": self.pct, "message": self.message}

    def ensure(self) -> bool:
        try:
            self.finder()
            self.phase = "ok"
            return True
        except Exception:  # noqa: BLE001
            pass
        self.phase, self.pct = "downloading", 0
        tmp = self.dir / "download.zip"
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            _download(FFMPEG_ZIP, tmp, self._progress)
            with zipfile.ZipFile(tmp) as zf:
                for m in zf.infolist():
                    name = Path(m.filename).name.lower()
                    if name in ("ffmpeg.exe", "ffprobe.exe") and "/bin/" in m.filename.replace("\\", "/"):
                        with zf.open(m) as src, open(self.dir / name, "wb") as dst:
                            while chunk := src.read(1 << 20):
                                dst.write(chunk)
            tmp.unlink(missing_ok=True)
            self.finder()
            self.phase = "ok"
            log.info("ffmpeg installed to %s", self.dir)
            return True
        except Exception as e:  # noqa: BLE001
            log.exception("ffmpeg download failed")
            self.phase = "failed"
            self.message = f"Couldn't download the video tools ({e}). Check the internet connection and reopen AirCast."
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return False

    def _progress(self, done: int, total: int) -> None:
        if total:
            self.pct = int(done * 100 / total)


def _download(url: str, dest: Path, progress=None, expect_size: int = 0, expect_sha256: str = "") -> None:
    part = dest.with_name(dest.name + ".part")
    h = hashlib.sha256()
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r, open(part, "wb") as f:
        total = int(r.headers.get("Content-Length") or expect_size or 0)
        done = 0
        while chunk := r.read(1 << 20):
            f.write(chunk)
            h.update(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    if expect_size and part.stat().st_size != expect_size:
        part.unlink(missing_ok=True)
        raise OSError(f"download was {part.stat().st_size if part.exists() else 0} bytes, expected {expect_size}")
    if expect_sha256 and h.hexdigest().lower() != expect_sha256.lower():
        part.unlink(missing_ok=True)
        raise OSError("download checksum didn't match")
    os.replace(part, dest)


# ---------------------------------------------------------------- updates

class Updater:
    """Checks GitHub for a newer release and installs it next to the running exe."""

    CHECK_EVERY = 6 * 3600

    def __init__(self):
        self.phase = "idle"  # idle, checking, downloading, ready, failed, dev
        self.new_version = ""
        self.pct = 0
        self.restart = threading.Event()
        if not FROZEN:
            self.phase = "dev"

    def state(self) -> dict:
        return {"phase": self.phase, "version": self.new_version, "pct": self.pct}

    def loop(self) -> None:
        if not FROZEN:
            return
        time.sleep(20)  # let the app settle first
        while True:
            if self.phase != "ready":
                try:
                    self.check()
                except Exception as e:  # noqa: BLE001
                    log.warning("update check failed: %s", e)
                    self.phase = "idle"
            time.sleep(self.CHECK_EVERY)

    def check(self) -> None:
        global SELF_EXE
        self.phase = "checking"
        req = urllib.request.Request(f"https://api.github.com/repos/{REPO}/releases/latest",
                                     headers={**UA, "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            rel = json.load(r)
        tag = rel.get("tag_name", "")
        if rel.get("draft") or rel.get("prerelease") or parse_version(tag) <= parse_version(VERSION):
            self.phase = "idle"
            return
        asset = next((a for a in rel.get("assets", []) if a.get("name", "").lower() == EXE_NAME.lower()), None)
        if not asset:
            self.phase = "idle"
            return
        exe = SELF_EXE.resolve()
        new = exe.with_name("AirCast.new.exe")
        old = exe.with_name("AirCast.old.exe")
        digest = asset.get("digest") or ""
        sha = digest.split(":", 1)[1] if digest.startswith("sha256:") else ""
        log.info("downloading update %s", tag)
        self.phase, self.new_version, self.pct = "downloading", tag.lstrip("vV"), 0
        _download(asset["browser_download_url"], new, lambda d, t: setattr(self, "pct", int(d * 100 / t) if t else 0),
                  expect_size=int(asset.get("size") or 0), expect_sha256=sha)
        old.unlink(missing_ok=True)
        exe.rename(old)          # Windows lets a running exe be renamed, just not replaced
        try:
            new.rename(exe)
        except OSError:
            old.rename(exe)      # put it back so AirCast still opens
            raise
        SELF_EXE = old           # helpers started from now on run the same build as this process
        self.phase = "ready"
        log.info("update %s installed; it starts next time", tag)

    def relaunch(self) -> None:
        """Start the new build (now under the original exe name) and let it take over the open window."""
        keep = [a for a in sys.argv[1:] if a in ("--no-install", "--no-window")]
        launch_detached([sys.executable, "--reuse-window", *keep])
