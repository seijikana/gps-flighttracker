#!/usr/bin/env python3
"""Zero 2 W の HDMI（カーナビ 480p 入力）に ADS-B レーダーを直接描く。

デスクトップもブラウザも使わず、pygame（SDL2 KMS/DRM）でフレームバッファに描画する。
- 航空機: readsb が書く data/aircraft.json を1秒ごとに読む
- 自車位置: gpsd（127.0.0.1:2947）。fix がなければ data/receiver.json
- 出発地・目的地・機種: adsbdb（キー不要）を1機1回だけ引き、enr.json に保存
- 地図: tiles/{z}/{x}/{y}.png（国土地理院 淡色、z8）を反転・減光して背景に焼き込む

環境変数:
  NAVI_SIZE=854x480   描画する論理解像度。HDMI のモード（cmdline の video=、例 1280x720）が
                      これと違えば SDL の SCALED で GPU 拡大する（CPU 負荷を増やさないため）
  NAVI_PREVIEW=out.png  画面に出さず、数秒描いて PNG に保存（確認用）
"""
import json
import math
import os
import queue
import signal
import socket
import threading
import time
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("NAVI_DATA", os.path.join(BASE, "data"))
TILES = os.path.join(BASE, "tiles")
FLAGS = os.path.join(BASE, "flags")
LOGOS = os.path.join(BASE, "logos")  # エアラインのロゴ {ICAO3}.png（Jxck-S/airline-logos 由来）
ENR_PATH = os.path.join(BASE, "enr.json")
W, H = (int(v) for v in os.environ.get("NAVI_SIZE", "854x480").split("x"))
PREVIEW = os.environ.get("NAVI_PREVIEW")
if not PREVIEW:
    os.environ.setdefault("SDL_VIDEODRIVER", "kmsdrm")
else:
    os.environ["SDL_VIDEODRIVER"] = "dummy"
os.environ["PYGAME_HIDE_SUPPORT_PROMPT"] = "1"

import pygame  # noqa: E402
import pygame.gfxdraw  # noqa: E402
from PIL import Image, ImageEnhance, ImageOps  # noqa: E402

FPS = 12
SWEEP_S = 4.2
RANGE_KM = 150
RINGS = (25, 50, 100, 150)
MX, MY = int(W * 0.04), int(H * 0.05)  # オーバースキャン用の余白
PANEL_W = 236
CX, CY = PANEL_W + MX + (W - PANEL_W - 2 * MX) // 2, H // 2
RADIUS = min((W - PANEL_W - 2 * MX) // 2, H // 2 - MY) - 14
KM_PX = RADIUS / RANGE_KM

ACCENT = (56, 242, 196)
INK = (215, 228, 234)
MUTE = (111, 135, 146)
WARN = (255, 181, 71)

AIRLINE = {"AXM": "AirAsia", "BOX": "AeroLogic", "CCA": "Air China", "UPS": "UPS", "CES": "China Eastern",
           "ANA": "ANA", "JAL": "JAL", "NCA": "Nippon Cargo", "DKH": "Juneyao", "EVA": "EVA Air", "APJ": "Peach",
           "SJX": "STARLUX", "SKY": "Skymark", "ADO": "AIRDO", "SNJ": "Solaseed", "SFJ": "StarFlyer",
           "JJP": "Jetstar Japan", "IBX": "IBEX", "FDA": "Fuji Dream", "KAL": "Korean Air", "AAR": "Asiana",
           "CPA": "Cathay", "HKE": "HK Express", "CAL": "China Airlines", "CSN": "China Southern",
           "CHH": "Hainan", "SIA": "Singapore", "THA": "Thai", "VJC": "VietJet", "PAL": "PAL", "FDX": "FedEx"}

ICAO_CC = [(0x840000, 0x87FFFF, "jp"), (0x780000, 0x7BFFFF, "cn"), (0x899000, 0x8993FF, "tw"),
           (0x718000, 0x71FFFF, "kr"), (0x720000, 0x727FFF, "kp"), (0xA00000, 0xAFFFFF, "us"),
           (0x3C0000, 0x3FFFFF, "de"), (0x750000, 0x757FFF, "my"), (0x758000, 0x75FFFF, "ph"),
           (0x880000, 0x887FFF, "th"), (0x888000, 0x88FFFF, "vn"), (0x768000, 0x76FFFF, "sg"),
           (0x8A0000, 0x8A7FFF, "id"), (0x7C0000, 0x7FFFFF, "au"), (0x800000, 0x83FFFF, "in"),
           (0x400000, 0x43FFFF, "gb"), (0x380000, 0x3BFFFF, "fr"), (0x100000, 0x1FFFFF, "ru"),
           (0xC00000, 0xC3FFFF, "ca"), (0x480000, 0x487FFF, "nl"), (0x896000, 0x896FFF, "ae"),
           (0x06A000, 0x06A3FF, "qa"), (0x682000, 0x682FFF, "mn"), (0xC80000, 0xC87FFF, "nz"),
           (0x4B8000, 0x4BFFFF, "tr"), (0x4B0000, 0x4B7FFF, "ch"), (0x4CA000, 0x4CAFFF, "ie")]

SHORT_TYPE = {"A359": "A350", "A35K": "A350", "A388": "A380", "A332": "A330", "A333": "A330", "A338": "A330neo",
              "A339": "A330neo", "A20N": "A320neo", "A21N": "A321neo", "A19N": "A319neo", "B77W": "B777",
              "B772": "B777", "B773": "B777", "B77L": "B777", "B778": "B777X", "B779": "B777X", "B788": "B787",
              "B789": "B787", "B78X": "B787", "B744": "B747", "B748": "B747", "B763": "B767", "B764": "B767",
              "B762": "B767", "B752": "B757", "B736": "B737", "B737": "B737", "B738": "B737", "B739": "B737",
              "B37M": "B737MAX", "B38M": "B737MAX", "B39M": "B737MAX", "DH8D": "Q400", "AT76": "ATR72",
              "AT75": "ATR72", "E190": "E190", "E195": "E195", "E290": "E190-E2", "BCS3": "A220", "MD11": "MD-11"}


def country(hexid):
    try:
        v = int(hexid, 16)
    except ValueError:
        return None
    for lo, hi, cc in ICAO_CC:
        if lo <= v <= hi:
            return cc
    return None


# ---------- geo ----------
R_EARTH = 6371.0


def dist_brg(lat1, lon1, lat2, lon2):
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    d = 2 * R_EARTH * math.asin(math.sqrt(a))
    b = math.degrees(math.atan2(math.sin(dl) * math.cos(p2),
                                math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)))
    return d, (b + 360) % 360


def mercator_px(lat, lon, z):
    n = 256 * 2 ** z
    x = (lon + 180) / 360 * n
    y = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n
    return x, y


class Projector:
    """自車位置を (CX, CY) に置くメルカトル投影。1 km = KM_PX px になるよう縮尺を合わせる。"""

    def __init__(self, lat, lon):
        self.lat, self.lon = lat, lon
        self.z = 8
        m_per_px = 156543.03 * math.cos(math.radians(lat)) / 2 ** self.z
        self.scale = KM_PX * m_per_px / 1000  # z8 の 1px → 画面 px
        self.hx, self.hy = mercator_px(lat, lon, self.z)

    def __call__(self, lat, lon):
        x, y = mercator_px(lat, lon, self.z)
        return CX + (x - self.hx) * self.scale, CY + (y - self.hy) * self.scale


def alt_color(ft, a=255):
    if ft is None:
        return (140, 150, 160, a)
    stops = [(0, 38), (10000, 95), (20000, 160), (32000, 195), (42000, 265)]
    hue = 265
    for (f0, h0), (f1, h1) in zip(stops, stops[1:]):
        if ft <= f1:
            hue = h0 + (max(ft, 0) - f0) / (f1 - f0) * (h1 - h0)
            break
    c = pygame.Color(0)
    c.hsla = (hue % 360, 95, 62, 100)
    return (c.r, c.g, c.b, a)


# ---------- 背景（地図 + リング）----------
def build_map(proj):
    """z8 タイルを並べて反転・減光し、画面の縮尺に合わせた pygame.Surface を作る。"""
    z = proj.z
    span_w, span_h = W / proj.scale, H / proj.scale
    x0, y0 = proj.hx - (CX / proj.scale), proj.hy - (CY / proj.scale)
    tx0, ty0 = int(x0 // 256), int(y0 // 256)
    tx1, ty1 = int((x0 + span_w) // 256), int((y0 + span_h) // 256)
    canvas = Image.new("RGB", ((tx1 - tx0 + 1) * 256, (ty1 - ty0 + 1) * 256), (255, 255, 255))  # 反転後に黒になる
    for tx in range(tx0, tx1 + 1):
        for ty in range(ty0, ty1 + 1):
            p = os.path.join(TILES, str(z), str(tx), f"{ty}.png")
            if not os.path.exists(p):
                continue
            try:
                t = Image.open(p).convert("RGBA")
            except OSError:
                continue
            bg = Image.new("RGBA", t.size, (255, 255, 255, 255))
            bg.alpha_composite(t)
            canvas.paste(bg.convert("RGB"), ((tx - tx0) * 256, (ty - ty0) * 256))
    # CSS の invert → saturate(.28) → brightness(.62) → contrast(1.15) に相当する処理
    img = ImageOps.invert(canvas)
    img = ImageEnhance.Color(img).enhance(0.28)
    img = ImageEnhance.Brightness(img).enhance(0.55)
    img = ImageEnhance.Contrast(img).enhance(1.15)
    r, g, b = img.split()
    img = Image.merge("RGB", (r.point(lambda v: v * 0.82), g.point(lambda v: v * 0.97), b))
    ox, oy = (x0 - tx0 * 256), (y0 - ty0 * 256)
    img = img.crop((int(ox), int(oy), int(ox + span_w), int(oy + span_h))).resize((W, H), Image.LANCZOS)
    return pygame.image.frombytes(img.tobytes(), img.size, "RGB").convert()


def build_background(proj, fonts):
    bg = build_map(proj)
    ov = pygame.Surface((W, H), pygame.SRCALPHA)
    # 外側を暗く（ビネット）
    # SRCALPHA への draw.circle は上書きなので、重ならない幅7pxの輪を外へ並べる
    far = int(math.hypot(W, H))
    for r in range(RADIUS + 8, far, 7):
        a = min(170, int((r - RADIUS) * 0.9))
        pygame.draw.circle(ov, (2, 5, 8, a), (CX, CY), r + 7, 7)
    # レーダー円内のうっすらした色
    pygame.gfxdraw.filled_circle(ov, CX, CY, RADIUS, (56, 242, 196, 10))
    # 距離リング
    for i, km in enumerate(RINGS):
        r = int(km * KM_PX)
        if i == len(RINGS) - 1:
            pygame.gfxdraw.aacircle(ov, CX, CY, r, (120, 230, 210, 110))
        else:
            for k in range(0, 360, 4):  # 点線
                a = math.radians(k)
                pygame.gfxdraw.pixel(ov, int(CX + math.cos(a) * r), int(CY + math.sin(a) * r), (120, 230, 210, 90))
        a = math.radians(163 - 90)
        s = fonts["xs"].render(f"{km} km", True, (140, 220, 205))
        s.set_alpha(150)
        ov.blit(s, (CX + math.cos(a) * r + 4, CY + math.sin(a) * r - 12))
    # 方位目盛り
    for b in range(0, 360, 5):
        a = math.radians(b - 90)
        ln = 9 if b % 30 == 0 else 4
        col = (140, 240, 215, 150 if b % 30 == 0 else 70)
        pygame.draw.aaline(ov, col, (CX + math.cos(a) * RADIUS, CY + math.sin(a) * RADIUS),
                           (CX + math.cos(a) * (RADIUS - ln), CY + math.sin(a) * (RADIUS - ln)))
        if b % 30 == 0:
            lab = {0: "N", 90: "E", 180: "S", 270: "W"}.get(b, f"{b:03d}")
            f = fonts["sb"] if b % 90 == 0 else fonts["xs"]
            s = f.render(lab, True, (200, 255, 240) if b % 90 == 0 else (140, 220, 205))
            if b % 90:
                s.set_alpha(140)
            ov.blit(s, s.get_rect(center=(CX + math.cos(a) * (RADIUS + 11), CY + math.sin(a) * (RADIUS + 11))))
    # 十字
    for dx, dy in ((1, 0), (0, 1)):
        pygame.draw.line(ov, (120, 230, 210, 22), (CX - dx * RADIUS, CY - dy * RADIUS), (CX + dx * RADIUS, CY + dy * RADIUS))
    # 左パネルの土台
    panel = pygame.Rect(MX, MY, PANEL_W - 12, H - 2 * MY)
    pygame.draw.rect(ov, (8, 14, 20, 200), panel, border_radius=12)
    pygame.draw.rect(ov, (120, 220, 200, 40), panel, 1, border_radius=12)
    bg.blit(ov, (0, 0))
    return bg


# ---------- データ ----------
class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.home = None  # (lat, lon)
        self.gps_fix = False
        self.aircraft = []
        self.msg_rate = None
        self.updated = 0
        self.trails = {}


def gps_thread(st):
    """gpsd の TPV から自車位置を更新する。つながらなければ数秒おきに再接続。"""
    while True:
        try:
            s = socket.create_connection(("127.0.0.1", 2947), timeout=5)
            s.sendall(b'?WATCH={"enable":true,"json":true}\n')
            buf = b""
            while True:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    if d.get("class") == "TPV":
                        ok = d.get("mode", 0) >= 2 and d.get("lat") is not None
                        with st.lock:
                            st.gps_fix = ok
                            if ok:
                                st.home = (d["lat"], d["lon"])
        except OSError:
            pass
        with st.lock:
            st.gps_fix = False
        time.sleep(5)


ENR = {}
ENR_Q = queue.Queue()
ENR_PENDING = set()


def load_enr():
    try:
        with open(ENR_PATH) as f:
            ENR.update(json.load(f))
    except (OSError, ValueError):
        pass


def want_enr(key):
    if key in ENR or key in ENR_PENDING:
        return
    ENR_PENDING.add(key)
    ENR_Q.put(key)


def enr_thread():
    """adsbdb を1件ずつ引く。オフラインのときは失敗を記録せず、あとで引き直す。"""
    dirty = 0
    while True:
        key = ENR_Q.get()
        kind, ident = key.split(":", 1)
        url = f"https://api.adsbdb.com/v0/{'callsign' if kind == 'cs' else 'aircraft'}/{ident}"
        val = "retry"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "skylight-navi/0.1"}),
                                        timeout=8) as r:
                resp = json.load(r).get("response")
            val = None
            if kind == "cs" and isinstance(resp, dict) and resp.get("flightroute"):
                f = resp["flightroute"]

                def ap(x):
                    return {"iata": x.get("iata_code") or x.get("icao_code"),
                            "cc": (x.get("country_iso_name") or "").lower()}
                val = {"o": ap(f["origin"]), "d": ap(f["destination"]),
                       "airline": (f.get("airline") or {}).get("name")}
            elif kind == "ac" and isinstance(resp, dict) and resp.get("aircraft"):
                a = resp["aircraft"]
                val = {"t": a.get("icao_type"), "reg": a.get("registration"),
                       "full": f"{a.get('manufacturer') or ''} {a.get('type') or ''}".strip()}
        except urllib.error.HTTPError as e:
            val = None if e.code == 404 else "retry"
        except (OSError, ValueError):
            val = "retry"
        if val == "retry":
            ENR_PENDING.discard(key)  # 次に見えたときに引き直す
            time.sleep(10)
            continue
        ENR[key] = val
        ENR_PENDING.discard(key)
        dirty += 1
        if dirty >= 5 or ENR_Q.empty():
            try:
                tmp = ENR_PATH + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(ENR, f)
                os.replace(tmp, ENR_PATH)
            except OSError:
                pass
            dirty = 0
        time.sleep(0.4)


def data_thread(st):
    last = None
    while True:
        try:
            with open(os.path.join(DATA, "aircraft.json")) as f:
                d = json.load(f)
            now = d.get("now", time.time())
            with st.lock:
                if st.home is None:
                    try:
                        with open(os.path.join(DATA, "receiver.json")) as f:
                            rc = json.load(f)
                        if rc.get("lat") is not None:
                            st.home = (rc["lat"], rc["lon"])
                    except (OSError, ValueError):
                        pass
                home = st.home
            if last and now > last[0]:
                rate = (d["messages"] - last[1]) / (now - last[0])
            else:
                rate = None
            last = (now, d.get("messages", 0))
            acs = []
            for a in d.get("aircraft", []):
                if a.get("seen", 0) >= 60:
                    continue
                hexid = a["hex"].lstrip("~")
                cs = (a.get("flight") or "").strip()
                o = {"hex": hexid, "cs": cs or hexid.upper(), "named": bool(cs),
                     "alt": a.get("alt_baro") if isinstance(a.get("alt_baro"), (int, float)) else None,
                     "gs": a.get("gs"), "trk": a.get("track"), "sq": a.get("squawk"), "rssi": a.get("rssi"),
                     "cc": country(hexid), "lat": None, "lon": None}
                if a.get("lat") is not None and a.get("seen_pos", 0) < 60:
                    o["lat"], o["lon"] = a["lat"], a["lon"]
                    if home:
                        o["dist"], o["brg"] = dist_brg(home[0], home[1], o["lat"], o["lon"])
                if cs:
                    want_enr("cs:" + cs)
                want_enr("ac:" + hexid)
                acs.append(o)
            with st.lock:
                seen = set()
                for o in acs:
                    seen.add(o["hex"])
                    if o["lat"] is not None:
                        tr = st.trails.setdefault(o["hex"], [])
                        if not tr or tr[-1][:2] != (o["lat"], o["lon"]):
                            tr.append((o["lat"], o["lon"], o["alt"]))
                            del tr[:-120]
                for h in list(st.trails):
                    if h not in seen:
                        del st.trails[h]
                st.aircraft = acs
                st.msg_rate = rate
                st.updated = time.time()
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(1)


# ---------- 描画 ----------
PLANE = [(0, -9), (1.4, -5.5), (1.4, -1.5), (8, 2.5), (8, 4), (1.4, 2), (1, 6.5), (3.4, 8.3), (3.4, 9.4), (0, 8.6),
         (-3.4, 9.4), (-3.4, 8.3), (-1, 6.5), (-1.4, 2), (-8, 4), (-8, 2.5), (-1.4, -1.5), (-1.4, -5.5)]


def plane_pts(x, y, hdg, s):
    a = math.radians(hdg or 0)
    ca, sa = math.cos(a), math.sin(a)
    return [(x + (px * ca - py * sa) * s, y + (px * sa + py * ca) * s) for px, py in PLANE]


_flag_cache = {}


def flag(cc, w, h):
    key = (cc, w, h)
    if key not in _flag_cache:
        surf = None
        p = os.path.join(FLAGS, f"{cc}.svg")
        if cc and os.path.exists(p):
            try:
                surf = pygame.transform.smoothscale(pygame.image.load(p).convert_alpha(), (w, h))
            except pygame.error:
                surf = None
        _flag_cache[key] = surf
    return _flag_cache[key]


_logo_cache = {}


def logo(cs, named, size):
    """便名の頭3文字（ICAO）のロゴを白い角丸の台に載せた Surface。なければ None。"""
    if not named or len(cs) < 4 or not cs[:3].isalpha() or not cs[3].isdigit():
        return None
    key = (cs[:3], size)
    if key not in _logo_cache:
        surf = None
        p = os.path.join(LOGOS, f"{cs[:3]}.png")
        if os.path.exists(p):
            try:
                img = pygame.transform.smoothscale(pygame.image.load(p).convert_alpha(), (size - 3, size - 3))
                surf = pygame.Surface((size, size), pygame.SRCALPHA)
                pygame.draw.rect(surf, (255, 255, 255, 238), surf.get_rect(), border_radius=max(2, size // 4))
                surf.blit(img, ((size - img.get_width()) // 2, (size - img.get_height()) // 2))
            except pygame.error:
                surf = None
        _logo_cache[key] = surf
    return _logo_cache[key]


def fl_text(alt):
    if alt is None:
        return "---"
    return f"FL{round(alt / 100):03d}" if alt >= 10000 else f"{int(alt)}ft"


_text_cache = {}


def text(font, s, col):
    key = (id(font), s, col)
    t = _text_cache.get(key)
    if t is None:
        if len(_text_cache) > 3000:
            _text_cache.clear()
        t = font.render(s, True, col)
        _text_cache[key] = t
    return t


def make_label(a, fonts):
    """国旗・便名・機種 / 出発地→目的地 / 高度・速度 の3行ラベルを1枚の Surface にする。"""
    rt = ENR.get("cs:" + a["cs"]) if a["named"] else None
    ac = ENR.get("ac:" + a["hex"])
    ty = SHORT_TYPE.get(ac["t"], ac["t"]) if ac and ac.get("t") else None
    col = alt_color(a["alt"])[:3]
    l1 = [text(fonts["cs"], a["cs"], (236, 245, 248))]
    l3 = text(fonts["xs"], f"{fl_text(a['alt'])}  {round(a['gs'])}kt" if a["gs"] is not None else fl_text(a["alt"]), col)
    lg = logo(a["cs"], a["named"], 14)
    fw = 18 if lg else (17 if a["cc"] else 0)
    tyw = 0
    if ty:
        l1.append(text(fonts["xs"], ty, (122, 215, 255)))
        tyw = l1[1].get_width() + 5
    rows_h = 13
    width = max(fw + l1[0].get_width() + tyw, l3.get_width())
    rt_parts = None
    if rt and rt.get("o") and rt.get("d"):
        o = text(fonts["xs"], rt["o"]["iata"] or "?", (200, 215, 222))
        arr = text(fonts["xs"], " → ", ACCENT)
        d = text(fonts["xs"], rt["d"]["iata"] or "?", (200, 215, 222))
        rt_parts = (rt["o"]["cc"], o, arr, rt["d"]["cc"], d)
        width = max(width, 13 + o.get_width() + arr.get_width() + 13 + d.get_width())
    h = rows_h * (3 if rt_parts else 2) + 2
    surf = pygame.Surface((width + 2, h), pygame.SRCALPHA)
    x = 0
    if lg:
        surf.blit(lg, (0, 0))
        x = fw
    elif a["cc"]:
        f = flag(a["cc"], 14, 10)
        if f:
            surf.blit(f, (0, 2))
        x = fw
    surf.blit(l1[0], (x, -1))
    if ty:
        surf.blit(l1[1], (x + l1[0].get_width() + 5, 1))
    y = rows_h
    if rt_parts:
        cc1, o, arr, cc2, d = rt_parts
        x = 0
        f = flag(cc1, 10, 7)
        if f:
            surf.blit(f, (x, y + 3))
        x += 13
        surf.blit(o, (x, y))
        x += o.get_width()
        surf.blit(arr, (x, y))
        x += arr.get_width()
        f = flag(cc2, 10, 7)
        if f:
            surf.blit(f, (x, y + 3))
        x += 13
        surf.blit(d, (x, y))
        y += rows_h
    surf.blit(l3, (0, y))
    return surf


def overlaps(b, boxes):
    return any(b.colliderect(o) for o in boxes)


def draw_panel(screen, st, fonts, acs, nearest, now):
    x, y = MX + 14, MY + 12
    # ブランド
    pulse = 0.55 + 0.45 * math.sin(now * 3)
    pygame.gfxdraw.filled_circle(screen, x + 4, y + 8, 4, (*ACCENT, int(255 * pulse)))
    screen.blit(text(fonts["brand"], "SKYLIGHT", INK), (x + 14, y))
    screen.blit(text(fonts["xs"], "ZERO 2W · 1090 MHz", MUTE), (x + 14, y + 19))
    # 時計
    y += 42
    screen.blit(text(fonts["clock"], time.strftime("%H:%M:%S"), INK), (x, y))
    live = now - st.updated < 5
    feed = text(fonts["sb"], "LIVE" if live else "LOST", ACCENT if live else (255, 107, 107))
    screen.blit(feed, (x + PANEL_W - 40 - feed.get_width(), y + 8))
    # 数値
    y += 38
    pos = [a for a in acs if a["lat"] is not None]
    stats = [("TRACKED", str(len(acs))), ("POS", str(len(pos))),
             ("MSG/S", "-" if st.msg_rate is None else str(round(st.msg_rate))),
             ("MAX KM", str(round(max((a.get("dist", 0) for a in pos), default=0))))]
    cw = (PANEL_W - 40) // 4
    for i, (k, v) in enumerate(stats):
        screen.blit(text(fonts["tiny"], k, MUTE), (x + i * cw, y))
        screen.blit(text(fonts["md"], v, INK), (x + i * cw, y + 11))
    # GPS
    y += 36
    with st.lock:
        fix, home = st.gps_fix, st.home
    g = f"GPS {'FIX' if fix else 'NO FIX'}"
    if home:
        g += f"  {home[0]:.3f},{home[1]:.3f}"
    screen.blit(text(fonts["tiny"], g, ACCENT if fix else WARN), (x, y))
    pygame.draw.line(screen, (120, 220, 200, 40), (x, y + 18), (MX + PANEL_W - 26, y + 18))
    # 最寄り機
    y += 28
    screen.blit(text(fonts["tiny"], "NEAREST", MUTE), (x, y))
    if not nearest:
        return
    a = nearest
    y += 14
    col = alt_color(a["alt"])[:3]
    fx = x
    lg = logo(a["cs"], a["named"], 26)
    if lg:
        screen.blit(lg, (x, y + 1))
        fx = x + 32
    elif a["cc"]:
        f = flag(a["cc"], 22, 16)
        if f:
            screen.blit(f, (x, y + 5))
            fx = x + 28
    screen.blit(text(fonts["big"], a["cs"], col), (fx, y))
    y += 30
    rt = ENR.get("cs:" + a["cs"]) if a["named"] else None
    ac = ENR.get("ac:" + a["hex"])
    name = (rt or {}).get("airline") or (AIRLINE.get(a["cs"][:3]) if a["named"] else None) or f"ICAO {a['hex'].upper()}"
    screen.blit(text(fonts["sm"], name[:26], (122, 215, 255)), (x, y))
    y += 17
    if ac and ac.get("full"):
        s = ac["full"] + (f" · {ac['reg']}" if ac.get("reg") else "")
        screen.blit(text(fonts["xs"], s[:30], (200, 215, 222)), (x, y))
        y += 16
    if rt and rt.get("o") and rt.get("d"):
        y += 2
        for i, side in enumerate(("o", "d")):
            ap = rt[side]
            bx = x if i == 0 else x + 112
            f = flag(ap["cc"], 18, 13)
            if f:
                screen.blit(f, (bx, y + 5))
            screen.blit(text(fonts["md"], ap["iata"] or "?", INK), (bx + 23, y))
        screen.blit(text(fonts["md"], "→", ACCENT), (x + 82, y))
        y += 26
    y += 4
    cells = [("ALT", f"{int(a['alt']):,} ft" if a["alt"] is not None else "—"),
             ("GS", f"{round(a['gs'])} kt" if a["gs"] is not None else "—"),
             ("RANGE", f"{a['dist']:.1f} km" if a.get("dist") is not None else "—"),
             ("BRG", f"{round(a['brg']):03d}°" if a.get("brg") is not None else "—"),
             ("TRK", f"{round(a['trk'])}°" if a["trk"] is not None else "—"),
             ("SQK", a["sq"] or "—")]
    for i, (k, v) in enumerate(cells):
        cx_, cy_ = x + (i % 2) * 104, y + (i // 2) * 30
        if cy_ + 28 > H - MY - 6:
            break
        screen.blit(text(fonts["tiny"], k, MUTE), (cx_, cy_))
        screen.blit(text(fonts["sm"], v, INK), (cx_, cy_ + 11))


def main():
    pygame.display.init()
    pygame.font.init()
    flags_ = 0 if PREVIEW else pygame.FULLSCREEN | pygame.SCALED
    screen = pygame.display.set_mode((W, H), flags_)
    pygame.mouse.set_visible(False)
    mono = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"
    mono_b = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"
    sans_b = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
    fonts = {"tiny": pygame.font.Font(mono, 9), "xs": pygame.font.Font(mono, 10), "sm": pygame.font.Font(mono, 12),
             "md": pygame.font.Font(mono, 15), "sb": pygame.font.Font(mono_b, 12), "cs": pygame.font.Font(mono_b, 11),
             "big": pygame.font.Font(mono_b, 22), "clock": pygame.font.Font(mono, 26),
             "brand": pygame.font.Font(sans_b, 14)}
    fonts["brand"].set_bold(False)

    st = State()
    load_enr()
    threading.Thread(target=gps_thread, args=(st,), daemon=True).start()
    threading.Thread(target=data_thread, args=(st,), daemon=True).start()
    threading.Thread(target=enr_thread, daemon=True).start()

    running = [True]
    signal.signal(signal.SIGTERM, lambda *_: running.__setitem__(0, False))

    proj = bg = None
    clock = pygame.time.Clock()
    glow = {}
    labels = {}
    label_tick = 0
    t0 = time.time()
    while running[0]:
        for e in pygame.event.get():
            if e.type == pygame.QUIT:
                running[0] = False
        now = time.time()
        with st.lock:
            home = st.home
            acs = list(st.aircraft)
            trails = {k: list(v) for k, v in st.trails.items()}
        if home is None:
            screen.fill((5, 9, 13))
            screen.blit(text(fonts["md"], "waiting for GPS / readsb ...", MUTE), (MX + 20, H // 2))
            pygame.display.flip()
            clock.tick(2)
            continue
        # 自車が 3 km 以上動いたら背景を作り直す
        if proj is None or dist_brg(proj.lat, proj.lon, home[0], home[1])[0] > 3:
            proj = Projector(*home)
            bg = build_background(proj, fonts)
        screen.blit(bg, (0, 0))

        sweep = ((now - t0) % SWEEP_S) / SWEEP_S * 360
        # スイープの扇形（5°刻みで透明度を上げていく）
        for i in range(14):
            a0, a1 = sweep - 70 + i * 5, sweep - 65 + i * 5
            pts = [(CX, CY)] + [(CX + math.cos(math.radians(b - 90)) * RADIUS, CY + math.sin(math.radians(b - 90)) * RADIUS)
                                 for b in (a0, (a0 + a1) / 2, a1)]
            pygame.gfxdraw.filled_polygon(screen, pts, (56, 242, 196, 3 + i * 4))
        sa = math.radians(sweep - 90)
        pygame.draw.aaline(screen, (120, 255, 220), (CX, CY), (CX + math.cos(sa) * RADIUS, CY + math.sin(sa) * RADIUS))
        pygame.draw.line(screen, (56, 242, 196), (CX, CY), (CX + math.cos(sa) * RADIUS, CY + math.sin(sa) * RADIUS), 1)

        pos = sorted([a for a in acs if a["lat"] is not None and a.get("dist") is not None], key=lambda a: a["dist"])
        nearest = pos[0] if pos else None
        boxes = [pygame.Rect(CX - 10, CY - 10, 70, 30), pygame.Rect(MX, MY, PANEL_W - 12, H - 2 * MY)]
        pts = {}
        for a in pos:
            x, y = proj(a["lat"], a["lon"])
            if not (-20 < x < W + 20 and -20 < y < H + 20):
                continue
            pts[a["hex"]] = (x, y)
            boxes.append(pygame.Rect(x - 9, y - 9, 18, 18))
            diff = (sweep - a["brg"]) % 360
            g = 1.0 if diff < 6 else max(0.0, 1 - diff / 300)
            glow[a["hex"]] = g
            col = alt_color(a["alt"])
            # 航跡
            tr = trails.get(a["hex"], [])
            prev = None
            for j, (la, lo, al) in enumerate(tr):
                p = proj(la, lo)
                if prev:
                    c = alt_color(al, int(30 + 120 * j / len(tr)))
                    pygame.draw.aaline(screen, c, prev, p)
                prev = p
            # 1分後の位置
            if a["gs"] and a["trk"] is not None:
                km = a["gs"] * 1.852 / 60
                ex = x + math.sin(math.radians(a["trk"])) * km * KM_PX
                ey = y - math.cos(math.radians(a["trk"])) * km * KM_PX
                pygame.draw.aaline(screen, col[:3], (x, y), (ex, ey))
            # 光
            r = int(8 + g * 10)
            pygame.gfxdraw.filled_circle(screen, int(x), int(y), r, (*col[:3], int(20 + g * 60)))
            if diff < 40:
                pygame.gfxdraw.aacircle(screen, int(x), int(y), int(8 + diff * 0.5), (*col[:3], int((1 - diff / 40) * 160)))
            pp = plane_pts(x, y, a["trk"], 1.0 if a is not nearest else 1.25)
            pygame.gfxdraw.filled_polygon(screen, pp, (*col[:3], int(150 + g * 105)))
            pygame.gfxdraw.aapolygon(screen, pp, (*col[:3], int(150 + g * 105)))
            if a is nearest:
                s = 15
                for dx, dy in ((-1, -1), (1, -1), (1, 1), (-1, 1)):
                    pygame.draw.lines(screen, (235, 245, 248), False,
                                      [(x + dx * s, y + dy * (s - 5)), (x + dx * s, y + dy * s), (x + dx * (s - 5), y + dy * s)])

        # ラベル（1秒ごとに作り直し）。近い順に置き場所を探し、置けなければ省略
        if now - label_tick > 1:
            labels = {a["hex"]: make_label(a, fonts) for a in pos if a["hex"] in pts}
            label_tick = now
        for a in pos:
            if a["hex"] not in pts or a["hex"] not in labels:
                continue
            x, y = pts[a["hex"]]
            lab = labels[a["hex"]]
            w, h = lab.get_size()
            for dx, dy in ((12, -h / 2 - 3), (12, -6), (12, -h + 6), (-12 - w, -h / 2 - 3), (-12 - w, -6),
                           (-12 - w, -h + 6), (-w / 2, 12), (-w / 2, -14 - h)):
                b = pygame.Rect(int(x + dx), int(y + dy), w, h)
                if not overlaps(b, boxes) and screen.get_rect().contains(b):
                    boxes.append(b)
                    lab.set_alpha(int(150 + 105 * glow.get(a["hex"], 0)) if a is not nearest else 255)
                    screen.blit(lab, b)
                    break

        # 自車
        pr = (now % 2) / 2
        pygame.gfxdraw.aacircle(screen, CX, CY, int(6 + pr * 20), (*ACCENT, int(255 * (1 - pr))))
        pygame.gfxdraw.filled_circle(screen, CX, CY, 5, ACCENT)
        pygame.gfxdraw.filled_circle(screen, CX, CY, 2, (4, 18, 14))

        draw_panel(screen, st, fonts, acs, nearest, now)
        pygame.display.flip()
        clock.tick(FPS)

        if PREVIEW and now - t0 > float(os.environ.get("NAVI_PREVIEW_S", "6")):
            pygame.image.save(screen, PREVIEW)
            break
    pygame.quit()


if __name__ == "__main__":
    main()
