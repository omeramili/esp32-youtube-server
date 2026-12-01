#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ESP32 YouTube Free Cloud Transcoder Server
Chạy miễn phí 24/7 trên Hugging Face Spaces (Docker) / Render / Koyeb hoặc chạy nội bộ trên PC.
Chức năng:
  - GET  /               : Trang kiểm tra trạng thái & nạp cookies.txt (nếu cần vượt bot YouTube)
  - GET  /api/search     : Tìm kiếm bài hát YouTube trả về JSON gọn nhẹ cho Web điện thoại / ESP32
  - GET  /api/resolve    : Lấy tiêu đề chuẩn + link từ URL hoặc từ khóa bất kỳ
  - GET  /stream         : Trả về luồng nhị phân 'YTFR' trộn sẵn Hình (160x80 JPEG) + Tiếng (22050Hz IMA-ADPCM)
"""

import array
import json
import os
import queue
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from typing import Dict, Iterator, List, Optional, Tuple

from flask import Flask, Response, jsonify, request
import yt_dlp

app = Flask(__name__)

SCREEN_W = 160
SCREEN_H = 80

MAGIC = b"YTFR"
PKT_JPEG = 0x01
PKT_AUDIO_ADPCM = 0x03
PKT_CMD = 0x10

COOKIE_PATH = os.environ.get("YT_COOKIE_FILE", "/tmp/yt_data/cookies.txt")
ADMIN_PIN = os.environ.get("ADMIN_PIN", "")
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

if os.environ.get("YT_COOKIES") and not os.path.isfile(COOKIE_PATH):
    os.makedirs(os.path.dirname(COOKIE_PATH), exist_ok=True)
    with open(COOKIE_PATH, "w", encoding="utf-8") as _cf:
        _cf.write(os.environ["YT_COOKIES"])


def find_ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    for cand in (r"K:\ffmpeg\bin\ffmpeg.exe", r"C:\ffmpeg\bin\ffmpeg.exe"):
        if os.path.isfile(cand):
            return cand
    return "ffmpeg"


FFMPEG_BIN = find_ffmpeg()

# Bảng chuẩn IMA-ADPCM (khớp 100% từng bit với bộ giải mã C++ trên ESP32)
INDEX_TABLE = (-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8)
STEP_TABLE = (
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17,
    19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
    50, 55, 60, 66, 73, 80, 88, 97, 107, 118,
    130, 143, 157, 173, 190, 209, 230, 253, 279, 307,
    337, 371, 408, 449, 494, 544, 598, 658, 724, 796,
    876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066,
    2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871, 5358,
    5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899,
    15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767,
)


def encode_ima_adpcm_block(pcm_s16le: bytes, pred: int, idx: int) -> Tuple[bytes, int, int]:
    """Mã hóa mảng PCM 16-bit signed LE (số mẫu chẵn) sang gói IMA-ADPCM có header 4-byte."""
    samples = array.array("h")
    samples.frombytes(pcm_s16le)
    if sys_big_endian := (array.array("H", [1]).tobytes() == b"\x00\x01"):
        samples.byteswap()

    n = len(samples)
    if n % 2 == 1:
        samples.append(samples[-1] if n > 0 else 0)
        n += 1

    header = struct.pack("<hBB", pred, idx, 0)
    out = bytearray(n // 2)
    step_tbl = STEP_TABLE
    idx_tbl = INDEX_TABLE

    oi = 0
    for i in range(0, n, 2):
        # Sample chẵn -> low nibble
        s0 = samples[i]
        step = step_tbl[idx]
        diff = s0 - pred
        if diff < 0:
            sign = 8
            diff = -diff
        else:
            sign = 0
        code = 0
        vpdiff = step >> 3
        if diff >= step:
            code |= 4
            diff -= step
            vpdiff += step
        step >>= 1
        if diff >= step:
            code |= 2
            diff -= step
            vpdiff += step
        step >>= 1
        if diff >= step:
            code |= 1
            vpdiff += step
        pred = (pred - vpdiff) if sign else (pred + vpdiff)
        if pred > 32767:
            pred = 32767
        elif pred < -32768:
            pred = -32768
        nib0 = code | sign
        idx += idx_tbl[nib0]
        if idx < 0:
            idx = 0
        elif idx > 88:
            idx = 88

        # Sample lẻ -> high nibble
        s1 = samples[i + 1]
        step = step_tbl[idx]
        diff = s1 - pred
        if diff < 0:
            sign = 8
            diff = -diff
        else:
            sign = 0
        code = 0
        vpdiff = step >> 3
        if diff >= step:
            code |= 4
            diff -= step
            vpdiff += step
        step >>= 1
        if diff >= step:
            code |= 2
            diff -= step
            vpdiff += step
        step >>= 1
        if diff >= step:
            code |= 1
            vpdiff += step
        pred = (pred - vpdiff) if sign else (pred + vpdiff)
        if pred > 32767:
            pred = 32767
        elif pred < -32768:
            pred = -32768
        nib1 = code | sign
        idx += idx_tbl[nib1]
        if idx < 0:
            idx = 0
        elif idx > 88:
            idx = 88

        out[oi] = nib0 | (nib1 << 4)
        oi += 1

    return header + bytes(out), pred, idx


def make_packet(pkt_type: int, payload: bytes) -> bytes:
    return MAGIC + struct.pack("<BH", pkt_type, len(payload)) + payload


def to_ascii_vn(text: str) -> str:
    if not text:
        return ""
    text = text.replace("đ", "d").replace("Đ", "D")
    norm = unicodedata.normalize("NFD", text)
    s = "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")
    return "".join(ch if 0x20 <= ord(ch) <= 0x7E else " " for ch in s).strip()


_WARP_CACHE: Tuple[float, str] = (0.0, "")
_WARP_LOCK = threading.Lock()
_WARP_PROC: Optional[subprocess.Popen] = None


def _probe_warp_once() -> bool:
    try:
        from curl_cffi import requests as cf_req
        r = cf_req.get(
            "https://www.cloudflare.com/cdn-cgi/trace",
            proxies={"http": "http://127.0.0.1:40001", "https": "http://127.0.0.1:40001"},
            timeout=3,
        )
        return r.status_code == 200 and "warp=on" in r.text
    except Exception:
        return False


def _ensure_warp_process() -> bool:
    global _WARP_PROC
    if os.name != "posix" or not shutil.which("wireproxy"):
        return False
    conf_path = "/tmp/wireproxy.conf"
    if not os.path.isfile(conf_path) and shutil.which("wgcf"):
        try:
            subprocess.run(["wgcf", "register", "--accept-tos"], cwd="/tmp", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            subprocess.run(["wgcf", "generate"], cwd="/tmp", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            prof = "/tmp/wgcf-profile.conf"
            if os.path.isfile(prof):
                with open(prof, "r", encoding="utf-8") as f:
                    txt = f.read()
                if "PersistentKeepalive" not in txt:
                    txt += "\nPersistentKeepalive = 20\n"
                txt += "\n[Socks5]\nBindAddress = 127.0.0.1:40000\n[http]\nBindAddress = 127.0.0.1:40001\n"
                with open(conf_path, "w", encoding="utf-8") as f:
                    f.write(txt)
        except Exception:
            return False
    if not os.path.isfile(conf_path):
        return False
    try:
        if _WARP_PROC is not None and _WARP_PROC.poll() is None:
            _WARP_PROC.kill()
        else:
            subprocess.run(["pkill", "-x", "wireproxy"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass
    try:
        _WARP_PROC = subprocess.Popen(
            ["wireproxy", "-c", conf_path],
            cwd="/tmp",
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception:
        return False
    for _ in range(8):
        time.sleep(0.5)
        if _probe_warp_once():
            return True
    return False


def get_warp_proxy() -> str:
    """Return http://127.0.0.1:40001 if local wireproxy WARP tunnel is active and passing traffic."""
    global _WARP_CACHE
    now = time.time()
    ts, cached_p = _WARP_CACHE
    ttl = 45 if cached_p else 10
    if now - ts < ttl:
        return cached_p
    with _WARP_LOCK:
        ts, cached_p = _WARP_CACHE
        if time.time() - ts < (45 if cached_p else 10):
            return cached_p
        ok = _probe_warp_once()
        if not ok:
            ok = _ensure_warp_process()
        proxy = "http://127.0.0.1:40001" if ok else ""
        _WARP_CACHE = (time.time(), proxy)
        return proxy


def base_ydl_opts(use_proxy: bool = True) -> Dict:
    opts: Dict = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 10,
        "remote_components": ["ejs:github"],
        "js_runtimes": {"deno": {}},
    }
    if os.path.isfile(COOKIE_PATH) and os.path.getsize(COOKIE_PATH) > 32:
        opts["cookiefile"] = COOKIE_PATH
    if use_proxy:
        wp = get_warp_proxy()
        if wp:
            opts["proxy"] = wp
    return opts


def _http_get(url: str, timeout: int = 7, headers: Optional[Dict[str, str]] = None) -> Tuple[int, bytes]:
    hdrs = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36",
        "Accept": "application/json,text/html,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if headers:
        hdrs.update(headers)
    wp = get_warp_proxy()
    try:
        from curl_cffi import requests as cf_req
        proxies = {"http": wp, "https": wp} if wp else None
        r = cf_req.get(url, headers=hdrs, impersonate="chrome", proxies=proxies, timeout=timeout)
        return r.status_code, r.content
    except Exception:
        req = urllib.request.Request(url, headers=hdrs)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()


_INV_CACHE: Tuple[float, List[str]] = (0.0, [
    "https://yt.chocolatemoo53.com",
    "https://inv.nadeko.net",
    "https://invidious.nerdvpn.de",
    "https://yewtu.be",
])


def _get_invidious_hosts() -> List[str]:
    global _INV_CACHE
    now = time.time()
    ts, hosts = _INV_CACHE
    if now - ts < 900 and len(hosts) > 4:
        return hosts
    found: List[str] = ["https://yt.chocolatemoo53.com"]
    try:
        st, raw = _http_get("https://api.invidious.io/instances.json?sort_by=health", timeout=5)
        if st == 200:
            data = json.loads(raw.decode("utf-8", "ignore"))
            for entry in data:
                if not isinstance(entry, list) or len(entry) < 2:
                    continue
                domain, meta = entry[0], entry[1] or {}
                if meta.get("type") == "https" and domain:
                    u = f"https://{domain.strip('/')}"
                    if u not in found:
                        found.append(u)
                    if len(found) >= 10:
                        break
    except Exception:
        pass
    for fallback in ("https://inv.nadeko.net", "https://invidious.nerdvpn.de", "https://yewtu.be"):
        if fallback not in found:
            found.append(fallback)
    _INV_CACHE = (now, found)
    return found


def _extract_yt_id(url_or_q: str) -> str:
    s = url_or_q.strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", s):
        return s
    m = re.search(r"(?:v=|youtu\.be/|/shorts/|/live/|/embed/)([A-Za-z0-9_-]{11})", s)
    if m:
        return m.group(1)
    try:
        so = base_ydl_opts()
        so.pop("cookiefile", None)
        so["extract_flat"] = True
        so["skip_download"] = True
        with yt_dlp.YoutubeDL(so) as ydl:
            info = ydl.extract_info(f"ytsearch1:{s}", download=False)
            entries = [e for e in (info.get("entries") or []) if e]
            if entries and entries[0].get("id"):
                return str(entries[0]["id"])
    except Exception:
        pass
    return ""


def _probe_stream_ok(url: str) -> bool:
    if not url:
        return False
    try:
        st, body = _http_get(url, timeout=5, headers={"Range": "bytes=0-127"})
        return st in (200, 206) and len(body) > 0
    except Exception:
        return False


def extract_invidious_streams(url_or_q: str, trace: Optional[List[str]] = None) -> Tuple[str, str, str, int, str]:
    vid = _extract_yt_id(url_or_q)
    if not vid:
        raise RuntimeError("Khong tim thay video ID YouTube")

    last_err: Optional[Exception] = None
    for host in _get_invidious_hosts():
        try:
            st, raw = _http_get(f"{host}/api/v1/videos/{vid}", timeout=6)
            if st != 200:
                if trace is not None:
                    trace.append(f"{host}: HTTP {st}")
                continue
            d = json.loads(raw.decode("utf-8", "ignore"))
            title = d.get("title") or "YouTube"
            duration = int(d.get("lengthSeconds") or 0)
            thumbs = d.get("videoThumbnails") or []
            thumb = thumbs[0].get("url", "") if thumbs else f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
            if thumb.startswith("/"):
                thumb = f"{host}{thumb}"

            af = d.get("adaptiveFormats") or []
            fs = d.get("formatStreams") or []

            a_cand = None
            for pref_itag in ("140", "139", "251", "249"):
                a_cand = next((x for x in af if str(x.get("itag")) == pref_itag), None)
                if a_cand:
                    break
            if not a_cand:
                a_cand = next((x for x in af if "audio/" in (x.get("type") or "")), None)

            v_cand = None
            for pref_itag in ("160", "133", "134", "278", "242", "243"):
                v_cand = next((x for x in af if str(x.get("itag")) == pref_itag), None)
                if v_cand:
                    break
            if not v_cand:
                v_cand = next((x for x in af if "video/" in (x.get("type") or "")), None)

            if not (a_cand and v_cand) and fs:
                mux = next((x for x in fs if str(x.get("itag")) == "18"), fs[0])
                m_itag = str(mux.get("itag") or "")
                proxy_u = f"{host}/latest_version?id={vid}&itag={m_itag}&local=true" if m_itag else ""
                for candidate_u in (proxy_u, mux.get("url") or ""):
                    if _probe_stream_ok(candidate_u):
                        return (title, candidate_u, candidate_u, duration, thumb)

            if not a_cand:
                if trace is not None:
                    trace.append(f"{host}: no audio format")
                continue

            a_itag = str(a_cand.get("itag") or "")
            v_itag = str(v_cand.get("itag") or "") if v_cand else ""
            a_proxy = f"{host}/latest_version?id={vid}&itag={a_itag}&local=true" if a_itag else ""
            v_proxy = f"{host}/latest_version?id={vid}&itag={v_itag}&local=true" if v_itag else ""

            if a_proxy and _probe_stream_ok(a_proxy):
                v_final = ""
                for v_pref in ("133", "134", "242", "160", "243", "278"):
                    vc = next((x for x in af if str(x.get("itag")) == v_pref), None)
                    if not vc:
                        continue
                    vp = f"{host}/latest_version?id={vid}&itag={v_pref}&local=true"
                    if _probe_stream_ok(vp):
                        v_final = vp
                        break
                if not v_final:
                    v_final = ""
                return (title, v_final, a_proxy, duration, thumb)

            a_direct = a_cand.get("url") or ""
            v_direct = (v_cand.get("url") if v_cand else "") or a_direct
            if _probe_stream_ok(a_direct):
                return (title, v_direct, a_direct, duration, thumb)
            if trace is not None:
                trace.append(f"{host}: probe failed (af={len(af)}, fs={len(fs)})")
        except Exception as exc:
            last_err = exc
            if trace is not None:
                trace.append(f"{host}: {exc}")
            continue
    raise RuntimeError(str(last_err) if last_err else "Invidious fallback failed")


@app.after_request
def add_cors_headers(resp: Response) -> Response:
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return resp


@app.route("/", methods=["GET"])
def index_page() -> str:
    has_cookie = os.path.isfile(COOKIE_PATH) and os.path.getsize(COOKIE_PATH) > 32
    return f"""<!doctype html>
<html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ESP32 YouTube Cloud Server</title>
<style>
body{{background:#121212;color:#eee;font-family:system-ui,sans-serif;max-width:640px;margin:24px auto;padding:0 16px}}
.card{{background:#1e1e1e;border:1px solid #333;border-radius:12px;padding:16px;margin-bottom:16px}}
input,textarea,button{{width:100%;box-sizing:border-box;padding:10px;border-radius:8px;border:1px solid #444;background:#2a2a2a;color:#fff;margin-top:8px}}
button{{background:#cc0000;border:none;font-weight:bold;cursor:pointer}}
.ok{{color:#69f0ae}}
</style></head><body>
<div class="card">
  <h2>📺 ESP32 YouTube Cloud Server</h2>
  <p class="ok">● Trạng thái: Đang hoạt động sẵn sàng</p>
  <p>Cookies YouTube: <b>{"Đã nạp" if has_cookie else "Chưa nạp (Tùy chọn)"}</b></p>
  <p><small>Copy địa chỉ trang web này dán vào ô <b>Cloud Server URL</b> trong trang cài đặt của ESP32.</small></p>
</div>
<div class="card">
  <h3>🍪 Nạp cookies.txt (Chỉ cần nếu YouTube chặn IP Cloud)</h3>
  <form method="POST" action="/api/cookies">
    <input name="pin" type="password" placeholder="Mã PIN quản trị (nếu có đặt ADMIN_PIN)">
    <textarea name="cookies" rows="5" placeholder="# Netscape HTTP Cookie File..."></textarea>
    <button type="submit">Lưu Cookies</button>
  </form>
</div>
</body></html>"""


@app.route("/api/diag", methods=["GET"])
def api_diag():
    q = (request.args.get("q") or "https://www.youtube.com/watch?v=jNQXAC9IVRw").strip()
    c_arg = (request.args.get("client") or "default").strip()
    use_cookie = (request.args.get("cookie") or "1") == "1"
    has_cookie = os.path.isfile(COOKIE_PATH) and os.path.getsize(COOKIE_PATH) > 32
    deno_path = shutil.which("deno")

    if c_arg == "invidious":
        trace: List[str] = []
        try:
            t0 = time.time()
            title, v_u, a_u, dur, _ = extract_invidious_streams(q, trace=trace)
            return jsonify({
                "ok": True,
                "mode": "invidious",
                "warp": get_warp_proxy(),
                "elapsed": round(time.time() - t0, 2),
                "title": title,
                "dur": dur,
                "v_url": v_u[:120],
                "a_url": a_u[:120],
                "trace": trace,
            })
        except Exception as exc:
            return jsonify({"ok": False, "mode": "invidious", "warp": get_warp_proxy(), "err": str(exc)[:400], "trace": trace})

    if c_arg == "stream":
        try:
            title, v_u, a_u, dur, _ = extract_media_streams(q)
            wp = get_warp_proxy()
            net = ["-user_agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/134.0.0.0"]
            if wp:
                net = ["-http_proxy", wp, *net]
            v_r, v_w = os.pipe()
            v_tot = [0]
            v_err = [""]
            def _r():
                try:
                    while True:
                        b = os.read(v_r, 4096)
                        if not b: break
                        v_tot[0] += len(b)
                except Exception as ex:
                    v_err[0] = str(ex)
                finally:
                    try: os.close(v_r)
                    except Exception: pass
            t_r = threading.Thread(target=_r, daemon=True)
            t_r.start()
            cmd = [
                FFMPEG_BIN, "-hide_banner", "-loglevel", "warning",
                "-t", "4", "-readrate", "1.15", *net, "-i", v_u,
                "-t", "4", "-readrate", "1.15", *net, "-i", a_u,
                "-map", "1:a:0", "-ac", "1", "-ar", "22050", "-f", "s16le", "pipe:1",
                "-map", "0:v:0", "-vf", f"scale={SCREEN_W}:{SCREEN_H}:force_original_aspect_ratio=increase,crop={SCREEN_W}:{SCREEN_H},setsar=1",
                "-r", "10", "-pix_fmt", "yuvj420p", "-q:v", "11", "-f", "image2pipe", "-vcodec", "mjpeg",
                f"pipe:{v_w}",
            ]
            pr = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(v_w,))
            os.close(v_w)
            out_b, err_b = pr.communicate(timeout=25)
            t_r.join(timeout=2)
            return jsonify({
                "ok": pr.returncode == 0,
                "rc": pr.returncode,
                "pcm_bytes": len(out_b),
                "pipe_jpg_bytes": v_tot[0],
                "v_err": v_err[0],
                "v_url": v_u[:100],
                "a_url": a_u[:100],
                "stderr": err_b.decode("utf-8", "ignore")[-500:],
            })
        except Exception as exc:
            return jsonify({"ok": False, "err": str(exc)[:400]})

    logs: List[str] = []

    class CapLog:
        def debug(self, msg):
            logs.append(str(msg))
        def warning(self, msg):
            logs.append("WARN: " + str(msg))
        def error(self, msg):
            logs.append("ERR: " + str(msg))

    opts = base_ydl_opts()
    opts["quiet"] = False
    opts["verbose"] = True
    opts["logger"] = CapLog()
    if not use_cookie:
        opts.pop("cookiefile", None)
    if c_arg != "default":
        opts["extractor_args"] = {"youtube": {"player_client": [c_arg]}}
    res = {}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(q, download=False)
            fmts = info.get("formats") or []
            res = {
                "ok": True,
                "title": info.get("title"),
                "formats": len(fmts),
                "sample": [(f.get("format_id"), f.get("ext"), f.get("vcodec"), f.get("acodec")) for f in fmts[:5]],
            }
    except Exception as exc:
        res = {"ok": False, "err": str(exc)[:400]}
    return jsonify({
        "yt_dlp": getattr(yt_dlp.version, "__version__", "?"),
        "deno": deno_path,
        "warp": get_warp_proxy(),
        "has_cookie": bool(use_cookie and has_cookie),
        "client": c_arg,
        "result": res,
        "logs": logs[-35:],
    })


@app.route("/api/cookies", methods=["POST"])
def save_cookies():
    pin = (request.form.get("pin") or "").strip()
    if ADMIN_PIN and pin != ADMIN_PIN:
        return "Sai ADMIN_PIN!", 403
    content = request.form.get("cookies") or ""
    os.makedirs(os.path.dirname(COOKIE_PATH), exist_ok=True)
    with open(COOKIE_PATH, "w", encoding="utf-8") as f:
        f.write(content)
    return '<meta http-equiv="refresh" content="1;url=/">Đã lưu cookies.txt thành công!'


@app.route("/api/search", methods=["GET"])
def api_search():
    q = (request.args.get("q") or "").strip()
    limit = min(15, max(1, int(request.args.get("limit") or 8)))
    if not q:
        return jsonify({"ok": False, "error": "Missing query"}), 400

    opts = base_ydl_opts()
    opts["extract_flat"] = True
    opts["skip_download"] = True

    try:
        items: List[Dict] = []
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"ytsearch{limit}:{q}", download=False)
            for it in info.get("entries") or []:
                if not it:
                    continue
                vid = it.get("id") or ""
                url = it.get("url") or (f"https://www.youtube.com/watch?v={vid}" if vid else "")
                if url and not url.startswith("http"):
                    url = f"https://www.youtube.com/watch?v={vid}"
                title = it.get("title") or "YouTube Video"
                items.append({
                    "id": vid,
                    "title": title,
                    "ascii_title": to_ascii_vn(title)[:48],
                    "url": url,
                    "channel": it.get("uploader") or it.get("channel") or "",
                    "duration": int(it.get("duration") or 0),
                })
        return jsonify({"ok": True, "items": items})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/resolve", methods=["GET"])
def api_resolve():
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"ok": False, "error": "Missing q"}), 400

    target = q if (q.startswith("http://") or q.startswith("https://") or "youtu" in q) else f"ytsearch1:{q}"
    opts = base_ydl_opts()
    opts["extract_flat"] = True
    opts["skip_download"] = True

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(target, download=False)
            if "entries" in info:
                entries = [e for e in (info.get("entries") or []) if e]
                if not entries:
                    return jsonify({"ok": False, "error": "Not found"}), 404
                info = entries[0]
            vid = info.get("id") or ""
            url = info.get("webpage_url") or info.get("url") or (f"https://www.youtube.com/watch?v={vid}" if vid else q)
            if vid and not url.startswith("http"):
                url = f"https://www.youtube.com/watch?v={vid}"
            title = info.get("title") or "YouTube Video"
            return jsonify({
                "ok": True,
                "id": vid,
                "title": title,
                "ascii_title": to_ascii_vn(title)[:48],
                "url": url,
                "duration": int(info.get("duration") or 0),
            })
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


STREAM_CACHE: Dict[str, Tuple[float, Tuple[str, str, str, int, str]]] = {}


def extract_media_streams(url_or_q: str) -> Tuple[str, str, str, int, str]:
    target = url_or_q.strip()
    if not (target.startswith("http://") or target.startswith("https://") or "youtu" in target):
        target = f"ytsearch1:{target}"

    now = time.time()
    cached = STREAM_CACHE.get(target)
    if cached and (now - cached[0] < 180):
        return cached[1]

    fmt = (
        "best[height<=360][acodec!=none][vcodec!=none]/"
        "best[height<=480][acodec!=none][vcodec!=none]/"
        "bestvideo[height<=360]+bestaudio/best"
    )
    has_cookie = os.path.isfile(COOKIE_PATH) and os.path.getsize(COOKIE_PATH) > 32

    # Khi chua nap cookies, thu Invidious truoc (chi ~3s, khong bi chan bot 429/403); khi co cookies uu tien yt-dlp
    if not has_cookie:
        try:
            res = extract_invidious_streams(url_or_q)
            STREAM_CACHE[target] = (time.time(), res)
            return res
        except Exception:
            pass

    attempts: List[Dict] = []
    if has_cookie:
        o1 = base_ydl_opts()
        o1["format"] = fmt
        attempts.append(o1)

    o_fast = base_ydl_opts()
    o_fast.pop("cookiefile", None)
    o_fast["format"] = fmt
    o_fast["extractor_args"] = {"youtube": {"player_client": ["mweb", "android_vr", "tv"]}}
    attempts.append(o_fast)

    last_err: Optional[Exception] = None
    for opts in attempts:
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(target, download=False)
                if "entries" in info:
                    entries = [e for e in (info.get("entries") or []) if e]
                    if not entries:
                        raise RuntimeError("Video not found")
                    info = entries[0]

                title = info.get("title") or "YouTube"
                duration = int(info.get("duration") or 0)
                thumb = info.get("thumbnail") or ""
                if "requested_formats" in info and info["requested_formats"]:
                    rf = info["requested_formats"]
                    v_url = rf[0].get("url", "")
                    a_url = rf[1].get("url", v_url) if len(rf) > 1 else v_url
                else:
                    v_url = info.get("url", "")
                    a_url = v_url
                if v_url:
                    res = (title, v_url, a_url, duration, thumb)
                    STREAM_CACHE[target] = (time.time(), res)
                    return res
        except Exception as exc:
            last_err = exc
            continue

    try:
        res = extract_invidious_streams(url_or_q)
        STREAM_CACHE[target] = (time.time(), res)
        return res
    except Exception as inv_exc:
        last_err = inv_exc

    raise RuntimeError(str(last_err) if last_err else "Stream extraction failed")


def fetch_thumbnail_jpeg(thumb_url: str) -> Optional[bytes]:
    if not thumb_url:
        return None
    cmd = [
        FFMPEG_BIN, "-hide_banner", "-loglevel", "error",
        "-i", thumb_url,
        "-vf", f"scale={SCREEN_W}:{SCREEN_H}:force_original_aspect_ratio=increase,crop={SCREEN_W}:{SCREEN_H}",
        "-frames:v", "1",
        "-pix_fmt", "yuvj420p",
        "-q:v", "6",
        "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
    ]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=6, creationflags=CREATE_NO_WINDOW)
        if res.returncode == 0 and res.stdout.startswith(b"\xff\xd8"):
            return res.stdout
    except Exception:
        pass
    return None


@app.route("/stream", methods=["GET"])
def stream_muxed():
    q = (request.args.get("url") or request.args.get("q") or "").strip()
    fps = min(20, max(6, int(request.args.get("fps") or 10)))
    vmode = (request.args.get("vmode") or "video").strip().lower()  # "video" or "audio"
    start_sec = max(0.0, float(request.args.get("ss") or 0.0))

    if not q:
        return "Missing url", 400

    def generate() -> Iterator[bytes]:
        # Tra HTTP 200 & goi khoi dong NGAY TUC THI (>600 bytes) de xa bo dem Proxy Render & ESP32 nhan ngay!
        nop_burst = make_packet(PKT_CMD, b"NOP") * 64
        yield nop_burst

        res_box: List[Optional[Tuple[str, str, str, int, str]]] = [None]
        err_box: List[Optional[str]] = [None]
        done_evt = threading.Event()

        def _resolve_bg() -> None:
            try:
                res_box[0] = extract_media_streams(q)
            except Exception as exc:
                err_box[0] = str(exc)
            finally:
                done_evt.set()

        threading.Thread(target=_resolve_bg, daemon=True).start()

        # Giu ket noi song moi 1.5 giay trong luc giai ma tren CPU Free cua Render
        while not done_evt.wait(timeout=1.5):
            yield nop_burst

        if err_box[0] or not res_box[0]:
            msg = to_ascii_vn(err_box[0] or "Loi lay luong YouTube")[:38]
            yield make_packet(PKT_CMD, f"ERR:{msg}".encode("utf-8"))
            return

        title, v_url, a_url, duration, thumb_url = res_box[0]
        ascii_title = to_ascii_vn(title)[:48]
        yield make_packet(PKT_CMD, f"TITLE:{ascii_title}".encode("utf-8"))
        yield make_packet(PKT_CMD, f"DUR:{duration}".encode("utf-8"))

        ss_args = ["-ss", f"{start_sec:.1f}"] if start_sec > 0.2 else []
        wp = get_warp_proxy()
        net_args = [
            "-readrate", "1.15",
            "-user_agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36",
            "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
        ]
        if wp:
            net_args = ["-http_proxy", wp, *net_args]

        jpg_queue: "queue.Queue[bytes]" = queue.Queue(maxsize=12)
        stop_evt = threading.Event()
        srv_sock: Optional[socket.socket] = None
        v_r_fd: Optional[int] = None
        v_w_fd: Optional[int] = None
        proc: Optional[subprocess.Popen] = None

        try:
            eff_audio_only = (vmode == "audio") or (not v_url)
            if eff_audio_only:
                # Che do sieu tiet kiem song: gui anh bia mau 160x80 + luong nhac ADPCM
                thumb_jpg = fetch_thumbnail_jpeg(thumb_url)
                if thumb_jpg and len(thumb_jpg) < 4088:
                    yield make_packet(PKT_JPEG, thumb_jpg)

                ff_cmd = [
                    FFMPEG_BIN, "-hide_banner", "-loglevel", "error",
                    *ss_args, *net_args, "-i", a_url,
                    "-vn", "-ac", "1", "-ar", "22050", "-f", "s16le", "pipe:1",
                ]
                pass_fds: Tuple[int, ...] = ()
            else:
                def _push_jpg_bytes(buf: bytearray, chunk: bytes) -> None:
                    buf.extend(chunk)
                    while True:
                        soi = buf.find(b"\xff\xd8")
                        if soi < 0:
                            if len(buf) > 1:
                                del buf[:-1]
                            break
                        if soi > 0:
                            del buf[:soi]
                        eoi = buf.find(b"\xff\xd9", 2)
                        if eoi < 0:
                            break
                        frame = bytes(buf[: eoi + 2])
                        del buf[: eoi + 2]
                        if 64 < len(frame) <= 4088:
                            if jpg_queue.full():
                                try:
                                    jpg_queue.get_nowait()
                                except queue.Empty:
                                    pass
                            jpg_queue.put_nowait(frame)

                if os.name == "posix":
                    v_r_fd, v_w_fd = os.pipe()
                    v_out_target = f"pipe:{v_w_fd}"
                    pass_fds = (v_w_fd,)

                    def _video_pipe_loop(r_fd: int) -> None:
                        buf = bytearray()
                        try:
                            while not stop_evt.is_set():
                                chunk = os.read(r_fd, 4096)
                                if not chunk:
                                    break
                                _push_jpg_bytes(buf, chunk)
                        except Exception:
                            pass
                        finally:
                            try:
                                os.close(r_fd)
                            except Exception:
                                pass

                    threading.Thread(target=_video_pipe_loop, args=(v_r_fd,), daemon=True).start()
                    v_r_fd = None  # owned by thread
                else:
                    srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    srv_sock.bind(("127.0.0.1", 0))
                    srv_sock.listen(1)
                    srv_sock.settimeout(1.0)
                    v_port = srv_sock.getsockname()[1]
                    v_out_target = f"tcp://127.0.0.1:{v_port}"
                    pass_fds = ()

                    def _video_reader_loop(listener: socket.socket) -> None:
                        conn = None
                        try:
                            while not stop_evt.is_set() and conn is None:
                                try:
                                    conn, _ = listener.accept()
                                except socket.timeout:
                                    continue
                            if conn is None:
                                return
                            conn.settimeout(1.0)
                            buf = bytearray()
                            while not stop_evt.is_set():
                                try:
                                    chunk = conn.recv(4096)
                                    if not chunk:
                                        break
                                    _push_jpg_bytes(buf, chunk)
                                except socket.timeout:
                                    continue
                        except Exception:
                            pass
                        finally:
                            if conn:
                                try:
                                    conn.close()
                                except Exception:
                                    pass

                    threading.Thread(target=_video_reader_loop, args=(srv_sock,), daemon=True).start()

                vf_str = f"scale={SCREEN_W}:{SCREEN_H}:force_original_aspect_ratio=increase,crop={SCREEN_W}:{SCREEN_H},setsar=1"
                if v_url == a_url:
                    ff_cmd = [
                        FFMPEG_BIN, "-hide_banner", "-loglevel", "error",
                        *ss_args, *net_args, "-i", v_url,
                        "-map", "0:a:0", "-ac", "1", "-ar", "22050", "-f", "s16le", "pipe:1",
                        "-map", "0:v:0", "-vf", vf_str, "-r", str(fps),
                        "-pix_fmt", "yuvj420p", "-q:v", "11", "-f", "image2pipe", "-vcodec", "mjpeg",
                        v_out_target,
                    ]
                else:
                    ff_cmd = [
                        FFMPEG_BIN, "-hide_banner", "-loglevel", "error",
                        *ss_args, *net_args, "-i", v_url,
                        *ss_args, *net_args, "-i", a_url,
                        "-map", "1:a:0", "-ac", "1", "-ar", "22050", "-f", "s16le", "pipe:1",
                        "-map", "0:v:0", "-vf", vf_str, "-r", str(fps),
                        "-pix_fmt", "yuvj420p", "-q:v", "11", "-f", "image2pipe", "-vcodec", "mjpeg",
                        v_out_target,
                    ]

            popen_kw = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.DEVNULL,
                "bufsize": 16384,
                "creationflags": CREATE_NO_WINDOW,
            }
            if pass_fds:
                popen_kw["pass_fds"] = pass_fds
            proc = subprocess.Popen(ff_cmd, **popen_kw)
            if v_w_fd is not None:
                try:
                    os.close(v_w_fd)
                except Exception:
                    pass
                v_w_fd = None

            pred = 0
            idx = 0
            # 2204 samples @ 22050 Hz = ~100ms per audio block (4408 bytes PCM -> 1106 bytes ADPCM)
            AUDIO_CHUNK_BYTES = 4408
            blocks_sent = 0
            thumb_repeat_bytes = fetch_thumbnail_jpeg(thumb_url) if eff_audio_only else None

            stdout = proc.stdout
            while stdout is not None:
                pcm = stdout.read(AUDIO_CHUNK_BYTES)
                if not pcm:
                    break
                if len(pcm) < 4:
                    break
                adpcm_payload, pred, idx = encode_ima_adpcm_block(pcm, pred, idx)
                yield make_packet(PKT_AUDIO_ADPCM, adpcm_payload)
                blocks_sent += 1

                if eff_audio_only:
                    if thumb_repeat_bytes and blocks_sent % 50 == 0 and len(thumb_repeat_bytes) < 4088:
                        yield make_packet(PKT_JPEG, thumb_repeat_bytes)
                else:
                    # Đẩy các khung hình JPEG tương ứng với mốc thời gian này (tối đa 3 khung/lần)
                    pushed = 0
                    while pushed < 3:
                        try:
                            jframe = jpg_queue.get_nowait()
                            yield make_packet(PKT_JPEG, jframe)
                            pushed += 1
                        except queue.Empty:
                            break

            if not eff_audio_only:
                for _ in range(12):
                    try:
                        yield make_packet(PKT_JPEG, jpg_queue.get_nowait())
                    except queue.Empty:
                        break

            if blocks_sent == 0:
                STREAM_CACHE.pop(q.strip(), None)
                STREAM_CACHE.pop(f"ytsearch1:{q.strip()}", None)
                yield make_packet(PKT_CMD, b"ERR:Loi nguon video, thu lai")
            else:
                yield make_packet(PKT_CMD, b"EOF")
        finally:
            stop_evt.set()
            if proc is not None:
                try:
                    proc.kill()
                except Exception:
                    pass
            if srv_sock is not None:
                try:
                    srv_sock.close()
                except Exception:
                    pass

    resp = Response(generate(), mimetype="application/octet-stream")
    resp.headers["Cache-Control"] = "no-cache, no-transform"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "7860"))
    print(f"[CLOUD-SERVER] Chay tai http://0.0.0.0:{port}")
    app.run(host="0.0.0.0", port=port, threaded=True)
