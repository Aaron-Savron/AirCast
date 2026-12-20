"""AirPlay 2 screen mirroring sender (HomeKit-paired receivers, no FairPlay).

Usage:
  python mirror.py [--tv IP] [--key MODE] [--size 1920x1080] [--fps 30] [--window "Title"] [--seconds N]

Captures the desktop (or one window) with ffmpeg, encodes H.264 and streams it to
the TV's mirroring data port. Needs pairing first (python aircast.py pair).
"""
from __future__ import annotations

import argparse
import threading
import json
import asyncio
import hashlib
import os
import random
import shutil
import socket
import struct
import subprocess
import sys
import time
import warnings
from uuid import uuid4

warnings.filterwarnings("ignore")


import aircast  # noqa: E402  (pairing/creds/connect helpers)
from pyatv.protocols.airplay.auth import verify_connection  # noqa: E402
from pyatv.protocols.raop.protocols import airplayv2 as v2  # noqa: E402
from pyatv.protocols.raop.timing import ntp_now  # noqa: E402
from pyatv.support.http import decode_bplist_from_body  # noqa: E402

EPOCH_SHIFT = 0x83AA7E80 << 32  # seconds 1900->1970, in NTP 32.32


# ------------------------------------------------------------- H.264 source
def find_ffmpeg() -> str:
    home = os.environ.get("AIRCAST_HOME")
    if home and os.path.isfile(os.path.join(home, "ffmpeg", "ffmpeg.exe")):
        return os.path.join(home, "ffmpeg", "ffmpeg.exe")
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    base = os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages")
    for root, _dirs, files in os.walk(base):
        if "ffmpeg.exe" in files:
            return os.path.join(root, "ffmpeg.exe")
    raise SystemExit("ffmpeg not found. Install it: winget install Gyan.FFmpeg")


def start_encoder(size: str, fps: int, window: str | None, bitrate: str, pattern: str | None = None) -> subprocess.Popen:
    w, h = size.split("x")
    vf = f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p"
    if pattern:  # test pattern with a big label, for checking the picture on the TV
        src = ["-re", "-f", "lavfi", "-i", f"testsrc2=size={w}x{h}:rate={fps}"]
        label = pattern.replace(":", "\\:")
        vf = (f"drawtext=fontfile='C\\:/Windows/Fonts/arialbd.ttf':text='{label}':fontsize={int(h) // 6}:"
              f"fontcolor=white:box=1:boxcolor=black@0.8:x=(w-tw)/2:y=(h-th)/2,format=yuv420p")
    else:
        src = ["-f", "gdigrab", "-framerate", str(fps), "-draw_mouse", "1"]
        src += ["-i", f"title={window}"] if window else ["-i", "desktop"]
    cmd = [find_ffmpeg(), "-hide_banner", "-loglevel", "error", *src, "-vf", vf,
           "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency", "-profile:v", "high",
           "-bf", "0", "-g", str(fps * 2), "-b:v", bitrate, "-maxrate", bitrate, "-bufsize", bitrate,
           "-x264-params", "aud=1:repeat-headers=1:sliced-threads=0", "-f", "h264", "pipe:1"]
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, bufsize=0)


def probe_fps(path: str) -> float:
    ffprobe = os.path.join(os.path.dirname(find_ffmpeg()), "ffprobe.exe" if os.name == "nt" else "ffprobe")
    out = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=r_frame_rate",
                          "-of", "csv=p=0", "--", path], capture_output=True, text=True).stdout.strip()
    out = out.splitlines()[0].strip().strip(",") if out else ""
    num, _, den = out.partition("/")
    return float(num) / float(den or 1) if num else 24.0


def probe_transfer(path: str) -> str:
    ffprobe = os.path.join(os.path.dirname(find_ffmpeg()), "ffprobe.exe" if os.name == "nt" else "ffprobe")
    out = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=color_transfer",
                           "-of", "csv=p=0", "--", path], capture_output=True, text=True).stdout.strip()
    return out.splitlines()[0].strip().strip(",") if out else ""


def probe_video(path: str) -> dict:
    ffprobe = os.path.join(os.path.dirname(find_ffmpeg()), "ffprobe.exe" if os.name == "nt" else "ffprobe")
    out = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=codec_name,width,height,color_transfer", "-of", "json", "--", path],
                         capture_output=True, text=True).stdout
    try:
        return json.loads(out)["streams"][0]
    except Exception:  # noqa: BLE001
        return {}


def has_nvidia() -> bool:
    return shutil.which("nvidia-smi") is not None and os.environ.get("AIRCAST_NO_GPU") != "1"


def start_file_video(path: str, start: str, size: str, bitrate: str, fps: float, subs: str | None = None) -> subprocess.Popen:
    w, h = (int(x) for x in size.split("x"))
    info = probe_video(path)
    hdr = info.get("color_transfer") in ("smpte2084", "arib-std-b67")
    sw, sh = int(info.get("width") or w), int(info.get("height") or h)
    big = sw > w or sh > h or info.get("codec_name") in ("hevc", "av1", "vp9")
    pad = f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"
    tonemap = ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=hable:desat=0,"
               "zscale=t=bt709:m=bt709:r=tv:d=none,format=yuv420p")
    pre = []
    if big and has_nvidia():
        # Decode and downscale on the GPU; the CPU only tone-maps and encodes 1080p.
        k = min(w / sw, h / sh, 1.0)
        tw, th = int(sw * k) // 2 * 2, int(sh * k) // 2 * 2
        pre = ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
        fmt = "p010le" if hdr or "10" in str(info) else "nv12"
        vf = f"scale_cuda={tw}:{th}:format={fmt},hwdownload,format={fmt},"
        vf += (tonemap if hdr else "format=yuv420p") + "," + pad
        print("Using the graphics card to decode", flush=True)
    elif hdr:
        vf = f"zscale=w={w}:h=-2:f=bicubic,{tonemap},scale={w}:{h}:force_original_aspect_ratio=decrease,{pad}"
    else:
        vf = f"scale={w}:{h}:force_original_aspect_ratio=decrease,{pad},format=yuv420p"
    if hdr:
        print("HDR source: tone-mapping to SDR", flush=True)
    cwd = None
    if subs:
        # Subtitles are drawn onto the picture. setpts shifts frames back to file time so the
        # .srt timings line up after a seek, then back to zero for the encoder.
        cwd, name = os.path.split(os.path.abspath(subs))
        secs = parse_time(start)
        style = "FontName=Segoe UI,FontSize=22,Bold=1,Outline=2,Shadow=1,MarginV=28"
        vf += f",setpts=PTS+{secs}/TB,subtitles=f='{name}':force_style='{style}',setpts=PTS-STARTPTS"
    gop = str(int(round(fps * 2)))
    preset = "superfast" if big else "veryfast"
    cmd = [find_ffmpeg(), "-hide_banner", "-loglevel", "error", *pre, "-ss", start, "-i", path,
           "-map", "0:v:0", "-sn", "-an", "-vf", vf, "-fps_mode", "cfr",
           "-c:v", "libx264", "-preset", preset, "-tune", "zerolatency", "-profile:v", "high",
           "-bf", "0", "-g", gop, "-b:v", bitrate, "-maxrate", bitrate, "-bufsize", bitrate,
           "-x264-params", "aud=1:repeat-headers=1:sliced-threads=0", "-f", "h264", "pipe:1"]
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, bufsize=0, cwd=cwd)


def parse_time(t: str) -> float:
    secs = 0.0
    for part in str(t).split(":"):
        secs = secs * 60 + float(part or 0)
    return secs


def start_file_audio(path: str, start: str, track: int, volume: float) -> subprocess.Popen:
    """Decoded audio: 44.1 kHz stereo signed 16-bit BIG-endian (what AirPlay raw PCM wants)."""
    cmd = [find_ffmpeg(), "-hide_banner", "-loglevel", "error", "-ss", start, "-i", path,
           "-map", f"0:a:{track}", "-vn", "-sn", "-ac", "2", "-ar", "44100", "-af", f"volume={volume}",
           "-f", "s16be", "pipe:1"]
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, bufsize=0)


def split_nals(buf: bytes):
    """Split Annex-B bytes into NAL units (without start codes)."""
    out, i, n = [], 0, len(buf)
    starts = []
    while True:
        j = buf.find(b"\x00\x00\x01", i)
        if j < 0:
            break
        starts.append(j + 3)
        i = j + 3
    for k, s in enumerate(starts):
        e = starts[k + 1] - 3 if k + 1 < len(starts) else n
        nal = buf[s:e]
        while nal.endswith(b"\x00") and k + 1 < len(starts):
            nal = nal[:-1]  # trailing zero of a 4-byte start code
        if nal:
            out.append(nal)
    return out


async def access_units(proc: subprocess.Popen):
    """Yield lists of NAL units, one list per frame (split on AUD, NAL type 9)."""
    loop = asyncio.get_running_loop()
    pending = b""
    au: list[bytes] = []
    while True:
        chunk = await loop.run_in_executor(None, proc.stdout.read, 65536)
        if not chunk:
            if au:
                yield au
            return
        pending += chunk
        # keep the tail after the last start code: it may be incomplete
        last = pending.rfind(b"\x00\x00\x01")
        if last <= 0:
            continue
        complete, pending = pending[:last], pending[last:]
        if complete.endswith(b"\x00"):
            complete, pending = complete[:-1], b"\x00" + pending
        for nal in split_nals(complete):
            if nal[0] & 0x1F == 9:  # AUD = new frame
                if au:
                    yield au
                au = []
            else:
                au.append(nal)


# ------------------------------------------------------------- packets
HEADER_LEN, TAG_LEN = 128, 16
LEAD_MS = 100  # frames are due this long after capture; must match latencyMs in SETUP


def header(ptype: int, size: int, ts: int, b5: int = 0, opt: bytes = b"\x00\x00", floats: dict | None = None) -> bytes:
    h = bytearray(HEADER_LEN)
    struct.pack_into("<I", h, 0, size)
    h[4], h[5] = ptype, b5
    h[6:8] = opt
    struct.pack_into("<Q", h, 8, ts)
    for off, val in (floats or {}).items():
        struct.pack_into("<f", h, off, float(val))
    return bytes(h)


def codec_packet(sps: bytes, pps: bytes, ts: int, w: int, h: int, trailer: bytes) -> bytes:
    payload = (bytes([1, sps[1], sps[2], sps[3], 0xFF, 0xE1]) + struct.pack(">H", len(sps)) + sps
               + b"\x01" + struct.pack(">H", len(pps)) + pps + trailer)
    fl = {16: w, 20: h, 40: w, 44: h, 56: w, 60: h}
    return header(1, len(payload), ts, 0, b"\x16\x01", fl) + payload


def heartbeat(ts: int) -> bytes:
    return header(2, 0, ts, 0, b"\x1e\x00")


class FrameSealer:
    """ChaCha20-Poly1305 per frame: key = HKDF-SHA512(pair-verify secret,
    salt "DataStream-Salt<streamConnectionID>", info "DataStream-Output-Encryption-Key"),
    nonce = 4 zero bytes + 64-bit LE frame counter, AAD = the 128-byte header."""

    def __init__(self, shared_secret: bytes, conn_id: int):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
        key = HKDF(algorithm=hashes.SHA512(), length=32, salt=f"DataStream-Salt{conn_id}".encode(),
                   info=b"DataStream-Output-Encryption-Key").derive(shared_secret)
        self._aead = ChaCha20Poly1305(key)
        self._counter = 0

    def frame(self, avcc: bytes, ts: int, idr: bool) -> bytes:
        head = header(0, len(avcc) + TAG_LEN, ts, 0x10 if idr else 0x00)
        nonce = b"\x00\x00\x00\x00" + self._counter.to_bytes(8, "little")
        self._counter += 1
        return head + self._aead.encrypt(nonce, avcc, head)


SR, SPF = 44100, 352                 # sample rate, samples per RTP packet
PACKET_BYTES = SPF * 4               # stereo, 16-bit


async def audio_stream(self, proc: subprocess.Popen, base_ntp: int, lead_samples: int, opts) -> None:
    """Send PCM as encrypted RTP over UDP plus 1 s sync packets.
    Sample n has RTP time n + lead and plays at base_ntp + (n + lead) / SR on the TV's clock."""
    from pyatv.protocols.raop.packets import AudioPacketHeader, SyncPacket
    from pyatv.protocols.raop.timing import ntp2parts
    loop = asyncio.get_running_loop()
    ip = self.rtsp.connection.remote_ip
    data_t, _ = await loop.create_datagram_endpoint(asyncio.DatagramProtocol, remote_addr=(ip, self.context.server_port))
    ctl_t = self._aircast_ctl
    ssrc = self.rtsp.session_id & 0xFFFFFFFF
    n, seq, first, last_sync = 0, 0, True, -1.0

    def send_sync(first_sync: bool):
        t = base_ntp + (n * (1 << 32)) // SR + int(live_offset_ms(opts) / 1000 * (1 << 32))
        sec, frac = ntp2parts(t)
        pkt = SyncPacket.encode(0x90 if first_sync else 0x80, 0xD4, 0x0007,
                                n & 0xFFFFFFFF, sec, frac, (n + lead_samples) & 0xFFFFFFFF)
        ctl_t.sendto(pkt, (ip, self.context.control_port))

    try:
        while True:
            chunk = await loop.run_in_executor(None, proc.stdout.read, PACKET_BYTES)
            if not chunk:
                break
            while len(chunk) < PACKET_BYTES:
                more = await loop.run_in_executor(None, proc.stdout.read, PACKET_BYTES - len(chunk))
                if not more:
                    chunk += b"\x00" * (PACKET_BYTES - len(chunk))
                    break
                chunk += more
            due = self._aircast_wall0 + n / SR + min(0, live_offset_ms(opts)) / 1000 - 0.4
            wait = due - time.time()
            if wait > 0:
                await asyncio.sleep(wait)
            now = time.time()
            if now - last_sync >= 0.5:
                send_sync(first)
                last_sync = now
            hdr = AudioPacketHeader.encode(0x80, 0xE0 if first else 0x60, seq, (n + lead_samples) & 0xFFFFFFFF, ssrc)
            await self.send_audio_packet(data_t, hdr, chunk)
            first = False
            seq = (seq + 1) & 0xFFFF
            n += SPF
    finally:
        data_t.close()


_OFFSET_FILE = os.path.join(os.environ.get("AIRCAST_HOME") or os.path.dirname(os.path.abspath(__file__)), "av_offset.txt")
_offset_cache = {"t": 0.0, "v": None}


def live_offset_ms(opts) -> int:
    """Audio delay in ms (negative = earlier). Read from av_offset.txt each second so it can be tuned live."""
    now = time.time()
    if now - _offset_cache["t"] >= 1.0:
        _offset_cache["t"] = now
        try:
            v = int(float(open(_OFFSET_FILE).read().strip() or 0))
        except (OSError, ValueError):
            v = opts.av_offset
        if v != _offset_cache["v"]:
            log(opts, f"audio offset now {v} ms")
        _offset_cache["v"] = v
    return _offset_cache["v"] if _offset_cache["v"] is not None else opts.av_offset


def session_ts() -> int:
    """Q32.32 wall-clock time WITHOUT the 1900 epoch (what the receiver expects in video packets)."""
    return ntp_now() - EPOCH_SHIFT


# ------------------------------------------------------------- session
async def mirror_session(self, timing_port: int, opts) -> None:
    """Runs inside pyatv's AirPlay context (NTP timing server + RTSP connection)."""
    from pyatv.auth.hap_channel import setup_channel
    from pyatv.protocols.airplay.channels import EventChannel

    self._verifier = await verify_connection(self.context.credentials, self.rtsp.connection)
    shared = self._verifier.srp._shared  # raw 32-byte X25519 pair-verify secret
    ip = self.rtsp.connection.remote_ip

    r = await self.rtsp.setup(body={
        "deviceID": "AA:BB:CC:DD:EE:FF", "macAddress": "AA:BB:CC:DD:EE:FF", "sessionUUID": str(uuid4()).upper(),
        "name": "AirCast", "model": "Windows", "sourceVersion": "770.8.1", "osBuildVersion": "21F79",
        "isScreenMirroringSession": True, "updateSessionRequest": False, "combinedGetInfoWithControlSetup": True,
        "timingProtocol": "NTP", "timingPort": timing_port})
    sess = decode_bplist_from_body(r) if r.body else {}
    log(opts, f"SETUP session: {r.code} {sess}")
    if sess.get("eventPort"):
        for _ in range(5):
            try:
                self.event_channel, _ = await setup_channel(EventChannel, self._verifier, ip, sess["eventPort"],
                                                            v2.EVENTS_SALT, v2.EVENTS_READ_INFO, v2.EVENTS_WRITE_INFO)
                break
            except ConnectionRefusedError:
                await asyncio.sleep(1)

    lead_ms = opts.lead or (500 if opts.file else LEAD_MS)
    conn_id = random.getrandbits(63)
    r = await self.rtsp.setup(body={"streams": [{
        "type": 110, "streamConnectionID": conn_id, "latencyMs": lead_ms,
        "timestampInfo": [{"name": n} for n in ("SubSu", "BePxT", "AfPxT", "BefEn", "EmEnc")]}]})
    data_port = decode_bplist_from_body(r)["streams"][0]["dataPort"]
    log(opts, f"SETUP mirror stream: dataPort {data_port}")

    use_audio = bool(opts.file) and opts.audio_track >= 0
    if use_audio:
        loop = asyncio.get_running_loop()
        self._aircast_ctl, _ = await loop.create_datagram_endpoint(
            asyncio.DatagramProtocol, local_addr=(self.rtsp.connection.local_ip, 0))
        ctl_port = self._aircast_ctl.get_extra_info("socket").getsockname()[1]
        await self.setup_audio_stream(ctl_port)
        log(opts, f"SETUP audio stream: dataPort {self.context.server_port} controlPort {self.context.control_port}")

    reader, writer = await asyncio.open_connection(ip, data_port)
    try:
        rec = await asyncio.wait_for(self.rtsp.record(), 8)
        log(opts, f"RECORD: {rec.code}")
    except Exception as e:  # noqa: BLE001
        log(opts, f"RECORD: no answer ({type(e).__name__})")
    await self.start_feedback()  # POST /feedback every 2 s

    sealer = FrameSealer(shared, conn_id)
    w, h = map(int, opts.size.split("x"))
    trailer = bytes.fromhex(opts.trailer) if opts.trailer != "none" else b""
    lead = int(lead_ms / 1000 * (1 << 32))
    audio_proc = audio_task = None
    if opts.file:
        fps = probe_fps(opts.file)
        opts.fps = int(round(fps))
        frame_ticks = (1 << 32) / fps
        proc = start_file_video(opts.file, opts.start, opts.size, opts.bitrate, fps, opts.subs)
        self._aircast_wall0 = time.time() + 1.5          # media t=0 is released at this wall time
        base_ntp = ntp_now() + int(1.5 * (1 << 32))       # ...and plays on the TV at base + lead
        base_unix = base_ntp - EPOCH_SHIFT
        if use_audio:
            audio_proc = start_file_audio(opts.file, opts.start, opts.audio_track, opts.volume)
            audio_task = asyncio.ensure_future(audio_stream(self, audio_proc, base_ntp, lead_ms * SR // 1000, opts))
    else:
        proc = start_encoder(opts.size, opts.fps, opts.window, opts.bitrate, opts.pattern)
    sent_codec, frames, t0, last_hb = None, 0, time.time(), 0.0

    async def watch_close():
        await reader.read()  # returns when the TV closes the connection
        log(opts, "TV closed the video connection")
    closer = asyncio.ensure_future(watch_close())
    stop_req = threading.Event()
    if opts.control:
        def read_stdin():
            for line in sys.stdin:
                if line.strip().lower() in ("q", "quit", "stop"):
                    stop_req.set()
                    return
            stop_req.set()  # parent went away
        threading.Thread(target=read_stdin, daemon=True).start()
    what = os.path.basename(opts.file) if opts.file else "screen"
    print(f"Casting {what} to {opts.tv} ({opts.size}, {opts.fps} fps{', with audio' if use_audio else ''}). Ctrl+C to stop.", flush=True)
    try:
        async for au in access_units(proc):
            if closer.done() or stop_req.is_set():
                break
            if opts.file:
                ts = base_unix + int(frames * frame_ticks) + lead
                wait = self._aircast_wall0 + frames / fps - 0.15 - time.time()
                if wait > 0:
                    await asyncio.sleep(wait)
                elif opts.progress and wait < -3 and time.time() - getattr(self, "_aircast_behind_t", 0) > 5:
                    self._aircast_behind_t = time.time()
                    print(f"@behind {-wait:.1f}", flush=True)  # the network can't keep up
            else:
                ts = session_ts() + lead
            sps = next((n for n in au if n[0] & 0x1F == 7), None)
            pps = next((n for n in au if n[0] & 0x1F == 8), None)
            vcl = [n for n in au if n[0] & 0x1F not in (6, 7, 8, 9)]
            if not vcl:
                continue
            idr = any(n[0] & 0x1F == 5 for n in vcl)
            if idr and sps and pps and sent_codec != (sps, pps):
                writer.write(codec_packet(sps, pps, ts, w, h, trailer))
                sent_codec = (sps, pps)
            if sent_codec is None:
                if opts.file:
                    frames += 1  # keep media time ticking even for skipped frames
                continue  # wait for the first keyframe
            avcc = b"".join(struct.pack(">I", len(n)) + n for n in vcl)
            writer.write(sealer.frame(avcc, ts, idr))
            now = time.time()
            if now - last_hb >= 1.0:
                writer.write(heartbeat(ts))
                last_hb = now
            await writer.drain()
            frames += 1
            if opts.progress and opts.file and frames % max(1, int(round(fps))) == 0:
                print(f"@pos {frames / fps:.2f}", flush=True)
            if frames % (opts.fps * 10) == 0:
                log(opts, f"{frames} frames, {frames / (now - t0):.1f} fps")
            if opts.seconds and now - t0 > opts.seconds:
                break
    finally:
        proc.kill()
        if audio_proc:
            audio_proc.kill()
        if audio_task:
            audio_task.cancel()
        closer.cancel()
        writer.close()
        try:
            await asyncio.wait_for(self.rtsp.exchange("TEARDOWN", body={"streams": [{"type": 110}] + ([{"type": 96}] if use_audio else [])}), 3)
        except Exception:  # noqa: BLE001
            pass


def log(opts, msg: str) -> None:
    if opts.verbose:
        print(msg, flush=True)


class _Stop(Exception):
    pass


async def main(opts):
    async def entry(self, timing_port, url, position=0.0):
        await mirror_session(self, timing_port, opts)
        raise _Stop()

    v2.AirPlayV2.play_url = entry
    if opts.standby:
        # Warm start for the app: libraries are loaded and the TV is found ahead of time; the
        # video to play arrives as one JSON line on stdin when the user presses Play.
        conf = await aircast.find_tv(opts.tv)

        async def cached_find(tv: str):
            return conf
        aircast.find_tv = cached_find
        print("@ready", flush=True)
        line = await asyncio.get_running_loop().run_in_executor(None, sys.stdin.readline)
        if not line.strip() or line.strip() == "q":
            return
        for k, v in json.loads(line).items():
            setattr(opts, k, v)
        print("@go", flush=True)
    atv = await aircast.connect(opts.tv)
    try:
        await atv.stream.play_url("mirror://")
    except _Stop:
        pass
    finally:
        atv.close()
    print("Mirroring stopped.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Mirror this PC's screen to an AirPlay 2 TV.")
    ap.add_argument("--tv", default=None, help="TV IP or name (default: the paired default TV)")
    ap.add_argument("--size", default="1920x1080")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--bitrate", default="10M")
    ap.add_argument("--window", default=None, help="mirror only the window with this exact title")
    ap.add_argument("--pattern", default=None, help="send a labelled test pattern instead of the screen")
    ap.add_argument("--trailer", default="02000000", help="hex bytes after the avcC record, or 'none'")
    ap.add_argument("--file", default=None, help="play this video file instead of mirroring the screen")
    ap.add_argument("--start", default="0", help="start position in the file, e.g. 0:42:10")
    ap.add_argument("--audio-track", type=int, default=0, help="audio track number in the file (0 = first, -1 = no audio)")
    ap.add_argument("--volume", type=float, default=1.0, help="audio volume multiplier")
    ap.add_argument("--av-offset", type=int, default=-1000, help="ms to delay audio vs video (negative = earlier); tuned for the Element/Xumo TV")
    ap.add_argument("--lead", type=int, default=0, help="playback delay in ms (default 500 for files, 100 for screen)")
    ap.add_argument("--seconds", type=int, default=0, help="stop after N seconds (0 = until Ctrl+C)")
    ap.add_argument("--subs", default=None, help="draw this .srt subtitle file onto the picture")
    ap.add_argument("--progress", action="store_true", help="print '@pos <seconds>' once a second (for the app)")
    ap.add_argument("--control", action="store_true", help="stop cleanly when 'q' arrives on stdin (for the app)")
    ap.add_argument("--standby", action="store_true", help="load everything, then wait for a JSON line of options on stdin (for the app)")
    ap.add_argument("-v", "--verbose", action="store_true")
    o = ap.parse_args()
    o.tv = o.tv or aircast.default_tv()
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        asyncio.run(main(o))
    except KeyboardInterrupt:
        print("\nStopped.")
