"""AirCast - play videos on AirPlay TVs over the LAN (Windows-friendly).

Commands:
  python aircast.py scan                      list AirPlay TVs on the network
  python aircast.py pair  [--tv NAME|IP]      one-time pairing (TV shows a PIN)
  python aircast.py play  FILE_OR_URL [--tv]  play a local video file or a direct video URL
  python aircast.py ui    [--port 8765]       open a small web page to cast from your browser

Local files are served from this PC with an HTTP server that supports Range
requests, so the TV can seek. Credentials are stored in creds.json next to this file.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import mimetypes
import os
import socket
import sys
import threading
import urllib.parse
import warnings
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

warnings.filterwarnings("ignore", category=DeprecationWarning)

import pyatv  # noqa: E402
from pyatv.const import Protocol  # noqa: E402


def _patch_pyatv_play_url() -> None:
    """Make pyatv's AirPlay 2 play_url tolerant of TVs (e.g. Xumo/Element) that reply
    501 to the optional /setProperty calls sent after /play. Only /play and /rate matter."""
    import plistlib

    from pyatv import exceptions
    from pyatv.protocols.raop.protocols import airplayv2 as _v2

    async def play_url(self, timing_server_port: int, url: str, position: float = 0.0):
        await self._setup_base(timing_server_port)
        await self.start_feedback()
        await self.rtsp.record()
        body = {
            "Content-Location": url,
            "Start-Position-Seconds": position,
            "uuid": self.uuid,
            "streamType": 1,
            "mediaType": "file",
            "volume": 1.0,
            "rate": 1.0,
            "model": "iPhone14,3",
            "clientBundleID": "dev.pyatv.GPU",
            "clientProcName": "dev.pyatv.GPU",
            "osBuildVersion": "20G1116",
        }
        resp = await self.rtsp.connection.post(
            "/play", headers=_v2.HEADERS,
            body=plistlib.dumps(body, fmt=plistlib.FMT_BINARY), allow_error=True,
        )
        if resp.code >= 400:
            raise exceptions.HttpError(f"TV refused /play: {resp.code} {resp.message}", resp.code)

        async def optional(method, uri, **kw):
            try:
                await self.rtsp.exchange(method, uri=uri, **kw)
            except exceptions.HttpError:
                pass

        await optional("PUT", "/setProperty?actionAtItemEnd", body={"value": 0})
        await optional("POST", "/rate?value=1.000000")
        return resp

    _v2.AirPlayV2.play_url = play_url


_patch_pyatv_play_url()

# AIRCAST_HOME: where pairing keys and settings live (the packaged app points it at %LOCALAPPDATA%\AirCast)
HERE = Path(os.environ.get("AIRCAST_HOME") or Path(__file__).resolve().parent)
CREDS_FILE = HERE / "creds.json"
CONFIG_FILE = HERE / "config.json"
DEFAULT_TV = ""  # set by pairing (config.json "default_tv")
MEDIA_PORT = 8766
VIDEO_EXTS = {".mp4", ".m4v", ".mov", ".mkv", ".avi", ".webm", ".ts", ".m3u8"}


# ----------------------------------------------------------------- storage
def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def default_tv() -> str:
    return _load(CONFIG_FILE).get("default_tv", DEFAULT_TV)


def local_ip_for(host: str) -> str:
    """The IP of this PC on the interface that reaches `host`."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 7000))
        return s.getsockname()[0]
    finally:
        s.close()


# ----------------------------------------------------------------- discovery
async def scan_all(timeout: int = 5):
    loop = asyncio.get_running_loop()
    found = await pyatv.scan(loop, timeout=timeout)
    return [c for c in found if c.get_service(Protocol.AirPlay)]


async def find_tv(tv: str):
    """Find a TV by IP or (case-insensitive) name."""
    tv_l = tv.lower()
    for conf in await scan_all():
        if str(conf.address) == tv or conf.name.lower() == tv_l:
            return conf
    loop = asyncio.get_running_loop()  # fallback: unicast scan
    found = await pyatv.scan(loop, hosts=[tv], timeout=5) if tv.count(".") == 3 else []
    if found:
        return found[0]
    raise SystemExit(f"TV '{tv}' not found. Is it on, and on the same network? Try: python aircast.py scan")


# ----------------------------------------------------------------- pairing
async def pair(tv: str, pin_file: str | None = None) -> None:
    conf = await find_tv(tv)
    loop = asyncio.get_running_loop()
    pairing = await pyatv.pair(conf, Protocol.AirPlay, loop)
    await pairing.begin()
    try:
        if pairing.device_provides_pin:
            if pin_file:
                print(f"A PIN should now be on '{conf.name}'. Waiting for it in {pin_file} ...", flush=True)
                pf = Path(pin_file)
                while not (pf.exists() and pf.read_text().strip()):
                    await asyncio.sleep(1)
                pin = pf.read_text().strip()
                pf.unlink(missing_ok=True)
            else:
                pin = await loop.run_in_executor(None, input, f"Enter the PIN shown on '{conf.name}': ")
            pairing.pin(int(pin.strip()))
        else:
            pairing.pin(1234)
            print("Enter PIN 1234 on the TV if it asks.")
        await pairing.finish()
        if not pairing.has_paired:
            raise SystemExit("Pairing failed (wrong PIN?). Run pair again.")
        creds = _load(CREDS_FILE)
        creds[conf.identifier] = {
            "name": conf.name,
            "address": str(conf.address),
            "airplay": pairing.service.credentials,
        }
        _save(CREDS_FILE, creds)
        cfg = _load(CONFIG_FILE)
        cfg.setdefault("default_tv", str(conf.address))
        _save(CONFIG_FILE, cfg)
        print(f"Paired with '{conf.name}' ({conf.address}). Saved to {CREDS_FILE.name}.")
    finally:
        await pairing.close()


async def connect(tv: str):
    conf = await find_tv(tv)
    entry = _load(CREDS_FILE).get(conf.identifier)
    if not entry:
        raise SystemExit(f"Not paired with '{conf.name}' yet. Run: python aircast.py pair --tv {conf.address}")
    conf.set_credentials(Protocol.AirPlay, entry["airplay"])
    return await pyatv.connect(conf, asyncio.get_running_loop())


# ----------------------------------------------------------------- media server
class _RangeHandler(BaseHTTPRequestHandler):
    """Serves exactly one file (the server's `media_path`) with Range support."""

    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # quiet
        pass

    def _send_file(self, head_only: bool):
        path: Path = self.server.media_path  # type: ignore[attr-defined]
        if self.path.split("?")[0] != self.server.media_route:  # type: ignore[attr-defined]
            self.send_error(404)
            return
        size = path.stat().st_size
        ctype = mimetypes.guess_type(path.name)[0] or "video/mp4"
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            a, _, b = rng[6:].split(",")[0].partition("-")
            if a:
                start = int(a)
                end = int(b) if b else size - 1
            else:  # suffix range
                start = max(0, size - int(b))
            end = min(end, size - 1)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        length = end - start + 1
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.end_headers()
        if head_only:
            return
        try:
            with path.open("rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            pass

    def do_GET(self):
        self._send_file(False)

    def do_HEAD(self):
        self._send_file(True)


class MediaServer:
    def __init__(self, path: Path, bind_ip: str, port: int = MEDIA_PORT):
        self.httpd = ThreadingHTTPServer(("0.0.0.0", port), _RangeHandler)
        self.httpd.daemon_threads = True
        self.httpd.media_path = path  # type: ignore[attr-defined]
        self.httpd.media_route = "/media/" + urllib.parse.quote(path.name)  # type: ignore[attr-defined]
        self.url = f"http://{bind_ip}:{port}{self.httpd.media_route}"  # type: ignore[attr-defined]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


# ----------------------------------------------------------------- playback
async def play(target: str, tv: str, on_status=None) -> None:
    server = None
    path = Path(target.strip('"'))
    if path.is_file():
        server = MediaServer(path.resolve(), local_ip_for(await _tv_ip(tv)))
        url = server.url
        label = path.name
    elif target.startswith(("http://", "https://")):
        url, label = target, target
    else:
        raise SystemExit(f"Not a file or http(s) URL: {target}")

    atv = await connect(tv)
    try:
        print(f"Playing on {tv}: {label}  (Ctrl+C to stop)", flush=True)
        if on_status:
            on_status("playing", label)
        await atv.stream.play_url(url)  # returns when playback ends
        print("Playback finished.")
        if on_status:
            on_status("finished", label)
    finally:
        atv.close()
        if server:
            server.close()


async def _tv_ip(tv: str) -> str:
    if tv.count(".") == 3:
        return tv
    return str((await find_tv(tv)).address)


# ----------------------------------------------------------------- web UI
UI_HTML = """<!doctype html><html><head><meta charset="utf-8"><title>AirCast</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
 body{font:15px system-ui,sans-serif;background:#111;color:#eee;max-width:640px;margin:40px auto;padding:0 16px}
 h1{font-size:22px} label{display:block;margin:14px 0 4px;color:#aaa}
 input,select,button{font:inherit;padding:9px;border-radius:8px;border:1px solid #444;background:#1c1c1c;color:#eee;width:100%;box-sizing:border-box}
 button{background:#2d6cdf;border:0;cursor:pointer;margin-top:12px} button.alt{background:#444}
 #files{max-height:260px;overflow:auto;border:1px solid #333;border-radius:8px;margin-top:6px}
 #files div{padding:7px 10px;cursor:pointer;border-bottom:1px solid #222} #files div:hover{background:#223}
 #status{margin-top:16px;color:#8fd}
</style></head><body>
<h1>AirCast</h1>
<label>TV</label><select id="tv"></select>
<label>Video URL (direct .mp4/.m3u8 link) or full path to a file on this PC</label>
<input id="src" placeholder="C:\\Users\\you\\Videos\\movie.mp4 or https://.../video.mp4">
<button onclick="cast()">Cast to TV</button>
<button class="alt" onclick="stop()">Stop</button>
<label>Or pick from folder</label>
<input id="dir" placeholder="C:\\Users\\you\\Videos"><button class="alt" onclick="browse()">List videos</button>
<div id="files"></div>
<div id="status"></div>
<script>
const $=id=>document.getElementById(id);
async function j(u,o){const r=await fetch(u,o);return r.json()}
async function load(){
  const d=await j('/api/state');
  $('tv').innerHTML=d.tvs.map(t=>`<option value="${t.address}" ${t.address==d.default?'selected':''}>${t.name} (${t.address})${t.paired?'':' - not paired'}</option>`).join('');
  $('dir').value=d.videos_dir; show(d.status);
}
function show(s){$('status').textContent=s||''}
async function cast(){show('Starting...');const d=await j('/api/play',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({tv:$('tv').value,src:$('src').value})});show(d.status)}
async function stop(){const d=await j('/api/stop',{method:'POST'});show(d.status)}
async function browse(){const d=await j('/api/list?dir='+encodeURIComponent($('dir').value));
  $('files').innerHTML=(d.files||[]).map(f=>`<div data-p="${encodeURIComponent(f)}">${f.split(/[\\\\/]/).pop()}</div>`).join('')||'<div>No videos found</div>';
  document.querySelectorAll('#files div[data-p]').forEach(el=>el.onclick=()=>{$('src').value=decodeURIComponent(el.dataset.p)})}
setInterval(async()=>{const d=await j('/api/state?quick=1');show(d.status)},3000);
load();
</script></body></html>"""


class UIServer:
    def __init__(self, port: int):
        self.port = port
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.task = None
        self.status = "Idle"
        self.tvs: list[dict] = []

    def run(self, coro, timeout=30):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def refresh_tvs(self):
        creds = _load(CREDS_FILE)
        confs = self.run(scan_all())
        self.tvs = [{"name": c.name, "address": str(c.address), "paired": c.identifier in creds} for c in confs]

    def start_play(self, tv: str, src: str):
        self.stop_play()

        def on_status(state, label):
            self.status = f"{'Playing' if state == 'playing' else 'Finished'}: {label}"

        async def runner():
            try:
                await play(src, tv, on_status)
            except asyncio.CancelledError:
                self.status = "Stopped"
                raise
            except BaseException as e:  # noqa: BLE001 - surface any error in the UI
                self.status = f"Error: {e}"

        self.status = "Connecting..."
        self.task = asyncio.run_coroutine_threadsafe(runner(), self.loop)

    def stop_play(self):
        if self.task and not self.task.done():
            self.task.cancel()
            self.status = "Stopped"

    def serve(self):
        ui = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, obj, code=200):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                u = urllib.parse.urlparse(self.path)
                q = urllib.parse.parse_qs(u.query)
                if u.path == "/":
                    body = UI_HTML.encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif u.path == "/api/state":
                    if "quick" not in q:
                        try:
                            ui.refresh_tvs()
                        except Exception as e:  # noqa: BLE001
                            ui.status = f"Scan error: {e}"
                    self._json({"tvs": ui.tvs, "default": default_tv(), "status": ui.status,
                                "videos_dir": str(Path.home() / "Videos")})
                elif u.path == "/api/list":
                    d = Path(q.get("dir", [""])[0])
                    files = []
                    if d.is_dir():
                        for p in sorted(d.rglob("*")):
                            if p.suffix.lower() in VIDEO_EXTS and p.is_file():
                                files.append(str(p))
                            if len(files) >= 500:
                                break
                    self._json({"files": files})
                else:
                    self.send_error(404)

            def do_POST(self):
                if self.client_address[0] not in ("127.0.0.1", "::1"):
                    self.send_error(403)
                    return
                n = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(n) or b"{}")
                if self.path == "/api/play":
                    src = (data.get("src") or "").strip().strip('"')
                    if not src:
                        self._json({"status": "Enter a URL or file path first."})
                        return
                    ui.start_play(data.get("tv") or default_tv(), src)
                    self._json({"status": ui.status})
                elif self.path == "/api/stop":
                    ui.stop_play()
                    self._json({"status": ui.status})
                else:
                    self.send_error(404)

        httpd = ThreadingHTTPServer(("127.0.0.1", self.port), H)
        url = f"http://localhost:{self.port}/"
        print(f"AirCast UI running at {url}  (Ctrl+C to quit)")
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:  # noqa: BLE001
            pass
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass


# ----------------------------------------------------------------- CLI
async def cmd_scan():
    creds = _load(CREDS_FILE)
    confs = await scan_all()
    if not confs:
        print("No AirPlay devices found.")
    for c in confs:
        tag = "paired" if c.identifier in creds else "not paired"
        print(f"{c.name:<24} {str(c.address):<16} {c.device_info.raw_model or '':<14} {tag}")


def main():
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    ap = argparse.ArgumentParser(description="Play videos on AirPlay TVs.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("scan")
    p = sub.add_parser("pair")
    p.add_argument("--tv", default=None)
    p.add_argument("--pin-file", default=None, help=argparse.SUPPRESS)
    p = sub.add_parser("play")
    p.add_argument("target")
    p.add_argument("--tv", default=None)
    p = sub.add_parser("default")
    p.add_argument("tv", help="IP or name of the TV to use by default")
    p = sub.add_parser("ui")
    p.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()

    tv = getattr(a, "tv", None) or default_tv()
    try:
        if a.cmd == "scan":
            asyncio.run(cmd_scan())
        elif a.cmd == "pair":
            asyncio.run(pair(tv, a.pin_file))
        elif a.cmd == "play":
            asyncio.run(play(a.target, tv))
        elif a.cmd == "default":
            cfg = _load(CONFIG_FILE)
            cfg["default_tv"] = a.tv
            _save(CONFIG_FILE, cfg)
            print(f"Default TV set to {a.tv}")
        elif a.cmd == "ui":
            UIServer(a.port).serve()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
