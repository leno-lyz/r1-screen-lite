#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
R1 Screen Lite —— 海康威视 R1（x86 / 飞牛 OS）前屏监控程序
=================================================================
本程序为独立编写、免激活的开源实现（MIT），直接通过 Linux 帧缓冲驱动 R1 的
前屏 MIPI-DSI 小屏，不依赖任何厂商或第三方授权模块。

真机硬件事实（由 R1 社区文档与实测确认）：
  * 前屏：由 i915 驱动的 MIPI-DSI 面板，帧缓冲 /dev/fb0，
          逻辑分辨率 376x960，32bpp，字节序 B,G,R,X，
          stride = 1536 字节（384 像素对齐，行尾有 8 像素填充）。
          必须用 write/pwrite 整帧下发（面板开了 PSR，mmap 直写不刷新）。
  * 背光：/sys/class/backlight/intel_backlight/brightness（max 96000，0 熄灭），
          /sys/class/graphics/fb0/blank（1 关闭显示输出）。
  * 风扇：/sys/class/hwmon/hwmon*/pwm2 = 机箱/硬盘风扇，pwm3 = CPU 风扇。
  * 温度：coretemp 的 temp1_input（Package），NVMe 走 hwmon 同名节点。

用法：
  sudo python3 r1screen.py              # 正常运行（服务方式）
  python3 r1screen.py --preview outdir  # 渲染三页 PNG，不需要硬件（可在任意系统跑）
  python3 r1screen.py --probe           # 打印硬件探测结果后退出
"""

import argparse
import binascii
import errno
import hashlib
import hmac
import glob
import json
import math
import os
import random
import re
import shutil
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from PIL import Image, ImageDraw, ImageFilter, ImageFont
except ImportError:  # pragma: no cover
    sys.stderr.write(
        "缺少 Pillow（PIL）。\n"
        "  飞牛/Debian：sudo apt install -y python3-pil\n"
        "  或让服务带 PYTHONPATH 指向本目录 vendor/x86_64（安装脚本已处理）\n")
    raise

VERSION = "1.4.2"

# ----------------------------------------------------------------------------
# 常量
# ----------------------------------------------------------------------------
W, H = 376, 960                     # 前屏逻辑分辨率
FB_DEV = "/dev/fb0"
BACKLIGHT_DIR = "/sys/class/backlight"
BLANK_DEV = "/sys/class/graphics/fb0/blank"
HWMON = "/sys/class/hwmon"
STATE_DIR = "/var/lib/r1screen"
CONF_PATH = "/etc/r1screen/config.json"

CPU_FAN_PWM = "pwm3"                # 真机：pwm3 = CPU 风扇
HDD_FAN_PWM = "pwm2"                # 真机：pwm2 = 机箱/硬盘风扇

# 天气
WEATHER_CACHE = STATE_DIR + "/weather.json"
WEATHER_CITY = "101160601"          # 中国天气网城市代码：甘肃金昌
WEATHER_LAT, WEATHER_LON = 38.52, 101.19   # open-meteo 备用（金昌）
WEATHER_TTL = 900                   # 刷新间隔（秒）

# ----------------------------------------------------------------------------
# 主题（渐变背景 + 描边卡片）
# ----------------------------------------------------------------------------
THEMES = {
    "aurora": {
        "label": "极光青",
        "bg_top": "#0F2029", "bg_bottom": "#05090B",
        "card": "#132029", "card2": "#0F1A22", "track": "#1F2E38",
        "border": "#20303B", "txt": "#EAF3F9", "dim": "#7E94A2",
        "faint": "#4E6572", "accent": "#38DFA0", "blue": "#4FB0FF",
        "amber": "#FFB454", "red": "#FF5F6D", "purple": "#B07CFF",
        "icon_soft": "#9FB6C4",
    },
    "nebula": {
        "label": "深空紫",
        "bg_top": "#1B1436", "bg_bottom": "#07060C",
        "card": "#1E1738", "card2": "#171231", "track": "#2C2450",
        "border": "#302A50", "txt": "#EFEBFC", "dim": "#8B84AB",
        "faint": "#5A5380", "accent": "#AC8CFF", "blue": "#6FA8FF",
        "amber": "#FFC061", "red": "#FF6E8A", "purple": "#E48CFF",
        "icon_soft": "#A9A2C6",
    },
    "graphite": {
        "label": "石墨灰",
        "bg_top": "#191C20", "bg_bottom": "#0A0B0D",
        "card": "#1D2126", "card2": "#171B1F", "track": "#2A3037",
        "border": "#2B3238", "txt": "#F0F4F7", "dim": "#8B959E",
        "faint": "#59636C", "accent": "#C9D6DF", "blue": "#79AED8",
        "amber": "#E9B872", "red": "#E37A82", "purple": "#A99BD4",
        "icon_soft": "#AAB4BD",
    },
    "sunset": {
        "label": "暮色橙",
        "bg_top": "#2B1A13", "bg_bottom": "#0A0705",
        "card": "#261A14", "card2": "#1E1410", "track": "#3A2A21",
        "border": "#39281F", "txt": "#F8EFE8", "dim": "#A8907F",
        "faint": "#6B5748", "accent": "#FF9E5E", "blue": "#6FB0D8",
        "amber": "#FFC46B", "red": "#FF6E62", "purple": "#C79BE0",
        "icon_soft": "#C3AC9C",
    },
}
THEME_ORDER = ["aurora", "nebula", "graphite", "sunset"]

BG_TOP = BG_BOTTOM = "#0F2029"
BG = "#070B0D"
CARD = "#132029"
CARD2 = "#0F1A22"
TRACK = "#1F2E38"
BORDER = "#20303B"
TXT = "#EAF3F9"
DIM = "#7E94A2"
FAINT = "#4E6572"
ACCENT = "#38DFA0"
BLUE = "#4FB0FF"
AMBER = "#FFB454"
RED = "#FF5F6D"
PURPLE = "#B07CFF"
ICON_SOFT = "#9FB6C4"

THEME_NAME = "aurora"
_BG_CACHE = {"key": None, "img": None}


def hex_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def apply_theme(name):
    """切换主题：更新全局配色并让背景缓存失效。"""
    global THEME_NAME, BG_TOP, BG_BOTTOM, BG, CARD, CARD2, TRACK, BORDER
    global TXT, DIM, FAINT, ACCENT, BLUE, AMBER, RED, PURPLE, ICON_SOFT
    t = THEMES.get(name) or THEMES["aurora"]
    THEME_NAME = name if name in THEMES else "aurora"
    BG_TOP, BG_BOTTOM = t["bg_top"], t["bg_bottom"]
    BG = t["bg_bottom"]
    CARD, CARD2, TRACK = t["card"], t["card2"], t["track"]
    BORDER, TXT, DIM, FAINT = t["border"], t["txt"], t["dim"], t["faint"]
    ACCENT, BLUE = t["accent"], t["blue"]
    AMBER, RED, PURPLE = t["amber"], t["red"], t["purple"]
    ICON_SOFT = t["icon_soft"]
    _BG_CACHE["key"] = None
    return THEME_NAME


def build_background():
    """纵向渐变 + 顶部柔光 + 底部压暗，整体近似壁纸而不是纯色。"""
    key = (THEME_NAME, BG_TOP, BG_BOTTOM)
    if _BG_CACHE["key"] == key and _BG_CACHE["img"] is not None:
        return _BG_CACHE["img"]
    top, bottom = hex_rgb(BG_TOP), hex_rgb(BG_BOTTOM)
    img = Image.new("RGB", (W, H), bottom)
    d = ImageDraw.Draw(img)
    for y in range(H):
        t = y / float(H - 1)
        t = t ** 0.85
        col = (int(top[0] + (bottom[0] - top[0]) * t),
               int(top[1] + (bottom[1] - top[1]) * t),
               int(top[2] + (bottom[2] - top[2]) * t))
        d.line([(0, y), (W, y)], fill=col)
    # 顶部柔光：小图算径向衰减再放大，天然平滑、不会出现椭圆硬边
    sw, sh = 48, 120
    small = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    pix = small.load()
    ac = hex_rgb(ACCENT)
    for yy in range(sh):
        dy = yy / float(sh)
        for xx in range(sw):
            dx = (xx - (sw - 1) / 2.0) / ((sw - 1) / 2.0)
            r2 = dx * dx * 0.95 + dy * dy * 1.15
            a = max(0.0, 1.0 - r2) ** 2.2
            if a > 0.004:
                pix[xx, yy] = (ac[0], ac[1], ac[2], int(44 * a))
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    glow.paste(small.resize((W, int(H * 0.66)), Image.BICUBIC), (0, 0))
    # 底部压暗，让页脚与页点更稳
    gd = ImageDraw.Draw(glow)
    for y in range(H - 280, H):
        a = int(52 * ((y - (H - 280)) / 280.0) ** 1.5)
        if a:
            gd.line([(0, y), (W, y)], fill=(0, 0, 0, a))
    img = Image.alpha_composite(img.convert("RGBA"), glow).convert("RGB")
    _BG_CACHE["key"], _BG_CACHE["img"] = key, img
    return img



def clamp(v, lo, hi):
    return lo if v < lo else (hi if v > hi else v)


# ----------------------------------------------------------------------------
# 读取硬件 / 系统信息
# ----------------------------------------------------------------------------
def read_text(path, limit=256):
    try:
        with open(path, "r", encoding="ascii", errors="replace") as f:
            return f.read(limit)
    except OSError:
        return None


def read_int(path):
    v = read_text(path)
    if v is None:
        return None
    try:
        return int(v.strip())
    except ValueError:
        return None


def write_int(path, value):
    try:
        with open(path, "w", encoding="ascii") as f:
            f.write(str(int(value)))
        return True
    except OSError as exc:
        log("写 %s 失败: %s" % (path, exc))
        return False


_LOG_LOCK = threading.Lock()
_VERBOSE = False


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + str(msg)
    with _LOG_LOCK:
        sys.stderr.write(line + "\n")
        sys.stderr.flush()
    if _VERBOSE:
        pass


def hwmon_entries():
    """返回 [(name, dir)]，name 取 <dir>/name 内容。"""
    out = []
    for d in sorted(glob.glob(HWMON + "/hwmon*")):
        name = (read_text(d + "/name") or "").strip()
        out.append((name, d))
    return out


def cpu_temperature():
    """CPU Package 温度（°C）。coretemp 优先，回退 thermal_zone 最大值。"""
    for name, d in hwmon_entries():
        if name != "coretemp":
            continue
        raw = read_int(d + "/temp1_input")
        if raw is not None:
            return raw / 1000.0
    temps = []
    for p in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        raw = read_int(p)
        if raw is not None and 0 < raw < 200000:
            temps.append(raw / 1000.0)
    if temps:
        return max(temps)
    return None


def fan_speeds():
    """返回 {"cpu": rpm, "hdd": rpm}。

    先按 R1 约定通道匹配（pwm3 = CPU、pwm2 = 机箱，对应 fanN_input），
    对不上时兜底：收集所有 hwmon 下的 fan*_input，按顺序填两个位置。
    """
    result = {"cpu": None, "hdd": None}
    entries = hwmon_entries()
    for name, d in entries:
        for key, pwm in (("cpu", CPU_FAN_PWM), ("hdd", HDD_FAN_PWM)):
            if result[key] is not None or not os.path.exists(d + "/" + pwm):
                continue
            idx = pwm[3:]
            rpm = read_int(d + "/fan" + idx + "_input")
            if rpm is None:
                rpm = read_int(d + "/fan1_input")
            if rpm is not None:
                result[key] = rpm
    if result["cpu"] is None or result["hdd"] is None:
        values = []
        for name, d in entries:
            for path in sorted(glob.glob(d + "/fan*_input")):
                v = read_int(path)
                if v is not None:
                    values.append(v)
        if result["cpu"] is None and values:
            result["cpu"] = values[0]
        if result["hdd"] is None and len(values) > 1:
            result["hdd"] = values[1]
    return result


def fan_pwm_percent():
    out = {"cpu": None, "hdd": None}
    for name, d in hwmon_entries():
        for key, pwm in (("cpu", CPU_FAN_PWM), ("hdd", HDD_FAN_PWM)):
            if out[key] is not None or not os.path.exists(d + "/" + pwm):
                continue
            v = read_int(d + "/" + pwm)
            if v is not None:
                out[key] = int(round(v * 100.0 / 255))
    return out


def disk_temps():
    """NVMe 温度列表 [{"dev": "nvme0", "temp": 38.0}]。"""
    out = []
    for name, d in hwmon_entries():
        if name != "nvme":
            continue
        raw = read_int(d + "/temp1_input")
        if raw is None:
            continue
        dev = os.path.basename(d)
        try:
            dev = os.path.basename(os.readlink(d + "/device"))
        except OSError:
            pass
        out.append({"dev": dev, "temp": raw / 1000.0})
    out.sort(key=lambda x: x["dev"])
    return out


_SATA_CACHE = {"t": 0.0, "data": []}


def _parse_smartctl_temp(text):
    """从 smartctl -A 输出里取温度（°C），取不到返回 None。"""
    for line in text.splitlines():
        low = line.lower()
        if "temperature:" in low:                       # NVMe / SAS 风格
            m = re.search(r"temperature:\s*(\d+)", low)
            if m:
                return float(m.group(1))
        if re.match(r"^\s*(194|190)\b", line):          # ATA 194/190 属性
            m = re.search(r"-\s+(\d+)(\s|$)", line)
            if m:
                return float(m.group(1))
    return None


def sata_temps():
    """SATA 硬盘温度（smartctl），60 秒缓存一次；没有 smartctl 就跳过。"""
    now = time.time()
    if now - _SATA_CACHE["t"] < 60:
        return _SATA_CACHE["data"]
    _SATA_CACHE["t"] = now
    smartctl = shutil.which("smartctl") or ("/usr/sbin/smartctl"
                                            if os.path.exists("/usr/sbin/smartctl") else None)
    out = []
    if not smartctl:
        _SATA_CACHE["data"] = out
        return out
    for dev in sorted(glob.glob("/dev/sd[a-z]")):
        try:
            res = subprocess.run([smartctl, "-n", "standby", "-A", dev],
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 timeout=6, check=False, text=True)
            temp = _parse_smartctl_temp(res.stdout or "")
        except (OSError, subprocess.SubprocessError):
            continue
        if temp is not None:
            out.append({"dev": os.path.basename(dev), "temp": temp})
    _SATA_CACHE["data"] = out
    return out


def volumes():
    """挂载在 /vol1、/vol2 ... 的存储卷用量（排除 /vol00 这类系统分区）。"""
    out, seen = [], set()
    for path in sorted(glob.glob("/vol[0-9]")):
        try:
            st = os.statvfs(path)
        except OSError:
            continue
        if st.f_blocks == 0:
            continue
        if st.f_fsid in seen:          # 同一文件系统的绑定挂载只报一次
            continue
        seen.add(st.f_fsid)
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        if total <= 0:
            continue
        out.append({
            "name": os.path.basename(path),
            "total": total,
            "used": total - free,
            "pct": clamp((total - free) * 100.0 / total, 0, 100),
        })
    return out[:3]


def mem_info():
    info = {}
    raw = read_text("/proc/meminfo", 8192) or ""
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].endswith(":"):
            try:
                info[parts[0][:-1]] = int(parts[1])
            except ValueError:
                pass
    total = info.get("MemTotal")
    avail = info.get("MemAvailable", info.get("MemFree"))
    if not total:
        return None
    used = max(0, total - (avail or 0))
    return {"total_kb": total, "used_kb": used, "pct": used * 100.0 / total}


def cpu_snapshot():
    raw = read_text("/proc/stat", 4096)
    if not raw:
        return None
    line = raw.splitlines()[0]
    parts = line.split()[1:]
    try:
        vals = [int(x) for x in parts]
    except ValueError:
        return None
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return {"total": sum(vals), "idle": idle}


def load_average():
    raw = read_text("/proc/loadavg", 128)
    if not raw:
        return None
    try:
        return float(raw.split()[0])
    except (ValueError, IndexError):
        return None


def uptime_seconds():
    raw = read_text("/proc/uptime", 64)
    if not raw:
        return None
    try:
        return float(raw.split()[0])
    except (ValueError, IndexError):
        return None


def default_iface():
    raw = read_text("/proc/net/route", 8192)
    if not raw:
        return None
    for line in raw.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "00000000":
            return parts[0]
    return None


def net_bytes():
    iface = default_iface()
    raw = read_text("/proc/net/dev", 16384)
    if not iface or not raw:
        return None
    for line in raw.splitlines()[2:]:
        if ":" not in line:
            continue
        name, rest = line.split(":", 1)
        if name.strip() != iface:
            continue
        parts = rest.split()
        try:
            return {"iface": iface, "rx": int(parts[0]), "tx": int(parts[8])}
        except (ValueError, IndexError):
            return None
    return None


def local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("223.5.5.5", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        return None


def fmt_bytes(n):
    if n is None:
        return "--"
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    i = 0
    f = float(n)
    while f >= 1024 and i < len(units) - 1:
        f /= 1024.0
        i += 1
    return ("%.0f %s" if i == 0 else "%.1f %s") % (f, units[i])


def fmt_rate(n):
    if n is None:
        return "--"
    if n < 1024:
        return "%d B/s" % n
    if n < 1024 * 1024:
        return "%.1f KB/s" % (n / 1024.0)
    return "%.2f MB/s" % (n / 1048576.0)


def fmt_uptime(sec):
    if not sec:
        return "--"
    sec = int(sec)
    d, sec = divmod(sec, 86400)
    h, sec = divmod(sec, 3600)
    m = sec // 60
    if d:
        return "%d 天 %d 小时" % (d, h)
    if h:
        return "%d 小时 %d 分" % (h, m)
    return "%d 分钟" % m


# ----------------------------------------------------------------------------
# 天气（中国天气网为主，open-meteo 为备用；只用标准库，失败不影响其他页）
# ----------------------------------------------------------------------------
WMO_TEXT = {
    0: "晴", 1: "晴", 2: "多云", 3: "阴",
    45: "雾", 48: "雾",
    51: "小雨", 53: "小雨", 55: "中雨",
    56: "冻雨", 57: "冻雨",
    61: "小雨", 63: "中雨", 65: "大雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "雪",
    80: "阵雨", 81: "阵雨", 82: "大雨",
    85: "阵雪", 86: "大雪",
    95: "雷阵雨", 96: "雷阵雨", 99: "雷阵雨",
}


def _num_of(raw):
    """从 '高温 -1℃' / '-4.8' / 34 里取出数字。"""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    m = re.search(r"[-+]?\d+(?:\.\d+)?", str(raw))
    return float(m.group()) if m else None


def _week_short(raw):
    """'星期日' / '周一' / '一' -> '周日' / '周一'。"""
    w = (raw or "").strip()
    if not w:
        return ""
    if w.startswith("星期"):
        return "周" + w[2:]
    if w.startswith("周"):
        return w
    return "周" + w[-1:]


def weather_tips(wx):
    """把预报翻译成能指导行动的一两句话（带伞/降温/温差/空气）。"""
    tips = []
    if not wx:
        return tips
    days = wx.get("days") or []
    today = days[0] if days else {}
    tmr = days[1] if len(days) > 1 else {}
    tmr_text = (tmr.get("text") or "")
    if any(k in tmr_text for k in ("雨", "雷")):
        tips.append("明天有%s，出门记得带伞" % tmr_text)
    elif "雪" in tmr_text:
        tips.append("明天有%s，路面结冰慢点走" % tmr_text)
    hi, lo = today.get("high"), today.get("low")
    th, mh = hi, tmr.get("high")
    if th is not None and mh is not None and mh - th <= -5:
        tips.append("明天降温 %.0f℃，注意添衣" % (th - mh))
    if hi is not None and lo is not None and hi - lo >= 13:
        tips.append("今日温差 %.0f℃，早晚加衣" % (hi - lo))
    aqi = wx.get("aqi")
    if aqi is not None and aqi > 100:
        tips.append("空气%s，减少户外活动" % (wx.get("quality") or "较差"))
    cur = wx.get("temp")
    if cur is not None and cur <= -10:
        tips.append("当前 %.0f℃，注意防冻" % cur)
    if not tips:
        tips.append((wx.get("notice") or "天气平稳，适合外出")[:20])
    return tips


def _http_json(url, timeout=9):
    req = urllib.request.Request(url, headers={
        "User-Agent": "R1ScreenLite/%s" % VERSION,
        "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def weather_by_cnapi(city=WEATHER_CITY):
    """中国天气网数据（中文天气现象、AQI、日出日落、四天预报）。"""
    d = _http_json("http://t.weather.itboy.net/api/weather/city/" + city)
    if not isinstance(d, dict) or str(d.get("status")) not in ("200", "0"):
        return None
    info = d.get("cityInfo") or {}
    data = d.get("data") or {}
    fc = data.get("forecast") or []
    if not fc:
        return None
    days = []
    for f in fc[:4]:
        high, low = _num_of(f.get("high")), _num_of(f.get("low"))
        days.append({
            "ymd": f.get("ymd") or "",
            "week": _week_short(f.get("week")),
            "text": f.get("type") or "",
            "high": high, "low": low,
            "aqi": _num_of(f.get("aqi")),
        })
    today = days[0]
    return {
        "source": "中国天气网",
        "city": info.get("city") or "本地",
        "updated": info.get("updateTime") or time.strftime("%H:%M"),
        "temp": _num_of(data.get("wendu")),
        "text": today["text"] or "—",
        "humidity": _num_of(data.get("shidu")),
        "quality": data.get("quality") or "",
        "pm25": _num_of(data.get("pm25")),
        "aqi": today.get("aqi"),
        "wind": "%s %s" % (fc[0].get("fx") or "", fc[0].get("fl") or "") if fc else "",
        "sunrise": fc[0].get("sunrise") or "",
        "sunset": fc[0].get("sunset") or "",
        "notice": fc[0].get("notice") or "",
        "days": days,
    }


def weather_by_openmeteo(lat=WEATHER_LAT, lon=WEATHER_LON):
    """备用源：open-meteo（无密钥），温度/湿度/风 + 四天预报。"""
    url = ("https://api.open-meteo.com/v1/forecast?latitude=%.3f&longitude=%.3f"
           "&current=temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m"
           "&daily=weather_code,temperature_2m_max,temperature_2m_min"
           "&timezone=Asia%%2FShanghai&forecast_days=4" % (lat, lon))
    d = _http_json(url)
    cur, daily = d.get("current") or {}, d.get("daily") or {}
    if not cur:
        return None
    times = daily.get("time") or []
    wk = ["一", "二", "三", "四", "五", "六", "日"]
    days = []
    for i, ymd in enumerate(times[:4]):
        try:
            t = time.strptime(ymd, "%Y-%m-%d")
            week = "周" + wk[t.tm_wday]
        except ValueError:
            week = ""
        code = (daily.get("weather_code") or [None])[i]
        days.append({"ymd": ymd, "week": week, "text": WMO_TEXT.get(code, "—"),
                     "high": (daily.get("temperature_2m_max") or [None])[i],
                     "low": (daily.get("temperature_2m_min") or [None])[i],
                     "aqi": None})
    return {
        "source": "open-meteo",
        "city": "金昌",
        "updated": time.strftime("%H:%M"),
        "temp": cur.get("temperature_2m"),
        "text": WMO_TEXT.get(cur.get("weather_code"), "—"),
        "humidity": cur.get("relative_humidity_2m"),
        "quality": "", "pm25": None, "aqi": None,
        "wind": "%.0f km/h" % cur["wind_speed_10m"] if cur.get("wind_speed_10m") is not None else "",
        "sunrise": "", "sunset": "", "notice": "",
        "days": days,
    }


class Weather(object):
    """后台线程定时抓天气；抓不到就沿用上次缓存，绝不阻塞渲染。"""

    def __init__(self, cfg=None, simulate=False):
        self.cfg = cfg
        self.simulate = simulate
        self.data = None
        self.error = None
        self.fetched_at = 0
        self.lock = threading.Lock()
        if simulate:
            self.data = self._simulated()
            return
        self._load_cache()

    @staticmethod
    def _simulated():
        return {
            "source": "模拟", "city": "金昌市", "updated": "22:40",
            "temp": -4.8, "text": "多云", "humidity": 31, "quality": "优",
            "pm25": 16, "aqi": 34, "wind": "西风 1级",
            "sunrise": "08:27", "sunset": "17:56",
            "notice": "阴晴之间，谨防紫外线侵扰",
            "days": [
                {"ymd": "2026-12-27", "week": "周日", "text": "多云", "high": -1, "low": -11, "aqi": 34},
                {"ymd": "2026-12-28", "week": "周一", "text": "晴", "high": -2, "low": -11, "aqi": 33},
                {"ymd": "2026-12-29", "week": "周二", "text": "多云", "high": -4, "low": -11, "aqi": 37},
                {"ymd": "2026-12-30", "week": "周三", "text": "阴", "high": -1, "low": -11, "aqi": 34},
            ],
        }

    # -- 缓存 --------------------------------------------------------------
    def _load_cache(self):
        try:
            with open(WEATHER_CACHE, "r", encoding="utf-8") as f:
                cached = json.load(f)
            if isinstance(cached, dict) and cached.get("days"):
                self.data = cached
                self.fetched_at = cached.get("_ts", 0)
        except (OSError, ValueError):
            pass

    def _save_cache(self, data):
        try:
            os.makedirs(os.path.dirname(WEATHER_CACHE), exist_ok=True)
            payload = dict(data)
            payload["_ts"] = self.fetched_at
            with open(WEATHER_CACHE, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
        except OSError:
            pass

    # -- 对外 --------------------------------------------------------------
    def get(self):
        with self.lock:
            return self.data

    def fetch(self):
        city = (self.cfg.get("weather_city", WEATHER_CITY) if self.cfg
                else WEATHER_CITY) or WEATHER_CITY
        data, err = None, None
        for fn, label in ((lambda: weather_by_cnapi(city), "中国天气网"),
                          (weather_by_openmeteo, "open-meteo")):
            try:
                data = fn()
                if data:
                    break
            except Exception as exc:
                err = "%s: %s" % (label, exc)
        with self.lock:
            if data:
                self.data = data
                self.fetched_at = time.time()
                self.error = None
                self._save_cache(data)
            else:
                self.error = err or "无数据"
        if data:
            log("天气已更新（%s）：%s %s℃" % (data.get("source"), data.get("text"),
                                          data.get("temp")))
        else:
            log("天气获取失败（沿用缓存）：%s" % (self.error or "无数据"))
        return data

    def run_forever(self, stop_event):
        while not stop_event.is_set():
            try:
                self.fetch()
            except Exception:
                log("天气线程异常:\n" + traceback.format_exc())
            stop_event.wait(WEATHER_TTL)


# ----------------------------------------------------------------------------
# 指标采集
# ----------------------------------------------------------------------------
class Metrics(object):
    def __init__(self, simulate=False, weather=None):
        self.simulate = simulate
        self.weather = weather
        self._cpu_prev = None
        self._cpu_pct = 0.0
        self._net_prev = None
        self._net = {"rx_rate": 0, "tx_rate": 0, "iface": "--"}
        self._t_prev = time.time()
        self._spark = [0.0] * 60
        self._sim_t = 0.0
        if simulate:                      # 预览时先铺一段波形，避免只有右侧一个尖峰
            self._spark = [1.2e6 + 1.1e6 * math.sin(i / 7.0) + 0.4e6 * math.cos(i / 3.0)
                           for i in range(60)]

    def refresh(self):
        now = time.time()
        dt = max(1e-3, now - self._t_prev)
        self._t_prev = now

        if self.simulate:
            self._sim_t += dt
            t = self._sim_t
            data = {
                "cpu_temp": 46 + 6 * math.sin(t / 13.0) + random.uniform(-0.6, 0.6),
                "cpu_pct": clamp(18 + 12 * math.sin(t / 5.0) + random.uniform(-5, 5), 1, 100),
                "mem_pct": 41 + 2.5 * math.sin(t / 31.0),
                "mem_used": 6.4 * 1024 ** 3,
                "mem_total": 15.7 * 1024 ** 3,
                "load": 0.42 + 0.2 * math.sin(t / 7.0),
                "uptime": 86400 * 3 + 7200,
                "fans": {"cpu": int(880 + 120 * math.sin(t / 9.0)),
                         "hdd": int(760 + 90 * math.sin(t / 11.0))},
                "pwm": {"cpu": 42, "hdd": 35},
                "disks": [{"dev": "nvme0", "temp": 38 + 2 * math.sin(t / 17.0)},
                          {"dev": "nvme1", "temp": 35 + 2 * math.sin(t / 21.0)}],
                "volumes": [{"name": "vol1", "total": 4 * 1024 ** 4,
                             "used": 2.7 * 1024 ** 4, "pct": 67.5}],
                "net": {"iface": "enp1s0", "rx_rate": 2.4e6 + 1.5e6 * math.sin(t / 3.0),
                        "tx_rate": 3.1e5 + 2.0e5 * math.sin(t / 4.0),
                        "rx_total": 1.2 * 1024 ** 4, "tx_total": 3.4 * 1024 ** 3},
                "ip": "192.168.0.132",
            }
            self._push_spark(data["net"]["rx_rate"])
            data["spark"] = list(self._spark)
            data["weather"] = self.weather.get() if self.weather else None
            return data

        snap = cpu_snapshot()
        if snap and self._cpu_prev:
            d_total = snap["total"] - self._cpu_prev["total"]
            d_idle = snap["idle"] - self._cpu_prev["idle"]
            if d_total > 0:
                self._cpu_pct = clamp(100.0 * (d_total - d_idle) / d_total, 0, 100)
        if snap:
            self._cpu_prev = snap

        nb = net_bytes()
        if nb and self._net_prev and nb["iface"] == self._net_prev["iface"]:
            rx = max(0, nb["rx"] - self._net_prev["rx"]) / dt
            tx = max(0, nb["tx"] - self._net_prev["tx"]) / dt
            self._net = {"iface": nb["iface"], "rx_rate": rx, "tx_rate": tx,
                         "rx_total": nb["rx"], "tx_total": nb["tx"]}
        elif nb:
            self._net = {"iface": nb["iface"], "rx_rate": 0, "tx_rate": 0,
                         "rx_total": nb["rx"], "tx_total": nb["tx"]}
        if nb:
            self._net_prev = nb

        self._push_spark(self._net.get("rx_rate", 0))
        mem = mem_info()
        return {
            "cpu_temp": cpu_temperature(),
            "cpu_pct": self._cpu_pct,
            "mem_pct": mem["pct"] if mem else None,
            "mem_used": mem["used_kb"] * 1024 if mem else None,
            "mem_total": mem["total_kb"] * 1024 if mem else None,
            "load": load_average(),
            "uptime": uptime_seconds(),
            "fans": fan_speeds(),
            "pwm": fan_pwm_percent(),
            "disks": disk_temps() + sata_temps(),
            "volumes": volumes(),
            "net": self._net,
            "ip": local_ip(),
            "spark": list(self._spark),
            "weather": self.weather.get() if self.weather else None,
        }

    def _push_spark(self, v):
        self._spark.append(float(v or 0))
        if len(self._spark) > 60:
            self._spark = self._spark[-60:]


# ----------------------------------------------------------------------------
# 字体
# ----------------------------------------------------------------------------
CJK_CANDIDATES = [
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
    "C:/Windows/Fonts/msyh.ttc",       # 仅本地预览
    "C:/Windows/Fonts/simhei.ttf",
]
NUM_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSansCondensed-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "C:/Windows/Fonts/bahnschrift.ttf",  # 仅本地预览
    "C:/Windows/Fonts/arialbd.ttf",
]


class Fonts(object):
    def __init__(self):
        self.cjk = self._first(CJK_CANDIDATES)
        self.num = self._first(NUM_CANDIDATES) or self.cjk
        self._cache = {}
        self.zh = self.cjk is not None
        if not self.zh:
            log("未找到中文字体，界面文字回退为英文")

    @staticmethod
    def _first(paths):
        for p in paths:
            if os.path.exists(p):
                try:
                    ImageFont.truetype(p, 20)
                    return p
                except Exception:
                    continue
        return None

    def get(self, size, mono=False):
        key = (int(size), bool(mono))
        if key in self._cache:
            return self._cache[key]
        path = self.num if mono and self.num else (self.cjk or self.num)
        try:
            font = ImageFont.truetype(path, int(size))
        except Exception:
            font = ImageFont.load_default()
        self._cache[key] = font
        return font

    def t(self, zh, en):
        return zh if self.zh else en


# ----------------------------------------------------------------------------
# 绘制
# ----------------------------------------------------------------------------
def track(d, x, y, w, h, frac, color, base=None):
    base = TRACK if base is None else base
    r = h / 2.0
    d.rounded_rectangle([x, y, x + w, y + h], radius=r, fill=base)
    fw = clamp(frac, 0, 1) * w
    if fw >= h * 0.6:
        d.rounded_rectangle([x, y, x + max(h, fw), y + h], radius=r, fill=color)
    elif fw > 0:
        d.ellipse([x, y, x + h, y + h], fill=color)


def ring(d, cx, cy, radius, frac, color, width=13, base=None):
    base = TRACK if base is None else base
    box = [cx - radius, cy - radius, cx + radius, cy + radius]
    d.arc(box, 135, 405, fill=base, width=width)
    end = 135 + 270 * clamp(frac, 0, 1)
    if end > 136:
        d.arc(box, 135, end, fill=color, width=width)


def card(d, box, radius=22, fill=None, border=True):
    fill = CARD if fill is None else fill
    if border:
        d.rounded_rectangle(box, radius=radius, fill=fill, outline=BORDER, width=1)
    else:
        d.rounded_rectangle(box, radius=radius, fill=fill)


# --- 天气图标（纯矢量，不依赖图标字体） ------------------------------------
ICON_ALIASES = (
    ("雷", "thunder"), ("雪", "snow"), ("雨", "rain"), ("雾", "fog"),
    ("霾", "fog"), ("沙", "fog"), ("尘", "fog"),
    ("阴", "overcast"), ("多云", "cloud"), ("云", "cloud"), ("晴", "sun"),
)


def icon_kind(text):
    t = (text or "").strip()
    for key, kind in ICON_ALIASES:
        if key in t:
            return kind
    return "cloud"


def weather_icon(d, cx, cy, size, kind, accent=None, soft=None):
    """在 (cx, cy) 为中心、边长 size 的区域画天气图标。"""
    accent = AMBER if accent is None else accent
    soft = ICON_SOFT if soft is None else soft
    s = size / 100.0
    def p(v):
        return v * s
    if kind == "sun":
        r = p(26)
        for i in range(8):
            a = math.radians(i * 45)
            x1, y1 = cx + math.cos(a) * r * 1.35, cy + math.sin(a) * r * 1.35
            x2, y2 = cx + math.cos(a) * r * 1.85, cy + math.sin(a) * r * 1.85
            d.line([x1, y1, x2, y2], fill=accent, width=max(2, int(p(5))))
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=accent)
        return
    if kind == "cloud":
        base_y = cy + p(16)
        d.ellipse([cx - p(34), base_y - p(30), cx + p(2), base_y + p(4)], fill=soft)
        d.ellipse([cx - p(8), base_y - p(42), cx + p(26), base_y + p(2)], fill=soft)
        d.ellipse([cx + p(4), base_y - p(20), cx + p(40), base_y + p(6)], fill=soft)
        d.rounded_rectangle([cx - p(34), base_y - p(12), cx + p(40), base_y + p(6)],
                            radius=p(8), fill=soft)
        return
    if kind == "overcast":
        base_y = cy + p(18)
        dim = TRACK
        d.ellipse([cx - p(30), base_y - p(46), cx + p(10), base_y - p(8)], fill=dim)
        d.rounded_rectangle([cx - p(30), base_y - p(28), cx + p(24), base_y - p(8)],
                            radius=p(8), fill=dim)
        d.ellipse([cx - p(24), base_y - p(30), cx + p(8), base_y + p(4)], fill=soft)
        d.ellipse([cx - p(4), base_y - p(38), cx + p(26), base_y + p(2)], fill=soft)
        d.rounded_rectangle([cx - p(24), base_y - p(10), cx + p(30), base_y + p(6)],
                            radius=p(8), fill=soft)
        return
    # 云 + 降水/雷电/雾
    base_y = cy + p(2)
    d.ellipse([cx - p(32), base_y - p(26), cx + p(0), base_y + p(4)], fill=soft)
    d.ellipse([cx - p(8), base_y - p(36), cx + p(22), base_y + p(0)], fill=soft)
    d.rounded_rectangle([cx - p(32), base_y - p(12), cx + p(30), base_y + p(4)],
                        radius=p(7), fill=soft)
    if kind == "rain":
        for i in range(3):
            x = cx - p(18) + i * p(16)
            d.line([x, base_y + p(12), x - p(5), base_y + p(30)],
                   fill=BLUE, width=max(2, int(p(4))))
    elif kind == "snow":
        for i in range(3):
            x = cx - p(18) + i * p(16)
            y = base_y + p(22)
            r = p(4)
            d.line([x - r, y - r, x + r, y + r], fill="#D9ECFF", width=max(2, int(p(3))))
            d.line([x - r, y + r, x + r, y - r], fill="#D9ECFF", width=max(2, int(p(3))))
    elif kind == "thunder":
        d.polygon([(cx - p(2), base_y + p(10)),
                   (cx - p(12), base_y + p(32)),
                   (cx - p(2), base_y + p(32)),
                   (cx - p(10), base_y + p(52)),
                   (cx + p(16), base_y + p(24)),
                   (cx + p(4), base_y + p(24)),
                   (cx + p(14), base_y + p(10))], fill=AMBER)
    elif kind == "fog":
        for i in range(3):
            y = base_y + p(12) + i * p(11)
            w = p(34) - i * p(4)
            d.rounded_rectangle([cx - w, y, cx + w, y + p(5)], radius=p(3), fill=ICON_SOFT)


class Renderer(object):
    def __init__(self, fonts):
        self.f = fonts

    def set_theme(self, name):
        return apply_theme(name)

    def blank(self):
        return build_background().copy()

    # -- 公共元素 ----------------------------------------------------------
    def header(self, d, title, subtitle=None, page=0, pages=4):
        d.text((24, 26), "R1", font=self.f.get(30, mono=True), fill=ACCENT)
        d.text((66, 34), title, font=self.f.get(20), fill=DIM)
        d.text((W - 24, 30), time.strftime("%H:%M"), font=self.f.get(30, mono=True),
               fill=TXT, anchor="ra")
        d.text((W - 24, 72), time.strftime("%Y-%m-%d"), font=self.f.get(13, mono=True),
               fill=FAINT, anchor="ra")
        d.line([24, 92, W - 24, 92], fill=BORDER, width=1)
        d.line([24, 92, 78, 92], fill=ACCENT, width=3)
        if subtitle:
            d.text((24, 106), subtitle, font=self.f.get(18), fill=DIM)
            d.line([24, 140, W - 24, 140], fill=BORDER, width=1)
        # 页码指示：当前页为胶囊
        cy = H - 26
        total_w = pages * 14 - 6
        x0 = (W - total_w) / 2
        for i in range(pages):
            cx = x0 + i * 14
            if i == page:
                d.rounded_rectangle([cx - 3, cy - 4, cx + 13, cy + 4],
                                    radius=4, fill=ACCENT)
            else:
                d.ellipse([cx, cy - 3, cx + 6, cy + 3], fill=TRACK)

    # -- 第 0 页：概览 ------------------------------------------------------
    def page_overview(self, m, cfg):
        img = self.blank()
        d = ImageDraw.Draw(img)
        self.header(d, self.f.t("状态总览", "OVERVIEW"), page=0)

        # 日期 + 天气摘要（顶部一条，不占卡片空间）
        wx = m.get("weather") or {}
        wk = "一二三四五六日"[time.localtime().tm_wday]
        d.text((24, 104), "周%s" % (wk),
               font=self.f.get(16), fill=DIM)
        if wx:
            bits = []
            if wx.get("text"):
                bits.append(wx["text"])
            if wx.get("temp") is not None:
                bits.append("%.0f°" % wx["temp"])
            if wx.get("quality"):
                bits.append(wx["quality"])
            if bits:
                d.text((W - 24, 104), " · ".join(bits), font=self.f.get(16),
                       fill=TXT, anchor="ra")

        temp = m.get("cpu_temp")
        tval = 0 if temp is None else temp
        pct = clamp(tval / 100.0, 0, 1)
        color = ACCENT if tval < 60 else (AMBER if tval < 78 else RED)
        cx, cy, radius = W // 2, 300, 116
        ring(d, cx, cy, radius, pct, color, width=14)
        s = "--" if temp is None else "%.0f" % temp
        d.text((cx, cy - 12), s, font=self.f.get(86, mono=True), fill=TXT, anchor="mm")
        d.text((cx, cy + 62), "°C", font=self.f.get(24), fill=DIM, anchor="mm")
        d.text((cx, cy + 100), self.f.t("CPU 温度", "CPU TEMP"),
               font=self.f.get(20), fill=DIM, anchor="mm")

        y = 448
        rows = [
            (self.f.t("CPU 占用", "CPU LOAD"), m.get("cpu_pct"), "%", BLUE),
            (self.f.t("内存占用", "MEMORY"), m.get("mem_pct"), "%", PURPLE),
        ]
        for label, value, unit, col in rows:
            card(d, [24, y, W - 24, y + 84])
            d.text((44, y + 14), label, font=self.f.get(20), fill=DIM)
            vtxt = "--" if value is None else "%.0f%s" % (value, unit)
            d.text((W - 44, y + 10), vtxt, font=self.f.get(28, mono=True),
                   fill=TXT, anchor="ra")
            track(d, 44, y + 54, W - 88, 12, (value or 0) / 100.0, col)
            y += 94

        # 风扇
        card(d, [24, y, W - 24, y + 108])
        fans = m.get("fans") or {}
        d.text((44, y + 14), self.f.t("风扇转速", "FANS"), font=self.f.get(18), fill=DIM)
        if fans.get("cpu") is None and fans.get("hdd") is None:
            # 该机风扇由主板 EC 独占管理，内核无 pwm/fan 节点：如实提示而非堆 "--"
            d.text((44, y + 40), self.f.t("主板 EC 控制", "EC MANAGED"),
                   font=self.f.get(26), fill=TXT)
            d.text((44, y + 76), self.f.t("系统未开放转速读数",
                                          "NO RPM SENSOR IN KERNEL"),
                   font=self.f.get(15), fill=DIM)
        else:
            half = (W - 88) / 2
            for i, (key, label) in enumerate((("cpu", "CPU"),
                                              ("hdd", self.f.t("机箱", "CASE")))):
                rpm = fans.get(key)
                x = 44 + i * half
                d.text((x, y + 40), label, font=self.f.get(16), fill=DIM)
                txt = "--" if rpm is None else "%d" % rpm
                font = self.f.get(30, mono=True)
                d.text((x, y + 62), txt, font=font, fill=TXT)
                w = d.textlength(txt, font=font)
                d.text((x + w + 4, y + 78), "RPM", font=self.f.get(13), fill=DIM)

        # 负载 / 在线时长 / 内存明细
        y += 118
        card(d, [24, y, W - 24, y + 118])
        d.text((44, y + 14), self.f.t("系统负载", "LOAD"), font=self.f.get(16), fill=DIM)
        ld = m.get("load")
        d.text((44, y + 36), "--" if ld is None else "%.2f" % ld,
               font=self.f.get(26, mono=True), fill=TXT)
        d.text((44, y + 72), self.f.t("在线时长", "UPTIME"), font=self.f.get(16), fill=DIM)
        d.text((44, y + 92), fmt_uptime(m.get("uptime")), font=self.f.get(16), fill=TXT)
        if m.get("mem_total"):
            d.text((W - 44, y + 14), self.f.t("内存", "MEM"), font=self.f.get(16),
                   fill=DIM, anchor="ra")
            d.text((W - 44, y + 44), "%s / %s" % (fmt_bytes(m.get("mem_used")),
                                                  fmt_bytes(m.get("mem_total"))),
                   font=self.f.get(16), fill=TXT, anchor="ra")
            d.text((W - 44, y + 72), m.get("ip") or "--", font=self.f.get(16),
                   fill=DIM, anchor="ra")

        d.text((24, H - 56), time.strftime("%m-%d %H:%M"), font=self.f.get(16), fill=FAINT)
        return img

    # -- 第 1 页：存储 ------------------------------------------------------
    def page_storage(self, m, cfg):
        img = self.blank()
        d = ImageDraw.Draw(img)
        self.header(d, self.f.t("存储", "STORAGE"), page=1)

        y = 150
        disks = m.get("disks") or []
        vols = m.get("volumes") or []
        items = [("disk", dd) for dd in disks[:4]] + [("vol", v) for v in vols[:2]]

        if not items:
            card(d, [24, y, W - 24, y + 96])
            d.text((44, y + 34), self.f.t("未检测到硬盘温度", "NO DISK SENSOR"),
                   font=self.f.get(18), fill=DIM)
        else:
            # 自适应高度：卡片数量变化时自动铺满版面
            top, bottom, gap = 150, 878, 12
            summary_h = 118 if len(items) <= 3 else 0
            avail = bottom - top - summary_h - (gap if summary_h else 0)
            h = int(clamp(avail / float(len(items)) - gap, 92, 180))
            for kind, item in items:
                card(d, [24, y, W - 24, y + h])
                if kind == "disk":
                    tp = item["temp"]
                    col = ACCENT if tp < 45 else (AMBER if tp < 60 else RED)
                    d.text((44, y + 18), item["dev"].upper(), font=self.f.get(20), fill=DIM)
                    d.text((W - 44, y + 12), "%.0f°C" % tp, font=self.f.get(32, mono=True),
                           fill=col, anchor="ra")
                    track(d, 44, y + h - 32, W - 88, 10, clamp(tp / 80.0, 0, 1), col)
                else:
                    d.text((44, y + 18), item["name"].upper(), font=self.f.get(20), fill=DIM)
                    d.text((W - 44, y + 14), "%.0f%%" % item["pct"],
                           font=self.f.get(26, mono=True), fill=TXT, anchor="ra")
                    track(d, 44, y + h - 60, W - 88, 14, item["pct"] / 100.0,
                          ACCENT if item["pct"] < 85 else AMBER)
                    d.text((44, y + h - 32), "%s / %s" % (fmt_bytes(item["used"]),
                                                          fmt_bytes(item["total"])),
                           font=self.f.get(16), fill=DIM)
                y += h + gap

        # 汇总
        if items and y + 118 <= 890:
            hot = max([dd["temp"] for dd in disks], default=None)
            card(d, [24, y, W - 24, y + 118], fill=CARD2)
            d.text((44, y + 16), self.f.t("最高盘温", "HOTTEST"), font=self.f.get(16), fill=DIM)
            d.text((44, y + 40), "--" if hot is None else "%.0f °C" % hot,
                   font=self.f.get(24, mono=True), fill=TXT)
            if vols:
                left = sum(v["total"] - v["used"] for v in vols)
                d.text((W - 44, y + 16), self.f.t("剩余空间", "FREE"),
                       font=self.f.get(16), fill=DIM, anchor="ra")
                d.text((W - 44, y + 40), fmt_bytes(left), font=self.f.get(20, mono=True),
                       fill=TXT, anchor="ra")
            d.text((44, y + 82), "%d %s" % (len(disks), self.f.t("块硬盘温度已采集",
                                                                 "DISKS SENSED")),
                   font=self.f.get(15), fill=FAINT)

        d.text((24, H - 56), time.strftime("%m-%d %H:%M"), font=self.f.get(16), fill=FAINT)
        return img

    # -- 第 2 页：网络 ------------------------------------------------------
    def page_network(self, m, cfg):
        img = self.blank()
        d = ImageDraw.Draw(img)
        net = m.get("net") or {}
        self.header(d, self.f.t("网络", "NETWORK"), subtitle=net.get("iface", "--"), page=2)

        y = 170
        # 下载
        card(d, [24, y, W - 24, y + 120])
        d.text((44, y + 18), self.f.t("下行", "DOWNLOAD"), font=self.f.get(18), fill=DIM)
        d.text((44, y + 46), fmt_rate(net.get("rx_rate")), font=self.f.get(34, mono=True),
               fill=ACCENT)
        d.text((W - 44, y + 22), self.f.t("累计 ", "TOTAL "), font=self.f.get(15),
               fill=DIM, anchor="ra")
        d.text((W - 44, y + 46), fmt_bytes(net.get("rx_total")), font=self.f.get(18),
               fill=DIM, anchor="ra")
        y += 132

        card(d, [24, y, W - 24, y + 120])
        d.text((44, y + 18), self.f.t("上行", "UPLOAD"), font=self.f.get(18), fill=DIM)
        d.text((44, y + 46), fmt_rate(net.get("tx_rate")), font=self.f.get(34, mono=True),
               fill=BLUE)
        d.text((W - 44, y + 22), self.f.t("累计 ", "TOTAL "), font=self.f.get(15),
               fill=DIM, anchor="ra")
        d.text((W - 44, y + 46), fmt_bytes(net.get("tx_total")), font=self.f.get(18),
               fill=DIM, anchor="ra")
        y += 140

        # 折线（最近 60 秒下行速率）
        card(d, [24, y, W - 24, y + 200])
        d.text((44, y + 16), self.f.t("近 60 秒下行", "LAST 60S DOWNLOAD"),
               font=self.f.get(17), fill=DIM)
        spark = (m.get("spark") or [0])[-60:]
        if len(spark) >= 2:
            peak = max(spark) or 1.0
            gx, gy, gw, gh = 44, y + 48, W - 88, 132
            pts = []
            for i, v in enumerate(spark):
                px = gx + gw * i / (len(spark) - 1.0)
                py = gy + gh - gh * clamp(v / peak, 0, 1) * 0.94
                pts.append((px, py))
            d.line(pts, fill=ACCENT, width=3, joint="curve")
            d.text((gx + gw, gy - 4), fmt_rate(peak), font=self.f.get(14), fill=DIM,
                   anchor="ra")
        y += 212

        card(d, [24, y, W - 24, y + 96])
        d.text((44, y + 16), self.f.t("本机地址", "LOCAL IP"), font=self.f.get(18), fill=DIM)
        d.text((44, y + 44), m.get("ip") or "--", font=self.f.get(28, mono=True), fill=TXT)

        d.text((24, H - 56), time.strftime("%m-%d %H:%M"), font=self.f.get(16), fill=FAINT)
        return img

    # -- 第 3 页：天气 ------------------------------------------------------
    def page_weather(self, m, cfg):
        img = self.blank()
        d = ImageDraw.Draw(img)
        wx = m.get("weather") or {}
        city = wx.get("city") or self.f.t("本地天气", "LOCAL WEATHER")
        sub = "%s · %s" % (city, wx.get("source")) if wx.get("source") else city
        self.header(d, self.f.t("天气", "WEATHER"), subtitle=sub, page=3)

        y = 170
        if not wx:
            card(d, [24, y, W - 24, y + 150])
            d.text((44, y + 30), self.f.t("天气数据未就绪", "NO WEATHER DATA"),
                   font=self.f.get(20), fill=DIM)
            d.text((44, y + 74), self.f.t("检查 NAS 是否能访问外网", "CHECK INTERNET ACCESS"),
                   font=self.f.get(15), fill=FAINT)
            d.text((24, H - 56), time.strftime("%m-%d %H:%M"), font=self.f.get(16),
                   fill=FAINT)
            return img

        text = wx.get("text") or "—"
        kind = icon_kind(text)
        accent = {"sun": AMBER, "thunder": AMBER, "rain": BLUE}.get(kind, TXT)

        # 当前天气大卡
        card(d, [24, y, W - 24, y + 278])
        weather_icon(d, 92, y + 74, 92, kind)
        d.text((150, y + 54), text, font=self.f.get(32), fill=TXT)
        d.text((150, y + 96), "%s · %s" % (city, wx.get("updated") or ""),
               font=self.f.get(15), fill=DIM)

        temp = wx.get("temp")
        ttxt = "--" if temp is None else ("%.0f" % temp)
        d.text((46, y + 146), ttxt, font=self.f.get(88, mono=True), fill=accent)
        tw = d.textlength(ttxt, font=self.f.get(88, mono=True))
        d.text((46 + tw + 6, y + 158), "°C", font=self.f.get(26), fill=DIM)

        hum = wx.get("humidity")
        line = []
        if wx.get("wind"):
            line.append(wx["wind"])
        if hum is not None:
            line.append(self.f.t("湿度 ", "HUM ") + "%.0f%%" % hum)
        if line:
            d.text((46, y + 246), "  ·  ".join(line), font=self.f.get(16), fill=DIM)

        # 空气 + 日出日落
        y += 290
        half = (W - 48 - 12) / 2.0
        aqi = wx.get("aqi")
        qcol = ACCENT if (aqi is None or aqi <= 50) else (AMBER if aqi <= 100 else RED)
        card(d, [24, y, 24 + half, y + 94])
        d.text((44, y + 12), self.f.t("空气质量", "AIR"), font=self.f.get(15), fill=DIM)
        d.text((44, y + 34), wx.get("quality") or "--", font=self.f.get(26), fill=qcol)
        d.text((44, y + 68), "AQI %s" % ("--" if aqi is None else "%.0f" % aqi),
               font=self.f.get(14), fill=DIM)

        card(d, [24 + half + 12, y, W - 24, y + 94])
        d.text((24 + half + 32, y + 12), self.f.t("日出 / 日落", "SUN"),
               font=self.f.get(15), fill=DIM)
        d.text((24 + half + 32, y + 38), wx.get("sunrise") or "--",
               font=self.f.get(18, mono=True), fill=TXT)
        d.text((24 + half + 32, y + 66), wx.get("sunset") or "--",
               font=self.f.get(18, mono=True), fill=DIM)

        # 未来三天
        y += 106
        card(d, [24, y, W - 24, y + 228])
        days = wx.get("days") or []
        cols = days[1:4] if len(days) >= 4 else days[:3]
        d.text((44, y + 12), self.f.t("未来几天", "FORECAST"), font=self.f.get(15), fill=DIM)
        if cols:
            cw = (W - 48) / float(len(cols))
            for i, day in enumerate(cols):
                cx = 24 + cw * (i + 0.5)
                label = day.get("week") or (day.get("ymd") or "")[5:]
                d.text((cx, y + 44), label, font=self.f.get(16), fill=DIM, anchor="ma")
                weather_icon(d, cx, y + 94, 52, icon_kind(day.get("text")))
                d.text((cx, y + 134), day.get("text") or "—", font=self.f.get(16),
                       fill=TXT, anchor="ma")
                hi, lo = day.get("high"), day.get("low")
                d.text((cx, y + 168), "%s° / %s°" % (
                    "--" if hi is None else "%.0f" % hi,
                    "--" if lo is None else "%.0f" % lo),
                       font=self.f.get(17, mono=True), fill=DIM, anchor="ma")

        # 出行提醒（带伞 / 降温 / 温差 / 空气质量）
        y += 240
        tips = weather_tips(wx)
        if tips and y + 78 <= 892:
            card(d, [24, y, W - 24, y + 78], fill=CARD2)
            d.rounded_rectangle([24, y + 16, 28, y + 62], radius=2, fill=ACCENT)
            d.text((44, y + 12), self.f.t("出行提醒", "HEADS UP"),
                   font=self.f.get(14), fill=DIM)
            for i, tip in enumerate(tips[:2]):
                d.text((44, y + 34 + i * 22), tip[:21], font=self.f.get(15), fill=TXT)


        d.text((24, H - 56), time.strftime("%m-%d %H:%M"), font=self.f.get(16), fill=FAINT)
        return img


# ----------------------------------------------------------------------------
# 屏幕硬件：帧缓冲 + 背光
# ----------------------------------------------------------------------------
class Screen(object):
    """屏幕输出。

    两种模式：
      * hw_socket 给定（fnOS 应用包的默认方式）：本进程以普通包用户运行，
        把整帧像素通过本机 Unix socket 交给特权助手 r1hw 写入 /dev/fb0，
        自己完全不接触 /dev/fb0 与背光设备。
      * 未给定（老的 install.sh 直装方式）：进程本身以 root 直接写设备。
    """

    def __init__(self, hw_socket=None):
        self.fd = None
        self.sock = None
        self.hw_socket = hw_socket
        self.stride = W * 4
        self.bpp = 32
        self.bl_brightness = None
        self.bl_max = 96000
        self.orig_brightness = None
        self._pad = None

    # -- 特权通道 ----------------------------------------------------------
    def _connect(self, quiet=False):
        if self.sock is not None or not self.hw_socket:
            return self.sock is not None
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(10)
            s.connect(self.hw_socket)
            self.sock = s
            log("已连接硬件助手：%s" % self.hw_socket)
            return True
        except OSError as exc:
            if not quiet:
                log("连接硬件助手失败（%s）：%s" % (self.hw_socket, exc))
            return False

    def _send(self, header, payload=b""):
        if not self._connect(quiet=True):
            return False
        try:
            self.sock.sendall(header + payload)
            return True
        except OSError as exc:
            log("硬件通道断开：%s" % exc)
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
            return False

    # -- 帧缓冲 ------------------------------------------------------------
    def open(self):
        if self.hw_socket:
            base = "/sys/class/graphics/" + os.path.basename(FB_DEV)
            stride = read_int(base + "/stride")
            if stride and stride >= W * 4:
                self.stride = stride
            # 背光只读取上限值，写操作交给助手
            if os.path.isdir(BACKLIGHT_DIR):
                for name in sorted(os.listdir(BACKLIGHT_DIR)):
                    p = os.path.join(BACKLIGHT_DIR, name, "brightness")
                    if os.path.exists(p):
                        self.bl_brightness = p
                        mx = read_int(os.path.dirname(p) + "/max_brightness")
                        if mx and mx > 0:
                            self.bl_max = mx
                        break
            for _ in range(20):
                if self._connect(quiet=True):
                    return True
                time.sleep(0.25)
            return self._connect()
        if self.fd is not None:
            return True
        if not os.path.exists(FB_DEV):
            log("警告：%s 不存在（不是 R1 / 内核未加载面板驱动），屏幕输出关闭" % FB_DEV)
            return False
        base = "/sys/class/graphics/" + os.path.basename(FB_DEV)
        stride = read_int(base + "/stride")
        if stride and stride >= W * 4:
            self.stride = stride
        bpp = read_int(base + "/bits_per_pixel")
        if bpp:
            self.bpp = bpp
        if self.bpp != 32:
            log("警告：帧缓冲为 %dbpp，按 32bpp 处理，颜色可能异常" % self.bpp)
        try:
            self.fd = os.open(FB_DEV, os.O_RDWR)
        except OSError as exc:
            log("警告：打开 %s 失败: %s" % (FB_DEV, exc))
            return False
        # 关掉文字控制台的闪烁光标，避免叠在画面上的小白块
        # （非 root 运行无写权限时静默跳过，不影响出图）
        _cursor = "/sys/class/graphics/fbcon/cursor_blink"
        if os.access(_cursor, os.W_OK):
            write_int(_cursor, 0)
        log("帧缓冲就绪：%dx%d stride=%d bpp=%d" % (W, H, self.stride, self.bpp))
        return True

    @property
    def ok(self):
        if self.hw_socket:
            return self.sock is not None
        return self.fd is not None

    def _encode(self, img):
        if img.mode != "RGB":
            img = img.convert("RGB")
        try:
            pad_w = self.stride // 4
            if self.stride % 4 == 0 and pad_w >= W:
                if self._pad is None or self._pad.size != (pad_w, H):
                    self._pad = Image.new("RGB", (pad_w, H), (0, 0, 0))
                self._pad.paste(img, (0, 0))
                return self._pad.tobytes("raw", "BGRX")
        except ValueError:
            pass
        return img.tobytes("raw", "BGRX")

    def show(self, img):
        if self.hw_socket:
            data = self._encode(img)
            return self._send(b"F %d\n" % len(data), data)
        if not self.ok:
            return False
        try:
            os.pwrite(self.fd, self._encode(img), 0)
            return True
        except OSError as exc:
            log("写帧缓冲失败: %s" % exc)
            return False

    def close(self):
        if self.sock is not None:
            try:
                self.sock.sendall(b"Q\n")
            except OSError:
                pass
            try:
                self.sock.close()
            finally:
                self.sock = None
        if self.fd is not None:
            try:
                os.close(self.fd)
            finally:
                self.fd = None

    # -- 背光 --------------------------------------------------------------
    def open_backlight(self):
        if self.bl_brightness:
            return True
        dev = None
        if os.path.isdir(BACKLIGHT_DIR):
            for name in sorted(os.listdir(BACKLIGHT_DIR)):
                p = os.path.join(BACKLIGHT_DIR, name, "brightness")
                if os.path.exists(p):
                    dev = p
                    break
        if not dev:
            log("警告：未找到背光设备，亮度调节不可用")
            return False
        self.bl_brightness = dev
        mx = read_int(os.path.dirname(dev) + "/max_brightness")
        if mx and mx > 0:
            self.bl_max = mx
        self.orig_brightness = read_int(dev)
        log("背光就绪：%s (max=%d, 当前=%s)" % (dev, self.bl_max, self.orig_brightness))
        return True

    def set_percent(self, percent):
        if self.hw_socket:
            pct = int(round(clamp(percent, 0, 100)))
            return self._send(b"B %d\n" % pct)
        if not self.bl_brightness:
            return False
        value = int(round(self.bl_max * clamp(percent, 0, 100) / 100.0))
        if value <= 0:
            write_int(BLANK_DEV, 1)
            return write_int(self.bl_brightness, 0)
        if os.path.exists(BLANK_DEV):
            write_int(BLANK_DEV, 0)
        return write_int(self.bl_brightness, value)

    def restore(self):
        if self.hw_socket:
            if self.orig_brightness is not None and self.bl_max:
                self._send(b"B %d\n" % int(round(100.0 * self.orig_brightness / self.bl_max)))
            return
        if self.bl_brightness and self.orig_brightness is not None:
            write_int(self.bl_brightness, self.orig_brightness)
        if os.path.exists(BLANK_DEV):
            write_int(BLANK_DEV, 0)


# ----------------------------------------------------------------------------
# 触摸：CST0836 触摸屏走 MT-B 协议（ABS_MT_*），没有 BTN_TOUCH
#   - 支持点击（tap）+ 左右滑动（swipe）
#   - 独立线程 + 50ms select，抬起即回调，主循环被立即唤醒重绘
# ----------------------------------------------------------------------------
EV_SYN, EV_KEY, EV_ABS = 0x00, 0x01, 0x03
ABS_X, ABS_Y = 0x00, 0x01
ABS_MT_SLOT = 0x2F
ABS_MT_POSITION_X, ABS_MT_POSITION_Y = 0x35, 0x36
ABS_MT_TRACKING_ID = 0x39
BTN_TOUCH = 0x14A

SWIPE_MIN_PX = 42          # 横向位移超过 42px（约屏宽 11%）判定为滑动
SWIPE_RATIO = 1.15         # 横向位移需明显大于纵向


def _abs_codes(event_path):
    """读取 /sys 里该 input 设备的 ABS 能力位图。"""
    node = os.path.basename(event_path)
    caps = "/sys/class/input/%s/device/capabilities/abs" % node
    try:
        with open(caps, "r") as f:
            words = f.read().split()
    except OSError:
        return set()
    codes = set()
    for wi, word in enumerate(reversed(words)):      # 内核按高位到低位打印
        try:
            value = int(word, 16)
        except ValueError:
            continue
        for bit in range(64):
            if (value >> bit) & 1:
                codes.add(wi * 64 + bit)
    return codes


def find_touch_devices():
    """找出支持 ABS_MT_POSITION_X 的输入设备。"""
    found = []
    for path in sorted(glob.glob("/dev/input/event*")):
        codes = _abs_codes(path)
        if ABS_MT_POSITION_X in codes:
            found.append(path)
    return found


class TouchParser(object):
    """把原始 event 字节流解析成 tap / swipe 手势。

    兼容两种上报顺序（TRACKING_ID 先于坐标，或坐标先于 TRACKING_ID），
    也兼容某些只发 BTN_TOUCH 的老式设备。
    """

    FRESH = 0.4   # 秒：坐标与按下事件之间的最大容忍间隔

    def __init__(self, width=W, height=H):
        self.w = width
        self.h = height
        self.slots = {}          # slot -> dict(x0,y0,x,y,t0,down)
        self.cur = 0
        self.btn = None

    def _slot(self, create=True):
        s = self.slots.get(self.cur)
        if s is None and create:
            s = {"x0": None, "y0": None, "x": None, "y": None,
                 "t0": time.time(), "down": False}
            self.slots[self.cur] = s
        return s

    def _emit(self, s, out):
        x, y = s["x"], s["y"]
        if x is None or y is None:
            return
        x0 = s["x0"] if s["x0"] is not None else x
        y0 = s["y0"] if s["y0"] is not None else y
        dx, dy = x - x0, y - y0
        if abs(dx) >= SWIPE_MIN_PX and abs(dx) >= abs(dy) * SWIPE_RATIO:
            out.append(("swipe", "right" if dx > 0 else "left", dx, dy))
        elif abs(dy) >= SWIPE_MIN_PX and abs(dy) >= abs(dx) * SWIPE_RATIO:
            out.append(("swipe", "down" if dy > 0 else "up", dx, dy))
        else:
            out.append(("tap", int(x), int(y)))

    def _down(self):
        s = self._slot()
        fresh = s["x"] is not None and (time.time() - s["t0"]) <= self.FRESH
        if not fresh:
            s["x0"] = s["y0"] = s["x"] = s["y"] = None
        s["t0"] = time.time()
        s["down"] = True
        return s

    def _up(self, out):
        s = self.slots.pop(self.cur, None)
        if s and (s["down"] or s["x"] is not None):
            self._emit(s, out)

    def feed(self, data):
        out = []
        for off in range(0, len(data) - 23, 24):
            _s, _us, etype, code, value = struct.unpack_from("<qqHHi", data, off)
            if etype == EV_ABS:
                if code == ABS_MT_SLOT:
                    self.cur = int(value)
                elif code in (ABS_MT_POSITION_X, ABS_X):
                    s = self._slot()
                    if s["down"] and s["x0"] is None:
                        s["x0"] = value
                    s["x"] = value
                elif code in (ABS_MT_POSITION_Y, ABS_Y):
                    s = self._slot()
                    if s["down"] and s["y0"] is None:
                        s["y0"] = value
                    s["y"] = value
                elif code == ABS_MT_TRACKING_ID:
                    if value >= 0:
                        self._down()
                    else:
                        self._up(out)
            elif etype == EV_KEY and code == BTN_TOUCH:
                if value == 1:
                    self.btn = self._down()
                elif value == 0 and self.btn is not None:
                    self.btn = None
                    self._up(out)
        return out


def watch_touch(on_tap, on_swipe, stop_event):
    """监听触摸设备，回调 on_tap(x, y) / on_swipe(direction, dx, dy)。"""
    devices = find_touch_devices()
    if not devices:
        log("未找到触摸设备（前屏触摸不可用，可用 Web 控制台翻页）")
        return
    fds = {}
    parsers = {}
    try:
        for path in devices:
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                continue
            fds[fd] = path
            parsers[fd] = TouchParser()
        if not fds:
            return
        log("触摸已启用：%s" % ", ".join(fds.values()))

        import select
        while not stop_event.is_set():
            ready = select.select(list(fds), [], [], 0.05)[0]
            for fd in ready:
                try:
                    data = os.read(fd, 24 * 256)
                except OSError:
                    continue
                if not data:
                    continue
                for gesture in parsers[fd].feed(data):
                    try:
                        if gesture[0] == "tap":
                            on_tap(gesture[1], gesture[2])
                        else:
                            on_swipe(gesture[1], gesture[2], gesture[3])
                    except Exception:
                        pass
    except Exception as exc:
        log("触摸监听不可用（忽略）：%s" % exc)
    finally:
        for fd in fds:
            try:
                os.close(fd)
            except OSError:
                pass


# ----------------------------------------------------------------------------
# 配置
# ----------------------------------------------------------------------------
DEFAULT_CONF = {
    "brightness": 70,          # 0-100
    "interval": 2,             # 重绘间隔（秒）
    "page_seconds": 10,        # 翻页间隔（秒），0 = 不自动翻页
    "night_start": 0,          # 夜间起始小时（含），-1 = 关闭夜间
    "night_end": 0,
    "night_brightness": 15,
    "web_port": 8686,
    "lan_access": False,        # 是否允许局域网访问 Web（默认仅 127.0.0.1）
    "web_password": "",         # 已废弃：鉴权统一使用 token 文件，此字段仅为兼容保留
    "weather_city": WEATHER_CITY,   # 中国天气网城市代码，金昌=101160601
    "theme": "aurora",              # aurora / nebula / graphite / sunset
}


class Config(object):
    def __init__(self, path=CONF_PATH):
        self.path = path
        self.data = dict(DEFAULT_CONF)
        self.lock = threading.Lock()
        self.load()

    def load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                for k, v in loaded.items():
                    if k in DEFAULT_CONF and isinstance(v, type(DEFAULT_CONF[k])):
                        self.data[k] = v
        except (OSError, ValueError):
            pass

    def save(self):
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except OSError as exc:
            log("保存配置失败: %s" % exc)

    def get(self, key, default=None):
        with self.lock:
            return self.data.get(key, default)

    def update(self, patch):
        with self.lock:
            for k, v in (patch or {}).items():
                if k not in DEFAULT_CONF:
                    continue
                if isinstance(DEFAULT_CONF[k], bool):
                    self.data[k] = bool(v)
                elif isinstance(DEFAULT_CONF[k], int):
                    try:
                        self.data[k] = int(v)
                    except (TypeError, ValueError):
                        continue
                elif isinstance(DEFAULT_CONF[k], str):
                    self.data[k] = str(v)
            snapshot = dict(self.data)
        self.save()
        return snapshot


def effective_brightness(cfg):
    """按夜间时段计算实际亮度百分比。"""
    hour = time.localtime().tm_hour
    start, end = cfg.get("night_start", -1), cfg.get("night_end", -1)
    if start is None or end is None or start < 0 or end < 0:
        return cfg.get("brightness", 70)
    night = (start <= hour < end) if start <= end else (hour >= start or hour < end)
    return cfg.get("night_brightness", 15) if night else cfg.get("brightness", 70)


# ----------------------------------------------------------------------------
# Web 控制台（默认仅本机监听 + 令牌鉴权）
#   * 默认绑定 127.0.0.1，需要局域网访问时在配置里显式打开 lan_access
#   * 所有请求都要令牌：网页用登录表单换 HttpOnly Cookie，脚本可用
#     Authorization: Bearer <token>
#   * 令牌在首次启动时随机生成，保存在 <conf dir>/token（0600）
# ----------------------------------------------------------------------------
SESSION_COOKIE = "r1s"
SESSION_VALUE = "r1screen-session-v1"


def load_token(path):
    """读取或生成 32 字节随机令牌（十六进制 64 位），文件权限 0600。"""
    try:
        with open(path, "r") as f:
            tok = f.read().strip()
        if len(tok) >= 32:
            return tok
    except OSError:
        pass
    tok = binascii.hexlify(os.urandom(32)).decode()
    try:
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(tok + "\n")
        os.chmod(path, 0o600)
        log("已生成访问令牌：%s（%s）" % (path, tok[:8] + "…"))
    except OSError as exc:
        log("写令牌文件失败：%s" % exc)
    return tok


def session_cookie_value(token):
    return hmac.new(token.encode(), SESSION_VALUE.encode(), hashlib.sha256).hexdigest()


LOGIN_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>R1 Screen Lite · 登录</title>
<style>
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;background:#0a0d10;color:#e8eef4;min-height:100vh;display:flex;
 align-items:center;justify-content:center;padding:24px;
 font:15px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif}
.box{width:100%;max-width:420px;background:#141a20;border-radius:16px;padding:22px}
h1{font-size:18px;margin:0 0 6px}
.sub{color:#7c8a97;font-size:13px;margin-bottom:18px}
input{width:100%;background:#0e141a;border:1px solid #24303a;color:#e8eef4;
 border-radius:10px;padding:11px 12px;font-size:15px}
button{margin-top:14px;width:100%;background:#3ddc97;color:#06170f;border:0;
 border-radius:11px;padding:12px;font-size:15px;font-weight:600}
.err{color:#ff7b85;font-size:13px;margin-top:12px;min-height:18px}
.hint{color:#59666f;font-size:12px;margin-top:16px}
code{background:#0e141a;padding:2px 6px;border-radius:6px;font-size:12px}
</style></head><body>
<div class="box">
 <h1>R1 Screen Lite</h1>
 <div class="sub">请输入访问令牌以继续</div>
 <form method="post" action="login">
  <input type="password" name="token" placeholder="访问令牌" autofocus autocomplete="current-password">
  <button type="submit">登录</button>
 </form>
 <div class="err">__ERROR__</div>
 <div class="hint">令牌保存在 NAS 的 <code>/vol*/…/apps/r1screen-lite/etc/token</code>，也可以在 SSH 里执行
 <code>r1screen.py --show-token</code> 或查看应用日志获取。</div>
</div></body></html>
"""

WEB_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>R1 Screen Lite</title>
<style>
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;background:#0a0d10;color:#e8eef4;
 font:15px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
 padding:20px;max-width:560px;margin:0 auto}
h1{font-size:19px;margin:0 0 4px}
.sub{color:#7c8a97;font-size:13px;margin-bottom:18px}
.card{background:#141a20;border-radius:14px;padding:16px;margin-bottom:14px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.k{color:#7c8a97;font-size:12px}
.v{font-size:19px;font-variant-numeric:tabular-nums}
label{display:block;color:#7c8a97;font-size:13px;margin:12px 0 6px}
input[type=range]{width:100%}
input[type=number],input[type=password],select{width:100%;background:#0e141a;border:1px solid #24303a;
 color:#e8eef4;border-radius:10px;padding:9px 11px;font-size:15px}
button{margin-top:14px;width:100%;background:#3ddc97;color:#06170f;border:0;border-radius:11px;
 padding:12px;font-size:15px;font-weight:600}
button:active{opacity:.8}
.hint{color:#59666f;font-size:12px;margin-top:10px}
.grid4{display:grid;grid-template-columns:repeat(4,1fr);gap:8px}
.pb{margin:0;background:#1d2731;color:#e8eef4;border:0;border-radius:9px;
 padding:10px 0;font-size:13px;font-weight:500}
.pb:active{background:#2b3844}
.row{display:flex;justify-content:space-between;align-items:center;gap:10px}
.out{color:#7c8a97;font-size:13px;background:#0e141a;border:1px solid #24303a;border-radius:9px;padding:8px 10px;flex:1}
</style></head><body>
<h1>R1 Screen Lite</h1>
<div class="sub">前屏监控 · <span id="ver">-</span> · 已登录</div>

<div class="card">
 <div class="grid">
  <div><div class="k">CPU 温度</div><div class="v" id="cpu_temp">-</div></div>
  <div><div class="k">CPU 占用</div><div class="v" id="cpu_pct">-</div></div>
  <div><div class="k">内存</div><div class="v" id="mem">-</div></div>
  <div><div class="k">负载</div><div class="v" id="load">-</div></div>
  <div><div class="k">CPU 风扇</div><div class="v" id="fan_cpu">-</div></div>
  <div><div class="k">机箱风扇</div><div class="v" id="fan_hdd">-</div></div>
  <div><div class="k">下行</div><div class="v" id="rx">-</div></div>
  <div><div class="k">上行</div><div class="v" id="tx">-</div></div>
  <div><div class="k">天气</div><div class="v" id="wx">-</div></div>
  <div><div class="k">气温</div><div class="v" id="wx_t">-</div></div>
 </div>
</div>

<div class="card">
 <label>界面主题</label>
 <select id="theme">
  <option value="aurora">极光青（深青绿渐变，默认）</option>
  <option value="nebula">深空紫（紫蓝渐变）</option>
  <option value="graphite">石墨灰（冷灰中性）</option>
  <option value="sunset">暮色橙（暖橙渐变）</option>
 </select>
</div>

<div class="card">
 <label>前屏页面（点一下就切换）</label>
 <div class="grid4" id="pages"></div>
</div>

<div class="card">
 <label>屏幕亮度 <span id="bl_v"></span>%</label>
 <input type="range" id="brightness" min="5" max="100" step="1">
 <label>自动翻页间隔（秒，0 = 关闭）</label>
 <input type="number" id="page_seconds" min="0" max="3600">
 <label>夜间时段（小时，-1 = 不启用）</label>
 <div style="display:flex;gap:10px">
  <input type="number" id="night_start" min="-1" max="23" placeholder="开始">
  <input type="number" id="night_end" min="-1" max="23" placeholder="结束">
 </div>
 <label>夜间亮度 %</label>
 <input type="number" id="night_brightness" min="0" max="100">
 <button id="save">保存设置</button>
 <div class="hint">改动即时生效，保存在应用自己的 etc/config.json</div>
</div>

<div class="card">
 <label>网络访问范围</label>
 <div class="row">
  <div class="out" id="bind_info">-</div>
 </div>
 <label style="display:flex;align-items:center;gap:8px;margin-top:12px">
  <input type="checkbox" id="lan_access" style="width:auto">
  <span style="color:#e8eef4">允许局域网内其它设备访问（仍然需要令牌）</span>
 </label>
 <button id="save_net">保存并重启 Web 服务</button>
 <div class="hint">默认只监听 127.0.0.1，即只能从 NAS 本机访问；开启后端口会对局域网开放，请务必保管好令牌。</div>
</div>

<div class="card">
 <button id="logout" style="background:#2b3844;color:#e8eef4">退出登录</button>
</div>

<script>
const $=id=>document.getElementById(id);
async function tick(){
 try{
  const r=await fetch('api/status');const d=await r.json();
  $('ver').textContent=d.version;
  $('cpu_temp').textContent=d.cpu_temp==null?'--':d.cpu_temp.toFixed(0)+' °C';
  $('cpu_pct').textContent=d.cpu_pct.toFixed(0)+' %';
  $('mem').textContent=d.mem_pct==null?'--':d.mem_pct.toFixed(0)+' %';
  $('load').textContent=d.load==null?'--':d.load.toFixed(2);
  const noFan=d.fans.cpu==null&&d.fans.hdd==null;
  $('fan_cpu').textContent=noFan?'主板 EC 管理':(d.fans.cpu==null?'--':d.fans.cpu+' RPM');
  $('fan_hdd').textContent=noFan?'系统无转速读数':(d.fans.hdd==null?'--':d.fans.hdd+' RPM');
  $('rx').textContent=d.net.rx_rate==null?'--':d.net.rx_rate.toFixed(0)+' KB/s';
  $('tx').textContent=d.net.tx_rate==null?'--':d.net.tx_rate.toFixed(0)+' KB/s';
  if(d.weather){$('wx').textContent=d.weather.text||'--';
   $('wx_t').textContent=d.weather.temp==null?'--':d.weather.temp.toFixed(0)+' °C';}
 }catch(e){}
}
async function loadConf(){
 const r=await fetch('api/config');const c=await r.json();
 $('brightness').value=c.brightness;$('bl_v').textContent=c.brightness;
 $('theme').value=c.theme||'aurora';
 $('page_seconds').value=c.page_seconds;
 $('night_start').value=c.night_start;$('night_end').value=c.night_end;
 $('night_brightness').value=c.night_brightness;
 $('lan_access').checked=!!c.lan_access;
 $('bind_info').textContent=c.lan_access?'0.0.0.0:'+c.web_port+'（局域网可访问）':'127.0.0.1:'+c.web_port+'（仅本机）';
}
$('brightness').oninput=e=>$('bl_v').textContent=e.target.value;
$('brightness').onchange=e=>post({brightness:+e.target.value});
$('theme').onchange=e=>post({theme:e.target.value});
$('save').onclick=()=>post({
 page_seconds:+$('page_seconds').value,
 night_start:+$('night_start').value,
 night_end:+$('night_end').value,
 night_brightness:+$('night_brightness').value
}).then(()=>$('save').textContent='已保存 ✓');
$('save_net').onclick=()=>post({lan_access:$('lan_access').checked, restart_web:true});
$('logout').onclick=async()=>{await fetch('logout',{method:'POST'});location.href='/';};
async function post(body){
 return fetch('api/config',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify(body)});
}
loadConf();tick();setInterval(tick,3000);
(function(){
 const names=['总览','存储','网络','天气'];
 names.forEach(function(n,i){
  const b=document.createElement('button');
  b.className='pb';b.textContent=n;
  b.onclick=function(){post({goto_page:i});};
  $('pages').appendChild(b);
 });
})();
</script></body></html>
"""


class _UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """把标准库 HTTP 服务挂在 Unix socket 上（供 fnOS 统一网关反代）。"""

    daemon_threads = True
    allow_reuse_address = True
    server_name = "r1screen"
    server_port = 0


class WebServer(threading.Thread):
    daemon = True

    def __init__(self, app, token, token_path, gateway_socket=None):
        threading.Thread.__init__(self, name="web")
        self.app = app
        self.token = token
        self.token_path = token_path
        self.gateway_socket = gateway_socket
        self.gateway_prefix = "/app/" + os.environ.get("TRIM_APPNAME", "r1screen-lite")
        self.unixd = None
        self.httpd = None
        self.cookie = session_cookie_value(token)
        self.fails = {}
        self.fail_lock = threading.Lock()

    # -- 鉴权 --------------------------------------------------------------
    def _authed(self, handler):
        if getattr(handler.server, "gateway", False):
            # 网关已校验 NAS 登录态并转发用户 Header，这里以 Header 为准
            return bool(handler.headers.get("X-Trim-Userid"))
        cookies = handler.headers.get("Cookie", "")
        for part in cookies.split(";"):
            k, _, v = part.strip().partition("=")
            if k == SESSION_COOKIE and hmac.compare_digest(v.strip(), self.cookie):
                return True
        auth = handler.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            import hmac as _h
            if _h.compare_digest(auth[7:].strip(), self.token):
                return True
        return False

    def _too_many(self, ip):
        with self.fail_lock:
            n, last = self.fails.get(ip, (0, 0.0))
            if n >= 5 and time.time() - last < 60:
                return True
            return False

    def _note_fail(self, ip):
        with self.fail_lock:
            n, _ = self.fails.get(ip, (0, 0.0))
            self.fails[ip] = (n + 1, time.time())

    def _note_ok(self, ip):
        with self.fail_lock:
            self.fails.pop(ip, None)

    # -- 服务 --------------------------------------------------------------
    def run(self):
        app = self.app
        cfg = app.cfg
        port = int(cfg.get("web_port", 8686))
        bind_lan = bool(cfg.get("lan_access", False))
        addr = "0.0.0.0" if bind_lan else "127.0.0.1"
        server = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "r1screen/" + VERSION

            def log_message(self, fmt, *args):
                pass

            def _ip(self):
                return self.client_address[0] if self.client_address else "-"

            def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
                data = body if isinstance(body, bytes) else body.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                for k, v in (extra or []):
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def _redirect(self, to, extra=None):
                self.send_response(303)
                self.send_header("Location", to)
                self.send_header("Cache-Control", "no-store")
                for k, v in (extra or []):
                    self.send_header(k, v)
                self.end_headers()

            def _path_only(self):
                path = self.path.split("?")[0]
                if getattr(self.server, "gateway", False):
                    prefix = getattr(self.server, "gateway_prefix", "")
                    if prefix and path.startswith(prefix):
                        path = path[len(prefix):] or "/"
                return path

            def _is_gateway(self):
                return bool(getattr(self.server, "gateway", False))

            def _admin(self):
                if self._is_gateway():
                    return self.headers.get("X-Trim-Isadmin", "").lower() == "true"
                return True          # 持有令牌即视为管理员

            def _same_origin(self):
                if self._is_gateway():
                    return True      # 网关已做会话校验，前缀由系统固定
                origin = self.headers.get("Origin")
                if not origin:
                    return True
                host = self.headers.get("Host", "")
                return origin.split("//", 1)[-1] == host

            def do_GET(self):
                path = self._path_only()
                if path in ("/", "/index.html"):
                    if server._authed(self):
                        self._send(200, WEB_HTML, "text/html; charset=utf-8")
                    else:
                        self._send(200, LOGIN_HTML.replace("__ERROR__", ""),
                                   "text/html; charset=utf-8")
                    return
                if path == "/healthz":
                    # 只返回存活状态，不含任何设备信息，供系统探活
                    self._send(200, '{"ok":true}')
                    return
                if not server._authed(self):
                    self._send(401, '{"ok":false,"error":"unauthorized"}')
                    return
                if path == "/api/status":
                    self._send(200, json.dumps(app.status_json()))
                elif path == "/api/config":
                    self._send(200, json.dumps(app.cfg.data))
                else:
                    self._send(404, '{"ok":false}')

            def do_POST(self):
                path = self._path_only()
                if path == "/login":
                    self._login()
                    return
                if path == "/logout":
                    self._redirect("/", [("Set-Cookie",
                                          "%s=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"
                                          % SESSION_COOKIE)])
                    return
                if not server._authed(self):
                    self._send(401, '{"ok":false,"error":"unauthorized"}')
                    return
                if not self._same_origin():
                    self._send(403, '{"ok":false,"error":"bad origin"}')
                    return
                if not self._admin():
                    self._send(403, '{"ok":false,"error":"admin required"}')
                    return
                if path != "/api/config":
                    self._send(404, '{"ok":false}')
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length > 4096:
                        self._send(413, '{"ok":false,"error":"too large"}')
                        return
                    patch = json.loads(self.rfile.read(length) or b"{}")
                    if not isinstance(patch, dict):
                        raise ValueError
                except Exception:
                    self._send(400, '{"ok":false,"error":"bad json"}')
                    return
                patch = {k: v for k, v in patch.items()
                         if k in app.cfg.data and k not in ("web_password",)}
                restart = bool(patch.pop("restart_web", False))
                data = app.cfg.update(patch)
                goto = patch.get("goto_page")
                if goto is not None:
                    try:
                        app.goto_page(int(goto))
                    except (TypeError, ValueError):
                        pass
                if "theme" in patch:
                    app.render.set_theme(app.cfg.get("theme", "aurora"))
                app.apply_brightness()
                self._send(200, json.dumps({"ok": True, "config": data,
                                            "restart_web": restart}))
                if restart:
                    app.request_web_restart()

            def _login(self):
                ip = self._ip()
                if server._too_many(ip):
                    self._send(429, LOGIN_HTML.replace("__ERROR__", "尝试过于频繁，请 1 分钟后再试"),
                               "text/html; charset=utf-8")
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length > 2048:
                        raise ValueError
                    raw = self.rfile.read(length).decode("utf-8", "replace")
                except Exception:
                    raw = ""
                token = ""
                for part in raw.split("&"):
                    k, _, v = part.partition("=")
                    if k == "token":
                        token = urllib.parse.unquote_plus(v)
                ok = bool(token) and hmac.compare_digest(token, server.token)
                if not ok:
                    server._note_fail(ip)
                    time.sleep(0.4)
                    self._send(401, LOGIN_HTML.replace("__ERROR__", "令牌不正确"),
                               "text/html; charset=utf-8")
                    return
                server._note_ok(ip)
                cookie = "%s=%s; Path=/; Max-Age=604800; HttpOnly; SameSite=Strict" % (
                    SESSION_COOKIE, server.cookie)
                self._redirect("/", [("Set-Cookie", cookie)])

        # 统一网关入口：只开本机 Unix socket，由 fnOS 校验登录态后转发
        if self.gateway_socket:
            try:
                if os.path.exists(self.gateway_socket):
                    os.unlink(self.gateway_socket)
                self.unixd = _UnixHTTPServer(self.gateway_socket, Handler)
                self.unixd.ws = self
                self.unixd.gateway = True
                self.unixd.gateway_prefix = self.gateway_prefix
                threading.Thread(target=self.unixd.serve_forever,
                                 name="web-gateway", daemon=True).start()
                log("统一网关入口：%s → %s" % (self.gateway_prefix, self.gateway_socket))
            except Exception as exc:
                log("网关 socket 创建失败（%s），仅保留本机端口" % exc)
                self.unixd = None

        for attempt in range(3):
            try:
                self.httpd = ThreadingHTTPServer((addr, port), Handler)
                self.httpd.ws = self
                self.httpd.gateway = False
                break
            except OSError as exc:
                err = exc
                log("Web 端口 %s:%d 启动失败(%s)，10 秒后重试" % (addr, port, exc))
                time.sleep(10)
        if self.httpd is None:
            log("Web 控制台未启动（不影响前屏显示）")
            return
        if bind_lan:
            log("Web 控制台：http://<NAS-IP>:%d （已允许局域网，需令牌登录）" % port)
        else:
            log("Web 控制台：http://127.0.0.1:%d （仅本机，需令牌登录）" % port)
        self.httpd.serve_forever()

    def stop_server(self):
        if self.httpd is not None:
            threading.Thread(target=self.httpd.shutdown, daemon=True).start()
        if self.unixd is not None:
            threading.Thread(target=self.unixd.shutdown, daemon=True).start()


# ----------------------------------------------------------------------------
# 主应用
# ----------------------------------------------------------------------------
class App(object):
    def __init__(self, args):
        self.args = args
        self.cfg = Config(args.config or CONF_PATH)
        self.token_path = (getattr(args, "token_file", None)
                           or os.path.join(os.path.dirname(self.cfg.path), "token"))
        self.token = "" if getattr(args, "no_web", False) else load_token(self.token_path)
        self.web = None
        self.fonts = Fonts()
        self.render = Renderer(self.fonts)
        self.render.set_theme(self.cfg.get("theme", "aurora"))
        self.weather = Weather(self.cfg, simulate=args.simulate)
        self.metrics = Metrics(simulate=args.simulate, weather=self.weather)
        self.screen = Screen(hw_socket=getattr(args, "hw_socket", None))
        self.page = 0
        self.pages = 4
        self.stop = threading.Event()
        self._dirty = threading.Event()      # 需要立即重绘（触摸/配置变化）
        self._need_render = True
        self._last_page_switch = time.time()
        self._last = {"cpu_temp": None, "cpu_pct": 0.0, "mem_pct": None,
                      "load": None, "fans": {}, "net": {}, "disks": [],
                      "volumes": [], "uptime": None, "ip": None,
                      "mem_used": None, "mem_total": None, "spark": []}
        self._render_lock = threading.Lock()

    # -- 状态 --------------------------------------------------------------
    def status_json(self):
        with self._render_lock:
            m = self._last
        net = dict(m.get("net") or {})
        return {
            "version": VERSION,
            "cpu_temp": m.get("cpu_temp"),
            "cpu_pct": m.get("cpu_pct") or 0.0,
            "mem_pct": m.get("mem_pct"),
            "load": m.get("load"),
            "fans": m.get("fans") or {},
            "net": {"rx_rate": (net.get("rx_rate") or 0) / 1024.0,
                    "tx_rate": (net.get("tx_rate") or 0) / 1024.0,
                    "iface": net.get("iface", "--")},
            "disks": m.get("disks") or [],
            "uptime": m.get("uptime"),
            "page": self.page,
            "weather": self._weather_json(),
        }

    def _weather_json(self):
        wx = self.weather.get() or {}
        return {"city": wx.get("city"), "text": wx.get("text"),
                "temp": wx.get("temp"), "humidity": wx.get("humidity"),
                "quality": wx.get("quality"), "aqi": wx.get("aqi"),
                "source": wx.get("source"), "updated": wx.get("updated")}

    def apply_brightness(self):
        if self.screen.bl_brightness:
            self.screen.set_percent(effective_brightness(self.cfg))

    # -- 渲染 --------------------------------------------------------------
    def frame(self, page=None):
        page = self.page if page is None else page
        with self._render_lock:
            m = dict(self._last)
        if page == 0:
            return self.render.page_overview(m, self.cfg)
        if page == 1:
            return self.render.page_storage(m, self.cfg)
        if page == 2:
            return self.render.page_network(m, self.cfg)
        return self.render.page_weather(m, self.cfg)

    def next_page(self):
        self.page = (self.page + 1) % self.pages
        self._last_page_switch = time.time()
        self._need_render = True
        self._dirty.set()
        log("切换到第 %d 页" % (self.page + 1))

    def prev_page(self):
        self.page = (self.page - 1) % self.pages
        self._last_page_switch = time.time()
        self._need_render = True
        self._dirty.set()
        log("切换到第 %d 页" % (self.page + 1))

    # -- 触摸回调 ----------------------------------------------------------
    def on_tap(self, x, y):
        """点击：左 1/3 上一页，其余下一页（点哪里都立刻响应）。"""
        if x < W / 3.0:
            self.prev_page()
        else:
            self.next_page()

    def on_swipe(self, direction, dx=0, dy=0):
        """滑动：左滑下一页，右滑上一页。"""
        if direction == "left":
            self.next_page()
        elif direction == "right":
            self.prev_page()

    def goto_page(self, page):
        """手动指定页面（Web 控制台按钮用）。"""
        try:
            page = int(page)
        except (TypeError, ValueError):
            return self.page
        self.page = page % self.pages
        self._last_page_switch = time.time()
        self._need_render = True
        self._dirty.set()
        log("手动切换到第 %d 页" % (self.page + 1))
        return self.page

    # -- 主循环 ------------------------------------------------------------
    def run(self):
        log("R1 Screen Lite v%s 启动（Python %s）" % (VERSION, sys.version.split()[0]))
        if self.screen.open():
            self._need_render = True
        self.screen.open_backlight()
        self.apply_brightness()

        log("访问令牌位置：%s（首次启动自动生成，0600）" % self.token_path)
        if not self.args.no_web:
            self.web = WebServer(self, self.token, self.token_path,
                                 gateway_socket=getattr(self.args, "gateway_socket", None))
            self.web.start()

        threading.Thread(target=watch_touch, args=(self.on_tap, self.on_swipe, self.stop),
                         name="touch", daemon=True).start()
        threading.Thread(target=self.weather.run_forever, args=(self.stop,),
                         name="weather", daemon=True).start()

        interval = max(1, int(self.cfg.get("interval", 2)))
        next_data = 0.0
        while not self.stop.is_set():
            try:
                now = time.time()
                due_data = now >= next_data
                if due_data or self._dirty.is_set():
                    self._dirty.clear()
                    if due_data:
                        data = self.metrics.refresh()
                        with self._render_lock:
                            self._last = data
                        next_data = time.time() + interval
                        page_sec = int(self.cfg.get("page_seconds", 10) or 0)
                        if page_sec > 0 and time.time() - self._last_page_switch >= page_sec:
                            self.next_page()
                            self._dirty.clear()
                    if self.screen.ok:
                        self.screen.show(self.frame())
                    self._need_render = False
                    # 亮度跟随夜间时段
                    if self.screen.bl_brightness:
                        target = effective_brightness(self.cfg)
                        if target != getattr(self, "_last_bl", None):
                            self.screen.set_percent(target)
                            self._last_bl = target
            except Exception:
                log("主循环异常:\n" + traceback.format_exc())
                self.stop.wait(1.0)
            # 触摸/配置变化立即唤醒；否则最多 0.25 秒后再看是否到刷新点
            self._dirty.wait(min(0.25, max(0.02, next_data - time.time())))

        log("退出：恢复背光并关闭屏幕输出")
        try:
            self.screen.restore()
            self.screen.close()
        except Exception:
            pass

    def request_web_restart(self):
        """配置改变监听范围后，重启 Web 线程（不动渲染与触摸）。"""
        def _restart():
            old = self.web
            if old is not None:
                old.stop_server()
                time.sleep(1.2)
            self.web = WebServer(self, self.token, self.token_path,
                                 gateway_socket=getattr(self.args, "gateway_socket", None))
            self.web.start()

        threading.Thread(target=_restart, name="web-restart", daemon=True).start()

    def shutdown(self):
        self.stop.set()


# ----------------------------------------------------------------------------
# 命令行
# ----------------------------------------------------------------------------
def do_preview(args):
    """渲染三页 PNG，用于本地检查排版（不需要硬件）。"""
    app = App(argparse.Namespace(config=args.config, simulate=True,
                                 no_web=True, probe=False, preview=args.preview))
    app._last = app.metrics.refresh()
    out = os.path.abspath(args.preview)
    os.makedirs(out, exist_ok=True)
    names = ["1-overview.png", "2-storage.png", "3-network.png", "4-weather.png"]
    for i, name in enumerate(names):
        img = app.frame(i)
        path = os.path.join(out, name)
        img.save(path)
        print("已输出", path)
    # 拼一张横向预览图方便查看
    strip = Image.new("RGB", (W * 4 + 60, H), "#05070a")
    for i in range(4):
        strip.paste(app.frame(i), (i * (W + 20), 0))
    preview_path = os.path.join(out, "preview-all.png")
    strip.save(preview_path)
    print("已输出", preview_path)


def do_probe(args):
    print("Python      :", sys.version.split()[0])
    print("Pillow      :", getattr(Image, "__version__", "?"))
    print("帧缓冲      :", "存在" if os.path.exists(FB_DEV) else "不存在")
    if os.path.exists(FB_DEV):
        base = "/sys/class/graphics/fb0"
        for k in ("virtual_size", "stride", "bits_per_pixel"):
            print("  %-14s: %s" % (k, read_text(base + "/" + k, 64)))
    bl = glob.glob(BACKLIGHT_DIR + "/*/brightness")
    print("背光        :", bl[0] if bl else "未找到")
    print("触摸设备    :", find_touch_devices() or "未找到")
    print("CPU 温度    :", cpu_temperature())
    print("风扇        :", fan_speeds())
    print("硬盘温度    :", disk_temps() + sata_temps())
    print("存储空间    :", volumes())
    print("网卡        :", default_iface(), local_ip())
    print("中文字体    :", Fonts().cjk or "无（界面用英文）")


def do_touch_probe(args):
    """实时打印触摸手势，用于确认触摸屏是否正常（10 秒后退出）。"""
    devs = find_touch_devices()
    print("触摸设备    :", devs or "未找到")
    if not devs:
        return 1
    import select
    fds = {}
    parser = TouchParser()
    for path in devs:
        try:
            fds[os.open(path, os.O_RDONLY | os.O_NONBLOCK)] = path
        except OSError:
            pass
    print("请用手指在前屏上点一下 / 左右滑动，监听 15 秒…")
    t_end = time.time() + 15
    try:
        while time.time() < t_end:
            ready = select.select(list(fds), [], [], 0.1)[0]
            for fd in ready:
                try:
                    data = os.read(fd, 24 * 256)
                except OSError:
                    continue
                for g in parser.feed(data):
                    print("  ", time.strftime("%H:%M:%S"), g)
    finally:
        for fd in fds:
            os.close(fd)
    return 0


def main():
    global _VERBOSE
    p = argparse.ArgumentParser(description="R1 Screen Lite —— R1 前屏监控（免激活）")
    p.add_argument("--config", help="配置文件路径（默认 %s）" % CONF_PATH)
    p.add_argument("--preview", help="渲染三页 PNG 到指定目录后退出")
    p.add_argument("--probe", action="store_true", help="打印硬件探测结果后退出")
    p.add_argument("--touch-probe", action="store_true", help="实时打印触摸手势后退出（调试）")
    p.add_argument("--simulate", action="store_true", help="使用模拟数据（调试用）")
    p.add_argument("--no-web", action="store_true", help="不启动 Web 控制台")
    p.add_argument("--hw-socket", help="特权硬件助手的 Unix socket（fnOS 应用包使用）")
    p.add_argument("--gateway-socket", help="fnOS 统一网关的 Unix socket 路径")
    p.add_argument("--token-file", help="Web 访问令牌文件（默认与配置同目录的 token）")
    p.add_argument("--show-token", action="store_true", help="打印 Web 访问令牌后退出")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()
    _VERBOSE = args.verbose

    if args.show_token:
        path = args.token_file or os.path.join(
            os.path.dirname(args.config or CONF_PATH), "token")
        print(load_token(path))
        return 0
    if args.preview:
        do_preview(args)
        return 0
    if args.probe:
        do_probe(args)
        return 0
    if args.touch_probe:
        return do_touch_probe(args)

    app = App(args)

    def _sig(signum, frame):
        app.shutdown()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _sig)
        except ValueError:
            pass
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
