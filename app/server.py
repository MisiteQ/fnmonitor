#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fnMonitor - 飞牛 fnOS 系统监控后端
====================================
功能：
  1. 系统资源采集：CPU / 内存 / 磁盘 / 网络 / 温度 / 负载 / 运行时间
  2. Docker 容器监控：容器列表、状态、CPU / 内存占用、端口
  3. 功能模块检测：文件共享、影视、相册、下载、SSH 等运行状态
  4. 历史趋势：SQLite 持久化，保留 N 天，提供趋势查询 API
  5. HTTP API + 静态面板（零第三方依赖，仅 Python 标准库）

用法：
  python3 server.py --port 8777 --data-dir /vol1/@appdata/fnmonitor
"""
import argparse
import base64
import csv
import functools
import gzip
import hashlib
import hmac
import http.client
import io
import ipaddress
import json
import math
import os
try:
    import pwd  # Unix-only: 非 root 运行时解析包用户名
except ImportError:
    pwd = None
import re
import shutil
import signal
import socket
import sqlite3
import ssl
import stat
import subprocess
import sys
import threading
import time
import traceback
import xml.etree.ElementTree as ET
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
import urllib.parse
import urllib.request
import urllib.error

# 推送历史模块（app/utils/push_history.py，与主文件同目录）
_app_dir = os.path.dirname(os.path.abspath(__file__))
if _app_dir not in sys.path:
    sys.path.insert(0, _app_dir)
from utils import push_history as _push_history
# UPS 电源采集（NUT upsc 客户端）
try:
    from utils import ups as _ups_mod
    _UPS_AVAILABLE = True
except Exception as _ups_e:
    _ups_mod = None
    _UPS_AVAILABLE = False
    print("[fnmonitor] UPS 模块不可用：%s" % str(_ups_e)[:120])
# fnOS 日志事件监控运行时（P3）
try:
    from utils import monitor_runtime as _monitor_runtime_mod
    from utils import access_diagnostics as _access_diag_mod
    _MONITOR_RUNTIME_AVAILABLE = True
except Exception as _mr_e:
    _monitor_runtime_mod = None
    _access_diag_mod = None
    _MONITOR_RUNTIME_AVAILABLE = False

def _read_manifest_version():
    """从 manifest 读取权威版本号（打包版本由 manifest 决定，避免与应用内常量双处维护不一致）。
    依次尝试：TRIM_APPDEST（fnOS 应用目录，最优先）、fnOS 应用注册目录（/var/apps、
    /volN/@appcenter 等，安装位置随机器不同）、仓库布局 app/ 上一级（开发环境）。
    绝对禁止读父目录 manifest（那是应用中心总清单，版本永远落后）。"""
    here = os.path.dirname(os.path.abspath(__file__))
    app_name = os.environ.get("TRIM_APPNAME", "") or "fnmonitor.appstore"

    def _ver_of(base):
        try:
            with open(os.path.join(base, "manifest"), "r", encoding="utf-8",
                      errors="ignore") as f:
                for line in f:
                    m = re.match(r'\s*version\s*=\s*"?([^"\r\n]+?)"?\s*$', line)
                    if m and re.match(r'^\d+\.\d+\.\d+$', m.group(1)):
                        return m.group(1)
        except Exception:
            pass
        return ""

    def _ver_key(v):
        return tuple(int(x) for x in v.split("."))

    # 1. TRIM_APPDEST（fnOS 打包安装时设置的环境变量，最权威，与运行中的应用一致）
    trim_appdest = os.environ.get("TRIM_APPDEST", "")
    if trim_appdest:
        v = _ver_of(trim_appdest)
        if v:
            return v
    # 2. fnOS 应用注册目录：应用可能装在任意存储池的 @appcenter 下，取版本最高的一份
    candidates = ["/var/apps", "/usr/local/apps/@appcenter",
                  "/usr/trim/apps", "/var/lib/fnos/apps"]
    try:
        for name in os.listdir("/"):
            if re.match(r"^vol\d+$", name):
                candidates.append("/" + name + "/@appcenter")
    except OSError:
        pass
    best = ""
    for root in candidates:
        v = _ver_of(os.path.join(root, app_name))
        if v and (not best or _ver_key(v) > _ver_key(best)):
            best = v
    if best:
        return best
    # 3. 开发环境：server.py 位于 app/ 目录，上一级就是 repo root
    return _ver_of(os.path.dirname(here))

VERSION = _read_manifest_version() or "0.0.0"   # 唯一数据源是 manifest；读不到时用哨兵值，更新检查按「版本未知」处理，避免旧版本号误报更新
UPDATE_REPO = "MisiteQ/fnmonitor"          # GitHub 仓库：在线检查更新 / 下载安装包
UPDATE_CHECK_INTERVAL = 6 * 3600           # 自动更新检查周期（6 小时）
# 应用中心审核要求：商店版禁用内置在线更新（避免绕过商店升级通道）。
# 设为 True 后所有 /api/update/* 端点直接返回 disabled，后台自动检查线程停跑。
# 非商店版（GitHub Releases 自分发）打包时改回 False 即可恢复。
UPDATE_DISABLED = True
# 应用中心版（fnmonitor.appstore）开关：True = 只走 unix socket 网关，不监听 TCP。
# fnOS 会探测应用是否监听 TCP 端口来判定"独立端口模式"——一旦监听了 TCP 8777，
# fnOS 物化 ui/config 时强制 type=url + port=8777，不写 gateway_socket/prefix
# 到 trim_sac.entry 表，导致 trim_http_cgi 不注册 /app/fnmonitor 反代 → 桌面 404。
#
# 商店 / 自分发切换：飞牛系统签名校验限制下所有包行为统一，硬编码 True。
# 不再读取 FNMON_APPSTORE 环境变量，打包脚本也不再注入。
APPSTORE_MODE = True
# 下载加速：直连 GitHub 下载域在国内常不可达，失败后自动依次尝试公共加速镜像
GH_MIRRORS = ["", "https://gh-proxy.com/", "https://ghfast.top/", "https://ghproxy.net/", "https://gh.llkk.cc/"]
DEFAULT_CONFIG = {"interval": 10, "retention_days": 7, "port": 0, "history_interval": 60, "weather_city": "", "data_dir": "", "update_download_dir": "", "update_autocheck": 1, "update_autodownload": 0, "update_autoupdate": 0, "update_autoclean": 1, "traffic_exclude_bridge": 0, "traffic_exclude_lan": 0, "power_tdp_w": 65, "power_rate_yuan": 0.6, "power_price_periods": [], "power_disk_typical_w": 8, "power_disks": [], "power_nic_fixed_w": 5, "power_base_w": 8, "power_gpus": [], "power_extra_w": 0, "power_extras": [], "disk_standby_protect": 1, "disk_scan_enabled": 1, "disk_scan_interval_h": 6, "disk_scan_notify": 0, "threshold_notify": 0, "open_mode": "iframe", "monthly_summary_enabled": 0, "auth_enabled": 0, "auth_password_hash": "", "auth_session_days": 7, "ec_fan_probe": 0, "fan_driver_probe": 1, "ipv6_listen": 0, "lan_tcp_listen": 0}
# 提醒阈值（v2.18.0 新增）：前端「设置 → 提醒阈值」写入 ui.json 的 thresholds 字段，
# 界面着色 / 趋势阈值线 / 首页结论与健康报告共用同一口径。键 → (默认值, 最小, 最大)
THRESHOLD_SPEC = {
    "cpuWarn": (85, 30, 100), "cpuCrit": (95, 30, 100),
    "memWarn": (85, 30, 100), "memCrit": (95, 30, 100),
    "capWarn": (85, 30, 100), "capCrit": (95, 30, 100),
    "tempWarn": (80, 40, 110), "tempCrit": (90, 40, 115),
    "diskTempWarn": (50, 30, 80), "diskTempCrit": (58, 30, 85),
}


def sanitize_thresholds(raw):
    """校验并补全阈值：非数字或越界的项回落默认值，并保证 严重 ≥ 警告。"""
    out = {}
    raw = raw if isinstance(raw, dict) else {}
    for k, (dv, lo, hi) in THRESHOLD_SPEC.items():
        try:
            v = float(raw.get(k, dv))
            if not math.isfinite(v):
                raise ValueError
            v = max(lo, min(hi, v))
        except Exception:
            v = float(dv)
        out[k] = int(v) if float(v).is_integer() else round(v, 1)
    for w, c in (("cpuWarn", "cpuCrit"), ("memWarn", "memCrit"), ("capWarn", "capCrit"),
                 ("tempWarn", "tempCrit"), ("diskTempWarn", "diskTempCrit")):
        if out[c] < out[w]:
            out[c] = out[w]
    return out


# ---------------------------------------------------------------------------
# 分时电价（峰谷）
# ---------------------------------------------------------------------------
# config.power_price_periods = [{"start": "08:00", "end": "11:00", "rate": 1.05}, ...]
# 未覆盖的时段按 power_rate_yuan（基础电价）计费；start > end 表示跨零点。
def _hhmm_minutes(v):
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(v or ""))
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 24 or mi > 59 or (h == 24 and mi):
        return None
    return h * 60 + mi


def sanitize_price_periods(raw):
    """校验/清洗分时电价时段：非法项直接丢弃，最多保留 12 段。"""
    out = []
    for it in (raw if isinstance(raw, list) else []):
        if not isinstance(it, dict):
            continue
        s, e = _hhmm_minutes(it.get("start")), _hhmm_minutes(it.get("end"))
        try:
            rate = float(it.get("rate"))
        except Exception:
            continue
        if s is None or e is None or not math.isfinite(rate) or s == e:
            continue
        out.append({"start": "%02d:%02d" % (s // 60, s % 60),
                    "end": "%02d:%02d" % (e // 60, e % 60),
                    "rate": round(max(0.0, min(100.0, rate)), 4)})
        if len(out) >= 12:
            break
    return out


# ---------------------------------------------------------------------------
# 硬盘功耗细分（issue #36）
# ---------------------------------------------------------------------------
# config.power_disks = [{"type": "hdd35", "count": 2, "watt": 8}, ...]
# 用户自己声明硬盘清单，能区分 3.5 寸机械 / 2.5 寸机械 / 固态（自动识别只能分出
# 旋转与固态）。清单非空时硬盘功耗直接按 count*watt 合计；为空则沿用自动识别。
POWER_DISK_TYPES = ("hdd35", "hdd25", "ssd")
POWER_DISK_LABELS = {"hdd35": "3.5 寸机械硬盘", "hdd25": "2.5 寸机械硬盘", "ssd": "固态硬盘"}


def sanitize_power_disks(raw):
    """校验 / 清洗硬盘功耗清单：类型有效，数量 / 瓦数可部分未填（占位），最多保留 8 行。"""
    out = []
    for it in (raw if isinstance(raw, list) else []):
        if not isinstance(it, dict):
            continue
        t = str(it.get("type") or "").strip().lower()
        if t not in POWER_DISK_TYPES:
            continue
        try:
            cnt_raw = it.get("count")
            cnt = int(float(cnt_raw)) if cnt_raw not in (None, "") else 1
        except Exception:
            cnt = 1
        try:
            watt_raw = it.get("watt")
            watt = float(watt_raw) if watt_raw not in (None, "") else 0.0
        except Exception:
            watt = 0.0
        cnt = max(1, min(cnt, 64))
        watt = round(max(0.0, min(50.0, watt)), 2) if math.isfinite(watt) else 0.0
        out.append({"type": t, "count": cnt, "watt": watt})
        if len(out) >= 8:
            break
    return out


def power_disks_total(config):
    """配置了硬盘清单时返回 (合计瓦数, 单盘均值)，未配置返回 (None, None)。"""
    rows = sanitize_power_disks((config or {}).get("power_disks"))
    if not rows:
        return None, None
    total = sum(r["count"] * r["watt"] for r in rows)
    cnt = sum(r["count"] for r in rows)
    return round(total, 2), (round(total / cnt, 2) if cnt else None)


# ---------------------------------------------------------------------------
# 独立显卡功耗（issue #36）：用户声明显卡型号 × 数量 × TDP 瓦数，叠加到整机功耗
# ---------------------------------------------------------------------------
def sanitize_power_gpus(raw):
    """校验 / 清洗独立显卡功耗清单：型号 / 数量 / 瓦数可部分未填（占位），最多保留 8 条。
    空 watt 按 0 计，空 name 允许保留占位。保存时按 name 二次去重（issue #36：
    「自动检测填充」重复添加问题复现，根因是填充前已存在同名条目）：同名条目保留
    第一条 watt > 0 的（用户手动配置），后续合并数量。"""
    out = []
    seen = {}  # name -> out 索引
    for it in (raw if isinstance(raw, list) else []):
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "").strip()[:64]
        try:
            cnt_raw = it.get("count")
            cnt = int(float(cnt_raw)) if cnt_raw not in (None, "") else 1
        except Exception:
            cnt = 1
        try:
            watt_raw = it.get("watt")
            watt = float(watt_raw) if watt_raw not in (None, "") else 0.0
        except Exception:
            watt = 0.0
        cnt = max(1, min(cnt, 64))
        watt = round(max(0.0, min(1000.0, watt)), 1) if math.isfinite(watt) else 0.0
        # 同名合并：保留 watt 更大的那条，数量累加
        if name and name in seen:
            idx = seen[name]
            existing = out[idx]
            # 优先保留有 TDP 的条目；另一条的数量并入
            if existing["watt"] <= 0 and watt > 0:
                cnt += existing["count"]
                out[idx] = {"name": name, "count": cnt, "watt": watt}
            else:
                existing["count"] += cnt
            continue
        if name:
            seen[name] = len(out)
        out.append({"name": name, "count": cnt, "watt": watt})
        if len(out) >= 8:
            break
    return out


def power_gpus_total(config):
    """独立显卡功耗合计瓦数；未配置返回 0。"""
    rows = sanitize_power_gpus((config or {}).get("power_gpus"))
    if not rows:
        return 0
    return round(sum(r["count"] * r["watt"] for r in rows), 2)


def _match_gpu_tdp(gpu_name, cfg_rows):
    """按名称模糊匹配用户配置的显卡，返回该卡单卡 TDP 瓦数；匹配不到或 watt<=0 返回 None。

    双向包含：用户写 "RTX 4090" 能匹配到 collect_gpu() 返回的 "NVIDIA GeForce RTX 4090"，
    反之亦然。
    """
    if not gpu_name or not cfg_rows:
        return None
    low = gpu_name.lower()
    for row in cfg_rows:
        watt = float(row.get("watt") or 0)
        if watt <= 0:
            continue
        cfg_name = (row.get("name") or "").strip().lower()
        if not cfg_name or cfg_name in low or low in cfg_name:
            return watt
    return None


def power_gpus_total_dynamic(config, gpus=None):
    """独显功耗：实测功耗 → util×TDP 估算 → 用户配置 TDP 兜底，三级回退。

    优先级：
    1. NVIDIA power.draw / AMD hwmon power*_input → 直接用实际值
    2. 读到了 GPU util 但没有 power_w → 按 util 比例估算：TDP × (util% × 0.7 + 0.1)
       （0.7 活跃系数 + 0.1 空闲底座；GPU 空闲功耗占 TDP 比例比 CPU 小得多）
    3. 什么都没读到 → 纯用户配置 TDP 累加

    核显（igpu）与 CPU 共用 RAPL package 域，两条路径都一致排除。
    可选参数 gpus 允许外部传入已采集的显卡列表，避免重复调用 collect_gpu()。
    """
    try:
        if gpus is None:
            gpus = collect_gpu()
        rows = sanitize_power_gpus((config or {}).get("power_gpus"))
        cfg_tdp = sum(r["count"] * r["watt"] for r in rows)

        dyn_sum = 0.0   # 实际读到的功耗
        est_sum = 0.0   # util × TDP 估算的功耗
        discrete_count = 0  # collect_gpu 返回的独显数

        for g in gpus:
            if g.get("type") == "igpu":
                continue
            discrete_count += 1

            # 路径 1：实测功耗
            pw = g.get("power_w")
            if pw is not None:
                try:
                    v = float(pw)
                    if math.isfinite(v) and v >= 0:
                        dyn_sum += v
                        continue
                except Exception:
                    pass

            # 路径 2：util × TDP 估算（util 可读时）
            util = g.get("util")
            tdp = _match_gpu_tdp(g.get("name", ""), rows)
            if util is not None and tdp is not None:
                try:
                    uv = float(util)
                    if math.isfinite(uv) and uv >= 0:
                        # util 越高越接近 TDP；0% 时也有 0.1 × TDP 的空闲底座
                        est_sum += tdp * (uv / 100.0 * 0.7 + 0.1)
                        continue
                except Exception:
                    pass

            # 路径 3：util/power_w 暂时读不到（老卡 amdgpu 不完善时节点会消失），
            # 但已确认独显存在 → 按 0.1×TDP 空闲底座兜底，不再整体回退满 TDP。
            # 旧逻辑是走到这里直接丢弃，最后 result==0 → 兜底 cfg_tdp，导致用户看到
            # 显卡功耗一会儿 4W（0.1×TDP）一会儿 40W（满 TDP）来回跳（issue #36）。
            if tdp is not None and tdp > 0:
                est_sum += tdp * 0.1

        result = dyn_sum + est_sum
        if discrete_count == 0:
            # collect_gpu 完全没返回独显 → 纯配置 TDP
            return round(cfg_tdp, 2) if cfg_tdp > 0 else 0.0
        # 有独显时相信 dyn+est，不再 max(cfg_tdp) — 避免退回到满 TDP（issue #36）
        return round(result, 2)
    except Exception:
        pass
    # 回退：用户配置 TDP 累加
    return power_gpus_total(config)


# ---------------------------------------------------------------------------
# 分项额外板卡功耗（issue #36）：独立网卡 / 声卡 / HBA / PCIe 扩展卡等
# 一个清单 [{name, watt}, ...]，用户自己填型号名字 + 固定功耗
# ---------------------------------------------------------------------------
def sanitize_power_extras(raw):
    """校验 / 清洗分项额外板卡功耗清单：名称 / 瓦数可部分未填（占位），最多保留 8 条。
    空 watt 按 0 计，空 name 允许保留占位。"""
    out = []
    for it in (raw if isinstance(raw, list) else []):
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "").strip()[:64]
        try:
            watt_raw = it.get("watt")
            watt = float(watt_raw) if watt_raw not in (None, "") else 0.0
        except Exception:
            watt = 0.0
        watt = round(max(0.0, min(100.0, watt)), 2) if math.isfinite(watt) else 0.0
        out.append({"name": name, "watt": watt})
        if len(out) >= 8:
            break
    return out


def power_extras_total(config):
    """分项额外板卡功耗合计瓦数；未配置返回 0。"""
    rows = sanitize_power_extras((config or {}).get("power_extras"))
    if not rows:
        return 0
    return round(sum(r["watt"] for r in rows), 2)


def period_rate(minute, periods, base_rate):
    """按一天内的分钟数（0–1439）匹配分时电价，未命中返回基础电价。"""
    for p in periods or []:
        s, e = _hhmm_minutes(p.get("start")), _hhmm_minutes(p.get("end"))
        if s is None or e is None or s == e:
            continue
        inside = (s <= minute < e) if s < e else (minute >= s or minute < e)
        if inside:
            try:
                return float(p.get("rate") or 0.0)
            except Exception:
                return base_rate
    return base_rate


def price_rate_at(ts, periods, base_rate):
    """某一时刻适用的电价（按本地时区匹配时段）。"""
    lt = time.localtime(ts)
    return period_rate(lt.tm_hour * 60 + lt.tm_min, periods, base_rate)


def day_cost(day_kwh, hourly, periods, base_rate):
    """一天的电费：24 个小时电量桶各按对应时段电价计费；桶外电量（升级前的历史）
    按基础电价补齐，保证历史数据仍能算出电费。"""
    if day_kwh is None:
        return None
    cost, covered = 0.0, 0.0
    for h in range(24):
        v = hourly.get(h)
        if v is None:
            continue
        covered += v
        cost += v * period_rate(h * 60, periods, base_rate)
    rest = (day_kwh or 0.0) - covered
    if rest > 1e-9:
        cost += rest * base_rate
    return round(cost, 4)


# ---------------------------------------------------------------------------
# 安全基础设施（v2.18.0 加固）
# ---------------------------------------------------------------------------
# 登录口令：config.json 只保存 PBKDF2-HMAC-SHA256 哈希（auth_password_hash，格式
#   pbkdf2_sha256$<迭代次数>$<salt_b64>$<hash_b64>），绝不保存 / 回传明文。旧版明文
#   auth_password 在 load_config 时自动迁移为哈希并从文件中删除。
# 忘记口令的恢复方法（README 用）：SSH 登录 NAS，编辑
#   /var/apps/fnmonitor.appstore/var/config.json（即 TRIM_PKGVAR/config.json），删除
#   "auth_password_hash" 一行（或把 "auth_enabled" 改为 0），然后在应用中心重启
#   「fnMonitor」。之后在局域网内用 IP 地址打开面板即可重新设置口令。
SECRET_CONFIG_KEYS = ("auth_password", "auth_password_hash")
PBKDF2_ITERATIONS = 240000
PASSWORD_MIN_LEN = 6
MAX_BODY_BYTES = 1024 * 1024          # POST 请求体上限（ui.json 正常只有几 KB）
_CFG_WRITE_LOCK = threading.RLock()   # config.json 读改写串行化


def public_config(cfg):
    """去掉口令哈希等敏感字段后的配置副本（所有对外接口 / 导出统一使用）。"""
    out = {k: v for k, v in (cfg or {}).items() if k not in SECRET_CONFIG_KEYS}
    out["auth_password_set"] = bool(str((cfg or {}).get("auth_password_hash") or "").strip())
    return out


def hash_password(pw, iterations=PBKDF2_ITERATIONS, salt=None):
    salt = salt or os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", str(pw).encode("utf-8"), salt, int(iterations))
    return "pbkdf2_sha256$%d$%s$%s" % (int(iterations), base64.b64encode(salt).decode("ascii"),
                                       base64.b64encode(dk).decode("ascii"))


def verify_password(pw, stored):
    """恒定时间比较口令与已存哈希；格式异常一律返回 False。"""
    try:
        algo, iters, salt_b64, hash_b64 = str(stored or "").split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iters = int(iters)
        if iters < 1000 or iters > 10000000:
            return False
        salt = base64.b64decode(salt_b64)
        expect = base64.b64decode(hash_b64)
        dk = hashlib.pbkdf2_hmac("sha256", str(pw).encode("utf-8"), salt, iters)
        return hmac.compare_digest(dk, expect)
    except Exception:
        return False


def write_json_secure(path, obj):
    """原子写 JSON 文件且权限 0600：临时文件（O_CREAT 0600）→ fsync → chmod → os.replace。"""
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    tmp = "%s.tmp.%d.%d" % (path, os.getpid(), threading.get_ident())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
            f.flush()
            try:
                os.fsync(f.fileno())
            except Exception:
                pass
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except Exception:
            pass
        raise


_CITY_BAD_CHARS_RE = re.compile(r"[\x00-\x1f\x7f<>\"'&`\\]")


def clean_text(s, max_len=64):
    """外部 / 用户字符串净化：去控制字符与 HTML 敏感字符，压缩空白，截断长度。"""
    s = _CITY_BAD_CHARS_RE.sub("", str(s or ""))
    s = re.sub(r"\s+", " ", s).strip()
    return s[:max_len]


def parse_coords(s):
    """'lat,lon' → (lat, lon)；格式或范围不合法返回 None。"""
    parts = [p.strip() for p in str(s or "").split(",")]
    if len(parts) != 2:
        return None
    try:
        lat, lon = float(parts[0]), float(parts[1])
    except Exception:
        return None
    if not (math.isfinite(lat) and math.isfinite(lon)) or not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
        return None
    return lat, lon


def norm_ip(ip):
    """'::ffff:1.2.3.4' → '1.2.3.4'；去掉 IPv6 zone。"""
    ip = str(ip or "").split("%", 1)[0]
    try:
        a = ipaddress.ip_address(ip)
        if a.version == 6 and a.ipv4_mapped:
            return str(a.ipv4_mapped)
        return str(a)
    except Exception:
        return ip


def split_host_port(host):
    """解析 Host 头 → (hostname 小写, port 或 None)。兼容 [v6]:port / 裸 v6。"""
    h = str(host or "").strip().lower()
    if not h:
        return "", None
    if h.startswith("["):
        end = h.find("]")
        if end < 0:
            return h, None
        name, rest = h[1:end], h[end + 1:]
        port = rest[1:] if rest.startswith(":") else ""
    elif h.count(":") == 1:
        name, port = h.split(":", 1)
    else:
        name, port = h, ""          # 主机名或未加括号的 IPv6
    try:
        port = int(port) if port else None
    except Exception:
        port = -1
    return name.rstrip("."), port


# 鉴权关闭时允许的 Host（防 DNS rebinding）：IP 字面量、localhost、单标签主机名、
# 常见局域网后缀。通过公网 / 自有域名访问前须先开启登录口令（cookie 保护后任意 Host 均可）。
LAN_HOST_SUFFIXES = (".local", ".lan", ".home", ".internal", ".localdomain", ".home.arpa", ".localhost")


def host_is_lan(host):
    name, port = split_host_port(host)
    if not name:
        return True                 # HTTP/1.0 无 Host：非浏览器客户端，不存在 rebinding
    if port == -1:
        return False
    try:
        ipaddress.ip_address(name.split("%", 1)[0])
        return True
    except Exception:
        pass
    if name == "localhost" or "." not in name:
        return True
    return name.endswith(LAN_HOST_SUFFIXES)


HOST_BLOCKED_HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>fnMonitor · 访问受限</title>
<style>body{font-family:system-ui,'PingFang SC','Microsoft YaHei',sans-serif;background:#f1f5f9;color:#0f172a;
margin:0;display:flex;min-height:100vh;align-items:center;justify-content:center}
.c{background:#fff;border-radius:16px;padding:32px 36px;max-width:520px;box-shadow:0 2px 12px rgba(0,0,0,.08)}
h1{font-size:20px;margin:0 0 12px}p{line-height:1.7;color:#334155;margin:8px 0}code{background:#f1f5f9;padding:1px 6px;border-radius:6px}</style>
</head><body><div class="c"><h1>通过域名访问前请先开启登录口令</h1>
<p>为防止 DNS 重绑定等攻击，未开启登录口令时，fnMonitor只允许通过局域网 IP 地址（如 <code>http://192.168.1.10:8777</code>）、
<code>localhost</code> 或局域网主机名访问。</p>
<p>请先在局域网内用 IP 地址打开fnMonitor，进入「设置 → 登录口令」设置口令并开启登录保护，之后即可通过域名访问。</p>
</div></body></html>""".encode("utf-8")


class LoginLimiter:
    """登录失败限速：按来源 IP 计数，10 分钟内失败 5 次锁定 60 秒，再次触发翻倍，
    最长 15 分钟；另设全局上限（60 秒内全部来源失败 30 次 → 全局锁 30 秒），
    防止分布式 / 多地址爆破。所有口令校验（登录、修改口令的旧口令）共用。"""
    WINDOW = 600
    MAX_FAILS = 5
    BASE_LOCK = 60
    MAX_LOCK = 900
    GLOBAL_WINDOW = 60
    GLOBAL_MAX = 30
    GLOBAL_LOCK = 30

    def __init__(self):
        self._lock = threading.Lock()
        self._ips = {}
        self._global = []
        self._global_until = 0.0
        # PBKDF2 很耗 CPU：限制同时进行的校验数，避免并发请求把赛扬 CPU 打满
        self.verify_sem = threading.BoundedSemaphore(2)

    def retry_after(self, ip):
        now = time.time()
        with self._lock:
            wait = 0.0
            if self._global_until > now:
                wait = self._global_until - now
            st = self._ips.get(ip)
            if st and st.get("until", 0) > now:
                wait = max(wait, st["until"] - now)
        return int(math.ceil(wait)) if wait > 0 else 0

    def fail(self, ip):
        now = time.time()
        with self._lock:
            self._global = [t for t in self._global if now - t < self.GLOBAL_WINDOW]
            self._global.append(now)
            if len(self._global) >= self.GLOBAL_MAX:
                self._global_until = now + self.GLOBAL_LOCK
                self._global = []
            st = self._ips.setdefault(ip, {"fails": [], "until": 0.0, "level": 0, "last": now})
            if now - st.get("last", now) > 3600:
                st["level"] = 0        # 1 小时无失败后锁定等级复位
            st["last"] = now
            st["fails"] = [t for t in st["fails"] if now - t < self.WINDOW] + [now]
            if len(st["fails"]) >= self.MAX_FAILS:
                st["level"] += 1
                st["until"] = now + min(self.MAX_LOCK, self.BASE_LOCK * (2 ** (st["level"] - 1)))
                st["fails"] = []
            if len(self._ips) > 4096:      # 内存上界：丢弃最久未活动的一半
                for k in sorted(self._ips, key=lambda k: self._ips[k].get("last", 0))[:2048]:
                    self._ips.pop(k, None)

    def success(self, ip):
        with self._lock:
            self._ips.pop(ip, None)


def sanitize_ignored(raw):
    """校验「已忽略的健康提醒」（v2.18.3）：[{key, fp, label, level, at}]，最多 100 条。
    key 标识问题、fp 为忽略时的状态指纹（前端比较指纹变化即重新提醒）；只保留字符串 / 数字，限制长度。"""
    out, seen = [], set()
    if not isinstance(raw, list):
        return out
    for x in raw[-100:]:
        if not isinstance(x, dict):
            continue
        key, fp = x.get("key"), x.get("fp")
        if not isinstance(key, str) or not isinstance(fp, str) or not key or len(key) > 120 or len(fp) > 400 or key in seen:
            continue
        seen.add(key)
        level = x.get("level") if x.get("level") in ("warn", "crit", "info") else "warn"
        try:
            at = int(float(x.get("at") or 0))
        except Exception:
            at = 0
        label = "".join(ch for ch in str(x.get("label") or key) if ch >= " ")[:160]
        out.append({"key": key, "fp": fp, "label": label, "level": level, "at": max(0, at)})
    return out


# 虚拟网卡前缀（Docker 网桥 / 容器 / VPN 等）：流量与功耗估算统一口径
VIRT_IFACE_PREFIXES = ("docker", "veth", "br-", "virbr", "tun", "tap", "vnet", "lxc", "kube", "wg")

# 运行期开关（采集线程按 config 刷新）：standby_protect=休眠硬盘保护，
# 开启后容量 statvfs / SMART / 温度 / 历史库写入 / 应用目录扫描等磁盘访问
# 对已 STANDBY 的硬盘一律跳过或走缓存，避免周期性轮询把机械硬盘唤醒
RUNTIME = {"standby_protect": True, "ec_fan_probe": False, "fan_driver_probe": True,
           "interval": 10, "collect_procs": True}
# 巡检结果的内存副本：dev → 与 smart_detail 同形状的 dict。
# 60 秒采集循环与详情面板都从这里取，避免反复跑 smartctl（真正的读盘只发生在后台巡检线程）。
_DISK_HEALTH_MEM = {}

# ---------------------------------------------------------------------------
# 版块隐藏 → 停采
# ---------------------------------------------------------------------------
# 前端「设置 → 版块显示」把隐藏项写进 ui.json 的 hidden（{页面: [版块 id]}）。
# 下面这张表决定某项采集能不能省：只有「会用到它的版块」全部被隐藏，才停。
# 顶部「一句话结论 / 健康分」始终显示，它依赖 CPU、内存、容量、CPU 温度、阵列
# 与容器列表，这些项因此不进表——怎么隐藏都照常采，否则结论会失真。
BLOCK_DEPS = {
    "procs":   ("procs",),               # 全量 /proc 扫描，纯 CPU 开销，最值得停
    "sensors": ("thermal",),             # 温度分类 / 风扇 / 电压
    "fans":    ("thermal",),             # 风扇通道枚举
    "diskio":  ("storage",),             # 磁盘吞吐
    "net":     ("network", "metrics"),   # 网卡速率（核心指标卡也显示网络）
    "power":   ("energy", "metrics"),    # 功耗（核心指标卡也显示功耗）
    "apps":    ("apps",),                # 内置应用统计（目录遍历 + 数据库 COUNT）
    "ports":   ("ports", "apps"),        # 端口占用（ss + docker）
}
_UI_HIDDEN_LOCK = threading.Lock()
_UI_HIDDEN = {"mtime": None, "ids": frozenset()}


def ui_hidden_blocks(data_dir):
    """ui.json 里被隐藏的版块 id 集合。按 mtime 缓存，采集线程每轮调用不产生 IO 压力。"""
    path = os.path.join(data_dir or "", "ui.json")
    try:
        mt = os.path.getmtime(path)
    except Exception:
        with _UI_HIDDEN_LOCK:
            _UI_HIDDEN["mtime"] = None
            _UI_HIDDEN["ids"] = frozenset()
        return frozenset()
    with _UI_HIDDEN_LOCK:
        if _UI_HIDDEN["mtime"] == mt:
            return _UI_HIDDEN["ids"]
    ids = set()
    try:
        with open(path, "r", errors="ignore") as f:
            hid = (json.load(f) or {}).get("hidden") or {}
        if isinstance(hid, dict):
            for v in hid.values():
                for i in (v or []):
                    if isinstance(i, str):
                        ids.add(i)
    except Exception:
        pass
    fs = frozenset(ids)
    with _UI_HIDDEN_LOCK:
        _UI_HIDDEN["mtime"] = mt
        _UI_HIDDEN["ids"] = fs
    return fs


def can_skip_collect(hidden, key):
    """该项采集是否可以停：表里列出的版块必须全部被隐藏。"""
    deps = BLOCK_DEPS.get(key)
    return bool(deps) and bool(hidden) and all(d in hidden for d in deps)

# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def read_text(path):
    try:
        with open(path, "r", errors="ignore") as f:
            return f.read()
    except Exception:
        return ""


def read_int_file(path):
    t = read_text(path).strip()
    try:
        return int(float(t))
    except Exception:
        return 0


def run_cmd(cmd, timeout=10):
    """执行外部命令，返回 (stdout, returncode)。"""
    try:
        r = subprocess.run(cmd, shell=False, capture_output=True, text=True, timeout=timeout)
        return r.stdout, r.returncode
    except Exception:
        return "", -1


def is_linux():
    return sys.platform.startswith("linux")


def fmt_bytes(n):
    """字节数转可读字符串。"""
    try:
        n = float(n)
    except Exception:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024.0:
            return "%.1f %s" % (n, unit)
        n /= 1024.0
    return "%.1f PB" % n


def fmt_rate(n):
    """速率转可读字符串。"""
    return fmt_bytes(n) + "/s"


# ---------------------------------------------------------------------------
# 系统资源采集（Linux /proc /sys）
# ---------------------------------------------------------------------------
def read_cpu_times():
    """读取 /proc/stat 的 CPU 时间。返回 (总时间列表, 每核时间列表)。

    取前 8 个字段：user/nice/system/idle/iowait/irq/softirq/steal。
    steal（虚拟机被宿主机占用的时间）计入总量，虚拟机内使用率才准确；
    guest/guest_nice 已包含在 user 中，不再重复计入。
    cpuN 严格按数字后缀匹配，避免误收其他以 cpu 开头的行。"""
    total = None
    cores = []
    for line in read_text("/proc/stat").splitlines():
        parts = line.split()
        if not parts:
            continue
        if parts[0] == "cpu":
            total = [int(x) for x in parts[1:9]]
        elif re.match(r"^cpu\d+$", parts[0]):
            try:
                cores.append([int(x) for x in parts[1:9]])
            except Exception:
                pass
    return total, cores


def calc_cpu_percent(prev, curr):
    """根据两次采样计算 CPU 使用率（%）和空闲率。"""
    if prev is None or curr is None:
        return 0.0
    if len(prev) < 4 or len(curr) < 4:
        return 0.0
    prev_idle = prev[3] + (prev[4] if len(prev) > 4 else 0)
    curr_idle = curr[3] + (curr[4] if len(curr) > 4 else 0)
    prev_total = sum(prev)
    curr_total = sum(curr)
    total_delta = curr_total - prev_total
    idle_delta = curr_idle - prev_idle
    if total_delta <= 0:
        return 0.0
    return round(max(0.0, 100.0 * (1.0 - idle_delta / total_delta)), 1)


def read_meminfo():
    """读取 /proc/meminfo，返回内存与 Swap 信息（字节）。"""
    data = {}
    for line in read_text("/proc/meminfo").splitlines():
        if ":" not in line:
            continue
        key, _, rest = line.partition(":")
        parts = rest.strip().split()
        try:
            data[key.strip()] = int(parts[0]) * 1024  # kB -> B
        except Exception:
            pass
    total = data.get("MemTotal", 0)
    available = data.get("MemAvailable", data.get("MemFree", 0))
    used = total - available
    if total <= 0:
        percent = 0.0
    else:
        percent = round(used / total * 100, 1)
    swap_total = data.get("SwapTotal", 0)
    swap_free = data.get("SwapFree", 0)
    swap_used = swap_total - swap_free
    swap_percent = round(swap_used / swap_total * 100, 1) if swap_total else 0.0
    return {
        "total": total, "used": used, "free": data.get("MemFree", 0),
        "available": available, "percent": percent,
        "cached": data.get("Cached", 0), "buffers": data.get("Buffers", 0),
        "swap_total": swap_total, "swap_used": swap_used, "swap_free": swap_free,
        "swap_percent": swap_percent,
    }


def read_loadavg():
    t = read_text("/proc/loadavg").split()
    try:
        return [float(t[0]), float(t[1]), float(t[2])]
    except Exception:
        return [0.0, 0.0, 0.0]


def read_uptime():
    t = read_text("/proc/uptime").split()
    try:
        return float(t[0])
    except Exception:
        return 0.0


def read_cpu_model():
    for line in read_text("/proc/cpuinfo").splitlines():
        if line.startswith("model name"):
            return line.split(":", 1)[1].strip()
    return ""


def read_cpu_topology():
    """读取 CPU 拓扑，返回 (物理核心数, 逻辑线程数, 插槽数)。

    优先 lscpu（x86/ARM 通用、字段稳定）：物理核 = Socket(s) × Core(s) per socket，
    逻辑线程 = CPU(s)；缺失时回退 /proc/cpuinfo：processor 条目数 = 逻辑线程数，
    物理核按 (physical id, core id) 去重，或累加各插槽的 "cpu cores" 字段。

    注意：/proc/cpuinfo 的 processor 条目数是逻辑线程数（超线程下 ≠ 物理核数），
    siblings 是「单插槽逻辑线程数」而非整机线程数，旧代码把这两项误当物理核/总线程，
    导致超线程 CPU 显示 8核/8线程、多路 CPU 数值完全错误。"""
    cores = threads = sockets = 0

    def _first_int(s):
        m = re.search(r"\d+", s or "")
        return int(m.group(0)) if m else None

    out, rc = run_cmd(["lscpu"], timeout=10)
    if rc == 0 and out:
        kv = {}
        for line in out.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                kv[k.strip()] = v.strip()
        cpus = _first_int(kv.get("CPU(s)"))
        tpc = _first_int(kv.get("Thread(s) per core"))
        cps = _first_int(kv.get("Core(s) per socket"))
        skt = _first_int(kv.get("Socket(s)"))
        if cpus:
            threads = cpus
        if skt:
            sockets = skt
        if cps and skt:
            cores = cps * skt
        elif cpus and tpc:
            cores = cpus // tpc

    if not threads or not cores:
        proc_threads = 0
        core_pairs = set()       # (physical id, core id) 去重 = 物理核数
        socket_cores = set()     # (physical id, cpu cores) 各插槽物理核数
        for block in re.split(r"\n\s*\n", read_text("/proc/cpuinfo")):
            rec = {}
            for line in block.splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    rec[k.strip()] = v.strip()
            if "processor" not in rec:
                continue
            proc_threads += 1
            pid = rec.get("physical id")
            cid = rec.get("core id")
            if pid is not None and cid is not None:
                core_pairs.add((pid, cid))
            cc = rec.get("cpu cores")
            if pid is not None and cc is not None:
                try:
                    socket_cores.add((pid, int(cc)))
                except Exception:
                    pass
        if not threads:
            threads = proc_threads
        if not cores:
            if core_pairs:
                cores = len(core_pairs)
            elif socket_cores:
                cores = sum(c for _, c in socket_cores)
            else:
                cores = proc_threads  # ARM / 无拓扑字段：每线程即一核
    if not sockets:
        sockets = 1 if cores else 0
    return cores, threads, sockets


def _unescape_mount_path(s):
    """还原 /proc/mounts 挂载点里的八进制转义（如 \\040 -> 空格），中文等多字节字符不受影响。"""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)


def read_mounts():
    """解析 /proc/mounts，返回挂载点原始列表（含文件系统类型与挂载选项）。"""
    mounts = []
    for line in read_text("/proc/mounts").splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        device, mountpoint, fstype, opts = parts[0], parts[1], parts[2], parts[3]
        mounts.append({
            "device": device,
            "mount": _unescape_mount_path(mountpoint),
            "fs": fstype,
            "opts": opts.split(","),
        })
    return mounts


def disk_usage(mountpoint):
    try:
        st = os.statvfs(mountpoint)
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        used = (st.f_blocks - st.f_bfree) * st.f_frsize
        percent = round(used / total * 100, 1) if total else 0.0
        return {
            "total": total, "used": used, "free": free, "percent": percent,
            # 文件系统 ID：同一文件系统的所有挂载点（子卷/绑定/设备别名）fsid 相同，用于精确去重
            "fsid": getattr(st, "f_fsid", 0) or 0,
        }
    except Exception:
        return {"total": 0, "used": 0, "free": 0, "percent": 0.0, "fsid": 0}


def _is_ancestor(parent, child):
    """parent 是否为 child 的上级挂载路径（严格包含，不含自身）。"""
    if not parent or not child or parent == child:
        return False
    return child.startswith(parent.rstrip("/") + "/")


def _same_fs_entry(a, b):
    """判断两个挂载条目的统计值是否指向同一个文件系统。

    fsid 缺失（部分 ZFS dataset / 子卷挂载不提供 f_fsid）时，同一文件系统
    在 /vol1、/vol1/1000 等多个路径会算出不同的去重 key，导致整池容量被
    重复累加（应用中心反馈「1000+1000+512+256=3.95T」即此问题）。统计值
    （总/已用/可用）完全一致且路径互为父子时，视为同一文件系统。
    """
    if a.get("fs") != b.get("fs"):
        return False
    return (a.get("total"), a.get("used"), a.get("free")) == \
           (b.get("total"), b.get("used"), b.get("free"))


# 伪文件系统（proc/sys/tmpfs/overlay 等，不是磁盘空间）
_PSEUDO_FS = {
    "proc", "sysfs", "devtmpfs", "devpts", "tmpfs", "cgroup", "cgroup2",
    "mqueue", "pstore", "securityfs", "debugfs", "tracefs", "fusectl",
    "configfs", "bpf", "squashfs", "ramfs", "autofs", "binfmt_misc",
    "hugetlbfs", "rpc_pipefs", "nsfs", "overlay", "efivarfs",
    "fuse.gvfsd-fuse", "fuse.portal", "fuse.snapfuse",
    # 网络文件系统：占用的是远端空间，不能计入本机存储
    "nfs", "nfs4", "cifs", "smbfs", "smb3", "9p", "ceph", "glusterfs",
    "fuse.sshfs", "fuse.rclone", "fuse.curlftpfs",
}
# 路径级排除：引导 / 恢复分区、Docker / 容器运行时目录
_SKIP_PATH_EXACT = {"/boot", "/efi", "/boot/efi", "/rescue", "/recovery"}
_SKIP_PATH_PREFIX = ("/boot/", "/efi/", "/sys/", "/proc/", "/dev/", "/run/",
                     "/var/lib/docker", "/var/lib/containerd", "/snap/")
# 小于该容量的文件系统视为引导/恢复小分区，不计入存储统计（256 MB）
_MIN_FS_BYTES = 256 * 1024 * 1024


def collect_disks():
    """返回本机真实磁盘文件系统列表（去重、过滤后）。

    口径说明：
    - 仅统计本地可写块设备文件系统（btrfs / ext4 / xfs / zfs / fuseblk 等）；
      伪文件系统、网络挂载(nfs/cifs/…)、只读介质、引导/恢复分区、<256MB 小分区排除；
    - fnOS 的应用/系统子卷（挂载路径含 /@，如 /vol1/@appdata）与存储池是同一个
      btrfs 文件系统；按 statvfs 的文件系统 ID(fsid) 去重——同一文件系统无论被
      挂载多少次、设备名写法如何（/dev/mapper/xxx 与 /dev/dm-x、UUID 别名、绑定
      挂载），只保留路径最浅的一个挂载点，彻底避免同一存储池被重复统计；
    - used 口径与系统 df 一致（含预留块），返回值单位为字节。
    """
    disks = []
    seen = {}   # key -> 条目
    order = []  # 保持首次出现顺序
    states = disk_power_states()
    for m in read_mounts():
        mp, dev, fs = m["mount"], m["device"], m["fs"]
        if fs in _PSEUDO_FS:
            continue
        if mp in _SKIP_PATH_EXACT or mp.startswith(_SKIP_PATH_PREFIX):
            continue
        # fnOS btrfs 子卷（/vol1/@appdata、/vol1/@appcenter、/@docker…）与存储池同文件系统
        if "/@" in mp:
            continue
        # 只读挂载默认排除（光盘 / 只读介质）；但存储空间根挂载（/volN）若因故障
        # 被 remount 成只读，容量仍要统计，否则总容量会凭空少一块。
        if "ro" in (m.get("opts") or []) and not re.fullmatch(r"/vol\d+", mp):
            continue
        # 休眠保护：statvfs 会向已 STANDBY 的硬盘下发文件系统查询而将其唤醒。
        # 盘休眠时沿用上次活跃时缓存的容量数据，并在条目标记 standby；
        # 服务刚启动且盘就处于休眠（尚无缓存）时跳过该挂载点，绝不主动唤醒。
        sleeping = mount_on_standby(mp, states)
        if sleeping:
            u = _DISK_USAGE_CACHE.get(mp)
            if not u or not u.get("total"):
                continue
        else:
            u = disk_usage(mp)
            if not u["total"] or u["total"] < _MIN_FS_BYTES:
                continue
            _DISK_USAGE_CACHE[mp] = dict(u)
        # fsid 为 0（个别文件系统不提供，如 ZFS dataset）时回退设备真实路径，
        # 兼容 /dev/mapper 别名；ZFS 同一池的 dataset 挂载 device 形如
        # "pool" 或 "pool/dataset"，统一归一为池名，避免整池容量被拆成多份。
        if u["fsid"]:
            key = ("fsid", u["fsid"])
        elif fs == "zfs":
            key = ("zfs", str(dev).split("/")[0])
        else:
            key = ("dev", os.path.realpath(dev) or dev)
        entry = {
            "device": dev, "mount": mp, "fs": fs,
            "total": u["total"], "used": u["used"], "free": u["free"],
            "percent": u["percent"], "standby": bool(sleeping),
        }
        if key in seen:
            # 同一文件系统多挂载点：保留路径最浅（顶层）的一个
            cur = seen[key]
            if mp.count("/") < cur["mount"].count("/"):
                seen[key] = entry
            continue
        seen[key] = entry
        order.append(key)
    disks = [seen[k] for k in order]
    # 二次去重：fsid 缺失时同一文件系统可能落在不同 key（ZFS dataset、绑定/子卷
    # 挂载），若统计值一致且路径互为父子，只保留路径最浅的那个挂载点。
    final = []
    for d in disks:
        if any(_same_fs_entry(d, e) and _is_ancestor(e["mount"], d["mount"]) for e in final):
            continue
        if any(_same_fs_entry(d, e) and _is_ancestor(d["mount"], e["mount"]) for e in final):
            final = [e for e in final
                     if not (_same_fs_entry(d, e) and _is_ancestor(d["mount"], e["mount"]))]
        final.append(d)
    disks = final
    disks.sort(key=lambda d: -d["total"])
    return disks


SMART_COUNTER_KEYS = ("reallocated_sectors", "reallocated_events", "pending_sectors",
                      "uncorrectable", "udma_crc")


def _resolve_zfs_plan(data, disks_list):
    """构建 物理盘名 -> ZFS 池挂载点 的归属映射。

    数据全部来自 lsblk 已有输出（FSTYPE/PARTUUID）与 zfs 挂载点列表，不新增唤醒
    硬盘的 IO。归属策略：
    - 系统只有一个 ZFS 池挂载点：所有 zfs_member 盘直接归属该池；
    - 多池：若机器存在 `zpool` 命令，解析 `zpool status -P` 的 by-partuuid 列表，
      结合池名(/proc/mounts 的 device) -> 挂载点 映射做精确反查；无 zpool 时不猜
      归属（返回空映射），只在条目标记 zfs_member=True。
    返回 {盘名: 池挂载点}。
    """
    try:
        blocks = data.get("blockdevices") or []
    except Exception:
        blocks = []
    # 物理盘是否为 zfs_member，以及其各分区 partuuid -> 物理盘名
    member_of = {}     # 盘名 -> True
    partuuid_disk = {}  # partuuid(小写) -> 物理盘名
    for b in blocks:
        bname = b.get("name") or ""
        if not bname:
            continue
        kids = b.get("children") or []
        if any((k.get("fstype") or "") == "zfs_member" for k in kids):
            member_of[bname] = True
            for k in kids:
                pu = (k.get("partuuid") or "").strip().lower()
                if pu:
                    partuuid_disk[pu] = bname
    if not member_of:
        return {}
    # 池名(/proc/mounts device, 如 trim_xxx) -> 挂载点(/volN)
    pool_mount = {}
    zfs_mps = []
    for d in disks_list:
        if d.get("fs") == "zfs":
            pool_mount[d["device"]] = d["mount"]
            zfs_mps.append(d["mount"])
    # 单池：直接归属
    if len(zfs_mps) == 1:
        return {n: zfs_mps[0] for n in member_of}
    # 多池：尝试 zpool 精确反查
    if len(zfs_mps) > 1:
        try:
            out, rc = run_cmd(["zpool", "status", "-P"], timeout=8)
            if rc == 0 and out:
                plan = {}
                cur_pool = None
                for line in out.splitlines():
                    s = line.strip()
                    if s.startswith("pool:"):
                        cur_pool = s.split(":", 1)[1].strip()
                        continue
                    # 成员行形如 /dev/disk/by-partuuid/<uuid>  ONLINE
                    if "by-partuuid/" in s and cur_pool:
                        pu = s.split("by-partuuid/", 1)[1].split()[0].lower()
                        disk = partuuid_disk.get(pu)
                        mp = pool_mount.get(cur_pool)
                        if disk and mp:
                            plan[disk] = mp
                if plan:
                    return plan
        except Exception:
            pass
    return {}


def collect_disks_detail(prev=None, with_temps=True, with_states=True):
    """按物理硬盘返回详情：名称/品牌/型号/容量/已用/使用率/温度/挂载点/休眠状态。

    prev：上一轮详情缓存。已 STANDBY 的硬盘不再下发 smartctl（lsblk 本身只读
    sysfs 不会唤醒硬盘），健康/转速/通电时长/温度沿用上一次活跃时的值，避免
    详情采集每 60 秒把休眠硬盘唤醒一次。

    with_states / with_temps：冷启动首轮置 False。此时盘电源状态还没探测过，
    若按「非休眠」处理就会对休眠盘下发 smartctl 把它们唤醒（休眠保护优先），
    温度改用巡检预载的 _DISK_TEMP_CACHE，健康数据用预载的 _DISK_HEALTH_MEM，
    整个过程一个 smartctl 都不发。"""
    result = []
    prev_by = {}
    for old in (prev or []):
        if old.get("name"):
            prev_by[old["name"]] = old

    def _walk_mounts(blk, acc):
        """递归收集该设备树上的所有挂载点（兼容分区/LVM/device-mapper 多层结构）。"""
        if blk.get("mountpoint"):
            acc.append(blk["mountpoint"])
        for ch in blk.get("children", []) or []:
            _walk_mounts(ch, acc)

    out, rc = run_cmd(
        ["lsblk", "-b", "-J", "-o", "NAME,MODEL,VENDOR,SIZE,FSTYPE,MOUNTPOINT,RO,TYPE,PARTUUID"],
        timeout=10,
    )
    if rc != 0 or not out.strip():
        return result
    try:
        data = json.loads(out)
    except Exception:
        return result
    # 挂载点占用统计（现有口径）
    disks_list = collect_disks()
    mounts = {}
    for d in disks_list:
        mounts[d["mount"]] = d
    # ZFS 池成员盘归属：lsblk 已输出 FSTYPE/PARTUUID，纯 sysfs 只读，不唤醒硬盘。
    # - 单池：直接把所有 zfs_member 盘归属到该池挂载点；
    # - 多池：尝试 `zpool status -P`（若存在）按 by-partuuid 精确反查；无 zpool 时
    #   不猜归属（避免误判为空闲盘被拆下），只在条目标记 zfs_member=True。
    zfs_plan = _resolve_zfs_plan(data, disks_list)
    # 温度（read_temps 内部同样跳过休眠盘并返回缓存温度）
    temp_by = {}
    if with_temps:
        for t in read_temps().get("disks", []):
            temp_by[t["name"]] = t["temp"]
    else:
        temp_by = dict(_DISK_TEMP_CACHE)
    states = disk_power_states() if with_states else {}
    for blk in data.get("blockdevices", []) or []:
        name = blk.get("name") or ""
        btype = (blk.get("type") or "").lower()
        if not name or btype == "loop" or blk.get("ro"):
            continue
        if not (name.startswith("sd") or name.startswith("nvme") or name.startswith("vd")):
            continue
        model = (blk.get("model") or "").strip()
        vendor = (blk.get("vendor") or "").strip()
        size = blk.get("size") or 0
        mount_paths = []
        _walk_mounts(blk, mount_paths)
        used = 0
        total = 0
        picked = []
        for mp in mount_paths:
            m = mounts.get(mp)
            if not m:
                continue
            # 同一文件系统被挂到多个路径（/vol1 与 /vol1/1000 等）只累加一次；
            # 同一个路径被 lsblk 在设备树里重复列出时也只算一次。
            if mp in picked or any(
                    _same_fs_entry(m, mounts[p])
                    and (_is_ancestor(mp, p) or _is_ancestor(p, mp)) for p in picked):
                continue
            picked.append(mp)
            used += m["used"]
            total += m["total"]
        percent = round(used / total * 100, 1) if total else 0.0
        state = states.get(name, "unknown")
        old = prev_by.get(name) or {}
        # ZFS 池成员盘：分区 fstype==zfs_member。容量列保留盘裸容量口径（不把池的
        # 使用率重复摊到每块成员盘上），仅通过 zfs_member/zfs_mount 两个只读字段
        # 让前端区分「未挂载」与「ZFS 池成员」。
        is_zfs_member = any(
            (k.get("fstype") or "") == "zfs_member"
            for k in (blk.get("children") or [])
        )
        zfs_mp = zfs_plan.get(name)
        entry = {
            "name": name,
            "model": model or old.get("model") or "未知型号",
            "vendor": vendor or old.get("vendor", ""),
            "size": size or old.get("size", 0),
            "used": used,
            "total": total,
            "percent": percent,
            "temp": temp_by.get(name) if temp_by.get(name) is not None else old.get("temp"),
            "mounts": mount_paths,
            "zfs_member": is_zfs_member,
            "zfs_mount": zfs_mp,
            "state": state,
            "standby": state == "standby",
            "health": old.get("health", ""),
            "rpm": old.get("rpm", ""),
            "power_on_hours": old.get("power_on_hours", ""),
            "serial": old.get("serial", ""),
        }
        # SMART 告警计数（ATA 属性 5/196/197/198/199）：休眠盘沿用上一次活跃时的值，
        # 未知（NVMe / 读取失败）为 None
        for _k in SMART_COUNTER_KEYS:
            entry[_k] = old.get(_k)
        # SMART 健康 / 转速 / 通电时长 / 各类计数：优先取巡检缓存（后台线程每 6 小时
        # 全盘扫一次），这样 60 秒采集循环对任何盘数都不再跑 smartctl——原来「只读前
        # 8 块盘」的上限就是为了压制这个开销，缓存到位后上限没有存在意义，直接解掉。
        # 巡检还没覆盖到的盘（首装的前 60 秒）沿用旧行为：最多补读 8 块，避免首屏空白。
        if state != "standby":
            sd = _DISK_HEALTH_MEM.get(name)
            if sd is None and with_states:
                sd = smart_detail(name) if len(result) < 8 else {}
            if sd.get("standby"):
                entry["state"] = "standby"
                entry["standby"] = True
            else:
                entry["health"] = sd.get("health", entry["health"])
                entry["rpm"] = sd.get("rpm", entry["rpm"])
                entry["power_on_hours"] = sd.get("power_on_hours", entry["power_on_hours"])
                entry["serial"] = sd.get("serial", entry["serial"])
                for _k in SMART_COUNTER_KEYS:
                    if sd.get(_k) is not None:
                        entry[_k] = sd[_k]
                if sd.get("temp_c") is not None and entry["temp"] is None:
                    entry["temp"] = sd["temp_c"]
        if state == "standby" and not entry["health"]:
            entry["health"] = "休眠"
        result.append(entry)
    return result


def _read_proc_tcp_listeners():
    """兜底：从 /proc/net/tcp + tcp6 解析监听端口（无进程名）。"""
    result = []
    for path, ipver in (("/proc/net/tcp", "0.0.0.0"), ("/proc/net/tcp6", "::")):
        for line in read_text(path).splitlines()[1:]:
            parts = line.split()
            if len(parts) < 4:
                continue
            if parts[3] != "0A":  # LISTEN
                continue
            local = parts[1]
            if ":" not in local:
                continue
            hex_ip, hex_port = local.rsplit(":", 1)
            try:
                port = int(hex_port, 16)
            except Exception:
                continue
            result.append({"addr": ipver, "port": port, "proto": "tcp", "process": "", "pid": ""})
    return result


_SS_LISTEN_CACHE = {"ts": 0.0, "rows": None}
_SS_LISTEN_TTL = 15.0


def _ss_listeners():
    """ss -tlnp 解析全部 TCP 监听端口（15 秒缓存，多模块共享，避免重复 spawn）。

    返回 [{addr, port, process, pid}]；ss 不可用时回退 /proc/net/tcp（无进程信息）。"""
    now = time.time()
    cached = _SS_LISTEN_CACHE["rows"]
    if cached is not None and now - _SS_LISTEN_CACHE["ts"] <= _SS_LISTEN_TTL:
        return [dict(x) for x in cached]
    rows = []
    out, rc = run_cmd(["ss", "-tlnpH"], timeout=10)
    if rc == 0 and out.strip():
        for line in out.splitlines():
            parts = line.split()
            if not parts or parts[0] != "LISTEN" or len(parts) < 5:
                continue
            addr = parts[3]
            proc = parts[5] if len(parts) >= 6 else ""
            if ":" not in addr:
                continue
            host, port_s = addr.rsplit(":", 1)
            try:
                port = int(port_s)
            except Exception:
                continue
            pname = ""
            pid = ""
            m = re.search(r'users:\(\("([^"]+)",pid=(\d+)', proc)
            if m:
                pname, pid = m.group(1), m.group(2)
            rows.append({"addr": host, "port": port, "process": pname, "pid": pid})
        # 去重排序
        seen = set()
        dedup = []
        for l in sorted(rows, key=lambda x: (x["port"], x["addr"])):
            k = (l["addr"], l["port"], l["process"], l["pid"])
            if k in seen:
                continue
            seen.add(k)
            dedup.append(l)
        rows = dedup
    else:
        rows = _read_proc_tcp_listeners()
    _SS_LISTEN_CACHE["rows"] = rows
    _SS_LISTEN_CACHE["ts"] = now
    return [dict(x) for x in rows]


def collect_ports(docker_result=None):
    """端口占用：飞牛应用中心应用端口 + Docker 容器端口映射 + 系统监听端口。"""
    result = {"apps": [], "docker": [], "listeners": [], "ts": time.time()}
    # 1) 飞牛应用中心已安装应用：manifest 配置端口为默认值，实际运行端口以
    #    ss 进程监听交叉校验为准（部分应用安装后被用户改过端口，如默认 8000 实际 8899）
    for appid, info in _app_center_ports().items():
        port = str(info.get("port") or "").strip()
        if port:
            item = {"name": info.get("name") or appid,
                    "appid": appid, "port": port,
                    "running": bool(info.get("runtime_ports"))}
            if info.get("default_port") and info.get("default_port") != port:
                item["default_port"] = info["default_port"]
                item["port_source"] = "runtime"
            result["apps"].append(item)
    # 2) Docker 容器端口映射（host / bridge 自动探测结果已含）
    if docker_result and docker_result.get("available"):
        for c in docker_result.get("containers", []):
            ports = c.get("ports") or []
            if isinstance(ports, str):  # 逗号分隔字符串 → 数组
                ports = [p.strip() for p in ports.split(",") if p.strip()]
            if ports:
                result["docker"].append({
                    "name": c.get("name"), "image": c.get("image"),
                    "state": c.get("state"), "ports": ports,
                })
    # 3) 系统监听端口
    result["listeners"] = _ss_listeners()
    return result


def collect_hardware():
    """硬件信息：CPU / 主板 / BIOS / 显卡 / 网卡（参照飞牛官方资源管理器信息项）。"""
    info = {"cpu": {}, "board": {}, "gpu": [], "net": []}
    # CPU（物理核 / 逻辑线程 / 插槽数走 lscpu 拓扑，/proc/cpuinfo 回退）
    info["cpu"]["model"] = read_cpu_model()
    try:
        cores, threads, sockets = read_cpu_topology()
    except Exception:
        cores, threads, sockets = 0, 0, 0
    info["cpu"]["cores"] = cores
    info["cpu"]["threads"] = threads if threads else cores
    info["cpu"]["sockets"] = sockets
    out, _ = run_cmd(["lscpu"], timeout=10)
    arch = ""
    for line in out.splitlines():
        if line.startswith("Architecture"):
            arch = line.split(":", 1)[1].strip()
    info["cpu"]["arch"] = arch
    # 主板 / BIOS
    for key in ("sys_vendor", "board_vendor", "board_name", "board_version",
                "bios_vendor", "bios_version", "bios_date", "product_name"):
        info["board"][key] = read_text("/sys/class/dmi/id/" + key).strip()
    # 显卡
    out, rc = run_cmd(["lspci"], timeout=10)
    if rc == 0:
        for line in out.splitlines():
            low = line.lower()
            if "vga" in low or "3d controller" in low or "display controller" in low:
                name = line.split(" ", 1)[1] if " " in line else line
                if name not in info["gpu"]:
                    info["gpu"].append(name)
    # 网卡 IP / 速率（同时采集 IPv4 与 IPv6，过滤 Docker 网桥 / 链路本地）
    if is_linux():
        out, _ = run_cmd(["ip", "-o", "addr", "show"], timeout=8)
        ip_by_if = {}
        ip6_by_if = {}
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[0].endswith(":"):
                iface = parts[1].rstrip(":")
                fam = parts[2]
                addr = parts[3].split("/")[0]
                if not iface or iface == "lo":
                    continue
                if iface.startswith(("docker", "veth", "virbr", "br-", "vnet", "tun", "tap", "vxlan", "wg")):
                    continue
                if fam == "inet":
                    if _ip_show(addr):
                        ip_by_if.setdefault(iface, []).append(addr)
                elif fam == "inet6":
                    a6 = addr.split("%")[0].lower()
                    if a6.startswith("fe80") or a6 in ("::1", "::"):
                        continue
                    ip6_by_if.setdefault(iface, []).append(a6)
        speed_by_if = {}
        netdir = "/sys/class/net"
        if os.path.isdir(netdir):
            for iface in os.listdir(netdir):
                sp = read_int_file(os.path.join(netdir, iface, "speed"))
                speed_by_if[iface] = sp
        for iface in sorted(set(list(ip_by_if.keys()) + list(ip6_by_if.keys()))):
            info["net"].append({
                "name": iface,
                "ip": (ip_by_if.get(iface) or ["--"])[0],
                "ipv4": ip_by_if.get(iface, []),
                "ipv6": ip6_by_if.get(iface, []),
                "speed_mbps": speed_by_if.get(iface, 0),
            })
    return info


# ===================== 阵列卡（MegaRAID / storcli 结构化采集） =====================
# LSI/Broadcom MegaRAID（及 Dell PERC 等贴牌）RAID 模式下的物理盘不作为
# /dev/sdX 暴露给系统，hwmon 与 smartctl 均不可见，只能经厂商 CLI 读取。
# storcli 与 perccli（Dell 贴牌）命令语法与 JSON 输出完全一致，一并支持。
# 温度/SMART 由阵列卡读取盘上传感器数据，不需要盘片寻道，因此不会唤醒
# STANDBY 中的硬盘；每 300 秒采集一次，开销可忽略。
_STORCLI_CANDIDATES = (
    "storcli64", "storcli", "perccli64", "perccli",
    "/opt/MegaRAID/storcli/storcli64", "/opt/MegaRAID/storcli/storcli",
    "/opt/MegaRAID/perccli/perccli64", "/opt/lsi/storcli/storcli64",
    "/usr/local/bin/storcli64", "/usr/local/bin/storcli",
    "/usr/bin/storcli64", "/usr/bin/perccli64",
)


def _find_storcli():
    """按候选顺序查找 storcli/perccli 可执行文件，找不到返回空串。"""
    for name in _STORCLI_CANDIDATES:
        if "/" in name:
            if os.path.isfile(name) and os.access(name, os.X_OK):
                return name
        else:
            try:
                p = shutil.which(name)
            except Exception:
                p = None
            if p:
                return p
    return ""


def _storcli_ci(d, *names):
    """storcli JSON 键容错查找：大小写/空格/点号不敏感（各版本键名写法有差异）。"""
    if not isinstance(d, dict):
        return None
    norm = {}
    for k, v in d.items():
        norm[str(k).lower().replace(".", "").replace(" ", "")] = v
    for n in names:
        v = norm.get(n.lower().replace(".", "").replace(" ", ""))
        if v is not None:
            return v
    return None


def _storcli_num(v):
    """解析 storcli 数值字段：27 / "27" / "27C (80.60 F)" → int，失败返回 None。"""
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, str):
        m = re.search(r"-?\d+", v)
        if m:
            return int(m.group())
    return None


def _storcli_txt(v):
    """值转去除首尾空白的字符串（None → 空串）。"""
    if v is None:
        return ""
    if isinstance(v, (int, float)):
        return str(v)
    return str(v).strip()


_STORCLI_PD_STATE = {
    "onln": ("ok", "在线"),
    "jbod": ("ok", "JBOD 直通"),
    "ugood": ("ok", "未配置(好)"),
    "rbld": ("warn", "重建中"),
    "copybk": ("warn", "拷贝中"),
    "cvd": ("warn", "创建中"),
    "cs": ("warn", "一致性检查"),
    "offln": ("fail", "离线"),
    "msng": ("fail", "丢失"),
    "ubad": ("fail", "未配置(坏)"),
    "bad": ("fail", "故障"),
    "fld": ("fail", "故障"),
}

_STORCLI_VD_STATE = {
    "optl": ("on", "正常"),
    "optimal": ("on", "正常"),
    "onln": ("on", "正常"),
    "dgrd": ("off", "降级"),
    "degraded": ("off", "降级"),
    "ofln": ("off", "离线"),
    "offln": ("off", "离线"),
    "rbld": ("", "重建中"),
}


def _storcli_pd_health(pd):
    """物理盘状态 → (health, label)。

    优先级：SMART 告警 / 离线丢失类 > 介质或预测失败计数 > 过渡态 > 正常。"""
    state = _storcli_txt(_storcli_ci(pd, "state")).lower()
    smart_alert = _storcli_txt(_storcli_ci(
        pd, "smart alert flagged by drive",
        "drive has flagged a smart alert", "smart alert")).lower()
    media_err = _storcli_num(_storcli_ci(pd, "media error count")) or 0
    other_err = _storcli_num(_storcli_ci(pd, "other error count")) or 0
    pf = _storcli_num(_storcli_ci(pd, "predictive failure count")) or 0
    if smart_alert in ("yes", "true"):
        return "fail", "SMART 告警"
    if state in ("offln", "msng", "ubad", "bad", "fld", "failed"):
        return _STORCLI_PD_STATE[state]
    if media_err > 0 or other_err > 0 or pf > 0:
        return "warn", "介质错误"
    if state in _STORCLI_PD_STATE:
        return _STORCLI_PD_STATE[state]
    if state:
        return "warn", state
    return "ok", "正常"


def _storcli_controllers(out):
    """解析 storcli /call show all J → {控制器ID: 信息字典}。"""
    res = {}
    try:
        data = json.loads(out)
    except Exception:
        return res
    for c in (data.get("Controllers") or []):
        if not isinstance(c, dict):
            continue
        cs = c.get("Command Status") or {}
        st = _storcli_txt(_storcli_ci(cs, "status")).lower()
        if st and st != "success":
            continue
        cid = _storcli_num(_storcli_ci(cs, "controller"))
        rows = c.get("Response Data") or {}
        if not isinstance(rows, dict):
            continue
        res[cid if cid is not None else 0] = {
            "model": _storcli_txt(_storcli_ci(rows, "model", "product name")),
            "serial": _storcli_txt(_storcli_ci(rows, "serial number")),
            "roc_temp": _storcli_num(_storcli_ci(
                rows, "roc temperature", "controller temperature")),
            "memory": _storcli_txt(_storcli_ci(
                rows, "memory size", "cache memory size", "memory")),
            "status": _storcli_txt(_storcli_ci(rows, "controller status", "status")),
        }
    return res


def _storcli_vds(out):
    """解析 storcli /call/vall show J → {控制器ID: [虚拟阵列, ...]}。"""
    res = {}
    try:
        data = json.loads(out)
    except Exception:
        return res
    for c in (data.get("Controllers") or []):
        if not isinstance(c, dict):
            continue
        cs = c.get("Command Status") or {}
        st = _storcli_txt(_storcli_ci(cs, "status")).lower()
        if st and st != "success":
            continue
        cid = _storcli_num(_storcli_ci(cs, "controller"))
        rows = c.get("Response Data") or []
        if isinstance(rows, dict):
            rows = list(rows.values())
        vds = []
        for vd in rows:
            if not isinstance(vd, dict):
                continue
            num = _storcli_ci(vd, "vd")
            dgv = _storcli_txt(_storcli_ci(vd, "dg/vd"))
            if num is None and dgv:
                num = dgv.split("/")[-1]   # "0/2" → VD 2
            if num is None:
                continue
            raw_state = _storcli_txt(_storcli_ci(vd, "state"))
            badge = _STORCLI_VD_STATE.get(raw_state.lower(), ("", raw_state or "--"))
            vds.append({
                "vd": _storcli_txt(num),
                "name": _storcli_txt(_storcli_ci(vd, "name")),
                "type": _storcli_txt(_storcli_ci(vd, "type")),
                "state": raw_state,
                "state_label": badge[1],
                "badge": badge[0],
                "size": _storcli_txt(_storcli_ci(vd, "size")),
            })
        res[cid if cid is not None else 0] = vds
    return res


def _storcli_pds(out):
    """解析 storcli /call/eall/sall show all J → {控制器ID: [物理盘, ...]}。"""
    res = {}
    try:
        data = json.loads(out)
    except Exception:
        return res
    for c in (data.get("Controllers") or []):
        if not isinstance(c, dict):
            continue
        cs = c.get("Command Status") or {}
        st = _storcli_txt(_storcli_ci(cs, "status")).lower()
        if st and st != "success":
            continue
        cid = _storcli_num(_storcli_ci(cs, "controller"))
        rows = c.get("Response Data") or []
        if isinstance(rows, dict):
            rows = list(rows.values())
        pds = []
        for pd in rows:
            if not isinstance(pd, dict):
                continue
            if _storcli_ci(pd, "slt") is None and _storcli_ci(pd, "eid") is None:
                continue
            health, label = _storcli_pd_health(pd)
            eid = _storcli_txt(_storcli_ci(pd, "eid")) or "?"
            slt = _storcli_txt(_storcli_ci(pd, "slt")) or "?"
            pds.append({
                "loc": eid + ":" + slt,
                "did": _storcli_num(_storcli_ci(pd, "did")),
                "model": _storcli_txt(_storcli_ci(pd, "model", "model number")),
                "serial": _storcli_txt(_storcli_ci(pd, "serial number", "serial")),
                "intf": _storcli_txt(_storcli_ci(pd, "intf", "protocol")),
                "media": _storcli_txt(_storcli_ci(pd, "med", "media type", "drive type")),
                "size": _storcli_txt(_storcli_ci(pd, "size", "capacity")),
                "state": _storcli_txt(_storcli_ci(pd, "state")),
                "temp": _storcli_num(_storcli_ci(pd, "drive temperature", "temperature")),
                "health": health,
                "health_label": label,
                "smart_alert": _storcli_txt(_storcli_ci(
                    pd, "smart alert flagged by drive",
                    "drive has flagged a smart alert", "smart alert")).lower() in ("yes", "true"),
                "media_errors": _storcli_num(_storcli_ci(pd, "media error count")) or 0,
                "other_errors": _storcli_num(_storcli_ci(pd, "other error count")) or 0,
                "pf_count": _storcli_num(_storcli_ci(pd, "predictive failure count")) or 0,
            })
        res[cid if cid is not None else 0] = pds
    return res


def collect_raid_card():
    """阵列卡检测与硬 RAID 物理盘温度/健康采集（LSI/Broadcom storcli 通用）。

    lspci 按优先级识别控制器（RAID > HBA/SAS > 存储控制器 > SATA 控制器，
    纯 SATA 主板不再误报为阵列卡）；MegaRAID（含 Dell PERC 贴牌）经 storcli
    的 JSON 输出解析：控制器型号/ROC 芯片温度、虚拟阵列状态、每块物理盘的
    盘位/型号/温度/健康/介质错误。温度与 SMART 由阵列卡读传感器，不寻道、
    不唤醒 STANDBY 硬盘。HBA 直通卡（IT 模式）物理盘由内核直接接管，
    走标准 hwmon/smartctl 路径，无需 storcli。"""
    info = {"type": "none", "label": "", "detail": "",
            "tool": "", "controllers": [], "error": ""}
    if not is_linux():
        return info
    out, rc = run_cmd(["lspci"], timeout=10)
    if rc != 0:
        return info
    pri_line = ""
    pri = 99
    for line in out.splitlines():
        low = line.lower()
        lvl = None
        if "megaraid" in low or ("raid" in low and "sata" not in low):
            lvl = 0
        elif "hba" in low or "sas" in low:
            lvl = 1
        elif "storage controller" in low:
            lvl = 2
        elif "sata controller" in low:
            lvl = 3
        if lvl is not None and lvl < pri:
            pri, pri_line = lvl, line
        if pri == 0:
            break
    if not pri_line:
        return info
    label = pri_line.split(" ", 1)[1] if " " in pri_line else pri_line
    info["label"] = label
    if pri == 0:
        info["type"] = "megaraid"
        tool = _find_storcli()
        info["tool"] = tool
        if not tool:
            info["detail"] = ("MegaRAID 阵列卡：未找到 storcli/perccli 工具，无法读取物理盘温度与健康。"
                              "从 Broadcom 官网下载 storcli 解压后，把 storcli64 放入 /usr/local/bin/"
                              " 或 /opt/MegaRAID/storcli/，稍候面板自动识别")
            info["error"] = "storcli not found"
            return info
        cout, crc = run_cmd([tool, "/call", "show", "all", "J"], timeout=30)
        vout, _ = run_cmd([tool, "/call", "vall", "show", "J"], timeout=30)
        pout, prc = run_cmd([tool, "/call", "eall", "sall", "show", "all", "J"], timeout=30)
        ctrls = _storcli_controllers(cout)
        vds = _storcli_vds(vout)
        pds = _storcli_pds(pout)
        if not ctrls and not pds and not vds:
            info["detail"] = ("MegaRAID 阵列卡：storcli 输出解析失败"
                              "（需 root 权限，或 storcli 版本过旧不支持 J JSON 输出）")
            info["error"] = "storcli parse failed"
            return info
        ids = sorted(set(ctrls) | set(vds) | set(pds))
        for cid in ids:
            ci = ctrls.get(cid) or {}
            info["controllers"].append({
                "id": cid,
                "model": ci.get("model") or label,
                "serial": ci.get("serial", ""),
                "roc_temp": ci.get("roc_temp"),
                "memory": ci.get("memory", ""),
                "status": ci.get("status", ""),
                "vd": vds.get(cid) or [],
                "pds": pds.get(cid) or [],
            })
        n = sum(len(c["pds"]) for c in info["controllers"])
        info["detail"] = "MegaRAID 阵列卡（RAID 模式），经 %s 读取 %d 块物理盘温度与健康" % (
            os.path.basename(tool), n)
        return info
    elif pri == 1:
        info["type"] = "hba"
        info["detail"] = "HBA 直通卡（IT 模式），物理盘由系统直接识别为 /dev/sdX，SMART 见硬盘面板"
    else:
        # 纯 SATA 主板（AHCI）：不算阵列卡，恢复为不显示
        info["type"] = "none"
        info["label"] = ""
        info["detail"] = ""
    return info


# ===================== 温度墙（网络主流硬件监控面板功能） =====================
# 传感器英文测点 → 中文翻译表（Nuvoton NCT67xx / PCH / 内存 / 通用）
_TEMP_NAME_ZH = {
    "SYSTIN": "主板温度",
    "CPUTIN": "主板·CPU 区域",
    "AUXTIN0": "扩展温度探头 0",
    "AUXTIN1": "扩展温度探头 1",
    "AUXTIN2": "扩展温度探头 2",
    "AUXTIN3": "扩展温度探头 3",
    "AUXTIN4": "扩展温度探头 4",
    "AUXTIN5": "扩展温度探头 5",
    "PECI Agent 0": "CPU PECI 代理 0",
    "PECI Agent 1": "CPU PECI 代理 1",
    "PCH_CHIP_TEMP": "PCH 芯片组温度",
    "PCH_CHIP_CPU_MAX_TEMP": "PCH 芯片组最高温度",
    "PCH_CPU_TEMP": "PCH CPU 温度",
    "PCH_MCH_TEMP": "PCH 内存控制器温度",
    "Agent0 Dimm0": "内存 DIMM0 温度",
    "Agent0 Dimm1": "内存 DIMM1 温度",
    "Agent1 Dimm0": "内存 DIMM0 温度（通道 1）",
    "Agent1 Dimm1": "内存 DIMM1 温度（通道 1）",
    "Composite": "复合温度",
    "THRM": "热敏电阻",
    "NB": "北桥温度",
    "Sensor 0": "传感器 0",
    "Sensor 1": "传感器 1",
    "Sensor 2": "传感器 2",
    "SMBUSMASTER 0": "SMBus 主控 0",
    "SMBUSMASTER 1": "SMBus 主控 1",
    "TSI0_TEMP": "TSI 温度 0",
    "TSI1_TEMP": "TSI 温度 1",
    "Tctl": "CPU 温度控制",
    "Tdie": "CPU 晶粒温度",
}


def _temp_name_zh(raw_name, chip_prefix=None):
    """把传感器原始英文名翻译成中文；Core N / Package id N / TccdN 单独处理。"""
    if raw_name in _TEMP_NAME_ZH:
        return _TEMP_NAME_ZH[raw_name]
    m = re.match(r"Core\s+(\d+)", raw_name)
    if m:
        return "CPU 核心 %s" % m.group(1)
    m = re.match(r"Tccd(\d+)", raw_name)
    if m:
        return "CPU CCD%s 温度" % m.group(1)
    m = re.match(r"Package id\s+(\d+)", raw_name)
    if m:
        return "CPU 封装温度" if m.group(1) == "0" else "CPU 封装温度 %s" % m.group(1)
    return raw_name


# ===================== RAPL 实时功耗（网络主流硬件监控面板功能） =====================
# Intel RAPL 通过 MSR 提供 CPU 封装/核心/非核心/内存真实功耗，Linux 以 powercap
# 子系统暴露在 /sys/class/powercap/intel-rapl:*/ 下。energy_uj 单调递增，
# 两次采样差值 / 时间间隔 = 平均功耗（瓦）。支持 Intel 全系 + AMD zen2+。
_RAPL_BASE = "/sys/class/powercap"


def _rapl_read_energy(domain_path):
    """读某个域的 energy_uj（微焦耳）。文件缺失返回 None。"""
    try:
        with open(domain_path + "/energy_uj", "r") as f:
            return int(f.read().strip())
    except Exception:
        return None


def _rapl_energy_max(domain_path):
    """该域能量计数器的回绕上限（微焦耳）。读不到给个安全默认。"""
    try:
        with open(domain_path + "/max_energy_range_uj", "r") as f:
            return int(f.read().strip())
    except Exception:
        return 262143300000  # 默认 2^18 uj * 1e6，Intel 常见值


def get_rapl_power():
    """读取 CPU 封装/核心/非核心/内存实时功耗（瓦）。

    返回 {"package": w, "core": w, "uncore": w, "dram": w, "ok": bool, "total": w}；
    RAPL 不可用（非 Intel / 内核未挂载）时返回 {"ok": False}。
    函数内两次读数差分（间隔 1 秒），不依赖跨请求状态，可安全放进缓存。

    注意：powercap 的 energy_uj 刷新粒度通常就是 1 秒，用 0.25s 窗口时两次读数
    可能落在同一个刷新周期内 → 差值为 0，或跨周期时读到「整整 1 秒的能量 ÷ 0.25s」，
    功耗会虚高成 4 倍（issue #28 实测 RAPL 65W / 估算 17W）。这里固定 1 秒窗口，
    并用 monotonic 实测间隔；若所有域在窗口内都没有增量，再等一个窗口重测，
    仍无增量则判定粒度更粗、直接回退估算，绝不用短窗口除整周期能量。
    """
    base = _RAPL_BASE
    if not os.path.isdir(os.path.join(base, "intel-rapl:0")):
        return {"ok": False}
    paths = {
        "package": os.path.join(base, "intel-rapl:0"),
        "core": os.path.join(base, "intel-rapl:0:0"),
        "uncore": os.path.join(base, "intel-rapl:0:1"),
        "dram": os.path.join(base, "intel-rapl:0:2"),
    }

    def sample():
        out = {}
        for k, p in paths.items():
            e = _rapl_read_energy(p)
            if e is not None:
                out[k] = e
        return out

    e1 = sample()
    if not e1:
        # 区分两种"不可用"：
        #   - intel-rapl:0 目录都不存在 → 机型/内核不支持 RAPL，静默回退估算；
        #   - 目录存在但 energy_uj 一个都读不到 → 权限被拒（去 root 后 0400），
        #     前端据此显示「权限未就绪 + SSH 修复命令」提示，而非笼统的「—」。
        return {"ok": False, "permission_issue": True}
    t0 = time.monotonic()
    time.sleep(1.0)
    e2 = sample()
    dt = max(0.5, time.monotonic() - t0)

    def _watts(a, b, window):
        out = {}
        for k in ("package", "core", "uncore", "dram"):
            if k in a and k in b:
                diff = b[k] - a[k]
                if diff < 0:  # 计数器回绕
                    diff += _rapl_energy_max(paths[k])
                out[k] = diff / window / 1e6
        return out

    watts = _watts(e1, e2, dt)
    if watts and all(v == 0 for v in watts.values()):
        # 1 秒窗口内所有域都没有增量：刷新粒度更粗（部分服务器/虚拟化平台），
        # 再等一个窗口；仍无增量就放弃 RAPL（回退估算），而不是返回 0W。
        t0 = time.monotonic()
        time.sleep(1.0)
        e3 = sample()
        dt = max(0.5, time.monotonic() - t0)
        watts = _watts(e2, e3, dt)
        if all(v == 0 for v in watts.values()):
            return {"ok": False}
    watts = {k: round(v, 2) for k, v in watts.items()}
    if not watts or "package" not in watts:
        return {"ok": False}
    # 注意：package（封装）域本身已包含 core（核心/PP0）与 uncore（非核心/PP1），
    # 四者直接相加会把核心/非核心重复计入，总功耗虚高一倍以上。
    # 整机实测功耗 = CPU 封装 + 内存（DRAM 是封装外的独立域）；core/uncore 仅作分项展示。
    total = watts["package"] + watts.get("dram", 0.0)
    watts["ok"] = True
    watts["total"] = round(total, 2)
    return watts


# 单盘典型功耗：机械盘按设置值（默认 8W），固态/闪存盘固定按 2.5W 计。
# 以前所有盘都乘同一个值，全闪 NAS 的硬盘功耗会被高估数倍（issue #28）。
_SSD_TYPICAL_W = 2.5
_ROTATIONAL_CACHE = {}


def start_thread_watchdog():
    """后台线程 CPU 看门狗（issue #28）。

    每 30 秒按 /proc/self/task/<tid>/stat 统计各线程 CPU 占用；同一线程连续 3 次
    超过 80% 单核时，把线程名与调用栈打印到应用日志。只诊断、不杀线程，
    避免误伤正常的长耗时采集。没有 /proc 的平台直接跳过。
    """
    if not os.path.isdir("/proc/self/task"):
        return None

    def _read_cpu():
        out = {}
        try:
            tids = os.listdir("/proc/self/task")
        except OSError:
            return out
        for tid in tids:
            try:
                with open("/proc/self/task/%s/stat" % tid, "r") as f:
                    raw = f.read()
                # 第 14/15 字段是 utime/stime；comm 里可能有空格与括号，从最后一个 ')' 切
                fields = raw[raw.rindex(")") + 2:].split()
                out[tid] = int(fields[11]) + int(fields[12])
            except Exception:
                continue
        return out

    def _thread_name(tid):
        try:
            with open("/proc/self/task/%s/comm" % tid, "r") as f:
                return f.read().strip()
        except Exception:
            return "?"

    def _run():
        hz = float(os.sysconf("SC_CLK_TCK")) if hasattr(os, "sysconf") else 100.0
        prev, prev_t = _read_cpu(), time.monotonic()
        hot = {}
        while True:
            time.sleep(30)
            cur = _read_cpu()
            now = time.monotonic()
            dt, prev_t = now - prev_t, now
            if dt <= 0:
                prev = cur
                continue
            frames = sys._current_frames()
            for tid, tick in cur.items():
                pct = (tick - prev.get(tid, tick)) / hz / dt * 100.0
                if pct < 80.0:
                    hot.pop(tid, None)
                    continue
                hot[tid] = hot.get(tid, 0) + 1
                if hot[tid] < 3:
                    continue
                hot[tid] = 0
                frame = frames.get(int(tid))
                stack = "".join(traceback.format_stack(frame)[-8:]) if frame else "(无栈)"
                print("[fnmonitor][watchdog] 线程 %s (TID %s) 持续占用 %.0f%% CPU，栈：\n%s"
                      % (_thread_name(tid), tid, pct, stack))
                sys.stdout.flush()
            prev = cur

    t = threading.Thread(target=_run, name="fnm-watchdog", daemon=True)
    t.start()
    return t


def disk_is_ssd(name):
    """按 /sys/block/<dev>/queue/rotational 判断是否固态（0=SSD，1=HDD）。
    NVMe 一律算固态；读不到（权限/无此盘）按机械盘处理，与旧行为一致。"""
    if not name:
        return False
    if str(name).startswith("nvme"):
        return True
    cached = _ROTATIONAL_CACHE.get(name)
    if cached is not None:
        return cached
    try:
        with open("/sys/block/%s/queue/rotational" % name, "r") as f:
            ssd = f.read().strip() == "0"
    except Exception:
        return False
    _ROTATIONAL_CACHE[name] = ssd
    return ssd


# ===================== 功耗估算模型（RAPL 不可用时回退） =====================
def estimate_power(cpu_percent, disks_active, nics, tdp_w, disk_w, nic_w):
    """无硬件功耗传感器时，基于 CPU 负载 + 硬盘数 + 网卡数估算整机功耗（瓦）。
    公式：base = TDP * (cpu%/100 * 0.7 + 0.3) + disks_active * disk_w + nics * nic_w"""
    try:
        cpu_p = float(cpu_percent) if cpu_percent is not None else 0
        base = tdp_w * (cpu_p / 100.0 * 0.7 + 0.3)
        return round(base + disks_active * disk_w + nics * nic_w, 2)
    except Exception:
        return round(tdp_w * 0.3, 2)


# ===================== 硬盘休眠状态检测（不唤醒 STANDBY 硬盘） =====================
# 电源状态全局短缓存：同一次采集周期内多处复用，避免对每块盘反复 spawn smartctl
_DISK_STATE_LOCK = threading.Lock()
_DISK_STATE_CACHE = {"ts": 0.0, "states": {}}
_DISK_STATE_TTL = 8.0
_DISK_PROBE_UNAVAILABLE_TS = 0.0   # smartctl / hdparm 均不可用时长时间退避，不空跑进程
_DISK_TOOLS_CACHE = {}   # smartctl / hdparm 路径缓存（启动后不变）
# 挂载点 -> 物理盘名集合（lsblk 解析，含 LVM/dm 多层），60 秒缓存
_MOUNT_DISK_LOCK = threading.Lock()
_MOUNT_DISK_CACHE = {"ts": 0.0, "mounts": {}}
# 挂载点 -> 上次活跃时的 statvfs 结果（盘休眠期间继续展示最后一次容量，不唤醒硬盘）
_DISK_USAGE_CACHE = {}
# 盘名 -> 上次活跃时读到的温度（休眠期间展示缓存温度）
_DISK_TEMP_CACHE = {}
# 盘名 -> 上次真正读到温度的时间。SAS 盘没有 drivetemp hwmon，温度只能走
# smartctl -A 兜底：10 秒一轮采集若每轮都读，14 块盘就是每天 12 万次 smartctl，
# 既是首屏卡顿的主因，也是完全没必要的磁盘 IO。90 秒内直接复用上次读数。
_DISK_TEMP_TS = {}
_DISK_TEMP_TTL = 90.0

# 整盘设备名（排除分区 sda1 / nvme0n1p1 与 loop/dm/md 等虚拟设备）
_WHOLE_DISK_RE = re.compile(r"^(sd[a-z]+|nvme\d+n\d+|vd[a-z]+|mmcblk\d+|xvd[a-z]+)$")


def _whole_disks():
    names = []
    try:
        for name in os.listdir("/sys/block"):
            if _WHOLE_DISK_RE.match(name):
                names.append(name)
    except Exception:
        pass
    return names


# 硬盘自动检测：枚举物理盘 → 判定 SSD/HDD → 按尺寸估算 3.5/2.5 寸 → 汇总到功耗清单格式
def detect_disks_for_power():
    """返回自动检测到的硬盘功耗清单：[{type, count, watt}]，格式可直接赋给 power_disks 配置。

    判定规则：
    - NVMe / rotational=0 → ssd（2.5 W）
    - SATA/SAS HDD 按容量估算尺寸：> 4 TiB 或型号含 3.5 → hdd35（8 W），其余 → hdd25（3 W）
    - 每类去重合计数量 + 1 块的典型功耗
    """
    names = _whole_disks()
    if not names:
        return []
    # 通过 lsblk 拿型号和尺寸（一次命令搞定全部盘）
    model_map = {}
    size_map = {}
    out, rc = run_cmd(["lsblk", "-b", "-d", "-n", "-o", "NAME,SIZE,MODEL"], timeout=10)
    if rc == 0:
        for line in out.splitlines():
            parts = line.split(None, 2)
            if len(parts) < 2:
                continue
            nm = parts[0]
            try:
                size_map[nm] = int(parts[1])
            except Exception:
                pass
            if len(parts) >= 3:
                model_map[nm] = parts[2].strip()
    # 逐盘判定类型
    buckets = {}
    for nm in names:
        ssd = disk_is_ssd(nm)
        if ssd:
            kind = "ssd"
        else:
            # HDD：看容量和型号名
            size = size_map.get(nm, 0)
            model = (model_map.get(nm) or "").lower()
            is_35 = ("3.5" in model) or ("3500" in model) or ("35mm" in model) or size > 4 * 1024**4
            kind = "hdd35" if is_35 else "hdd25"
        buckets[kind] = buckets.get(kind, 0) + 1
    # 映射到配置格式
    WATT_BY_KIND = {"hdd35": 8, "hdd25": 3, "ssd": 2.5}
    DISK_KIND_LABEL = {"hdd35": "3.5 寸机械", "hdd25": "2.5 寸机械", "ssd": "固态"}
    rows = []
    for kind, cnt in sorted(buckets.items()):
        rows.append({"type": kind, "count": cnt, "watt": WATT_BY_KIND[kind]})
    return rows


def _probe_disk_power_state(name):
    """非唤醒式探测单盘电源状态。

    smartctl -n standby 优先：-n standby 使 smartctl 在盘处于 STANDBY 时直接
    退出（rc=2）而不下发任何会唤醒硬盘的 SMART 命令；hdparm -C（CHECK POWER
    MODE，只查询状态不改变电源状态）仅在没有 smartctl 时作为兜底。
    返回 "standby" | "active/idle" | "unknown"。
    """
    global _DISK_PROBE_UNAVAILABLE_TS
    # smartctl / hdparm 路径在一次启动内不会变：每盘每轮都 shutil.which()
    # 是冗余系统调用（14 盘 × 2 次 = 28 次/轮），缓存一次即可
    if "SMARTCTL" not in _DISK_TOOLS_CACHE:
        _DISK_TOOLS_CACHE["SMARTCTL"] = shutil.which("smartctl")
        _DISK_TOOLS_CACHE["HDPARM"] = shutil.which("hdparm")
    smartctl_bin = _DISK_TOOLS_CACHE.get("SMARTCTL")
    hdparm_bin = _DISK_TOOLS_CACHE.get("HDPARM")
    dev = "/dev/" + name
    if smartctl_bin:
        out, rc = run_cmd([smartctl_bin, "-n", "standby", "-i", dev], timeout=4)
        up = (out or "").upper()
        # 打开设备失败（非 root 权限不足 / 设备不存在）返回的错误文本不含电源状态，
        # 不能当成休眠，也不能因此回退 hdparm（issue #69）。
        open_err = bool(re.search(
            r"OPEN DEVICE.*FAILED|PERMISSION DENIED|OPERATION NOT PERMITTED|"
            r"NO SUCH (?:FILE|DEVICE)|DEVICE NOT FOUND", up))
        if not open_err and (
                ("STANDBY" in up or "SLEEP" in up)
                and (rc == 2 or "IN STANDBY MODE" in up or "DEVICE IS IN STANDBY" in up
                     or "DEVICE IS IN SLEEP" in up)):
            return "standby"
        # 输出明确给出活动状态即判定 active/idle（部分 USB 桥会附带非 0 退出码警告，
        # 旧逻辑要求 rc==0 会漏判并掉进 hdparm 误报 standby）。
        if not open_err and ("ACTIVE" in up or "IDLE" in up):
            return "active/idle"
        if rc == 0 and not open_err and ("MODEL" in up or "SERIAL" in up):
            return "active/idle"
        # smartctl 存在但读取失败：电源状态未知，绝不交给 hdparm 猜——
        # 部分 USB 硬盘盒对 hdparm -C 会误报 "drive state is: standby"（issue #69）。
        return "unknown"
    if hdparm_bin:
        out, rc = run_cmd([hdparm_bin, "-C", dev], timeout=3)
        low = (out or "").lower()
        # USB 桥 SG_IO / sense data 异常时 hdparm 也会输出 standby，不能采信
        if "sg_io" in low or "bad/missing sense data" in low or "failed" in low:
            return "unknown"
        if rc == 0 and ("drive state is:  standby" in low or "drive state is: standby" in low
                        or "drive state is:  sleeping" in low or "drive state is: sleeping" in low):
            return "standby"
        if rc == 0 and ("drive state is:  active" in low or "drive state is: active" in low
                        or "drive state is:  idle" in low or "drive state is: idle" in low):
            return "active/idle"
    return "unknown"


_DISK_PROBE_LOCK = threading.Lock()   # 串行化探测，避免多个请求线程同时对每块盘跑 smartctl（惊群）


def _disk_state_ttl():
    """缓存有效期与采集间隔对齐：采集线程每个 tick 强制刷新一次（force=True），
    请求线程在两个 tick 之间只读缓存，每块盘每个采集周期只探测一次。"""
    try:
        iv = float(RUNTIME.get("interval") or 10)
    except Exception:
        iv = 10.0
    return max(_DISK_STATE_TTL, iv * 2 + 2)


def disk_power_states(force=False):
    """返回 {盘名: standby / active/idle / unknown}，缓存见 _disk_state_ttl()。

    检测只使用 CHECK POWER MODE 类非唤醒命令；smartctl 与 hdparm 都不存在时
    5 分钟退避（此时返回 unknown，调用方按“非休眠”处理，保持旧行为）。"""
    global _DISK_PROBE_UNAVAILABLE_TS
    now = time.time()
    ttl = _disk_state_ttl()
    with _DISK_STATE_LOCK:
        if not force and _DISK_STATE_CACHE["ts"] and now - _DISK_STATE_CACHE["ts"] <= ttl:
            return dict(_DISK_STATE_CACHE["states"])
    with _DISK_PROBE_LOCK:
        # 等锁期间可能已有其他线程刚完成探测：直接复用（force 时只复用 1 秒内的结果）
        with _DISK_STATE_LOCK:
            age = time.time() - _DISK_STATE_CACHE["ts"] if _DISK_STATE_CACHE["ts"] else 1e9
            if age <= (1.0 if force else ttl):
                return dict(_DISK_STATE_CACHE["states"])
        return _probe_all_disk_states(now)


def _probe_all_disk_states(now):
    global _DISK_PROBE_UNAVAILABLE_TS
    states = {}
    if is_linux() and now - _DISK_PROBE_UNAVAILABLE_TS > 300:
        names = _whole_disks()
        if len(names) <= 1:
            # 单盘直接串行，不必起线程池
            for name in names:
                states[name] = _probe_disk_power_state(name)
        else:
            # 多盘并发探测：串行 fork N 个子进程在 14 盘配置下要 3~6s，
            # 并发后总时长 ≈ 单盘耗时（4s 超时上限）而不是 N 倍
            from concurrent.futures import ThreadPoolExecutor
            try:
                with ThreadPoolExecutor(max_workers=min(8, max(2, len(names)))) as pool:
                    for name, result in zip(names, pool.map(_probe_disk_power_state, names)):
                        states[name] = result
            except Exception:
                # 线程池失败退回串行兜底
                for name in names:
                    states.setdefault(name, _probe_disk_power_state(name))
        if states and all(v == "unknown" for v in states.values()) \
                and not _DISK_TOOLS_CACHE.get("SMARTCTL") and not _DISK_TOOLS_CACHE.get("HDPARM"):
            _DISK_PROBE_UNAVAILABLE_TS = now
    with _DISK_STATE_LOCK:
        _DISK_STATE_CACHE["states"] = states
        _DISK_STATE_CACHE["ts"] = now
    return dict(states)


def _mount_disk_map():
    """返回 {挂载点: set(物理盘名)}。

    直挂分区（/dev/sdb1、/dev/nvme0n1p1）由设备名直接归并；LVM / device-mapper
    等多层结构由 lsblk 设备树递归把挂载点归到顶层物理盘（lsblk 只读 sysfs，
    不会唤醒休眠硬盘）。60 秒缓存。"""
    now = time.time()
    with _MOUNT_DISK_LOCK:
        if _MOUNT_DISK_CACHE["ts"] and now - _MOUNT_DISK_CACHE["ts"] <= 60:
            return {k: set(v) for k, v in _MOUNT_DISK_CACHE["mounts"].items()}
    result = {}

    def _add(mp, disk):
        if mp and disk:
            result.setdefault(mp, set()).add(disk)

    # 1) /proc/mounts 直挂分区
    for m in read_mounts():
        dev = os.path.basename(m["device"] or "")
        mm = re.match(r"^(sd[a-z]+)\d*$", dev) \
            or re.match(r"^(nvme\d+n\d+)(p\d+)?$", dev) \
            or re.match(r"^(vd[a-z]+|xvd[a-z]+)\d*$", dev)
        if mm:
            _add(m["mount"], mm.group(1))
    # 2) lsblk 设备树（覆盖 LVM / dm-* / 多层分区挂载）
    try:
        out, rc = run_cmd(
            ["lsblk", "-b", "-J", "-o", "NAME,MOUNTPOINT,TYPE"], timeout=10)
        if rc == 0 and out.strip():
            data = json.loads(out)

            def _collect(blk, root, acc):
                if blk.get("mountpoint"):
                    acc.append(blk["mountpoint"])
                for ch in blk.get("children", []) or []:
                    _collect(ch, root, acc)

            for blk in data.get("blockdevices", []) or []:
                root = blk.get("name") or ""
                if not _WHOLE_DISK_RE.match(root):
                    continue
                mps = []
                _collect(blk, root, mps)
                for mp in mps:
                    _add(mp, root)
    except Exception:
        pass
    with _MOUNT_DISK_LOCK:
        _MOUNT_DISK_CACHE["mounts"] = {k: list(v) for k, v in result.items()}
        _MOUNT_DISK_CACHE["ts"] = now
    return result


def mount_on_standby(mountpoint, states=None):
    """该挂载点是否位于已休眠的物理硬盘上。保护开关关闭 / 状态未知时返回 False。"""
    if not RUNTIME.get("standby_protect", True) or not is_linux():
        return False
    states = states if states is not None else disk_power_states()
    disks = _mount_disk_map().get(mountpoint)
    return bool(disks) and any(states.get(d) == "standby" for d in disks)


def path_on_standby(path, states=None):
    """某文件路径（如数据目录）是否落在休眠硬盘上：取最长挂载点前缀匹配。"""
    if not RUNTIME.get("standby_protect", True) or not is_linux() or not path:
        return False
    states = states if states is not None else disk_power_states()
    mp_map = _mount_disk_map()
    best = ""
    for mp in mp_map:
        if (path == mp or path.startswith(mp.rstrip("/") + "/")) and len(mp) > len(best):
            best = mp
    return bool(best) and any(states.get(d) == "standby" for d in mp_map[best])


def read_disk_standby_states():
    """读取各物理硬盘的休眠状态。返回 [{name, state}]。
    state: active/idle | standby | unknown（全程使用非唤醒命令）"""
    if not is_linux():
        return []
    states = disk_power_states()
    return [{"name": n, "state": states.get(n, "unknown")} for n in _whole_disks()]


# ===================== Docker NetIO 解析 =====================
_NETIO_RE = re.compile(r"^\s*([0-9]*\.?[0-9]+(?:[eE][+-]?\d+)?)\s*([kKmMgGtTpP]?)(i?)[bB]\s*$")


def _docker_size_bytes(v):
    """docker stats 的大小文本 → 字节。docker 用 go-units HumanSize（十进制 kB/MB/GB，
    基数 1000）；podman 等可能输出二进制 KiB/MiB（基数 1024）。无法解析返回 None。"""
    m = _NETIO_RE.match(v or "")
    if not m:
        return None
    base = 1024 if m.group(3) else 1000
    exp = " KMGTP".index(m.group(2).upper()) if m.group(2) else 0
    try:
        return int(float(m.group(1)) * base ** exp)
    except Exception:
        return None


def parse_docker_netio(s):
    """解析 docker stats 的 NetIO 字段（如 '145kB / 1.21MB'）→ (in_bytes, out_bytes) int。

    2.18.0 前按 1024 进制且只认大写 KB，docker 实际输出的小写 kB 会被解析成 0。"""
    if not s or "/" not in s:
        return (0, 0)
    parts = s.split("/")
    if len(parts) != 2:
        return (0, 0)
    a, b = _docker_size_bytes(parts[0]), _docker_size_bytes(parts[1])
    return (a or 0, b or 0)


def _proc_netns_bytes(pid, cid, proc_root="/proc"):
    """容器网络命名空间的精确累计字节（rx, tx），读 /proc/<pid>/net/dev（排除 lo）。

    docker stats 的 NetIO 只有 3 位有效数字（如 1.21GB，分辨率 10MB），相邻两次差分
    得到的速率会严重量化；这里直接读内核计数器。安全校验：
      * /proc/<pid>/cgroup 必须包含完整容器 ID（PID 命名空间不同或 PID 被复用时拒绝）；
      * 与本进程同一网络命名空间（host 网络模式）时返回 None，避免把宿主机总流量算给容器。
    任何一步失败返回 None，由调用方回退 docker stats。只读 procfs，不触碰块设备。"""
    try:
        pid = int(pid)
        if pid <= 0 or not cid or len(cid) < 12:
            return None
        base = os.path.join(proc_root, str(pid))
        with open(os.path.join(base, "cgroup"), "r", errors="ignore") as f:
            if cid not in f.read():
                return None
        try:
            if os.readlink(os.path.join(base, "ns", "net")) == os.readlink(os.path.join(proc_root, "self", "ns", "net")):
                return None
        except OSError:
            return None
        rx = tx = 0
        with open(os.path.join(base, "net", "dev"), "r", errors="ignore") as f:
            for line in f.readlines()[2:]:
                if ":" not in line:
                    continue
                name, data = line.split(":", 1)
                if name.strip() == "lo":
                    continue
                cols = data.split()
                if len(cols) >= 9:
                    rx += int(cols[0])
                    tx += int(cols[8])
        return (rx, tx)
    except Exception:
        return None


def container_net_rates(prev, containers, now):
    """容器实时网速：相邻两次采样的累计字节差分 / 时间差 → rx_rate / tx_rate（B/s）。

    prev：{容器ID: (ts, in, out, src)}，返回新的 prev。首次采样、计数器回退（容器重启）、
    计数来源切换（精确 ↔ docker stats）或非运行状态时速率为 None，绝不编造数值。"""
    nxt = {}
    for c in containers:
        c.setdefault("rx_rate", None)
        c.setdefault("tx_rate", None)
        cid = c.get("id")
        if c.get("state") != "running" or c.get("net_src") not in ("proc", "stats"):
            continue
        cur = (now, c.get("net_in_bytes") or 0, c.get("net_out_bytes") or 0, c.get("net_src"))
        nxt[cid] = cur
        p = (prev or {}).get(cid)
        if not p or p[3] != cur[3]:
            continue
        dt = cur[0] - p[0]
        di, do = cur[1] - p[1], cur[2] - p[2]
        if dt <= 0.5 or di < 0 or do < 0:
            continue
        c["rx_rate"] = round(di / dt, 1)
        c["tx_rate"] = round(do / dt, 1)
        c["rate_window"] = round(dt, 1)
    return nxt


# ===================== GPU 实时监控（网络主流硬件监控面板功能） =====================
_GPU_IDENT_CACHE = {"ts": 0.0, "list": None}


def _gpu_ident_list():
    """lspci 识别显卡设备（硬件列表运行期不变：缓存 1 小时，避免每 10 秒跑一次 lspci）。"""
    now = time.time()
    if _GPU_IDENT_CACHE["list"] is not None and now - _GPU_IDENT_CACHE["ts"] < 3600:
        return [dict(x) for x in _GPU_IDENT_CACHE["list"]]
    idents = _gpu_ident_list_uncached()
    _GPU_IDENT_CACHE.update(ts=now, list=[dict(x) for x in idents])
    return idents


def _gpu_ident_list_uncached():
    idents = []
    out, rc = run_cmd(["lspci", "-nn"], timeout=10)
    if rc != 0:
        return idents
    # AMD APU 核显关键词（Raven Ridge / Picasso / Renoir / Cezanne / Lucienne / Stoney / Carrizo / Bristol / Godavari）
    _AMD_APU_KWS = ("raven ridge", "picasso", "renoir", "cezanne", "lucienne",
                    "stoney ridge", "carrizo", "bristol ridge", "godavari")
    for line in out.splitlines():
        low = line.lower()
        if "vga" not in low and "3d controller" not in low and "display controller" not in low:
            continue
        vendor = ""
        m = re.search(r"\[([0-9a-f]{4}):([0-9a-f]{4})\]", line)
        if m:
            vendor = m.group(1).lower()
        parts = line.split(None, 1)
        pci = parts[0] if parts else ""
        rest = parts[1] if len(parts) > 1 else line
        # 去掉 class 描述 + class id 前缀（如 "Display controller [0380]: "），再去掉 vendor:device [xxxx:xxxx]
        name = re.sub(r"^.*?:\s*", "", rest, count=1)
        name = re.sub(r"\s*\[[0-9a-f]{4}:[0-9a-f]{4}\]", "", name).strip()
        # type 判断：核显 vs 独显
        nlow = name.lower()
        if vendor == "10de":
            gtype = "nvidia"
        elif vendor == "1002":
            # AMD：仅名字包含 APU 代号才判为核显；其余（包括 Display controller class）均视作独显
            is_apu = any(k in nlow for k in _AMD_APU_KWS)
            gtype = "igpu" if is_apu else "amd"
        elif vendor == "8086":
            # Intel：Arc / Discrete / DG2 → 独显（intel_dgpu），其余核显
            gtype = "intel_dgpu" if any(k in nlow for k in ("arc", "discrete", "dg2", "xe-hpg")) else "igpu"
        else:
            gtype = "other"
        idents.append({"vendor": vendor, "type": gtype, "name": name, "pci": pci,
                       "name_full": name, "name_arch": ""})
    return idents


def _gpu_temp_from_sysfs_live(pci):
    """AMD / 部分独显：从 /sys/class/drm 读 GPU 温度。"""
    try:
        base = (pci or "").strip()
        for name in os.listdir("/sys/class/drm"):
            if not re.match(r"^card\d+$", name):
                continue
            devdir = os.path.join("/sys/class/drm", name, "device")
            uevent = os.path.join(devdir, "uevent")
            if not os.path.exists(uevent):
                continue
            data = open(uevent).read()
            mm = re.search(r"PCI_SLOT_NAME=(\S+)", data)
            if not mm:
                continue
            dev = mm.group(1)
            if base and not (base == dev or dev.endswith(base) or base.endswith(dev)):
                continue
            hw = os.path.join(devdir, "hwmon")
            if os.path.isdir(hw):
                for h in os.listdir(hw):
                    hpath = os.path.join(hw, h)
                    for i in range(1, 5):
                        p = os.path.join(hpath, "temp%d_input" % i)
                        if os.path.exists(p):
                            t = int(open(p).read().strip()) / 1000.0
                            if -50 < t < 150:
                                return t
            return None
    except Exception:
        return None
    return None


def _amd_gpu_busy(pci):
    """AMD GPU 利用率：/sys/class/drm/cardN/device/gpu_busy_percent。"""
    try:
        base = (pci or "").strip()
        for name in os.listdir("/sys/class/drm"):
            if not re.match(r"^card\d+$", name):
                continue
            devdir = os.path.join("/sys/class/drm", name, "device")
            uevent = os.path.join(devdir, "uevent")
            if not os.path.exists(uevent):
                continue
            data = open(uevent).read()
            mm = re.search(r"PCI_SLOT_NAME=(\S+)", data)
            if not mm:
                continue
            dev = mm.group(1)
            if base and not (base == dev or dev.endswith(base) or base.endswith(dev)):
                continue
            p = os.path.join(devdir, "gpu_busy_percent")
            if os.path.exists(p):
                return float(open(p).read().strip())
            return None
    except Exception:
        return None
    return None


# ===================== Intel 核显占用（i915 PMU / RC6，原理同 intel_gpu_top，纯标准库） =====================
# intel_gpu_top 的做法：通过 perf_event_open 打开 i915 PMU 的各引擎 busy 计数器（单位 ns，
# 引擎忙碌时累加），两次读数之差 / 墙钟时间 = 引擎占用率。这里用 ctypes 直接发起同一个
# 系统调用（不依赖 intel-gpu-tools）。读不到 PMU（xe 驱动 / 无权限 / 非 x86）时回退到
# RC6 驻留时间：GPU 不在 RC6 省电态的时间占比 ≈ 活跃度（只是估算，不区分引擎）。
_PERF_SYSCALL_NR = {"x86_64": 298, "amd64": 298, "i386": 336, "i686": 336,
                    "aarch64": 241, "arm64": 241, "armv7l": 364, "armv6l": 364,
                    "riscv64": 241, "loongarch64": 241}
_I915_ENGINE_RE = re.compile(r"^(rcs|bcs|vcs|vecs|ccs)(\d+)-busy$")
_I915_ENGINE_KEY = {"rcs": "render", "bcs": "blitter", "vcs": "video", "vecs": "video_enhance", "ccs": "compute"}
_I915_FREQ_EVENTS = {"act": ("actual-frequency", "gt0-actual-frequency"),
                     "req": ("requested-frequency", "gt0-requested-frequency")}


def _parse_pmu_config(text):
    """PMU 事件描述（如 'config=0x1000002'）→ config 整数；i915 只用 config= 形式。"""
    m = re.search(r"(?:^|,)\s*config=(0x[0-9a-fA-F]+|\d+)\s*(?:,|$)", (text or "").strip())
    return int(m.group(1), 0) if m else None


def _first_cpu(mask):
    """cpumask 文本（'0' / '0-3' / '0,2'）→ 第一个 CPU 编号。"""
    m = re.match(r"\s*(\d+)", mask or "")
    return int(m.group(1)) if m else 0


def _pci_tag(pci):
    """lspci 的 '00:02.0' → '00_02.0'（PMU 目录名 i915_0000_00_02.0 的后缀）。"""
    return (pci or "").strip().replace(":", "_")


class _PerfOpener:
    """perf_event_open(attr, pid=-1, cpu, group_fd=-1, flags=0) 的 ctypes 封装（只读计数）。"""

    def __init__(self, machine=None):
        import platform
        self.machine = (machine or platform.machine() or "").lower()
        self.nr = _PERF_SYSCALL_NR.get(self.machine)
        self._libc = None

    def __call__(self, ptype, config, cpu):
        import ctypes
        import errno as _errno
        if not self.nr or not is_linux():
            raise OSError(_errno.ENOSYS, "perf_event_open 不支持该平台（%s）" % (self.machine or "?"))
        if self._libc is None:
            self._libc = ctypes.CDLL(None, use_errno=True)
            self._libc.syscall.restype = ctypes.c_long
        # struct perf_event_attr（PERF_ATTR_SIZE_VER0 = 64 字节）：type, size, config, sample_period,
        # sample_type, read_format(0 → read 返回单个 u64), flags(0 → 立即计数), wakeup, bp_type, config1
        import struct as _struct
        buf = ctypes.create_string_buffer(_struct.pack("=IIQQQQQIIQ", int(ptype), 64, int(config), 0, 0, 0, 0, 0, 0, 0), 64)
        fd = self._libc.syscall(ctypes.c_long(self.nr), buf, ctypes.c_int(-1), ctypes.c_int(int(cpu)),
                                ctypes.c_int(-1), ctypes.c_ulong(0))
        if fd < 0:
            e = ctypes.get_errno()
            raise OSError(e, os.strerror(e))
        return int(fd)


def _perf_read(fd):
    import struct as _struct
    data = os.read(fd, 8)
    if len(data) != 8:
        raise OSError(5, "short read")
    return _struct.unpack("=Q", data)[0]


class IntelGpuPmu:
    """i915 PMU 引擎占用采样器（线程安全，惰性初始化，失败后退避重试，进程退出时关闭 fd）。

    sysfs / opener / reader / closer / clock 均可注入，便于用夹具目录与假计数器测试。"""
    RETRY_S = 300.0       # 初始化失败后的重试间隔（不刷日志、不空转）
    REREAD_RETRY_S = 30.0  # 读数失败（如 GPU 复位）后多久重新初始化

    def __init__(self, sysfs="/sys", opener=None, reader=None, closer=None, clock=None, paranoid_path=None):
        self.sysfs = sysfs
        self.opener = opener or _PerfOpener()
        self.reader = reader or _perf_read
        self.closer = closer or os.close
        self.clock = clock or time.monotonic
        self.paranoid_path = paranoid_path or "/proc/sys/kernel/perf_event_paranoid"
        self._lock = threading.Lock()
        self._fds = {}            # 事件名 → fd
        self._events = {}         # 事件名 → (类别键, 实例号) 或 ('freq', 'act'/'req')
        self._prev = None
        self._last = None
        self._next_init = 0.0
        self._diag = {"initialized": False}

    def _pmu_dir(self, pci):
        base = os.path.join(self.sysfs, "bus", "event_source", "devices")
        try:
            names = sorted(n for n in os.listdir(base) if n == "i915" or n.startswith("i915_"))
        except OSError:
            names = []
        self._diag["pmu_candidates"] = names
        tag = _pci_tag(pci)
        for n in names:
            if tag and n.startswith("i915_") and n.endswith(tag):
                return os.path.join(base, n)
        if "i915" in names:
            return os.path.join(base, "i915")
        return os.path.join(base, names[0]) if names else None

    def _close(self):
        for fd in self._fds.values():
            try:
                self.closer(fd)
            except Exception:
                pass
        self._fds = {}
        self._prev = None

    def _init(self, pci):
        self._close()
        d = {"initialized": True, "pmu_dir": None, "events": {}, "open": {}, "error": None,
             "perf_event_paranoid": (read_text(self.paranoid_path) or "").strip() or None,
             "machine": getattr(self.opener, "machine", None), "syscall_nr": getattr(self.opener, "nr", None)}
        self._diag = d
        pdir = self._pmu_dir(pci)
        d["pmu_candidates"] = self._diag.get("pmu_candidates", [])
        if not pdir:
            d["error"] = "未找到 i915 PMU（/sys/bus/event_source/devices/i915*）"
            return
        d["pmu_dir"] = pdir
        try:
            ptype = int((read_text(os.path.join(pdir, "type")) or "").strip())
        except ValueError:
            d["error"] = "PMU type 不可读"
            return
        d["type"] = ptype
        mask = (read_text(os.path.join(pdir, "cpumask")) or "").strip()
        d["cpumask"] = mask or None
        cpu = _first_cpu(mask)
        evdir = os.path.join(pdir, "events")
        try:
            names = sorted(n for n in os.listdir(evdir) if "." not in n)
        except OSError:
            d["error"] = "PMU events 目录不可读"
            return
        wanted = {}
        for n in names:
            m = _I915_ENGINE_RE.match(n)
            if m:
                wanted[n] = (_I915_ENGINE_KEY[m.group(1)], int(m.group(2)))
        for k, cands in _I915_FREQ_EVENTS.items():
            for c in cands:
                if c in names:
                    wanted[c] = ("freq", k)
                    break
        d["events_all"] = len(names)
        for n, meaning in sorted(wanted.items()):
            cfg = _parse_pmu_config(read_text(os.path.join(evdir, n)))
            unit = (read_text(os.path.join(evdir, n + ".unit")) or "").strip() or None
            d["events"][n] = {"config": hex(cfg) if cfg is not None else None, "unit": unit}
            if cfg is None:
                d["open"][n] = {"ok": False, "error": "config 无法解析"}
                continue
            try:
                fd = self.opener(ptype, cfg, cpu)
                self._fds[n] = fd
                self._events[n] = meaning
                d["open"][n] = {"ok": True}
            except OSError as e:
                d["open"][n] = {"ok": False, "errno": e.errno, "strerror": e.strerror or str(e)}
            except Exception as e:   # ctypes 不可用等
                d["open"][n] = {"ok": False, "error": str(e)[:200]}
        if not any(m[0] != "freq" for n, m in self._events.items() if n in self._fds):
            d["error"] = d["error"] or "引擎 busy 事件均未能打开（见 open）"
            self._close()

    def sample(self, pci=None):
        """返回 {'engines', 'util', 'freq_act', 'freq_req'}；首次采样返回 {'warming': True}；
        PMU 不可用返回 None。不阻塞：只做 read()。"""
        with self._lock:
            now = self.clock()
            if not self._fds:
                if now < self._next_init:
                    return None
                self._init(pci)
                if not self._fds:
                    self._next_init = now + self.RETRY_S
                    return None
            try:
                vals = {n: int(self.reader(fd)) for n, fd in self._fds.items()}
            except Exception as e:
                self._diag["error"] = "读取计数器失败：%s" % (str(e)[:200],)
                self._close()
                self._next_init = now + self.REREAD_RETRY_S
                return None
            prev, self._prev = self._prev, (now, vals)
            self._diag["last_raw"] = {"t": round(now, 3), "values": vals}
            if not prev:
                return {"warming": True}
            dt = now - prev[0]
            if dt < 0.2:
                return self._last or {"warming": True}
            engines, freq = {}, {}
            for n, v in vals.items():
                if n not in prev[1]:
                    continue
                dv = v - prev[1][n]
                if dv < 0:                       # 计数器回绕 / GPU 复位：以本次为新基线
                    self._last = {"warming": True}
                    return self._last
                kind, sub = self._events[n]
                if kind == "freq":
                    freq[sub] = dv / dt          # MHz·s 累计 → MHz
                else:
                    pct = max(0.0, min(100.0, dv / (dt * 1e9) * 100.0))
                    engines[kind] = max(engines.get(kind, 0.0), pct)   # 同类多实例（vcs0/vcs1）取最忙的
            engines = {k: round(v, 1) for k, v in engines.items()}
            self._last = {"engines": engines, "util": max(engines.values()) if engines else None,
                          "freq_act": round(freq["act"]) if "act" in freq else None,
                          "freq_req": round(freq["req"]) if "req" in freq else None}
            return self._last

    def diag(self):
        with self._lock:
            return json.loads(json.dumps(self._diag))

    def close(self):
        with self._lock:
            self._close()


def _drm_cards(sysfs="/sys"):
    """[(card 路径, PCI 地址, 驱动名)]（只读 sysfs 链接，不访问设备）。"""
    out = []
    base = os.path.join(sysfs, "class", "drm")
    try:
        names = sorted(n for n in os.listdir(base) if re.match(r"^card\d+$", n))
    except OSError:
        return out
    for n in names:
        p = os.path.join(base, n)
        try:
            pci = os.path.basename(os.path.realpath(os.path.join(p, "device")))
        except Exception:
            pci = ""
        try:
            drv = os.path.basename(os.readlink(os.path.join(p, "device", "driver")))
        except OSError:
            drv = None
        out.append((p, pci, drv))
    return out


def _card_for(pci, sysfs="/sys"):
    cards = _drm_cards(sysfs)
    tag = (pci or "").strip()
    for c in cards:
        if tag and c[1].endswith(tag):
            return c
    for c in cards:
        if c[2] in ("i915", "xe"):
            return c
    return None


class GpuIdleResidency:
    """RC6（i915）/ gtidle（xe）驻留时间 → 活跃度估算：100 − Δ空闲 ms / Δ墙钟 ms × 100。"""
    PATHS = ("gt/gt0/rc6_residency_ms", "power/rc6_residency_ms",
             "device/tile0/gt0/gtidle/idle_residency_ms")

    def __init__(self, sysfs="/sys", clock=None):
        self.sysfs = sysfs
        self.clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._prev = None
        self.path = None

    def _find(self, pci):
        c = _card_for(pci, self.sysfs)
        if not c:
            return None
        for rel in self.PATHS:
            p = os.path.join(c[0], rel)
            if os.path.exists(p):
                return p
        return None

    def sample(self, pci=None):
        with self._lock:
            if not self.path:
                self.path = self._find(pci)
                if not self.path:
                    return None
            t = read_text(self.path).strip()
            v = int(t) if t.isdigit() else None
            now = self.clock()
            if v is None:
                self.path = None
                self._prev = None
                return None
            prev, self._prev = self._prev, (now, v)
            if not prev or now - prev[0] < 0.2:
                return {"warming": True}
            dv = v - prev[1]
            if dv < 0:                            # 32 位计数回绕：重新取基线
                return {"warming": True}
            idle = dv / ((now - prev[0]) * 1000.0) * 100.0
            return {"util": round(max(0.0, min(100.0, 100.0 - idle)), 1)}


def _intel_gpu_freq(pci, sysfs="/sys"):
    """核显当前频率 MHz（sysfs；优先实际频率 act，其次 cur）。"""
    c = _card_for(pci, sysfs)
    if not c:
        return None
    for rel in ("gt_act_freq_mhz", "gt/gt0/rps_act_freq_mhz", "device/tile0/gt0/freq0/act_freq",
                "gt_cur_freq_mhz", "gt/gt0/rps_cur_freq_mhz", "device/tile0/gt0/freq0/cur_freq"):
        v = read_int_file(os.path.join(c[0], rel))
        if v:
            return v
    return None


_INTEL_SAMPLERS = {}           # pci → (IntelGpuPmu, GpuIdleResidency)
_INTEL_SAMPLERS_LOCK = threading.Lock()


def _intel_samplers(pci):
    with _INTEL_SAMPLERS_LOCK:
        s = _INTEL_SAMPLERS.get(pci)
        if s is None:
            s = _INTEL_SAMPLERS[pci] = (IntelGpuPmu(), GpuIdleResidency())
        return s


def _close_intel_samplers():
    with _INTEL_SAMPLERS_LOCK:
        for pmu, _ in _INTEL_SAMPLERS.values():
            try:
                pmu.close()
            except Exception:
                pass


import atexit as _atexit
_atexit.register(_close_intel_samplers)


def intel_gpu_usage(pci, pmu=None, idle=None, sysfs="/sys"):
    """Intel 核显占用：PMU 引擎占用优先，否则 RC6 活跃度估算，都不可用返回 util=None。"""
    if pmu is None or idle is None:
        pmu, idle = _intel_samplers(pci)
    out = {"util": None, "util_source": None, "engines": None, "freq_mhz": None, "freq_req_mhz": None,
           "warming": False}
    r = pmu.sample(pci)
    if r is not None:
        out["util_source"] = "pmu"
        if r.get("warming"):
            out["warming"] = True
        else:
            out["engines"] = r.get("engines") or None
            out["util"] = r.get("util")
            out["freq_mhz"] = r.get("freq_act")
            out["freq_req_mhz"] = r.get("freq_req")
    else:
        q = idle.sample(pci)
        if q is not None:
            out["util_source"] = "rc6"
            out["warming"] = bool(q.get("warming"))
            out["util"] = q.get("util")
    if out["freq_mhz"] is None:
        out["freq_mhz"] = _intel_gpu_freq(pci, sysfs)
    return out


def intel_gpu_diag(pci=None, sysfs="/sys", pmu=None, idle=None):
    """/api/gpu?diag=1：核显读数诊断（PMU / RC6 / 驱动 / 内核），不含任何机密信息。"""
    if pmu is None or idle is None:
        pmu, idle = _intel_samplers(pci)
    try:
        rel = os.uname().release
    except Exception:
        rel = None
    try:
        sources = sorted(os.listdir(os.path.join(sysfs, "bus", "event_source", "devices")))
    except OSError:
        sources = []
    return {
        "kernel": rel,
        "pci": pci,
        "event_sources": sources[:64],
        "perf_event_paranoid": (read_text("/proc/sys/kernel/perf_event_paranoid") or "").strip() or None,
        "perf_syscall": {"machine": getattr(pmu.opener, "machine", None), "nr": getattr(pmu.opener, "nr", None)},
        "drm_cards": [{"card": os.path.basename(c[0]), "pci": c[1], "driver": c[2]} for c in _drm_cards(sysfs)],
        "pmu": pmu.diag(),
        "rc6_path": idle.path,
        "freq_mhz_sysfs": _intel_gpu_freq(pci, sysfs),
    }


def collect_gpu():
    """GPU 实时监控：温度 / 利用率 / 显存 / 频率 / 功耗（NVIDIA nvidia-smi / AMD sysfs / Intel 核显）。

    功耗读取策略：
    - NVIDIA：nvidia-smi --query-gpu=power.draw（W），有 NVML 的机器原生支持
    - AMD（amdgpu）：hwmon sysfs 的 power*_input（µW → W，取首个有效值）
    - Intel 核显：暂无（核显与 CPU 共用 RAPL package 域，分离不了）
    """
    res = []
    for g in _gpu_ident_list():
        temp = None
        util = None
        util_avail = False
        util_proxy = False
        freq_mhz = None
        power_w = None
        mem_used = None
        mem_total = None
        mem_pct = None
        extra = {"util_source": None, "engines": None}
        try:
            if g["vendor"] == "10de":  # NVIDIA
                s, _ = run_cmd(["nvidia-smi",
                                "--query-gpu=utilization.gpu,utilization.memory,temperature.gpu,memory.used,memory.total,power.draw",
                                "--format=csv,noheader,nounits"], 3)
                parts = [x.strip() for x in s.split(",")]
                if len(parts) >= 5:
                    try:
                        util = float(parts[0])
                        util_avail = True
                    except Exception:
                        pass
                    try:
                        temp = float(parts[2])
                    except Exception:
                        pass
                    try:
                        mem_used = int(parts[3]) * 1024 * 1024
                        mem_total = int(parts[4]) * 1024 * 1024
                        if mem_total > 0:
                            mem_pct = round(mem_used / mem_total * 100, 1)
                    except Exception:
                        pass
                    # 第 6 列：power.draw（W）— 有些驱动/老卡不支持，跳过即可
                    if len(parts) >= 6:
                        try:
                            v = (parts[5] or "").strip().strip("[]")
                            # nvidia-smi 在值不可读时会返回 "N/A" / "[N/A]"
                            if v and v.lower() not in ("n/a", "not supported"):
                                power_w = float(v)
                        except Exception:
                            pass
            elif g["vendor"] == "1002":  # AMD
                b = _amd_gpu_busy(g["pci"])
                if b is not None:
                    util = b
                    util_avail = True
                t = _gpu_temp_from_sysfs_live(g["pci"])
                if t is not None:
                    temp = t
                # AMDGPU VRAM + 功耗（hwmon power*_input，µW → W）
                try:
                    base = (g["pci"] or "").strip()
                    for name in os.listdir("/sys/class/drm"):
                        if not re.match(r"^card\d+$", name):
                            continue
                        devdir = os.path.join("/sys/class/drm", name, "device")
                        uevent_path = os.path.join(devdir, "uevent")
                        if not os.path.exists(uevent_path):
                            continue
                        # with 显式关闭句柄：原来裸 open() 靠外层大 except 兜底，
                        # 正常路径不关闭，每轮 GPU 采集泄漏 fd（NAS 上长期跑会耗光文件句柄）
                        with open(uevent_path) as fh:
                            data = fh.read()
                        mm = re.search(r"PCI_SLOT_NAME=(\S+)", data)
                        if not mm:
                            continue
                        dev = mm.group(1)
                        if base and not (base == dev or dev.endswith(base) or base.endswith(dev)):
                            continue
                        used_path = os.path.join(devdir, "mem_info_vram_used")
                        total_path = os.path.join(devdir, "mem_info_vram_total")
                        if os.path.exists(used_path) and os.path.exists(total_path):
                            with open(used_path) as fh:
                                mem_used = int(fh.read().strip())
                            with open(total_path) as fh:
                                mem_total = int(fh.read().strip())
                            if mem_total > 0:
                                mem_pct = round(mem_used / mem_total * 100, 1)
                        # hwmon 功耗：遍历该设备下所有 hwmon，读 power*_input / power*_average
                        hwmon_dir = os.path.join(devdir, "hwmon")
                        if os.path.isdir(hwmon_dir) and power_w is None:
                            for hw in sorted(os.listdir(hwmon_dir)):
                                hw_path = os.path.join(hwmon_dir, hw)
                                if not os.path.isdir(hw_path):
                                    continue
                                for f in sorted(os.listdir(hw_path)):
                                    if re.match(r"^power\d+_(input|average)$", f):
                                        try:
                                            with open(os.path.join(hw_path, f)) as fh:
                                                val = int(fh.read().strip())
                                            if val > 0:
                                                power_w = round(val / 1e6, 2)  # µW → W
                                                break
                                        except Exception:
                                            continue
                                if power_w is not None:
                                    break
                        break
                except Exception:
                    pass
            elif g["vendor"] == "8086":  # Intel 核显：i915 PMU 引擎占用 / RC6 活跃度估算
                # 不再用 CPU 温度冒充 GPU 温度、用系统内存冒充显存（核显没有独立温度与显存读数）
                iu = intel_gpu_usage(g["pci"])
                extra.update(util_source=iu["util_source"], engines=iu["engines"],
                             freq_req_mhz=iu["freq_req_mhz"], warming=iu["warming"], shared_memory=True)
                freq_mhz = iu["freq_mhz"]
                if iu["util"] is not None:
                    util = iu["util"]
                    util_avail = True
        except Exception:
            traceback.print_exc()
        res.append({
            "vendor": g["vendor"], "type": g["type"], "name": g["name"], "pci": g["pci"],
            "temp": (round(temp, 1) if isinstance(temp, (int, float)) else None),
            "util": (round(util, 1) if isinstance(util, (int, float)) else None),
            "freq_mhz": (round(freq_mhz, 1) if isinstance(freq_mhz, (int, float)) else None),
            "power_w": (round(power_w, 2) if isinstance(power_w, (int, float)) else None),
            "mem_used": mem_used, "mem_total": mem_total, "mem_pct": mem_pct,
            "util_avail": util_avail, "util_proxy": util_proxy,
        })
        res[-1].update(extra)
        if res[-1]["util_source"] is None and util_avail:
            res[-1]["util_source"] = "driver"
    return res


# ===================== 内存插槽 SPD（网络主流硬件监控面板功能） =====================
def collect_memory():
    """dmidecode 读取内存插槽：品牌/容量/频率/通道/单双通道。"""
    items = []
    if not is_linux():
        return items
    out, rc = run_cmd(["dmidecode", "-t", "memory"], timeout=10)
    if rc != 0 or not out.strip():
        return items
    cur = {}
    for line in out.splitlines():
        s = line.strip()
        if s.startswith("Memory Device"):
            if cur and (cur.get("size") or cur.get("present")):
                items.append(cur)
            cur = {"present": False, "size": "", "type": "", "speed": "", "manufacturer": "", "part": "", "locator": ""}
        elif s.startswith("Memory Array Mapped") or s.startswith("Memory Device Mapped"):
            continue
        elif ":" in s:
            k, _, v = s.partition(":")
            k, v = k.strip(), v.strip()
            if k == "Size" and v != "No Module Installed":
                cur["present"] = True
                cur["size"] = v
            elif k == "Type" and v != "Unknown":
                cur["type"] = v
            elif k == "Speed" and v and v != "Unknown":
                cur["speed"] = v
            elif k == "Manufacturer" and v and v != "Unknown":
                cur["manufacturer"] = v
            elif k == "Part Number" and v and v != "Unknown" and v != "Not Specified":
                cur["part"] = v
            elif k == "Locator" and v and v != "Not Specified":
                cur["locator"] = v
            elif k == "Size":
                cur["present"] = False
    if cur and (cur.get("size") or cur.get("present")):
        items.append(cur)
    # 单双通道判定：相同 Locator 前缀（通道 A/B 等）成对出现视为双通道
    dual = False
    locators = [it.get("locator", "") for it in items if it.get("present")]
    if len(locators) >= 2:
        # 去重后的插槽位置数 >= 2 且总条数 >= 2 → 双通道
        dual = len(set(locators)) >= 2 and len(locators) >= 2
    return {"items": items, "dual": dual}


def _classify_temp(name):
    """根据传感器名启发式分类温度来源（CPU / 芯片组 / ACPI / 磁盘 / GPU / 主板）。"""
    n = name.lower()
    if any(k in n for k in ("package", "core", "tctl", "tccd", "ccd", "cpu")):
        return "cpu"
    if "pch" in n or "soc" in n:
        return "pch"
    if "acpi" in n or "acpitz" in n or "thermal zone" in n:
        return "acpi"
    if "nvme" in n or "ssd" in n or "disk" in n or "drivetemp" in n:
        return "disk"
    if "gpu" in n or "vga" in n:
        return "gpu"
    return "board"


def collect_sensors(idr=None):
    """sensors -j 解析：温度分类 / 风扇转速 / 电压（参照网络主流硬件监控面板）。

    idr 传 iDRAC 的「快组」缓存时，机箱风扇与进排风温度也并进来——
    Dell 服务器把风扇交给 iDRAC 管，内核 hwmon 里一个通道都没有，
    所以本机永远是「未检测到风扇」；带外读数才是唯一来源。
    """
    data = {"temps": [], "fans": [], "volts": [], "available": False, "fans_source": "",
            "fans_pwm": []}
    # ---- 带外（iDRAC）：先记下来，稍后并进风扇列表 ----
    bmc_fans, bmc_temps = [], []
    if idr and idr.get("ok"):
        for i, f in enumerate(_idrac_items(idr, "fans")):
            rpm = _nz(f.get("rpm"))
            if rpm is None:
                continue
            bmc_fans.append({"name": str(f.get("name") or ("Fan%d" % (i + 1))),
                             "rpm": int(rpm)})
        for t in _idrac_items(idr, "temps"):
            cel = _nz(t.get("c"))
            nm = str(t.get("name") or "")
            if cel is None or not nm:
                continue
            # CPU 温度由 thermal zone / coretemp 给，带外只补机箱级测点，免得同一行出现两次
            if nm.upper().startswith("CPU"):
                continue
            bmc_temps.append({"name": nm, "raw": nm, "chip": "iDRAC",
                              "type": "board", "value": round(float(cel), 1),
                              "max": t.get("warn"), "crit": t.get("crit")})
    if not is_linux():
        data["fans"] = bmc_fans
        data["fans_source"] = "idrac" if bmc_fans else ""
        data["temps"] = bmc_temps
        data["available"] = bool(bmc_fans or bmc_temps)
        return data
    out, rc = run_cmd(["sensors", "-j"], timeout=10)
    data["available"] = (rc == 0 and bool(out.strip()))
    # 注意：sensors 不可用（fnOS 默认未装 lm-sensors）时不能提前返回——
    # 风扇通道仍需从 /sys/class/hwmon 直读补齐
    try:
        parsed = json.loads(out) if out.strip() else {}
    except Exception:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    for chip, sub in parsed.items():
        if not isinstance(sub, dict):
            continue
        chip_prefix = str(chip).split("-")[0]
        for key, val in sub.items():
            if not isinstance(val, dict):
                continue
            # 温度
            temp_val = None
            temp_keys = [tk for tk in sorted(val.keys()) if tk.startswith("temp") and tk.endswith("_input")]
            for tk in temp_keys:
                if isinstance(val[tk], (int, float)):
                    temp_val = val[tk]
                    break
            if temp_val is not None:
                tmax = None
                tcrit = None
                base_key = tk.replace("_input", "")
                for mk in ("_max", "_crit"):
                    ck = base_key + mk
                    if ck in val and isinstance(val[ck], (int, float)):
                        if mk == "_max":
                            tmax = val[ck]
                        else:
                            tcrit = val[ck]
                # 温度墙逻辑：coretemp 只保留 max/crit；其他芯片忽略非 ACPI 的 max（多数虚高）
                if chip_prefix != "coretemp" and chip_prefix != "acpitz":
                    tmax = tcrit = None
                if tmax is not None and (tmax < 0 or tmax > 150):
                    tmax = None
                if tcrit is not None and (tcrit < 0 or tcrit > 150):
                    tcrit = None
                # 中文名（温度墙语义）
                if chip_prefix == "coretemp":
                    nm = _temp_name_zh(key, chip_prefix)
                elif chip_prefix == "acpitz":
                    nm = "主板(ACPI)"
                elif chip_prefix.startswith("pch"):
                    nm = "PCH 芯片组"
                elif chip_prefix.startswith("it") and "temp1" in str(key):
                    nm = "主板(CPU附近)"
                elif chip_prefix.startswith("it") and "temp2" in str(key):
                    nm = "主板(系统)"
                elif chip_prefix.startswith("it"):
                    nm = "主板"
                else:
                    nm = _temp_name_zh(key, chip_prefix)
                # 主板温度归口：有 ACPI 时 SYSTIN 降级
                if "SYSTIN" in str(key):
                    nm = "主板(SYSTIN)"
                data["temps"].append({
                    "name": nm, "raw": key, "chip": chip,
                    "type": _classify_temp(key), "value": round(float(temp_val), 1),
                    "max": round(float(tmax), 1) if tmax is not None else None,
                    "crit": round(float(tcrit), 1) if tcrit is not None else None,
                })
            # 风扇转速
            fan_rpm = None
            fan_num = ""
            for fk in ("fan1_input", "fan2_input", "fan3_input", "fan4_input", "fan5_input", "fan6_input"):
                if fk in val and isinstance(val[fk], (int, float)):
                    fan_rpm = val[fk]
                    fan_num = re.sub(r"\D", "", fk)
                    break
            if fan_rpm is not None:
                # issue #56：优先用传感器标签（key）作风扇显示名，区分同一芯片下的多个风扇
                # （如 hp-wmi-sensors 的 "CPU Fan Speed" / "Power Supply Fan Speed"）；
                # key 为裸 fanN（无标签）时回退 chip 名，保持旧版行为。
                fan_name = key if (key and not re.match(r"^fan\d+$", str(key))) else chip
                # chip/num 为内部去重字段（与 sysfs hwmon 通道对齐），输出前会剔除
                data["fans"].append({"name": fan_name, "rpm": int(fan_rpm),
                                     "chip": chip_prefix.lower(), "num": fan_num})
            # 电压（sensors 中 inN_input 单位为 mV）
            volt = None
            for vk in ("in0_input", "in1_input", "in2_input", "in3_input", "in4_input", "in5_input", "in6_input"):
                if vk in val and isinstance(val[vk], (int, float)):
                    volt = val[vk]
                    break
            if volt is not None:
                label = key
                data["volts"].append({"name": label, "value": round(float(volt) / 1000.0, 3)})
    # issue #46：IT8613E 的电压也不在 sensors 输出里，走同一套寄存器直读兜底
    if not data["volts"]:
        try:
            data["volts"] = _it87_direct_volts()
        except Exception:
            pass
    # ---- 风扇合并：直接读取内核 /sys/class/hwmon 风扇通道作为权威来源 ----
    # 风扇平均转速原先仅依赖外部命令 sensors -j；fnOS 等精简系统默认未安装
    # lm-sensors（sensors 命令不存在），即使 BIOS 可见转速、内核已驱动风扇芯片，
    # 面板仍读不到任何数值。sysfs 直读与 sensors 同源且无外部依赖，两者按
    # (芯片名, 通道号) 去重合并，sensors 未安装或未覆盖的通道由 sysfs 补齐。
    merged_fans = []
    seen_fans = set()
    fan_src = []
    for f in data["fans"]:
        key = (str(f.get("chip", "")).lower(), str(f.get("num", "")))
        if key in seen_fans:
            continue
        seen_fans.add(key)
        merged_fans.append({"name": f["name"], "rpm": f["rpm"]})
    if merged_fans:
        fan_src.append("sensors")
    # sysfs 枚举异常不应影响温度/电压等其它传感器数据
    try:
        sysfs_fans = _hwmon_fans()
    except Exception:
        sysfs_fans = []
    n_hw = len(merged_fans)
    for sf in sysfs_fans:
        key = (str(sf.get("chip", "")).lower(), str(sf.get("num", "")))
        if key in seen_fans:
            continue
        seen_fans.add(key)
        merged_fans.append({"name": sf.get("name") or ("风扇 " + str(sf.get("num", ""))),
                            "rpm": int(sf.get("rpm") or 0)})
    if len(merged_fans) > n_hw:
        fan_src.append("hwmon")
    # ---- 标准 hwmon / sensors 均无风扇时，启用补充数据源（自动识别）----
    # 覆盖标准内核驱动未接管的机型：iDRAC 带外、IPMI/BMC、ThinkPad ACPI（均为只读）。
    # EC 硬件监控邮箱（0xA20）需要向 IO 端口 0xA20/0xA21 写入选通 / bank / 寄存器
    # 字节，属于硬件访问，默认关闭；仅在用户于设置中开启 ec_fan_probe 后才尝试。
    if not merged_fans and bmc_fans:
        # Dell 服务器：风扇全交给 iDRAC 管，内核 hwmon 一个通道都没有。
        # 带外读数比 ipmitool 更准（直接是 iDRAC 风扇表），所以排在最前。
        fan_src.append("idrac")
        for bf in bmc_fans:
            merged_fans.append({"name": bf["name"], "rpm": int(bf["rpm"])})
    if not merged_fans:
        try:
            drv_fans = _driver_fans()
        except Exception:
            drv_fans = []
        for df in drv_fans:
            key = (str(df.get("chip", "")).lower(), str(df.get("num", "")))
            if key in seen_fans:
                continue
            seen_fans.add(key)
            merged_fans.append({"name": df.get("name") or ("风扇 " + str(df.get("num", ""))),
                                "rpm": int(df.get("rpm") or 0)})
        if drv_fans:
            fan_src.append("hwmon")
    # issue #46：IT8613E 直读。主线 it87 驱动不认识 0x8613，前面那条路必然为空，
    # 这里直接从 SuperIO 只读寄存器拿转速，成功后仍走同一套去重合并逻辑。
    if not merged_fans:
        try:
            direct_fans = _it87_direct_fans()
        except Exception:
            direct_fans = []
        for df in direct_fans:
            key = (str(df.get("chip", "")).lower(), str(df.get("num", "")))
            if key in seen_fans:
                continue
            seen_fans.add(key)
            merged_fans.append({"name": df.get("name") or ("风扇 " + str(df.get("num", ""))),
                                "rpm": int(df.get("rpm") or 0)})
        if direct_fans:
            fan_src.append("it87-direct")
    # ACPI EC 路径（飞牛 EVO 4 N150 等 OEM 整机）：在 SuperIO 之后、IPMI 之前尝试
    # SuperIO 走 /dev/port，ACPI EC 走 sysfs，互不冲突，读到就用
    if not merged_fans:
        try:
            ec_fans = _acpi_ec_fans()
        except Exception:
            ec_fans = []
        for ef in ec_fans:
            key = (str(ef.get("chip", "")).lower(), str(ef.get("num", "")))
            if key in seen_fans:
                continue
            seen_fans.add(key)
            merged_fans.append({"name": ef.get("name") or ("风扇 " + str(ef.get("num", ""))),
                                "rpm": int(ef.get("rpm") or 0)})
        if ec_fans:
            fan_src.append("acpi-ec")
    if not merged_fans:
        sources = [("ipmi", _ipmi_fans), ("ibm-acpi", _ibm_acpi_fans)]
        if RUNTIME.get("ec_fan_probe"):
            sources.append(("ec-hwm", _ec_hwm_fans))
        for tag, getter in sources:
            try:
                extra = getter()
            except Exception:
                extra = []
            if not extra:
                continue
            fan_src.append(tag)
            for ef in extra:
                key = (str(ef.get("chip", "")).lower(), str(ef.get("num", "")))
                if key in seen_fans:
                    continue
                seen_fans.add(key)
                merged_fans.append({"name": ef["name"], "rpm": int(ef["rpm"])})
    # ---- ARM / PWM 降级：仍无任何 RPM 风扇时，读 PWM 档位/占空比（非转速）----
    # RK3588 等 ARM 机型风扇由 pwm-fan + thermal 框架驱动，可能没有 tach 转速回读。
    # 此时把 PWM 占空比当作「风扇负载」展示，明确不冒充 RPM。
    if not merged_fans:
        try:
            pwm_fans = _pwm_fans()
        except Exception:
            pwm_fans = []
        if pwm_fans:
            data["fans_pwm"] = pwm_fans
            fan_src.append("pwm")
    data["fans"] = merged_fans
    data["fans_source"] = "+".join(fan_src)
    # 带外温度（进风口 / 排风口）并进来；CPU 温度已由 thermal zone 提供，不重复
    if bmc_temps:
        have = set(str(t.get("name") or "") for t in data["temps"])
        for t in bmc_temps:
            if t["name"] not in have:
                data["temps"].append(t)
                have.add(t["name"])
    # 温度按 CPU / 芯片组 / 主板 / ACPI 顺序排列
    order = {"cpu": 0, "pch": 1, "board": 2, "acpi": 3, "disk": 4, "gpu": 5}
    data["temps"].sort(key=lambda t: (order.get(t["type"], 9), t["name"]))
    return data


def _hwmon_resolve(hpath, dpath, fname):
    """定位 hwmon 属性文件真实路径：优先 hwmonN/ 顶层，回退 hwmonN/device/。

    新内核属性挂在 /sys/class/hwmon/hwmonN/ 下；部分 Nuvoton/ITE SuperIO 旧驱动
    把 fanN_input / pwmN 挂在 hwmonN/device/ 下，只扫顶层会完全读不到风扇。
    """
    p = os.path.join(hpath, fname)
    if os.path.exists(p):
        return p
    if dpath:
        p2 = os.path.join(dpath, fname)
        if os.path.exists(p2):
            return p2
    return p


def _hwmon_fans():
    """枚举 /sys/class/hwmon 下所有风扇通道（只读 fanN_input 转速）。"""
    fans = []
    base = "/sys/class/hwmon"
    if not os.path.isdir(base):
        return fans
    try:
        hw_list = sorted(os.listdir(base))
    except Exception:
        return fans
    for hw in hw_list:
        hpath = os.path.join(base, hw)
        if not os.path.isdir(hpath):
            continue
        dpath = os.path.join(hpath, "device")
        if not os.path.isdir(dpath):
            dpath = ""
        entries = set()
        for d in (hpath, dpath):
            if not d:
                continue
            try:
                entries.update(os.listdir(d))
            except Exception:
                pass
        if not entries:
            continue
        hname = (read_text(os.path.join(hpath, "name")).strip()
                 or (read_text(os.path.join(dpath, "name")).strip() if dpath else "")
                 or hw)
        fan_inputs = sorted([f for f in entries if f.startswith("fan") and f.endswith("_input")],
                            key=lambda x: int(re.sub(r"\D", "", x) or 0))
        for f in fan_inputs:
            num = re.sub(r"\D", "", f)
            rpm = read_int_file(_hwmon_resolve(hpath, dpath, f))
            # issue #56：优先读 fanN_label（如 "CPU Fan Speed"），无标签时回退「芯片名 风扇 N」
            label = read_text(_hwmon_resolve(hpath, dpath, "fan%s_label" % num)).strip()
            fan_name = label or (hname + " 风扇 " + num)
            fans.append({
                "chip": hname, "num": num,
                "name": fan_name, "rpm": rpm,
            })
    return fans


# ---------------------------------------------------------------------------
# 内核驱动兜底：标准 hwmon / sensors 读不到风扇时，探测 SuperIO 温控芯片型号，
# 再 modprobe 对应内核驱动（it87 / nct6775，含新芯片所需 force_id）。驱动加载
# 成功后 /sys/class/hwmon 立即暴露 fan*_input，重读 hwmon 即可得到转速。
# 典型场景：飞牛 EVO 4（N150 版）温控芯片为 ITE IT8613E，fnOS 精简内核默认
# 不加载 it87 驱动，故 sysfs 里没有风扇通道。
# ---------------------------------------------------------------------------
# SuperIO 芯片探测结果缓存：本进程只探测一次（进入/退出配置模式属轻量只读，
# 但重复探测无意义）。chip 为空串表示「未识别」或「非 x86」。
# 失败状态带 TTL：首次 open /dev/port 失败（容器 / 权限不足）时，过 5 分钟重试一次，
# 避免用户升级后第一次没探测到就永久放弃（issue #46：EVO 4 N150 开关开了但仍读不到）。
_SUPERIO_STATE = {"probed": False, "chip": "", "fail_ts": 0.0}
_SUPERIO_FAIL_TTL = 300.0  # 5 分钟后允许重新探测
# 已尝试加载过的驱动，避免每轮采集重复 modprobe。失败的也带 TTL：权限不足 /
# 内核未编译此驱动时，下次启动用户可能已经给了权限或升级了内核，应该重试。
_FAN_DRIVER_TRIED = {}  # driver -> 上次尝试时间戳


def _is_x86_arch():
    """issue #49：ARM（RK3399 / RK3588）上 /dev/port 的 read 是直接访问低 64KB 物理内存
    而非 x86 IO 端口语义。RK3399 低地址是保留区，一读写就总线挂死，触发 DesignWare
    硬件看门狗 1 分钟静默硬复位整台机器。所有走 /dev/port 的探针必须在 x86 上才允许执行。
    """
    try:
        m = (os.uname().machine or "").lower()
    except Exception:
        return False
    return ("aarch64" not in m and not m.startswith("arm") and m not in ("", "unknown"))


def _superio_detect():
    """只读探测 SuperIO 温控芯片型号（ITE IT87xx / Nuvoton NCT 系列）。

    通过 /dev/port 进入 SuperIO 配置模式读芯片 ID（不读写任何传感器寄存器），
    读完立即退出配置模式。识别成功返回 "IT8613" / "NCT6775" 这类型号串，
    失败返回 ""。探测逻辑取自 lm-sensors 公开的进入/退出序列。
    """
    # 已成功识别：永久缓存（硬件型号运行期不变）
    if _SUPERIO_STATE["probed"] and _SUPERIO_STATE["chip"]:
        return _SUPERIO_STATE["chip"]
    # 探测失败：带 TTL 重试（避免首次 /dev/port 不可读就永久放弃）
    if _SUPERIO_STATE["probed"]:
        if time.time() - _SUPERIO_STATE["fail_ts"] < _SUPERIO_FAIL_TTL:
            return ""
        _SUPERIO_STATE["probed"] = False  # 允许重试
    _SUPERIO_STATE["probed"] = True
    chip = ""
    # issue #49：ARM 上 /dev/port 访问低 64KB 物理内存会触发总线挂死 → 硬件看门狗复位整台机器。
    # SuperIO 探测严格限定 x86，ARM 直接返回空串，绝不打开 /dev/port。
    if not _is_x86_arch():
        _SUPERIO_STATE["fail_ts"] = time.time()
        return chip
    if not is_linux() or not os.path.exists("/dev/port"):
        _SUPERIO_STATE["fail_ts"] = time.time()
        return chip
    try:
        fh = open("/dev/port", "r+b", buffering=0)
    except Exception:
        _SUPERIO_STATE["fail_ts"] = time.time()
        return chip
    try:
        def rb(port):
            fh.seek(port)
            b = fh.read(1)
            return b[0] if b else 0

        def wb(port, val):
            fh.seek(port)
            fh.write(bytes([val & 0xFF]))

        for base in (0x2E, 0x4E):
            chip = _probe_superio_base(rb, wb, base)
            if chip:
                break
    finally:
        try:
            fh.close()
        except Exception:
            pass
    _SUPERIO_STATE["chip"] = chip
    if not chip:
        _SUPERIO_STATE["fail_ts"] = time.time()
    return chip


def _probe_superio_base(rb, wb, base):
    """在给定基址（0x2E / 0x4E）探测 ITE / Nuvoton SuperIO 芯片型号。"""
    # ITE IT87 系列进入序列：0x87 0x01 0x55 0x55；chip id 在寄存器 0x20(高)/0x21(低)
    wb(base, 0x87)
    wb(base, 0x01)
    wb(base, 0x55)
    wb(base, 0x55)
    wb(base, 0x20)
    hi = rb(base + 1)
    wb(base, 0x21)
    lo = rb(base + 1)
    wb(base, 0x02)
    wb(base + 1, 0x02)          # ITE 退出配置模式
    cid = (hi << 8) | lo
    if hi in (0x85, 0x86, 0x87) and 0x8500 <= cid <= 0x87FF:
        return "IT%04X" % cid
    # Nuvoton NCT 系列进入序列：0x87 0x87；chip id 在寄存器 0x20(高)/0x21(低)
    wb(base, 0x87)
    wb(base, 0x87)
    wb(base, 0x20)
    hi = rb(base + 1)
    wb(base, 0x21)
    lo = rb(base + 1)
    wb(base, 0xAA)              # Nuvoton 退出配置模式
    nid = (hi << 8) | lo
    if hi in (0xC3, 0xC5, 0xD4):
        return "NCT%04X" % nid
    return ""


def _fan_driver_for(chip):
    """芯片型号 → (内核驱动名, force_id)。未知/不支持时返回 None。

    ITE 老芯片（IT87xx）驱动原生识别，不带 force_id；新芯片（IT86xx 等）驱动
    默认不识别，需 force_id 显式指定。Nuvoton NCT 全系列由 nct6775 驱动统一支持。
    """
    if not chip:
        return None
    c = chip.upper()
    if c.startswith("IT"):
        hex_id = c[2:6]
        # 需要 force_id 的新芯片（it87 默认不识别）
        force = hex_id in ("8613", "8620", "8622", "8625", "8628", "8603",
                           "8655", "8665", "8686", "8688", "8689", "8790")
        return ("it87", ("0x" + hex_id) if force else None)
    if c.startswith("NCT"):
        return ("nct6775", None)
    return None


def _try_load_fan_driver(chip):
    """按探测到的芯片型号 modprobe 内核驱动，返回是否成功。

    失败（权限不足 / 内核未编译该驱动）不永久放弃，5 分钟 TTL 后重试一次。
    成功后驱动常驻内核，无需再次 modprobe。
    """
    m = _fan_driver_for(chip)
    if not m:
        return False
    driver, force_id = m
    # 上次尝试 < 5 分钟：不再重复 modprobe（避免每 10 秒采集一次就跑一次 modprobe）
    last = _FAN_DRIVER_TRIED.get(driver, 0.0)
    if last and time.time() - last < _SUPERIO_FAIL_TTL:
        return False
    _FAN_DRIVER_TRIED[driver] = time.time()
    if not shutil.which("modprobe"):
        return False
    cmd = ["modprobe", driver]
    if force_id:
        cmd.append("force_id=%s" % force_id)
    _, rc = run_cmd(cmd, timeout=20)
    return rc == 0


def _driver_fans():
    """内核驱动兜底：探测 SuperIO 芯片 → modprobe 驱动 → 重读 hwmon 风扇。

    仅在用户开启 fan_driver_probe（默认开启）时执行；结果由 _hwmon_fans 返回，
    与标准 hwmon 同源同形，去重字段 (chip, num) 天然对齐。
    """
    if not RUNTIME.get("fan_driver_probe", True):
        return []
    chip = _superio_detect()
    if chip:
        _try_load_fan_driver(chip)
        return _hwmon_fans()
    # issue #46 兜底：SuperIO 探测失败（/dev/port 权限不足等），但 hwmon 里已有 it87
    # 节点却没有 fan_input —— 说明 it87 驱动加载了但 fan 通道被隐藏。
    # 尝试强制重载 it87 带 force_id=0x8613（EVO 4 N150 的 IT8613E）。
    if _is_x86_arch():
        try:
            for hw in sorted(os.listdir("/sys/class/hwmon")):
                hpath = os.path.join("/sys/class/hwmon", hw)
                if not os.path.isdir(hpath):
                    continue
                hname = read_text(os.path.join(hpath, "name")).strip().lower()
                if "it87" not in hname and "nct6775" not in hname:
                    continue
                # 有 it87 节点但无 fan_input → 尝试强制重载
                has_fan = any(f.startswith("fan") and f.endswith("_input")
                              for d in (hpath, os.path.join(hpath, "device"))
                              if os.path.isdir(d) for f in os.listdir(d))
                if not has_fan:
                    last = _FAN_DRIVER_TRIED.get("it87_reload", 0.0)
                    if not last or time.time() - last > _SUPERIO_FAIL_TTL:
                        _FAN_DRIVER_TRIED["it87_reload"] = time.time()
                        run_cmd(["modprobe", "-r", "it87"], timeout=10)
                        run_cmd(["modprobe", "it87", "force_id=0x8613"], timeout=10)
                        time.sleep(1)
                        return _hwmon_fans()
        except Exception:
            pass
    return _hwmon_fans()


def _acpi_ec_fans():
    """ACPI EC（PNP0C09）风扇读取：部分 OEM 整机（飞牛 EVO 4 N150 等）风扇走标准
    ACPI EC 而非 SuperIO，且内核未加载 it87/nct6775 时 sysfs 无任何风扇通道。

    只读探测 /sys/bus/acpi/devices/PNP0C09:00/ 下的 hwmon 子节点（Linux 5.x+ 的
    EC region 驱动会把 EC 暴露为 hwmon），以及 /sys/class/hwmon/ 下 name=ec/
    acpi/it87/nct6775 但未被 _hwmon_fans 捕获的边缘场景。

    与 SuperIO 路径互补：SuperIO 走 /dev/port，ACPI EC 走 sysfs，互不冲突。
    返回 [{"name","rpm","chip","num"}]。
    """
    fans = []
    if not is_linux():
        return fans
    # 路径 1：ACPI EC 设备节点
    ec_dirs = []
    try:
        for d in os.listdir("/sys/bus/acpi/devices"):
            if d.startswith("PNP0C09"):
                ec_dirs.append(os.path.join("/sys/bus/acpi/devices", d))
    except Exception:
        pass
    for ec in ec_dirs:
        try:
            for root, _, files in os.walk(ec):
                for f in files:
                    if f.startswith("fan") and f.endswith("_input"):
                        num = re.sub(r"\D", "", f)
                        rpm = read_int_file(os.path.join(root, f))
                        # issue #46：EVO 4 N150 风扇低速时 tach 读数可能为 0（停转 / 刚启动），
                        # 旧逻辑要求 rpm>0 才收录，导致通道明明存在却被当作「未检测到」。
                        # 现在通道存在即收录，前端展示 0 RPM 也比「未检测到」更准确。
                        if rpm is not None and rpm >= 0:
                            fans.append({"name": "ACPI EC 风扇 " + num, "rpm": rpm,
                                         "chip": "acpi-ec", "num": num})
        except Exception:
            continue
    # 路径 2：/sys/class/hwmon/ 下 name 含 ec/acpi/ite/nuvoton 但 fan_input 文件
    # 上次未读到（可能驱动刚加载但 hwmon 枚举晚于缓存）
    if not fans and os.path.isdir("/sys/class/hwmon"):
        try:
            for hw in sorted(os.listdir("/sys/class/hwmon")):
                hpath = os.path.join("/sys/class/hwmon", hw)
                if not os.path.isdir(hpath):
                    continue
                hname = read_text(os.path.join(hpath, "name")).strip().lower()
                if not any(k in hname for k in ("ec", "acpi", "ite", "nuvoton", "nct", "it87")):
                    continue
                dpath = os.path.join(hpath, "device")
                for d in (hpath, dpath):
                    if not os.path.isdir(d):
                        continue
                    try:
                        entries = os.listdir(d)
                    except Exception:
                        continue
                    for f in entries:
                        if f.startswith("fan") and f.endswith("_input"):
                            num = re.sub(r"\D", "", f)
                            rpm = read_int_file(os.path.join(d, f))
                            if rpm is not None and rpm >= 0:
                                fans.append({"name": hname + " 风扇 " + num, "rpm": rpm,
                                             "chip": hname, "num": num})
        except Exception:
            pass
    return fans


# ---------------------------------------------------------------------------
# issue #46: 飞牛 EVO 4（FNE4 / N150）直接读 ITE IT8613E 硬件监控寄存器
#
# 实机排查结论：
#   1. 主板 SuperIO 是 IT8613E（芯片 ID 0x8613），逻辑设备 LDN4 已激活；
#   2. 主线 it87 驱动并不认识 0x8613，modprobe it87 force_id=0x8613 会直接
#      返回 "No such device"，因此 sysfs 里永远不会有 fan*_input；
#   3. 该芯片的硬件监控寄存器端口是 LDN4 基址 + 5（本机 0x0a30 -> 0x0a35），
#      而不是标准 it87 的基址 0x0a30；寄存器 0x58 读回 0x90 可确认。
#
# 因此这里绕过内核驱动，在 x86 + root（/dev/port 可写）时只读 SuperIO 的
# 转速寄存器。进/出配置模式之外不写任何寄存器，不影响风扇控制。
# ---------------------------------------------------------------------------
_IT87_DIRECT_LOCK = threading.Lock()
_IT87_DIRECT_PORT = None  # 探测成功后缓存 (index_port, data_port, base)


def _it87_port_byte(fh, idx_port, reg):
    """读 IT87 硬件监控寄存器：索引口写寄存器号，数据口读值。"""
    fh.seek(idx_port)
    fh.write(bytes([reg & 0xFF]))
    time.sleep(0.001)
    fh.seek(idx_port + 1)
    b = fh.read(1)
    return b[0] if b else 0


def _it87_direct_fans():
    """直接读 IT8613E 风扇转速，返回 [{"name","rpm","chip","num"}]。"""
    global _IT87_DIRECT_PORT
    if not RUNTIME.get("fan_driver_probe", True):
        return []
    if not is_linux() or not _is_x86_arch():
        return []
    fans = []
    with _IT87_DIRECT_LOCK:
        try:
            fh = open("/dev/port", "r+b", buffering=0)
        except Exception:
            return fans
        try:
            def rb(port):
                fh.seek(port)
                b = fh.read(1)
                return b[0] if b else 0

            def wb(port, val):
                fh.seek(port)
                fh.write(bytes([val & 0xFF]))

            def enter(sio):
                for v in (0x87, 0x01, 0x55, 0x55):
                    wb(sio, v)

            def leave(sio):
                wb(sio, 0x02)
                wb(sio + 1, 0x02)

            def cfg_read(sio, reg):
                wb(sio, reg)
                return rb(sio + 1)

            if _IT87_DIRECT_PORT is None:
                for sio in (0x2E, 0x4E):
                    try:
                        enter(sio)
                        chip = (cfg_read(sio, 0x20) << 8) | cfg_read(sio, 0x21)
                        leave(sio)
                    except Exception:
                        chip = 0
                    if chip != 0x8613:
                        continue
                    try:
                        enter(sio)
                        wb(sio, 0x07)      # 选择逻辑设备
                        wb(sio + 1, 0x04)  # LDN4 = 硬件监控
                        act = cfg_read(sio, 0x30)
                        hi = cfg_read(sio, 0x60)
                        lo = cfg_read(sio, 0x61)
                        leave(sio)
                    except Exception:
                        continue
                    if not act & 0x01:
                        continue
                    base = (hi << 8) | lo
                    if not base:
                        continue
                    # IT8613E 从 base+5 访问寄存器；同时保留 base 兼容其它芯片
                    for idx in (base + 5, base):
                        try:
                            if _it87_port_byte(fh, idx, 0x58) == 0x90:
                                _IT87_DIRECT_PORT = (idx, idx + 1, base)
                                break
                        except Exception:
                            continue
                    if _IT87_DIRECT_PORT:
                        break
            if _IT87_DIRECT_PORT is None:
                return fans
            idx, _dat, _base = _IT87_DIRECT_PORT
            # 风扇计数值：前 3 路 0x0d/0x0e/0x0f，高字节 0x18/0x19/0x1a；
            # 后 2 路 0x80/0x82，高字节 0x81/0x83。16-bit 模式分频固定为 2。
            fan_lo = (0x0D, 0x0E, 0x0F, 0x80, 0x82)
            fan_hi = (0x18, 0x19, 0x1A, 0x81, 0x83)
            for i in range(5):
                lo = _it87_port_byte(fh, idx, fan_lo[i])
                hi = _it87_port_byte(fh, idx, fan_hi[i])
                raw = (hi << 8) | lo
                # 0 = 无转速信号，0xffff = 通道未接/停转，都不当作有效转速
                if raw == 0 or raw == 0xFFFF:
                    continue
                rpm = int(1350000 / (raw * 2))
                if rpm <= 0 or rpm > 30000:
                    continue
                fans.append({"name": "IT8613E 风扇 %d" % (i + 1), "rpm": rpm,
                             "chip": "it8613e-direct", "num": str(i + 1)})
        except Exception:
            pass
        finally:
            try:
                fh.close()
            except Exception:
                pass
    return fans


def _it87_direct_volts():
    """IT8613E 电压直读：11mV/格，VSB/Vbat/AVCC3 三路为 22mV/格。

    内核 it87 驱动不认识 0x8613，sensors 读不到这些电压；这里只读寄存器，
    标签用「主板电压 N」表示，避免把未公开的引脚定义猜成 +12V/+5V。
    """
    global _IT87_DIRECT_PORT
    if not RUNTIME.get("fan_driver_probe", True):
        return []
    if not is_linux() or not _is_x86_arch():
        return []
    if _IT87_DIRECT_PORT is None:
        _it87_direct_fans()  # 复用它的芯片识别与端口探测
    if _IT87_DIRECT_PORT is None:
        return []
    volts = []
    with _IT87_DIRECT_LOCK:
        try:
            fh = open("/dev/port", "r+b", buffering=0)
        except Exception:
            return volts
        try:
            idx = _IT87_DIRECT_PORT[0]
            # IT8613E：in3/in6 未使用；in7=VSB、in8=Vbat 为内部缩放通道。
            # in9 的寄存器在不同 BIOS 配置下含义不固定，读数不可靠，不展示。
            channels = ((0, 0x20, False), (1, 0x21, False), (2, 0x22, False),
                        (4, 0x24, False), (5, 0x25, False),
                        (7, 0x27, True), (8, 0x2F, True))
            for num, reg, scaled in channels:
                raw = _it87_port_byte(fh, idx, reg)
                if raw <= 0:
                    continue
                mv = raw * (22 if scaled else 11)
                if mv > 20000:
                    continue
                volts.append({"name": "主板电压 %d" % num,
                              "value": round(mv / 1000.0, 3)})
        except Exception:
            pass
        finally:
            try:
                fh.close()
            except Exception:
                pass
    return volts


def _pwm_fans():
    """ARM / PWM 风扇降级：读不到 RPM 时，读 PWM 档位/占空比（非转速）。

    RK3588 等 ARM 机型风扇由 pwm-fan 设备树 + thermal 框架驱动，只有 PWM 占空比，
    不一定有 tach 转速回读。优先读 thermal cooling_device 的 cur_state/max_state
    档位，兜底读 hwmon 的 pwmN（0-255）。返回 [{"name","pwm"}]，pwm 为 0-100。
    """
    fans = []
    tbase = "/sys/class/thermal"
    if is_linux() and os.path.isdir(tbase):
        try:
            entries = sorted(os.listdir(tbase))
        except Exception:
            entries = []
        for name in entries:
            if not name.startswith("cooling_device"):
                continue
            d = os.path.join(tbase, name)
            ctype = read_text(os.path.join(d, "type")).strip().lower()
            if "fan" not in ctype:
                continue
            mx = read_int_file(os.path.join(d, "max_state"))
            if mx <= 0:
                continue
            cur = read_int_file(os.path.join(d, "cur_state"))
            fans.append({"name": "风扇 (PWM)", "pwm": round(cur / mx * 100),
                         "chip": "pwm", "num": re.sub(r"\D", "", name)})
    if not fans:
        fans = _hwmon_pwm()
    return fans


def _hwmon_pwm():
    """读 /sys/class/hwmon/*/pwmN 占空比（0-255 → 0-100%）。"""
    fans = []
    base = "/sys/class/hwmon"
    if not is_linux() or not os.path.isdir(base):
        return fans
    try:
        hw_list = sorted(os.listdir(base))
    except Exception:
        return fans
    for hw in hw_list:
        hpath = os.path.join(base, hw)
        dpath = os.path.join(hpath, "device")
        entries = set()
        for d in (hpath, dpath):
            if os.path.isdir(d):
                try:
                    entries.update(os.listdir(d))
                except Exception:
                    pass
        pwm_files = sorted([f for f in entries if re.match(r"^pwm\d+$", f)],
                           key=lambda x: int(re.sub(r"\D", "", x) or 0))
        hname = read_text(os.path.join(hpath, "name")).strip() or hw
        for f in pwm_files:
            raw = read_int_file(_hwmon_resolve(hpath, dpath, f))
            # issue #46：EVO 4 风扇低速 / 停转时 pwm 可能为 0，旧逻辑 raw<=0 直接跳过，
            # 导致 pwmN 通道存在但前端显示「未检测到风扇」。raw>=0 即收录，前端展示档位。
            if raw is None or raw < 0:
                continue
            fans.append({"name": hname + " 风扇 " + re.sub(r"\D", "", f),
                         "pwm": round(raw / 255.0 * 100),
                         "chip": "hwmon-pwm", "num": re.sub(r"\D", "", f)})
    return fans


def _ipmi_fans():
    """通过 ipmitool 读取 BMC/IPMI 风扇转速（服务器主板、带 BMC 的准系统）。

    依赖系统已安装 ipmitool（apt install ipmitool）且内核加载了 ipmi 驱动；
    命令不存在、无 BMC 设备或执行超时时静默返回空列表，不产生额外影响。
    典型输出：Fan1A | 4320 RPM | ok；百分比 / no reading 行会被跳过。
    """
    fans = []
    if not is_linux() or not shutil.which("ipmitool"):
        return fans
    out, rc = run_cmd(["ipmitool", "sdr", "type", "Fan"], timeout=8)
    if rc != 0 or not out:
        return fans
    for line in out.splitlines():
        cols = line.split("|")
        if len(cols) < 2:
            continue
        m = re.search(r"(\d+(?:\.\d+)?)\s*rpm", cols[1].strip().lower())
        if not m:
            continue
        rpm = int(float(m.group(1)))
        if rpm <= 0:
            continue
        name = cols[0].strip() or "IPMI 风扇"
        slug = re.sub(r"[^a-z0-9]+", "", name.lower())[:12] or "0"
        fans.append({"name": name, "rpm": rpm, "chip": "ipmi", "num": slug})
    return fans


def _ibm_acpi_fans():
    """ThinkPad / ThinkCentre 的 thinkpad_acpi 风扇：/proc/acpi/ibm/fan。

    文件由内核 thinkpad_acpi 驱动提供（speed 行为 RPM），纯文件读取、无外部
    依赖；文件不存在或无转速读数时返回空列表。
    """
    path = "/proc/acpi/ibm/fan"
    if not is_linux() or not os.path.exists(path):
        return []
    m = re.search(r"speed\s*:\s*(\d+)", read_text(path), re.IGNORECASE)
    if not m:
        return []
    rpm = int(m.group(1))
    if rpm <= 0:
        return []
    return [{"name": "ThinkPad 风扇", "rpm": rpm, "chip": "ibm-acpi", "num": "0"}]


# EC 硬件监控邮箱探测状态："valid" 已确认是同协议邮箱；"invalid" 已确认不是，
# 本进程生命周期内不再访问该端口区（避免反复对未知硬件发 IO 序列）
_EC_HWM_STATE = {"checked": False, "valid": False}


def _ec_hwm_available():
    """是否允许尝试 0xA20 硬件监控邮箱探测（纯硬件闸口，不限品牌）。

    闸口：
    1) Linux 且 /dev/port 可用；
    2) /proc/ioports 中确实存在 0a20 端口区——端口不存在时芯片组直接丢弃
       对该区的 IO 读写（读回 0xFF），物理上没有任何设备会受影响；
    3) 该区由 PnP 固件设备占用（形如「pnp 00:01」）；若被已加载的内核驱动
       按名占用，说明驱动在管理该硬件，跳过以免冲突（且这种情况通常 hwmon
       里已经有风扇，也走不到这里）。
    真正「是不是同协议监控邮箱」由 _ec_hwm_probe_valid() 的传感器应答判定。

    issue #49：ARM 上 /dev/port 是物理内存映射（访问低 64KB），会触发总线挂死 →
    DesignWare 硬件看门狗硬复位整台机器。闸口第 0 条：仅 x86 启用。
    """
    if not _is_x86_arch():
        return False
    if not is_linux() or not os.path.exists("/dev/port"):
        return False
    for line in read_text("/proc/ioports").splitlines():
        m = re.match(r"\s*(0a20-0a2[0-9a-f])\s*:\s*(.*)$", line, re.I)
        if not m:
            continue
        owner = (m.group(2) or "").strip()
        if owner == "" or re.match(r"pnp\s+[0-9a-f]{2}:[0-9a-f]{2}$", owner, re.I):
            return True
    return False


def _ec_hwm_probe_valid(ec_read):
    """行为验证：向邮箱读 bank1 的 4 个温度寄存器，应答像真实 HWM 芯片才认可。

    协议机（NEC/LENOVO 及同 EC IP 的其他 ODM 机型）此处返回真实摄氏温度
    （有符号字节，负温二补码）；无关设备/空总线一般恒返回 0x00 或 0xFF。
    判据：至少 2 个寄存器落在 -20~120℃，且至少 1 个落在 20~95℃（运行中
    的整机几乎必有一个传感器在该温区）。
    """
    plausible = 0
    warm = False
    for reg in (0x00, 0x02, 0x04, 0x06):
        try:
            v = ec_read(1, reg)
        except Exception:
            return False
        if v >= 128:
            v -= 256
        if -20 <= v <= 120:
            plausible += 1
        if 20 <= v <= 95:
            warm = True
    return warm and plausible >= 2


def _ec_hwm_fans():
    """读取 EC 硬件监控邮箱（0xA20/0xA21/0xA22）的风扇转速，机型无关自动识别。

    部分品牌商用机 / ODM 主机使用这组三端口 IO 邮箱而非标准 ACPI EC，Linux 无
    现成驱动（DSDT 中 PNP0C09 EC 多为返回 0 的桩）。协议取自固件自身使用的
    GFAN/HWMG 方法：选 bank1 后，寄存器 0x40-0x47 为 4 个风扇的 16 位转速
    （RPM，高字节在前）。为保证对无关品牌主机零风险，启用需依次通过：
    端口区存在 → PnP 固件占用 → 温度应答合法（见上述两个闸口函数），且
    数据端口 0xA22 全程只做 IN 读；但每次读取都要向 0xA20/0xA21 **写入**选通复位、
    bank 与寄存器号（首末各写一次 0xFF 是固件自身的邮箱选通复位）。这不是纯只读
    操作，且与固件（ACPI/SMM）并发访问同一邮箱时没有互斥，因此默认关闭，仅在
    config.ec_fan_probe=1（设置页「实验性：EC 风扇读取」）时由 collect_sensors 调用。
    验证失败的主机结果缓存，不再访问。
    """
    if not RUNTIME.get("ec_fan_probe"):
        return []
    fans = []
    if _EC_HWM_STATE["checked"] and not _EC_HWM_STATE["valid"]:
        return fans
    if not _ec_hwm_available():
        _EC_HWM_STATE.update(checked=True, valid=False)
        return fans
    p_idx, p_dat, p_val = 0xA20, 0xA21, 0xA22
    try:
        fh = open("/dev/port", "r+b", buffering=0)
    except Exception:
        return fans
    try:
        def ec_read(bank, reg):
            fh.seek(p_idx)
            fh.write(b"\xff")       # 邮箱选通复位
            fh.seek(p_idx)
            fh.write(bytes((bank,)))
            fh.seek(p_dat)
            fh.write(bytes((reg,)))
            fh.seek(p_val)
            b = fh.read(1)
            fh.seek(p_idx)
            fh.write(b"\xff")
            return b[0] if b else 0

        if not _EC_HWM_STATE["checked"]:
            valid = _ec_hwm_probe_valid(ec_read)
            _EC_HWM_STATE.update(checked=True, valid=valid)
            if not valid:
                return fans

        n = 0
        for base in (0x40, 0x42, 0x44, 0x46):
            try:
                rpm = (ec_read(1, base) << 8) | ec_read(1, base + 1)
            except Exception:
                continue
            # 合理性校验：0 表示该通道未接风扇；正常转速 300-30000 RPM
            if 300 <= rpm <= 30000:
                n += 1
                fans.append({"name": "风扇 " + str(n), "rpm": rpm,
                             "chip": "ec-hwm", "num": str(base)})
    finally:
        try:
            fh.close()
        except Exception:
            pass
    return fans


def collect_raid():
    """mdadm RAID 阵列状态：/proc/mdstat。"""
    raids = []
    for line in read_text("/proc/mdstat").splitlines():
        line = line.strip()
        if not line or line.startswith("Personalities") or line.startswith("unused"):
            continue
        if not line.startswith("md") or "active" not in line:
            continue
        parts = line.split()
        dev = parts[0].rstrip(":")
        status = parts[2] if len(parts) > 2 else ""
        members = parts[3:] if len(parts) > 3 else []
        raids.append({"device": dev, "status": status, "members": members})
    return raids


def smart_detail(dev):
    """smartctl 读取指定盘健康/型号/转速/通电时长/告警计数。失败返回 {}。"""
    if not is_linux():
        return {}
    # -n standby：盘处于 STANDBY 时 smartctl 直接 exit(2)、不执行任何命令，
    # 从而不会唤醒休眠硬盘；此处明确返回 standby 标记供调用方复用上一次结果
    out, rc = run_cmd(["smartctl", "-n", "standby", "-i", "-H", "-A", "/dev/" + dev], timeout=8)
    # 先判休眠：smartctl -n standby 命中休眠盘时 exit(2) 并在 stdout 明确打印
    # "Device is in STANDBY mode, exit(2)"（部分版本写 SLEEP）。不能只看 rc==2：
    # 设备打开失败（非 root 缺权限 / 设备不存在）同样 exit(2)，stdout 是
    # "Smartctl open device ... failed: Permission denied"，若一律当休眠，
    # 权限不足的盘（issue #69 USB 盘）会一直显示「休眠」。
    up = out.upper()
    if re.search(r"OPEN DEVICE.*FAILED|PERMISSION DENIED|OPERATION NOT PERMITTED", up):
        return {}
    if "STANDBY" in up or "SLEEP" in up:
        return {"standby": True}
    if rc != 0 or not out.strip():
        return {}
    d = {"health": "未知"}
    for line in out.splitlines():
        s = line.strip()
        if ":" not in s:
            continue
        k, _, v = s.partition(":")
        k, v = k.strip(), v.strip()
        if k == "SMART overall-health self-assessment test result" or k == "SMART Health Status":
            d["health"] = v
        elif k == "Device Model" or k == "Model Number" or k == "Product":
            d["model2"] = v
        elif k.lower() == "serial number":
            # SAS 设备写 "Serial number"（小写 n），SATA/NVMe 写 "Serial Number"
            d["serial"] = v
        elif k == "Rotation Rate":
            d["rpm"] = v
        elif k == "Temperature":
            try:
                d["temp_c"] = int(v.split()[0])
            except Exception:
                pass
        elif k == "Current Drive Temperature" or k == "Drive Temperature":
            # SAS/SCSI 温度写法：Current Drive Temperature:     33 C
            m = re.search(r"(-?\d+)", v)
            if m:
                d["temp_c"] = int(m.group(1))
        elif k == "SMART/Health Information" or k == "SMART Attributes":
            pass
    # ATA 告警计数（硬盘 SMART 健康：Reallocated / Pending / Uncorrectable / UDMA CRC）
    ata_attrs = {
        "5": ("reallocated_sectors", "重映射扇区"),
        "196": ("reallocated_events", "重映射事件"),
        "197": ("pending_sectors", "待重映射扇区"),
        "198": ("uncorrectable", "无法纠正错误"),
        "199": ("udma_crc", "UDMA CRC 错误"),
    }
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 10 and parts[0] in ata_attrs and "Power_On_Hours" not in parts[1]:
            key, _label = ata_attrs[parts[0]]
            try:
                d[key] = int(parts[9])
            except Exception:
                d[key] = 0
        if len(parts) >= 10 and parts[0] == "9" and "Power_On_Hours" in parts[1]:
            d["power_on_hours"] = parts[9]
    # NVMe：从 SMART/Health Information 段解析通电时长与温度
    for line in out.splitlines():
        s = line.strip()
        if "Power On Hours" in s:
            m = re.search(r"([\d,]+)\s*hours", s)
            if m:
                d["power_on_hours"] = m.group(1).replace(",", "")
        elif s.startswith("Temperature:"):
            try:
                d["temp_c"] = int(s.split()[1])
            except Exception:
                pass
    # SAS/SCSI：没有 ATA 属性表，健康数据在 grown defect list 与 Error counter log 里。
    # 前端 SMART_KEYS 只认 ATA 键名，所以同时给出 SAS 原始键和映射键——不改前端也能判红黄绿：
    #   grown_defects    -> reallocated_sectors（增长缺陷表，语义最接近 ATA 重映射）
    #   scsi_uncorrected -> uncorrectable（read/write/verify 三向不可纠正错误合计）
    scsi = False
    grown = None
    power_on = None
    ecc_fast = ecc_delayed = rereads = corrected = algo = unc = 0
    gigabytes = 0.0
    in_err_log = False
    for line in out.splitlines():
        s = line.strip()
        if s.startswith("Error counter log"):
            in_err_log, scsi = True, True
            continue
        if in_err_log and not s:
            in_err_log = False
            continue
        m = re.match(r"Elements in grown defect list:\s*(\d+)", s)
        if m:
            grown, scsi = int(m.group(1)), True
            continue
        m = re.match(r"Pending defects:\s*(\d+)", s)
        if m:
            # 部分 SAS 盘（如 ST4000NM019B）会额外给出待定缺陷计数
            d["scsi_pending_defects"] = int(m.group(1))
            scsi = True
            continue
        m = re.match(r"Accumulated power on time,\s*hours:minutes\s+(\d+):(\d+)", s)
        if m:
            # SAS 写法：Accumulated power on time, hours:minutes 21456:23（含冒号，不能用 partition）
            power_on, scsi = int(m.group(1)), True
            continue
        m = re.match(r"Manufactured in week\s+(\d+)\s+of year\s+(\d+)", s)
        if m:
            # SAS 写法：Manufactured in week 15 of year 2019
            d["manufactured"] = "%s-W%s" % (m.group(2), m.group(1).zfill(2))
            continue
        if in_err_log:
            m = re.match(r"(read|write|verify):\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+([\d.]+)\s+(\d+)", s)
            if m:
                ecc_fast += int(m.group(2))
                ecc_delayed += int(m.group(3))
                rereads += int(m.group(4))
                corrected += int(m.group(5))
                algo += int(m.group(6))
                try:
                    gigabytes += float(m.group(7))
                except Exception:
                    pass
                unc += int(m.group(8))
    if scsi:
        d["scsi"] = True
        if grown is not None:
            d["grown_defects"] = grown
            d.setdefault("reallocated_sectors", grown)
        d["scsi_uncorrected"] = unc
        # 0 也是有意义的读数（盘干净），必须落键：否则盘位表里「不可纠正」永远显示 None，
        # 看不出到底是 0 还是没读到。ATA 侧已给出 uncorrectable 时以 ATA 为准。
        d.setdefault("uncorrectable", unc)
        if d.get("scsi_pending_defects") is not None:
            d.setdefault("pending_sectors", d["scsi_pending_defects"])
        if ecc_fast or ecc_delayed or rereads:
            # 注意：errors_corrected_by_eccfast 是 32 位计数器，会回绕到 40 亿量级，
            # 只反映设备读过多少数据、不反映盘的健康度——真机实测同型号三块盘分别为
            # 41.6 亿 / 0.26 亿 / 14.7 亿，没有一块故障。所以它单独暴露为 scsi_ecc，
            # 不映射到任何告警键；健康判定只看 grown_defects 与 scsi_uncorrected。
            d["scsi_ecc"] = ecc_fast + ecc_delayed
            d["scsi_rereads"] = rereads
        if corrected or algo or gigabytes:
            d["scsi_corrected"] = corrected
            d["scsi_gb"] = round(gigabytes, 3)
        if power_on is not None:
            d["power_on_hours"] = str(power_on)
    return d


_SMART_CACHE = {}
_SMART_TTL = 300.0
# 同盘在途请求合并：多客户端同时打开同一盘详情时只跑一轮 smartctl
_SMART_LOCKS = {}
_SMART_LOCKS_GUARD = threading.Lock()
# /api/smart 只接受内核设备名，避免把任意字符串拼进 smartctl 的 argv
_DEV_NAME_RE = re.compile(r"^(?:sd[a-z]{1,3}|nvme\d+n\d+|hd[a-z]{1,3}|vd[a-z]{1,3})$")


def smart_detail_cached(dev):
    """按需读取单盘 SMART 明细（详情面板打开时才调用），5 分钟内复用上次结果。

    与 60 秒后台采集循环解耦：后台只做 lsblk / sysfs 这类轻量采集，
    重量级的 smartctl 留到用户真正打开详情时再跑，避免每轮扫全部硬盘。
    休眠保护由 smart_detail 的 -n standby 保证：命中休眠盘直接返回 standby，
    不会为了读详情把它唤醒。
    standby 结果不进缓存：盘随时可能被系统唤醒，缓存 standby 会让唤醒后的
    5 分钟内面板一直停在「休眠」空态；standby 读取本身极廉价（smartctl 直接
    exit 2），每次重查没有代价。
    """
    now = time.time()
    hit = _SMART_CACHE.get(dev)
    if hit and now - hit[0] < _SMART_TTL:
        d = dict(hit[1])
        d["cached"] = True
        return d
    with _SMART_LOCKS_GUARD:
        lock = _SMART_LOCKS.setdefault(dev, threading.Lock())
    with lock:
        # 双检：等锁期间另一个线程可能已读完并写入缓存
        now = time.time()
        hit = _SMART_CACHE.get(dev)
        if hit and now - hit[0] < _SMART_TTL:
            d = dict(hit[1])
            d["cached"] = True
            return d
        data = smart_detail(dev) or {}
        if not data.get("standby"):
            _SMART_CACHE[dev] = (now, data)
        d = dict(data)
        d["cached"] = False
        return d


# ===========================================================================
# 硬盘巡检：后台定时全盘扫 SMART → 分级入库 → 盘位卡片只读缓存
# ===========================================================================
# 为什么必须做成后台线程（而不是像 sashealth 那样在 /api/data 里懒触发）：
#   sashealth 的自动快照写在 collect() 内部，由页面请求驱动，没人打开页面就永不
#   检测——在它自己是「手动打开查看」的工具，问题不大；合进常驻监控面板后，这个
#   懒触发会直接让告警失效。所以巡检独立成线程，看数据按需、发告警定时。
#
# 分级口径（SAS / ATA 统一）：
#   crit     SMART 自检 FAIL / 不可纠正错误 > 0 / 缺陷较上次增长 ≥ 10
#   warn     增长缺陷 > 0 或待处理扇区 > 0（含小幅增长）
#   ok       计数全 0 且 SMART 给出 PASSED
#   unknown  读不到（休眠未唤醒、盘不支持 SMART、smartctl 不可用）
# 注意 ECC 计数（scsi_ecc）不参与判定：它是 32 位计数器会回绕，只反映读过多少数据。
DISK_SCAN_PRESETS_H = (6, 12, 24, 72, 168)   # 与 sashealth 自动快照档位一致
DISK_SCAN_GROWTH_CRIT = 10                   # 一次巡检内缺陷增长到这个数就判故障
DISK_SCAN_LOG_KEEP_OK = 7 * 86400            # 巡检流水：「未见异常」保留 7 天
DISK_SCAN_LOG_KEEP_CHANGED = 90 * 86400       # 巡检流水：异常行保留 90 天（避免长期坏盘无限累积）


def _scan_change_text(items, prev):
    """把本次巡检相对上次的变化压成一句话列表（供巡检流水使用）。

    只比等级与三个计数：温度、通电时长这类自然变量天天在动，算「变化」会把
    「未见异常」的记录淹掉。
    """
    out = []
    # 按序列号比对，不看设备名：重启后同一块盘可能从 sdk 变成 sdg，
    # 按名字比会凭空记下一条「sdg 由正常变为故障」。
    idx = prev_by_key(prev)
    for it in items or []:
        dev = it.get("dev") or ""
        if not dev or it.get("standby"):
            continue
        # 流水是纯文本，没有副标题能补设备名，这里直接把槽位写进文字：
        # 「插槽 6（sdk） 由「正常」变为「故障」」，一眼能对到机架位置。
        label = disk_label(dev, it.get("serial"))
        old = prev_row_for(it, idx)
        if not old:
            continue                      # 新接进来的盘不算「变化」
        og, ng = old.get("grade") or "", it.get("grade") or ""
        if og and ng and og != ng:
            out.append("%s 由「%s」变为「%s」" % (label, GRADE_LABEL.get(og, og), GRADE_LABEL.get(ng, ng)))
            continue
        bits = []
        for key, label_k in (("defects", "重映射扇区"), ("pending_defects", "待映射扇区"),
                             ("uncorr", "不可纠正错误")):
            a, b = _nz(old.get(key)), _nz(it.get(key))
            if a is not None and b is not None and a != b:
                bits.append("%s %s→%s" % (label_k, a, b))
        if bits:
            out.append("%s %s" % (label, "，".join(bits)))
    return out


_disk_scan_state = {"running": False, "last_ts": 0.0, "summary": {}, "error": ""}
_DISK_SCAN_LOCK = threading.Lock()


def disk_scan_interval_h(config):
    """巡检间隔（小时），0 表示关闭。非法值就近取档位，最小 6 小时。"""
    try:
        if int((config or {}).get("disk_scan_enabled", DEFAULT_CONFIG["disk_scan_enabled"])) == 0:
            return 0
        raw = int((config or {}).get("disk_scan_interval_h", DEFAULT_CONFIG["disk_scan_interval_h"]))
    except Exception:
        raw = DEFAULT_CONFIG["disk_scan_interval_h"]
    if raw <= 0:
        return 0
    return min(DISK_SCAN_PRESETS_H, key=lambda x: abs(x - raw))


def _nz(v):
    """把计数归一成 int / None，避免 0 与 None 在「有无变化」比较里来回跳。"""
    if v is None or v == "":
        return None
    try:
        return int(float(v))
    except Exception:
        return None


def disk_key(rec):
    """跨重启稳定的硬盘身份：优先序列号，没有序列号才退回设备名。

    /dev/sdX 的编号会随重启、换盘、HBA 重新枚举而变——同一块盘 10-24 是 sdk，
    断电重启后变成 sdg（序列号 WAE0J50J 没变）。按设备名去查「上次状态」会把
    它当成另一块盘：
      · 巡检流水记下「sdg 由正常变为故障」，其实什么都没发生；
      · 缺陷基线取成「同名但换了盘」的那块（0 个），编出「增长 +49 个（0 → 49）」；
      · 通知状态里 sdk 仍是 crit、sdg 却是新面孔，于是重发一次「新增故障」。
    所以一切「上次状态」的比较都必须走这个 key。"""
    sn = _serial_norm((rec or {}).get("serial"))
    if sn:
        return "sn:" + sn
    return "dev:" + str((rec or {}).get("dev") or "")


def prev_by_key(rows):
    """{dev: 行} → {disk_key: 行}，并额外挂一份 dev 别名。

    别名是给「读不到序列号」的场景兜底：休眠盘只回一句 standby，拿不到序列号，
    这时只能按设备名沿用上次的分级，否则一休眠就退回 unknown。
    """
    out = {}
    for dev, row in (rows or {}).items():
        r = dict(row or {})
        r.setdefault("dev", dev)
        out[disk_key(r)] = r
        out.setdefault("dev:" + dev, r)
    return out


def prev_row_for(item, idx):
    """按序列号取上次的巡检记录；取不到再退回设备名。

    退回设备名时要求两边序列号不冲突：名字对上了但序列号不同，说明那块盘已经
    不在这个位置（是另一块盘顶了这个名字），绝不能拿它的计数当基线。"""
    row = (idx or {}).get(disk_key(item))
    if row is not None:
        return row
    dev = str((item or {}).get("dev") or "")
    row = (idx or {}).get("dev:" + dev) if dev else None
    if row is None:
        return {}
    a = _serial_norm(item.get("serial"))
    b = _serial_norm(row.get("serial"))
    if a and b and a != b:
        return {}
    return row


def grade_disk(rec, prev=None):
    """给单盘定级，返回 (grade, reasons)。rec 为 smart_detail() 结果。

    prev 是上一次巡检记录（disk_health 行），用于判定缺陷增长。"""
    if not rec:
        return "unknown", ["未读取到 SMART"]
    if rec.get("error"):
        return "unknown", ["读取失败：%s" % rec["error"]]
    health = str(rec.get("health") or "").strip()
    unc = _nz(rec.get("uncorrectable")) or 0
    reall = _nz(rec.get("reallocated_sectors"))
    pend = _nz(rec.get("pending_sectors")) or 0
    if re.search(r"FAIL", health, re.I):
        return "crit", ["SMART 自检未通过"]
    if unc > 0:
        return "crit", ["不可纠正错误 %d 个" % unc]
    delta = None
    if reall is not None and prev is not None:
        old = _nz(prev.get("defects"))
        if old is not None:
            delta = reall - old
    if delta is not None and delta >= DISK_SCAN_GROWTH_CRIT:
        return "crit", ["重映射扇区增长 %+d 个（%d → %d）" % (delta, reall - delta, reall)]
    reasons = []
    if reall:
        reasons.append("重映射扇区 %d 个" % reall)
    if pend:
        reasons.append("待处理扇区 %d 个" % pend)
    if delta and delta > 0:
        reasons.append("较上次 +%d" % delta)
    if reasons:
        # 有计数但没给总体评估时也按计数判，不要因为缺 PASSED 就退回 unknown
        return "warn", reasons
    if not health:
        return "unknown", ["SMART 未提供总体评估"]
    return "ok", ["SMART 通过"]


def disk_scan_devices():
    """要巡检的物理盘：lsblk -d 只列整盘，排除分区 / loop / 只读 / 可移动介质。"""
    out, rc = run_cmd(["lsblk", "-b", "-J", "-d", "-o", "NAME,TYPE,SIZE,RO,RM,MODEL"], timeout=10)
    if rc != 0 or not out.strip():
        return []
    try:
        data = json.loads(out)
    except Exception:
        return []
    devs = []
    for b in data.get("blockdevices", []) or []:
        name = str(b.get("name") or "")
        if str(b.get("type") or "").lower() != "disk":
            continue
        if str(b.get("ro")) in ("1", "True", "true") or str(b.get("rm")) in ("1", "True", "true"):
            continue
        if not _DEV_NAME_RE.match(name):
            continue
        devs.append({"dev": name, "size": _nz(b.get("size")) or 0, "model": str(b.get("model") or "").strip()})
    return devs


def _health_row_rec(r):
    """disk_health 行 → smart_detail 同形状的 dict，供采集循环与详情面板复用。"""
    hrs = r.get("power_on_hours")
    return {
        "health": r.get("health") or "",
        "serial": r.get("serial") or "",
        "model2": r.get("model") or "",
        "temp_c": r.get("temp_c"),
        "power_on_hours": "" if hrs is None else str(hrs),
        "rpm": r.get("rpm") or "",
        "manufactured": r.get("manufactured") or "",
        "reallocated_sectors": r.get("defects"),
        "pending_sectors": r.get("pending_defects"),
        "uncorrectable": r.get("uncorr"),
        "scsi": (r.get("proto") or "") == "SAS",
    }


def preload_disk_health(db):
    """把库里上一次巡检结果预载进内存缓存，返回预载的盘数（幂等）。

    必须在采集线程开跑之前同步调用：_DISK_HEALTH_MEM 为空时，
    collect_disks_detail 会对每块盘补读一次 smart_detail（14 块盘 5~8 秒），
    冷启动首屏就空在那里等这 8 秒。库里本来就有上次的巡检结果，先读进来，
    首屏直接用，后台 60 秒后再刷新——不需要为此多做任何磁盘 IO。
    """
    if not db:
        return 0
    try:
        rows = db.disk_health_read() or {}
    except Exception:
        return 0
    if not rows:
        return 0
    try:
        last = max([float(r.get("scan_ts") or 0) for r in rows.values()] or [0])
        if last:
            _disk_scan_state["last_ts"] = last
    except Exception:
        pass
    n = 0
    for dev, r in (rows or {}).items():
        if not dev or r.get("standby") or dev in _DISK_HEALTH_MEM:
            continue
        rec = _health_row_rec(r)
        _DISK_HEALTH_MEM[dev] = rec
        # 温度一并预热，省掉首轮对每块盘的 smartctl -A（SAS 盘没有 hwmon）
        if rec.get("temp_c") is not None and dev not in _DISK_TEMP_CACHE:
            _DISK_TEMP_CACHE[dev] = rec["temp_c"]
            _DISK_TEMP_TS[dev] = time.time()
        n += 1
    return n


def disk_scan_once(db, config=None):
    """执行一次全盘巡检并入库。返回摘要，异常不外抛（线程里靠它活命）。"""
    if not is_linux():
        return {"ok": False, "error": "仅支持 Linux"}
    if not _DISK_SCAN_LOCK.acquire(False):
        return {"ok": False, "error": "已有巡检正在进行"}
    try:
        ts = time.time()
        _disk_scan_state["running"] = True
        try:
            prev = db.disk_health_read() if db else {}
        except Exception:
            prev = {}
        # 按序列号索引：设备名会随重启轮换，只有序列号能认出「同一块盘」
        prev_idx = prev_by_key(prev)
        items, skipped, errors = [], [], []
        for d in disk_scan_devices():
            dev = d["dev"]
            try:
                rec = smart_detail(dev) or {}
            except Exception as e:
                errors.append("%s 读取异常：%s" % (dev, e))
                continue
            # 顺手刷新按需读的缓存：巡检刚读到的数据，详情面板不必再跑一次 smartctl
            if rec and not rec.get("standby"):
                _SMART_CACHE[dev] = (ts, rec)
                _DISK_HEALTH_MEM[dev] = rec
            old = prev_row_for({"dev": dev, "serial": rec.get("serial")}, prev_idx) or {}
            if rec.get("standby"):
                # 休眠盘不唤醒：沿用上次分级与计数，只标记状态
                if old:
                    item = dict(old)
                    item.update({"dev": dev, "standby": True})
                    items.append(item)
                else:
                    items.append({"dev": dev, "standby": True, "grade": "unknown",
                                  "scan_ts": ts, "detail": "休眠中，尚未读取过"})
                skipped.append(dev)
                continue
            grade, reasons = grade_disk(rec, old if old else None)
            items.append({
                "dev": dev,
                "serial": rec.get("serial") or "",
                "model": rec.get("model2") or d.get("model") or "",
                "proto": "SAS" if rec.get("scsi") else "",
                "health": str(rec.get("health") or ""),
                "grade": grade,
                "defects": _nz(rec.get("reallocated_sectors")),
                "pending_defects": _nz(rec.get("pending_sectors")),
                "uncorr": _nz(rec.get("uncorrectable")),
                "temp_c": _nz(rec.get("temp_c")),
                "power_on_hours": _nz(rec.get("power_on_hours")),
                "rpm": str(rec.get("rpm") or ""),
                "manufactured": str(rec.get("manufactured") or ""),
                "standby": False,
                "scan_ts": ts,
                "detail": "；".join(reasons),
            })
        changed = []
        if db:
            try:
                changed = db.disk_health_save(items, prev)
            except Exception as e:
                errors.append("写库失败：%s" % e)
        # 巡检流水：**每次**巡检都留一行（disk_health_hist 只在有变化时记）。
        # 没变化也要记——「上周三巡检过一次，未见异常」本身就是有用的信息。
        diff = []
        try:
            diff = _scan_change_text(items, prev)
            if db:
                db.disk_scan_log_add(
                    ts, len(items), bool(diff),
                    "；".join(diff) if diff else "未见异常（%d 块盘分级与计数均无变化）" % len(items))
        except Exception:
            traceback.print_exc()
        summary = {
            "ok": True, "ts": ts, "total": len(items), "changed": changed,
            "skipped_standby": skipped, "errors": errors,
            "log": ({"changed": True, "text": "；".join(diff)} if diff else {"changed": False}),
            "counts": {g: sum(1 for i in items if i.get("grade") == g) for g in ("ok", "warn", "crit", "unknown")},
        }
        # 状态有变化才推送（新增 / 加重 / 恢复）；通知失败只记日志，不影响巡检结果
        try:
            note = notify_after_scan(items, ts, db, config)
        except Exception:
            traceback.print_exc()
            note = None
        if note:
            summary["notify"] = note
        # 巡检结果摘要推送（disk_scan_notify 开关）：每轮完成都推一条结果摘要
        try:
            note2 = notify_scan_summary(summary, config, db)
        except Exception:
            traceback.print_exc()
            note2 = None
        if note2:
            summary["notify_summary"] = note2
        _disk_scan_state.update({"last_ts": ts, "summary": summary, "error": ""})
        return summary
    except Exception as e:
        traceback.print_exc()
        _disk_scan_state["error"] = str(e)
        return {"ok": False, "error": str(e)}
    finally:
        _disk_scan_state["running"] = False
        _DISK_SCAN_LOCK.release()


class DiskScanner(threading.Thread):
    """巡检线程：按配置间隔全盘扫一遍，首次上电 60 秒后先补扫一次。

    60 秒延迟是刻意的：别让人刚装完/刚重启就看到一片「未巡检」，也不必等满一个周期。
    """

    STARTUP_DELAY = 60

    def __init__(self, db, config):
        super().__init__(daemon=True, name="fnmonitor-disk-scan")
        self.db = db
        self.config = config
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        # 重启后沿用库里上一次的巡检时间与结果：否则每次重启都会重新全盘扫一遍，
        # 而且首屏会退回到「只有前 8 块盘有 SMART」。正常情况下采集线程启动前
        # 已经预载过（见 preload_disk_health），这里只是兜底，幂等。
        try:
            preload_disk_health(self.db)
        except Exception:
            pass
        startup = self.STARTUP_DELAY
        while not self._stop.is_set():
            try:
                hours = disk_scan_interval_h(self.config)
                if hours <= 0:
                    if self._stop.wait(60):
                        return
                    continue
                last = float(_disk_scan_state.get("last_ts") or 0)
                if last:
                    remain = last + hours * 3600 - time.time()
                    if remain > 0:
                        # 分段睡，配置改了（间隔调短/关闭）能很快生效
                        if self._stop.wait(min(remain, 300)):
                            return
                        continue
                elif startup:
                    if self._stop.wait(startup):
                        return
                    startup = 0
                    continue
                disk_scan_once(self.db, self.config)
            except Exception:
                traceback.print_exc()
                if self._stop.wait(300):
                    return


# ---------------------------------------------------------------------------
# 硬盘告警通知（SMTP 邮件 / Server酱，移植自 sashealth）
# ---------------------------------------------------------------------------
# 只在巡检发现状态变化时发一条：新增故障 / 故障加重 / 已恢复。同一块盘的同一
# 状态不重复发；发送失败不落「已通知」状态，下一轮巡检自动重试。休眠盘（沿用
# 上次分级）不参与判定，避免把「没读到」误报成故障。
# 配置独立存放在 notify.json（0600），不进 config.json，也不经过 /api/config
# 回传——授权码 / SendKey 只写不读，前端只知道「是否已填」。
NOTIFY_FILE = "notify.json"
NOTIFY_STATE_FILE = "notify_state.json"
NOTIFY_PROVIDERS = (
    ("qq", "QQ 邮箱", "smtp.qq.com", 465, "ssl"),
    ("163", "163 邮箱", "smtp.163.com", 465, "ssl"),
    ("126", "126 邮箱", "smtp.126.com", 465, "ssl"),
    ("exmail", "腾讯企业邮", "smtp.exmail.qq.com", 465, "ssl"),
    ("outlook", "Outlook / Office365", "smtp.office365.com", 587, "starttls"),
    ("custom", "自定义", "", 465, "ssl"),
)
# 通知配置：统一渠道列表模式。channels 是 [{id,type,name,enabled,config:{...}}]
# 每个渠道的 config 按 type 不同而不同（见 NOTIFY_CHANNEL_CONFIG_DEFAULTS）。
NOTIFY_DEFAULT = {
    "channels": [],
    # 硬件告警（SEL 硬件日志 + iDRAC 实时风扇/温度/电源）单独一组：
    # 默认关闭，开启了也只在你指定的时刻统一发一封，恢复的不发、没恢复的才发
    "hw_enabled": 0, "hw_time": "08:00",
    # 全局通知设置
    "notify_title_prefix": "fnMonitor",
    "notify_dnd_enabled": 0, "notify_dnd_start": "23:00",
    "notify_dnd_end": "08:00", "notify_minimal": 0,
    # 定时推送报告
    "report_enabled": 0,
    "report_detail": "detail",  # brief=简略 / detail=详细
    "report_schedule": {"type": "daily", "time": "08:00", "weekday": 0, "day": 1, "interval_minutes": 60},
    "report_modules": ["system", "cpu", "memory", "disk", "network"],
    "report_last_sent": 0,
}

# 渠道类型 → 中文标签
NOTIFY_CHANNEL_TYPE_LABELS = {
    "mail": "邮件",
    "sct": "Server酱",
    "wechat": "企业微信群机器人",
    "dingtalk": "钉钉群机器人",
    "feishu": "飞书群机器人",
    "bark": "Bark",
    "pushplus": "PushPlus",
    "wxpusher": "WxPusher",
    "webhook": "通用Webhook",
    "wecom_app": "企业微信应用",
}

# 每个渠道类型的 config 默认值与字段定义（label 给前端用，secret 标记保密字段）
# template：自定义消息内容模板，留空用各渠道默认格式。占位符：{title}{content}{text}{time}
NOTIFY_CHANNEL_CONFIG_DEFAULTS = {
    "mail": {"provider": "qq", "host": "smtp.qq.com", "port": 465, "secure": "ssl",
             "user": "", "password": "", "to": "", "template": ""},
    "sct": {"key": "", "template": ""},
    "wechat": {"url": "", "msg_type": "markdown", "template": ""},
    "dingtalk": {"url": "", "secret": "", "msg_type": "markdown", "template": ""},
    "feishu": {"url": "", "secret": "", "keyword": "", "msg_type": "text", "template": ""},
    "bark": {"url": "", "icon": "", "sound": "", "group": "", "jump_url": "", "template": ""},
    "pushplus": {"token": "", "channel": "wechat", "template": "txt", "topic": "", "option": "",
                 "msg_template": ""},
    "wxpusher": {"spt": "", "template": ""},
    "webhook": {"url": "", "method": "POST", "content_type": "json", "headers": "", "body": ""},
    "wecom_app": {"corp_id": "", "corp_secret": "", "agent_id": "",
                  "to_user": "@all", "to_party": "", "to_tag": "", "msg_type": "text",
                  "template": ""},
}

# 每个渠道类型中属于保密的 config 字段（只写不读，前端只给「是否已填」）
NOTIFY_CHANNEL_SECRET_KEYS = {
    "mail": ["password"],
    "sct": ["key"],
    "wechat": ["url"],
    "dingtalk": ["url", "secret"],
    "feishu": ["url", "secret"],
    "bark": ["url"],
    "pushplus": ["token"],
    "wxpusher": ["spt"],
    "webhook": ["url"],
    "wecom_app": ["corp_secret"],
}

# 渠道类型 → 发送函数名（用字符串便于测试 mock）
NOTIFY_CHANNEL_SEND_FUNCS = {
    "mail": "notify_mail_send",
    "sct": "notify_sct_send",
    "wechat": "notify_wechat_send",
    "dingtalk": "notify_dingtalk_send",
    "feishu": "notify_feishu_send",
    "bark": "notify_bark_send",
    "pushplus": "notify_pushplus_send",
    "wxpusher": "notify_wxpusher_send",
    "webhook": "notify_webhook_send",
    "wecom_app": "notify_wecom_app_send",
}
GRADE_LABEL = {"ok": "正常", "warn": "留意", "crit": "故障", "unknown": "未知"}

# 同一条硬件告警一直没恢复时，隔多久再提醒一次（天）
HW_REMIND_DAYS = 7
# 发送失败后的退避：避免采集线程每 10 秒重试一次把SMTP打爆
HW_RETRY_GAP = 600

# ---- 定时推送报告 ----
# 可选推送模块：key → (中文标签, 分类)
REPORT_MODULES = {
    "system":   ("系统信息", "系统"),
    "cpu":      ("CPU", "系统"),
    "memory":   ("内存", "系统"),
    "load":     ("负载", "系统"),
    "gpu":      ("显卡", "系统"),
    "disk":     ("硬盘状态", "存储"),
    "smart":    ("SMART 健康", "存储"),
    "storage":  ("存储池/阵列", "存储"),
    "network":  ("网络", "网络"),
    "temp":     ("温度", "散热"),
    "fan":      ("风扇", "散热"),
    "power":    ("功耗与电费", "功耗"),
    "docker":   ("Docker 容器", "容器"),
    "vms":      ("虚拟机", "容器"),
    "idrac":    ("iDRAC 硬件", "硬件"),
    "ups":      ("UPS", "硬件"),
    "weather":  ("天气", "其他"),
}
REPORT_MODULE_ORDER = ["system", "cpu", "memory", "load", "gpu",
                       "disk", "smart", "storage",
                       "network", "temp", "fan", "power",
                       "docker", "vms",
                       "idrac", "ups",
                       "weather"]
# 推送周期类型
REPORT_SCHEDULE_TYPES = {
    "hourly":   "每小时",
    "daily":    "每天",
    "weekly":   "每周",
    "monthly":  "每月",
    "interval": "自定义间隔",
}
# 报告发送失败退避（秒）
REPORT_RETRY_GAP = 600


def notify_hw_time(cfg):
    """解析 hw_time（HH:MM）→ (时, 分)。非法值回落 08:00。"""
    raw = str((cfg or {}).get("hw_time") or "").strip()
    m = re.match(r"^(\d{1,2})\s*:\s*(\d{1,2})$", raw)
    if not m:
        return 8, 0
    h, mi = int(m.group(1)), int(m.group(2))
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        return 8, 0
    return h, mi


def _notify_migrate_legacy(user):
    """把旧版扁平配置（enabled/wechat_webhook_url/...）迁移为统一 channels 列表。

    旧格式每个渠道一个 xxx_enabled 开关 + xxx_url 等字段；新格式统一收进
    channels 数组，每项 {id,type,name,enabled,config:{...}}。迁移时只把已填了
    地址/Token 的渠道纳入（避免产生一堆空壳）。
    """
    channels = []
    onoff = lambda x: 1 if str(x).lower() in ("1", "true", "on") else 0
    _url = lambda k: re.sub(r"[\x00-\x1f\x7f]", "", str(user.get(k) or "")).strip()[:512]

    if user.get("password") or user.get("user") or user.get("to"):
        ch = {"id": "ch_mail", "type": "mail", "name": "邮件",
              "enabled": onoff(user.get("enabled")),
              "config": {"provider": str(user.get("provider") or "qq"),
                         "host": str(user.get("host") or ""),
                         "port": int(user.get("port") or 465),
                         "secure": str(user.get("secure") or "ssl"),
                         "user": str(user.get("user") or ""),
                         "password": str(user.get("password") or ""),
                         "to": str(user.get("to") or "")}}
        channels.append(ch)
    if user.get("sct_key"):
        channels.append({"id": "ch_sct", "type": "sct", "name": "Server酱",
                         "enabled": onoff(user.get("sct_enabled")),
                         "config": {"key": _url("sct_key")}})
    if user.get("wechat_webhook_url"):
        channels.append({"id": "ch_wechat", "type": "wechat", "name": "企业微信群机器人",
                         "enabled": onoff(user.get("wechat_webhook_enabled")),
                         "config": {"url": _url("wechat_webhook_url"), "msg_type": "markdown"}})
    if user.get("dingtalk_webhook_url"):
        channels.append({"id": "ch_dingtalk", "type": "dingtalk", "name": "钉钉群机器人",
                         "enabled": onoff(user.get("dingtalk_webhook_enabled")),
                         "config": {"url": _url("dingtalk_webhook_url"),
                                    "secret": _url("dingtalk_webhook_secret"),
                                    "msg_type": "markdown"}})
    if user.get("feishu_webhook_url"):
        channels.append({"id": "ch_feishu", "type": "feishu", "name": "飞书群机器人",
                         "enabled": onoff(user.get("feishu_webhook_enabled")),
                         "config": {"url": _url("feishu_webhook_url"), "msg_type": "text"}})
    if user.get("bark_url"):
        channels.append({"id": "ch_bark", "type": "bark", "name": "Bark",
                         "enabled": onoff(user.get("bark_enabled")),
                         "config": {"url": _url("bark_url"),
                                    "icon": _url("bark_icon"),
                                    "sound": str(user.get("bark_sound") or "").strip()[:128],
                                    "group": str(user.get("bark_group") or "").strip()[:128],
                                    "jump_url": _url("bark_jump_url")}})
    if user.get("pushplus_token"):
        channels.append({"id": "ch_pushplus", "type": "pushplus", "name": "PushPlus",
                         "enabled": onoff(user.get("pushplus_enabled")),
                         "config": {"token": _url("pushplus_token"),
                                    "channel": str(user.get("pushplus_channel") or "wechat"),
                                    "template": str(user.get("pushplus_template") or "txt"),
                                    "topic": _url("pushplus_topic"),
                                    "option": _url("pushplus_option")}})
    if user.get("webhook_url"):
        channels.append({"id": "ch_webhook", "type": "webhook", "name": "通用Webhook",
                         "enabled": onoff(user.get("webhook_enabled")),
                         "config": {"url": _url("webhook_url"),
                                    "method": str(user.get("webhook_method") or "POST").upper(),
                                    "content_type": str(user.get("webhook_content_type") or "json").lower(),
                                    "headers": str(user.get("webhook_headers") or "")[:2048],
                                    "body": str(user.get("webhook_body") or "")[:2048]}})
    if user.get("wecom_app_corp_id") or user.get("wecom_app_agent_id"):
        channels.append({"id": "ch_wecom_app", "type": "wecom_app", "name": "企业微信应用",
                         "enabled": onoff(user.get("wecom_app_enabled")),
                         "config": {"corp_id": _url("wecom_app_corp_id"),
                                    "corp_secret": _url("wecom_app_corp_secret"),
                                    "agent_id": _url("wecom_app_agent_id"),
                                    "to_user": _url("wecom_app_to_user") or "@all",
                                    "to_party": _url("wecom_app_to_party"),
                                    "to_tag": _url("wecom_app_to_tag"),
                                    "msg_type": "text"}})
    return channels


def _notify_clean_channel(ch):
    """规范化单个渠道：补齐默认 config、去控制字符、限长。"""
    if not isinstance(ch, dict):
        return None
    ctype = str(ch.get("type") or "").strip()
    if ctype not in NOTIFY_CHANNEL_CONFIG_DEFAULTS:
        return None
    defaults = NOTIFY_CHANNEL_CONFIG_DEFAULTS[ctype]
    config = dict(defaults)
    src = ch.get("config") or {}
    if isinstance(src, dict):
        for k in defaults:
            if k in src:
                config[k] = src[k]
    onoff = lambda x: 1 if str(x).lower() in ("1", "true", "on") else 0
    clean = {"id": str(ch.get("id") or ("ch_%s" % ctype))[:64],
             "type": ctype,
             "name": clean_text(ch.get("name") or NOTIFY_CHANNEL_TYPE_LABELS.get(ctype, ctype), 32),
             "enabled": onoff(ch.get("enabled")),
             "config": config}
    return clean


def notify_load(data_dir):
    """读 notify.json；缺字段回落默认值，格式错误不影响其余字段。

    支持两种格式：
    - 新格式：{channels:[...], hw_enabled, ...}
    - 旧格式（扁平）：自动调用 _notify_migrate_legacy 迁移为 channels
    """
    cfg = dict(NOTIFY_DEFAULT)
    if not data_dir:
        return cfg
    try:
        with open(os.path.join(data_dir, NOTIFY_FILE), "r", encoding="utf-8", errors="ignore") as f:
            user = json.load(f)
        if not isinstance(user, dict):
            user = {}
    except Exception:
        user = {}
    # 渠道列表：新格式直接读，旧格式迁移
    if isinstance(user.get("channels"), list):
        channels = []
        for ch in user["channels"]:
            cleaned = _notify_clean_channel(ch)
            if cleaned:
                channels.append(cleaned)
        cfg["channels"] = channels
    else:
        cfg["channels"] = _notify_migrate_legacy(user)
    onoff = lambda x: 1 if str(x).lower() in ("1", "true", "on") else 0
    for k in ("hw_enabled", "notify_dnd_enabled", "notify_minimal"):
        if k in user:
            cfg[k] = onoff(user[k])
    if "hw_time" in user:
        hh, mm = notify_hw_time({"hw_time": user["hw_time"]})
        cfg["hw_time"] = "%02d:%02d" % (hh, mm)
    # 全局通知设置
    if "notify_title_prefix" in user:
        cfg["notify_title_prefix"] = clean_text(user["notify_title_prefix"], 32) or "fnMonitor"
    if "update_download_dir" in user:
        v = str(user.get("update_download_dir") or "").strip()
        cfg["update_download_dir"] = v if v.startswith("/") else ""
    for k in ("notify_dnd_start", "notify_dnd_end"):
        if k in user:
            hh, mm = notify_hw_time({"hw_time": user[k]})
            cfg[k] = "%02d:%02d" % (hh, mm)
    # 定时推送报告
    if "report_enabled" in user:
        cfg["report_enabled"] = onoff(user["report_enabled"])
    if isinstance(user.get("report_schedule"), dict):
        sch = dict(cfg.get("report_schedule") or {})
        sch.update({k: v for k, v in user["report_schedule"].items() if k in ("type", "time", "weekday", "day", "interval_minutes")})
        cfg["report_schedule"] = sch
    if isinstance(user.get("report_modules"), list):
        mods = [str(m).strip() for m in user["report_modules"] if str(m).strip() in REPORT_MODULES]
        cfg["report_modules"] = mods or list(NOTIFY_DEFAULT["report_modules"])
    rd = str(user.get("report_detail") or "").strip().lower()
    cfg["report_detail"] = rd if rd in ("brief", "detail") else NOTIFY_DEFAULT["report_detail"]
    for k in ("report_last_sent", "report_last_fail"):
        if k in user:
            try:
                cfg[k] = float(user[k])
            except Exception:
                pass
    return cfg


def notify_public(cfg):
    """对外配置：保密字段（密码 / URL / Token）换成「是否已填」，绝不回传明文。"""
    out = {k: v for k, v in cfg.items() if k != "channels"}
    pub_channels = []
    for ch in (cfg.get("channels") or []):
        ctype = ch.get("type")
        config = ch.get("config") or {}
        secrets = NOTIFY_CHANNEL_SECRET_KEYS.get(ctype, [])
        pub_cfg = {k: v for k, v in config.items() if k not in secrets}
        for sk in secrets:
            pub_cfg[sk + "_set"] = bool(config.get(sk))
        pub_channels.append({"id": ch.get("id"), "type": ctype,
                             "name": ch.get("name"), "enabled": ch.get("enabled"),
                             "config": pub_cfg})
    out["channels"] = pub_channels
    return out


def notify_save(data_dir, data, cur=None):
    """保存通知配置：channels 列表 + 全局设置。

    保密字段（密码 / URL / Token）空串表示「不修改」，需从已保存配置中保留原值；
    想清除请在该渠道 config 里传 clear_<field>。
    """
    cfg = dict(cur) if cur else notify_load(data_dir)
    onoff = lambda x: 1 if str(x).lower() in ("1", "true", "on") else 0

    # 全局设置
    for k in ("hw_enabled", "notify_dnd_enabled", "notify_minimal"):
        if k in data:
            cfg[k] = onoff(data[k])
    if "hw_time" in data:
        hh, mm = notify_hw_time({"hw_time": data["hw_time"]})
        cfg["hw_time"] = "%02d:%02d" % (hh, mm)
    if "notify_title_prefix" in data:
        cfg["notify_title_prefix"] = clean_text(data["notify_title_prefix"], 32) or "fnMonitor"
    for k in ("notify_dnd_start", "notify_dnd_end"):
        if k in data:
            hh, mm = notify_hw_time({"hw_time": data[k]})
            cfg[k] = "%02d:%02d" % (hh, mm)

    # 定时推送报告
    if "report_enabled" in data:
        cfg["report_enabled"] = onoff(data["report_enabled"])
    if "report_schedule" in data and isinstance(data["report_schedule"], dict):
        old_sch = dict(cfg.get("report_schedule") or {})
        sch = dict(old_sch)
        src = data["report_schedule"]
        t = str(src.get("type") or "daily").strip()
        if t in REPORT_SCHEDULE_TYPES:
            sch["type"] = t
        if "time" in src:
            hh, mm = notify_hw_time({"hw_time": src["time"]})
            sch["time"] = "%02d:%02d" % (hh, mm)
        if "weekday" in src:
            try:
                sch["weekday"] = max(0, min(6, int(src["weekday"])))
            except Exception:
                pass
        if "day" in src:
            try:
                sch["day"] = max(1, min(31, int(src["day"])))
            except Exception:
                pass
        if "interval_minutes" in src:
            try:
                sch["interval_minutes"] = max(1, min(10080, int(src["interval_minutes"])))
            except Exception:
                pass
        cfg["report_schedule"] = sch
        # 调度变了 → 清掉上次发送时间，让新时间点当天就能触发
        # （否则 daily/weekly/monthly 会因「今天已发过」而等到下一个周期）
        if sch != old_sch:
            cfg.pop("report_last_sent", None)
            cfg.pop("report_last_fail", None)
    if "report_modules" in data and isinstance(data["report_modules"], list):
        mods = [str(m).strip() for m in data["report_modules"] if str(m).strip() in REPORT_MODULES]
        cfg["report_modules"] = mods or list(NOTIFY_DEFAULT["report_modules"])
    if "report_detail" in data:
        rd = str(data["report_detail"] or "").strip().lower()
        cfg["report_detail"] = rd if rd in ("brief", "detail") else NOTIFY_DEFAULT["report_detail"]

    # 渠道列表
    old_channels = {ch.get("id"): ch for ch in (cfg.get("channels") or [])}
    new_channels = []
    for ch in (data.get("channels") or []):
        cleaned = _notify_clean_channel(ch)
        if not cleaned:
            continue
        ctype = cleaned["type"]
        secrets = NOTIFY_CHANNEL_SECRET_KEYS.get(ctype, [])
        old = old_channels.get(cleaned["id"]) or {}
        old_cfg = old.get("config") or {}
        # 保密字段：前端传空串表示不改，保留已保存的原值
        for sk in secrets:
            if not cleaned["config"].get(sk):
                cleaned["config"][sk] = old_cfg.get(sk) or ""
            # 显式清除
            if ch.get("config", {}).get("clear_" + sk):
                cleaned["config"][sk] = ""
        # 端口校验（在 provider 预设覆盖之前，避免坏端口被预设值盖掉）
        if ctype == "mail":
            try:
                cleaned["config"]["port"] = max(1, min(65535, int(cleaned["config"].get("port") or 465)))
            except Exception:
                return cfg, "邮件端口须为 1–65535 的整数"
        # mail 的 provider 预设：选了预设就把 host/port/secure 带过来
        if ctype == "mail":
            p = str(cleaned["config"].get("provider") or "qq")
            known = [x[0] for x in NOTIFY_PROVIDERS]
            if p not in known:
                cleaned["config"]["provider"] = "qq"
                p = "qq"
            if p in known:
                for pid, _l, host, port, sec in NOTIFY_PROVIDERS:
                    if pid == p and host:
                        cleaned["config"]["host"] = host
                        cleaned["config"]["port"] = port
                        cleaned["config"]["secure"] = sec
        new_channels.append(cleaned)
    cfg["channels"] = new_channels

    # 校验：开启的渠道必须有必要配置
    for ch in new_channels:
        if not ch.get("enabled"):
            continue
        ctype = ch["type"]
        c = ch["config"]
        if ctype == "mail":
            miss = [n for n, v in (("SMTP 服务器", c.get("host")), ("发件账号", c.get("user")),
                                   ("授权码", c.get("password")), ("收件人", c.get("to"))) if not v]
            if miss:
                return cfg, "%s 已开启但缺少：%s" % (ch.get("name") or "邮件", "、".join(miss))
        elif ctype == "sct":
            if not c.get("key"):
                return cfg, "%s 已开启但缺少 SendKey" % (ch.get("name") or "Server酱")
        elif ctype == "wxpusher":
            if not _wxpusher_spt(c):
                return cfg, "请填写以 SPT_ 开头的 WxPusher 个人推送令牌"
        elif ctype in ("wechat", "dingtalk", "feishu", "bark", "pushplus", "webhook"):
            key_field = "url" if ctype != "pushplus" else "token"
            if not c.get(key_field):
                label = {"wechat": "Webhook 地址", "dingtalk": "Webhook 地址",
                         "feishu": "Webhook 地址", "bark": "地址",
                         "pushplus": "Token", "webhook": "Webhook 地址"}[ctype]
                return cfg, "%s 已开启但缺少%s" % (ch.get("name") or ctype, label)
        elif ctype == "wecom_app":
            miss = [n for n, v in (("CorpID", c.get("corp_id")),
                                   ("Secret", c.get("corp_secret")),
                                   ("AgentId", c.get("agent_id"))) if not v]
            if miss:
                return cfg, "%s 已开启但缺少：%s" % (ch.get("name") or "企业微信应用", "、".join(miss))

    write_json_secure(os.path.join(data_dir, NOTIFY_FILE), cfg)
    return cfg, ""


def notify_short_err(msg):
    """把 SMTP / HTTP 的原始报错翻成一句能看懂的话。"""
    m = (msg or "").strip().replace("\n", " ")
    low = m.lower()
    # 各渠道自己拼的 HTTP 错误已带状态码与响应体（如 Gotify 的字段类型错误），原样保留
    if low.startswith("http ") or "http " in low[:6]:
        return m[:180]
    if "auth" in low or "535" in m or "username and password" in low:
        return "认证失败（账号或授权码错误）"
    if "timed out" in low or "timeout" in low:
        return "连接超时"
    if "getaddrinfo" in low or "name or service not known" in low or "11001" in m:
        return "无法解析服务器地址"
    if "refused" in low:
        return "服务器拒绝连接"
    if "550" in m or "recipient" in low:
        return "收件人被拒"
    if "ssl" in low or "certificate" in low:
        return "SSL/TLS 握手失败"
    if "unreachable" in low:
        return "网络不可达"
    if "400" in m or "bad request" in low or "401" in m or "403" in m or "404" in m:
        return "请求被服务器拒绝（HTTP 4xx，请检查 URL / Token / Content-Type）"
    if "证书" in m or "certificate" in m:
        return "SSL/TLS 握手失败"
    return (m[:60] + "…") if len(m) > 60 else (m or "未知错误")


def notify_mail_send(ch, subject, body):
    """发一封纯文本邮件。ch 是渠道对象，配置在 ch['config']。返回 (成功, 错误描述)。"""
    import smtplib
    from email.mime.text import MIMEText
    from email.header import Header
    c = ch.get("config") or {}
    host = (c.get("host") or "").strip()
    user = (c.get("user") or "").strip()
    pwd = c.get("password") or ""
    sender = (c.get("sender") or "").strip() or user
    to = (c.get("to") or "").strip()
    if not host or not user or not pwd or not to:
        return False, "配置不完整（缺少服务器 / 账号 / 授权码 / 收件人）"
    try:
        port = int(c.get("port") or 465)
    except Exception:
        port = 465
    sec = str(c.get("secure") or "ssl").lower()
    # 自定义模板：覆盖默认正文（subject 仍作邮件标题）
    tpl = (c.get("template") or "").strip()
    send_body = _notify_render_body(tpl, subject, body) if tpl else body
    msg = MIMEText(send_body, "plain", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = sender
    msg["To"] = to
    srv = None
    try:
        if sec == "ssl":
            srv = smtplib.SMTP_SSL(host, port, timeout=15)
        else:
            srv = smtplib.SMTP(host, port, timeout=15)
            if sec == "starttls":
                srv.starttls()
        srv.login(user, pwd)
        rcpts = [x.strip() for x in to.split(",") if x.strip()]
        srv.sendmail(sender, rcpts, msg.as_string())
        return True, ""
    except Exception as e:
        return False, str(e)
    finally:
        if srv is not None:
            try:
                srv.quit()
            except Exception:
                pass


def notify_sct_send(ch, title, desp):
    """Server酱：POST https://sctapi.ftqq.com/<SendKey>.send。返回 (成功, 错误描述)。"""
    c = ch.get("config") or {}
    key = (c.get("key") or "").strip()
    if not key:
        return False, "未配置 SendKey"
    url = "https://sctapi.ftqq.com/%s.send" % key
    # 自定义模板：覆盖默认正文（title 仍作消息标题）
    tpl = (c.get("template") or "").strip()
    send_desp = _notify_render_body(tpl, title, desp) if tpl else desp
    data = urllib.parse.urlencode({"title": title, "desp": send_desp}).encode()
    try:
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", "replace")
        try:
            j = json.loads(raw)
        except Exception:
            j = {}
        if j.get("code") == 0:
            return True, ""
        return False, str(j.get("message") or raw[:80] or "未知错误")
    except Exception as e:
        return False, str(e)


def _notify_post_json(url, payload, timeout=15):
    """统一的 JSON POST 工具，返回 (响应体字符串, 错误描述)。错误时响应体为空。"""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=body, method="POST")
        req.add_header("Content-Type", "application/json; charset=utf-8")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace"), ""
    except urllib.error.HTTPError as e:
        return "", "HTTP %d：%s" % (e.code, (e.reason or "")[:80])
    except Exception as e:
        return "", str(e)


def notify_wechat_send(ch, subject, body):
    """企业微信群机器人 Webhook：支持 text / markdown 两种消息类型。返回 (成功, 错误描述)。"""
    c = ch.get("config") or {}
    url = (c.get("url") or "").strip()
    if not url:
        return False, "未配置企业微信 Webhook 地址"
    msg_type = (c.get("msg_type") or "markdown").strip().lower()
    if msg_type not in ("text", "markdown"):
        msg_type = "markdown"
    # 自定义模板：覆盖默认的「标题加粗 + 正文」组合
    tpl = (c.get("template") or "").strip()
    if tpl:
        content = _notify_render_body(tpl, subject, body)
    elif msg_type == "markdown":
        # 企微 markdown 不支持整段换行，用 \n 转义；标题单独一行加粗
        content = "**%s**\n%s" % (subject, body.replace("\r\n", "\n"))
    else:
        content = "%s\n%s" % (subject, body)
    if msg_type == "markdown":
        payload = {"msgtype": "markdown", "markdown": {"content": content}}
    else:
        payload = {"msgtype": "text", "text": {"content": content}}
    raw, err = _notify_post_json(url, payload)
    if err:
        return False, err
    try:
        j = json.loads(raw)
    except Exception:
        j = {}
    if j.get("errcode") == 0:
        return True, ""
    return False, str(j.get("errmsg") or raw[:80] or "未知错误")


def notify_dingtalk_send(ch, subject, body):
    """钉钉群机器人 Webhook：支持 text / markdown，支持加签。返回 (成功, 错误描述)。"""
    import hmac
    import hashlib
    import base64
    c = ch.get("config") or {}
    url = (c.get("url") or "").strip()
    if not url:
        return False, "未配置钉钉 Webhook 地址"
    secret = (c.get("secret") or "").strip()
    # 加签：timestamp + "\n" + secret 做 HMAC-SHA256，base64 后 urlencode
    if secret:
        ts = str(int(time.time() * 1000))
        string_to_sign = "%s\n%s" % (ts, secret)
        hmac_code = hmac.new(secret.encode("utf-8"),
                             string_to_sign.encode("utf-8"),
                             digestmod=hashlib.sha256).digest()
        sign = urllib.parse.quote_plus(base64.b64encode(hmac_code))
        sep = "&" if "?" in url else "?"
        url = "%s%stimestamp=%s&sign=%s" % (url, sep, ts, sign)
    msg_type = (c.get("msg_type") or "markdown").strip().lower()
    if msg_type not in ("text", "markdown"):
        msg_type = "markdown"
    # 自定义模板：覆盖默认的「### 标题 + 正文」组合
    tpl = (c.get("template") or "").strip()
    if tpl:
        text = _notify_render_body(tpl, subject, body)
    elif msg_type == "markdown":
        text = "### %s\n\n%s" % (subject, body.replace("\r\n", "\n"))
    else:
        text = "%s\n%s" % (subject, body)
    if msg_type == "markdown":
        payload = {"msgtype": "markdown", "markdown": {"title": subject, "text": text}}
    else:
        payload = {"msgtype": "text", "text": {"content": text}}
    raw, err = _notify_post_json(url, payload)
    if err:
        return False, err
    try:
        j = json.loads(raw)
    except Exception:
        j = {}
    if j.get("errcode") == 0:
        return True, ""
    return False, str(j.get("errmsg") or raw[:80] or "未知错误")


def _feishu_err_message(j, raw):
    """飞书返回码 → 能照着处理的提示（调用方还会再过一遍 notify_short_err）。"""
    try:
        code = int(j.get("code"))
    except (TypeError, ValueError):
        code = None
    hints = {
        19001: "飞书参数不合法：请检查渠道配置",
        19002: "飞书参数错误：请确认地址是「自定义机器人」Webhook 且完整未被截断",
        19021: "飞书签名校验失败：请填写机器人安全设置里的加签密钥",
        19024: "飞书关键词校验失败：请把机器人的自定义关键词填到「关键词」里",
        9499: "飞书请求过于频繁（限流），请稍后重试",
    }
    if code in hints:
        return hints[code]
    msg = str(j.get("msg") or j.get("StatusMessage") or "").strip()
    return "飞书返回 %s：%s" % (code if code is not None else "?", msg or raw[:60] or "未知错误")


def notify_feishu_send(ch, subject, body):
    """飞书群机器人 Webhook：支持 text / post（富文本）两种消息类型。

    安全设置：签名校验（secret）按飞书算法在 body 里带 timestamp + sign；
    自定义关键词（keyword）会在消息开头自动补一条，避免「关键词不匹配」。
    返回 (成功, 错误描述)。
    """
    import base64
    import hashlib
    import hmac
    c = ch.get("config") or {}
    url = (c.get("url") or "").strip()
    if not url:
        return False, "未配置飞书 Webhook 地址"
    msg_type = (c.get("msg_type") or "text").strip().lower()
    if msg_type not in ("text", "post", "markdown"):
        msg_type = "text"
    keyword = (c.get("keyword") or "").strip()
    # 自定义模板：覆盖默认的「标题 + 正文」组合
    tpl = (c.get("template") or "").strip()
    if tpl:
        rendered = _notify_render_body(tpl, subject, body)
        if msg_type == "post":
            lines = rendered.replace("\r\n", "\n").split("\n")
            if keyword and keyword not in rendered:
                lines = [keyword] + lines
            content = [[{"tag": "text", "text": line}] for line in lines if line]
            payload = {"msg_type": "post", "content": {
                "post": {"zh_cn": {"title": subject, "content": content}}}}
        else:
            if keyword and keyword not in rendered:
                rendered = "%s\n%s" % (keyword, rendered)
            payload = {"msg_type": "text", "content": {"text": rendered}}
    elif msg_type == "post":
        # 飞书 post 富文本：title + content 二维数组
        lines = body.replace("\r\n", "\n").split("\n")
        if keyword and keyword not in body:
            lines = [keyword] + lines
        content = [[{"tag": "text", "text": line}] for line in lines if line]
        payload = {"msg_type": "post", "content": {
            "post": {"zh_cn": {"title": subject, "content": content}}}}
    else:
        # 飞书 text 类型实际不支持 markdown，markdown 也回退到 text
        text = "%s\n%s" % (subject, body)
        if keyword and keyword not in text:
            text = "%s\n%s" % (keyword, text)
        payload = {"msg_type": "text", "content": {"text": text}}
    # 签名校验：飞书算法是 HMAC-SHA256(key=timestamp+"\n"+secret, msg="")，再 base64
    secret = (c.get("secret") or "").strip()
    if secret:
        ts = str(int(time.time()))
        string_to_sign = "%s\n%s" % (ts, secret)
        sign = base64.b64encode(hmac.new(string_to_sign.encode("utf-8"), b"",
                                         digestmod=hashlib.sha256).digest()).decode("utf-8")
        payload["timestamp"] = ts
        payload["sign"] = sign
    raw, err = _notify_post_json(url, payload)
    if err:
        return False, err
    try:
        j = json.loads(raw)
    except Exception:
        j = {}
    # 飞书响应有两种：{"code":0,"msg":"success"} 或 {"StatusCode":0,"StatusMessage":"success"}
    if j.get("code") == 0 or j.get("StatusCode") == 0:
        return True, ""
    return False, _feishu_err_message(j, raw)


def notify_bark_send(ch, subject, body):
    """Bark：POST 标题 + 正文到用户的 Bark 推送地址，支持 icon/sound/group/url。返回 (成功, 错误描述)。"""
    c = ch.get("config") or {}
    url = (c.get("url") or "").strip()
    if not url:
        return False, "未配置 Bark 地址"
    url = url.rstrip("/")
    # 自定义模板：覆盖默认正文
    tpl = (c.get("template") or "").strip()
    send_body = _notify_render_body(tpl, subject, body) if tpl else body
    payload = {"title": subject, "body": send_body}
    for k in ("icon", "sound", "group", "jump_url"):
        v = (c.get(k) or "").strip()
        if v:
            payload[k if k != "jump_url" else "url"] = v
    raw, err = _notify_post_json(url, payload)
    if err:
        return False, err
    try:
        j = json.loads(raw)
    except Exception:
        j = {}
    if j.get("code") == 200:
        return True, ""
    return False, str(j.get("message") or raw[:80] or "未知错误")


def notify_pushplus_send(ch, subject, body):
    """PushPlus：POST 到 pushplus.plus/send，支持多渠道（wechat/app/extension/webhook/...）。返回 (成功, 错误描述)。"""
    c = ch.get("config") or {}
    token = (c.get("token") or "").strip()
    if not token:
        return False, "未配置 PushPlus Token"
    # 自定义内容模板：覆盖默认正文（subject 仍作消息标题）
    msg_tpl = (c.get("msg_template") or "").strip()
    content = _notify_render_body(msg_tpl, subject, body) if msg_tpl else body
    payload = {"token": token, "title": subject, "content": content}
    channel = (c.get("channel") or "wechat").strip()
    if channel in ("wechat", "app", "extension", "webhook", "clawbot",
                   "cmcc", "qq", "cp", "mail"):
        payload["channel"] = channel
    # PushPlus 的 template 是消息格式（txt/html/markdown/json），不是内容模板
    fmt = (c.get("template") or "txt").strip()
    if fmt in ("txt", "html", "markdown", "json"):
        payload["template"] = fmt
    else:
        payload["template"] = "txt"
    topic = (c.get("topic") or "").strip()
    if topic:
        payload["topic"] = topic
    option = (c.get("option") or "").strip()
    if option:
        payload["option"] = option
    raw, err = _notify_post_json("https://www.pushplus.plus/send", payload)
    if err:
        return False, err
    try:
        j = json.loads(raw)
    except Exception:
        j = {}
    if j.get("code") == 200:
        return True, ""
    return False, str(j.get("msg") or raw[:80] or "未知错误")


def _wxpusher_spt(config):
    value = config.get("spt")
    if isinstance(value, str) and re.fullmatch(r"SPT_[a-zA-Z0-9_-]+", value.strip()):
        return value.strip()
    return ""


def notify_wxpusher_send(ch, subject, body):
    """单人推送。默认只提示查看面板，用户可通过模板明确选择要发送的内容。"""
    config = ch.get("config") or {}
    spt = _wxpusher_spt(config)
    if not spt:
        return False, "请填写以 SPT_ 开头的 WxPusher 个人推送令牌"
    template = str(config.get("template") or "").strip()
    content = _notify_render_body(template, subject, body) if template else "飞牛监控有新通知，请打开面板查看。"
    payload = {"spt": spt, "contentType": 1, "content": content}
    # 单次 HTTPS POST，不跟随重定向，响应和异常中可能含令牌，不回传原文。
    limit = 64 * 1024
    try:
        with closing(http.client.HTTPSConnection("wxpusher.zjiecode.com", timeout=15)) as conn:
            conn.request("POST", "/api/send/message/simple-push",
                         body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                         headers={"Content-Type": "application/json; charset=utf-8"})
            resp = conn.getresponse()
            if resp.status != 200:
                return False, "WxPusher 请求失败（HTTP %d）" % resp.status
            raw = resp.read(limit + 1)
    except (OSError, http.client.HTTPException):
        return False, "WxPusher 连接失败，请检查网络"
    if len(raw) > limit:
        return False, "WxPusher 响应过大"
    try:
        result = json.loads(raw)
    except (ValueError, RecursionError):
        return False, "WxPusher 响应格式错误"

    def accepted(item):
        return isinstance(item, dict) and item.get("code") == 1000 and item.get("success", True) is True

    if not accepted(result):
        return False, "WxPusher 未接受请求，请检查个人推送令牌"
    data = result.get("data")
    if not isinstance(data, list) or len(data) != 1 or not accepted(data[0]):
        return False, "WxPusher 未接受个人推送"
    return True, ""


def _notify_parse_headers(raw):
    """解析自定义请求头：支持 JSON 对象或每行 'K: V' 文本。返回 dict。"""
    raw = (raw or "").strip()
    if not raw:
        return {}
    # 尝试 JSON
    if raw.startswith("{"):
        try:
            d = json.loads(raw)
            if isinstance(d, dict):
                return {str(k): str(v) for k, v in d.items()}
        except Exception:
            pass
    # 按行解析 K: V
    out = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line or ":" not in line:
            continue
        k, _, v = line.partition(":")
        k, v = k.strip(), v.strip()
        if k:
            out[k] = v
    return out


def _notify_render_body(tpl, subject, body):
    """渲染自定义 body 模板：{title}/{content}/{text}/{time} 占位符替换。"""
    tpl = tpl or ""
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    return (tpl.replace("{title}", subject)
               .replace("{content}", body)
               .replace("{text}", body)
               .replace("{time}", now))


_NOTIFY_PLACEHOLDERS = ("{title}", "{content}", "{text}", "{time}")
_NOTIFY_NUM_RE = re.compile(r"^-?(?:0|[1-9]\d{0,15})(?:\.\d{1,6})?$")


def _notify_coerce_number(tpl, rendered):
    """模板里写死的纯数字字符串转成 JSON 数字。
    部分服务（如 Gotify）要求 priority 等字段必须是整型，传 "0" 会直接 400；
    含占位符的动态内容（标题、正文）保持字符串，避免把正文里的数字改成数字类型。"""
    if not isinstance(rendered, str):
        return rendered
    if any(p in tpl for p in _NOTIFY_PLACEHOLDERS):
        return rendered
    if _NOTIFY_NUM_RE.match(rendered):
        return float(rendered) if "." in rendered else int(rendered)
    return rendered


def _notify_render_obj(obj, subject, body):
    """递归渲染 dict/list/str 中的占位符，非字符串原样返回。"""
    if isinstance(obj, str):
        return _notify_coerce_number(obj, _notify_render_body(obj, subject, body))
    if isinstance(obj, dict):
        return {k: _notify_render_obj(v, subject, body) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_notify_render_obj(v, subject, body) for v in obj]
    return obj


def notify_webhook_send(ch, subject, body):
    """通用 Webhook：支持自定义 method/content_type/headers/body 模板。HTTP 2xx 即成功。"""
    c = ch.get("config") or {}
    url = (c.get("url") or "").strip()
    if not url:
        return False, "未配置通用 Webhook 地址"
    method = (c.get("method") or "POST").upper()
    if method not in ("GET", "POST", "PUT"):
        method = "POST"
    ct = (c.get("content_type") or "json").lower()
    if ct not in ("json", "form", "text"):
        ct = "json"
    custom_body = (c.get("body") or "").strip()
    headers = _notify_parse_headers(c.get("headers"))
    # 构造请求体
    if custom_body:
        if ct == "json":
            # 先尝试：把模板当作 JSON 结构解析，再对每个字符串值做占位符替换。
            # 这样换行/引号等特殊字符会被 json.dumps 自动转义，不会破坏 JSON 结构。
            try:
                tpl_obj = json.loads(custom_body)
                rendered_obj = _notify_render_obj(tpl_obj, subject, body)
                payload_body = json.dumps(rendered_obj, ensure_ascii=False).encode("utf-8")
            except Exception:
                # 模板本身不是合法 JSON——退化为简单字符串替换（form/text 场景）
                rendered = _notify_render_body(custom_body, subject, body)
                try:
                    # 再试一次：字符串替换后可能恰好是合法 JSON
                    payload_body = json.dumps(json.loads(rendered), ensure_ascii=False).encode("utf-8")
                except Exception:
                    payload_body = rendered.encode("utf-8")
        elif ct == "form":
            rendered = _notify_render_body(custom_body, subject, body)
            payload_body = urllib.parse.urlencode({"body": rendered}).encode()
        else:
            rendered = _notify_render_body(custom_body, subject, body)
            payload_body = rendered.encode("utf-8")
    else:
        # 默认行为：POST {title, content}
        data = {"title": subject, "content": body}
        if ct == "json":
            payload_body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        elif ct == "form":
            payload_body = urllib.parse.urlencode(data).encode()
        else:
            payload_body = ("%s\n%s" % (subject, body)).encode("utf-8")
    # 设置 Content-Type
    if ct == "json":
        headers.setdefault("Content-Type", "application/json; charset=utf-8")
    elif ct == "form":
        headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
    else:
        headers.setdefault("Content-Type", "text/plain; charset=utf-8")
    # GET 时把 body 当 query 参数
    if method == "GET":
        sep = "&" if "?" in url else "?"
        url = "%s%s%s" % (url, sep, urllib.parse.urlencode(
            {"title": subject, "content": body}))
        payload_body = None
    try:
        req = urllib.request.Request(url, data=payload_body, method=method)
        for k, v in headers.items():
            req.add_header(k, v)
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
        return True, ""
    except urllib.error.HTTPError as e:
        # 4xx/5xx 往往在响应体里写明原因（如 Gotify 的字段类型错误），回显出来便于排错
        detail = ""
        try:
            detail = re.sub(r"\s+", " ", e.read().decode("utf-8", "replace")).strip()
        except Exception:
            pass
        if detail:
            return False, "HTTP %d：%s（%s）" % (e.code, (e.reason or "")[:60], detail[:120])
        return False, "HTTP %d：%s" % (e.code, (e.reason or "")[:80])
    except Exception as e:
        return False, str(e)


# 企业微信应用 access_token 缓存（进程内共享，7200s 过期，提前 300s 刷新）
_WECOM_TOKEN_CACHE = {}
_WECOM_TOKEN_LOCK = threading.Lock()


def _wecom_get_token(corp_id, corp_secret):
    """获取企业微信应用 access_token，带进程内缓存。返回 (token, 错误)。"""
    key = (corp_id, corp_secret)
    now = time.time()
    with _WECOM_TOKEN_LOCK:
        cached = _WECOM_TOKEN_CACHE.get(key)
        if cached and cached[1] > now:
            return cached[0], ""
    url = "https://qyapi.weixin.qq.com/cgi-bin/gettoken?corpid=%s&corpsecret=%s" % (
        urllib.parse.quote(corp_id, safe=""), urllib.parse.quote(corp_secret, safe=""))
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", "replace")
        j = json.loads(raw)
    except Exception as e:
        return "", str(e)
    if j.get("errcode") != 0:
        return "", str(j.get("errmsg") or "获取 access_token 失败")
    token = j.get("access_token") or ""
    expires = int(j.get("expires_in") or 7200)
    if token:
        with _WECOM_TOKEN_LOCK:
            _WECOM_TOKEN_CACHE[key] = (token, now + expires - 300)
    return token, ""


def notify_wecom_app_send(ch, subject, body):
    """企业微信应用消息：先取 access_token，再调 message/send。可推送给指定成员。返回 (成功, 错误描述)。"""
    c = ch.get("config") or {}
    corp_id = (c.get("corp_id") or "").strip()
    corp_secret = (c.get("corp_secret") or "").strip()
    agent_id = (c.get("agent_id") or "").strip()
    if not corp_id or not corp_secret or not agent_id:
        return False, "企业微信应用配置不完整（缺少 CorpID / Secret / AgentId）"
    token, err = _wecom_get_token(corp_id, corp_secret)
    if err:
        return False, err
    to_user = (c.get("to_user") or "@all").strip()
    to_party = (c.get("to_party") or "").strip()
    to_tag = (c.get("to_tag") or "").strip()
    msg_type = (c.get("msg_type") or "text").strip().lower()
    if msg_type not in ("text", "markdown"):
        msg_type = "text"
    # 自定义模板：覆盖默认的「标题 + 正文」组合
    tpl = (c.get("template") or "").strip()
    if tpl:
        content = _notify_render_body(tpl, subject, body)
    else:
        content = "%s\n%s" % (subject, body)
    # 企业微信文本消息上限 2048 字节，截断
    raw_bytes = content.encode("utf-8")
    if len(raw_bytes) > 2000:
        content = raw_bytes[:1997].decode("utf-8", "ignore") + "..."
    if msg_type == "markdown":
        payload = {"touser": to_user, "msgtype": "markdown",
                   "agentid": int(agent_id) if agent_id.isdigit() else agent_id,
                   "markdown": {"content": content}}
    else:
        payload = {"touser": to_user, "msgtype": "text",
                   "agentid": int(agent_id) if agent_id.isdigit() else agent_id,
                   "text": {"content": content}}
    if to_party:
        payload["toparty"] = to_party
    if to_tag:
        payload["totag"] = to_tag
    url = "https://qyapi.weixin.qq.com/cgi-bin/message/send?access_token=%s" % token
    raw, err = _notify_post_json(url, payload)
    if err:
        return False, err
    try:
        j = json.loads(raw)
    except Exception:
        j = {}
    if j.get("errcode") == 0:
        return True, ""
    return False, str(j.get("errmsg") or raw[:80] or "未知错误")


def notify_lan_ip():
    """本机局域网 IP（UDP connect 不实际发包），用来在通知里放一行详情链接。"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("223.5.5.5", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except Exception:
        return ""


def _dur_cn(sec):
    """秒数转「1 天 3 小时」这类中文时长。"""
    sec = max(0, int(sec or 0))
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return "%d 天 %d 小时" % (d, h)
    if h:
        return "%d 小时 %d 分" % (h, m)
    return "%d 分钟" % m


def notify_build(events, ts, port=8777):
    """生成通知标题与正文：按 新增 / 加重 / 恢复 分组。"""
    new = [e for e in events if e["act"] == "new"]
    worse = [e for e in events if e["act"] == "worse"]
    rec = [e for e in events if e["act"] == "recovered"]
    bad = len(new) + len(worse)
    has_idrac = any((e.get("d") or {}).get("kind") == "idrac" for e in events)
    title = "硬件告警" if has_idrac else "硬盘告警"
    if bad:
        subject = "[fnMonitor] %s · %d %s异常" % (title, bad, "项" if has_idrac else "块")
    else:
        subject = "[fnMonitor] %s解除 · %d %s恢复" % (title, len(rec), "项" if has_idrac else "块")
    lines = ["检测时间：%s" % time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)), ""]

    def section(title, group):
        lines.append("【%s】" % title)
        for e in group:
            d = e["d"] or {}
            if d.get("kind") == "idrac":
                lines.append("iDRAC · %s · %s" % (d.get("model") or "硬件告警",
                                                  GRADE_LABEL.get(d.get("grade"), d.get("grade") or "-")))
                # 硬件类必须把发生时间写清楚：定时发送意味着「什么时候出的问题」和
                # 「什么时候收到信」可能差好几天，不写时间根本对不上号
                first = float(d.get("first_ts") or 0)
                rec_ts = float(d.get("recovered_ts") or 0)
                if e["act"] == "recovered" and first > 0 and rec_ts > 0:
                    lines.append("  发生：%s　恢复：%s"
                                 % (time.strftime("%Y-%m-%d %H:%M", time.localtime(first)),
                                    time.strftime("%Y-%m-%d %H:%M", time.localtime(rec_ts))))
                elif first > 0:
                    lines.append("  发生时间：%s（已持续 %s）"
                                 % (time.strftime("%Y-%m-%d %H:%M", time.localtime(first)),
                                    _dur_cn(ts - first)))
            else:
                # 邮件正文同样标出机箱槽位：收到告警时按 sdk 去系统里翻太慢，
                # 槽位号能直接对上机架上的位置。idrac_slot_map 只读缓存，不发请求。
                # 槽位 0 是合法值，必须用 is not None 判断。
                dev = d.get("dev") or "?"
                try:
                    bay = idrac_slot_map().get(_serial_norm(d.get("serial")))
                except Exception:
                    bay = None
                if bay is not None:
                    dev = "插槽 %s（%s）" % (bay, dev)
                lines.append("%s · %s · %s · %s" % (dev, d.get("model") or "未知型号",
                                                    d.get("serial") or "无序列号",
                                                    GRADE_LABEL.get(d.get("grade"), d.get("grade") or "-")))
            lines.append("  %s" % (e.get("text") or ""))
            bits = []
            if d.get("defects") is not None:
                bits.append("重映射扇区 %s" % d["defects"])
            if d.get("pending_defects"):
                bits.append("待处理 %s" % d["pending_defects"])
            if d.get("uncorr"):
                bits.append("不可纠正 %s" % d["uncorr"])
            if d.get("temp_c") is not None:
                bits.append("%s°C" % d["temp_c"])
            if d.get("power_on_hours"):
                bits.append("通电 %s 小时" % d["power_on_hours"])
            if bits:
                lines.append("  " + " / ".join(bits))
            lines.append("")

    if new:
        section("新增故障", new)
    if worse:
        section("故障加重", worse)
    if rec:
        section("已恢复", rec)
    ip = notify_lan_ip()
    if ip:
        lines.append("详情：http://%s:%d" % (ip, port))
    return subject, "\n".join(lines)


def notify_state_load(data_dir):
    try:
        with open(os.path.join(data_dir, NOTIFY_STATE_FILE), "r", encoding="utf-8", errors="ignore") as f:
            j = json.load(f)
        return j if isinstance(j, dict) else {}
    except Exception:
        return {}


# 通知渠道注册表：(渠道类型 id, 中文标签, 发送函数名)
# 发送函数名用字符串而非直接引用，这样 mock.patch.object(srv, "notify_xxx_send")
# 才能在测试中生效——直接引用会在模块加载时把原函数对象固定进元组。
# notify_send_all 遍历 cfg["channels"]，按 type 查这张表找发送函数。
NOTIFY_CHANNELS = tuple(
    (cid, NOTIFY_CHANNEL_TYPE_LABELS[cid], NOTIFY_CHANNEL_SEND_FUNCS[cid])
    for cid in NOTIFY_CHANNEL_SEND_FUNCS
)


def _notify_send_func(name):
    """按函数名从模块全局查找发送函数，便于测试时 mock。"""
    return globals().get(name)


# 勿扰模式缓冲区：[(subject, body, ts), ...] 进程内缓存
_NOTIFY_DND_BUFFER = []
_NOTIFY_DND_LOCK = threading.Lock()


def _notify_in_dnd(cfg):
    """判断当前是否处于勿扰时段。支持跨天（如 23:00 - 08:00）。"""
    if not cfg.get("notify_dnd_enabled"):
        return False
    now = time.localtime()
    cur_min = now.tm_hour * 60 + now.tm_min
    try:
        sh, sm = [int(x) for x in str(cfg.get("notify_dnd_start") or "23:00").split(":")]
        eh, em = [int(x) for x in str(cfg.get("notify_dnd_end") or "08:00").split(":")]
    except Exception:
        return False
    start_min = sh * 60 + sm
    end_min = eh * 60 + em
    if start_min == end_min:
        return False
    if start_min < end_min:
        return start_min <= cur_min < end_min
    # 跨天：23:00 - 08:00
    return cur_min >= start_min or cur_min < end_min


def _notify_apply_global(cfg, subject, body, skip_minimal=False):
    """应用全局设置：标题前缀 + 极简推送。返回 (subject, body)。

    skip_minimal=True 时跳过极简推送截断（用于定时报告——报告自身已有「简略/详细」控制）。
    """
    prefix = (cfg.get("notify_title_prefix") or "").strip()
    if prefix and not subject.startswith(prefix):
        subject = "%s：%s" % (prefix, subject)
    if cfg.get("notify_minimal") and not skip_minimal:
        # 极简模式：只保留标题作为一行，正文取第一行
        body = (body or "").split("\n", 1)[0].strip()
    return subject, body


def _notify_flush_dnd(cfg):
    """勿扰结束后，把缓冲区里的消息汇总成一条发送。返回 (成功, 明细) 或 None。"""
    with _NOTIFY_DND_LOCK:
        if not _NOTIFY_DND_BUFFER:
            return None
        items = list(_NOTIFY_DND_BUFFER)
        _NOTIFY_DND_BUFFER.clear()
    # 汇总：标题 + 每条消息一行（时间 + 标题），正文只作兜底，避免拼出超长消息
    lines = ["勿扰时段（%s–%s）共缓存 %d 条消息"
             % (cfg.get("notify_dnd_start") or "23:00",
                cfg.get("notify_dnd_end") or "08:00", len(items)), ""]
    for sub, bod, ts in items:
        t = time.strftime("%H:%M", time.localtime(ts))
        text = (sub or "").strip() or (bod or "").split("\n", 1)[0].strip() or "通知"
        lines.append("[%s] %s" % (t, text))
    subject = "勿扰时段汇总（%d 条）" % len(items)
    body = "\n".join(lines)
    subject, body = _notify_apply_global(cfg, subject, body)
    ok_all, res = _notify_send_all_raw(cfg, subject, body)
    # 写入推送历史（flush 后的真实推送同样记一条）
    try:
        _push_history.record(
            success=ok_all,
            event_type="DND_FLUSH",
            summary=subject,
            detail={"channels": res},
        )
    except Exception:
        pass
    return ok_all, res


def notify_dnd_watch_tick(data_dir):
    """勿扰时段结束后的兜底汇总。

    原实现只在「下一次有消息要发」时才把缓冲刷出去，如果凌晨没有新事件，
    整晚缓存的告警就一直压着不送。这里由定时线程每 15 秒检查一次，
    只要已离开勿扰时段且缓冲区非空，就立即汇总成一条消息发送。
    """
    cfg = notify_load(data_dir)
    if _notify_in_dnd(cfg):
        return None
    with _NOTIFY_DND_LOCK:
        if not _NOTIFY_DND_BUFFER:
            return None
    return _notify_flush_dnd(cfg)


def _notify_send_all_raw(cfg, subject, body):
    """实际发送：遍历已启用渠道。返回 (全部成功, {渠道id: {ok, err}})。"""
    send_fn_map = {cid: fn_name for cid, _l, fn_name in NOTIFY_CHANNELS}
    res = {}
    ok_all = True
    for ch in (cfg.get("channels") or []):
        if not ch.get("enabled"):
            continue
        cid = ch.get("type")
        fn_name = send_fn_map.get(cid)
        if not fn_name:
            continue
        send_fn = _notify_send_func(fn_name)
        if send_fn is None:
            continue
        ok, err = send_fn(ch, subject, body)
        res[ch.get("id") or cid] = {"ok": ok, "err": "" if ok else notify_short_err(err)}
        ok_all = ok_all and ok
    return ok_all, res


def notify_send_all(cfg, subject, body, skip_minimal=False):
    """按已启用的通道发送，支持标题前缀 / 极简推送 / 勿扰模式。返回 (全部成功, 明细)。

    skip_minimal=True 时跳过极简推送截断（定时报告用，详略由报告自身控制）。
    """
    # 先检查是否需要把勿扰缓冲区的消息发出去
    if not _notify_in_dnd(cfg):
        flush_res = _notify_flush_dnd(cfg)
        if flush_res is not None:
            _ok, _detail = flush_res
    subject, body = _notify_apply_global(cfg, subject, body, skip_minimal=skip_minimal)
    # 勿扰时段：缓存不发
    if _notify_in_dnd(cfg):
        with _NOTIFY_DND_LOCK:
            _NOTIFY_DND_BUFFER.append((subject, body, time.time()))
            # 限制缓冲区大小，避免无限增长
            if len(_NOTIFY_DND_BUFFER) > 100:
                _NOTIFY_DND_BUFFER.pop(0)
        return True, {"dnd": True}
    ok_all, res = _notify_send_all_raw(cfg, subject, body)
    # 写入推送历史（异常不影响主流程，db_path 未初始化时 record 内部是空操作）
    try:
        _push_history.record(
            success=ok_all,
            event_type="NOTIFY_SEND",
            summary=subject,
            detail={"channels": res, "body_preview": (body or "")[:500]},
        )
    except Exception:
        pass
    return ok_all, res


DISK_METRIC_KEYS = (("defects", "重映射扇区"), ("pending_defects", "待映射扇区"),
                    ("uncorr", "不可纠正"))


def _disk_metrics(item):
    """同档内比较用的恶化指标：只取计数，不取温度 / 通电时长这类自然变量。"""
    out = {}
    for key, _label in DISK_METRIC_KEYS:
        v = _nz(item.get(key))
        if v is not None:
            out[key] = int(v)
    return out


def _disk_metrics_worse(cur, old):
    """同档内的恶化：任一计数比上次大就算，返回 [(标签, 上次, 本次)]。"""
    out = []
    for key, label in DISK_METRIC_KEYS:
        a, b = old.get(key), cur.get(key)
        if a is None or b is None:
            continue
        if int(b) > int(a):
            out.append((label, int(a), int(b)))
    return out


def _notify_state_migrate(st, db, items=None):
    """把通知状态里的设备名键迁成序列号键。

    老版本按 /dev/sdX 记「哪块盘已经报过」。断电重启后同一块盘换了名字
    （sdk → sdg），按名字查不到「已报过」，就会把一条老故障再当新增发一遍。
    迁移优先查 disk_health 的 dev→serial；查不到的（测试里的假库、库还没写）
    用本轮 items 的设备名反推序列号；名字已经被另一块盘占用的（等级对不上）
    就丢掉——多报一次比把该报的压掉安全。
    """
    notified = dict(st.get("notified") or {})
    metrics = dict(st.get("metrics") or {})
    if not notified and not metrics:
        return notified, metrics
    rows = {}
    try:
        rows = (db.disk_health_read() if db else {}) or {}
    except Exception:
        rows = {}
    live = {}
    for it in items or []:
        dev = str((it or {}).get("dev") or "")
        if dev:
            live[dev] = it

    def keyed(k):
        """裸设备名 → (新 key, 已知的旧等级或 None)。"""
        if k.startswith("sn:") or k.startswith("dev:"):
            return k, None
        row = rows.get(k) or {}
        it = live.get(k) or {}
        sn = row.get("serial") or it.get("serial")
        if sn:
            return disk_key({"dev": k, "serial": sn}), (row.get("grade") or it.get("grade") or "")
        return "dev:" + k, None

    n_out, m_out, dropped = {}, {}, set()
    for k, v in notified.items():
        nk, grade_now = keyed(k)
        if grade_now and grade_now != v:
            dropped.add(k)      # 这个名字现在属于另一块盘，旧等级不能继承
            continue
        n_out[nk] = v
        if k in metrics:
            m_out[nk] = metrics[k]
    for k, v in metrics.items():
        if k in notified or k in dropped:
            continue
        nk, _grade = keyed(k)
        m_out[nk] = v
    if dropped:
        print("[fnmonitor] 通知状态迁移：丢弃 %d 条已换盘的旧记录" % len(dropped))
    return n_out, m_out


def notify_after_scan(items, ts, db, config=None):
    """巡检后按状态变化推送。返回通知摘要（未发或未配置返回 None），异常不外抛。

    判定口径：
      · 首次巡检（state 里还没有基线）只落状态、不发信 —— 否则刚配好通知就会收到
        一封「一直都在」的故障清单；
      · 新增故障 / 升级 / 同档内计数上涨 / 恢复 才发；
      · 同一状态且计数没变，不重复发；
      · crit → warn 降级静默（只更新状态），避免刚处理完又响一次；
      · 发送失败不落「已通知」，下一轮重新判定同一批事件；
      · 休眠盘沿用上次分级，不参与判定。
    """
    try:
        data_dir = os.path.dirname(getattr(db, "db_path", "") or "")
        if not data_dir:
            return None
        cfg = notify_load(data_dir)
        if not any(c.get("enabled") for c in (cfg.get("channels") or [])):
            return None
        st = notify_state_load(data_dir)
        # 状态按序列号存：设备名跨重启会变，按名字存会导致同一块盘反复「新增」
        notified, old_metrics = _notify_state_migrate(st, db, items)
        cur, cur_metrics, events = {}, {}, []
        for it in items or []:
            dev = str(it.get("dev") or "")
            if not dev:
                continue
            key = disk_key(it)
            if it.get("standby"):
                # 休眠盘沿用上次分级，不参与判定。这里必须把旧状态原样带进 cur，
                # 否则本轮 cur 里少了它，会被当成「已恢复」而清掉已通知标记，
                # 盘一醒又判一次「新增」——同一块盘重复通知。
                if key in notified:
                    cur[key] = notified[key]
                    if key in old_metrics:
                        cur_metrics[key] = old_metrics[key]
                continue
            grade = str(it.get("grade") or "")
            met = _disk_metrics(it)
            if grade in ("warn", "crit"):
                cur[key] = grade
                cur_metrics[key] = met
            old = str(notified.get(key) or "")
            if grade not in ("warn", "crit"):
                if grade == "ok" and old in ("warn", "crit"):
                    events.append({"act": "recovered", "dev": dev, "d": it,
                                   "text": "故障消失，SMART 通过"})
                continue
            if not old:
                events.append({"act": "new", "dev": dev, "d": it,
                               "text": it.get("detail") or GRADE_LABEL.get(grade, grade)})
                continue
            if old == "crit" and grade == "warn":
                continue                      # 降级单独提醒太吵，静默更新状态
            if old == "warn" and grade == "crit":
                events.append({"act": "worse", "dev": dev, "d": it,
                               "text": "等级由「留意」升为「故障」：%s"
                                       % (it.get("detail") or "")})
                continue
            # 同档：计数上涨也算恶化，不该等到跨档才提醒
            grew = _disk_metrics_worse(met, old_metrics.get(key) or {})
            if grew:
                events.append({"act": "worse", "dev": dev, "d": it,
                               "text": "；".join("%s %d → %d" % (lb, a, b) for lb, a, b in grew)})
        # iDRAC 硬件类（SEL 硬件日志 + 实时风扇/温度/电源）**不在这里发**：
        # 已改成「攒批 + 每日定时」，见 notify_hw_collect / notify_hw_merge / notify_hw_tick。
        # 硬盘巡检仍然「有变化立刻发」，两条线互不影响。
        # 首次：只记基线不发信（老版本状态文件没有 inited，但 notified 非空说明早已在工作）
        if not (st.get("inited") or notified):
            write_json_secure(os.path.join(data_dir, NOTIFY_STATE_FILE),
                              {"inited": 1, "notified": cur, "metrics": cur_metrics, "ts": ts})
            print("[fnmonitor] 硬盘巡检首次记录基线，本轮不发通知")
            return {"ok": True, "inited": True, "silent": True, "notified": cur}
        if not events:
            if cur != notified or cur_metrics != old_metrics:
                keep = {"inited": 1, "notified": cur, "metrics": cur_metrics, "ts": ts}
                if st.get("last"):
                    keep["last"] = st["last"]
                write_json_secure(os.path.join(data_dir, NOTIFY_STATE_FILE), keep)
            return None
        try:
            port = int((config or {}).get("port") or 0) or 8777
        except Exception:
            port = 8777
        subject, body = notify_build(events, ts, port)
        ok, res = notify_send_all(cfg, subject, body)
        summary = {"ts": ts, "ok": ok, "subject": subject,
                   "acts": [e["act"] for e in events], "channels": res}
        if ok:
            write_json_secure(os.path.join(data_dir, NOTIFY_STATE_FILE),
                              {"inited": 1, "notified": cur, "metrics": cur_metrics,
                               "ts": ts, "last": summary})
        else:
            # 发送失败：保留旧状态与旧指标，下一轮巡检重试同一批事件
            write_json_secure(os.path.join(data_dir, NOTIFY_STATE_FILE),
                              {"inited": 1, "notified": notified, "metrics": old_metrics,
                               "ts": st.get("ts") or 0,
                               "last": summary})
            print("[fnmonitor] 硬盘告警通知发送失败：%s" % res)
        return summary
    except Exception:
        traceback.print_exc()
        return None


def notify_scan_summary(summary, config=None, db=None):
    """巡检完成摘要推送（disk_scan_notify 开关，默认关）。返回通知摘要或 None，异常不外抛。

    与 notify_after_scan 的分工：那边只在「新增故障 / 加重 / 恢复」时发一条告警，
    且不受本开关影响；这边是每轮巡检完成后都推一条结果摘要（几块盘、分级分布、
    有没有变动），让人不开面板也能确认巡检确实在跑。
    """
    try:
        if not int((config or {}).get("disk_scan_notify", DEFAULT_CONFIG["disk_scan_notify"]) or 0):
            return None
        data_dir = os.path.dirname(getattr(db, "db_path", "") or "")
        if not data_dir:
            return None
        cfg = notify_load(data_dir)
        if not any(c.get("enabled") for c in (cfg.get("channels") or [])):
            return None
        counts = summary.get("counts") or {}
        total = int(summary.get("total") or 0)
        skipped = len(summary.get("skipped_standby") or [])
        errors = summary.get("errors") or []
        subject = "硬盘巡检完成：正常 %s · 留意 %s · 故障 %s" % (
            counts.get("ok", 0), counts.get("warn", 0), counts.get("crit", 0))
        lines = ["共巡检 %d 块硬盘，完成于 %s。" % (total, time.strftime("%H:%M"))]
        if counts.get("unknown"):
            lines.append("其中 %s 块未能分级（未读取到 SMART）。" % counts.get("unknown"))
        if skipped:
            lines.append("休眠跳过 %d 块（未唤醒）。" % skipped)
        if summary.get("changed"):
            log = (summary.get("log") or {}).get("text") or ""
            lines.append(("本次变动：%s" % log) if log else "检测到状态变动。")
        else:
            lines.append("各级分级与计数均无变化。")
        if errors:
            lines.append("异常 %d 条：%s" % (len(errors), "；".join(str(x) for x in errors[:3])))
        ok, res = notify_send_all(cfg, subject, "\n".join(lines))
        return {"ts": summary.get("ts"), "ok": ok, "subject": subject, "channels": res}
    except Exception:
        traceback.print_exc()
        return None


# ---------------------------------------------------------------- 阈值警告推送
#
# 「设置 → 提醒阈值」的警告（CPU / 内存 / 存储池 / CPU 温度 / 硬盘温度 / SMART /
# 单盘容量 / 阵列成员盘）通过统一通知渠道推送，threshold_notify 开关控制（默认关）。
# 与硬盘巡检告警（notify_after_scan）相互独立：巡检看的是 SMART 巡检结果的变化，
# 这里看的是实时读数是否越过阈值。口径与指纹规则和前端健康检查保持一致：
#   · 数值类指纹就是级别，留意 → 严重 升级会重新提醒，降级静默；
#   · SMART 指纹含各计数（重映射扇区 8 → 12 即重新提醒）；
#   · 阵列指纹含故障成员盘列表；
#   · 在健康检查里忽略的问题（ui.json ignored）同样不推送，指纹变化才重新提醒。
# 状态落 threshold-state.json：首次评估只记基线不推送，避免刚开启就收到一封
# 「一直都在」的清单；发送失败不落状态，下一轮评估自动重试。
THRESHOLD_STATE_FILE = "threshold-state.json"
_THRESHOLD_EVAL_GAP = 60          # 评估间隔（秒）：读数不会突变，没必要每轮采集都算
_THRESHOLD_CPU_SUSTAIN = 3        # CPU 需连续 N 次评估越限才提醒（≈3 分钟），避免转码尖峰误报
_threshold_mem = {"eval_ts": 0.0, "cpu_high": 0, "ui_mtime": 0.0, "ui": {}}

# 与前端 SMART_KEYS 同序（33-state.js）：指纹与文案都依赖这个顺序
_THRESHOLD_SMART_KEYS = ("reallocated_sectors", "reallocated_events",
                         "pending_sectors", "uncorrectable", "udma_crc")
_THRESHOLD_SMART_LABELS = ("重映射扇区", "重映射事件", "待映射扇区", "无法纠正错误", "UDMA CRC 错误")


def _th_lv(v, warn, crit):
    """阈值分级：'' / 'warn' / 'crit'。非数字一律返回 ''。"""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(v):
        return ""
    return "crit" if v >= crit else "warn" if v >= warn else ""


def _threshold_ui_cfg(data_dir):
    """读 ui.json（按 mtime 缓存）：thresholds 与 ignored 都在这里。主文件读失败回退备份。"""
    path = os.path.join(data_dir or "", "ui.json")
    try:
        mtime = os.path.getmtime(path)
    except Exception:
        return {}
    if mtime == _threshold_mem["ui_mtime"]:
        return _threshold_mem["ui"]
    ui = {}
    for p in (path, path + ".bak"):
        try:
            with open(p, "r", errors="ignore") as f:
                ui = json.load(f)
            break
        except Exception:
            continue
    _threshold_mem.update({"ui_mtime": mtime, "ui": ui if isinstance(ui, dict) else {}})
    return _threshold_mem["ui"]


def _threshold_disk_label(d):
    """与前端 diskLabel 同口径：优先「插槽 N」，没有槽位才退回设备名。"""
    slot = d.get("slot")
    try:
        if slot is not None and str(slot) != "" and math.isfinite(float(slot)):
            return "插槽 %s" % int(float(slot))
    except (TypeError, ValueError):
        pass
    return str(d.get("name") or "")


def _threshold_issues(snap, th, cpu_sustained):
    """从快照评估越限项（与前端健康检查同口径，不含容器与 iDRAC 阵列卡）。
    返回 [{key, level, fp, text}]。休眠盘读不到读数，不参与判定。"""
    out = []

    def add(level, key, text, fp=None):
        out.append({"key": key, "level": level, "text": text,
                    "fp": level if fp is None else str(fp)})

    if cpu_sustained:
        c = (snap.get("cpu") or {}).get("percent")
        lv = _th_lv(c, th["cpuWarn"], th["cpuCrit"])
        if lv:
            add(lv, "cpu", "CPU 占用%s（%d%%）" % ("过高" if lv == "crit" else "偏高", int(c)))
    m = snap.get("mem") or {}
    lv = _th_lv(m.get("percent"), th["memWarn"], th["memCrit"])
    if lv:
        add(lv, "mem", "内存占用%s（%d%%）" % ("过高" if lv == "crit" else "偏高", int(m.get("percent"))))
    if float(snap.get("disk_size") or 0) > 0:
        lv = _th_lv(snap.get("disk_total"), th["capWarn"], th["capCrit"])
        if lv:
            add(lv, "pool", "存储空间%s（%d%%）" % ("即将用尽" if lv == "crit" else "偏满",
                                                    int(snap.get("disk_total"))))
    lv = _th_lv((snap.get("temp") or {}).get("cpu"), th["tempWarn"], th["tempCrit"])
    if lv:
        add(lv, "temp", "CPU 温度%s（%d℃）" % ("过高" if lv == "crit" else "偏高",
                                                int((snap.get("temp") or {}).get("cpu"))))
    pool_pct = float(snap.get("disk_total") or 0)
    # 逐盘判定必须取物理盘明细（disks_detail 才有 name/temp/health/SMART 计数）；
    # snap["disks"] 是文件系统列表，没有这些字段，此前这里静默跳过全部盘，
    # 导致「单盘温度 / SMART / 单盘容量」阈值推送永远不会触发。
    for d in (snap.get("disks_detail") or snap.get("disks") or []):
        if not isinstance(d, dict) or not d.get("name"):
            continue
        if d.get("standby") or d.get("state") == "standby":
            continue
        label = _threshold_disk_label(d)
        lv = _th_lv(d.get("temp"), th["diskTempWarn"], th["diskTempCrit"])
        if lv:
            add(lv, "dt:%s" % d.get("name"), "%s 温度%s（%d℃）" % (
                label, "过高" if lv == "crit" else "偏高", int(d.get("temp"))))
        # SMART：FAIL 未通过 / 任一计数 > 0 即留意（与前端 smartState 一致）
        health = str(d.get("health") or "").upper()
        counts = [int(d.get(k) or 0) for k in _THRESHOLD_SMART_KEYS]
        s_lv = "crit" if "FAIL" in health else ("warn" if any(counts) else "")
        if s_lv:
            if "FAIL" in health:
                text = "%s：SMART 未通过" % label
            else:
                text = "%s：%s" % (label, "、".join(
                    "%s %d" % (lb, v) for lb, v in zip(_THRESHOLD_SMART_LABELS, counts) if v > 0))
            add(s_lv, "smart:%s" % d.get("name"), text,
                fp=":".join([s_lv, health] + [str(x) for x in counts]))
        # 单盘容量：与存储池用量几乎相同的不再单独提醒（与前端一致）
        lv = _th_lv(d.get("percent"), th["capWarn"], th["capCrit"])
        if lv and abs(float(d.get("percent") or 0) - pool_pct) > 0.5:
            add(lv, "cap:%s" % d.get("name"), "%s 已用 %d%%" % (label, int(d.get("percent"))))
    for r in snap.get("raid") or []:
        if not isinstance(r, dict):
            continue
        bad = sorted(str(x) for x in (r.get("members") or []) if "(F)" in str(x))
        if bad:
            add("crit", "raid:%s" % r.get("device"), "阵列 %s 有成员盘故障" % r.get("device"),
                fp="crit:" + "|".join(bad))
    return out


def _threshold_state_write(data_dir, items):
    """落盘阈值推送状态（只存判定要用的字段，异常不外抛）。"""
    try:
        write_json_secure(os.path.join(data_dir, THRESHOLD_STATE_FILE),
                          {"inited": 1,
                           "items": {k: {"fp": v["fp"], "level": v["level"], "text": v["text"]}
                                     for k, v in items.items()},
                           "ts": time.time()})
    except Exception:
        traceback.print_exc()


def _threshold_build_msg(events):
    """阈值警告 → (标题, 正文)。新增 / 升级在前，恢复在后。"""
    cur = [e for e in events if e["act"] in ("new", "worse")]
    rec = [e for e in events if e["act"] == "recovered"]
    n_crit = sum(1 for e in cur if e["level"] == "crit")
    if cur and n_crit:
        subject = "阈值警告：%d 项严重" % n_crit
        if len(cur) > n_crit:
            subject += "、%d 项需要留意" % (len(cur) - n_crit)
    elif cur:
        subject = "阈值提醒：%d 项需要留意" % len(cur)
    else:
        subject = "阈值警告解除：%d 项已恢复" % len(rec)
    lines = []
    for e in cur:
        lines.append("· %s%s" % (e["text"], "（较此前加重）" if e["act"] == "worse" else ""))
    for e in rec:
        lines.append("· %s（已恢复）" % e["text"])
    return subject, "\n".join(lines)


def threshold_notify_tick(data_dir, config, snap):
    """阈值警告推送评估（由采集线程每轮调用，内部按 _THRESHOLD_EVAL_GAP 限频）。异常不外抛。"""
    try:
        now = time.time()
        if now - _threshold_mem["eval_ts"] < _THRESHOLD_EVAL_GAP:
            return
        _threshold_mem["eval_ts"] = now
        if not int((config or {}).get("threshold_notify", DEFAULT_CONFIG["threshold_notify"]) or 0):
            _threshold_mem["cpu_high"] = 0
            return
        data_dir = data_dir or ""
        if not data_dir:
            return
        ui = _threshold_ui_cfg(data_dir)
        th = sanitize_thresholds(ui.get("thresholds"))
        # CPU 需连续多次评估越限才提醒（与前端 ≥3 次采样同思路）
        cpu_lv = _th_lv((snap.get("cpu") or {}).get("percent"), th["cpuWarn"], th["cpuCrit"])
        _threshold_mem["cpu_high"] = _threshold_mem["cpu_high"] + 1 if cpu_lv else 0
        issues = _threshold_issues(snap, th, _threshold_mem["cpu_high"] >= _THRESHOLD_CPU_SUSTAIN)
        # 忽略分流（与前端一致）：指纹一致 → 静默；指纹变化 → 重新提醒
        ignored = {str(x.get("key")): x for x in (ui.get("ignored") or [])
                   if isinstance(x, dict) and x.get("key")}
        cur = {}
        for it in issues:
            ig = ignored.get(it["key"])
            if ig and str(ig.get("fp")) == str(it["fp"]):
                continue
            cur[it["key"]] = it
        st = {}
        try:
            with open(os.path.join(data_dir, THRESHOLD_STATE_FILE), "r", errors="ignore") as f:
                st = json.load(f)
        except Exception:
            st = {}
        prev = st.get("items") if isinstance(st.get("items"), dict) else {}
        # 首次评估：只记基线不推送
        if not st.get("inited"):
            _threshold_state_write(data_dir, cur)
            return
        events, nxt = [], {}
        for key, it in cur.items():
            old = prev.get(key)
            if not old:
                events.append(dict(it, act="new"))
            else:
                olv, nlv = str(old.get("level")), it["level"]
                # 升级（留意 → 严重）提醒；同级别但指纹变化（如 SMART 计数上涨）也算加重；
                # crit → warn 降级静默，只更新状态
                if nlv == "crit" and olv != "crit":
                    events.append(dict(it, act="worse"))
                elif nlv == olv and str(old.get("fp")) != str(it["fp"]):
                    events.append(dict(it, act="worse"))
            nxt[key] = it
        for key, old in prev.items():
            if key in nxt:
                continue
            if ignored.get(key):
                continue   # 已被忽略：问题消失不发恢复，状态里直接清掉
            events.append({"act": "recovered", "key": key, "level": "warn",
                           "fp": old.get("fp"), "text": str(old.get("text") or key)})
        if not events:
            if {k: (v.get("fp"), v.get("level")) for k, v in prev.items()} != \
               {k: (v["fp"], v["level"]) for k, v in nxt.items()}:
                _threshold_state_write(data_dir, nxt)
            return
        cfg = notify_load(data_dir)
        if not any(c.get("enabled") for c in (cfg.get("channels") or [])):
            return
        subject, body = _threshold_build_msg(events)
        ok, res = notify_send_all(cfg, subject, body)
        if ok:
            # 发送成功才落状态：失败时保留旧状态，下一轮评估重试同一批事件
            _threshold_state_write(data_dir, nxt)
        else:
            print("[fnmonitor] 阈值警告推送失败：%s" % res)
    except Exception:
        traceback.print_exc()


# ---------------------------------------------------------------- 硬件告警：攒批 + 定时
#
# 硬盘巡检通知是「有变化立刻发」；硬件（SEL 硬件日志 + iDRAC 实时风扇/温度/电源）
# 是「到点统一发一封」：
#   · 到点前就恢复的，整条不发（这就是「配对后不发」）；
#   · 到点仍没恢复的才发，正文带发生时间；
#   · 一直不修的，每 7 天再提醒一次；
#   · 发过通知、后来恢复的，补一封「已恢复」。
# 状态单独存 notify-hw.json：notify_after_scan 每轮都会整体重写 notify-state.json，
# 混在一起会被冲掉。
HW_STATE_FILE = "notify-hw.json"
_HW_LOCK = threading.Lock()


def hw_state_load(data_dir):
    """读硬件告警状态；没有 / 损坏返回 None（调用方据此走「首次基线」）。"""
    try:
        with open(os.path.join(data_dir, HW_STATE_FILE), "r", encoding="utf-8", errors="ignore") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def hw_state_save(data_dir, hw):
    try:
        write_json_secure(os.path.join(data_dir, HW_STATE_FILE), dict(hw or {}, ts=time.time()))
    except Exception as e:
        print("[fnmonitor] 硬件告警状态写入失败：%s" % str(e)[:120])


def _hw_fingerprint(a):
    """SEL 条目的稳定指纹：MessageId + 监控对象。

    原来用 SensorType，但 iDRAC8 回的是 `[{'Member': '...'}]` 这种结构字符串，
    同一路传感器也可能算出不同值，指纹一抖就被当成「新告警」重复发信。
    改用从消息里抽出的对象，稳定得多。
    """
    mid = str(a.get("msg_id") or a.get("id") or "")
    obj = _sel_object(a.get("message") or "")
    if not mid and not obj:
        return ""
    return "%s|%s" % (mid, obj)


def notify_hw_collect(data_dir, icfg, force_sel=False):
    """拉一次「当前仍未恢复」的硬件异常清单。

    force_sel=True 会强制重读 SEL（到点发送前用，否则「到点前刚恢复」判不出来）。
    返回 {指纹: {...}}；iDRAC 读不到返回 None——调用方必须保留旧清单，
    绝不能把「读不到」当成「全部恢复」。
    """
    try:
        if force_sel:
            idrac_sel(icfg, force=True)
        snap = idrac_snapshot(icfg, data_dir=data_dir)
    except Exception as e:
        print("[fnmonitor] 硬件告警采集异常：%s" % str(e)[:120])
        return None
    if not snap.get("ok"):
        return None
    cur = {}
    # ① 实时硬件状态：风扇 / 温度 / 电源 / CPU / 内存
    #    盘 / 卷 / 阵列卡的健康**故意不收**：v12 起它们是「固定信息台账」，只在第一次
    #    连接时读一次、之后不再更新，拿来当告警会天天报一条几周前的陈旧故障。
    #    盘的退化交给硬盘巡检（SMART），那个才是实时的。
    for p in snap.get("problems") or []:
        if str(p.get("kind") or "") in ("disk", "volume", "controller"):
            continue
        cur["hw|" + str(p.get("key") or "")] = {
            "message": p.get("text") or "",
            "sensor": p.get("kind") or "",
            "severity": p.get("severity") or "crit"}
    # ② SEL 硬件日志：只收配对后仍没恢复的（sel_pair_active 已处理）
    if icfg.get("sel_alert"):
        for a in snap.get("active") or []:
            fp = _hw_fingerprint(a)
            if not fp:
                continue
            cur[fp] = {"message": a.get("message") or "",
                       "sensor": "硬件日志",
                       "severity": a.get("severity") or ""}
    return cur


def notify_hw_merge(hw, cur, now):
    """把这轮的真实状态合进待发清单：新出现的开始计时，消失的转成「待发恢复」。"""
    base = dict(hw or {})
    act = {k: dict(v) for k, v in (base.get("active") or {}).items()}
    rec = [dict(r) for r in (base.get("recovered") or [])]
    for k, v in (cur or {}).items():
        if k in act:
            e = act[k]
            e["message"] = v.get("message") or e.get("message") or ""
            e["severity"] = v.get("severity") or e.get("severity") or ""
            e["last"] = now
            continue
        # 同一条又出现了：把还没发出去的「已恢复」撤回，别自相矛盾
        rec = [r for r in rec if r.get("key") != k]
        act[k] = {"message": v.get("message") or "", "sensor": v.get("sensor") or "",
                  "severity": v.get("severity") or "", "first": now, "last": now,
                  "sent": 0, "sent_ts": 0}
    for k in list(act.keys()):
        if k in (cur or {}):
            continue
        e = act.pop(k)
        if e.get("sent"):
            # 只给「已经通知过」的补恢复信；从没通知过的恢复了也不该打扰
            rec.append({"key": k, "message": e.get("message") or "",
                        "sensor": e.get("sensor") or "", "severity": e.get("severity") or "",
                        "first": e.get("first") or 0, "recovered_ts": now})
    base["active"] = act
    base["recovered"] = rec
    return base


def _hw_event(act, k, e, now):
    """把清单条目转成 notify_build 认识的事件（带发生时间）。"""
    sev = str(e.get("severity") or "").lower()
    first = float(e.get("first") or 0)
    return {"act": act, "dev": "iDRAC",
            "d": {"dev": "iDRAC", "kind": "idrac", "key": k,
                  "model": e.get("sensor") or "硬件告警",
                  "grade": "crit" if sev in ("crit", "critical") else "warn",
                  "detail": e.get("message") or "",
                  "first_ts": first,
                  "recovered_ts": float(e.get("recovered_ts") or 0)},
            "text": e.get("message") or ""}


def notify_hw_tick(data_dir, config=None):
    """采集线程每 10 秒调用一次：到点（且今天还没发）就把硬件告警汇总发一封。

    没到点 / 今天发过 / 开关关着，都在毫秒级返回，**不产生任何 iDRAC 请求**。
    与硬盘巡检通知完全独立。
    """
    try:
        cfg = notify_load(data_dir)
        if not cfg.get("hw_enabled"):
            return None
        if not any(c.get("enabled") for c in (cfg.get("channels") or [])):
            return None
        icfg = idrac_load(data_dir)
        if not (icfg.get("enabled") and icfg.get("host")):
            return None
        now = time.time()
        lt = time.localtime(now)
        hh, mm = notify_hw_time(cfg)
        if (lt.tm_hour, lt.tm_min) < (hh, mm):
            return None
        today = time.strftime("%Y-%m-%d", lt)
        hw = hw_state_load(data_dir)
        if hw and hw.get("day") == today:
            return None
        if hw and now - float(hw.get("last_try") or 0) < HW_RETRY_GAP:
            return None
        if not _HW_LOCK.acquire(False):
            return None
        try:
            cur = notify_hw_collect(data_dir, icfg, force_sel=True)
            if cur is None:
                return None                    # iDRAC 暂时读不到：保留清单，不改也不发
            first = hw is None
            hw = notify_hw_merge(hw, cur, now)
            hw["last_try"] = now
            if first:
                # 首次接入只记基线：机器上现存的异常不倒一遍，避免刚开启就被历史问题刷屏
                for e in hw["active"].values():
                    e["sent"] = 1
                    e["sent_ts"] = now
                hw["recovered"] = []
                hw["day"] = today
                hw_state_save(data_dir, hw)
                print("[fnmonitor] 硬件告警首次记录基线（%d 条未恢复），本轮不发通知"
                      % len(hw["active"]))
                return {"ok": True, "baseline": True, "active": len(hw["active"])}
            events, marked = [], []
            for k, e in hw["active"].items():
                if not e.get("sent"):
                    events.append(_hw_event("new", k, e, now))
                    marked.append(k)
                elif now - float(e.get("sent_ts") or 0) >= HW_REMIND_DAYS * 86400:
                    events.append(_hw_event("worse", k, e, now))
                    marked.append(k)
            for r in hw["recovered"]:
                events.append(_hw_event("recovered", r.get("key") or "", r, now))
            if not events:
                hw["day"] = today
                hw_state_save(data_dir, hw)
                return {"ok": True, "events": 0}
            try:
                port = int((config or {}).get("port") or 0) or 8777
            except Exception:
                port = 8777
            subject, body = notify_build(events, now, port)
            ok, res = notify_send_all(cfg, subject, body)
            if ok:
                for k in marked:
                    hw["active"][k]["sent"] = 1
                    hw["active"][k]["sent_ts"] = now
                hw["recovered"] = []
                hw["day"] = today
                hw_state_save(data_dir, hw)
                print("[fnmonitor] 硬件告警已发送：%s" % subject)
                return {"ok": True, "events": len(events), "subject": subject}
            # 失败：不回写 sent 状态，10 分钟后再试（每次 10 秒重试会把 SMTP 打爆）
            hw_state_save(data_dir, hw)
            print("[fnmonitor] 硬件告警发送失败：%s" % res)
            return {"ok": False, "error": res}
        finally:
            _HW_LOCK.release()
    except Exception:
        traceback.print_exc()
        return None


# 采集线程调用的入口：只做「到点没到点」的判断，真正的读取与发信丢后台线程。
# iDRAC8 一个请求 5 秒，绝不能放进采集主循环——那会让风扇/功耗/温度停更十几秒。
_HW_JOB = [None]
_HW_CHECK_TS = [0.0]


def _hw_due(data_dir, now=None):
    """毫秒级判断：现在是否该发硬件告警汇总（不碰 iDRAC，不写盘）。"""
    now = now or time.time()
    if now - _HW_CHECK_TS[0] < 30:        # 最多 30 秒检查一次，省掉无谓的文件读
        return False
    _HW_CHECK_TS[0] = now
    cfg = notify_load(data_dir)
    if not cfg.get("hw_enabled"):
        return False
    if not any(c.get("enabled") for c in (cfg.get("channels") or [])):
        return False
    lt = time.localtime(now)
    hh, mm = notify_hw_time(cfg)
    if (lt.tm_hour, lt.tm_min) < (hh, mm):
        return False
    hw = hw_state_load(data_dir)
    if hw and hw.get("day") == time.strftime("%Y-%m-%d", lt):
        return False
    if hw and now - float(hw.get("last_try") or 0) < HW_RETRY_GAP:
        return False
    return True


def notify_hw_schedule(data_dir, config=None):
    """采集线程每轮调用一次：到点就起一条后台线程去发，立刻返回。"""
    try:
        if _HW_JOB[0] is not None and _HW_JOB[0].is_alive():
            return False
        if not _hw_due(data_dir):
            return False
        t = threading.Thread(target=notify_hw_tick, args=(data_dir, config),
                             name="fnm-hw-notify", daemon=True)
        _HW_JOB[0] = t
        t.start()
        return True
    except Exception:
        traceback.print_exc()
        return False


# ---------------------------------------------------------------------------
# 定时推送报告：按用户设定的周期，把 fnmonitor 采集的各模块数据汇总推送
# ---------------------------------------------------------------------------
_REPORT_JOB = [None]
_REPORT_CHECK_TS = [0.0]


def _report_due(cfg, now=None):
    """判断定时报告是否该发（不读盘、不联网，纯时间判断）。"""
    now = now or time.time()
    if now - _REPORT_CHECK_TS[0] < 30:
        return False
    _REPORT_CHECK_TS[0] = now
    if not cfg.get("report_enabled"):
        return False
    if not any(c.get("enabled") for c in (cfg.get("channels") or [])):
        return False
    sch = cfg.get("report_schedule") or {}
    stype = sch.get("type") or "daily"
    lt = time.localtime(now)
    last_ok = float(cfg.get("report_last_sent") or 0)
    last_fail = float(cfg.get("report_last_fail") or 0)
    # 周期判定用「上次尝试」时间（成功或失败都算）：失败后同一周期不再每 30 秒重发，
    # 否则会被渠道限流（PushPlus 会直接返回「用户账号使用受限」）。原来的退避条件
    # 用 report_last_sent 做基准，失败时该值不变，等于永远不退避。
    last = max(last_ok, last_fail)
    # 失败退避：距上次失败不足 REPORT_RETRY_GAP 时不重试
    if last_fail > 0 and now - last_fail < REPORT_RETRY_GAP:
        return False
    if stype == "hourly":
        # 每小时整点过 1 分内可触发；同一小时只发一次
        hour_key = time.strftime("%Y%m%d%H", lt)
        last_hour = time.strftime("%Y%m%d%H", time.localtime(last)) if last else ""
        return lt.tm_min <= 2 and hour_key != last_hour
    if stype == "daily":
        hh, mm = _parse_hhmm(sch.get("time", "08:00"))
        if (lt.tm_hour, lt.tm_min) < (hh, mm):
            return False
        day_key = time.strftime("%Y%m%d", lt)
        last_day = time.strftime("%Y%m%d", time.localtime(last)) if last else ""
        return day_key != last_day
    if stype == "weekly":
        hh, mm = _parse_hhmm(sch.get("time", "08:00"))
        wd = int(sch.get("weekday", 0))  # 0=Mon
        if lt.tm_wday != wd or (lt.tm_hour, lt.tm_min) < (hh, mm):
            return False
        week_key = time.strftime("%Y%W", lt)
        last_week = time.strftime("%Y%W", time.localtime(last)) if last else ""
        return week_key != last_week
    if stype == "monthly":
        hh, mm = _parse_hhmm(sch.get("time", "08:00"))
        day = int(sch.get("day", 1))
        if lt.tm_mday != day or (lt.tm_hour, lt.tm_min) < (hh, mm):
            return False
        mon_key = time.strftime("%Y%m", lt)
        last_mon = time.strftime("%Y%m", time.localtime(last)) if last else ""
        return mon_key != last_mon
    if stype == "interval":
        iv = max(1, int(sch.get("interval_minutes", 60))) * 60
        return now - last >= iv
    return False


def _parse_hhmm(s):
    raw = str(s or "").strip()
    m = re.match(r"^(\d{1,2})\s*:\s*(\d{1,2})$", raw)
    if not m:
        return 8, 0
    return max(0, min(23, int(m.group(1)))), max(0, min(59, int(m.group(2))))


def _fmt_uptime(sec):
    if not sec or sec <= 0:
        return "--"
    sec = int(sec)
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return "%d 天 %d 小时 %d 分" % (d, h, m)
    if h:
        return "%d 小时 %d 分" % (h, m)
    return "%d 分" % m


def _report_power_stats(db, app_config):
    """定时报告用的今日/本月能耗与电费：直接对功率历史按时间累加（与功耗统计的 history 兜底口径一致）。"""
    if db is None:
        return {}
    try:
        import datetime
        now = time.time()
        d0 = datetime.datetime.now()
        today_sec = now - datetime.datetime(d0.year, d0.month, d0.day).timestamp()
        month_sec = now - datetime.datetime(d0.year, d0.month, 1).timestamp()
        hist_dt = int((app_config or {}).get("history_interval", 60) or 60)
        rate = float((app_config or {}).get("power_rate_yuan", 0.6) or 0.6)
        periods = sanitize_price_periods((app_config or {}).get("power_price_periods"))
        today_kwh, today_yuan = db.energy_cost(today_sec, periods, rate, default_dt=hist_dt)
        month_kwh, month_yuan = db.energy_cost(month_sec, periods, rate, default_dt=hist_dt)
        return {"today_kwh": round(today_kwh, 4), "month_kwh": round(month_kwh, 4),
                "today_yuan": round(today_yuan, 2), "month_yuan": round(month_yuan, 2)}
    except Exception:
        return {}


def notify_report_collect(snapshot, data_dir, cfg, extra=None, vms_monitor=None):
    """从采集快照中按用户勾选的模块收集报告数据。

    extra：补充数据（如 weather，不在 collector 快照里），可选。
    """
    mods = cfg.get("report_modules") or []
    snap = snapshot or {}
    extra = extra or {}
    payload = {}
    sysinfo = system_info() if "system" in mods else {}

    if "system" in mods:
        ips = sysinfo.get("ips") or []
        ip_str = "、".join((i.get("ipv4") or ["--"])[0] for i in ips[:3]) or "--"
        hw_cpu = (snap.get("hardware") or {}).get("cpu") or {}
        payload["system"] = {
            "hostname": sysinfo.get("hostname", "--"),
            "fnos_version": sysinfo.get("fnos_version", "--"),
            "kernel": sysinfo.get("kernel", "--"),
            "uptime": _fmt_uptime(sysinfo.get("uptime")),
            "ip": ip_str,
            "cpu_model": sysinfo.get("cpu_model") or hw_cpu.get("model") or "--",
            "cores": hw_cpu.get("cores") or 0,
            "arch": sysinfo.get("arch", "--"),
        }
    if "cpu" in mods:
        cpu = snap.get("cpu") or {}
        hw_cpu = (snap.get("hardware") or {}).get("cpu") or {}
        load = cpu.get("load") or []
        payload["cpu"] = {
            "percent": round(cpu.get("percent", 0) or 0, 1),
            "model": sysinfo.get("cpu_model") or hw_cpu.get("model") or "--",
            "cores": hw_cpu.get("cores") or 0,
            "threads": hw_cpu.get("threads") or cpu.get("threads") or 0,
            "load_1": load[0] if len(load) > 0 else 0,
            "load_5": load[1] if len(load) > 1 else 0,
            "load_15": load[2] if len(load) > 2 else 0,
            "freq_mhz": cpu.get("frequency_mhz") or 0,
        }
    if "memory" in mods:
        mem = snap.get("mem") or {}
        payload["memory"] = {
            "percent": round(mem.get("percent", 0) or 0, 1),
            "total_gb": round((mem.get("total") or 0) / 1024 / 1024 / 1024, 1),
            "used_gb": round((mem.get("used") or 0) / 1024 / 1024 / 1024, 1),
            "cached_gb": round((mem.get("cached") or 0) / 1024 / 1024 / 1024, 1),
            "buffers_gb": round((mem.get("buffers") or 0) / 1024 / 1024 / 1024, 1),
            "swap_percent": round(mem.get("swap_percent", 0) or 0, 1),
            "swap_used_gb": round((mem.get("swap_used") or 0) / 1024 / 1024 / 1024, 1),
            "swap_total_gb": round((mem.get("swap_total") or 0) / 1024 / 1024 / 1024, 1),
        }
    if "load" in mods:
        cpu = snap.get("cpu") or {}
        load = cpu.get("load") or []
        payload["load"] = {"1m": load[0] if len(load) > 0 else 0,
                           "5m": load[1] if len(load) > 1 else 0,
                           "15m": load[2] if len(load) > 2 else 0}
    if "gpu" in mods:
        gpus = snap.get("gpu") or []
        gpu_list = []
        for g in gpus:
            if not isinstance(g, dict):
                continue
            gpu_list.append({
                "name": g.get("name") or "--",
                "vendor": g.get("vendor", "--"),
                "util": g.get("util"),
                "temp": g.get("temp"),
                "mem_pct": g.get("mem_pct"),
                "mem_used_gb": round((g.get("mem_used") or 0) / 1024 / 1024 / 1024, 2) if g.get("mem_used") else None,
                "mem_total_gb": round((g.get("mem_total") or 0) / 1024 / 1024 / 1024, 2) if g.get("mem_total") else None,
                "power_w": g.get("power_w"),
            })
        payload["gpu"] = {"count": len(gpu_list), "gpus": gpu_list}
    if "temp" in mods:
        t = snap.get("temp") or {}
        payload["temp"] = {
            "cpu": t.get("cpu"),
            "system": t.get("system"),
            "disks": t.get("disks") or [],
        }
    if "fan" in mods:
        # 优先用 sensors（含 iDRAC 带外风扇），兜底用 hwmon 直读
        sensors = snap.get("sensors") or {}
        fans = sensors.get("fans") if isinstance(sensors, dict) else None
        if not fans:
            fans = snap.get("fans") or []
        fan_list = []
        for f in fans or []:
            if not isinstance(f, dict):
                continue
            fan_list.append({"name": f.get("name") or "风扇", "rpm": f.get("rpm") or 0})
        payload["fan"] = {"count": len(fan_list), "fans": fan_list}
    if "disk" in mods or "smart" in mods:
        disks = snap.get("disks_detail") or snap.get("disks") or []
        disk_list = []
        for d in disks:
            if not isinstance(d, dict):
                continue
            size_bytes = d.get("size")
            if size_bytes:
                # 与界面 F.dsize 同口径（十进制 GB/TB），否则同一块盘在推送报告里
                # 显示 931.3G、在面板里显示 1000GB，用户会认为容量统计错了。
                size_gb = round(size_bytes / 1e9, 1)
            else:
                size_gb = d.get("size_gb") or 0
            temp = d.get("temp")
            if temp is None:
                temp = d.get("temp_c")
            temp_str = "--" if temp is None else temp
            if d.get("state") == "standby" or d.get("standby"):
                power = "休眠"
            elif d.get("power_status"):
                power = d.get("power_status")
            else:
                power = "运行"
            disk_list.append({
                "name": d.get("name") or d.get("dev") or d.get("slot") or "?",
                "model": d.get("model") or "--",
                "size_gb": size_gb,
                "used_percent": d.get("percent") or 0,
                "temp": temp_str,
                "health": d.get("grade") or d.get("health") or d.get("status") or "--",
                "power": power,
                "serial": d.get("serial") or "--",
                "power_on_hours": d.get("power_on_hours") or "--",
            })
        if "disk" in mods:
            payload["disk"] = {"count": len(disk_list), "disks": disk_list,
                               "total_percent": round(snap.get("disk_total", 0) or 0, 1),
                               # 十进制口径，与面板显示的 TB 完全一致
                               "used_tb": round((snap.get("disk_used") or 0) / 1e12, 2),
                               "size_tb": round((snap.get("disk_size") or 0) / 1e12, 2)}
        if "smart" in mods:
            bad = [d for d in disk_list if str(d.get("health", "")).lower() in ("crit", "故障", "warn", "留意")]
            payload["smart"] = {"total": len(disk_list), "bad": len(bad),
                                "bad_list": [{"name": d["name"], "health": d.get("health", ""),
                                              "serial": d.get("serial", "--")} for d in bad]}
    if "storage" in mods:
        raid = snap.get("raid")
        if isinstance(raid, list):
            raid_list = raid
        elif isinstance(raid, dict):
            raid_list = raid.get("controllers") or raid.get("arrays") or []
        else:
            raid_list = []
        payload["storage"] = {
            "pools": snap.get("disk_pools", 0) or 0,
            "raid": raid_list if isinstance(raid_list, list) else [],
        }
    if "network" in mods:
        # 过滤虚拟网卡（docker/veth/br-/virbr/vnet/tun/tap/vxlan/wg）
        VIRT = ("docker", "veth", "virbr", "br-", "vnet", "tun", "tap", "vxlan", "wg")
        hw_net = (snap.get("hardware") or {}).get("net") or []
        ip_by_if = {}
        speed_by_if = {}
        for h in hw_net:
            if not isinstance(h, dict):
                continue
            nm = h.get("name") or h.get("iface")
            if not nm or nm.startswith(VIRT):
                continue
            ipv4 = h.get("ipv4") or []
            ip_by_if[nm] = ipv4[0] if ipv4 else (h.get("ip") or "--")
            speed_by_if[nm] = h.get("speed_mbps") or h.get("speed") or 0
        nets = snap.get("net") or []
        net_list = []
        seen = set()
        for n in nets:
            if not isinstance(n, dict):
                continue
            nm = n.get("name") or n.get("iface") or "?"
            if nm.startswith(VIRT):
                continue
            seen.add(nm)
            net_list.append({
                "name": nm,
                "ip": ip_by_if.get(nm, "--"),
                "speed": speed_by_if.get(nm, 0),
                "rx_rate": n.get("rx_rate", 0) or 0,
                "tx_rate": n.get("tx_rate", 0) or 0,
            })
        for h in hw_net:
            if not isinstance(h, dict):
                continue
            nm = h.get("name") or h.get("iface")
            if not nm or nm in seen or nm.startswith(VIRT):
                continue
            net_list.append({
                "name": nm,
                "ip": ip_by_if.get(nm, "--"),
                "speed": speed_by_if.get(nm, 0),
                "rx_rate": 0, "tx_rate": 0,
            })
        payload["network"] = {"count": len(net_list), "interfaces": net_list}
    if "power" in mods:
        pwr = snap.get("power") or {}
        src_map = {"rapl": "RAPL 实测", "idrac": "iDRAC", "estimated": "模型估算", "unknown": "不可用"}
        # kWh / 电费不在采集快照里（快照只有实时瓦数），由调用方经 extra["power_stats"] 注入
        ps = extra.get("power_stats") or {}
        payload["power"] = {
            "watts": round(pwr.get("total") or pwr.get("watts") or pwr.get("power") or 0, 1),
            "source": src_map.get(pwr.get("source"), pwr.get("source") or "--"),
            "ok": bool(pwr.get("ok")),
            "today_kwh": round(pwr.get("today_kwh") or pwr.get("kwh_today") or ps.get("today_kwh") or 0, 3),
            "today_yuan": round(pwr.get("today_yuan") or pwr.get("yuan_today") or ps.get("today_yuan") or 0, 2),
            "month_kwh": round(ps.get("month_kwh") or 0, 3),
            "month_yuan": round(ps.get("month_yuan") or 0, 2),
        }
    if "docker" in mods:
        dk = snap.get("docker") or {}
        ctrs = dk.get("containers") or dk.get("list") or []
        running = sum(1 for c in ctrs if isinstance(c, dict) and (c.get("state") or "").lower() in ("running", "运行中"))
        ctr_list = []
        for c in ctrs:
            if not isinstance(c, dict):
                continue
            st = (c.get("status_zh") or c.get("state") or "--").strip()
            ctr_list.append({
                "name": c.get("name") or "--",
                "state": st,
                "cpu": c.get("cpu") or "--",
                "mem": c.get("mem_percent") or "--",
            })
        payload["docker"] = {"total": len(ctrs), "running": running,
                             "stopped": len(ctrs) - running, "containers": ctr_list}
    if "vms" in mods:
        vms = snap.get("vms") or {}
        vlist = vms.get("vms") or vms.get("list") or []
        # VMs 不在 collector 快照里（按需采集），若快照为空且提供了 vms_monitor，则现采一次
        if not vlist and vms_monitor is not None:
            try:
                vdata = vms_monitor.collect()
                if isinstance(vdata, dict):
                    vlist = vdata.get("vms") or []
            except Exception:
                traceback.print_exc()
        running = 0
        vm_list = []
        for v in vlist:
            if not isinstance(v, dict):
                continue
            is_run = bool(v.get("running")) or (v.get("state") or "").lower() in ("running", "运行中", "on")
            if is_run:
                running += 1
            mem_b, mem_max_b = v.get("mem"), v.get("mem_max")
            ips = v.get("ips") or []
            vm_list.append({
                "name": v.get("title") or v.get("name") or v.get("uuid") or "--",
                "state": v.get("state_zh") or v.get("state") or "--",
                "running": is_run,
                "vcpus": v.get("vcpus"),
                "cpu": v.get("cpu"),
                "mem_gb": round(mem_b / 1024 / 1024 / 1024, 1) if mem_b else None,
                "mem_max_gb": round(mem_max_b / 1024 / 1024 / 1024, 1) if mem_max_b else None,
                "uptime": _fmt_uptime(v.get("uptime")) if v.get("uptime") else "",
                "ip": ips[0] if ips else "",
            })
        payload["vms"] = {"total": len(vlist), "running": running, "vms": vm_list}
    if "idrac" in mods:
        try:
            icfg = idrac_load(data_dir)
            if icfg.get("enabled") and icfg.get("host"):
                payload["idrac"] = {"host": icfg.get("host", "--"), "configured": True}
            else:
                payload["idrac"] = {"configured": False}
        except Exception:
            payload["idrac"] = {"configured": False}
    if "ups" in mods:
        ups = snap.get("ups") or extra.get("ups") or {}
        if not ups and _UPS_AVAILABLE:
            try:
                _s = _ups_mod.ups_latest()
                if _s and _s.get("ok"):
                    ups = _s
            except Exception:
                pass
        if ups:
            live = ups.get("live") or {}
            dev = ups.get("device") or {}
            ups_name = dev.get("model") or dev.get("name") or "--"
            if dev.get("mfr"):
                ups_name = dev["mfr"] + " " + ups_name
            labels = live.get("labels") or []
            ups_status = " · ".join(labels) if labels else (live.get("status") or "--")
            payload["ups"] = {
                "present": True, "status": ups_status,
                "name": ups_name,
                "in_v": live.get("in_v"), "out_v": live.get("out_v"),
                "out_a": live.get("out_a"), "out_w": live.get("out_w"),
                "load": live.get("load"), "chg": live.get("chg"),
                "rt_min": round(live.get("rt") / 60) if live.get("rt") else None,
                "bat_v": live.get("bat_v"), "temp": live.get("temp"),
            }
        else:
            payload["ups"] = {"present": False, "status": "--"}
    if "weather" in mods:
        w = snap.get("weather") or extra.get("weather") or {}
        payload["weather"] = {
            "city": w.get("city") or w.get("location") or "--",
            "temp": w.get("temp") if w.get("temp") is not None else (w.get("temperature") or "--"),
            "text": w.get("text") or w.get("weather") or w.get("condition") or "--",
            "humidity": w.get("humidity") or w.get("relative_humidity") or "--",
            "wind": w.get("wind_speed") or w.get("wind") or "--",
        }
    return payload


def notify_report_build(cfg, payload, now):
    """把采集到的各模块数据组装成推送正文（纯文本 + emoji，支持简略/详细）。

    不用 Markdown：部分渠道（邮件 / Server酱 / Bark / 企微 text 等）按纯文本渲染，
    ** 与 ## 会原样露出。"""
    detail = cfg.get("report_detail") == "detail"
    lines = []
    ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(now))
    lines.append("📊 fnMonitor定时报告")
    lines.append("🕐 %s" % ts)
    lines.append("")

    def _sec(emoji, title):
        lines.append("")
        lines.append("%s %s" % (emoji, title))

    def _kv(k, v):
        """键 + 值。"""
        lines.append("%s：%s" % (k, v))

    if "system" in payload:
        s = payload["system"]
        _sec("🖥", "系统信息")
        _kv("主机名", s.get("hostname", "--"))
        _kv("飞牛版本", s.get("fnos_version", "--"))
        if detail:
            _kv("内核", s.get("kernel", "--"))
            _kv("架构", s.get("arch", "--"))
        _kv("运行时长", s.get("uptime", "--"))
        _kv("内网IP", s.get("ip", "--"))
        if detail and s.get("cpu_model"):
            _kv("CPU 型号", s.get("cpu_model", "--"))

    if "cpu" in payload:
        c = payload["cpu"]
        _sec("⚡", "CPU")
        _kv("使用率", "%s%%" % c.get("percent", "--"))
        if c.get("model") and c["model"] != "--":
            _kv("型号", c["model"])
        _kv("核心/线程", "%s 核 / %s 线程" % (c.get("cores", "--"), c.get("threads", "--")))
        if detail:
            _kv("负载", "1m: %s  5m: %s  15m: %s" % (c.get("load_1", "--"), c.get("load_5", "--"), c.get("load_15", "--")))
            if c.get("freq_mhz"):
                _kv("主频", "%s MHz" % c["freq_mhz"])

    if "memory" in payload:
        m = payload["memory"]
        _sec("💾", "内存")
        _kv("使用率", "%s%%" % m.get("percent", "--"))
        _kv("已用", "%s / %s GB" % (m.get("used_gb", "--"), m.get("total_gb", "--")))
        if detail:
            _kv("缓存", "%s GB" % m.get("cached_gb", "--"))
            _kv("缓冲区", "%s GB" % m.get("buffers_gb", "--"))
            if m.get("swap_total_gb"):
                _kv("Swap", "%s / %s GB（%s%%）" % (
                    m.get("swap_used_gb", "--"), m.get("swap_total_gb", "--"), m.get("swap_percent", "--")))

    if "load" in payload:
        l = payload["load"]
        _sec("📈", "系统负载")
        _kv("1 分钟", l.get("1m", "--"))
        _kv("5 分钟", l.get("5m", "--"))
        _kv("15 分钟", l.get("15m", "--"))

    if "gpu" in payload:
        g = payload["gpu"]
        _sec("🎮", "显卡")
        gpus = g.get("gpus") or []
        if not gpus:
            lines.append("未检测到独立显卡")
        elif detail:
            for gp in gpus[:6]:
                util = gp.get("util")
                util_str = ("%s%%" % util) if util is not None else "--"
                temp = gp.get("temp")
                temp_str = ("%s°C" % temp) if temp is not None else "--"
                line = "  • %s：利用率 %s · 温度 %s" % (gp.get("name", "?"), util_str, temp_str)
                mp = gp.get("mem_pct")
                mu = gp.get("mem_used_gb")
                mt = gp.get("mem_total_gb")
                if mp is not None:
                    line += " · 显存 %s%%" % mp
                elif mu is not None and mt is not None:
                    line += " · 显存 %s / %s GB" % (mu, mt)
                pw = gp.get("power_w")
                if pw is not None:
                    line += " · 功耗 %s W" % pw
                lines.append(line)
        else:
            utils = [gp.get("util") for gp in gpus if isinstance(gp, dict) and gp.get("util") is not None]
            temps = [gp.get("temp") for gp in gpus if isinstance(gp, dict) and gp.get("temp") is not None]
            avg_util = round(sum(utils) / len(utils), 1) if utils else None
            max_temp = max(temps) if temps else None
            line = "共 %d 块显卡" % len(gpus)
            if avg_util is not None:
                line += " · 平均利用率 %s%%" % avg_util
            if max_temp is not None:
                line += " · 最高温度 %s°C" % max_temp
            lines.append(line)

    if "temp" in payload:
        t = payload["temp"]
        _sec("🌡", "温度")
        cpu_t = t.get("cpu")
        sys_t = t.get("system")
        if cpu_t is not None:
            _kv("CPU", "%s°C" % cpu_t)
        if sys_t is not None:
            _kv("主板", "%s°C" % sys_t)
        if cpu_t is None and sys_t is None:
            lines.append("未检测到温度传感器")
        if detail:
            disks_t = t.get("disks") or []
            for dt in disks_t[:10]:
                if isinstance(dt, dict) and dt.get("temp") is not None:
                    lines.append("  • %s：%s°C" % (dt.get("name", "?"), dt.get("temp")))

    if "fan" in payload:
        f = payload["fan"]
        _sec("🌀", "风扇")
        fans = f.get("fans") or []
        if not fans:
            lines.append("未检测到风扇")
        elif detail:
            for fn in fans[:12]:
                rpm = fn.get("rpm") or 0
                flag = "🟢" if rpm > 0 else "⚪"
                lines.append("  • %s %s：%s RPM" % (flag, fn.get("name", "?"), rpm))
        else:
            rpms = [fn.get("rpm") or 0 for fn in fans if isinstance(fn, dict)]
            running = sum(1 for r in rpms if r > 0)
            avg_rpm = round(sum(rpms) / len(rpms)) if rpms else 0
            lines.append("共 %d 个风扇 · 运行 %d 个 · 平均 %s RPM" % (len(fans), running, avg_rpm))

    if "disk" in payload:
        d = payload["disk"]
        _sec("💿", "硬盘")
        lines.append("共 %d 块盘 · 总容量 %s TB · 已用 %s TB（%s%%）" % (
            d.get("count", 0), d.get("size_tb", "--"), d.get("used_tb", "--"), d.get("total_percent", "--")))
        if detail:
            for dk in (d.get("disks") or [])[:15]:
                line = "  • %s %s · %sG" % (dk.get("name", "?"), dk.get("model", "--"), dk.get("size_gb", "--"))
                line += " · 已用 %s%%" % dk.get("used_percent", "--")
                line += " · %s°C · %s · %s" % (dk.get("temp", "--"), dk.get("health", "--"), dk.get("power", "--"))
                poh = dk.get("power_on_hours", "--")
                if poh and poh != "--":
                    line += " · 通电 %s h" % poh
                lines.append(line)
        else:
            disks = d.get("disks") or []
            bad = [dk for dk in disks if str(dk.get("health", "")).lower() in ("crit", "故障", "warn", "留意")]
            standby = sum(1 for dk in disks if dk.get("power") == "休眠")
            line = "运行 %d · 休眠 %d" % (len(disks) - standby, standby)
            if bad:
                line += " · ⚠️ 异常 %d" % len(bad)
            lines.append(line)

    if "smart" in payload:
        s = payload["smart"]
        _sec("🩺", "SMART 健康")
        if s.get("bad"):
            lines.append("⚠️ %d 块异常：" % s["bad"])
            for b in (s.get("bad_list") or [])[:10]:
                lines.append("  • %s — %s" % (b.get("name", "?"), b.get("health", "--")))
        else:
            lines.append("✅ 全部正常（共 %d 块）" % s.get("total", 0))

    if "storage" in payload:
        st = payload["storage"]
        _sec("🗄", "存储池 / 阵列")
        _kv("存储池", "%s 个" % st.get("pools", 0))
        raids = st.get("raid") or []
        if raids:
            _kv("RAID 阵列", "%d 个" % len(raids))
            if detail:
                for r in raids[:8]:
                    if isinstance(r, dict):
                        lines.append("  • %s · 状态：%s" % (r.get("device") or r.get("name") or "?", r.get("status") or r.get("state") or "--"))
        else:
            _kv("RAID 阵列", "无")

    if "network" in payload:
        n = payload["network"]
        _sec("🌐", "网络")
        ifs = n.get("interfaces") or []
        if detail:
            for itf in ifs[:10]:
                sp = itf.get("speed", 0)
                sp_str = ("%s Mbps" % sp) if sp else "--"
                rx = itf.get("rx_rate", 0) or 0
                tx = itf.get("tx_rate", 0) or 0
                rate_str = " · ↓%s ↑%s KB/s" % (round(rx, 1), round(tx, 1)) if (rx or tx) else ""
                lines.append("  • %s：%s · %s%s" % (itf.get("name", "?"), itf.get("ip", "--"), sp_str, rate_str))
        else:
            total_rx = sum((itf.get("rx_rate") or 0) for itf in ifs if isinstance(itf, dict))
            total_tx = sum((itf.get("tx_rate") or 0) for itf in ifs if isinstance(itf, dict))
            line = "共 %d 个物理网卡" % len(ifs)
            if total_rx or total_tx:
                line += " · 总流量 ↓%s ↑%s KB/s" % (round(total_rx, 1), round(total_tx, 1))
            lines.append(line)

    if "power" in payload:
        p = payload["power"]
        _sec("🔌", "功耗与电费")
        if p.get("ok"):
            _kv("实时功耗", "%s W" % p.get("watts", "--"))
            if detail:
                _kv("数据来源", p.get("source", "--"))
        else:
            _kv("实时功耗", "无传感器（%s）" % p.get("source", "--"))
        _kv("今日用电", "%s kWh · 电费 %s 元" % (p.get("today_kwh", "--"), p.get("today_yuan", "--")))
        if detail and (p.get("month_kwh") or p.get("month_yuan")):
            _kv("本月用电", "%s kWh · 电费 %s 元" % (p.get("month_kwh", "--"), p.get("month_yuan", "--")))

    if "docker" in payload:
        dk = payload["docker"]
        _sec("🐳", "Docker 容器")
        lines.append("共 %d 个 · 运行 %d · 停止 %d" % (
            dk.get("total", 0), dk.get("running", 0), dk.get("stopped", 0)))
        if detail:
            for c in (dk.get("containers") or [])[:20]:
                st = c.get("state", "--")
                flag = "🟢" if st in ("running", "运行中") else "🔴"
                line = "  • %s %s · %s" % (flag, c.get("name", "?"), st)
                cpu_v = c.get("cpu")
                mem_v = c.get("mem")
                if cpu_v not in ("--", None, "") or mem_v not in ("--", None, ""):
                    line += " · CPU %s%% · MEM %s%%" % (cpu_v or "--", mem_v or "--")
                lines.append(line)

    if "vms" in payload:
        v = payload["vms"]
        _sec("💻", "虚拟机")
        lines.append("共 %d 台 · 运行 %d" % (v.get("total", 0), v.get("running", 0)))
        if detail:
            for vm in (v.get("vms") or [])[:15]:
                flag = "🟢" if vm.get("running") else "🔴"
                line = "  • %s %s · %s" % (flag, vm.get("name", "?"), vm.get("state", "--"))
                parts = []
                if vm.get("vcpus"):
                    parts.append("%s vCPU" % vm["vcpus"])
                if vm.get("mem_gb") is not None:
                    parts.append("内存 %s / %s GB" % (vm["mem_gb"], vm.get("mem_max_gb") or "--"))
                if vm.get("cpu") is not None:
                    parts.append("CPU %s%%" % vm["cpu"])
                if vm.get("ip"):
                    parts.append(vm["ip"])
                if vm.get("uptime"):
                    parts.append("运行 %s" % vm["uptime"])
                if parts:
                    line += " · " + " · ".join(parts)
                lines.append(line)

    if "idrac" in payload:
        i = payload["idrac"]
        _sec("🔧", "iDRAC 硬件")
        if i.get("configured"):
            _kv("状态", "✅ 已连接")
            _kv("地址", i.get("host", "--"))
        else:
            _kv("状态", "❌ 未配置")

    if "ups" in payload:
        u = payload["ups"]
        _sec("🔋", "UPS 电源")
        if u.get("present"):
            _kv("设备", u.get("name", "--"))
            _kv("状态", u.get("status", "--"))
            out = ""
            if u.get("out_v") is not None:
                out += "输出电压 %.1f V" % u["out_v"]
            if u.get("out_a") is not None:
                out += " · 电流 %.2f A" % u["out_a"] if out else "电流 %.2f A" % u["out_a"]
            if u.get("out_w") is not None:
                out += " · 功率 %d W" % u["out_w"]
            if out:
                _kv("输出", out)
            parts = []
            if u.get("in_v") is not None:
                parts.append("输入 %.1f V" % u["in_v"])
            if u.get("load") is not None:
                parts.append("负载 %.0f%%" % u["load"])
            if parts:
                _kv("电网", " · ".join(parts))
            batp = []
            if u.get("chg") is not None:
                batp.append("电量 %.0f%%" % u["chg"])
            if u.get("bat_v") is not None:
                batp.append("电压 %.2f V" % u["bat_v"])
            if u.get("rt_min") is not None:
                batp.append("续航约 %d min" % u["rt_min"])
            if batp:
                _kv("电池", " · ".join(batp))
            if u.get("temp") is not None:
                _kv("温度", "%.1f ℃" % u["temp"])
        else:
            _kv("状态", "UPS 未启用 / 未检测到")

    if "weather" in payload:
        w = payload["weather"]
        _sec("🌤", "天气")
        _kv("城市", w.get("city", "--"))
        _kv("天气", w.get("text", "--"))
        _kv("温度", "%s°C" % w.get("temp", "--"))
        if detail:
            if w.get("humidity") not in ("--", None):
                _kv("湿度", "%s%%" % w["humidity"])
            if w.get("wind") not in ("--", None):
                _kv("风速", w["wind"])

    lines.append("")
    lines.append("— fnmonitor 定时报告")
    return "\n".join(lines)


def notify_report_tick(data_dir, config, snapshot, vms_monitor=None, db=None):
    """后台线程：采集 → 组装 → 发送定时报告。"""
    try:
        cfg = notify_load(data_dir)
        if not cfg.get("report_enabled"):
            return None
        if not any(c.get("enabled") for c in (cfg.get("channels") or [])):
            return None
        # 天气不在 collector 快照里，单独取
        extra = {}
        if "weather" in (cfg.get("report_modules") or []):
            try:
                extra["weather"] = fetch_weather(config.get("weather_city") or "")
            except Exception:
                extra["weather"] = {}
        # kWh / 电费同样不在快照里，用历史库现算
        if "power" in (cfg.get("report_modules") or []):
            ps = _report_power_stats(db, config)
            if ps:
                extra["power_stats"] = ps
        payload = notify_report_collect(snapshot, data_dir, cfg, extra=extra, vms_monitor=vms_monitor)
        now = time.time()
        body = notify_report_build(cfg, payload, now)
        prefix = cfg.get("notify_title_prefix") or "fnMonitor"
        subject = "[%s] 定时报告 · %s" % (prefix, time.strftime("%Y-%m-%d %H:%M", time.localtime(now)))
        # 定时报告自身有「简略/详细」控制，绕过全局极简推送截断
        ok, res = notify_send_all(cfg, subject, body, skip_minimal=True)
        # 回写 last_sent / last_fail
        try:
            cur = notify_load(data_dir)
            if ok:
                cur["report_last_sent"] = now
                cur.pop("report_last_fail", None)
            else:
                cur["report_last_fail"] = now
            write_json_secure(os.path.join(data_dir, NOTIFY_FILE), cur)
        except Exception:
            pass
        if ok:
            print("[fnmonitor] 定时报告已发送：%s" % subject)
            return {"ok": True, "subject": subject}
        print("[fnmonitor] 定时报告发送失败：%s" % res)
        return {"ok": False, "error": res}
    except Exception:
        traceback.print_exc()
        return None


def notify_report_schedule(data_dir, config, snapshot, vms_monitor=None, db=None):
    """采集线程每轮调用：到点就起后台线程发报告，立刻返回。"""
    try:
        if _REPORT_JOB[0] is not None and _REPORT_JOB[0].is_alive():
            return False
        cfg = notify_load(data_dir)
        if not _report_due(cfg):
            return False
        t = threading.Thread(target=notify_report_tick, args=(data_dir, config, snapshot, vms_monitor, db),
                             name="fnm-report", daemon=True)
        _REPORT_JOB[0] = t
        t.start()
        return True
    except Exception:
        traceback.print_exc()
        return False


def notify_test(data_dir, channel="all", *, single=False):
    """设置页「发送测试」：发一条样例消息验证单个渠道。

    渠道卡片传 single=True，仅测试已保存的指定渠道。旧调用保留批量测试与回退行为。
    """
    cfg = notify_load(data_dir)
    channels = cfg.get("channels") or []
    ch_id = str(channel or "all").strip()
    label_map = {cid: lab for cid, lab, _fn in NOTIFY_CHANNELS}
    send_fn_map = {cid: fn_name for cid, _l, fn_name in NOTIFY_CHANNELS}

    if ch_id == "all" and not single:
        want = [c for c in channels if c.get("enabled")]
        if not want:
            return {"ok": False, "error": "请先开启任一通知渠道并保存",
                    "channels": {}, "channel": ch_id}
    else:
        target = next((c for c in channels if c.get("id") == ch_id), None)
        if target is None:
            if single:
                return {"ok": False, "error": "未找到该渠道，请先保存通知配置或刷新页面后再测试",
                        "channels": {}, "channel": ch_id}
            # 兼容旧调用：渠道 id 不存在时回退到全部已启用渠道
            want = [c for c in channels if c.get("enabled")]
            if not want:
                return {"ok": False, "error": "未找到该渠道，且没有已启用的渠道",
                        "channels": {}, "channel": ch_id}
        elif not target.get("enabled"):
            return {"ok": False, "channels": {}, "channel": ch_id,
                    "error": "%s当前是关闭的：先打开开关并「保存」，再点发送测试"
                             % (target.get("name") or label_map.get(target.get("type"), ""))}
        else:
            want = [target]
    if len(want) == 1:
        ch_label = want[0].get("name") or label_map.get(want[0].get("type"), "该")
    else:
        ch_label = "通知"
    subject = "【测试】fnMonitor推送验证"
    body = "这是一条来自fnMonitor的测试消息。\n收到本消息，证明「%s」推送渠道配置正确、可以正常收发。\n\n时间：%s" % (
        ch_label, time.strftime("%Y-%m-%d %H:%M:%S"))
    # 测试消息也应用标题前缀 / 极简推送，但不经过勿扰（测试就是要立即收到）
    subject, body = _notify_apply_global(cfg, subject, body)
    res = {}
    for c in want:
        fn_name = send_fn_map.get(c.get("type"))
        send_fn = _notify_send_func(fn_name) if fn_name else None
        if send_fn is None:
            res[c.get("id")] = {"ok": False, "err": "渠道函数未找到"}
            continue
        ok, err = send_fn(c, subject, body)
        res[c.get("id")] = {"ok": ok, "err": "" if ok else notify_short_err(err)}
    ok = all(v.get("ok") for v in res.values())
    name_by_id = {c.get("id"): c.get("name") or label_map.get(c.get("type"), c.get("id"))
                  for c in channels}
    return {"ok": ok, "channels": res, "channel": ch_id,
            "error": "" if ok else "；".join(
                "%s：%s" % (name_by_id.get(k, k), v.get("err"))
                for k, v in res.items() if v and not v.get("ok"))}


# ---------------------------------------------------------------------------
# iDRAC（Dell PowerEdge 带外管理）：Redfish 读风扇转速 / 温度 / 功耗 / 硬件日志
# ---------------------------------------------------------------------------
# 只依赖标准库 urllib。R730/R740 这一代的 iDRAC8 固件 ≥ 2.40 自带 Redfish 1.x。
# 密码存独立文件 idrac.json（0600），GET /api/idrac 只回 password_set，明文不出网络
# —— 和 notify.json 同一套口径。
IDRAC_FILE = "idrac.json"
# 固定信息台账：机型 / CPU / 内存条 / 阵列卡 / 物理盘槽位 / 卷 / 固件。
# 装机时定死，一个月都不会变，所以只读一次落盘，之后只看文件（见 idrac_static_read）。
IDRAC_STATIC_FILE = "idrac-static.json"
IDRAC_TTL = 60.0                   # 概览缓存：页面刷新不打爆 iDRAC
IDRAC_SLOW_TTL = 600.0             # 旧版「慢组」周期，现已改为只读一次，仅保留兼容
IDRAC_SEL_LIMIT = 20               # 只取最近 N 条硬件日志
# iDRAC8 的 Redfish 慢得出奇：每个请求固定 4.5~6 秒（固件内部逐请求鉴权 + 查询，
# 不是网络问题）。所以：① 一律带 $expand 把一个集合成员一次取全（35 请求 → 8）；
# ② 绝不在采集主线程里同步发请求，改由 IdracPoller 后台线程刷缓存，主线程只读缓存。
# 超时也要放宽，8 秒卡在正常耗时边缘会误判成"连接超时"。
IDRAC_TIMEOUT = 25
_IDRAC_CACHE = {}
_IDRAC_LOCK = threading.Lock()
# 保存配置后立刻唤醒后台轮询，不用等下一个周期（用户刚填完就盼着看到数据）
_IDRAC_WAKE = threading.Event()
_IDRAC_SLOW_WAKE = threading.Event()

IDRAC_DEFAULT = {"enabled": 0, "host": "", "user": "", "password": "",
                 "verify_tls": 0, "sel_alert": 1}

# iDRAC8 的 SEL 在 OEM 的 Logs 下，iDRAC9 走标准 LogServices；两个都试
IDRAC_SEL_PATHS = ("/Managers/iDRAC.Embedded.1/LogServices/Sel/Entries",
                   "/Managers/iDRAC.Embedded.1/Logs/Sel")


def idrac_load(data_dir):
    """读 idrac.json；缺字段回落默认值，格式错误不影响其余字段。"""
    cfg = dict(IDRAC_DEFAULT)
    if not data_dir:
        return cfg
    try:
        with open(os.path.join(data_dir, IDRAC_FILE), "r", encoding="utf-8", errors="ignore") as f:
            user = json.load(f)
        if not isinstance(user, dict):
            user = {}
    except Exception:
        user = {}
    onoff = lambda x: 1 if str(x).lower() in ("1", "true", "on") else 0
    for k in ("enabled", "verify_tls", "sel_alert"):
        if k in user:
            cfg[k] = onoff(user[k])
    for k in ("host", "user", "password"):
        if k in user:
            cfg[k] = str(user[k] or "")
    return cfg


def idrac_static_path(data_dir):
    return os.path.join(data_dir, IDRAC_STATIC_FILE) if data_dir else ""


def idrac_static_read(data_dir, cfg):
    """读「固定信息」台账，不发任何请求。

    机型 / 服务标签 / CPU / 内存条 / 阵列卡 / 物理盘槽位 / 卷 / 固件，装机时就定下来了，
    一个月甚至几个月都不会变；但 iDRAC8 读一轮要 1.5~3 分钟、三十来个请求。
    所以只在第一次连接时读一次落盘，之后每次启动直接从文件灌回内存。

    台账里记着读取时的 host：地址变了（换机器 / 换了 iDRAC）就作废重读，
    免得拿旧机器的槽位张冠李戴。读残的（一块盘都没有）也不认。
    """
    p = idrac_static_path(data_dir)
    if not p or not os.path.exists(p):
        return None
    try:
        with open(p, "r", encoding="utf-8", errors="ignore") as f:
            d = json.load(f)
    except Exception:
        return None
    if not isinstance(d, dict) or not d.get("ok") or not d.get("disks"):
        return None
    if str(d.get("host") or "") != str(cfg.get("host") or ""):
        return None
    return d


def idrac_static_write(data_dir, cfg, out):
    """把固定信息落盘（0600）。写失败只打日志：下次启动重读，不影响当前显示。"""
    p = idrac_static_path(data_dir)
    if not p:
        return
    try:
        body = {k: v for k, v in out.items()
                if k not in ("cached", "from_disk", "partial", "busy", "ts",
                             "error", "refresh_error")}
        body["host"] = str(cfg.get("host") or "")
        body["static_ts"] = float(out.get("static_ts") or time.time())
        write_json_secure(p, body)
    except Exception as e:
        print("[fnmonitor] iDRAC 固定信息写盘失败：%s" % str(e)[:120])


def idrac_static_ensure_loaded(data_dir, cfg=None):
    """内存里没有台账时，从磁盘灌一次（零请求）。返回内存里是否已有可用台账。"""
    if cfg is None:
        cfg = idrac_load(data_dir)
    host = str(cfg.get("host") or "")
    with _IDRAC_LOCK:
        c = _IDRAC_CACHE.get("slow")
    if c and c.get("ok") and c.get("disks") and str(c.get("host") or "") == host:
        return True
    d = idrac_static_read(data_dir, cfg)
    if not d:
        return False
    with _IDRAC_LOCK:
        _IDRAC_CACHE["slow"] = dict(d, ts=float(d.get("static_ts") or 0),
                                    from_disk=True, host=host)
    return True


def idrac_static_valid(data_dir, cfg=None):
    """台账是否已就绪（只看有没有，不加载）。"""
    if cfg is None:
        cfg = idrac_load(data_dir)
    return bool(idrac_static_read(data_dir, cfg))


def idrac_public(cfg):
    """对外可见的配置：只回「密码是否已填」，明文不出网络。"""
    return {"enabled": cfg.get("enabled") or 0,
            "host": cfg.get("host") or "",
            "user": cfg.get("user") or "",
            "verify_tls": cfg.get("verify_tls") or 0,
            "sel_alert": cfg.get("sel_alert") or 0,
            "password_set": bool(str(cfg.get("password") or "").strip())}


def idrac_save(data_dir, data):
    """合并保存。password 传空串 = 不修改（占位符提示「留空不改」）。"""
    cfg = idrac_load(data_dir)
    data = data or {}
    if "host" in data:
        host = str(data.get("host") or "").strip()
        host = re.sub(r"^https?://", "", host).split("/")[0]
        cfg["host"] = clean_text(host, 64)
    if "user" in data:
        cfg["user"] = clean_text(str(data.get("user") or ""), 64)
    pw = str(data.get("password") or "")
    if pw:
        cfg["password"] = pw
    if data.get("clear_password"):
        cfg["password"] = ""
    onoff = lambda x: 1 if str(x).lower() in ("1", "true", "on") else 0
    for k in ("enabled", "verify_tls", "sel_alert"):
        if k in data:
            cfg[k] = onoff(data[k])
    if cfg["enabled"]:
        if not cfg["host"]:
            return cfg, "请填写 iDRAC 地址"
        if not cfg["user"]:
            return cfg, "请填写 iDRAC 用户名"
        if not cfg["password"]:
            return cfg, "请填写 iDRAC 密码（红帽账号授权码那类不行，要 iDRAC 的登录密码）"
    write_json_secure(os.path.join(data_dir, IDRAC_FILE), cfg)
    _IDRAC_WAKE.set()          # 配置变了：让后台轮询立刻重读，不必等周期
    _IDRAC_SLOW_WAKE.set()     # 慢组同样要立刻刷（换机器 / 刚填完地址时）
    return cfg, ""


def idrac_short_err(e):
    """把 urllib / socket 的原始报错翻成人话。"""
    s = str(getattr(e, "reason", None) or e or "")
    low = s.lower()
    if "timed out" in low or "timeout" in low:
        return "连接超时（地址或网络不通）"
    if "certificate" in low or "ssl" in low or "tls" in low:
        return "TLS 握手失败（可尝试关闭证书校验）"
    if "name or service not known" in low or "getaddrinfo" in low or "nodename" in low:
        return "无法解析 iDRAC 地址"
    if "connection refused" in low:
        return "iDRAC 拒绝连接（443 端口未开放）"
    if "network is unreachable" in low or "no route" in low:
        return "网络不可达（网段或路由问题）"
    return "连接失败：%s" % s[:120]


def _idrac_request(cfg, path, timeout=IDRAC_TIMEOUT, query=None):
    """GET 一个 Redfish 路径（path 相对 /redfish/v1）。返回 (json 或 None, 错误文案)。"""
    host = str(cfg.get("host") or "").strip()
    if not host:
        return None, "未配置 iDRAC 地址"
    if not re.match(r"^[A-Za-z0-9_.\-:]+$", host):
        return None, "iDRAC 地址格式不对（只填 IP 或主机名，不要带路径）"
    url = "https://%s/redfish/v1%s" % (host, path)
    if query:
        url += ("&" if "?" in url else "?") + query
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    token = base64.b64encode(("%s:%s" % (cfg.get("user") or "", cfg.get("password") or "")
                              ).encode("utf-8")).decode("ascii")
    req.add_header("Authorization", "Basic " + token)
    ctx = None if cfg.get("verify_tls") else ssl._create_unverified_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            body = resp.read().decode("utf-8", "replace")
        return (json.loads(body) if body.strip() else {}), ""
    except urllib.error.HTTPError as e:
        if e.code == 401:
            return None, "认证失败（用户名或密码错误）"
        if e.code == 403:
            return None, "权限不足（建议用管理员或只读管理员账号）"
        if e.code == 404:
            return None, "该机型/固件不支持此接口（HTTP 404）"
        return None, "iDRAC 返回 HTTP %s" % e.code
    except urllib.error.URLError as e:
        return None, idrac_short_err(e)
    except Exception as e:
        return None, idrac_short_err(e)


def _idrac_name(s):
    """'System Board Fan1A' / 'System Board Fan6 RPM' → 'Fan1A' / 'Fan6'。"""
    s = str(s or "").strip()
    s = re.sub(r"^(System Board|System)\s+", "", s, flags=re.I)
    s = re.sub(r"\s+RPM$", "", s, flags=re.I)
    return s or "?"


def _idrac_fan_sort(name):
    m = re.search(r"(\d+)([A-Za-z]?)", name or "")
    return (int(m.group(1)) if m else 99, (m.group(2) or "").upper())


def _idrac_items(d, key):
    """取集合成员，兼容三种形态：list / 单成员 dict / {"@odata.id": ...} 引用。"""
    if not isinstance(d, dict):
        return []
    v = d.get(key)
    if isinstance(v, list):
        return [x for x in v if isinstance(x, dict)]
    if isinstance(v, dict):
        # 单成员时 iDRAC8 会退化成 dict；纯引用（只有 @odata.id）也在这里返回
        return [v]
    return []


def _idrac_try_fetch(cfg, m):
    """$expand 没生效时成员只剩 @odata.id，补一次请求。

    正常路径（expand 生效）不会走到这里；一旦走到也只是多几次请求，
    上限 20 条，避免 expand 失效时把 14 块盘拆成 78 秒。
    """
    if not isinstance(m, dict):
        return {}
    if len(m) > 2 or not m.get("@odata.id"):
        return m
    path = str(m["@odata.id"]).replace("/redfish/v1", "", 1)
    d, err = _idrac_request(cfg, path)
    return d if (not err and isinstance(d, dict)) else m


def _idrac_parallel(cfg, items, workers=3):
    """把一串「只剩 @odata.id 的引用」并发补全。

    iDRAC8 的 `/Storage/.../Drives` 集合只回引用，14 块盘得一个个取；单请求固定
    5 秒左右，串行要 70~170 秒，槽位就迟迟出不来。实测 3 路并发不会被限流
    （再多就开始回连接超时，连快组都被带崩），一轮压到 40~60 秒。
    已经展开过完整字段的条目不会再发请求。
    """
    items = [x for x in (items or [])]
    todo = [i for i, m in enumerate(items)
            if isinstance(m, dict) and len(m) <= 2 and m.get("@odata.id")]
    if len(todo) < 2:
        return [_idrac_try_fetch(cfg, m) for m in items]
    try:
        from concurrent.futures import ThreadPoolExecutor
    except Exception:                                  # 极端裁剪的解释器里退回串行
        return [_idrac_try_fetch(cfg, m) for m in items]
    out = list(items)
    with ThreadPoolExecutor(max_workers=min(workers, len(todo))) as ex:
        for i, doc in zip(todo, ex.map(lambda i: _idrac_try_fetch(cfg, items[i]), todo)):
            if isinstance(doc, dict) and doc:
                out[i] = doc
    return out


def _idrac_members(cfg, d, key):
    """取集合成员，兼容 iDRAC8 的三种形态。

    $expand 只展开一层，而 Volumes 在控制器里可能以三种样子出现：
      ① 数组（Drives 就是这种，成员字段已展开）
      ② 已展开的集合对象（有 Members 键）—— expand 命中时就是它
      ③ 纯集合引用（只有 @odata.id）—— 得再发一次请求取
    不区分就会出现「卷 3 个、名字全是 ?」：三个控制器各算了一个引用。
    """
    v = d.get(key) if isinstance(d, dict) else None
    if isinstance(v, list):
        return [x for x in v if isinstance(x, dict)]
    if isinstance(v, dict):
        if "Members" in v:                      # ② 已展开的集合对象
            return [x for x in (v.get("Members") or []) if isinstance(x, dict)]
        if len(v) <= 2 and v.get("@odata.id"):  # ③ 纯引用
            path = str(v["@odata.id"]).replace("/redfish/v1", "", 1)
            sub, err = _idrac_request(cfg, path, query="$expand=*($levels=1)")
            if err or not isinstance(sub, dict):
                return []
            return _idrac_members(cfg, sub, "Members") or _idrac_items(sub, "Members")
        return [v]
    return []


def _idrac_slot(raw):
    """"iDRAC.Embedded.1#DIMMSLOTA1" → "A1"；取不到就原样回。"""
    s = str(raw or "")
    if "#" in s:
        s = s.split("#", 1)[1]
    m = re.search(r"DIMM\s*SLOT\s*([A-Z]\d+)", s, re.I)
    if m:
        return m.group(1).upper()
    m = re.search(r"([A-Z]\d+)$", s)
    return m.group(1) if m else s


def _idrac_dimm_sort(x):
    m = re.match(r"([A-Z])(\d+)", x.get("slot") or "")
    return (m.group(1), int(m.group(2))) if m else ("Z", 99)


def _idrac_bay(raw):
    """"Disk.Bay.7:Enclosure.Internal.0-1:..." → 7（槽位号，前端按它排序）。"""
    m = re.search(r"Disk\.Bay\.(\d+)", str(raw or ""))
    return int(m.group(1)) if m else (str(raw or "")[-18:] or "?")


_SERIAL_JUNK_RE = re.compile(r"[^0-9A-Z]")


def _serial_norm(s):
    """序列号归一：去空格 / 连字符 / 大小写差异。

    iDRAC 的 SerialNumber 与 smartctl 的 Serial Number 绝大多数一致，但有的盘
    带尾随空格、有的带连字符（SAS 的 "Z1Z0ABCD" vs "Z1Z0-ABCD"），直接字符串相等
    会漏配，所以两边都过一遍这个函数。"""
    return _SERIAL_JUNK_RE.sub("", str(s or "").upper())


def idrac_slot_map():
    """iDRAC 物理盘 → {归一序列号: 槽位号}。

    用来把 /dev/sdX 映射到机箱的实际槽位：Linux 侧拿不到机箱槽位（HBA 直通时背板
    通常不暴露 SES enclosure），iDRAC 侧又不知道设备名，只有序列号两边都有且唯一。
    iDRAC 未配置 / 还没预热完成 / 盘不在阵列卡下时返回空 dict，前端就不显示槽位。"""
    with _IDRAC_LOCK:
        slow = dict(_IDRAC_CACHE.get("slow") or {})
    out = {}
    for d in (slow.get("disks") or []):
        sn = _serial_norm(d.get("serial"))
        bay = d.get("bay")
        if sn and isinstance(bay, int):
            out.setdefault(sn, bay)
    return out


def _idrac_temp_zh(raw):
    """iDRAC 的英文测点名翻成面板用语：Inlet Temp → 进风口。"""
    s = _idrac_name(raw)
    low = s.lower()
    if "inlet" in low:
        return "进风口"
    if "exhaust" in low:
        return "排风口"
    m = re.match(r"(CPU\s*\d+)\s*Temp", s, re.I)
    if m:
        return m.group(1).upper().replace(" ", "")
    return s


def apply_idrac_slots(disks, slots):
    """给 disks_detail 的每块盘补 slot（机箱实际槽位）；对不上的写 None。

    None 而不是省略键：前端靠 d.slot == null 判断「这块盘没有槽位信息」，
    iDRAC 中途被关掉时也要能把上一轮的值清掉，不能留着旧槽位骗人。"""
    for d in (disks or []):
        d["slot"] = (slots or {}).get(_serial_norm(d.get("serial")))
    return disks


# 正文里抠设备名用（relabel_disk_devs 的 sub）；别覆盖上面 /api/smart 的白名单校验 _DEV_NAME_RE
_DEV_NAME_IN_TEXT_RE = re.compile(r"(?<!（)\b(?:sd[a-z]+\d*|nvme\d+n\d+|hd[a-z]+)\b")


def disk_slot_of(dev="", serial=""):
    """设备名 / 序列号 → 机箱槽位号（int）；取不到返回 None。

    只读 iDRAC 缓存，不发请求。槽位 0 是合法值，调用方一律用 is None 判断。"""
    try:
        slots = idrac_slot_map()
    except Exception:
        return None
    if not slots:
        return None
    for sn in (serial, (_DISK_HEALTH_MEM.get(dev) or {}).get("serial")):
        if sn:
            bay = slots.get(_serial_norm(sn))
            if isinstance(bay, int):
                return bay
    return None


def disk_label(dev, serial=""):
    """文本场景（巡检流水 / 通知）的硬盘名：优先机箱槽位，并保留设备名。

    巡检流水是纯文本、没有副标题可以补设备名，所以两者都写进去：
    「插槽 6（sdk）」，既能在机架上找到位置，也能回系统里核对。"""
    dev = str(dev or "?").strip() or "?"
    bay = disk_slot_of(dev, serial)
    return dev if bay is None else "插槽 %d（%s）" % (bay, dev)


def dev_slot_map(db=None):
    """{设备名: 槽位号}，用于把历史流水里已经写死的 sdk 补成槽位号。"""
    try:
        slots = idrac_slot_map()
    except Exception:
        return {}
    if not slots:
        return {}
    recs = {}
    try:
        if db is not None:
            recs = db.disk_health_read() or {}
    except Exception:
        recs = {}
    out = {}
    for src in (recs, _DISK_HEALTH_MEM):
        for dev, r in (src or {}).items():
            if dev in out or not dev:
                continue
            bay = slots.get(_serial_norm((r or {}).get("serial")))
            if isinstance(bay, int):
                out[dev] = bay
    return out


def relabel_disk_devs(text, mapping=None):
    """把文本里的 sdX / nvme0n1 换成「插槽 6（sdk）」。

    标注后的形式固定是「插槽 6（sdk）」，设备名紧跟全角括号，所以用后行断言
    跳过已标注的，重复调用不会套娃。取不到槽位的盘原样保留——宁可显示 sdk，
    也不能猜一个位置。"""
    text = str(text or "")
    if not text or not mapping:
        return text
    return _DEV_NAME_IN_TEXT_RE.sub(
        lambda m: ("插槽 %d（%s）" % (mapping[m.group(0)], m.group(0)))
        if m.group(0) in mapping else m.group(0),
        text)


def idrac_collect(cfg, force=False):
    """「快组」概览（3 个请求）：机型 / 整机健康 / 风扇 / 温度 / 功耗。60 秒缓存。"""
    now = time.time()
    with _IDRAC_LOCK:
        c = _IDRAC_CACHE.get("fast")
        if not force and c and now - c.get("ts", 0) < IDRAC_TTL:
            return dict(c, cached=True)
    out = {"ok": False, "host": cfg.get("host") or "", "ts": now}

    sysd, err = _idrac_request(cfg, "/Systems/System.Embedded.1")
    if err:
        out["error"] = err
        with _IDRAC_LOCK:
            _IDRAC_CACHE["fast"] = dict(out, ts=now)
        return out
    st = sysd.get("Status") or {}
    # 只留界面和告警真用得上的：机型 / 服务标签 / BIOS / 整机健康 / 电源状态 /
    # CPU 与内存的汇总 health。
    # 曾经解析过的 mem_gib / cpu（颗数）/ cpu_model / hostname / health_rollup 全部删掉：
    # 本机 /proc/meminfo、lscpu、/proc/cpuinfo 更准更全，而 hostname 更是个坑 ——
    # Redfish 的 HostName 是上一个装过的系统注册进去的（这台至今停在 DESKTOP-NTRSKPB，
    # 实际主机名是 R730XD），fnOS 不跑 OpenManage 就永不同步，显示出来纯属误导。
    out.update({
        "model": str(sysd.get("Model") or ""),
        "service_tag": str(sysd.get("SKU") or ""),
        "bios": str(sysd.get("BiosVersion") or ""),
        "health": str(st.get("Health") or ""),
        "power_state": str(sysd.get("PowerState") or ""),
        "cpu_health": str(((sysd.get("ProcessorSummary") or {}).get("Status") or {}).get("Health") or ""),
        "mem_health": str(((sysd.get("MemorySummary") or {}).get("Status") or {}).get("Health") or ""),
    })

    th, err_th = _idrac_request(cfg, "/Chassis/System.Embedded.1/Thermal")
    fans, temps = [], []
    if not err_th:
        for f in _idrac_items(th, "Fans"):
            rpm = _nz(f.get("Reading"))
            if rpm is None:
                continue
            fs = f.get("Status") or {}
            fans.append({"name": _idrac_name(f.get("Name") or f.get("FanName")),
                         "rpm": int(rpm),
                         "health": str(fs.get("Health") or ""),
                         "state": str(fs.get("State") or ""),
                         "min": _nz(f.get("LowerThresholdCritical"))})
        fans.sort(key=lambda x: _idrac_fan_sort(x["name"]))
        for t in _idrac_items(th, "Temperatures"):
            cel = _nz(t.get("ReadingCelsius"))
            if cel is None:
                continue
            ts_ = t.get("Status") or {}
            temps.append({"name": _idrac_temp_zh(t.get("Name")),
                          "c": int(cel),
                          "health": str(ts_.get("Health") or ""),
                          "warn": _nz(t.get("UpperThresholdNonCritical")),
                          "crit": _nz(t.get("UpperThresholdCritical"))})
        # 进风口在前：它是机箱散热的第一手指标
        temps.sort(key=lambda x: (0 if x["name"] == "进风口" else
                                  1 if x["name"] == "排风口" else 2, x["name"]))
    out["fans"] = fans
    out["temps"] = temps
    if fans:
        rpms = [f["rpm"] for f in fans]
        out["fan_summary"] = {"count": len(rpms), "min": min(rpms), "max": max(rpms),
                              "avg": int(sum(rpms) / len(rpms)),
                              "bad": sum(1 for f in fans
                                         if f["health"] and f["health"].upper() != "OK")}
    if err_th:
        out["thermal_error"] = err_th

    pw, err_pw = _idrac_request(cfg, "/Chassis/System.Embedded.1/Power")
    if not err_pw:
        pcs = _idrac_items(pw, "PowerControl")
        pc = pcs[0] if pcs else {}
        out["power_watts"] = _nz(pc.get("PowerConsumedWatts"))
        out["power_capacity_watts"] = _nz(pc.get("PowerCapacityWatts"))
        pm = pc.get("PowerMetrics") or {}
        out["power_min"] = _nz(pm.get("MinConsumedWatts"))
        out["power_max"] = _nz(pm.get("MaxConsumedWatts"))
        out["power_avg"] = _nz(pm.get("AverageConsumedWatts"))
        psu = []
        for p in _idrac_items(pw, "PowerSupplies"):
            ps = p.get("Status") or {}
            psu.append({"name": str(p.get("Name") or p.get("MemberId") or "?"),
                        "health": str(ps.get("Health") or ""),
                        "state": str(ps.get("State") or ""),
                        "watts": _nz(p.get("LastPowerOutputWatts")),
                        "volts": _nz(p.get("LineInputVoltage")),
                        "model": str(p.get("Model") or ""),
                        "firmware": str(p.get("FirmwareVersion") or "")})
        out["psu"] = psu

    out["ok"] = True
    with _IDRAC_LOCK:
        _IDRAC_CACHE["fast"] = dict(out, ts=now)
    return out


def _slow_single_flight(fn):
    """同一时刻只允许一轮明细在跑。

    iDRAC8 不吃并发：实测 8 个同时进行的请求就开始回连接超时，连快组（风扇、功耗）
    也一起断更，像整机掉线。常驻轮询线程、页面触发的兜底补读、"测试连接"三条路
    都可能同时想刷明细，所以在这里串起来——撞上了就回缓存，不叠加请求。
    force=True（用户点「测试连接」）时最多等 4 分钟，等不到才回忙。
    """
    running = threading.Lock()

    @functools.wraps(fn)
    def wrap(*a, **kw):
        force = kw.get("force")
        if force is None and len(a) > 1:
            force = a[1]
        got = running.acquire(timeout=240 if force else 0)
        if not got:
            with _IDRAC_LOCK:
                c = _IDRAC_CACHE.get("slow")
            if c:
                return dict(c, busy=True)
            return {"ok": False, "ts": time.time(), "busy": True,
                    "error": "上一轮明细还在读取（iDRAC8 单个请求约 5 秒，一轮 40~60 秒），稍后自动刷新"}
        try:
            return fn(*a, **kw)
        finally:
            running.release()
    return wrap


@_slow_single_flight
def idrac_collect_slow(cfg, force=False, data_dir=None):
    """「固定信息」台账：CPU / 内存条 / 阵列卡 / 物理盘 / 卷 / 固件。

    **只读一次。** 这些信息装机时就定死了（换盘、加内存、换阵列卡才会变），
    但 iDRAC8 读一轮要 1.5~3 分钟、三十来个请求。所以：第一次连接读一轮存进
    idrac-static.json，之后每次启动只从文件灌回内存，想更新就在设置里点
    「刷新固定信息」。

    代价说清楚：盘和卷的健康状态也在这份数据里，所以它不会自动刷新。盘故障改由
    SEL（60 秒一刷）与本机 SMART 巡检（6 小时）两条线盯，而且那两条更细
    （重映射扇区 / 待处理扇区比 iDRAC 的 OK / 非 OK 早得多）。
    """
    now = time.time()
    with _IDRAC_LOCK:
        c = _IDRAC_CACHE.get("slow")
    # 内存里有且是同一台机器才算数：改过地址（换机器）必须重读，不能拿旧槽位充数
    if (not force and c and c.get("ok") and c.get("disks")
            and str(c.get("host") or "") == str(cfg.get("host") or "")):
        return dict(c, cached=True)
    # 内存里没有 → 从磁盘台账灌回来（零请求），这就是「之后只显示不更新」
    if not force and data_dir and idrac_static_ensure_loaded(data_dir, cfg):
        with _IDRAC_LOCK:
            c = dict(_IDRAC_CACHE.get("slow") or {})
        return dict(c, cached=True)
    out = {"ok": False, "ts": now, "host": str(cfg.get("host") or "")}
    exp = "$expand=*($levels=1)"
    got = 0

    # ---- iDRAC 自身：固件版本 / 时间（时间戳要按它的 offset 换算，见 idrac_ts） ----
    mg, err = _idrac_request(cfg, "/Managers/iDRAC.Embedded.1")
    if not err:
        got += 1
        out["idrac_fw"] = str(mg.get("FirmwareVersion") or "")
        out["idrac_model"] = str(mg.get("Model") or "")
        out["idrac_time"] = str(mg.get("DateTime") or "")
        out["idrac_offset"] = str(mg.get("DateTimeLocalOffset") or "")
        out["idrac_health"] = str((mg.get("Status") or {}).get("Health") or "")

    # ---- CPU ----
    d, err = _idrac_request(cfg, "/Systems/System.Embedded.1/Processors", query=exp)
    cpus = []
    if not err:
        got += 1
        for m in _idrac_items(d, "Members"):
            m = _idrac_try_fetch(cfg, m)
            cpus.append({"id": str(m.get("Id") or m.get("Socket") or "?"),
                         "model": str(m.get("Model") or ""),
                         "cores": _nz(m.get("TotalCores")),
                         "threads": _nz(m.get("TotalThreads")),
                         "mhz": _nz(m.get("MaxSpeedMHz")),
                         "health": str((m.get("Status") or {}).get("Health") or "")})
    out["cpus"] = cpus

    # ---- 内存条 ----
    d, err = _idrac_request(cfg, "/Systems/System.Embedded.1/Memory", query=exp)
    dimms = []
    if not err:
        got += 1
        for m in _idrac_items(d, "Members"):
            m = _idrac_try_fetch(cfg, m)
            cap = _nz(m.get("CapacityMiB"))
            if not cap:
                continue
            dimms.append({"slot": _idrac_slot(m.get("Id")),
                          "mb": int(cap),
                          "type": str(m.get("MemoryDeviceType") or ""),
                          "mhz": _nz(m.get("OperatingSpeedMhz")),
                          "vendor": str(m.get("Manufacturer") or ""),
                          "part": str(m.get("PartNumber") or ""),
                          "health": str((m.get("Status") or {}).get("Health") or "")})
    dimms.sort(key=_idrac_dimm_sort)
    out["dimms"] = dimms
    if dimms:
        out["dimm_count"] = len(dimms)
        out["dimm_gib"] = round(sum(x["mb"] for x in dimms) / 1024.0, 1)
        out["dimm_bad"] = sum(1 for x in dimms if x["health"] and x["health"].upper() != "OK")

    # ---- 阵列卡 / 物理盘 / 卷 ----
    d, err = _idrac_request(cfg, "/Systems/System.Embedded.1/Storage", query=exp)
    ctrls, disks, vols = [], [], []
    if not err:
        got += 1
        for m in _idrac_items(d, "Members"):
            m = _idrac_try_fetch(cfg, m)
            scs = _idrac_items(m, "StorageControllers")
            sc = scs[0] if scs else {}
            cid = str(m.get("Id") or "")
            drives = _idrac_members(cfg, m, "Drives")
            vols_raw = _idrac_members(cfg, m, "Volumes")
            ctrls.append({"id": cid,
                          "model": str(sc.get("Model") or m.get("Name") or ""),
                          "firmware": str(sc.get("FirmwareVersion") or ""),
                          "health": str((m.get("Status") or {}).get("Health") or ""),
                          "drives": len(drives)})
            # 14 块盘 / 14 个卷都只有引用，并发补全（串行要 70~170 秒）
            drives = _idrac_parallel(cfg, drives)
            # HBA 直通（非 RAID）时 iDRAC 会把每块物理盘额外伪装成一个「卷」，
            # id 与物理盘完全相同（Physical Disk 0:1:N、raid 字段为空），
            # 前端 filter(raid && raid !== 'NONE') 本来就会把它们丢掉。
            # 真 RAID 卷的 id 含 Disk.Virtual —— 只给这种逐条取详情，
            # 你这台没做阵列的机器能省 14 个请求（约 70 秒）。
            vols_raw = [v for v in vols_raw
                        if "Disk.Virtual" in str(v.get("@odata.id") or "")
                        or "Disk.Bay" not in str(v.get("@odata.id") or "")]
            vols_raw = _idrac_parallel(cfg, vols_raw)
            for dv in drives:
                cap = _nz(dv.get("CapacityBytes"))
                stt = dv.get("Status") or {}
                oem = (dv.get("Oem") or {}).get("Dell") or {}
                disks.append({
                    "bay": _idrac_bay(dv.get("Id")),
                    "model": str(dv.get("Model") or ""),
                    "serial": str(dv.get("SerialNumber") or ""),
                    "cap_gb": int(round(cap / 1e9)) if cap else None,
                    "media": str(dv.get("MediaType") or ""),
                    "protocol": str(dv.get("Protocol") or ""),
                    "rpm": _nz(dv.get("RotationSpeedRPM")),
                    "firmware": str(dv.get("Revision") or ""),
                    "link_gbs": _nz(dv.get("NegotiatedSpeedGbs")),
                    "health": str(stt.get("Health") or ""),
                    "state": str(stt.get("State") or ""),
                    "fail_pred": bool(dv.get("FailurePredicted")),
                    "life": _nz(dv.get("PredictedMediaLifeLeftPercent")),
                    "hotspare": str(dv.get("HotspareType") or ""),
                    "encrypted": str(dv.get("EncryptionStatus") or ""),
                    "ctrl": cid,
                })
            for vv in vols_raw:
                vcap = _nz(vv.get("CapacityBytes"))
                vs = vv.get("Status") or {}
                vols.append({"name": str(vv.get("Name") or vv.get("Id") or "?"),
                             "raid": str(vv.get("RAIDType") or ""),
                             "cap_gb": int(round(vcap / 1e9)) if vcap else None,
                             "health": str(vs.get("Health") or ""),
                             "state": str(vs.get("State") or ""),
                             "bay": _idrac_bay(vv.get("Id"))})
    disks.sort(key=lambda x: x["bay"] if isinstance(x["bay"], int) else 999)
    vols.sort(key=lambda x: x["bay"] if isinstance(x["bay"], int) else 999)
    out["controllers"] = ctrls
    out["disks"] = disks
    out["volumes"] = vols
    if disks:
        out["disk_total"] = len(disks)
        out["disk_bad"] = sum(1 for x in disks
                              if x["fail_pred"] or (x["health"] and x["health"].upper() != "OK"))
    if vols:
        out["vol_bad"] = sum(1 for x in vols if x["health"] and x["health"].upper() != "OK")

    out["ok"] = got > 0
    out["partial"] = not disks        # 一块盘都没拿到 → 不算读成功，不落盘、下次重试
    out["static_ts"] = now
    out["from_disk"] = False
    if not out["ok"]:
        out["error"] = err or "iDRAC 明细读取失败"
    # 读失败 / 读残时不许覆盖上一份好台账：内存里的、磁盘上的都留着，
    # 界面继续显示上一次读到的固定信息（手动刷新失败也不该把表清空）。
    if not out["ok"] or not disks:
        with _IDRAC_LOCK:
            prev = _IDRAC_CACHE.get("slow") or {}
        if not (prev.get("ok") and prev.get("disks")):
            prev = idrac_static_read(data_dir, cfg) or {}
        if prev.get("ok") and prev.get("disks"):
            with _IDRAC_LOCK:
                _IDRAC_CACHE["slow"] = dict(prev, ts=prev.get("static_ts") or now,
                                            from_disk=True)
            return dict(prev, cached=True,
                        refresh_error=out.get("error") or "本轮读取不完整，沿用上一份台账")
    with _IDRAC_LOCK:
        _IDRAC_CACHE["slow"] = dict(out, ts=now)
    if out["ok"] and disks:
        idrac_static_write(data_dir, cfg, out)
    return out


# 固定信息「首次读取」的在飞标记：0 表示没有正在跑的一轮
_SLOW_LOCK = threading.Lock()
_SLOW_INFLIGHT = [0.0]


def idrac_ensure_slow_async(data_dir):
    """台账还没有时踢一轮首次读取；已经有台账就什么都不做（零请求）。

    固定信息只读一次，所以这条兜底只在两种情况下起作用：刚配好 iDRAC 还没读过、
    或者上一轮读残了（一块盘都没拿到，没敢落盘）。为什么要兜：那条常驻线程一旦
    没起来（打包漏带、异常退出），槽位就永远是空的，而界面上跟「iDRAC 没配」
    长得一模一样，排查很费劲。返回是否真的踢了新的一轮。
    """
    cfg = idrac_load(data_dir)
    if not (cfg.get("enabled") and cfg.get("host")):
        return False
    # 有磁盘台账就直接灌进来，不发请求
    if idrac_static_ensure_loaded(data_dir, cfg):
        return False
    now = time.time()
    # 常驻线程活着就交给它：两边同时抓会把 iDRAC8 打爆（实测并发 8 个请求就
    # 开始连接超时，风扇/功耗也跟着断更）。这条兜底只在「线程没了」时才顶上。
    if any(t.name == "fnm-idrac-slow" and t.is_alive() for t in threading.enumerate()):
        return False
    with _SLOW_LOCK:
        # 一轮最长也就 2~3 分钟，超过 5 分钟说明上一轮已经卡死，允许再踢
        if _SLOW_INFLIGHT[0] and now - _SLOW_INFLIGHT[0] < 300:
            return False
        _SLOW_INFLIGHT[0] = now

    def _work():
        try:
            if (cfg.get("enabled") and cfg.get("host")
                    and cfg.get("user") and cfg.get("password")):
                idrac_collect_slow(cfg, data_dir=data_dir)
        except Exception as e:
            print("[fnmonitor] iDRAC 固定信息后台读取异常：%s" % str(e)[:120])
        finally:
            with _SLOW_LOCK:
                _SLOW_INFLIGHT[0] = 0.0

    try:
        threading.Thread(target=_work, daemon=True, name="fnm-idrac-slow-once").start()
    except Exception as e:
        print("[fnmonitor] iDRAC 固定信息补读线程启动失败：%s" % str(e)[:120])
        with _SLOW_LOCK:
            _SLOW_INFLIGHT[0] = 0.0
        return False
    return True


def idrac_refresh_static_async(data_dir):
    """手动「刷新固定信息」：后台重读一轮，立刻返回。

    一轮 1.5~3 分钟，同步等必然超时，所以起线程；前端轮询 /api/idrac 看
    static_ts 变了就知道读完了。撞上已经在跑的（常驻线程首读 / 上一次手动刷新）
    直接返回 busy，绝不叠请求——iDRAC8 并发一叠就连接超时。
    """
    cfg = idrac_load(data_dir)
    if not (cfg.get("enabled") and cfg.get("host")):
        return {"ok": False, "error": "iDRAC 未启用或未填地址"}
    if not (cfg.get("user") and cfg.get("password")):
        return {"ok": False, "error": "iDRAC 用户名或密码未填"}
    # 只看「真正在跑」的标记，不看线程存活——fnm-idrac-slow 是常驻线程，
    # 它平时只是睡着，按线程名判会永远回 busy，按钮就点不动了。
    with _SLOW_LOCK:
        if _SLOW_INFLIGHT[0] and time.time() - _SLOW_INFLIGHT[0] < 300:
            return {"ok": True, "started": False, "busy": True}
        _SLOW_INFLIGHT[0] = time.time()

    def _work():
        try:
            idrac_collect_slow(cfg, force=True, data_dir=data_dir)
        except Exception as e:
            print("[fnmonitor] iDRAC 固定信息刷新异常：%s" % str(e)[:120])
        finally:
            with _SLOW_LOCK:
                _SLOW_INFLIGHT[0] = 0.0

    try:
        threading.Thread(target=_work, daemon=True, name="fnm-idrac-static-refresh").start()
    except Exception as e:
        with _SLOW_LOCK:
            _SLOW_INFLIGHT[0] = 0.0
        return {"ok": False, "error": "刷新线程启动失败：%s" % str(e)[:80]}
    return {"ok": True, "started": True}


def idrac_diag():
    """/api/idrac 的排障块：缓存几秒前刷的、有没有慢组、线程在不在。

    「槽位是空的」这类问题光看返回的空数组分不清是没配置、没跑起来还是没对上，
    所以把年龄和线程名一起给出来。"""
    now = time.time()
    with _IDRAC_LOCK:
        fast = dict(_IDRAC_CACHE.get("fast") or {})
        slow = dict(_IDRAC_CACHE.get("slow") or {})
        sel = dict(_IDRAC_CACHE.get("sel") or {})
    names = sorted(t.name for t in threading.enumerate() if "idrac" in t.name)
    return {
        "fast_age": int(now - fast["ts"]) if fast.get("ts") else None,
        "fast_ok": bool(fast.get("ok")),
        "slow_age": int(now - slow["ts"]) if slow.get("ts") else None,
        "slow_ok": bool(slow.get("ok")) if slow else None,
        "slow_partial": bool(slow.get("partial")) if slow else None,
        "slow_disks": len(slow.get("disks") or []),
        "slow_dimms": len(slow.get("dimms") or []),
        "slow_volumes": len(slow.get("volumes") or []),
        "sel_age": int(now - sel["ts"]) if sel.get("ts") else None,
        "slow_inflight": bool(_SLOW_INFLIGHT[0]),
        "threads": names,
    }


def _sel_entry(m):
    code = m.get("EntryCode")
    if isinstance(code, list):
        code = (code[0] or {}).get("Member") if code and isinstance(code[0], dict) else ""
    elif isinstance(code, dict):
        code = code.get("Member") or ""
    code = str(code or "")
    sev = str(m.get("Severity") or "")
    return {"id": str(m.get("Id") or m.get("RecordId") or ""),
            "created": str(m.get("Created") or ""),
            "severity": sev,
            "message": str(m.get("Message") or m.get("Description") or "").strip(),
            "code": code,
            "assert": code.lower() != "deassert",
            "sensor": str(m.get("SensorType") or ""),
            "msg_id": str(m.get("MessageId") or "")}


# SEL 里表示「已回到正常」的英文句式。iDRAC 固件换了文案可能变，所以集中放这里；
# 认不出的一律按「仍活跃」处理——宁可多报一次，也不能把真故障当成已恢复。
_SEL_RECOVER_RE = re.compile(
    r"is within range|has been restored|is closed|"
    r"has been (?:deasserted|cleared)|returned to normal|is no longer", re.I)

# 从消息里抽「被监控对象」。顺序敏感：先具体（带编号）后笼统。
# 注意 chassis 故意不区分「上电/下电」状态：盖子只有一个，关上了就是关上了，
# 否则「下电状态下被打开」这种历史记录永远配不上「上电状态下已关闭」而常年报警。
_SEL_OBJ_RULES = (
    (re.compile(r"\bFan\s+(\d+)\s+RPM", re.I), "fan:%s"),
    (re.compile(r"\bDrive\s+(\d+)", re.I), "drive:%s"),
    (re.compile(r"\bpower supply\s+(\d+)", re.I), "psu:%s"),
    (re.compile(r"\bCPU\s*(\d+)", re.I), "cpu:%s"),
    (re.compile(r"\bDIMM\s*_?([A-Z]?\d+)", re.I), "dimm:%s"),
    (re.compile(r"\b(?:Temperature|Temp)\b[^.\d]{0,20}?(\d+)\s*(?:Degrees|C\b)", re.I), "temp:%s"),
    (re.compile(r"\bchassis\b", re.I), "chassis"),
    (re.compile(r"\bpower supply\b", re.I), "psu"),
    (re.compile(r"\bfan\b", re.I), "fan"),
)


def _sel_object(message):
    """从 SEL 消息里抽出「这是哪一路传感器」的稳定标识，抽不出返回空串。"""
    msg = message or ""
    for rx, fmt in _SEL_OBJ_RULES:
        m = rx.search(msg)
        if not m:
            continue
        try:
            return fmt % m.group(1)
        except (IndexError, TypeError):
            return fmt
    return ""


def sel_pair_active(rows):
    """从 SEL 条目里挑出「确实还没恢复」的告警。

    SEL 是**事件流水**，不是状态表：一条 Critical 后面往往跟着同一条事件的
    Assert → Deassert，或者一句 "is within range" / "has been restored"。
    原来只看「这条是 Critical/Warning 且是 Assert」，于是三个月前的开盖、
    风扇低速会被永远当成活跃告警（实测 20 条里 10 条全是这种情况）。

    这里补上配对，两条规则并用：

      ① 同 MessageId 在「更新」的方向上出现过 Deassert → 已恢复；
      ② MessageId 对不上时（风扇几条告警编号各异，恢复记录又是另一个编号），
         按「同一监控对象 + 恢复措辞」配对。

    rows 必须按时间倒序（下标越小越新）。配不上的一律算活跃。
    """
    out = []
    for i, r in enumerate(rows):
        if not r.get("assert"):
            continue
        if str(r.get("severity") or "").lower() not in ("critical", "warning"):
            continue
        mid = r.get("msg_id") or ""
        obj = _sel_object(r.get("message") or "")
        recovered = False
        for newer in rows[:i]:
            n_msg = newer.get("message") or ""
            if mid and newer.get("msg_id") == mid and not newer.get("assert"):
                recovered = True
                break
            if obj and _sel_object(n_msg) == obj and _SEL_RECOVER_RE.search(n_msg):
                recovered = True
                break
        if not recovered:
            out.append(r)
    return out


def idrac_sel(cfg, limit=IDRAC_SEL_LIMIT, force=False):
    """最近的硬件日志（SEL）。iDRAC8 在 Logs/Sel，iDRAC9 在 LogServices/Sel。

    带 60 秒缓存：SEL 一次请求在 iDRAC8 上要 5 秒，巡检线程和页面刷新
    共用这一份，避免来回串行等待。
    """
    now = time.time()
    if not force and limit == IDRAC_SEL_LIMIT:
        with _IDRAC_LOCK:
            c = _IDRAC_CACHE.get("sel")
        if c and now - c.get("ts", 0) < IDRAC_TTL:
            return dict(c["v"], cached=True)
    last_err = ""
    empty_hit = None
    for path in IDRAC_SEL_PATHS:
        d, err = _idrac_request(cfg, path)
        if err:
            last_err = err
            continue
        members = d.get("Members") or []
        if not members:
            # 关键坑：iDRAC8 对 iDRAC9 的 LogServices/Sel/Entries 会回 200 + 空列表，
            # 一旦据此提前返回，26 条真实日志就全被吞掉了。这里记下来继续试下一个路径，
            # 全都为空才采用这个空结果。
            if empty_hit is None:
                empty_hit = (path, d)
            continue
        # 部分固件只回 @odata.id，得逐条取详情
        if members and not (members[0].get("Message") or members[0].get("Created")):
            detailed = []
            for m in members[:limit]:
                oid = str(m.get("@odata.id") or "")
                if not oid:
                    continue
                dd, e2 = _idrac_request(cfg, oid.replace("/redfish/v1", "", 1))
                if not e2 and dd:
                    detailed.append(dd)
            if detailed:
                members = detailed
        rows = [_sel_entry(m) for m in members]
        rows.sort(key=lambda x: (x["created"], x["id"]), reverse=True)
        rows = rows[:limit]
        # 不是「所有 assert 的告警」，而是「配对后仍没恢复的」——见 sel_pair_active
        active = sel_pair_active(rows)
        res = {"ok": True, "entries": rows, "active": active,
               "count": int(d.get("Members@odata.count") or len(members)),
               "path": path, "ts": time.time()}
        if limit == IDRAC_SEL_LIMIT:
            with _IDRAC_LOCK:
                _IDRAC_CACHE["sel"] = {"v": res, "ts": res["ts"]}
        return res
    if empty_hit:
        res = {"ok": True, "entries": [], "active": [], "count": 0,
               "path": empty_hit[0], "ts": time.time()}
        if limit == IDRAC_SEL_LIMIT:
            with _IDRAC_LOCK:
                _IDRAC_CACHE["sel"] = {"v": res, "ts": res["ts"]}
        return res
    return {"ok": False, "entries": [], "active": [], "count": 0, "error": last_err}


def idrac_problems(fast, slow):
    """把 iDRAC 状态里「不健康」的项压成统一列表。

    只收硬故障语义：盘的故障预测 / 非 OK、卷或控制器降级、PSU 掉一个、
    风扇或 CPU / 内存条非 OK。温度和功耗不在这里判——温度交给面板阈值，
    功耗只是读数。指纹（kind + 标识）稳定，供通知状态机做增量对比。
    """
    out = []

    def add(kind, key, text, sev="crit"):
        out.append({"kind": kind, "key": key, "text": text, "severity": sev})

    for d in (slow or {}).get("disks") or []:
        h = str(d.get("health") or "").upper()
        if d.get("fail_pred"):
            add("disk", "bay:%s" % d.get("bay"),
                "槽位 %s 的 %s 被阵列卡判定为即将故障" % (d.get("bay"), d.get("model") or "硬盘"))
        elif h and h != "OK":
            add("disk", "bay:%s" % d.get("bay"),
                "槽位 %s 的 %s 状态 %s" % (d.get("bay"), d.get("model") or "硬盘", h))
        life = d.get("life")
        if life is not None and life <= 10:
            add("disk", "life:%s" % d.get("bay"),
                "槽位 %s 的 %s 剩余寿命仅 %s%%" % (d.get("bay"), d.get("model") or "SSD", life), "warn")
    for v in (slow or {}).get("volumes") or []:
        h = str(v.get("health") or "").upper()
        if h and h != "OK":
            add("volume", "vol:%s" % v.get("name"),
                "虚拟盘 %s（RAID %s）状态 %s" % (v.get("name"), v.get("raid") or "?", h))
    for c in (slow or {}).get("controllers") or []:
        h = str(c.get("health") or "").upper()
        if h and h != "OK":
            add("controller", "ctrl:%s" % c.get("id"),
                "阵列卡 %s 状态 %s" % (c.get("model") or c.get("id"), h))
    for p in (fast or {}).get("psu") or []:
        h = str(p.get("health") or "").upper()
        if h and h != "OK":
            add("psu", "psu:%s" % p.get("name"),
                "电源 %s 状态 %s" % (p.get("name"), h))
    for f in (fast or {}).get("fans") or []:
        h = str(f.get("health") or "").upper()
        if h and h != "OK":
            add("fan", "fan:%s" % f.get("name"),
                "风扇 %s 状态 %s（%s RPM）" % (f.get("name"), h, f.get("rpm")))
    for c in (slow or {}).get("cpus") or []:
        h = str(c.get("health") or "").upper()
        if h and h != "OK":
            add("cpu", "cpu:%s" % c.get("id"), "处理器 %s 状态 %s" % (c.get("id"), h))
    for m in (slow or {}).get("dimms") or []:
        h = str(m.get("health") or "").upper()
        if h and h != "OK":
            add("dimm", "dimm:%s" % m.get("slot"),
                "内存槽 %s（%s）状态 %s" % (m.get("slot"), m.get("vendor") or "内存", h))
    return out


def idrac_snapshot(cfg, fast_only=False, data_dir=None):
    """给巡检用的快照：整机健康 + 硬件异常 + 硬件日志活跃告警。异常不外抛。

    只读缓存 + 固定信息台账，不在这里发请求——巡检线程不能被
    iDRAC8 每个请求 5 秒的延迟拖住。缓存还没热起来时宁可不判。
    """
    try:
        ov = idrac_collect(cfg)
        if not ov.get("ok"):
            return {"ok": False, "error": ov.get("error") or "iDRAC 读取失败",
                    "warm": bool(_IDRAC_CACHE.get("fast"))}
        slow = {} if fast_only else idrac_collect_slow(cfg, data_dir=data_dir)
        sel = idrac_sel(cfg)
        return {"ok": True, "health": ov.get("health") or "",
                "fan_bad": (ov.get("fan_summary") or {}).get("bad") or 0,
                "fan_min": (ov.get("fan_summary") or {}).get("min"),
                "power_watts": ov.get("power_watts"),
                "problems": idrac_problems(ov, slow),
                "active": sel.get("active") or [],
                "sel_count": sel.get("count") or 0,
                "sel_error": sel.get("error") or ""}
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}


class IdracPoller(threading.Thread):
    """后台刷新 iDRAC「快组」缓存（机型 / 健康 / 风扇 / 温度 / 功耗 / SEL）。

    iDRAC8 的 Redfish 每个请求要 4.5~6 秒，放进采集主线程会让整个面板卡住，
    所以单开一条线程刷缓存，主采集线程和页面都只读缓存（内存操作，零延迟）。

    慢组（CPU / 内存 / 阵列卡 / 物理盘 / 卷）**不在这条线程里**：14 块盘的明细
    只能一个个取，一轮 1.5~3 分钟，同线程会把风扇/功耗的刷新整轮堵死。见
    IdracSlowPoller。
    """

    def __init__(self, data_dir):
        super().__init__(daemon=True, name="fnm-idrac")
        self.data_dir = data_dir
        self._stop = threading.Event()
        self.last_run = 0.0
        self.last_err = ""

    def stop(self):
        self._stop.set()

    def _tick(self):
        cfg = idrac_load(self.data_dir)
        if not (cfg.get("enabled") and cfg.get("host") and cfg.get("user")
                and cfg.get("password")):
            _IDRAC_WAKE.clear()      # 不清会把 wait 变成忙循环
            return False
        _IDRAC_WAKE.clear()
        try:
            fast = idrac_collect(cfg)
            if fast.get("ok"):
                idrac_sel(cfg)              # 60 秒 TTL
                self.last_err = ""
            else:
                self.last_err = fast.get("error") or ""
                print("[fnmonitor] iDRAC 读取失败：%s" % self.last_err)
        except Exception as e:
            self.last_err = str(e)[:120]
            print("[fnmonitor] iDRAC 采集异常：%s" % self.last_err)
        self.last_run = time.time()
        return True

    def run(self):
        # 启动后先让采集线程跑一轮，避免和开机时的磁盘巡检抢 IO
        self._stop.wait(5)
        while not self._stop.is_set():
            active = False
            try:
                active = self._tick()
            except Exception:
                pass
            # 没配置 30 秒重看一次（用户可能刚填完），配置了每 20 秒醒一次
            # （真正发不发请求由 TTL 决定）；保存配置会直接 set 立刻唤醒
            _IDRAC_WAKE.wait(20 if active else 30)
            _IDRAC_WAKE.clear()


class IdracSlowPoller(threading.Thread):
    """固定信息台账的「首次读取」线程。

    固定信息（CPU / 内存条 / 阵列卡 / 物理盘槽位 / 卷 / 固件）只读一次，之后由
    用户点「刷新固定信息」手动更新，所以这条线程平时什么都不做：启动时看一眼
    有没有台账，没有才去读一轮（1.5~3 分钟），读完就长睡。它留在进程里主要是
    为了两件事——换机器（地址变了）能自动重读，读残了能自动重试。
    """

    # 台账就绪后睡多久再看一眼（只看文件在不在，不发请求）
    IDLE_SECONDS = 3600.0
    # 读失败 / 读残时多久重试
    RETRY_SECONDS = 120.0

    def __init__(self, data_dir):
        super().__init__(daemon=True, name="fnm-idrac-slow")
        self.data_dir = data_dir
        self._stop = threading.Event()
        self.last_run = 0.0

    def stop(self):
        self._stop.set()

    def _tick(self):
        """返回台账是否已就绪（True = 有数据，可以长睡）。"""
        cfg = idrac_load(self.data_dir)
        if not (cfg.get("enabled") and cfg.get("host") and cfg.get("user")
                and cfg.get("password")):
            return False
        # 已有台账（磁盘的或内存的）→ 什么都不读
        if idrac_static_ensure_loaded(self.data_dir, cfg):
            return True
        # 打上「在跑」标记：这一轮可能两分多钟，期间用户点「刷新固定信息」
        # 必须回 busy，不能叠第二个请求上去（iDRAC8 一叠就连接超时）
        with _SLOW_LOCK:
            _SLOW_INFLIGHT[0] = time.time()
        try:
            slow = idrac_collect_slow(cfg, data_dir=self.data_dir)
            self.last_run = time.time()
            return bool(slow.get("ok") and slow.get("disks"))
        except Exception as e:
            print("[fnmonitor] iDRAC 固定信息采集异常：%s" % str(e)[:120])
            return False
        finally:
            with _SLOW_LOCK:
                _SLOW_INFLIGHT[0] = 0.0

    def run(self):
        self._stop.wait(10)          # 排在快组后面一点，别和它的首个请求撞在一起
        while not self._stop.is_set():
            ready = False
            try:
                ready = self._tick()
            except Exception:
                pass
            _IDRAC_SLOW_WAKE.wait(self.IDLE_SECONDS if ready else self.RETRY_SECONDS)
            _IDRAC_SLOW_WAKE.clear()


def read_net_dev():
    """读取 /proc/net/dev，返回接口累计字节。"""
    out = {}
    for line in read_text("/proc/net/dev").splitlines():
        if ":" not in line:
            continue
        iface, _, rest = line.partition(":")
        iface = iface.strip()
        fields = rest.split()
        if len(fields) < 16:
            continue
        try:
            out[iface] = {
                "rx_bytes": int(fields[0]),
                "rx_packets": int(fields[1]),
                "rx_errs": int(fields[2]),
                "rx_drop": int(fields[3]),
                "tx_bytes": int(fields[8]),
                "tx_packets": int(fields[9]),
                "tx_errs": int(fields[10]),
                "tx_drop": int(fields[11]),
            }
        except Exception:
            pass
    return out


# ---------------------------------------------------------------------------
# Conntrack 旁路采集：从 /proc/net/nf_conntrack 汇总「同网段」流量字节
# ---------------------------------------------------------------------------
# 用途：Issue #41——/proc/net/dev 是网卡粒度，物理主网卡上内网互访（NAS ↔ 路由器 /
# 笔记本 / Jellyfin 客户端）与外网流量混在一起无法区分。当用户开启「排除内网流量」开关
# 时，我们用 conntrack 每条连接的 [orig] 方向字节计数，把「本机↔同网段对端」的累计字节
# 求差，再从总流量里扣掉。
#
# 依赖：内核需加载 nf_conntrack 模块。fnOS 默认未加载——首次读取时尝试 modprobe，失败则
# 静默降级（开关形同未开，老行为不变）。文件不存在时同样降级。
#
# 输出：{"rx_lan": int, "tx_lan": int, "ok": bool}
#   rx_lan = 所有「对端 IPv4 与本机任一 IPv4 同 /24 网段」的连接 orig 方向 replies
#            包字节之和（replies = 反方向回到本机，对应本机 RX）
#   tx_lan = 同上连接 orig 方向 original 包字节之和（orig 出去，对应本机 TX）
#   ok = False 表示 conntrack 不可用，调用方应忽略这两个数
_CONNTRACK_PROBE_STATE = {"tried": False, "available": False}


def _try_load_conntrack():
    """启动后首次调用时尝试 modprobe nf_conntrack 并开启 nf_conntrack_acct；失败不抛异常。

    /proc/net/nf_conntrack 默认不含 nbytes 字段——必须开 acct 才有字节计数。
    任何一步失败都静默降级（开关形同未开，老行为不变）。
    """
    if _CONNTRACK_PROBE_STATE["tried"]:
        return
    _CONNTRACK_PROBE_STATE["tried"] = True
    try:
        if not os.path.exists("/proc/net/nf_conntrack"):
            # modprobe 在 fnOS 上无需密码（root 跑）；失败也无所谓
            subprocess.run(["modprobe", "-q", "nf_conntrack"],
                           timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass
    # 开启 acct（每命名空间可写）。文件不存在 = 模块未加载，跳过即可。
    try:
        acct_paths = ("/proc/sys/net/netfilter/nf_conntrack_acct",
                      "/proc/sys/net/ipv4/netfilter/nf_conntrack_acct")
        for p in acct_paths:
            if os.path.exists(p):
                with open(p, "w") as f:
                    f.write("1\n")
                break
    except Exception:
        pass
    _CONNTRACK_PROBE_STATE["available"] = os.path.exists("/proc/net/nf_conntrack")


def _local_ips_and_lan_nets():
    """返回 (本机 IPv4 集合, 本网段 ip_network 集合)。

    规则：
    - 只看物理网卡（跳过 VIRT_IFACE_PREFIXES：docker / veth / br- / virbr / tun / tap / vnet / wg 等）——
      容器与 VPN 网段不与「内网互访」混为一谈（Docker 流量由「排除 Docker 网桥」开关负责）
    - 尊重接口实际子网掩码（/24 /22 /16 等），不硬截 /24——用户可能跨 0-3 段或更大
    - 仅保留 RFC1918 私网（10/8、172.16/12、192.168/16）——公网直连网段不视为内网
    """
    ips = set()
    nets = set()
    try:
        out, _ = run_cmd(["ip", "-o", "addr", "show"], timeout=5)
    except Exception:
        out = ""
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[2] != "inet":
            continue
        iface = parts[1].rstrip(":")
        if iface.startswith(VIRT_IFACE_PREFIXES):
            continue
        cidr = parts[3]
        try:
            net = ipaddress.ip_network(cidr, strict=False)
            ip = ipaddress.ip_address(cidr.split("/")[0])
        except Exception:
            continue
        if net.is_loopback or net.is_link_local or net.is_multicast:
            continue
        if not net.is_private:
            # 公网直连（如 NAS 拨号拿到公网 IP）不存在「内网互访」概念，跳过
            continue
        ips.add(ip)
        nets.add(net)
    return ips, nets


def read_conntrack_lan_bytes():
    """读 /proc/net/nf_conntrack，返回 (rx_lan, tx_lan, ok)。

    行格式（acct=1 时）：
      ipv4 2 tcp 6 299 ESTABLISHED src=<S> dst=<D> sport=.. dport=.. packets=N bytes=N
      [UNREPLIED] src=<D> dst=<S> sport=.. dport=.. packets=N bytes=N

    - 第一段 src/dst 是 orig 方向（本机出 → tx 字节）
    - 第二段 src/dst 是 replies 方向（回到本机 → rx 字节）
    - 「对端 IP」= src/dst 中不属于本机 IP 的那一端
    - 仅当对端落在本网段（RFC1918 私网、物理网卡直连）时才计入
    """
    _try_load_conntrack()
    if not os.path.exists("/proc/net/nf_conntrack"):
        return 0, 0, False
    local_ips, lan_nets = _local_ips_and_lan_nets()
    if not lan_nets:
        return 0, 0, False
    rx_lan = tx_lan = 0
    try:
        txt = read_text("/proc/net/nf_conntrack")
    except Exception:
        return 0, 0, False
    if not txt:
        return 0, 0, False
    for line in txt.splitlines():
        m = re.search(r"src=(\S+)\s+dst=(\S+)", line)
        if not m:
            continue
        try:
            src_ip = ipaddress.ip_address(m.group(1))
            dst_ip = ipaddress.ip_address(m.group(2))
        except Exception:
            continue
        if src_ip.version != 4 or dst_ip.version != 4:
            continue
        # 对端 IP = src/dst 中不属于本机 IP 的那一端
        if src_ip in local_ips and dst_ip not in local_ips:
            peer_ip = dst_ip
        elif dst_ip in local_ips and src_ip not in local_ips:
            peer_ip = src_ip
        else:
            # 两端都本机（lo 类）或都非本机（不应出现），跳过
            continue
        # 对端是否在本网段
        if not any(peer_ip in net for net in lan_nets):
            continue
        # orig 方向 bytes（本机出 → tx）
        mo = re.search(r"bytes=(\d+)", line)
        orig_bytes = int(mo.group(1)) if mo else 0
        # replies 段是后续的 src=... dst=... bytes=...；抓第二段 bytes
        rep_bytes = 0
        if mo:
            tail = line[mo.end():]
            mr = re.search(r"bytes=(\d+)", tail)
            if mr:
                rep_bytes = int(mr.group(1))
        tx_lan += orig_bytes
        rx_lan += rep_bytes
    return rx_lan, tx_lan, True


def collect_net(prev, prev_ts, now):
    """计算各接口速率。prev: 上次 net_dev；返回 (最新快照, 用于下一次的 prev)。"""
    cur = read_net_dev()
    ifaces = []
    for name, c in cur.items():
        if name == "lo":
            continue
        rate_rx = 0.0
        rate_tx = 0.0
        if prev and name in prev and prev_ts:
            dt = now - prev_ts
            if dt > 0:
                rate_rx = max(0, (c["rx_bytes"] - prev[name]["rx_bytes"])) / dt
                rate_tx = max(0, (c["tx_bytes"] - prev[name]["tx_bytes"])) / dt
        ifaces.append({
            "iface": name,
            "rx_bytes": c["rx_bytes"], "tx_bytes": c["tx_bytes"],
            "rx_rate": round(rate_rx, 1), "tx_rate": round(rate_tx, 1),
            "rx_packets": c["rx_packets"], "tx_packets": c["tx_packets"],
            "rx_drop": c.get("rx_drop", 0), "tx_drop": c.get("tx_drop", 0),
            "rx_errs": c.get("rx_errs", 0), "tx_errs": c.get("tx_errs", 0),
        })
    ifaces.sort(key=lambda x: -(x["rx_rate"] + x["tx_rate"]))
    return ifaces


def read_diskstats():
    """读取各物理磁盘累计 IO 计数（/proc/diskstats 优先，失败时回退 /sys/block/*/stat）。"""
    txt = read_text("/proc/diskstats")
    if txt:
        out = {}
        for line in txt.splitlines():
            parts = line.split()
            if len(parts) < 14:
                continue
            name = parts[2]
            if name.startswith("loop") or name.startswith("ram"):
                continue
            try:
                out[name] = {
                    "reads": int(parts[3]),
                    "sectors_read": int(parts[5]),
                    "writes": int(parts[7]),
                    "sectors_written": int(parts[9]),
                    "in_progress": int(parts[11]),
                }
            except Exception:
                pass
        return out
    # 兜底：/sys/block/*/stat（字段：reads sectors_read writes sectors_written io_ticks ...）
    out = {}
    try:
        for name in sorted(os.listdir("/sys/block")):
            if name.startswith("loop") or name.startswith("ram"):
                continue
            st = read_text(os.path.join("/sys/block", name, "stat"))
            parts = st.split()
            if len(parts) < 8:
                continue
            try:
                out[name] = {
                    "reads": int(parts[0]),
                    "sectors_read": int(parts[2]),
                    "writes": int(parts[4]),
                    "sectors_written": int(parts[6]),
                    "in_progress": int(parts[8]) if len(parts) > 8 else 0,
                }
            except Exception:
                pass
    except Exception:
        pass
    return out


def collect_disk_io(prev, prev_ts, now):
    """计算各磁盘读写速率（B/s）与 IOPS。"""
    cur = read_diskstats()
    result = []
    for name, c in cur.items():
        r_rate = w_rate = r_iops = w_iops = 0.0
        if prev and name in prev and prev_ts and now > prev_ts:
            dt = now - prev_ts
            r_rate = max(0, (c["sectors_read"] - prev[name]["sectors_read"])) * 512.0 / dt
            w_rate = max(0, (c["sectors_written"] - prev[name]["sectors_written"])) * 512.0 / dt
            r_iops = max(0, (c["reads"] - prev[name]["reads"])) / dt
            w_iops = max(0, (c["writes"] - prev[name]["writes"])) / dt
        result.append({
            "name": name,
            "read_rate": round(r_rate, 1), "write_rate": round(w_rate, 1),
            "read_iops": round(r_iops, 1), "write_iops": round(w_iops, 1),
            "in_progress": c["in_progress"],
        })
    result.sort(key=lambda x: -(x["read_rate"] + x["write_rate"]))
    return result


def smartctl_temp(dev):
    """通过 smartctl 读取硬盘温度（sysfs 无 hwmon 时的兜底）。

    -n standby：盘休眠时直接退出（exit 2），绝不为读温度把盘唤醒。"""
    out, rc = run_cmd(["smartctl", "-n", "standby", "-A", "/dev/" + dev], timeout=8)
    if rc == 2:
        return None
    if rc != 0 or not out:
        return None
    for line in out.splitlines():
        if "Temperature_Celsius" in line:
            # 标准列序：ID# NAME FLAG VALUE WORST THRESH TYPE UPDATED WHEN_FAILED RAW_VALUE
            # RAW_VALUE 位于第 10 列（parts[9]），且可能是 "42 (Min/Max 20/50)" 这种形式
            parts = line.split()
            if len(parts) >= 10:
                m = re.match(r"(\d+)", parts[9])
                if m:
                    return int(m.group(1))
        if line.strip().startswith("Temperature:"):
            parts = line.split()
            try:
                return int(parts[1])  # NVMe 格式
            except Exception:
                pass
        st = line.strip()
        if st.startswith("Current Drive Temperature:") or st.startswith("Drive Temperature:"):
            # SAS/SCSI 格式：Current Drive Temperature:     33 C
            m = re.search(r"(-?\d+)\s*C", st)
            if m:
                return int(m.group(1))
    return None


def read_temps(with_disks=True):
    """读取 CPU / 主板 / 硬盘温度（摄氏度）。
    返回 {"cpu": 数值或None, "system": 数值或None, "disks": [{"name","temp"}]}

    with_disks=False：跳过硬盘温度（冷启动首轮用）。此时盘电源状态还没探测过，
    状态表为空会被当成「非休眠」，对休眠盘下发 smartctl 就会把盘唤醒——宁可先
    不显示硬盘温度，也不能破坏休眠保护。
    """
    temps = {"cpu": None, "system": None, "disks": []}
    # ---- CPU / 主板 thermal zone ----
    base = "/sys/class/thermal"
    if os.path.isdir(base):
        for d in sorted(os.listdir(base)):
            if not d.startswith("thermal_zone"):
                continue
            tval = read_int_file(os.path.join(base, d, "temp"))
            ttype = read_text(os.path.join(base, d, "type")).strip().lower()
            if tval <= 0:
                continue
            t = round(tval / 1000.0, 1)
            if "x86_pkg" in ttype or "cpu" in ttype or "soc" in ttype:
                temps["cpu"] = max(temps["cpu"] or 0, t)
            elif "acpitz" in ttype or ttype.startswith("ec"):
                temps["system"] = max(temps["system"] or 0, t)
            elif temps["cpu"] is None and ttype not in ("battery",):
                temps["system"] = max(temps["system"] or 0, t)
    # ---- hwmon 兜底 CPU（无 thermal zone 时）----
    if temps["cpu"] is None:
        hw = "/sys/class/hwmon"
        if os.path.isdir(hw):
            for h in sorted(os.listdir(hw)):
                hd = os.path.join(hw, h)
                ttype = read_text(os.path.join(hd, "name")).strip().lower()
                if "coretemp" in ttype or "k10temp" in ttype or ttype == "cpu":
                    t = read_int_file(os.path.join(hd, "temp1_input"))
                    if t > 0:
                        temps["cpu"] = round(t / 1000.0, 1)
                        break
    # ---- 硬盘温度 ----
    # 休眠保护：已 STANDBY 的硬盘跳过 hwmon drivetemp 读取（旧内核该读取会
    # 唤醒硬盘）与 smartctl 兜底，沿用上次活跃时缓存的温度；休眠中的盘温度
    # 不变，展示缓存值不影响面板。
    states = disk_power_states() if with_disks else None
    try:
        for blk in sorted(os.listdir("/sys/block")):
            if not _WHOLE_DISK_RE.match(blk):
                continue
            if states is None:
                # 电源状态未知：只展示上次缓存温度，绝不发会唤醒硬盘的命令
                cached = _DISK_TEMP_CACHE.get(blk)
                if cached is not None:
                    temps["disks"].append({"name": blk, "temp": cached})
                continue
            if states.get(blk) == "standby":
                cached = _DISK_TEMP_CACHE.get(blk)
                if cached is not None:
                    temps["disks"].append({"name": blk, "temp": cached})
                continue
            temp = None
            devdir = os.path.join("/sys/block", blk, "device")
            hwdir = os.path.join(devdir, "hwmon")
            if not os.path.isdir(hwdir):
                hwdir = devdir  # NVMe 的 hwmonN 直接挂在控制器目录下
            if os.path.isdir(hwdir):
                for hw in sorted(os.listdir(hwdir)):
                    if not hw.startswith("hwmon"):
                        continue
                    tfile = os.path.join(hwdir, hw, "temp1_input")
                    if os.path.isfile(tfile):
                        t = read_int_file(tfile)
                        if t > 0:
                            temp = round(t / 1000.0, 1)
                            break
            if temp is None:
                # 无 hwmon（SAS 常见）→ smartctl 兜底，按 _DISK_TEMP_TTL 复用
                tnow = time.time()
                if tnow - _DISK_TEMP_TS.get(blk, 0.0) <= _DISK_TEMP_TTL:
                    temp = _DISK_TEMP_CACHE.get(blk)
                    if temp:
                        temps["disks"].append({"name": blk, "temp": temp})
                    continue  # 复用缓存不推进实际读取时间，否则持续采集会让缓存永不过期
                temp = smartctl_temp(blk)
            if temp:
                _DISK_TEMP_CACHE[blk] = temp
                _DISK_TEMP_TS[blk] = time.time()
                temps["disks"].append({"name": blk, "temp": temp})
    except Exception:
        pass
    return temps


_FNOS_VERSION_RE = re.compile(r"^\d[\w.+~-]{0,31}$")


def read_fnos_version():
    """飞牛 fnOS 版本号（如 1.2.0800）。/etc/os-release 是底层 Debian，不用它：
    先读 /usr/trim/etc/version，读不到再找 dpkg 里 trim 包（Fn NAS）的版本；都没有返回空串，前端不显示。"""
    v = read_text("/usr/trim/etc/version").strip()
    if _FNOS_VERSION_RE.match(v):
        return v
    try:
        with open("/var/lib/dpkg/status", "r", errors="ignore") as f:
            hit = False
            for line in f:
                if line.startswith("Package: "):
                    hit = line[9:].strip() == "trim"
                elif hit and line.startswith("Version: "):
                    v = line[9:].strip()
                    return v if _FNOS_VERSION_RE.match(v) else ""
    except Exception:
        pass
    return ""


def system_info(hostname_override=None):
    info = {}
    info["hostname"] = hostname_override or socket.gethostname()
    info["kernel"] = os.uname().release if hasattr(os, "uname") else ""
    info["arch"] = os.uname().machine if hasattr(os, "uname") else ""
    info["uptime"] = read_uptime()
    info["boot_time"] = time.time() - info["uptime"] if info["uptime"] else 0
    info["cpu_model"] = read_cpu_model()
    info["fnos_version"] = read_fnos_version()
    # 内核版本与系统版本
    kv = read_text("/proc/version").strip()
    info["kernel_version"] = kv[:120] if kv else ""
    # 本机 IP
    info["ips"] = collect_ips()
    return info


def collect_ips():
    """采集每张网卡的 IPv4 / IPv6 地址。
    过滤：回环 lo、Docker / 虚拟网桥接口（docker*/veth*/br-*/virbr*/vnet*/tun*/tap*）、
    172.x 网桥网段、链路本地 169.254 / fe80:: 等无意义地址。
    返回 [{"iface":"eth0","ipv4":[...],"ipv6":[...]}, ...]"""
    result = {}
    # 优先用 ip -o addr（带接口名与地址族）
    out, rc = run_cmd(["ip", "-o", "addr"], timeout=5)
    if rc == 0:
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 4:
                continue
            iface = parts[1].strip().split("@")[0]
            fam = parts[2]
            addr = parts[3].split("/")[0]
            if not iface or iface == "lo":
                continue
            if iface.startswith(("docker", "veth", "virbr", "br-", "vnet", "tun", "tap", "vxlan", "wg")):
                continue
            if fam == "inet":
                if not _ip_show(addr):
                    continue
                result.setdefault(iface, {"iface": iface, "ipv4": [], "ipv6": []})["ipv4"].append(addr)
            elif fam == "inet6":
                a6 = addr.split("%")[0].lower()
                if a6.startswith("fe80") or a6 in ("::1", "::"):
                    continue  # 链路本地 / 回环
                result.setdefault(iface, {"iface": iface, "ipv4": [], "ipv6": []})["ipv6"].append(a6)
    # 兜底：hostname -I（无接口名，归到 eth0）
    if not result:
        out2, rc2 = run_cmd(["hostname", "-I"], timeout=5)
        if rc2 == 0:
            e = {"iface": "eth0", "ipv4": [], "ipv6": []}
            for tok in out2.split():
                tok = tok.strip()
                if not tok:
                    continue
                if ":" in tok:
                    a6 = tok.split("%")[0].lower()
                    if a6.startswith("fe80") or a6 in ("::1", "::"):
                        continue
                    e["ipv6"].append(a6)
                elif _ip_show(tok):
                    e["ipv4"].append(tok)
            if e["ipv4"] or e["ipv6"]:
                result["eth0"] = e
    return list(result.values())


def _ip_show(addr):
    """IPv4 地址是否展示：过滤回环、Docker 网桥网段（172.16.0.0/12）、链路本地等。"""
    try:
        if not addr or ":" in addr:
            return False  # 过滤 IPv6
        if addr.startswith("127."):
            return False
        if addr.startswith("172."):
            return False  # 过滤 Docker 网桥等 172.x
        if addr.startswith("169.254."):
            return False  # 过滤链路本地
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Docker 采集
# ---------------------------------------------------------------------------
_DK_UNIT_ZH = {"second": "秒", "minute": "分钟", "hour": "小时", "day": "天", "week": "周",
               "month": "个月", "year": "年"}
_DK_DUR_RE = re.compile(r"(?:(\d+)|an?)\s+(second|minute|hour|day|week|month|year)s?\b", re.I)


def _docker_dur_zh(text):
    """go-units HumanDuration（docker / podman 的 Status 时长）→ 中文。

    覆盖全部形式：'Less than a second' / '1 second' / '5 seconds' / 'About a minute' /
    '3 minutes' / 'About an hour' / '10 hours' / '3 days' / '2 weeks' / '4 months' / '2 years'。
    无法识别时返回 ''（调用方据此只显示状态，不残留英文）。"""
    t = (text or "").strip()
    if not t:
        return ""
    low = t.lower()
    if low.startswith("less than a second"):
        return "不到 1 秒"
    about = low.startswith("about ")
    m = _DK_DUR_RE.search(t)
    if not m:
        return ""
    n = int(m.group(1)) if m.group(1) else 1
    unit = _DK_UNIT_ZH[m.group(2).lower()]
    return ("约 " if about else "") + "%d %s" % (n, unit)


_DK_HEALTH_ZH = {"healthy": "健康", "unhealthy": "不健康", "health: starting": "健康检查中"}


def parse_docker_status(status):
    """解析 docker ps 的 Status 字段 → dict（全部中文，不残留英文单位）。

    docker 的全部形式（moby container/state.go）：
      'Up 3 days' / 'Up About an hour' / 'Up 5 seconds (healthy)' / 'Up 2 hours (Paused)' /
      'Up 1 minute (health: starting)' / 'Restarting (1) 3 seconds ago' /
      'Exited (0) 2 weeks ago' / 'Created' / 'Dead' / 'Removal In Progress'；
    podman 另有 'Paused' / 'Stopped' / 'Configured' / 'Initialized'。
    返回 {uptime, status_zh, health, exit_code, dur}：
      uptime   列表用短文本（如「运行 3 天」「已停止 2 周」）
      status_zh 详情用完整文本（如「运行 3 天 · 健康」「已停止（退出码 0）· 2 周前」）"""
    s = (status or "").strip()
    out = {"uptime": "", "status_zh": "", "health": None, "exit_code": None, "dur": ""}
    if not s:
        return out
    low = s.lower()
    hm = re.search(r"\((healthy|unhealthy|health: starting)\)", low)
    if hm:
        out["health"] = {"healthy": "healthy", "unhealthy": "unhealthy"}.get(hm.group(1), "starting")
    health_zh = _DK_HEALTH_ZH.get(hm.group(1)) if hm else ""
    paused = "(paused)" in low
    em = re.search(r"\((-?\d+)\)", s)
    code = int(em.group(1)) if em and not low.startswith("up") else None
    out["exit_code"] = code
    body = re.sub(r"\s*\([^)]*\)", "", s).strip()          # 去掉 (healthy) / (0) 等括号
    ago = bool(re.search(r"\bago$", body, re.I))
    body = re.sub(r"\s+ago$", "", body, flags=re.I)
    if low.startswith("up "):
        dur = _docker_dur_zh(body[3:])
        out["dur"] = dur
        if paused:
            out["uptime"] = "已暂停" + (" · 已运行 " + dur if dur else "")
            out["status_zh"] = out["uptime"]
        else:
            out["uptime"] = ("运行 " + dur) if dur else "运行中"
            out["status_zh"] = out["uptime"] + (" · " + health_zh if health_zh else "")
        return out
    first = low.split(" ", 1)[0]
    rest = body.split(" ", 1)[1] if " " in body else ""
    dur = _docker_dur_zh(rest)
    out["dur"] = dur
    code_zh = "（退出码 %d）" % code if code is not None else ""
    if first in ("exited", "stopped"):
        out["uptime"] = "已停止" + (" " + dur if dur else "")
        out["status_zh"] = "已停止" + code_zh + (" · " + dur + ("前" if ago else "") if dur else "")
    elif first == "restarting":
        out["uptime"] = "重启中"
        out["status_zh"] = "重启中" + code_zh + (" · " + dur + "前退出" if dur else "")
    elif first == "paused":
        out["uptime"] = out["status_zh"] = "已暂停"
    elif first in ("created", "configured", "initialized"):
        out["uptime"] = out["status_zh"] = "已创建"
    elif first == "dead":
        out["uptime"] = out["status_zh"] = "已失效"
    elif low.startswith("removal"):
        out["uptime"] = out["status_zh"] = "删除中"
    else:
        # 未知形式：不回显英文原文，交给前端用 state 兜底
        out["uptime"] = out["status_zh"] = ""
    return out


def _docker_uptime_zh(status):
    """把 docker Status（如 'Up 3 hours' / 'Exited (0) 5 minutes ago'）转成中文运行时长。"""
    return parse_docker_status(status)["uptime"]


def docker_inspect_ports(ids):
    """docker ps 的 Ports 对已停止容器为空，用 docker inspect 补齐端口（issue #37）：
    HostConfig.PortBindings 是配置里声明的映射，Config.ExposedPorts 是镜像暴露的端口。
    返回 {容器短 ID: "0.0.0.0:8080->80/tcp, 5432/tcp"}，与 docker ps 的格式一致。"""
    if not ids:
        return {}
    fmt = ('{"id":"{{.Id}}","bindings":{{json .HostConfig.PortBindings}},'
           '"exposed":{{json .Config.ExposedPorts}}}')
    out, _rc = run_cmd(["docker", "inspect", "--format", fmt] + list(ids), timeout=25)
    res = {}
    for line in (out or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            j = json.loads(line)
        except Exception:
            continue
        binds = j.get("bindings") or {}
        exposed = j.get("exposed") or {}
        parts, bound = [], set()
        for key, items in binds.items():
            for b in (items or []):
                hp = str((b or {}).get("HostPort") or "")
                if not hp:
                    continue
                ip = str((b or {}).get("HostIp") or "0.0.0.0")
                parts.append("%s:%s->%s" % (ip, hp, key))
                bound.add(key)
        for key in exposed:
            if key not in bound:
                parts.append(key)
        cid = (j.get("id") or "")[:12]
        if cid and parts:
            res[cid] = ", ".join(parts)
    return res


def collect_docker():
    result = {"available": False, "error": "", "containers": [], "images": 0}
    out, rc = run_cmd(["docker", "ps", "-a", "--format", "{{json .}}"], timeout=20)
    # 输出为空 = 已安装但还没有容器，不能当成不可用
    if rc != 0:
        result["error"] = "docker 命令不可用或无权限（请确认应用以 root 运行）"
        return result
    result["available"] = True
    # 镜像数量（Docker 首页计数卡）
    iout, irc = run_cmd(["docker", "images", "-q"], timeout=15)
    result["images"] = len([x for x in iout.splitlines() if x.strip()]) if irc == 0 else -1
    containers = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            c = json.loads(line)
        except Exception:
            continue
        st = parse_docker_status(c.get("Status") or "")
        nets_ = [x.strip() for x in str(c.get("Networks") or "").split(",") if x.strip()]
        containers.append({
            "id": (c.get("ID") or "")[:12],
            "name": (c.get("Names") or "").lstrip("/"),
            "image": c.get("Image") or "",
            "state": c.get("State") or "",
            "status": c.get("Status") or "",
            "uptime": st["uptime"],
            "status_zh": st["status_zh"],
            "health": st["health"],
            "exit_code": st["exit_code"],
            "ports": c.get("Ports") or "",
            "created": c.get("CreatedAt") or "",
            "networks": nets_,
            # host 网络模式与宿主机共用网卡，docker 不单独统计其流量（速率恒为 None）
            "net_host": nets_ == ["host"],
            "cpu": "", "mem_usage": "", "mem_percent": "", "net": "",
            "rx_rate": None, "tx_rate": None, "net_src": None,
        })
    # 已停止容器的 docker ps 不带端口（issue #37）：用 inspect 补回配置里声明的端口
    no_port = [c["id"] for c in containers if not str(c.get("ports") or "").strip()]
    if no_port:
        try:
            _pm = docker_inspect_ports(no_port)
            for c in containers:
                if _pm.get(c["id"]):
                    c["ports"] = _pm[c["id"]]
                    c["ports_declared"] = True
        except Exception:
            pass
    # 运行中容器的资源占用
    sout, src = run_cmd(["docker", "stats", "--no-stream", "--format", "{{json .}}"], timeout=40)
    if src == 0:
        stats_map = {}
        for line in sout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                s = json.loads(line)
                stats_map[(s.get("ID") or "")[:12]] = s
            except Exception:
                continue
        for c in containers:
            s = stats_map.get(c["id"])
            if s:
                c["cpu"] = str(s.get("CPUPerc", "")).replace("%", "").strip()
                c["mem_usage"] = s.get("MemUsage", "")
                c["mem_percent"] = str(s.get("MemPerc", "")).replace("%", "").strip()
                c["net"] = s.get("NetIO", "")
                in_b, out_b = parse_docker_netio(s.get("NetIO", ""))
                c["net_in_bytes"] = in_b
                c["net_out_bytes"] = out_b
                if not c["net_host"] and c["state"] == "running":
                    c["net_src"] = "stats"
        # 运行中容器的精确网络计数（docker inspect 取 PID → /proc/<pid>/net/dev），失败回退 stats
        run_ids = [c["id"] for c in containers if c["state"] == "running" and not c["net_host"]]
        if run_ids and is_linux():
            iout, irc = run_cmd(["docker", "inspect", "--format", "{{.Id}} {{.State.Pid}}"] + run_ids[:200], timeout=20)
            pids = {}
            for line in (iout or "").splitlines():
                parts = line.split()
                if len(parts) == 2 and re.match(r"^[0-9a-f]{64}$", parts[0]) and parts[1].isdigit():
                    pids[parts[0][:12]] = (parts[0], parts[1])
            for c in containers:
                ent = pids.get(c["id"])
                got = _proc_netns_bytes(ent[1], ent[0]) if ent else None
                if got:
                    c["net_in_bytes"], c["net_out_bytes"] = got
                    c["net_src"] = "proc"
    result["sampled_at"] = time.time()
    # 状态排序：运行中优先
    order = {"running": 0, "restarting": 1, "paused": 2, "exited": 3, "created": 4, "dead": 5}
    containers.sort(key=lambda c: order.get(c["state"], 9))
    result["containers"] = containers
    return result


def docker_action(container_id, action):
    """对 Docker 容器执行 start / restart / stop。"""
    if action not in ("start", "restart", "stop"):
        return {"ok": False, "error": "不支持的操作: %s" % action}
    # 只允许容器 ID（十六进制）或合法容器名，避免命令注入
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$", container_id):
        return {"ok": False, "error": "非法的容器标识"}
    out, rc = run_cmd(["docker", action, container_id], timeout=60)
    if rc == 0:
        return {"ok": True, "action": action, "container": container_id}
    return {"ok": False, "action": action, "container": container_id,
            "error": (out or "").strip()[-500:]}


# ---------------------------------------------------------------------------
# 虚拟机（飞牛「虚拟机」基于 QEMU/KVM + libvirt，统一通过 virsh 命令行读取与操作）
# ---------------------------------------------------------------------------
# virsh domstats 的 state.state 枚举（virDomainState）
VM_STATES = {0: "nostate", 1: "running", 2: "blocked", 3: "paused", 4: "shutdown",
             5: "shutoff", 6: "crashed", 7: "pmsuspended"}
VM_STATE_ZH = {"nostate": "未知", "running": "运行中", "blocked": "运行中", "paused": "已挂起",
               "shutdown": "正在关机", "shutoff": "已关机", "crashed": "已崩溃", "pmsuspended": "已休眠"}
VM_STATE_ORDER = {"running": 0, "blocked": 0, "paused": 1, "shutdown": 2, "pmsuspended": 3,
                  "crashed": 4, "shutoff": 5, "nostate": 6}
VM_LIVE_STATES = ("running", "blocked", "paused")   # 有 QEMU 进程、计数器在走的状态
VM_ACTIONS = ("start", "shutdown", "reboot", "suspend", "resume", "destroy")
_VM_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_MAC_RE = re.compile(r"^[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}$")
# libvirt XML 内存单位（缺省 KiB）
_XML_MEM_UNITS = {"b": 1, "bytes": 1, "kb": 1000, "k": 1024, "kib": 1024, "mb": 1000 ** 2, "m": 1024 ** 2,
                  "mib": 1024 ** 2, "gb": 1000 ** 3, "g": 1024 ** 3, "gib": 1024 ** 3, "tb": 1000 ** 4,
                  "t": 1024 ** 4, "tib": 1024 ** 4}


def virsh_path():
    """virsh 可执行文件路径；应用服务的 PATH 可能不含 sbin 等目录，逐个常见目录兜底。"""
    p = shutil.which("virsh")
    if p:
        return p
    for d in ("/usr/bin", "/usr/sbin", "/usr/local/bin", "/usr/local/sbin", "/bin", "/sbin"):
        f = os.path.join(d, "virsh")
        if os.path.isfile(f) and os.access(f, os.X_OK):
            return f
    return ""


def run_virsh(args, timeout=15):
    """执行 virsh，返回 (stdout, stderr, returncode)。固定 LC_ALL=C，输出格式不随系统语言变化。

    统一使用 qemu:///system 连接：飞牛虚拟机由系统 libvirtd 托管，系统实例挂在
    system 连接上；若走默认 qemu:///session，libvirt 会要求在用户 home 下创建
    ~/.cache/libvirt 运行时目录，非 root 应用（fnmonitor）home 不可写时直接报
    「Cannot create user runtime directory ... Permission denied」并连不上 hypervisor。
    显式指定 system 连接同时绕过 session 运行时目录的创建。"""
    exe = virsh_path()
    if not exe:
        return "", "未找到 virsh", -1
    env = dict(os.environ, LC_ALL="C", LANG="C")
    try:
        r = subprocess.run([exe, "-c", "qemu:///system"] + list(args), shell=False,
                           capture_output=True, text=True, timeout=timeout, env=env)
        return r.stdout, r.stderr, r.returncode
    except subprocess.TimeoutExpired:
        return "", "virsh 执行超时", -1
    except Exception as e:
        return "", str(e), -1


def virsh_error_text(stderr):
    """virsh 报错去掉 'error: ' 前缀、多行合并，限制长度。"""
    lines = [re.sub(r"^error:\s*", "", x.strip()) for x in (stderr or "").splitlines() if x.strip()]
    return "；".join(lines)[-300:]


def parse_domstats(text):
    """解析 `virsh domstats --raw` → [(域名, {键: 值字符串})]，保持输出顺序。"""
    out, cur = [], None
    for line in (text or "").splitlines():
        if line.startswith("Domain: "):
            name = line[len("Domain: "):].strip()
            if len(name) >= 2 and name[0] == name[-1] == "'":
                name = name[1:-1]
            cur = {}
            out.append((name, cur))
        elif cur is not None and "=" in line:
            k, _, v = line.strip().partition("=")
            cur[k] = v
    return out


def _stat_int(st, key):
    try:
        return int(st[key])
    except Exception:
        return None


def domstats_state(st):
    return VM_STATES.get(_stat_int(st, "state.state"), "nostate")


def domstats_counters(st):
    """累计计数 (cpu 纳秒, 磁盘读字节, 磁盘写字节, 网络收字节, 网络发字节)；虚拟机未运行时为 None。

    libvirt 9 对已关机的虚拟机也会给出上次运行留下的 cpu.time / block 计数，必须按状态判断。"""
    cpu = _stat_int(st, "cpu.time")
    if cpu is None or domstats_state(st) not in VM_LIVE_STATES:
        return None
    rd = wr = rx = tx = 0
    for i in range(_stat_int(st, "block.count") or 0):
        rd += _stat_int(st, "block.%d.rd.bytes" % i) or 0
        wr += _stat_int(st, "block.%d.wr.bytes" % i) or 0
    for i in range(_stat_int(st, "net.count") or 0):
        rx += _stat_int(st, "net.%d.rx.bytes" % i) or 0
        tx += _stat_int(st, "net.%d.tx.bytes" % i) or 0
    return (cpu, rd, wr, rx, tx)


def _xml_mem_bytes(el):
    if el is None:
        return None
    try:
        return int(int((el.text or "").strip()) * _XML_MEM_UNITS.get((el.get("unit") or "KiB").lower(), 1024))
    except Exception:
        return None


def parse_domain_xml(xml_text):
    """从 `virsh dumpxml` 提取展示信息：标识、规格、固件、磁盘、网卡、图形控制台、guest agent。"""
    info = {"uuid": "", "title": "", "description": "", "vcpus": None, "mem_max": None, "arch": "",
            "machine": "", "firmware": "", "disks": [], "nics": [], "graphics": [],
            "agent": False, "agent_connected": False, "os": "", "fn_autostart": None}
    try:
        root = ET.fromstring(xml_text)
    except Exception:
        return info
    txt = lambda p: (root.findtext(p) or "").strip()
    info["uuid"] = txt("uuid").lower()
    info["title"] = txt("title")[:120]
    info["description"] = txt("description")[:500]
    # 飞牛虚拟机把系统类型 / 版本 / 开机自启写在 <metadata><customMeta> 里（各元素带自定义命名空间），
    # 开机自启由飞牛自己管理，libvirt 的 autostart 恒为关闭
    meta = {}
    for el in root.iterfind("metadata//*"):
        meta.setdefault(el.tag.rsplit("}", 1)[-1], (el.text or "").strip())
    info["os"] = " ".join(x for x in ({"linux": "Linux", "windows": "Windows", "other": "其他"}.get(
        meta.get("osType", "").lower(), meta.get("osType", "")), meta.get("osVersion", "")) if x)[:80]
    if meta.get("autostart", "").lower() in ("true", "false"):
        info["fn_autostart"] = meta["autostart"].lower() == "true"
    vcpu = root.find("vcpu")
    if vcpu is not None:
        try:
            info["vcpus"] = int(vcpu.get("current") or (vcpu.text or "").strip())
        except Exception:
            pass
    info["mem_max"] = _xml_mem_bytes(root.find("memory"))
    os_el = root.find("os")
    if os_el is not None:
        t = os_el.find("type")
        if t is not None:
            info["arch"] = t.get("arch") or ""
            info["machine"] = t.get("machine") or ""
        loader = os_el.find("loader")
        fw = (os_el.get("firmware") or "").lower()
        info["firmware"] = "UEFI" if fw == "efi" or (loader is not None and loader.get("type") == "pflash") else "BIOS"
    for d in root.findall("devices/disk"):
        tgt, src = d.find("target"), d.find("source")
        path = ""
        if src is not None:
            path = src.get("file") or src.get("dev") or src.get("name") or src.get("volume") or ""
        info["disks"].append({
            "dev": tgt.get("dev") if tgt is not None else "",
            "bus": tgt.get("bus") if tgt is not None else "",
            "device": d.get("device") or "disk",
            "path": path,
            "readonly": d.find("readonly") is not None,
            "capacity": None, "allocation": None,
        })
    for n in root.findall("devices/interface"):
        mac, src, model, tgt = n.find("mac"), n.find("source"), n.find("model"), n.find("target")
        source = ""
        if src is not None:
            source = src.get("bridge") or src.get("network") or src.get("dev") or ""
        info["nics"].append({
            "mac": (mac.get("address") or "").lower() if mac is not None else "",
            "type": n.get("type") or "",
            "source": source,
            "model": model.get("type") if model is not None else "",
            "target": tgt.get("dev") if tgt is not None else "",
            "ips": [],
        })
    for g in root.findall("devices/graphics"):
        listen = g.get("listen") or ""
        le = g.find("listen")
        if not listen and le is not None:
            listen = le.get("address") or ""
        try:
            port = int(g.get("port") or -1)
        except Exception:
            port = -1
        # 飞牛的 VNC 走本机 unix 套接字（socket 属性），没有 TCP 端口
        info["graphics"].append({"type": g.get("type") or "", "port": port if port > 0 else None, "listen": listen,
                                 "socket": g.get("socket") or ""})
    for ch in root.findall("devices/channel"):
        t = ch.find("target")
        if t is not None and t.get("name") == "org.qemu.guest_agent.0":
            info["agent"] = True
            info["agent_connected"] = t.get("state") == "connected"
    return info


def parse_domifaddr(text):
    """解析 `virsh domifaddr` 输出 → {MAC: [IP]}，去掉回环与 IPv6 链路本地地址。"""
    res, mac = {}, None
    for line in (text or "").splitlines():
        p = line.split()
        if len(p) < 4 or p[2] not in ("ipv4", "ipv6"):
            continue
        if _MAC_RE.match(p[1]):
            mac = p[1].lower()
        if not mac:
            continue
        ip = p[3].split("/")[0]
        if ip.startswith("127.") or ip == "::1" or ip.lower().startswith("fe80:"):
            continue
        lst = res.setdefault(mac, [])
        if ip not in lst:
            lst.append(ip)
    return res


def parse_domblkinfo(text):
    """`virsh domblkinfo` → (容量字节, 宿主实际占用字节)。实际占用取 Physical（镜像文件大小），没有再用 Allocation。"""
    vals = {}
    for line in (text or "").splitlines():
        k, _, v = line.partition(":")
        try:
            vals[k.strip().lower()] = int(v.strip())
        except Exception:
            pass
    phys = vals.get("physical")
    return vals.get("capacity"), phys if phys is not None else vals.get("allocation")


def arp_table():
    """/proc/net/arp：MAC → [IPv4]（只取已完成解析的条目）。桥接到宿主网卡的虚拟机靠它找 IP。"""
    res = {}
    for line in read_text("/proc/net/arp").splitlines()[1:]:
        p = line.split()
        if len(p) >= 4 and p[2] != "0x0" and p[3] != "00:00:00:00:00:00":
            res.setdefault(p[3].lower(), []).append(p[0])
    return res


def qemu_proc_info(name):
    """虚拟机 QEMU 进程的 (已运行秒数, 常驻内存字节)；读不到时对应项为 None。"""
    pid_s = read_text("/run/libvirt/qemu/%s.pid" % name).strip() if "/" not in name else ""
    if not pid_s.isdigit():
        return None, None
    pid = int(pid_s)
    up = rss = None
    try:
        stat = read_text("/proc/%d/stat" % pid)
        fields = stat[stat.rindex(")") + 2:].split()      # fields[0] 为第 3 列 state，第 22 列 starttime 即 [19]
        btime = next(int(l.split()[1]) for l in read_text("/proc/stat").splitlines() if l.startswith("btime "))
        up = max(0, int(time.time() - (btime + int(fields[19]) / os.sysconf("SC_CLK_TCK"))))
    except Exception:
        pass
    m = re.search(r"^VmRSS:\s+(\d+)\s*kB", read_text("/proc/%d/status" % pid), re.M)
    if m:
        rss = int(m.group(1)) * 1024
    return up, rss


class VmMonitor:
    """虚拟机采集：`virsh domstats` 一次拿到全部虚拟机的累计计数，与上次采样差分得到实时速率。

    按需采集（只有打开虚拟机页 / 详情时前端才轮询），4 秒内多客户端复用结果，不进后台采集循环；
    运行中的虚拟机没有新鲜的上次采样时间隔 1 秒连采两次，打开页面即有读数。
    dumpxml（磁盘 / 网卡 / 控制台）按虚拟机缓存 60 秒，状态变化时立即刷新。"""
    CACHE_TTL = 4
    PREV_MAX_AGE = 90
    XML_TTL = 60
    AUX_TTL = 30

    def __init__(self):
        self._lock = threading.Lock()
        self._cache = None
        self._cache_ts = 0.0
        self._prev = {}        # 域名 → (ts, cpu_ns, rd, wr, rx, tx)
        self._xml = {}         # 域名 → (ts, state, info)
        self._ips = {}         # 域名 → (ts, {mac: [ip]})：guest agent / DHCP 租约查询结果
        self._auto = (0.0, set())

    def invalidate(self):
        """虚拟机操作后调用：丢弃缓存，下次请求重新读取。"""
        with self._lock:
            self._cache = None
            self._xml = {}
            self._auto = (0.0, set())

    def collect(self):
        with self._lock:
            if self._cache is not None and time.time() - self._cache_ts < self.CACHE_TTL:
                return self._cache
            data = self._collect()
            self._cache, self._cache_ts = data, time.time()
            return data

    @staticmethod
    def _sample():
        out, err, rc = run_virsh(["domstats", "--raw"], timeout=20)
        return (parse_domstats(out) if rc == 0 else None), err, time.time()

    def _collect(self):
        res = {"available": False, "installed": bool(virsh_path()), "kvm": os.path.exists("/dev/kvm"),
               "error": "", "vms": [], "sampled_at": time.time()}
        if not res["installed"]:
            res["error"] = "未检测到 virsh：本机可能没有启用飞牛虚拟机功能"
            return res
        doms, err, ts = self._sample()
        if doms is None:
            res["error"] = virsh_error_text(err) or "无法连接 libvirt（虚拟机服务未运行？）"
            return res
        stale = [name for name, st in doms if domstats_counters(st) is not None
                 and ts - self._prev.get(name, (0.0,))[0] > self.PREV_MAX_AGE]
        if stale:
            self._prev = {name: (ts,) + c for name, c in ((n, domstats_counters(s)) for n, s in doms) if c}
            time.sleep(1.0)
            d2, _, ts2 = self._sample()
            if d2 is not None:
                doms, ts = d2, ts2
        res["available"] = True
        auto, arp, nxt = self._autostart(), arp_table(), {}
        vms = [self._build(name, st, ts, auto, arp, nxt) for name, st in doms]
        self._prev = nxt
        names = {name for name, _ in doms}
        self._xml = {k: v for k, v in self._xml.items() if k in names}
        self._ips = {k: v for k, v in self._ips.items() if k in names}
        vms.sort(key=lambda v: (VM_STATE_ORDER.get(v["state"], 9), (v["title"] or v["name"]).lower()))
        res["vms"] = vms
        res["sampled_at"] = ts
        return res

    def _autostart(self):
        ts, names = self._auto
        if time.time() - ts < self.AUX_TTL:
            return names
        out, _, rc = run_virsh(["list", "--all", "--autostart", "--name"], timeout=10)
        names = {x.strip() for x in out.splitlines() if x.strip()} if rc == 0 else set()
        self._auto = (time.time(), names)
        return names

    def _xml_info(self, name, state, need_blk):
        ent = self._xml.get(name)
        if ent and ent[1] == state and time.time() - ent[0] < self.XML_TTL:
            return ent[2]
        out, _, rc = run_virsh(["dumpxml", "--domain", name], timeout=10)
        info = parse_domain_xml(out) if rc == 0 else parse_domain_xml("")
        # 较老的 libvirt 对未运行的虚拟机不给 block 统计：逐块 domblkinfo 读镜像（随 XML 一起缓存）
        if need_blk and state not in VM_LIVE_STATES:
            for d in info["disks"]:
                if d["device"] == "disk" and d["dev"]:
                    bo, _, brc = run_virsh(["domblkinfo", "--domain", name, "--device", d["dev"]], timeout=10)
                    if brc == 0:
                        d["capacity"], d["allocation"] = parse_domblkinfo(bo)
        self._xml[name] = (time.time(), state, info)
        return info

    def _guest_ips(self, name, info):
        """ARP 查不到时的补充：guest agent 已连接 → 问虚拟机自己；libvirt NAT 网络 → 查 DHCP 租约。"""
        ent = self._ips.get(name)
        if ent and time.time() - ent[0] < self.AUX_TTL:
            return ent[1]
        found = {}
        sources = (["agent"] if info["agent_connected"] else []) + \
                  (["lease"] if any(n["type"] == "network" for n in info["nics"]) else [])
        for src in sources:
            out, _, rc = run_virsh(["domifaddr", "--domain", name, "--source", src], timeout=6)
            if rc == 0:
                for mac, ips in parse_domifaddr(out).items():
                    lst = found.setdefault(mac, [])
                    lst += [ip for ip in ips if ip not in lst]
        self._ips[name] = (time.time(), found)
        return found

    def _build(self, name, st, ts, auto, arp, nxt):
        state = domstats_state(st)
        running = state in VM_LIVE_STATES
        # domstats 的 block.N.name 对应 XML 的 target dev；libvirt 9 对已关机的虚拟机也会给容量。
        # 宿主实际占用取 physical（镜像文件大小）：运行中 qcow2 的 allocation 是本次开机写到的最高偏移，常为 0
        blk = {}
        for i in range(_stat_int(st, "block.count") or 0):
            cap = _stat_int(st, "block.%d.capacity" % i)
            if cap is not None:
                phys = _stat_int(st, "block.%d.physical" % i)
                blk[st.get("block.%d.name" % i, "")] = (cap, phys if phys is not None else _stat_int(st, "block.%d.allocation" % i))
        info = self._xml_info(name, state, need_blk=not blk)
        vm = {
            "uuid": info["uuid"], "name": name, "title": info["title"], "description": info["description"],
            "state": state, "state_zh": VM_STATE_ZH.get(state, state), "running": running,
            "autostart": name in auto or bool(info["fn_autostart"]), "os": info["os"],
            "vcpus": _stat_int(st, "vcpu.current") or info["vcpus"],
            "mem": None, "mem_max": info["mem_max"], "mem_rss": None, "mem_guest_used": None,
            "cpu": None, "cpu_cores": None, "rd_rate": None, "wr_rate": None, "rx_rate": None, "tx_rate": None,
            "rd_bytes": None, "wr_bytes": None, "rx_bytes": None, "tx_bytes": None, "uptime": None,
            "arch": info["arch"], "machine": info["machine"], "firmware": info["firmware"],
            "agent": info["agent"], "agent_connected": info["agent_connected"],
            "disks": [dict(d) for d in info["disks"]], "nics": [dict(n, ips=[]) for n in info["nics"]],
            "graphics": info["graphics"] if running else [], "ips": [],
        }
        for d in vm["disks"]:
            if d["dev"] in blk:
                d["capacity"], d["allocation"] = blk[d["dev"]]
        if not running:
            return vm
        kib = lambda k: (_stat_int(st, k) * 1024) if _stat_int(st, k) is not None else None
        vm["mem"] = kib("balloon.current") or info["mem_max"]
        vm["mem_max"] = kib("balloon.maximum") or info["mem_max"]
        avail, usable, unused = kib("balloon.available"), kib("balloon.usable"), kib("balloon.unused")
        if avail and (usable is not None or unused is not None):
            vm["mem_guest_used"] = max(0, avail - (usable if usable is not None else unused))
        up, rss = qemu_proc_info(name)
        vm["uptime"], vm["mem_rss"] = up, kib("balloon.rss") or rss
        # IP：先查宿主 ARP 表，查不到再问 guest agent / DHCP 租约
        for n in vm["nics"]:
            n["ips"] = list(arp.get(n["mac"], []))
        if any(n["mac"] and not n["ips"] for n in vm["nics"]):
            extra = self._guest_ips(name, info)
            for n in vm["nics"]:
                n["ips"] += [ip for ip in extra.get(n["mac"], []) if ip not in n["ips"]]
        vm["ips"] = [ip for n in vm["nics"] for ip in n["ips"]]
        # 实时速率：与上次采样的累计计数差分；计数回退（虚拟机重启）时本轮不给速率
        cur = domstats_counters(st)
        if cur is None:
            return vm
        vm["rd_bytes"], vm["wr_bytes"], vm["rx_bytes"], vm["tx_bytes"] = cur[1:]
        nxt[name] = (ts,) + cur
        p = self._prev.get(name)
        if p and 0.5 < ts - p[0] <= self.PREV_MAX_AGE and all(c >= q for c, q in zip(cur, p[1:])):
            dt = ts - p[0]
            cores = (cur[0] - p[1]) / dt / 1e9
            vm["cpu_cores"] = round(cores, 3)
            if vm["vcpus"]:
                vm["cpu"] = round(min(100.0, cores / vm["vcpus"] * 100), 1)
            vm["rd_rate"], vm["wr_rate"], vm["rx_rate"], vm["tx_rate"] = (
                round((c - q) / dt, 1) for c, q in zip(cur[1:], p[2:]))
            vm["rate_window"] = round(dt, 1)
        return vm


def vm_action(uuid, action):
    """对虚拟机执行 start / shutdown（ACPI 关机）/ reboot / suspend / resume / destroy（强制断电）。"""
    if action not in VM_ACTIONS:
        return {"ok": False, "error": "不支持的操作: %s" % action}
    # 只接受 UUID，避免命令注入与参数注入（UUID 不可能以 - 开头）
    if not _VM_UUID_RE.match(uuid or ""):
        return {"ok": False, "error": "非法的虚拟机标识"}
    out, err, rc = run_virsh([action, "--domain", uuid], timeout=60)
    if rc == 0:
        return {"ok": True, "action": action, "uuid": uuid}
    return {"ok": False, "action": action, "uuid": uuid,
            "error": virsh_error_text(err) or (out or "").strip()[-300:] or "virsh 执行失败"}


# ---------------------------------------------------------------------------
# 飞牛内置应用统计（相册 / 影视 / 音乐）
# ---------------------------------------------------------------------------
BUILTIN_APPS = [
    {"id": "photos", "name": "AI 相册", "appid": "trim.photos"},
    {"id": "media", "name": "飞牛影视", "appid": "trim.media"},
    {"id": "music", "name": "飞牛音乐", "appid": "trim.music"},
]


_VOL_MOUNTS_CACHE = {"mounts": [], "ts": 0.0}


def _vol_mounts():
    """当前机器实际存在的存储池挂载点（fnOS 为 /vol1、/vol2…，编号随机器不同）。"""
    cache = _VOL_MOUNTS_CACHE
    now = time.time()
    if cache["ts"] and now - cache["ts"] < 60:
        return list(cache["mounts"])
    vols = []
    try:
        for name in os.listdir("/"):
            m = re.match(r"^vol(\d+)$", name)
            if m and os.path.isdir("/" + name):
                vols.append((int(m.group(1)), "/" + name))
    except OSError:
        pass
    out = [p for _, p in sorted(vols)]
    cache.update({"mounts": out, "ts": now})
    return list(out)


def _app_data_roots():
    """内置应用数据目录候选（不同机型可能在 /usr/local/apps 或各存储池 /volN 下）。"""
    roots = ["/usr/local/apps/@appdata"]
    for v in _vol_mounts():
        roots.append(v + "/@appdata")
    return roots


def _app_data_file(appid, rel):
    """在候选应用数据目录中取真实存在的数据库路径，都不存在时返回首选路径。"""
    roots = _app_data_roots()
    for root in roots:
        p = os.path.join(root, appid, rel)
        if os.path.isfile(p):
            return p
    return os.path.join(roots[0], appid, rel)


def _app_dirs(appid):
    """探测应用数据目录的所有可能位置。"""
    found = []
    for c in _app_data_roots():
        p = os.path.join(c, appid)
        if os.path.isdir(p):
            found.append(p)
    return found


def _builtin_appdirs_sleeping():
    """内置应用（相册/影视/音乐）数据目录是否位于休眠硬盘上。

    周期性目录遍历 / DB COUNT 会唤醒已 STANDBY 的机械硬盘，休眠期间跳过本轮
    统计（用户手动点「更新」按钮时不受此限制）。先按挂载点判定休眠，避免
    isdir 元数据访问本身唤醒硬盘。"""
    for a in BUILTIN_APPS:
        for c in _app_data_roots():
            try:
                if path_on_standby(c + "/" + a["appid"]):
                    return True
            except Exception:
                pass
    return False


def _dir_size_fast(root, secs=4):
    """限时递归统计目录总大小（字节）。"""
    total = 0
    deadline = time.time() + secs
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            if time.time() > deadline:
                break
            for fn in filenames:
                try:
                    total += os.path.getsize(os.path.join(dirpath, fn))
                except Exception:
                    pass
    except Exception:
        pass
    return total


def _find_dbs(root, secs=4):
    """递归查找目录下的 SQLite 数据库文件。"""
    dbs = []
    deadline = time.time() + secs
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            if time.time() > deadline:
                break
            for fn in filenames:
                if fn.endswith((".db", ".sqlite", ".sqlite3")):
                    dbs.append(os.path.join(dirpath, fn))
    except Exception:
        pass
    return dbs


def _media_db_fix_cmd(db_path):
    """生成第三方应用媒体库的 ACL 授权命令（只展示给用户，运行期绝不自动执行）。

    授权需要 root，且第三方应用重启时 chmod 会把 ACL mask 重置，装一次也保不住，
    因此这里只产出提示文案（对应 cmd/_priv_init.sh 4b 里 2026-12-14 的决策）。
    """
    try:
        import pwd
        user = pwd.getpwuid(os.geteuid()).pw_name
    except Exception:
        user = os.environ.get("TRIM_USERNAME") or "fnmonitor"
    d = os.path.dirname(db_path)
    qd = '"%s"' % d.replace('"', '\\"')
    qf = '"%s"' % db_path.replace('"', '\\"')
    # 目录给 rwx：WAL 模式的库只读打开也要在同目录建 -shm；文件给 r--。
    return ("sudo setfacl -m u:%s:rwx,m::rwx %s && "
            "sudo setfacl -m u:%s:r--,m::r-- %s" % (user, qd, user, qf))


def _db_err_kind(msg):
    """把 SQLite 异常归类成 denied（权限）或 error（其它）。"""
    low = (msg or "").lower()
    if any(k in low for k in ("readonly database", "unable to open database",
                              "permission", "access", "authorization", "denied")):
        return "denied"
    return "error"


def _read_app_db_stats(db_path):
    """只读打开 SQLite，自适应统计媒体条目数。

    返回 dict（Issue #65）：count（int|None）/ size / state / error / path。
    state: ok=读到条目 / empty=库在但没匹配到表 / denied=有库但当前用户读不到 /
           missing=库不存在 / error=其它异常。
    原来所有异常都 return None，界面一律显示「未找到可读取的媒体库数据库」，
    把「ACL 被第三方应用 chmod 700 重置掉」误导成「没装库」。
    """
    res = {"count": None, "size": 0, "state": "missing", "error": "", "path": db_path}
    if not os.path.exists(db_path):
        return res
    if not os.access(db_path, os.R_OK):
        res["state"] = "denied"
        res["error"] = "当前用户对数据库文件没有读权限"
        return res
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=5)
    except Exception as e:
        res["state"] = _db_err_kind(str(e))
        res["error"] = str(e)[:200]
        return res
    try:
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = [r[0] for r in cur.fetchall()]
        best = None
        for t in tables:
            tq = t.replace('"', '""')
            try:
                cur.execute('PRAGMA table_info("%s")' % tq)
                cols = [r[1].lower() for r in cur.fetchall()]
            except Exception:
                continue
            has_path = any(c in cols for c in
                           ("path", "file_path", "filename", "file_name", "uri", "src_path", "location", "filepath"))
            has_size = any(c in cols for c in
                           ("size", "file_size", "bytes", "length", "filesize"))
            if not (has_path and has_size):
                continue
            try:
                cur.execute('SELECT COUNT(*) FROM "%s"' % tq)
                cnt = cur.fetchone()[0] or 0
            except Exception:
                continue
            size_col = next((c for c in ("size", "file_size", "bytes", "length", "filesize") if c in cols), None)
            total = 0
            if size_col:
                try:
                    cur.execute('SELECT COALESCE(SUM("%s"),0) FROM "%s"' % (size_col, tq))
                    total = cur.fetchone()[0] or 0
                except Exception:
                    total = 0
            if cnt and (best is None or cnt > best[0]):
                best = (cnt, total)
        if best:
            res.update(count=best[0], size=best[1], state="ok")
        else:
            res["state"] = "empty"
        return res
    except Exception as e:
        res["state"] = _db_err_kind(str(e))
        res["error"] = str(e)[:200]
        # WAL 库只读打开时需要在同目录建 -shm；目录不可写会报
        # "attempt to write a readonly database"，与文件权限无关，补一句说明。
        if res["state"] == "denied":
            try:
                if not os.access(os.path.dirname(db_path), os.W_OK):
                    res["error"] += "（WAL 模式只读打开需要数据库所在目录可写，用于建 -shm 文件）"
            except Exception:
                pass
        return res
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _wmo_text(code):
    """WMO 天气代码 -> 中文描述（含 emoji 图标）。"""
    if code is None:
        return "未知"
    code = int(code)
    if code == 0: return "☀️ 晴"
    if code == 1: return "🌤 大部晴朗"
    if code == 2: return "⛅ 局部多云"
    if code == 3: return "☁️ 阴"
    if code in (45, 48): return "🌫 雾"
    if code in (51, 53, 55): return "🌦 毛毛雨"
    if code in (56, 57): return "🌧 冻雨"
    if code in (61, 63, 65): return "🌧 小雨/中雨/大雨"
    if code in (66, 67): return "🌧 冻雨"
    if code in (71, 73, 75): return "🌨 降雪"
    if code == 77: return "❄️ 雪粒"
    if code in (80, 81, 82): return "🌦 阵雨"
    if code in (85, 86): return "🌨 阵雪"
    if code == 95: return "⛈ 雷暴"
    if code in (96, 99): return "⛈ 雷暴伴冰雹"
    return "🌡 " + str(code)


# wttr.in（WWO）天气代码 -> WMO 代码：前端图标按 WMO 判定，备用源必须换算后才能复用
_WWO_TO_WMO = {
    113: 0, 116: 2, 119: 3, 122: 3, 143: 45, 248: 45, 260: 45,
    176: 61, 293: 61, 296: 61, 299: 63, 302: 63, 305: 65, 308: 65,
    311: 56, 314: 57, 317: 66, 320: 67, 350: 77,
    323: 71, 326: 71, 329: 73, 332: 75, 335: 75, 338: 75,
    368: 85, 371: 86, 374: 77, 377: 77,
    353: 80, 356: 81, 359: 82, 386: 95, 389: 99, 392: 95, 395: 99,
}


def _wx_error_text(err):
    """把网络异常翻成用户看得懂的一句话（原始 ssl/urlopen 报错对用户无意义）。"""
    s = str(err or "").lower()
    if "timed out" in s or "timeout" in s:
        return "连接天气服务超时，请检查 NAS 外网连接"
    if "name or service not known" in s or "getaddrinfo" in s or "name resolution" in s:
        return "天气服务域名解析失败（DNS）"
    if "ssl" in s or "certificate" in s:
        return "天气服务 HTTPS 握手失败"
    if "connection refused" in s or "unreachable" in s:
        return "无法连接天气服务"
    return "天气服务暂时不可用"


def _weather_from_wttr(lat, lon, city):
    """备用源 wttr.in（Open-Meteo 不可达时兜底），输出与主源同口径。"""
    import urllib.request
    import json as _json
    req = urllib.request.Request("https://wttr.in/%.4f,%.4f?format=j1" % (lat, lon),
                                 headers={"User-Agent": "Mozilla/5.0 fnmonitor"})
    data = _json.loads(urllib.request.urlopen(req, timeout=10).read().decode("utf-8", "ignore"))
    cur = ((data or {}).get("current_condition") or [{}])[0]
    temp = cur.get("temp_C")
    if temp is None:
        raise ValueError("wttr.in 无数据")
    try:
        wwo = int(float(cur.get("weatherCode") or 113))
    except Exception:
        wwo = 113
    code = _WWO_TO_WMO.get(wwo, wwo)
    is_day = 1
    try:  # wttr 返回的是观测地本地时间（12 小时制），据此判断昼夜
        hour = time.strptime(str(cur.get("localObsDateTime") or ""), "%Y-%m-%d %I:%M %p").tm_hour
        is_day = 1 if 6 <= hour < 18 else 0
    except Exception:
        pass
    wday = ((data or {}).get("weather") or [{}])[0] or {}
    tmax = wday.get("maxtempC")
    tmin = wday.get("mintempC")
    wind_dir = str(cur.get("winddir16Point") or "")
    wind_kmh = round(float(cur.get("windspeedKmph") or 0), 1)
    return {"ok": True, "city": city or "未知地区",
            "temp": round(float(temp), 1),
            "feels": round(float(cur.get("FeelsLikeC") or temp), 1),
            "humidity": round(float(cur.get("humidity") or 0), 1),
            "wind": wind_kmh,
            "temp_max": round(float(tmax), 1) if tmax not in (None, "") else None,
            "temp_min": round(float(tmin), 1) if tmin not in (None, "") else None,
            "wind_dir": wind_dir, "wind_level": _wind_beaufort(wind_kmh),
            "code": code, "desc": _wmo_text(code), "is_day": is_day}


# 中国天气网天气现象代码 -> WMO 代码（前端按 WMO 画图标）
_CN_TO_WMO = {
    "00": 0, "01": 2, "02": 3, "03": 80, "04": 95, "05": 96, "06": 66,
    "07": 61, "08": 63, "09": 65, "10": 65, "11": 65, "12": 65,
    "13": 85, "14": 71, "15": 73, "16": 75, "17": 75, "18": 45, "19": 66,
    "20": 45, "21": 63, "22": 63, "23": 65, "24": 65, "25": 65,
    "26": 73, "27": 75, "28": 75, "29": 45, "30": 45, "31": 45, "53": 45,
}
_CN_CODE_CACHE = {}


def _get_cn_text(url, timeout=6):
    """中国天气网接口（校验 Referer）；返回体目前是 UTF-8，兼容旧版 GBK。"""
    import urllib.request
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 fnmonitor",
        "Referer": "http://www.weather.com.cn/"})
    raw = urllib.request.urlopen(req, timeout=timeout).read()
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gb18030", "ignore")


def _cn_city_code(city_name):
    """中文城市名 → 中国天气网 101 城市代码（结果缓存）。"""
    import urllib.parse
    q = re.sub(r"[（(].*?[）)]", "", clean_text(city_name or "", 64))  # 去掉「徐州（江苏省）」的省份后缀
    q = re.sub(r"[市省区县]$", "", q).strip()
    if not q:
        raise ValueError("no city name")
    code = _CN_CODE_CACHE.get(q)
    if not code:
        raw = _get_cn_text("http://toy1.weather.com.cn/search?cityname=%s" % urllib.parse.quote(q))
        m = re.search(r'"ref":"(101\d{6})~', raw)
        if not m:
            raise ValueError("no city code")
        code = _CN_CODE_CACHE[q] = m.group(1)
    return code


def _cn_weather(city_name, display):
    """中国天气网实时天气（CMA 数据，国内直连、免费无需 key）。
    city_name 为中文城市名；先查城市代码（结果缓存），再取 sk_2d 实时观测。"""
    import json as _json
    code = _cn_city_code(city_name)
    raw = _get_cn_text("http://d1.weather.com.cn/sk_2d/%s.html" % code)
    i = raw.find("{")
    d = _json.loads(raw[i:].strip().rstrip(";")) if i >= 0 else {}
    if d.get("temp") is None:
        raise ValueError("no data")
    wc = str(d.get("weathercode") or "")
    wmo = _CN_TO_WMO.get(wc[1:], 3)
    desc, txt = _wmo_text(wmo), clean_text(str(d.get("weather") or ""), 16)
    if txt:  # 用站点返回的中文实况（晴/多云/小雨…），图标仍按 WMO 画
        desc = "%s %s" % (desc.split(" ")[0], txt)

    def _num(v):
        m2 = re.search(r"-?\d+(?:\.\d+)?", str(v or ""))
        return float(m2.group(0)) if m2 else 0.0

    return {"ok": True, "city": display,
            "temp": round(_num(d.get("temp")), 1),
            "feels": round(_num(d.get("temp")), 1),   # 该接口无体感温度，用实况温度
            "humidity": round(_num(d.get("SD") or d.get("sd")), 1),
            "wind": round(_num(d.get("wse")), 1),
            "code": wmo, "desc": desc,
            "is_day": 0 if wc[:1] == "n" else 1,
            "_code": code}


def _cn_js_vars(raw):
    """解析中国天气网 weather_index 里的 `var NAME = {...};` 片段。"""
    out = {}
    for m in re.finditer(r"var\s+(\w+)\s*=\s*", raw):
        start = m.end()
        nxt = raw.find(";var ", start)
        seg = raw[start:nxt if nxt > 0 else len(raw)].strip().rstrip(";")
        try:
            out[m.group(1)] = json.loads(seg)
        except Exception:
            pass
    return out


def _wind_level_num(ws):
    """「<3级」/「3-4级」/「1级」→ 3 / «3-4» / 1（无数字返回 None）。"""
    m = re.search(r"\d+(?:\s*-\s*\d+)?", str(ws or ""))
    if not m:
        return None
    s = m.group(0).replace(" ", "")
    return int(s) if "-" not in s else s


_CN_AQI_LEVELS = ((50, "优"), (100, "良"), (150, "轻度污染"), (200, "中度污染"), (300, "重度污染"))


def _cn_aqi_level(aqi):
    """中国 AQI 数值 → 中文等级（与国标 HJ 633-2012 一致）。"""
    a = _safe_float(aqi)
    if a is None:
        return ""
    for lim, name in _CN_AQI_LEVELS:
        if a <= lim:
            return name
    return "严重污染"


def _cn_weather_index(code):
    """中国天气网 weather_index：今日高低温 / 风向风力风速 / AQI / 7 天预报 / 紫外线。
    失败返回 {}（静默降级，不影响实时天气）。"""
    if not code:
        return {}
    try:
        raw = _get_cn_text("http://d1.weather.com.cn/weather_index/%s.html" % code)
    except Exception:
        return {}
    v = _cn_js_vars(raw)
    dz = (v.get("cityDZ") or {}).get("weatherinfo") or {}
    sk = v.get("dataSK") or {}
    zs = (v.get("dataZS") or {}).get("zs") or {}
    out = {}
    tmax, tmin = _safe_float(dz.get("temp")), _safe_float(dz.get("tempn"))
    if tmax is not None:
        out["temp_max"] = tmax
    if tmin is not None:
        out["temp_min"] = tmin
    wd = sk.get("WD") or dz.get("wd") or ""
    if wd:
        out["wind_dir"] = clean_text(wd, 16)
    wl = _wind_level_num(sk.get("WS") or dz.get("ws"))
    if wl is not None:
        out["wind_level"] = wl
    m = re.search(r"-?\d+(?:\.\d+)?", str(sk.get("wse") or ""))
    if m:
        out["wind_speed"] = round(float(m.group(0)), 1)
    aqi = _safe_float(sk.get("aqi"))
    if aqi is not None:
        out["aqi"] = {"aqi": round(aqi), "pm25": _safe_float(sk.get("aqi_pm25")),
                      "pm10": None, "level": _cn_aqi_level(aqi)}
    if zs.get("uv_hint"):
        out["uv"] = {"level": clean_text(zs.get("uv_hint"), 8),
                     "desc": clean_text(zs.get("uv_des_s"), 60)}
    days = (v.get("fc") or {}).get("f") or []
    if days:
        out["daily"] = [{
            "date": clean_text(d.get("fi"), 8),
            "label": clean_text(d.get("fj"), 8),
            "code": _CN_TO_WMO.get(str(d.get("fa") or ""), 3),
            "tmax": _safe_float(d.get("fc")),
            "tmin": _safe_float(d.get("fd")),
            "precip": None,
            "wind_dir": clean_text(d.get("fe"), 8),
            "wind_level": _wind_level_num(d.get("fg")),
        } for d in days[:7]]
        # 卡片高低温取 7 天首日，与列表口径一致（cityDZ 可能落后于 fc 更新）
        d0 = (out.get("daily") or [{}])[0]
        if d0.get("tmax") is not None:
            out["temp_max"] = d0["tmax"]
        if d0.get("tmin") is not None:
            out["temp_min"] = d0["tmin"]
    return out


def _wttr_hourly(lat, lon):
    """未来 24 小时（wttr.in，3 小时粒度；中国天气网无免费逐小时接口）。
    失败返回 None。"""
    import urllib.request
    try:
        req = urllib.request.Request("https://wttr.in/%.4f,%.4f?format=j1" % (lat, lon),
                                     headers={"User-Agent": "Mozilla/5.0 fnmonitor"})
        data = json.loads(urllib.request.urlopen(req, timeout=8).read().decode("utf-8", "ignore"))
    except Exception:
        return None
    hrs = []
    for day in (data.get("weather") or [])[:2]:
        for h in day.get("hourly") or []:
            tm = str(h.get("time") or "0").zfill(4)
            try:
                wwo = int(float(h.get("weatherCode") or 113))
            except Exception:
                wwo = 113
            hrs.append({"time": tm[:2] + ":00",
                        "temp": _safe_float(h.get("tempC")),
                        "pop": _safe_float(h.get("chanceofrain")),
                        "code": _WWO_TO_WMO.get(wwo, 3 if wwo > 100 else wwo)})
            if len(hrs) >= 24:
                return hrs
    return hrs or None


# 内置中国行政区划坐标库（省/市/县三级 3200+，来源阿里 DataV GeoAtlas，与 QWeather 同源）。
# Open-Meteo 地理编码基于 GeoNames，中国城市中文覆盖差（搜不到/错配同名地点），国内名称一律本地检索。
_CN_CITIES = None


def _cn_city_lookup(name):
    """本地检索中国城市坐标库，条目 [名称, 省份, 纬度, 经度]。
    匹配优先级：名称精确 > 名称前缀 > 名称包含（与 QWeather 一致，数据按省→市→县排序）。
    命中返回 (纬度, 经度, 显示名)，未命中返回 None。"""
    global _CN_CITIES
    if _CN_CITIES is None:
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "cities_cn.json"),
                      "r", encoding="utf-8") as f:
                _CN_CITIES = json.load(f)
        except Exception:
            _CN_CITIES = []
    q = (name or "").strip()
    if not q or not _CN_CITIES:
        return None
    for stage in (0, 1, 2):  # 0=精确 1=前缀 2=包含
        for it in _CN_CITIES:
            nm, prov = it[0], it[1]
            if (stage == 0 and nm == q) or (stage == 1 and nm.startswith(q)) or \
               (stage == 2 and q in nm):
                disp = nm if (not prov or prov == nm) else "%s（%s）" % (nm, prov)
                return (float(it[2]), float(it[3]), disp)
    return None


# 风向角度 → 16 方位中文
_WIND_DIRS_16 = ["北", "东北偏北", "东北", "东北偏东", "东", "东南偏东", "东南", "东南偏南",
                 "南", "西南偏南", "西南", "西南偏西", "西", "西北偏西", "西北", "西北偏北"]


def _safe_float(v):
    try:
        if v is None:
            return None
        f = float(v)
        return round(f, 1) if math.isfinite(f) else None
    except Exception:
        return None


def _wind_dir_text(deg):
    try:
        d = float(deg) % 360
    except Exception:
        return ""
    return _WIND_DIRS_16[int((d + 11.25) / 22.5) % 16]


def _wind_beaufort(kmh):
    """风速 km/h → 蒲福风级（0–12）。"""
    try:
        v = float(kmh)
    except Exception:
        return None
    for i, l in enumerate((1, 6, 12, 20, 29, 39, 50, 62, 75, 89, 103, 118)):
        if v < l:
            return i
    return 12


def _aqi_level(aqi):
    """european_aqi → 中文等级。"""
    try:
        a = float(aqi)
    except Exception:
        return ""
    if a <= 20:
        return "优"
    if a <= 40:
        return "良"
    if a <= 60:
        return "中"
    if a <= 80:
        return "较差"
    if a <= 100:
        return "差"
    return "极差"


def _open_meteo_ext(lat, lon):
    """Open-Meteo 扩展数据：当天高低温 / 风向 / 7 天预报 / 逐小时 / 紫外线。
    失败返回 {}（静默降级，不影响实时天气）。"""
    import urllib.request
    import json as _json
    try:
        url = ("https://api.open-meteo.com/v1/forecast?latitude=%.4f&longitude=%.4f"
               "&current=temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,"
               "wind_speed_10m,wind_direction_10m,is_day"
               "&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,"
               "wind_direction_10m_dominant,uv_index_max"
               "&hourly=temperature_2m,precipitation_probability,weather_code"
               "&forecast_days=7&timezone=auto") % (lat, lon)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 fnmonitor"})
        data = _json.loads(urllib.request.urlopen(req, timeout=6).read().decode("utf-8", "ignore"))
    except Exception:
        return {}
    cur = data.get("current", {}) or {}
    daily = data.get("daily", {}) or {}
    hourly = data.get("hourly", {}) or {}
    out = {}
    t = cur.get("temperature_2m")
    if t is not None:
        out["temp"] = round(float(t), 1)
        out["feels"] = round(float(cur.get("apparent_temperature") or t), 1)
        out["humidity"] = round(float(cur.get("relative_humidity_2m") or 0), 1)
        out["wind"] = round(float(cur.get("wind_speed_10m") or 0), 1)
        out["code"] = cur.get("weather_code")
        out["is_day"] = cur.get("is_day")
    wd = cur.get("wind_direction_10m")
    if wd is not None:
        out["wind_dir"] = _wind_dir_text(wd)
        out["wind_level"] = _wind_beaufort(out.get("wind"))
    dmax = daily.get("temperature_2m_max") or []
    dmin = daily.get("temperature_2m_min") or []
    if dmax and dmax[0] is not None:
        out["temp_max"] = round(float(dmax[0]), 1)
    if dmin and dmin[0] is not None:
        out["temp_min"] = round(float(dmin[0]), 1)
    uv = daily.get("uv_index_max") or []
    if uv and uv[0] is not None:
        out["uv"] = round(float(uv[0]), 1)
    times = daily.get("time") or []
    if times:
        days = []
        dcodes = daily.get("weather_code") or []
        dprec = daily.get("precipitation_sum") or []
        ddirs = daily.get("wind_direction_10m_dominant") or []
        for i in range(min(7, len(times))):
            days.append({
                "date": times[i],
                "code": dcodes[i] if i < len(dcodes) else None,
                "tmax": _safe_float(dmax[i]) if i < len(dmax) else None,
                "tmin": _safe_float(dmin[i]) if i < len(dmin) else None,
                "precip": _safe_float(dprec[i]) if i < len(dprec) else None,
                "wind_dir": _wind_dir_text(ddirs[i]) if i < len(ddirs) and ddirs[i] is not None else "",
            })
        out["daily"] = days
    htimes = hourly.get("time") or []
    if htimes:
        import datetime as _dt
        today = _dt.date.today().isoformat()
        htemps = hourly.get("temperature_2m") or []
        hpops = hourly.get("precipitation_probability") or []
        hcodes = hourly.get("weather_code") or []
        hrs = []
        for i, t in enumerate(htimes):
            if not str(t).startswith(today):
                continue
            hrs.append({
                "time": str(t)[11:16],
                "temp": _safe_float(htemps[i]) if i < len(htemps) else None,
                "pop": _safe_float(hpops[i]) if i < len(hpops) else None,
                "code": hcodes[i] if i < len(hcodes) else None,
            })
            if len(hrs) >= 24:
                break
        out["hourly"] = hrs
    return out


def _fetch_aqi(lat, lon):
    """Open-Meteo 空气质量（pm2.5 / pm10 / european_aqi）。失败返回 None。"""
    import urllib.request
    import json as _json
    try:
        url = ("https://air-quality-api.open-meteo.com/v1/air-quality?latitude=%.4f&longitude=%.4f"
               "&current=pm2_5,pm10,european_aqi&timezone=auto") % (lat, lon)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 fnmonitor"})
        data = _json.loads(urllib.request.urlopen(req, timeout=5).read().decode("utf-8", "ignore"))
        cur = data.get("current", {}) or {}
        pm25, pm10, aqi = cur.get("pm2_5"), cur.get("pm10"), cur.get("european_aqi")
        if pm25 is None and pm10 is None and aqi is None:
            return None
        return {"pm25": _safe_float(pm25), "pm10": _safe_float(pm10),
                "aqi": round(float(aqi)) if aqi is not None else None,
                "level": _aqi_level(aqi)}
    except Exception:
        return None


def fetch_weather(city_override=None):
    """获取实时天气（免费无需 key）。city_override 支持：空=公网IP自动定位；
    "城市名"（如 徐州 / Beijing）= 先查内置中国城市库，未命中走 Open-Meteo 地理编码；
    "lat,lon"（如 34.26,117.18）= 直接指定坐标。
    数据源按序尝试：中国天气网（国内）→ Open-Meteo → wttr.in。
    返回 {"ok":True,...} 或 {"ok":False,"error":...}。需外网访问，失败自动降级。"""
    import urllib.request
    import urllib.parse
    import json as _json

    def _get(url, timeout=8):
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 fnmonitor"})
        return _json.loads(urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "ignore"))

    try:
        # ---- 定位：自定义位置 优先 ----
        lat = lon = None
        city = ""
        override = clean_text(city_override or "", 64)
        if override:
            if "," in override:
                # 坐标模式：只接受「纬度,经度」两段数字，显示名为规范化后的坐标串
                # （绝不回显原始输入，防止存储型 XSS）
                ll = parse_coords(override)
                if not ll:
                    return {"ok": False, "error": "坐标格式应为 纬度,经度（如 34.26,117.18）"}
                lat, lon = ll
                city = "%.4f,%.4f" % (lat, lon)
            else:
                # 城市名 → 内置中国城市库本地检索（准确，秒出）；未命中再走 Open-Meteo（国际/拼音）
                hit = _cn_city_lookup(override)
                if hit:
                    lat, lon, city = hit
                else:
                    try:
                        geo = _get("https://geocoding-api.open-meteo.com/v1/search?name=%s&count=1&language=zh"
                                   % urllib.parse.quote(override), timeout=8)
                        rs = (geo or {}).get("results") or []
                        if rs:
                            lat, lon = float(rs[0]["latitude"]), float(rs[0]["longitude"])
                            city = clean_text(rs[0].get("name") or override, 64)
                    except Exception:
                        pass
                if lat is None:
                    return {"ok": False, "error": "未找到城市「%s」，可改用 纬度,经度 格式" % override}
        else:
            # 公网 IP 定位：优先 HTTPS 的 ipwho.is；失败再回退 ip-api.com（免费版仅支持
            # 明文 HTTP，返回的地名一律经 clean_text 净化后才使用）
            try:
                loc = _get("https://ipwho.is/?lang=zh-CN&fields=success,latitude,longitude,city,region,country",
                           timeout=6)
                if loc and loc.get("success") is not False and loc.get("latitude") is not None \
                        and loc.get("longitude") is not None:
                    lat, lon = float(loc["latitude"]), float(loc["longitude"])
                    city = loc.get("city") or loc.get("region") or loc.get("country") or ""
            except Exception:
                pass
            if lat is None:
                try:
                    loc = _get("http://ip-api.com/json/?lang=zh-CN&fields=lat,lon,city,regionName,country", timeout=6)
                    if loc and loc.get("lat") is not None and loc.get("lon") is not None:
                        lat, lon = float(loc["lat"]), float(loc["lon"])
                        city = loc.get("city") or loc.get("regionName") or loc.get("country") or ""
                except Exception:
                    pass
            if lat is not None and not parse_coords("%s,%s" % (lat, lon)):
                lat = lon = None
            city = clean_text(city, 64) or "未知地区"
            if lat is None:
                return {"ok": False, "error": "无法定位当前网络位置"}
        # ---- 当前天气：中国天气网为主（国内直连），Open-Meteo / wttr.in 仅兜底 ----
        disp_city = clean_text(city or override, 64) or "未知地区"
        err = None
        result = None
        if re.search(r"[\u4e00-\u9fff]", city or ""):
            try:
                result = _cn_weather(city, disp_city)
            except Exception as e:
                err = e
        if result and result.get("ok"):
            # 中国天气网 weather_index 补：高低温 / 风向风力风速 / AQI / 7 天 / 紫外线
            code101 = result.pop("_code", None)
            ext = _cn_weather_index(code101)
            for k in ("temp_max", "temp_min", "wind_dir", "wind_level", "wind_speed", "uv", "daily", "aqi"):
                if ext.get(k) is not None:
                    result[k] = ext[k]
            if result.get("aqi") is None:
                result["aqi"] = _fetch_aqi(lat, lon)
            hrs = _wttr_hourly(lat, lon)
            if hrs:
                result["hourly"] = hrs
            return result
        # 非中文城市 / 中国天气网失败：Open-Meteo 实时
        ext = _open_meteo_ext(lat, lon)
        if ext.get("temp") is not None:
            return {"ok": True, "city": disp_city,
                    "temp": ext["temp"], "feels": ext.get("feels") or ext["temp"],
                    "humidity": ext.get("humidity"), "wind": ext.get("wind"),
                    "code": ext.get("code"), "desc": _wmo_text(ext.get("code")),
                    "is_day": ext.get("is_day"),
                    "temp_max": ext.get("temp_max"), "temp_min": ext.get("temp_min"),
                    "wind_dir": ext.get("wind_dir"), "wind_level": ext.get("wind_level"),
                    "daily": ext.get("daily"), "hourly": ext.get("hourly"),
                    "uv": ext.get("uv"), "aqi": _fetch_aqi(lat, lon)}
        # wttr.in 兜底（仅实时 + 高低温）
        try:
            return _weather_from_wttr(lat, lon, disp_city)
        except Exception:
            pass
        return {"ok": False, "error": _wx_error_text(err)}
    except Exception as e:
        return {"ok": False, "error": _wx_error_text(e)}


def collect_app_stats():
    """采集相册 / 影视 / 音乐三个内置应用的安装与统计信息。"""
    apps = []
    deadline = time.time() + 25  # 总时限，避免阻塞采集线程
    for a in BUILTIN_APPS:
        if time.time() > deadline:
            break
        item = {"id": a["id"], "name": a["name"], "appid": a["appid"],
                "installed": False, "data_size": 0,
                "media_count": None, "media_size": 0, "note": "",
                "media_state": "", "media_error": "", "media_db": "", "media_fix": ""}
        dirs = _app_dirs(a["appid"])
        if not dirs:
            apps.append(item)
            continue
        item["installed"] = True
        item["data_size"] = sum(_dir_size_fast(d, secs=max(1, min(4, int(deadline - time.time())))) for d in dirs)
        # 只读数据库统计媒体条目（相册 photo.db、影视 / 音乐库）
        # 某个候选库读不到（权限）时继续试其它候选，全部失败后再按 state 给提示。
        denied, empty = None, None
        for d in dirs:
            if time.time() > deadline:
                break
            for dbp in _find_dbs(d, secs=max(1, min(4, int(deadline - time.time())))):
                if time.time() > deadline:
                    break
                st = _read_app_db_stats(dbp)
                if st["state"] == "ok" and st["count"]:
                    item["media_count"] = st["count"]
                    item["media_size"] = st["size"]
                    item["media_state"] = "ok"
                    item["media_db"] = dbp
                    item["note"] = os.path.basename(os.path.dirname(dbp)) or os.path.basename(dbp)
                    break
                if st["state"] == "denied" and denied is None:
                    denied = st
                elif st["state"] == "empty" and empty is None:
                    empty = st
            if item["media_count"]:
                break
        if item["media_count"] is None and denied is not None:
            # 有库但读不到：与「没找到库」必须分开提示，否则用户会以为影视没装（Issue #65）
            item["media_state"] = "denied"
            item["media_db"] = denied["path"]
            item["media_error"] = denied["error"]
            item["media_fix"] = _media_db_fix_cmd(denied["path"])
        elif item["media_count"] is None and empty is not None:
            item["media_state"] = "empty"
            item["media_db"] = empty["path"]
        apps.append(item)
    return apps


# ---------------------------------------------------------------------------
# 功能模块检测
# ---------------------------------------------------------------------------
MODULES = [
    # 文件共享
    {"id": "smb", "name": "文件共享 (SMB)", "cat": "文件共享", "units": ["smbd", "nmbd", "samba"], "procs": ["smbd", "nmbd"], "containers": []},
    {"id": "nfs", "name": "文件共享 (NFS)", "cat": "文件共享", "units": ["nfs-server", "nfs-kernel-server"], "procs": ["nfsd"], "containers": []},
    {"id": "ftp", "name": "FTP 服务", "cat": "文件共享", "units": ["vsftpd", "proftpd"], "procs": ["vsftpd", "proftpd"], "containers": []},
    # 系统服务
    {"id": "docker", "name": "Docker 服务", "cat": "系统服务", "units": ["docker"], "procs": ["dockerd"], "containers": []},
    {"id": "ssh", "name": "SSH 远程", "cat": "系统服务", "units": ["ssh", "sshd"], "procs": ["sshd"], "containers": []},
    {"id": "cron", "name": "定时任务", "cat": "系统服务", "units": ["cron", "crond"], "procs": ["cron", "crond"], "containers": []},
    {"id": "nginx", "name": "Web 服务 (Nginx)", "cat": "系统服务", "units": ["nginx"], "procs": ["nginx"], "containers": []},
    {"id": "smartd", "name": "磁盘健康 (SMART)", "cat": "系统服务", "units": ["smartd"], "procs": ["smartd"], "containers": []},
    {"id": "ups", "name": "UPS 电源", "cat": "系统服务", "units": ["apcupsd", "nut-server"], "procs": ["apcupsd", "upsd"], "containers": []},
    {"id": "kvm", "name": "虚拟机 (KVM)", "cat": "系统服务", "units": ["libvirtd"], "procs": ["libvirtd"], "containers": []},
    {"id": "log", "name": "系统日志", "cat": "系统服务", "units": ["rsyslog", "syslog-ng"], "procs": ["rsyslogd", "syslog-ng"], "containers": []},
    # 飞牛内置应用（通过应用中心安装目录 / systemd 单元 / 进程 / 容器识别）
    {"id": "fn_movie", "name": "飞牛影视", "cat": "内置应用",
     "appdirs": ["/usr/local/apps/@appcenter/trim.media"],
     "units": ["trim-media", "trim.media", "fn-media", "fnos-media"], "procs": [],
     "containers": ["movie", "fn_movie", "fnmovie", "fn-movie", "fnos-movie", "fn_movie_1"]},
    {"id": "fn_photo", "name": "AI 相册", "cat": "内置应用",
     "appdirs": ["/usr/local/apps/@appcenter/trim.photos"],
     "units": ["trim-photos", "trim.photos", "fn-photos", "fnos-photos"], "procs": [],
     "containers": ["photo", "fn_photo", "fnphoto", "fn-photo", "fnos-photo", "photos", "fn_photo_1"]},
    {"id": "fn_music", "name": "飞牛音乐", "cat": "内置应用",
     "appdirs": ["/usr/local/apps/@appcenter/trim.music"],
     "units": ["trim-music", "trim.music", "fn-music", "fnos-music"], "procs": ["music", "trim.music"],
     "containers": ["music", "trim-music", "trim_music", "trim.music", "fn_music", "fnmusic", "fn-music", "fnos-music", "nas-music"]},
    {"id": "fn_download", "name": "下载中心", "cat": "内置应用",
     "appdirs": ["/usr/local/apps/@appcenter/trim.download"],
     "units": ["trim-download", "trim.download", "fn-download", "fnos-download"],
     "procs": ["aria2c", "transmission-daemon", "qbittorrent-nox"],
     "containers": ["download", "fn_download", "fndownload", "fnos-download", "aria2", "transmission", "qbittorrent"]},
    # 常用媒体应用
    {"id": "jellyfin", "name": "Jellyfin 影音", "cat": "媒体应用", "units": [], "procs": ["jellyfin"], "containers": ["jellyfin"]},
    {"id": "emby", "name": "Emby 影音", "cat": "媒体应用", "units": [], "procs": ["emby"], "containers": ["emby"]},
    {"id": "plex", "name": "Plex 影音", "cat": "媒体应用", "units": [], "procs": ["plex"], "containers": ["plex"]},
    # 常用工具
    {"id": "alist", "name": "Alist 网盘挂载", "cat": "工具应用", "units": [], "procs": ["alist"], "containers": ["alist"]},
    {"id": "portainer", "name": "Portainer 管理", "cat": "工具应用", "units": [], "procs": ["portainer"], "containers": ["portainer"]},
    {"id": "frp", "name": "内网穿透 (FRP)", "cat": "网络工具", "units": [], "procs": ["frpc", "frps"], "containers": []},
    {"id": "tailscale", "name": "Tailscale 组网", "cat": "网络工具", "units": [], "procs": ["tailscaled"], "containers": []},
    {"id": "cpolar", "name": "CPolar 内网穿透", "cat": "网络工具", "units": [], "procs": ["cpolar"], "containers": []},
]


def _installed_units():
    """获取本机所有已安装的 systemd 单元名集合（形如 xxx.service）。"""
    units = set()
    out, rc = run_cmd(["systemctl", "list-unit-files", "--no-legend", "--no-pager"], timeout=10)
    if rc == 0:
        for line in out.splitlines():
            parts = line.split()
            if parts:
                units.add(parts[0])
    return units


def _bin_exists(name):
    """检查常见 PATH 下是否存在可执行文件。"""
    for d in ("/usr/bin", "/usr/sbin", "/bin", "/sbin", "/usr/local/bin", "/usr/local/sbin"):
        if os.path.isfile(os.path.join(d, name)):
            return True
    return False


def _docker_images():
    """获取本机已拉取的 Docker 镜像仓库名集合。"""
    imgs = set()
    out, rc = run_cmd(["docker", "images", "--format", "{{.Repository}}"], timeout=15)
    if rc == 0:
        for line in out.splitlines():
            repo = line.strip().lower()
            if repo:
                imgs.add(repo)
                if "/" in repo:
                    imgs.add(repo.split("/")[-1])
    return imgs


def _module_installed(m, units, imgs):
    """判断模块是否已安装：应用中心目录 / systemd 单元 / 二进制 / 容器镜像，任一命中即视为已安装。"""
    for d in m.get("appdirs", []):
        if os.path.isdir(d):
            return True
        if "@appcenter/" in d:
            # 同一应用可能装在其它存储池或其它安装根目录下
            rel = d.split("@appcenter/", 1)[1]
            for root in _appcenter_roots():
                if os.path.isdir(os.path.join(root, rel)):
                    return True
    for u in m.get("units", []):
        if u + ".service" in units or u in units:
            return True
    for p in m.get("procs", []):
        if _bin_exists(p):
            return True
    for c in m.get("containers", []):
        if c.lower() in imgs:
            return True
    return False


def _real_display_name(appdir, appid, mf_name):
    """manifest 的 display_name 可能是 ${common.display_name} 等模板占位符，
    从应用目录的配置文件（config/resource / conf/config.json 等）提取真实显示名。
    提取失败则回退到 manifest 里已有的非占位符名字或应用 ID。"""
    if mf_name and "${" not in mf_name and "common." not in mf_name and mf_name.strip():
        return mf_name
    # 候选配置文件（相对应用目录）
    rels = [
        "config/resource", "config/resource.json", "config/privilege",
        "resource/config", "resource/config.json", "resource/app.json",
        "etc/config.json", "etc/config", "etc/app.json",
        "var/config.json", "meta/config.json",
        "conf/config.json", "config.json", "app.json",
    ]
    # 优先 display 类字段，其次 name 类
    pats = [
        r'"(display_name|displayName|app_name|appName)"\s*[=:]\s*"([^"]+)"',
        r'"(name|title|label)"\s*[=:]\s*"([^"]+)"',
        r'"(display_name|displayName|app_name|appName)"\s*[=:]\s*([A-Za-z0-9_\-]+)',
    ]
    for rel in rels:
        p = os.path.join(appdir, rel)
        if not os.path.isfile(p):
            continue
        txt = read_text(p)
        for pat in pats:
            mm = re.search(pat, txt)
            if not mm:
                continue
            v = mm.group(2).strip()
            if v and "${" not in v and "common." not in v and len(v) < 64:
                return v
    return appid


_APP_PORTS_CACHE = {"ts": 0.0, "data": None}
_APP_PORTS_TTL = 20.0


def _appcenter_roots():
    """应用中心安装根目录（编号与安装位置随机器不同，不能写死 /vol1）。"""
    out = [v + "/@appcenter" for v in _vol_mounts()]
    out.extend(["/usr/local/apps/@appcenter", "/usr/trim/apps",
                "/var/apps", "/var/lib/fnos/apps"])
    return out


def _scan_app_center_ports():
    """扫描应用中心每个已安装应用 manifest 中的配置端口与显示名。返回 {appid: {name, port}}。

    飞牛应用中心（含应用商店安装的第三方应用）实际安装在 /vol1/@appcenter/{appid}/，
    部分系统 FPK 应用在 /usr/local/apps/@appcenter，兼容多候选目录；端口字段兼容
    service_port / web_port / http_port / port。
    """
    m = {}
    for apps_dir in _appcenter_roots():
        if not os.path.isdir(apps_dir):
            continue
        try:
            names = sorted(os.listdir(apps_dir))
        except Exception:
            continue
        for name in names:
            if name.startswith(".") or name in m:
                continue
            mf = os.path.join(apps_dir, name, "manifest")
            if not os.path.isfile(mf):
                continue
            port = ""
            dname = name
            for line in read_text(mf).splitlines():
                s = line.strip()
                if "=" not in s:
                    continue
                key, _, val = s.partition("=")
                key = key.strip().lower()
                val = val.strip().strip('"').strip("'")
                if not port and key in ("service_port", "web_port", "http_port", "port"):
                    port = val
                elif key == "display_name":
                    dname = val or dname
            if not port:
                # 兜底：从 app/ui/config 的 ".port" 字段提取
                ucfg = os.path.join(apps_dir, name, "app", "ui", "config")
                if os.path.isfile(ucfg):
                    for uline in read_text(ucfg).splitlines():
                        um = re.search(r'"\.port"\s*:\s*"?(\d+)', uline)
                        if um:
                            port = um.group(1)
                            break
            m[name] = {"name": _real_display_name(os.path.join(apps_dir, name), name, dname),
                       "port": port, "configured_port": port}
    return m


def _proc_text(pid):
    """读取进程归属判定用文本（cmdline / cgroup / exe / cwd）。纯 /proc 读取，
    不触碰数据盘内容，不会唤醒休眠硬盘。失败返回空串。"""
    parts = []
    base = "/proc/" + str(pid)
    try:
        raw = read_text(base + "/cmdline").replace("\x00", " ")
        parts.append(raw)
    except Exception:
        pass
    try:
        parts.append(read_text(base + "/cgroup"))
    except Exception:
        pass
    for link in ("exe", "cwd"):
        try:
            parts.append(os.readlink(base + "/" + link))
        except Exception:
            pass
    return " ".join(parts)


def _app_runtime_ports(appids):
    """通过 ss 监听端口 + /proc 进程归属，确定各应用当前真实监听的端口。

    manifest 里的 service_port 只是安装默认值，应用允许用户改端口（如下载应用
    Aellus 默认 8000、实际运行在 8899）；按进程 cmdline / exe / cwd / cgroup
    中是否引用 @appcenter/@appdata/{appid} 判定归属，再用 PID 反查 ss 监听端口。
    返回 {appid: [port, ...]}。只读 /proc，不访问应用数据，不唤醒休眠硬盘。"""
    if not is_linux() or not appids:
        return {}
    listeners = _ss_listeners()
    pid_ports = {}
    for l in listeners:
        if l.get("pid"):
            pid_ports.setdefault(str(l["pid"]), set()).add(int(l["port"]))
    if not pid_ports:
        return {}
    result = {}
    pats = {}
    for appid in appids:
        esc = re.escape(appid)
        # 形如 /vol1/@appcenter/aellus/…、/vol1/@appdata/aellus/…、@appcenter/aellus 结尾
        pats[appid] = re.compile(
            r"(?:@appcenter|@appdata|/apps|appcenter|appdata)[/\\]" + esc + r"(?:[/\\]|[\s\x00]|$)",
            re.IGNORECASE)
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except Exception:
        return result
    for pid in pids:
        if pid not in pid_ports:
            continue
        blob = _proc_text(pid)
        if not blob:
            continue
        for appid, pat in pats.items():
            if pat.search(blob):
                result.setdefault(appid, set()).update(pid_ports[pid])
    return {k: sorted(v) for k, v in result.items()}


def _app_center_ports(force=False):
    """应用中心端口（manifest 默认端口 + 运行时实际监听端口交叉校验），20 秒缓存。

    优先采用应用进程当前真实监听的端口；manifest 配置端口确实在监听时沿用之；
    两者不一致时把配置端口留在 default_port 字段，由前端标注「实际/默认」。"""
    now = time.time()
    if not force and _APP_PORTS_CACHE["data"] is not None \
            and now - _APP_PORTS_CACHE["ts"] <= _APP_PORTS_TTL:
        return {k: dict(v) for k, v in _APP_PORTS_CACHE["data"].items()}
    m = _scan_app_center_ports()
    try:
        runtime = _app_runtime_ports(set(m.keys()))
    except Exception:
        runtime = {}
    for appid, info in m.items():
        actual = runtime.get(appid) or []
        cfg = str(info.get("configured_port") or "").strip()
        cfg_ports = []
        for part in re.split(r"[,\s]+", cfg):
            try:
                cfg_ports.append(int(part))
            except Exception:
                pass
        if actual:
            info["runtime_ports"] = ",".join(str(p) for p in actual)
            if cfg_ports and all(p in actual for p in cfg_ports):
                info["port"] = ",".join(str(p) for p in cfg_ports)
            else:
                info["default_port"] = cfg
                info["port"] = ",".join(str(p) for p in actual)
    _APP_PORTS_CACHE["data"] = m
    _APP_PORTS_CACHE["ts"] = now
    return {k: dict(v) for k, v in m.items()}


def _ss_process_ports():
    """ss 监听端口解析为 进程名 -> 监听端口列表（用于功能模块端口标注，复用共享缓存）。"""
    pmap = {}
    for l in _ss_listeners():
        if not l.get("process"):
            continue
        pmap.setdefault(l["process"].lower(), []).append(
            {"port": int(l["port"]), "pid": str(l["pid"])})
    return pmap


def collect_modules(docker_result=None):
    # 收集当前进程名（一次）
    procs = set()
    if is_linux():
        out, _ = run_cmd(["ps", "-eo", "comm="], timeout=10)
        for p in out.splitlines():
            name = p.strip().lower()
            if name:
                procs.add(name)
    # 收集容器名（一次）
    cnames = set()
    docker_ok = bool(docker_result and docker_result.get("available"))
    if docker_ok:
        for c in docker_result.get("containers", []):
            cnames.add(c["name"].lower())

    units = _installed_units()
    imgs = _docker_images() if docker_ok else set()
    app_ports = _app_center_ports()
    ss_ports = _ss_process_ports()

    # 批量取所有 units 的运行状态：原来对每个已安装模块逐个 fork `systemctl is-active`
    # （每个 5s 超时），模块多时一屏要几秒。合并成一次 `systemctl show u1 u2 ...`
    # 读取 ActiveState= 属性，一次子进程拿到全部状态。
    all_units = []
    for m in MODULES:
        all_units.extend(m.get("units", []))
    unit_active_cache = {}
    if is_linux() and all_units:
        try:
            out, _rc = run_cmd(
                ["systemctl", "show"] + all_units + ["--property=Id,ActiveState", "--no-pager"],
                timeout=8,
            )
            cur_unit = ""
            for line in (out or "").splitlines():
                line = line.strip()
                if line.startswith("Id="):
                    cur_unit = line.split("=", 1)[1].strip()
                elif line.startswith("ActiveState=") and cur_unit:
                    state = line.split("=", 1)[1].strip()
                    unit_active_cache[cur_unit] = (state == "active")
                    cur_unit = ""
            # 查询里出现过但 show 没解析到的 unit，默认 False（未安装/未运行）
            for u in all_units:
                unit_active_cache.setdefault(u, False)
        except Exception:
            pass

    modules = []
    for m in MODULES:
        installed = _module_installed(m, units, imgs)
        running = False
        method = ""
        if installed:
            for u in m.get("units", []):
                if not is_linux():
                    continue
                if unit_active_cache.get(u) is True:
                    running = True
                    method = "systemd:%s" % u
                    break
            if not running:
                for p in m.get("procs", []):
                    pl = p.lower()
                    if pl in procs or any(pl in x for x in procs):
                        running = True
                        method = "进程:%s" % p
                        break
            if not running:
                for c in m.get("containers", []):
                    cl = c.lower()
                    if cl in cnames or any(cl in x for x in cnames):
                        running = True
                        method = "容器:%s" % c
                        break
        # 端口 / 访问信息（实用化）：飞牛应用读 manifest，系统服务按进程名匹配 ss
        port = ""
        web = False
        proc_hint = ""
        if installed:
            for d in m.get("appdirs", []):
                appid = d.rstrip("/").split("/")[-1]
                if appid in app_ports and app_ports[appid]["port"]:
                    port = app_ports[appid]["port"]
                    web = True
                    break
            if not port:
                procs_hit = [p for p in m.get("procs", []) if p.lower() in procs]
                if procs_hit:
                    proc_hint = procs_hit[0]
                    hits = ss_ports.get(procs_hit[0].lower(), [])
                    if hits:
                        port = ",".join(str(x["port"]) for x in hits[:5])
                        # 常见 Web 服务端口视为有 Web 入口
                        web = any(x["port"] in (80, 443, 8080, 8443, 5000, 3000, 9000) for x in hits)
        modules.append({
            "id": m["id"], "name": m["name"], "category": m["cat"],
            "installed": installed, "running": running, "method": method,
            "port": port, "web": web, "proc": proc_hint,
        })
    # 按分类分组排序
    cat_order = ["文件共享", "系统服务", "内置应用", "媒体应用", "工具应用", "网络工具"]
    modules.sort(key=lambda x: (cat_order.index(x["category"]) if x["category"] in cat_order else 99, x["name"]))
    return modules


# ---------------------------------------------------------------------------
# 历史存储（SQLite）
# ---------------------------------------------------------------------------
class History:
    def __init__(self, db_path):
        self.db_path = db_path
        # 数据盘休眠期间读记忆（key -> 上次活跃时读到的行），避免前端面板轮询
        # 触发的 SELECT 把已 STANDBY 的机械硬盘唤醒
        self._read_memo = {}
        self._memo_lock = threading.Lock()
        # 历史库健康状态（issue #61）：None=未探测 / True=可读写 / False=异常。
        # 前端据此在 hero issues 里提示「历史数据库不可写」，避免用户看到
        # 曲线只剩一个点还完全无感。
        self._health_ok = None
        self._health_msg = ""
        self._init()

    def health_dict(self):
        """snapshot 暴露给前端的健康状态（issue #61）。"""
        return {"ok": bool(self._health_ok), "msg": self._health_msg}

    def _mark_ok(self):
        self._health_ok = True
        self._health_msg = ""

    def _mark_bad(self, msg):
        # 只保留最新一条原因，避免反复刷新把有用信息刷掉
        if self._health_ok is not False or msg != self._health_msg:
            self._health_ok = False
            self._health_msg = str(msg or "")[:200]

    def _self_heal_wal_sidecars(self):
        """issue #61 启动自愈：WAL 模式下 monitor.db-wal / -shm 被其他用户
        读过一次后属主变成那个用户，后续 fnmonitor 用户连库直接
        'unable to open database file'。localdata 目录属主是 fnmonitor，
        unlink 同目录文件是允许的，删掉 sidecar 后 SQLite 会自动重建。
        仅当主库存在、且 sidecar 属主不是自己时才删。"""
        if not is_linux():
            return
        try:
            own_uid = os.geteuid()
        except Exception:
            return
        for suffix in ("-wal", "-shm"):
            p = self.db_path + suffix
            try:
                st = os.stat(p)
            except FileNotFoundError:
                continue
            except Exception:
                continue
            if st.st_uid != own_uid:
                try:
                    os.unlink(p)
                    print("[fnmonitor] 历史库自愈：删除属主异常的 %s (uid=%d)"
                          % (p, st.st_uid), flush=True)
                except Exception as e:
                    print("[fnmonitor] 历史库自愈失败 %s: %s" % (p, e), flush=True)

    def _asleep(self):
        """monitor.db 所在硬盘是否处于休眠（任何 sqlite 读都可能唤醒它）。"""
        try:
            return RUNTIME.get("standby_protect", True) and is_linux() \
                and path_on_standby(os.path.dirname(self.db_path) or "/")
        except Exception:
            return False

    def _memo(self, key, rows):
        """记录 / 取用休眠期间的读缓存（条目过多时丢弃最旧的一批）。

        仅用于面板轮询触发的查询（query），使休眠的机械硬盘不被周期性 SELECT 唤醒；
        用户主动的导出 / 报告 / 统计操作不应调用本方法——其结果可能含数百万行，
        挂入 _read_memo 会长期占用数 GB 内存且永不释放（参见 issue #3）。
        """
        with self._memo_lock:
            if rows is None:
                return self._read_memo.get(key, [])
            self._read_memo[key] = rows
            if len(self._read_memo) > 128:
                for k in list(self._read_memo)[:32]:
                    self._read_memo.pop(k, None)
        return rows

    def _no_cache(self, rows):
        """导出 / 报告路径专用：不挂入缓存，函数返回后由 Python GC 回收。

        导出是用户主动的一次性操作，下次导出可能要不同范围或最新数据，
        缓存它毫无意义且会持有数百万行导致 RSS 冲顶不回落（issue #3）。
        休眠保护仍保留：读 db 会唤醒 STANDBY 硬盘，休眠时返回空列表。"""
        return rows

    def _init(self):
        # issue #61：先尝试连库；连不上且 monitor.db 存在时，先自愈删
        # 属主异常的 -wal/-shm sidecar 再重试一次，避免历史库静默停摆
        # （此前 traceback.print_exc() 后不处理，重启应用也没用）。
        try:
            conn = sqlite3.connect(self.db_path, timeout=15)
        except Exception as e:
            if os.path.isfile(self.db_path):
                self._self_heal_wal_sidecars()
                try:
                    conn = sqlite3.connect(self.db_path, timeout=15)
                except Exception as e2:
                    self._mark_bad(str(e2) or str(e))
                    traceback.print_exc()
                    return
            else:
                self._mark_bad(str(e))
                traceback.print_exc()
                return
        try:
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("CREATE TABLE IF NOT EXISTS metrics (ts REAL NOT NULL, metric TEXT NOT NULL, value REAL NOT NULL)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_metric_ts ON metrics(metric, ts)")
                # 上月汇总表：cleanup 删除 metrics 前先把数据按月汇总 UPSERT 到此表，
                # 不受 retention 清理影响，即使 retention=7 月度汇总仍完整（增量叠加）
                conn.execute("""CREATE TABLE IF NOT EXISTS monthly_summary (
                    year INTEGER NOT NULL, month INTEGER NOT NULL, metric TEXT NOT NULL,
                    sum_val REAL DEFAULT 0, count_val INTEGER DEFAULT 0,
                    max_val REAL, min_val REAL, first_val REAL, last_val REAL,
                    first_ts REAL, last_ts REAL, updated_at REAL,
                    PRIMARY KEY (year, month, metric))""")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_ms_ym ON monthly_summary(year DESC, month DESC)")
                # 元数据（月度归档水位线等）
                conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
                # 每日汇总（近 30 天用电 / 流量柱、全年估算）：按本地自然日累加，
                # 水位线 meta.daily_archived_until 保证每行 metrics 只计入一次；不受 retention 清理影响
                conn.execute("""CREATE TABLE IF NOT EXISTS daily_summary (
                    day TEXT NOT NULL, metric TEXT NOT NULL, value REAL NOT NULL,
                    PRIMARY KEY (day, metric))""")
                # 硬盘巡检：最新结果（盘位卡片只读这里，不触发任何 smartctl）
                conn.execute("""CREATE TABLE IF NOT EXISTS disk_health (
                    dev TEXT PRIMARY KEY,
                    serial TEXT, model TEXT, proto TEXT, health TEXT, grade TEXT,
                    defects INTEGER, pending_defects INTEGER, uncorr INTEGER,
                    temp_c INTEGER, power_on_hours INTEGER, rpm TEXT, manufactured TEXT,
                    standby INTEGER DEFAULT 0, scan_ts REAL, changed_ts REAL, detail TEXT)""")
                # 巡检历史：只有「等级或计数发生变化」才落一行，避免 14 盘 × 每天 4 次
                # 把趋势表撑爆；无变化的巡检只更新 disk_health 的 scan_ts
                conn.execute("""CREATE TABLE IF NOT EXISTS disk_health_hist (
                    ts REAL NOT NULL, dev TEXT NOT NULL, grade TEXT,
                    defects INTEGER, pending_defects INTEGER, uncorr INTEGER)""")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_dhh ON disk_health_hist(dev, ts)")
                # 巡检流水：**每次**巡检都记一行（disk_health_hist 只在有变化时才记）。
                # changed=0 表示「未见异常」，这类记录 7 天后自动清掉；changed=1 的永久保留，
                # 只有用户手动清理才删——异常记录是排障依据，不能悄悄消失。
                conn.execute("""CREATE TABLE IF NOT EXISTS disk_scan_log (
                    ts REAL PRIMARY KEY, total INTEGER, changed INTEGER NOT NULL DEFAULT 0,
                    summary TEXT NOT NULL DEFAULT '')""")
                # 自愈：v2.8.0 前的历史写入曾把 (指标名, 时间戳) 两列互换（ts 列存了文本），
                # 这些脏行永远查不出来还会拖慢查询，启动时一次性清除
                conn.execute("DELETE FROM metrics WHERE typeof(ts) != 'real'")
                conn.commit()
            finally:
                conn.close()
        except Exception as e:
            self._mark_bad(str(e))
            traceback.print_exc()
            return
        self._mark_ok()

    def disk_health_read(self):
        """全部硬盘的最新巡检结果（dev -> dict）。

        休眠时返回上一次的缓存，不为了显示盘位分级去 SELECT 把机械盘唤醒。"""
        if self._asleep():
            got = self._memo("disk_health", None)
            return got if isinstance(got, dict) else {}
        rows = {}
        try:
            conn = self._connect()
            try:
                conn.row_factory = sqlite3.Row
                for r in conn.execute("SELECT * FROM disk_health").fetchall():
                    d = dict(r)
                    dev = d.get("dev")
                    if dev:
                        rows[dev] = d
            finally:
                conn.close()
        except Exception:
            traceback.print_exc()
        self._memo("disk_health", rows)
        return rows

    # ---- 巡检流水（每次一行：有变化记变化内容，没变化记「未见异常」）----
    def disk_scan_log_add(self, ts, total, changed, summary):
        try:
            conn = self._connect(write=True)
            try:
                with conn:
                    conn.execute("INSERT OR REPLACE INTO disk_scan_log(ts, total, changed, summary)"
                                 " VALUES (?,?,?,?)",
                                 (float(ts), int(total or 0), 1 if changed else 0,
                                  str(summary or "")[:2000]))
                    # 「未见异常」只留 7 天；异常行（changed=1）保留 90 天，避免长期坏盘无限累积
                    conn.execute("DELETE FROM disk_scan_log WHERE changed=0 AND ts<?",
                                 (time.time() - DISK_SCAN_LOG_KEEP_OK,))
                    conn.execute("DELETE FROM disk_scan_log WHERE changed=1 AND ts<?",
                                 (time.time() - DISK_SCAN_LOG_KEEP_CHANGED,))
            finally:
                conn.close()
            return True
        except Exception:
            traceback.print_exc()
            return False

    def disk_scan_log_read(self, limit=200):
        rows = []
        try:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "SELECT ts, total, changed, summary FROM disk_scan_log"
                    " ORDER BY ts DESC LIMIT ?", (max(1, min(1000, int(limit or 200))),))
                rows = [{"ts": r[0], "total": r[1], "changed": bool(r[2]), "summary": r[3] or ""}
                        for r in cur.fetchall()]
            finally:
                conn.close()
        except Exception:
            traceback.print_exc()
        return rows

    def disk_scan_log_clear(self, only_ok=False):
        """手动清理：默认全清（含异常记录），only_ok=True 只清「未见异常」的。"""
        try:
            conn = self._connect(write=True)
            try:
                with conn:
                    if only_ok:
                        cur = conn.execute("DELETE FROM disk_scan_log WHERE changed=0")
                    else:
                        cur = conn.execute("DELETE FROM disk_scan_log")
                    n = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            finally:
                conn.close()
            return n
        except Exception:
            traceback.print_exc()
            return 0

    def disk_health_save(self, items, prev):
        """写入本次巡检结果；仅当等级或计数变化时补一条历史。

        items: [{dev, serial, model, proto, health, grade, defects, pending_defects,
                 uncorr, temp_c, power_on_hours, rpm, manufactured, standby, scan_ts, detail}]
        返回发生变化的 dev 列表（供通知使用）。"""
        changed = []
        idx = prev_by_key(prev)
        for it in items or []:
            old = prev_row_for(it, idx)
            sig = ("grade", "defects", "pending_defects", "uncorr")
            if any(old.get(k) != it.get(k) for k in sig):
                changed.append(it["dev"])
        try:
            conn = self._connect(write=True)
            try:
                conn.executemany(
                    """INSERT INTO disk_health
                       (dev, serial, model, proto, health, grade, defects, pending_defects, uncorr,
                        temp_c, power_on_hours, rpm, manufactured, standby, scan_ts, changed_ts, detail)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(dev) DO UPDATE SET
                         serial=excluded.serial, model=excluded.model, proto=excluded.proto,
                         health=excluded.health, grade=excluded.grade, defects=excluded.defects,
                         pending_defects=excluded.pending_defects, uncorr=excluded.uncorr,
                         temp_c=excluded.temp_c, power_on_hours=excluded.power_on_hours,
                         rpm=excluded.rpm, manufactured=excluded.manufactured,
                         standby=excluded.standby, scan_ts=excluded.scan_ts,
                         -- 等级或计数变化时刷新「最后变化时间」；无变化保留旧值。
                         -- IS NOT 是 SQLite 的 NULL 安全比较，首行 NULL 也能正确判变。
                         changed_ts=CASE WHEN excluded.grade IS NOT disk_health.grade
                                          OR excluded.defects IS NOT disk_health.defects
                                          OR excluded.pending_defects IS NOT disk_health.pending_defects
                                          OR excluded.uncorr IS NOT disk_health.uncorr
                                     THEN excluded.changed_ts
                                     ELSE disk_health.changed_ts END,
                         detail=excluded.detail""",
                    [(it.get("dev"), it.get("serial"), it.get("model"), it.get("proto"),
                      it.get("health"), it.get("grade"), it.get("defects"), it.get("pending_defects"),
                      it.get("uncorr"), it.get("temp_c"), it.get("power_on_hours"), it.get("rpm"),
                      it.get("manufactured"), 1 if it.get("standby") else 0, it.get("scan_ts"),
                      it.get("scan_ts"), it.get("detail")) for it in items])
                hist = [(it.get("scan_ts"), it.get("dev"), it.get("grade"), it.get("defects"),
                         it.get("pending_defects"), it.get("uncorr"))
                        for it in items if it["dev"] in changed and not it.get("standby")]
                if hist:
                    conn.executemany(
                        "INSERT INTO disk_health_hist(ts, dev, grade, defects, pending_defects, uncorr)"
                        " VALUES (?,?,?,?,?,?)", hist)
                # 历史只留最近 400 天，够看一年趋势又不会无限增长
                conn.execute("DELETE FROM disk_health_hist WHERE ts < ?", (time.time() - 400 * 86400,))
                conn.commit()
            finally:
                conn.close()
        except Exception:
            traceback.print_exc()
        # 有新结果：清掉休眠读缓存，下次面板轮询读到的是最新一份
        with self._memo_lock:
            self._read_memo.pop("disk_health", None)
        return changed

    def disk_health_hist(self, dev, limit=60):
        """单盘巡检历史（新→旧），用于详情面板显示「较上次 +N」。"""
        if self._asleep():
            return []
        try:
            conn = self._connect()
            try:
                conn.row_factory = sqlite3.Row
                cur = conn.execute(
                    "SELECT * FROM disk_health_hist WHERE dev=? ORDER BY ts DESC LIMIT ?",
                    (dev, int(limit)))
                return [dict(r) for r in cur.fetchall()]
            finally:
                conn.close()
        except Exception:
            return []

    def write(self, rows):
        if not rows:
            return
        try:
            conn = self._connect(write=True)
            try:
                conn.executemany("INSERT INTO metrics(ts, metric, value) VALUES(?,?,?)", rows)
                conn.commit()
            finally:
                conn.close()
            self._mark_ok()
        except Exception as e:
            # issue #61：写库失败要明确标记 health，不能只 traceback 到日志。
            # 否则「历史曲线只剩一个点」用户完全无感。
            self._mark_bad(str(e))
            traceback.print_exc()

    def query(self, metric, seconds, limit=7200):
        # seconds=0 表示查询全部保留期内的历史（「全部」范围），上限放大到 43200 行（30 天 × 每分钟 1 条）
        if not seconds:
            limit = 43200
        key = ("q", metric, seconds, limit)
        if self._asleep():
            return self._memo(key, None)
        cutoff = (time.time() - seconds) if seconds else 0
        try:
            conn = sqlite3.connect(self.db_path, timeout=15)
            try:
                # 取最新 limit 行再反转回升序，避免超大数据量拖慢查询
                cur = conn.execute(
                    "SELECT ts, value FROM metrics WHERE metric=? AND ts>=? ORDER BY ts DESC LIMIT ?",
                    (metric, cutoff, limit),
                )
                rows = cur.fetchall()[::-1]
            finally:
                conn.close()
            self._mark_ok()
        except Exception as e:
            # issue #61：不能再静默 return []——「无数据」和「查询失败」必须
            # 能被前端区分。这里把 health 置 False，snapshot 会带出来。
            self._mark_bad(str(e))
            return []
        return self._memo(key, rows)

    def _connect(self, write=False):
        conn = sqlite3.connect(self.db_path, timeout=15)
        if write:
            # WAL 下 synchronous=NORMAL：断电最多丢最后一个事务（监控数据可接受），
            # 显著减少 fsync，对机械硬盘更友好；限制 WAL 文件残留大小
            try:
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA journal_size_limit=67108864")
            except Exception:
                pass
        return conn

    @staticmethod
    def _prefix_hi(prefix):
        """前缀范围查询上界：'net_rx:' → 'net_rx;'。metric >= prefix AND metric < hi 可走
        idx_metric_ts 索引（LIKE 默认大小写不敏感，与 BINARY 索引不匹配，会全表扫描）。"""
        return prefix[:-1] + chr(ord(prefix[-1]) + 1)

    def _distinct_metrics(self, conn, prefix=""):
        """松散索引扫描（loose index scan）：每个不同的 metric 只做一次索引 seek，
        代价与指标个数成正比，与行数无关（替代 SELECT DISTINCT 全量扫描）。"""
        out = []
        hi = self._prefix_hi(prefix) if prefix else None
        cur = conn.execute(
            "SELECT metric FROM metrics WHERE metric >= ?" + (" AND metric < ?" if hi else "")
            + " ORDER BY metric LIMIT 1", (prefix, hi) if hi else (prefix,)).fetchone()
        while cur and len(out) < 100000:
            out.append(cur[0])
            cur = conn.execute(
                "SELECT metric FROM metrics WHERE metric > ?" + (" AND metric < ?" if hi else "")
                + " ORDER BY metric LIMIT 1", (cur[0], hi) if hi else (cur[0],)).fetchone()
        return out

    def metrics_with_prefix(self, prefix):
        """返回库中以 prefix 开头的全部指标名（面板轮询用：休眠时返回上次结果）。"""
        key = ("mp", prefix)
        if self._asleep():
            return self._memo(key, None)
        try:
            conn = self._connect()
            try:
                rows = self._distinct_metrics(conn, prefix)
            finally:
                conn.close()
        except Exception:
            return []
        return self._memo(key, rows)

    @staticmethod
    def _real_span(conn, metrics, seconds, span=None):
        """降采样桶宽所用的时间跨度：固定范围直接用 seconds；「全部」用实际最早数据
        （每个指标一次索引 MIN 查询），避免保留期很长但数据很少时点数过稀。"""
        if seconds:
            return float(seconds)
        first = None
        for m in metrics[:500]:
            r = conn.execute("SELECT MIN(ts) FROM metrics WHERE metric=?", (m,)).fetchone()
            if r and r[0] is not None and (first is None or r[0] < first):
                first = r[0]
        if first is None:
            return float(span or 86400)
        return max(60.0, time.time() - first)

    def query_series(self, metric, seconds, span=None, max_points=720):
        """单指标趋势：按时间桶在 SQL 内求平均，最多返回约 max_points 个点。
        数据点少于 max_points 时每个桶只含一个采样，结果与原始数据完全一致。"""
        key = ("qs", metric, seconds)
        if self._asleep():
            return self._memo(key, None)
        cutoff = (time.time() - seconds) if seconds else 0
        try:
            conn = self._connect()
            try:
                bucket = max(1.0, self._real_span(conn, [metric], seconds, span) / max_points)
                rows = conn.execute(
                    "SELECT MAX(ts), AVG(value) FROM metrics WHERE metric=? AND ts>=? "
                    "GROUP BY CAST(ts / ? AS INTEGER) ORDER BY 1",
                    (metric, cutoff, bucket)).fetchall()
            finally:
                conn.close()
        except Exception:
            return []
        return self._memo(key, rows)

    def bucket_for(self, metrics, seconds, max_points=720):
        """多条序列共用的桶宽（保证 rx/tx 等成对序列时间戳对齐）。"""
        if seconds:
            return max(1.0, float(seconds) / max_points)
        if self._asleep():
            return None
        try:
            conn = self._connect()
            try:
                return max(1.0, self._real_span(conn, list(metrics), 0) / max_points)
            finally:
                conn.close()
        except Exception:
            return None

    def sum_series(self, metrics, seconds, span=None, max_points=720, bucket=None):
        """多指标「同一时刻求和」后按时间桶平均（网卡 / 磁盘 / 容器聚合曲线）。
        返回 [(ts, value)]；每桶的值 = 桶内各时刻总和的平均。"""
        metrics = list(metrics or [])
        if not metrics:
            return []
        key = ("ss", tuple(metrics), seconds)
        if self._asleep():
            return self._memo(key, None)
        cutoff = (time.time() - seconds) if seconds else 0
        out = []
        try:
            conn = self._connect()
            try:
                if not bucket:
                    bucket = max(1.0, self._real_span(conn, metrics, seconds, span) / max_points)
                # IN 列表分批（SQLite 变量上限 999），各批结果按桶合并
                acc = {}
                for i in range(0, len(metrics), 500):
                    part = metrics[i:i + 500]
                    q = ("SELECT CAST(ts / ? AS INTEGER) AS b, MAX(ts), SUM(value), COUNT(DISTINCT ts) "
                         "FROM metrics WHERE metric IN (%s) AND ts>=? GROUP BY b" % ",".join("?" * len(part)))
                    for b, t, sv, n in conn.execute(q, [bucket] + part + [cutoff]):
                        a = acc.setdefault(b, [t, 0.0, 0])
                        a[0] = max(a[0], t)
                        a[1] += sv or 0.0
                        a[2] = max(a[2], n or 0)
                for b in sorted(acc):
                    t, sv, n = acc[b]
                    out.append((t, sv / n if n else 0.0))
            finally:
                conn.close()
        except Exception:
            return []
        return self._memo(key, out)

    def first_last(self, metric, cutoff):
        """区间内首条与末条值（两次索引 seek）。无数据返回 None。"""
        if self._asleep():
            return self._memo(("fl", metric, int(cutoff / 60)), None) or None
        try:
            conn = self._connect()
            try:
                a = conn.execute("SELECT value FROM metrics WHERE metric=? AND ts>=? ORDER BY ts ASC LIMIT 1",
                                 (metric, cutoff)).fetchone()
                b = conn.execute("SELECT value FROM metrics WHERE metric=? AND ts>=? ORDER BY ts DESC LIMIT 1",
                                 (metric, cutoff)).fetchone()
            finally:
                conn.close()
        except Exception:
            return None
        res = (a[0], b[0]) if a and b else None
        if res:
            self._memo(("fl", metric, int(cutoff / 60)), res)
        return res

    def energy_kwh(self, metric, seconds, default_dt=60):
        """区间能耗：SUM(功率) × 采样间隔中位数（SQL 聚合覆盖完整区间，不受行数上限截断）。"""
        key = ("kwh", metric, int((time.time() - seconds) / 60))
        if self._asleep():
            v = self._memo(key, None)
            return v if isinstance(v, float) else 0.0
        cutoff = time.time() - seconds
        try:
            conn = self._connect()
            try:
                s, n = conn.execute("SELECT SUM(value), COUNT(value) FROM metrics WHERE metric=? AND ts>=?",
                                    (metric, cutoff)).fetchone()
                if not n:
                    return 0.0
                if n < 2:
                    return round((s or 0) * default_dt / 3600000.0, 4)
                ts = [r[0] for r in conn.execute(
                    "SELECT ts FROM metrics WHERE metric=? AND ts>=? ORDER BY ts DESC LIMIT 2000",
                    (metric, cutoff))]
            finally:
                conn.close()
        except Exception:
            return 0.0
        dts = sorted(ts[i] - ts[i + 1] for i in range(len(ts) - 1))
        median_dt = dts[len(dts) // 2] if dts else default_dt
        val = round((s or 0) * median_dt / 3600000.0, 4)
        self._memo(key, val)
        return val

    def energy_cost(self, seconds, periods=None, base_rate=0.6, default_dt=60):
        """区间能耗与电费：功率按采样间隔按时间累加，电费按每个采样所在时刻的分时电价累加。
        返回 (kWh, 元)。分时时段为空时等价于 kWh × 基础电价。"""
        key = ("ekwh", int((time.time() - seconds) / 60))
        if self._asleep():
            v = self._memo(key, None)
            return v if isinstance(v, tuple) else (0.0, 0.0)
        cutoff = time.time() - seconds
        try:
            conn = self._connect()
            try:
                pr = conn.execute("SELECT ts, value FROM metrics WHERE metric='power' AND ts<? "
                                  "ORDER BY ts DESC LIMIT 1", (cutoff,)).fetchone()
                rows = conn.execute("SELECT ts, value FROM metrics WHERE metric='power' AND ts>=? "
                                    "ORDER BY ts", (cutoff,)).fetchall()
            finally:
                conn.close()
        except Exception:
            return 0.0, 0.0
        if not rows:
            return 0.0, 0.0
        ts_list = ([pr[0]] if pr else []) + [t for t, _ in rows]
        dts = sorted(ts_list[i + 1] - ts_list[i] for i in range(len(ts_list) - 1)
                     if ts_list[i + 1] > ts_list[i])
        med = dts[len(dts) // 2] if dts else float(default_dt)
        cap = 3.0 * max(med, float(default_dt or 0))
        last = pr[0] if pr else None
        kwh, cost = 0.0, 0.0
        for t, v in rows:
            gap = (t - last) if last is not None else None
            dt = gap if (gap is not None and 0 < gap <= cap) else med
            last = t
            e = (v or 0.0) * dt / 3600000.0
            kwh += e
            cost += e * price_rate_at(t, periods, base_rate)
        out = (round(kwh, 4), round(cost, 4))
        self._memo(key, out)
        return out

    def export_net(self, seconds):
        """导出网卡上下行历史 (ts, metric, value)。seconds=0 表示全部（走索引范围条件）。"""
        if self._asleep():
            return []
        limit = "" if seconds else " LIMIT 1000000"
        cutoff = (time.time() - seconds) if seconds else 0
        try:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT ts, metric, value FROM metrics WHERE ts>=? AND "
                    "((metric >= 'net_rx:' AND metric < 'net_rx;') OR (metric >= 'net_tx:' AND metric < 'net_tx;')) "
                    "ORDER BY ts" + limit, (cutoff,)).fetchall()
            finally:
                conn.close()
        except Exception:
            return []
        return self._no_cache(rows)

    def query_prefix(self, prefix, seconds):
        """按前缀批量查询历史指标，返回 [(ts, metric, value)]（索引范围条件，非 LIKE）。"""
        if self._asleep():
            return []
        cutoff = (time.time() - seconds) if seconds else 0
        limit = "" if seconds else " LIMIT 1000000"
        try:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT ts, metric, value FROM metrics WHERE metric >= ? AND metric < ? AND ts>=? ORDER BY ts"
                    + limit, (prefix, self._prefix_hi(prefix), cutoff)).fetchall()
            finally:
                conn.close()
        except Exception:
            return []
        return self._no_cache(rows)

    def export_columns(self, seconds, prefixes=None):
        """导出宽表的列：区间内出现过的指标，按首次出现顺序（ts, rowid）排列，
        与旧实现「按行出现顺序」一致。prefixes 给定时按前缀分组依次排列。"""
        if self._asleep():
            return []
        cutoff = (time.time() - seconds) if seconds else 0
        cols = []
        try:
            conn = self._connect()
            try:
                for pf in (prefixes or [""]):
                    found = []
                    for m in self._distinct_metrics(conn, pf):
                        r = conn.execute("SELECT ts, rowid FROM metrics WHERE metric=? AND ts>=? "
                                         "ORDER BY ts LIMIT 1", (m, cutoff)).fetchone()
                        if r:
                            found.append((r[0], r[1], m))
                    cols.extend(m for _, _, m in sorted(found))
            finally:
                conn.close()
        except Exception:
            return []
        return cols

    def iter_rows(self, seconds, prefixes=None, metrics=None):
        """流式遍历 (ts, metric, value)（按 ts 排序），不一次性 fetchall 到内存。"""
        if self._asleep():
            return
        cutoff = (time.time() - seconds) if seconds else 0
        where, args = ["ts>=?"], [cutoff]
        if prefixes:
            where.append("(" + " OR ".join("(metric >= ? AND metric < ?)" for _ in prefixes) + ")")
            for pf in prefixes:
                args += [pf, self._prefix_hi(pf)]
        if metrics:
            where.append("metric IN (%s)" % ",".join("?" * len(metrics)))
            args += list(metrics)
        conn = self._connect()
        try:
            cur = conn.execute("SELECT ts, metric, value FROM metrics WHERE %s ORDER BY ts" % " AND ".join(where), args)
            while True:
                chunk = cur.fetchmany(5000)
                if not chunk:
                    break
                for r in chunk:
                    yield r
        finally:
            conn.close()

    def report_stats(self, seconds):
        """健康报告统计：每指标 last/max/sum/n 在 SQL 内聚合（不物化数百万行）。"""
        if self._asleep():
            return {}
        cutoff = time.time() - seconds
        out = {}
        try:
            conn = self._connect()
            try:
                for m in self._distinct_metrics(conn):
                    r = conn.execute(
                        "SELECT MAX(value), SUM(value), COUNT(value) FROM metrics "
                        "WHERE metric=? AND ts>=? AND value BETWEEN -1e308 AND 1e308", (m, cutoff)).fetchone()
                    if not r or not r[2]:
                        continue
                    last = conn.execute(
                        "SELECT value FROM metrics WHERE metric=? AND ts>=? AND value BETWEEN -1e308 AND 1e308 "
                        "ORDER BY ts DESC LIMIT 1", (m, cutoff)).fetchone()
                    out[m] = {"last": last[0] if last else r[0], "max": r[0], "sum": r[1] or 0.0, "n": r[2]}
            finally:
                conn.close()
        except Exception:
            traceback.print_exc()
        return out

    def diag(self):
        """趋势诊断信息（休眠时不读库）。"""
        info = {}
        if self._asleep():
            info["asleep"] = True
            return info
        conn = self._connect()
        try:
            metrics = self._distinct_metrics(conn)
            info["metrics"] = len(metrics)
            last = None
            for m in metrics:
                r = conn.execute("SELECT MAX(ts) FROM metrics WHERE metric=?", (m,)).fetchone()
                if r and r[0] and (last is None or r[0] > last):
                    last = r[0]
            info["last_ts"] = last
            info["rows"] = conn.execute("SELECT COUNT(*) FROM metrics").fetchone()[0]
        finally:
            conn.close()
        return info

    def monthly_rows(self):
        """读取月度汇总：优先上一个自然月，没有则取最近一个月。返回 (y, m, rows) 或 None。"""
        key = ("monthly",)
        if self._asleep():
            return self._memo(key, None) or None
        import datetime
        today = datetime.date.today()
        py, pm = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)
        conn = self._connect()
        try:
            row = conn.execute("SELECT year, month FROM monthly_summary WHERE year=? AND month=? LIMIT 1",
                               (py, pm)).fetchone()
            if not row:
                row = conn.execute("SELECT year, month FROM monthly_summary "
                                   "ORDER BY year DESC, month DESC LIMIT 1").fetchone()
            if not row:
                return None
            y, m = row
            rows = conn.execute(
                "SELECT metric, sum_val, count_val, max_val, min_val, first_val, last_val "
                "FROM monthly_summary WHERE year=? AND month=?", (y, m)).fetchall()
        finally:
            conn.close()
        res = (y, m, rows)
        self._memo(key, res)
        return res

    # ---- 月度汇总归档（水位线，杜绝重复累加） ----
    # meta.monthly_archived_until = W 表示 ts < W 的数据都已累加进 monthly_summary。
    # 每次只归档 [W, target) 并在同一事务内推进 W，cleanup 与月初补全共用，
    # 任何数据只会被计入一次（修复旧版月初 1-3 日各累加一次 + cleanup 再加一次）。
    _UPSERT_MONTHLY = """
        INSERT INTO monthly_summary(year, month, metric, sum_val, count_val, max_val, min_val,
            first_val, last_val, first_ts, last_ts, updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(year, month, metric) DO UPDATE SET
            sum_val = monthly_summary.sum_val + excluded.sum_val,
            count_val = monthly_summary.count_val + excluded.count_val,
            max_val = MAX(monthly_summary.max_val, excluded.max_val),
            min_val = MIN(monthly_summary.min_val, excluded.min_val),
            first_val = CASE WHEN excluded.first_ts < monthly_summary.first_ts
                        THEN excluded.first_val ELSE monthly_summary.first_val END,
            first_ts = MIN(monthly_summary.first_ts, excluded.first_ts),
            last_val = CASE WHEN excluded.last_ts > monthly_summary.last_ts
                       THEN excluded.last_val ELSE monthly_summary.last_val END,
            last_ts = MAX(monthly_summary.last_ts, excluded.last_ts),
            updated_at = excluded.updated_at
    """

    def _archive_watermark(self, conn):
        r = conn.execute("SELECT value FROM meta WHERE key='monthly_archived_until'").fetchone()
        if r:
            try:
                return float(r[0])
            except Exception:
                pass
        # 首次（或从旧版升级）：旧版已归档的数据以 monthly_summary 中最大的 last_ts 为界，
        # 界线之前仍在 metrics 中的行视为已归档，避免升级后再累加一次
        r = conn.execute("SELECT MAX(last_ts) FROM monthly_summary").fetchone()
        return (float(r[0]) + 1e-3) if r and r[0] else 0.0

    def _archive_until(self, conn, target):
        wm = self._archive_watermark(conn)
        if target <= wm:
            return 0
        now = time.time()
        n = 0
        for metric in self._distinct_metrics(conn):
            groups = conn.execute(
                "SELECT CAST(strftime('%Y', ts, 'unixepoch', 'localtime') AS INTEGER), "
                "CAST(strftime('%m', ts, 'unixepoch', 'localtime') AS INTEGER), "
                "SUM(value), COUNT(value), MAX(value), MIN(value), MIN(ts), MAX(ts) "
                "FROM metrics WHERE metric=? AND ts>=? AND ts<? GROUP BY 1, 2",
                (metric, wm, target)).fetchall()
            for y, m, s, cnt, mx, mn, fts, lts in groups:
                if not cnt:
                    continue
                fv = conn.execute("SELECT value FROM metrics WHERE metric=? AND ts=? LIMIT 1", (metric, fts)).fetchone()
                lv = conn.execute("SELECT value FROM metrics WHERE metric=? AND ts=? LIMIT 1", (metric, lts)).fetchone()
                conn.execute(self._UPSERT_MONTHLY, (y, m, metric, s or 0, cnt, mx, mn,
                                                    fv[0] if fv else None, lv[0] if lv else None, fts, lts, now))
                n += 1
        conn.execute("INSERT INTO meta(key, value) VALUES('monthly_archived_until', ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (repr(float(target)),))
        return n

    # ---- 每日汇总（水位线，与月度归档同一思路） ----
    # meta.daily_archived_until = W 表示 ts < W 的 metrics 行都已累加进 daily_summary。
    # 每次只汇总 [W, target) 并在同一事务内推进 W：重复调用 / 进程重启 / 反复 cleanup
    # 都不会重复累加。daily_summary 每天每指标一行（PRIMARY KEY(day, metric)）：
    #   kwh      功率 W 对时间按采样间隔累加（相邻采样间隔；超过 3 倍采样间隔视为停机断档，按一个间隔计）
    #   power_s  有功率数据覆盖的秒数（判断「不完整的一天」、求平均功率）
    #   rx_phys / tx_phys  物理网口（非 lo、非虚拟前缀）累计字节计数器的增量
    #   rx_virt / tx_virt  虚拟网口（docker/veth/br-…）增量；接口按 traffic_exclude_bridge 决定是否计入
    #   cpu_sum / cpu_n / cpu_max  CPU 占用 % 的和 / 采样数 / 峰值
    # 计数器回退（重启归零）时增量取新值本身（开机以来的字节），与 Prometheus increase() 相同。
    DAILY_KEEP_DAYS = 400
    DAILY_CHUNK = 7 * 86400
    _DAILY_MAX_KEYS = ("cpu_max",)
    _UPSERT_DAILY_ADD = ("INSERT INTO daily_summary(day, metric, value) VALUES(?,?,?) "
                         "ON CONFLICT(day, metric) DO UPDATE SET value = daily_summary.value + excluded.value")
    _UPSERT_DAILY_MAX = ("INSERT INTO daily_summary(day, metric, value) VALUES(?,?,?) "
                         "ON CONFLICT(day, metric) DO UPDATE SET value = MAX(daily_summary.value, excluded.value)")

    @staticmethod
    def _day_start(ts):
        lt = time.localtime(ts)
        return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))

    @staticmethod
    def _day_keyer():
        """ts → 本地日期 'YYYY-MM-DD'（缓存当天边界，逐行调用只做两次比较）。"""
        box = [1.0, 0.0, ""]

        def key(ts):
            if not (box[0] <= ts < box[1]):
                lt = time.localtime(ts)
                box[0] = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
                box[1] = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + 1, 0, 0, 0, 0, 0, -1))
                box[2] = "%04d-%02d-%02d" % (lt.tm_year, lt.tm_mon, lt.tm_mday)
            return box[2]
        return key

    def _daily_watermark(self, conn):
        r = conn.execute("SELECT value FROM meta WHERE key='daily_archived_until'").fetchone()
        if r:
            try:
                return float(r[0]), True
            except Exception:
                pass
        # 首次：从 DAILY_KEEP_DAYS 天前的 0 点开始（库里实际只有保留期内的数据）
        return self._day_start(time.time() - self.DAILY_KEEP_DAYS * 86400), False

    def _daily_aggregate(self, conn, start, end, default_dt=60):
        """汇总 metrics 中 start <= ts < end 的行 → {(day, key): value}。只读，可用于实时尾段。"""
        acc = {}
        dk = self._day_keyer()

        def add(day, k, v):
            acc[(day, k)] = acc.get((day, k), 0.0) + v

        def prev_row(metric):
            return conn.execute("SELECT ts, value FROM metrics WHERE metric=? AND ts<? ORDER BY ts DESC LIMIT 1",
                                (metric, start)).fetchone()

        def rows(metric):
            cur = conn.execute("SELECT ts, value FROM metrics WHERE metric=? AND ts>=? AND ts<? ORDER BY ts",
                               (metric, start, end))
            while True:
                chunk = cur.fetchmany(5000)
                if not chunk:
                    return
                for r in chunk:
                    yield r

        # 功率 → kWh：与 2.18.0 月度 kWh 修复同口径（按采样间隔按时间累加，不受行数上限截断），
        # 每个采样代表它之前的一个间隔；断档（> 3 倍间隔）只按一个典型间隔计
        pr = prev_row("power")
        pts = list(rows("power"))
        if pts:
            ts_list = ([pr[0]] if pr else []) + [t for t, _ in pts]
            dts = sorted(ts_list[i + 1] - ts_list[i] for i in range(len(ts_list) - 1)
                         if ts_list[i + 1] > ts_list[i])
            med = dts[len(dts) // 2] if dts else float(default_dt)
            cap = 3.0 * max(med, float(default_dt or 0))
            last = pr[0] if pr else None
            for t, v in pts:
                gap = (t - last) if last is not None else None
                dt = gap if (gap is not None and 0 < gap <= cap) else med
                last = t
                day = dk(t)
                e = (v or 0.0) * dt / 3600000.0
                add(day, "kwh", e)
                add(day, "kwh@%02d" % time.localtime(t).tm_hour, e)   # 分时电价用的小时桶
                add(day, "power_s", dt)
        # CPU 占用：日均 / 峰值
        for t, v in rows("cpu"):
            day = dk(t)
            add(day, "cpu_sum", v or 0.0)
            add(day, "cpu_n", 1.0)
            k = (day, "cpu_max")
            if k not in acc or v > acc[k]:
                acc[k] = float(v)
        # 网口累计字节计数器 → 每日增量
        for prefix, kk in (("net_rx_bytes:", "rx"), ("net_tx_bytes:", "tx")):
            for metric in self._distinct_metrics(conn, prefix):
                iface = metric.split(":", 1)[1]
                if iface == "lo":
                    continue
                key = kk + ("_virt" if iface.startswith(VIRT_IFACE_PREFIXES) else "_phys")
                p = prev_row(metric)
                pv = p[1] if p else None
                for t, v in rows(metric):
                    if pv is not None:
                        d = v - pv
                        add(dk(t), key, d if d >= 0 else v)
                    else:
                        add(dk(t), key, 0.0)   # 首个采样：只标记「有数据」，没有基准不计增量
                    pv = v
        # Conntrack 同网段旁路累计字节（rx_lan / tx_lan）—— 开关开启时才有数据
        for metric, key in (("net_rx_lan_bytes", "rx_lan"), ("net_tx_lan_bytes", "tx_lan")):
            p = prev_row(metric)
            pv = p[1] if p else None
            for t, v in rows(metric):
                if pv is not None:
                    d = v - pv
                    add(dk(t), key, d if d >= 0 else v)
                else:
                    add(dk(t), key, 0.0)
                pv = v
        return acc

    def archive_daily(self, target, default_dt=60):
        """把 [水位线, target) 的 metrics 汇总进 daily_summary（分 7 天一段、每段独立事务）。"""
        conn = self._connect(write=True)
        n = 0
        try:
            wm, _ = self._daily_watermark(conn)
            while wm < target:
                end = min(float(target), wm + self.DAILY_CHUNK)
                with conn:
                    agg = self._daily_aggregate(conn, wm, end, default_dt)
                    for (day, k), v in agg.items():
                        conn.execute(self._UPSERT_DAILY_MAX if k in self._DAILY_MAX_KEYS else self._UPSERT_DAILY_ADD,
                                     (day, k, v))
                        n += 1
                    conn.execute("INSERT INTO meta(key, value) VALUES('daily_archived_until', ?) "
                                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (repr(end),))
                wm = end
            keep = time.strftime("%Y-%m-%d", time.localtime(time.time() - self.DAILY_KEEP_DAYS * 86400))
            with conn:
                conn.execute("DELETE FROM daily_summary WHERE day < ?", (keep,))
        finally:
            conn.close()
        return n

    def daily_rows(self, days, default_dt=60):
        """最近 days 天（含今天）的每日汇总：已归档部分 + 水位线之后的实时尾段（只读，不写库）。

        返回 {day: {key: value}}；休眠时返回上次结果（不读库，不唤醒硬盘）。"""
        key = ("daily", int(days))
        if self._asleep():
            return self._memo(key, None) or {}
        now = time.time()
        first = time.strftime("%Y-%m-%d", time.localtime(self._day_start(now) - (int(days) - 1) * 86400 + 3600))
        out = {}
        try:
            conn = self._connect()
            try:
                for day, k, v in conn.execute("SELECT day, metric, value FROM daily_summary WHERE day >= ?", (first,)):
                    out.setdefault(day, {})[k] = v
                wm, has = self._daily_watermark(conn)
                # 尚未做过首次归档时（刚升级、首个整点维护前）只实时汇总今天，避免请求线程扫全库
                tail_start = wm if has else max(wm, self._day_start(now))
                for (day, k), v in self._daily_aggregate(conn, tail_start, now + 1, default_dt).items():
                    if day < first:
                        continue
                    d = out.setdefault(day, {})
                    if k in self._DAILY_MAX_KEYS:
                        d[k] = max(d.get(k, v), v)
                    else:
                        d[k] = d.get(k, 0.0) + v
            finally:
                conn.close()
        except Exception:
            traceback.print_exc()
            return {}
        out["_meta"] = {"archived_until": wm if has else None}
        return self._memo(key, out)

    def cleanup(self, retention_days, archive_enabled=False, daily_target=None, default_dt=60):
        """删除过期历史；开启上月汇总时先在同一事务内归档到水位线。
        归档目标 = max(保留期截止点, 本月 1 日 0 点)：上月数据在月初即完整归档，
        即将删除的本月早期数据也在删除前归档。按指标逐个 DELETE（走 idx_metric_ts），
        不做全表扫描。"""
        import datetime
        cutoff = time.time() - retention_days * 86400
        _n = datetime.datetime.now()
        month_start = datetime.datetime(_n.year, _n.month, 1).timestamp()
        conn = self._connect(write=True)
        try:
            if archive_enabled:
                # 归档 + 推进水位线在独立事务中原子完成；之后即使删除前进程退出，
                # 下次也不会重复归档（ts < 水位线的行不再计入）
                try:
                    with conn:
                        self._archive_until(conn, max(cutoff, month_start))
                except Exception:
                    traceback.print_exc()
                    print("[fnmonitor] 月度汇总归档失败，本次仅清理过期数据")
            # 每日汇总：始终开启（数据量极小），删除前先把即将删除与最近的数据都汇总到水位线
            try:
                tgt = time.time() - 600 if daily_target is None else daily_target
                self.archive_daily(max(tgt, cutoff), default_dt=default_dt)
            except Exception:
                traceback.print_exc()
                print("[fnmonitor] 每日汇总失败，本次仅清理过期数据")
            with conn:
                for metric in self._distinct_metrics(conn):
                    conn.execute("DELETE FROM metrics WHERE metric=? AND ts<?", (metric, cutoff))
                # 巡检流水：「未见异常」只留 7 天；异常行保留 90 天（巡检关掉时也要能清）
                try:
                    conn.execute("DELETE FROM disk_scan_log WHERE changed=0 AND ts<?",
                                 (time.time() - DISK_SCAN_LOG_KEEP_OK,))
                    conn.execute("DELETE FROM disk_scan_log WHERE changed=1 AND ts<?",
                                 (time.time() - DISK_SCAN_LOG_KEEP_CHANGED,))
                except Exception:
                    pass
        except Exception:
            traceback.print_exc()
        finally:
            conn.close()
        # 每月一次 VACUUM：DELETE 只是标记空闲页，DB 文件大小只增不缩。
        # 长期运行后 metrics 表清理掉的空间不还给磁盘，DB 文件会越来越大。
        # 放在 cleanup 末尾（每小时 cleanup 一次），靠 _last_vacuum 限频到每月一次。
        self._maybe_vacuum()

    _LAST_VACUUM = 0.0  # 类级上次 VACUUM 时间戳

    def _maybe_vacuum(self):
        now = time.time()
        if now - type(self)._LAST_VACUUM < 30 * 86400:
            return
        type(self)._LAST_VACUUM = now
        try:
            size_before = self.metrics_size()
            # VACUUM 不能在事务里跑；WAL 模式下也允许
            conn = sqlite3.connect(self.db_path, timeout=30)
            try:
                conn.execute("VACUUM")
            finally:
                conn.close()
            size_after = self.metrics_size()
            print("[fnmonitor] 定期 VACUUM 完成：%.1f MB → %.1f MB"
                  % (size_before / 1e6, size_after / 1e6))
        except Exception as e:
            print("[fnmonitor] 定期 VACUUM 失败：%s" % str(e)[:160])

    def metrics_size(self):
        try:
            return os.path.getsize(self.db_path)
        except Exception:
            return 0


# ---------------------------------------------------------------------------
# 采集线程
# ---------------------------------------------------------------------------
class Collector(threading.Thread):
    def __init__(self, data_dir, config, cfg_dir=None, updater=None, vms=None):
        super().__init__(daemon=True)
        self.data_dir = data_dir
        self._cfg_dir = cfg_dir or data_dir  # config.json 固定读默认配置目录
        self.config = config
        self.updater = updater  # UpdateManager：自动检查更新（可为 None）
        self.vms = vms  # VmMonitor（由 App 共享注入）：定时报告勾选虚拟机时按需现采
        self.db = History(os.path.join(data_dir, "monitor.db"))
        self.latest = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._prev_cpu = None
        self._prev_cores = None
        self._prev_net = None
        self._prev_net_ts = None
        self._last_ifaces = []
        self._prev_diskio = None
        self._prev_diskio_ts = 0.0
        self._prev_disk_percent = {}
        self._last_docker = None
        self._last_docker_ts = 0.0
        self._ctr_net_prev = {}   # 容器 ID → (ts, 累计入, 累计出, 计数来源)，用于实时网速差分
        self._last_modules = []
        self._last_modules_ts = 0.0
        self._last_apps = []
        self._last_apps_ts = 0.0
        self._last_disks_detail = []
        self._last_disks_detail_ts = 0.0
        self._last_ports = {"apps": [], "docker": [], "listeners": [], "ts": 0.0}
        self._last_ports_ts = 0.0
        self._last_hardware = {}
        self._last_hardware_ts = 0.0
        self._last_raid = []
        self._last_raid_ts = 0.0
        self._last_raidcard = {"type": "none", "label": "", "detail": ""}
        self._last_raidcard_ts = 0.0
        self._last_sensors = {"temps": [], "fans": [], "volts": [], "available": False, "fans_source": ""}
        self._last_sensors_ts = 0.0
        self._last_fans = []
        self._last_fans_ts = 0.0
        self._last_power = {"ok": False}
        self._last_power_ts = 0.0
        # iDRAC：配置每 30 秒看一次（改了立刻生效），数据只读后台 Poller 的缓存
        self._idrac_cfg = {}
        self._idrac_cfg_ts = 0.0
        self._cpu_topo = None  # CPU 拓扑（物理核/逻辑线程/插槽），运行期不变只解析一次
        self._last_gpu = []
        self._last_gpu_ts = 0.0
        self._last_memory = {"items": [], "dual": False}
        self._last_memory_ts = 0.0
        self._last_hist_ts = 0.0
        self._last_cleanup_ts = 0.0
        # 数据盘休眠期间暂存未落盘的历史采样行（见 _tick 休眠保护）
        self._pending_rows = []
        self._cfg_mtime = 0.0

    def stop(self):
        self._stop.set()

    def _idrac_fast(self):
        """读 iDRAC「快组」缓存（由 IdracPoller 后台刷新）。

        绝不在这里发请求：iDRAC8 每个请求 5 秒，放进采集循环会让面板整个卡住。
        缓存没热起来时返回 None，风扇/功耗就按原来的本地读数走。
        """
        now = time.time()
        if now - self._idrac_cfg_ts >= 30:
            try:
                self._idrac_cfg = idrac_load(self.data_dir)
            except Exception:
                self._idrac_cfg = {}
            self._idrac_cfg_ts = now
        c = self._idrac_cfg or {}
        if not (c.get("enabled") and c.get("host")):
            return None
        with _IDRAC_LOCK:
            cache = _IDRAC_CACHE.get("fast")
        if not cache or not cache.get("ok"):
            return None
        return cache

    def _idrac_slots(self):
        """序列号 → 机箱槽位（读固定信息台账，不发请求）。

        台账在第一次连接时读过就一直在磁盘上，这里顺手把文件灌回内存即可；
        只有「还没读过」才会出现空列表，那时前端显示「读取中…」。"""
        c = self._idrac_cfg or {}
        if not (c.get("enabled") and c.get("host")):
            return {}
        idrac_static_ensure_loaded(self.data_dir, c)
        return idrac_slot_map()

    def _idrac_slot_state(self):
        """槽位数据的三种状态，给前端区分「还没读到」和「对不上」：
        off = iDRAC 没启用；warming = 台账还没读（首次 1~3 分钟）；ready = 有盘了。"""
        c = self._idrac_cfg or {}
        if not (c.get("enabled") and c.get("host")):
            return "off"
        idrac_static_ensure_loaded(self.data_dir, c)
        with _IDRAC_LOCK:
            slow = _IDRAC_CACHE.get("slow") or {}
        return "ready" if slow.get("disks") else "warming"

    def _reload_config(self):
        """检查配置文件是否变化，变化则重载。"""
        cfg_path = os.path.join(self._cfg_dir, "config.json")
        try:
            mtime = os.path.getmtime(cfg_path)
        except Exception:
            return
        if mtime != self._cfg_mtime:
            self._cfg_mtime = mtime
            try:
                with open(cfg_path, "r", errors="ignore") as f:
                    cfg = json.load(f)
                interval = int(cfg.get("interval", DEFAULT_CONFIG["interval"]))
                retention = int(cfg.get("retention_days", DEFAULT_CONFIG["retention_days"]))
                if interval < 2:
                    interval = 2
                if retention < 1:
                    retention = 1
                self.config["interval"] = interval
                self.config["retention_days"] = retention
            except Exception:
                pass

    def run(self):
        self.db._init()
        # 库里的巡检结果必须在首轮采集之前同步进内存：否则 collect_disks_detail
        # 会对每块盘补读 smart_detail（14 块盘 5~8 秒），首屏就一直空着等它。
        try:
            preload_disk_health(self.db)
        except Exception:
            pass
        # 两段式首屏：先发一版不含盘电源探测的快照（几十毫秒就能出），页面立刻
        # 有内容；紧接着跑完整采集，盘位状态和温度随后补上。
        try:
            self._tick(bootstrap=True)
        except Exception as e:
            # 之前这里静默吞异常：采集模块抛错会导致循环空转、界面永远显示旧快照且无日志
            print("[fnmonitor][collector] 首轮快采异常：%s" % str(e)[:200])
        try:
            self._tick()
        except Exception as e:
            print("[fnmonitor][collector] 首轮完整采集异常：%s" % str(e)[:200])
        while not self._stop.wait(self.config.get("interval", 10)):
            try:
                self._tick()
            except Exception as e:
                # 每轮只记一次：连续异常时按 10 轮记一次，避免日志被同一错误刷屏
                self._tick_errs = getattr(self, "_tick_errs", 0) + 1
                if self._tick_errs == 1 or self._tick_errs % 10 == 0:
                    print("[fnmonitor][collector] 采集循环异常（连续第 %d 次）：%s"
                          % (self._tick_errs, str(e)[:200]))

    def _tick(self, bootstrap=False):
        self._reload_config()
        # 同步休眠保护开关（配置保存后立即生效，无需重启）
        RUNTIME["standby_protect"] = bool(int(self.config.get("disk_standby_protect", 1) or 0))
        RUNTIME["ec_fan_probe"] = bool(int(self.config.get("ec_fan_probe", 0) or 0))
        RUNTIME["fan_driver_probe"] = bool(int(self.config.get("fan_driver_probe", 1) or 1))
        now = time.time()
        interval = self.config.get("interval", 10)
        RUNTIME["interval"] = interval
        # 版块隐藏 → 停采：读一次 ui.json（按 mtime 缓存），决定这轮哪些采集能省。
        # 用户可能同时开多个页面/多台设备，改完立刻生效，靠的就是这里每轮重读。
        self._hidden = ui_hidden_blocks(self.data_dir)
        RUNTIME["collect_procs"] = not can_skip_collect(self._hidden, "procs")

        def _skip(key):
            return can_skip_collect(self._hidden, key)

        # 每个采集周期统一探测一次硬盘电源状态，请求线程在周期内只读缓存。
        # 首轮跳过：14 块盘串行 CHECK POWER MODE 要 3~6 秒，首屏不能被它堵住，
        # 紧接着的完整那一轮会补上。
        if not bootstrap:
            try:
                disk_power_states(force=True)
            except Exception:
                pass

        snapshot = {}
        # ---- CPU ----
        total, cores = read_cpu_times()
        cpu_percent = calc_cpu_percent(self._prev_cpu, total)
        per_core = []
        if self._prev_cores and cores and len(cores) == len(self._prev_cores):
            per_core = [calc_cpu_percent(a, b) for a, b in zip(self._prev_cores, cores)]
        self._prev_cpu = total
        self._prev_cores = cores
        cores_num = len(cores) if cores else 0  # /proc/stat 的 cpuN 条目数 = 逻辑线程数
        # CPU 拓扑只解析一次（运行期不变）；cores=物理核数，threads=逻辑线程数，与硬件面板同源
        if self._cpu_topo is None:
            try:
                self._cpu_topo = read_cpu_topology()
            except Exception:
                self._cpu_topo = (0, cores_num, 1)
        phys_cores, logical_threads, cpu_sockets = self._cpu_topo
        load = read_loadavg()
        snapshot["cpu"] = {
            "percent": cpu_percent, "per_core": per_core, "load": load,
            "cores": phys_cores or cores_num,
            "threads": logical_threads or cores_num,
            "sockets": cpu_sockets or 1,
            "logical_cpus": cores_num,
            "model": read_cpu_model(),
            "frequency_mhz": read_int_file("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq") // 1000,
        }
        # ---- 内存 ----
        snapshot["mem"] = read_meminfo()
        # ---- 磁盘 ----
        disks = collect_disks()
        snapshot["disks"] = disks
        # 「存储总使用」口径：fnOS 存储池挂载在 /vol1、/vol2…，与系统盘是不同文件系统；
        # 存在存储池时只统计存储池（与 fnOS 存储页一致，避免系统小分区混入），
        # 没有存储池（开发机/普通 Linux）时回退为全部本地磁盘。
        # 必须是存储空间根挂载点（/vol1），不能把 /vol1/1000 这类子卷/dataset 挂载
        # 也算进来——否则同一个存储空间的容量会被重复累加，总容量虚高。
        pools = [d for d in disks if re.fullmatch(r"/vol\d+", d["mount"])]
        scope = pools if pools else disks
        used_all = sum(d["used"] for d in scope)
        total_all = sum(d["total"] for d in scope)
        disk_total_percent = round(used_all / total_all * 100, 1) if total_all else 0.0
        snapshot["disk_total"] = disk_total_percent
        # 字节口径与百分比同源下发，前端不再自行累加，保证两处显示永远一致
        snapshot["disk_used"] = used_all
        snapshot["disk_size"] = total_all
        snapshot["disk_pools"] = len(pools)
        # ---- 磁盘详情（物理硬盘，每 60 秒；休眠盘复用上一次结果） ----
        if bootstrap:
            # 首轮：电源状态未知，此时判断不了休眠，一律不发 smartctl（会唤醒休眠盘）。
            # 健康/温度全部取巡检预载缓存；时间戳不推进，完整那一轮立刻重采一次。
            _bd = collect_disks_detail(self._last_disks_detail,
                                      with_temps=False, with_states=False)
            if _bd:
                self._last_disks_detail = _bd
        elif now - self._last_disks_detail_ts >= 60:
            self._last_disks_detail = collect_disks_detail(self._last_disks_detail)
            self._last_disks_detail_ts = now
        # ---- 机箱实际槽位（序列号对 iDRAC 物理盘；拿不到就是 None） ----
        _slot_state = self._idrac_slot_state()
        if _slot_state == "warming":
            # 兜底：明细该读却一直没读到（常驻轮询线程没起来、异常退出），
            # 这里顺手踢一轮，读路径自己就能把数据补齐
            idrac_ensure_slow_async(self.data_dir)
        snapshot["disks_detail"] = apply_idrac_slots(self._last_disks_detail,
                                                     self._idrac_slots())
        snapshot["idrac_slot_state"] = _slot_state
        # ---- 网络 ----
        if _skip("net"):
            # 网络版块与核心指标卡都关了：不读 /proc/net/dev。保留上一轮结果给
            # 功耗估算用（无 RAPL 的机器按活动网卡数估算整机功耗），累计值清空，
            # 重新显示时差分窗口从新起点算，不会冒出一个暴涨的假速率。
            ifaces = self._last_ifaces
            self._prev_net = None
            self._prev_net_ts = None
        else:
            ifaces = collect_net(self._prev_net, self._prev_net_ts, now)
            self._prev_net = read_net_dev()
            self._prev_net_ts = now
            self._last_ifaces = ifaces
        snapshot["net"] = ifaces
        # ---- 磁盘 IO ----
        if _skip("diskio"):
            diskio = []
            self._prev_diskio = None
            self._prev_diskio_ts = 0.0
        else:
            diskio = collect_disk_io(self._prev_diskio, self._prev_diskio_ts, now)
            self._prev_diskio = read_diskstats()
            self._prev_diskio_ts = now
        snapshot["diskio"] = diskio
        # ---- 温度 ----
        temps = read_temps(with_disks=not bootstrap)
        # thermal zone 没给 CPU 温度时，用 iDRAC 的带外读数兜底（老内核 / 虚拟机常见）
        if temps.get("cpu") is None:
            _if = self._idrac_fast()
            for _t in (_if or {}).get("temps") or []:
                if str(_t.get("name") or "").upper().startswith("CPU"):
                    try:
                        temps["cpu"] = float(_t.get("c"))
                        break
                    except Exception:
                        continue
        # 硬 RAID 物理盘温度并入总览温度卡（读自阵列卡缓存，300 秒刷新；
        # 名称形如「阵列 32:0」，经阵列卡传感器读取、不唤醒硬盘）
        for _c in ((self._last_raidcard or {}).get("controllers") or []):
            for _p in (_c.get("pds") or []):
                if _p.get("temp") is not None:
                    temps["disks"].append({"name": "阵列 " + str(_p.get("loc")),
                                           "temp": _p.get("temp")})
        snapshot["temp"] = temps
        # ---- GPU 实时（每 10 秒）：必须先于功耗刷新，否则功耗计算会用到上一轮甚至
        # 首次启动时为 None 的 _last_gpu，导致 power_gpus_total_dynamic 收到 gpus=[]
        # 走 discrete_count==0 分支回退到纯配置 TDP（issue #36：显卡功耗长时间显示 TDP）。
        # 两个 10 秒窗口原本独立错相，约一半 tick 会拿到陈旧 GPU 数据。
        try:
            if now - self._last_gpu_ts >= 10:
                self._last_gpu = collect_gpu()
                self._last_gpu_ts = now
        except Exception:
            self._last_gpu = []
        snapshot["gpu"] = self._last_gpu
        # ---- 实时功耗（每 10 秒）：iDRAC 整机读数 > RAPL > 估算模型 ----
        # 必须在采集线程统一给出快照值：「实时功耗」与「功耗统计」两个面板都读这里，
        # 否则 RAPL 不可用的机器（多数 AMD/ARM）会出现面板显示 0W/不可用、
        # 而趋势图却有估算数据的自相矛盾。
        # 优先级说明：iDRAC 报的是电源实际输出（整机插座功耗，含主板/内存/网卡/
        # 全部硬盘与转换损耗），比 RAPL 只算 CPU 封装准得多，所以排在最前。
        # 注意口径：RAPL package 只是 CPU 封装功耗（Jasper Lake N5095 等 SoC 空闲
        # 仅 2-3W，且通常没有 DRAM 域），不等于整机功耗。整机 total = package
        # + dram + 主板等固定底座(power_base_w) + 活动硬盘数 * 单盘功耗，休眠盘不计。
        try:
            if not _skip("power") and now - self._last_power_ts >= 10:
                # 活动硬盘数：硬盘详情每 60 秒标注 state；未知(unknown)按活动计，
                # 与旧行为一致，明确 standby 的盘才剔除。固态与机械单盘功耗差距大，
                # 按介质分别累计（全闪机器不再按机械盘 8W/块 高估）。
                _live_disks = [d for d in (self._last_disks_detail or [])
                               if d.get("state") != "standby"]
                disks_active = len(_live_disks)
                disk_w_unit = float(self.config.get("power_disk_typical_w", 8) or 0)
                # 配置了硬盘清单（3.5/2.5 寸机械、固态）时直接按清单合计，
                # 自动识别只能区分旋转与固态，分不出机械盘的尺寸
                manual_w, manual_unit = power_disks_total(self.config)
                if manual_w is not None:
                    disks_w = manual_w
                    disk_w_unit = manual_unit or disk_w_unit
                else:
                    disks_w = round(sum(_SSD_TYPICAL_W if disk_is_ssd(d.get("name")) else disk_w_unit
                                        for d in _live_disks), 2)
                # 独立显卡 + 其他板卡（主机内部设备，非外设）固定功耗，叠加到整机；
                # iDRAC 电源侧读数已含显卡，故仅 RAPL / 估算模式叠加，iDRAC 仅展示分项。
                # 三级回退：实测功耗 → util×TDP 估算 → 纯配置 TDP；复用 self._last_gpu 避免重复采集
                gpus_w = power_gpus_total_dynamic(self.config, gpus=getattr(self, "_last_gpu", None))
                # 额外板卡 = 新分项清单（power_extras）+ 旧兜底数字（power_extra_w），两者都叠
                extras_w = power_extras_total(self.config)
                try:
                    legacy_extra = max(0.0, float(self.config.get("power_extra_w", 0) or 0))
                    if not math.isfinite(legacy_extra):
                        legacy_extra = 0.0
                except Exception:
                    legacy_extra = 0.0
                extra_w = round(min(extras_w + legacy_extra, 500.0), 1)
                extras_detail = sanitize_power_extras(self.config.get("power_extras"))
                idr = self._idrac_fast()
                if idr and _nz(idr.get("power_watts")) is not None:
                    self._last_power = {
                        "ok": True, "source": "idrac",
                        "total": round(float(idr["power_watts"]), 2),
                        "package": None, "core": None, "uncore": None, "dram": None,
                        "base": None, "disks_w": disks_w, "disks_active": disks_active,
                        "gpus_w": gpus_w, "extra_w": extra_w,
                        "extras_detail": extras_detail,
                        "capacity": _nz(idr.get("power_capacity_watts")),
                        "min": _nz(idr.get("power_min")),
                        "max": _nz(idr.get("power_max")),
                        "avg": _nz(idr.get("power_avg")),
                        "psu": idr.get("psu") or [],
                    }
                else:
                    rp = get_rapl_power()
                    if rp.get("ok"):
                        base_w = float(self.config.get("power_base_w", 8) or 0)
                        pkg = float(rp.get("package") or 0)
                        dram = float(rp.get("dram") or 0)
                        rp["source"] = "rapl"
                        rp["base"] = round(base_w, 2)
                        rp["disks_w"] = disks_w
                        rp["disks_active"] = disks_active
                        rp["gpus_w"] = gpus_w
                        rp["extra_w"] = extra_w
                        rp["extras_detail"] = extras_detail
                        rp["total"] = round(pkg + dram + base_w + disks_w + gpus_w + extra_w, 2)
                        self._last_power = rp
                    else:
                        try:
                            nics_active = len([i for i in ifaces
                                               if not i["iface"].startswith(VIRT_IFACE_PREFIXES)])
                            est_w = estimate_power(
                                cpu_percent, disks_active, nics_active,
                                float(self.config.get("power_tdp_w", 65)),
                                (disks_w / disks_active) if disks_active else disk_w_unit,
                                float(self.config.get("power_nic_fixed_w", 5)),
                            )
                            est_w = round(est_w + gpus_w + extra_w, 2)
                            self._last_power = {"ok": True, "total": est_w, "source": "estimated",
                                                "package": None, "core": None, "uncore": None,
                                                "dram": None, "base": None,
                                                "disks_w": disks_w, "disks_active": disks_active,
                                                "gpus_w": gpus_w, "extra_w": extra_w,
                                                "extras_detail": extras_detail,
                                                # RAPL 权限被拒（去 root 后 energy_uj 0400）：前端据此显示 SSH 修复提示
                                                "rapl_permission_issue": bool(rp.get("permission_issue"))}
                        except Exception:
                            self._last_power = {"ok": False, "source": "unknown"}
                self._last_power_ts = now
        except Exception:
            self._last_power = {"ok": False, "source": "unknown"}
        snapshot["power"] = self._last_power
        # ---- 内存插槽 SPD（每 300 秒） ----
        try:
            if now - self._last_memory_ts >= 300:
                self._last_memory = collect_memory()
                self._last_memory_ts = now
        except Exception:
            self._last_memory = {"items": [], "dual": False}
        snapshot["memory"] = self._last_memory
        # ---- 运行时间 ----
        snapshot["uptime"] = read_uptime()
        snapshot["ts"] = now
        snapshot["interval"] = interval
        # issue #61：把历史库健康状态暴露给前端，hero issues 会据此提示
        # 「历史数据库不可写」，避免用户看到曲线只剩一个点完全无感。
        try:
            snapshot["history_db"] = self.db.health_dict()
        except Exception:
            snapshot["history_db"] = {"ok": True, "msg": ""}

        # ---- 写历史（默认每 60 秒一条，持久保存，重开应用不丢失；可在设置中改采样间隔） ----
        hist_interval = int(self.config.get("history_interval", DEFAULT_CONFIG["history_interval"]) or DEFAULT_CONFIG["history_interval"])
        if now - self._last_hist_ts >= hist_interval:
            self._last_hist_ts = now
            def _r2(v):
                try:
                    return round(float(v), 2)
                except Exception:
                    return 0.0
            # 行格式必须与 write() 的 INSERT INTO metrics(ts, metric, value) 一致，即 (时间戳, 指标名, 数值)。
            # 此前误写成 (指标名, 时间戳, 数值) 导致两列互换，历史查询 WHERE metric=? AND ts>=? 永远查不到，
            # 趋势图每次打开都只能从零开始累积（历史数据全部无法显示）。
            rows = [(now, "cpu", _r2(cpu_percent))]
            mem_percent = snapshot["mem"]["percent"]
            rows.append((now, "mem", _r2(mem_percent)))
            load1 = load[0] if load else 0.0
            rows.append((now, "load1", _r2(load1)))
            for d in disks:
                if d["total"] > 0:
                    rows.append((now, "disk:" + d["mount"], _r2(d["percent"])))
            rows.append((now, "disk_total", _r2(disk_total_percent)))
            for it in ifaces:
                rows.append((now, "net_rx:" + it["iface"], _r2(it["rx_rate"])))
                rows.append((now, "net_tx:" + it["iface"], _r2(it["tx_rate"])))
            # ---- 网卡累计字节/丢包/错误（历史维度，用于流量周期汇总） ----
            virt_prefixes = VIRT_IFACE_PREFIXES
            exclude_bridge = bool(self.config.get("traffic_exclude_bridge", 0))
            exclude_lan = bool(self.config.get("traffic_exclude_lan", 0))
            for it in ifaces:
                iname = it["iface"]
                is_virt = iname.startswith(virt_prefixes)
                if is_virt and exclude_bridge:
                    continue
                rows.append((now, "net_rx_bytes:" + iname, float(it["rx_bytes"])))
                rows.append((now, "net_tx_bytes:" + iname, float(it["tx_bytes"])))
                rows.append((now, "net_drop:" + iname, float(it.get("rx_drop", 0) + it.get("tx_drop", 0))))
                rows.append((now, "net_err:" + iname, float(it.get("rx_errs", 0) + it.get("tx_errs", 0))))
            # ---- Conntrack 同网段累计字节（仅在开关开启时采集，旁路统计内网流量） ----
            if exclude_lan:
                try:
                    lan_rx, lan_tx, lan_ok = read_conntrack_lan_bytes()
                    if lan_ok:
                        rows.append((now, "net_rx_lan_bytes", float(lan_rx)))
                        rows.append((now, "net_tx_lan_bytes", float(lan_tx)))
                except Exception:
                    pass
            if temps.get("cpu"):
                rows.append((now, "temp", _r2(temps["cpu"])))
            if temps.get("system"):
                rows.append((now, "temp_mb", _r2(temps["system"])))
            # ---- 功耗（历史维度）：与接口实时快照同源（RAPL 实测 / 模型估算） ----
            pw = self._last_power or {}
            if pw.get("ok") and pw.get("total"):
                rows.append((now, "power", _r2(pw.get("total"))))
                if pw.get("source") == "estimated":
                    # 估算值额外写一份 power_est，导出 CSV 时可区分实测/估算口径
                    rows.append((now, "power_est", _r2(pw.get("total"))))
                # 分项指标：让趋势图能拆出显卡功耗与硬盘功耗（issue #36：趋势图没有
                # 显卡分项曲线）。读不到时跳过，不写 0 避免污染历史口径。
                if ok_gpus := pw.get("gpus_w"):
                    rows.append((now, "power_gpu", _r2(ok_gpus)))
                if ok_disks := pw.get("disks_w"):
                    rows.append((now, "power_disk", _r2(ok_disks)))
                if ok_extra := pw.get("extra_w"):
                    rows.append((now, "power_extra", _r2(ok_extra)))
            # ---- 风扇平均 RPM（历史维度） ----
            fans = self._last_sensors.get("fans", [])
            valid_rpm = [f["rpm"] for f in fans if f.get("rpm")]
            if valid_rpm:
                rows.append((now, "fan_avg", _r2(sum(valid_rpm) / len(valid_rpm))))
            # ---- UPS 电源（历史维度） ----
            if _UPS_AVAILABLE:
                try:
                    _us = _ups_mod.ups_latest()
                    if _us and _us.get("ok"):
                        _lv = _us.get("live") or {}
                        for _k, _mk in (
                            ("out_w", "ups_out_w"), ("out_v", "ups_out_v"),
                            ("chg", "ups_chg"), ("load", "ups_load"),
                            ("bat_v", "ups_bat_v"),
                        ):
                            if _lv.get(_k) is not None:
                                rows.append((now, _mk, _r2(_lv[_k])))
                        if _lv.get("rt") is not None:
                            rows.append((now, "ups_rt_min", _r2(round(float(_lv["rt"]) / 60.0))))
                except Exception:
                    pass
            # ---- 磁盘 IO（历史维度：读/写 MB/s） ----
            for it in diskio:
                rows.append((now, "diskio_r:" + str(it.get("name", "?")),
                             _r2(float(it.get("read_rate", 0) or 0) / 1048576.0)))
                rows.append((now, "diskio_w:" + str(it.get("name", "?")),
                             _r2(float(it.get("write_rate", 0) or 0) / 1048576.0)))
            # ---- 容器累计流量（历史维度） ----
            try:
                for c in (self._last_docker.get("containers") or []):
                    if c.get("state") != "running":
                        continue
                    cname = c.get("name") or ""
                    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$", cname):
                        continue
                    rows.append((now, "ctr_in:" + cname, float(c.get("net_in_bytes", 0))))
                    rows.append((now, "ctr_out:" + cname, float(c.get("net_out_bytes", 0))))
            except Exception:
                pass
            # ---- 休眠保护：monitor.db 通常位于存储池 @appdata（机械硬盘）上，
            # INSERT/commit 会把已休眠的硬盘唤醒。数据盘休眠时把采样行暂存内存，
            # 等硬盘下次被唤醒（正常访问）时连同时间戳一次性补写，历史不丢点 ----
            if path_on_standby(self.data_dir):
                self._pending_rows.extend(rows)
                # 上限保护：硬盘连续休眠多日时避免内存无限增长
                if len(self._pending_rows) > 100000:
                    del self._pending_rows[:-100000]
            else:
                if self._pending_rows:
                    rows = self._pending_rows + rows
                    self._pending_rows = []
                self.db.write(rows)
        # ---- 清理过期历史（每小时一次即可；原先每 10 秒一次 DELETE，大表时白耗 CPU/IO 并放大 WAL 写入） ----
        # 数据盘休眠时同样跳过（DELETE 会唤醒硬盘），且不更新时间戳，醒来后尽快补清理
        if now - self._last_cleanup_ts >= 3600 and not path_on_standby(self.data_dir):
            self._last_cleanup_ts = now
            try:
                # 开启上月汇总时，cleanup 前先把即将删除的数据按月叠加归档
                archive = bool(int(self.config.get("monthly_summary_enabled", 0) or 0))
                # 每日汇总的水位线不能越过尚未落盘的休眠暂存行（它们稍后才以原时间戳补写）
                dtarget = now - 600
                if self._pending_rows:
                    dtarget = min(dtarget, min(r[0] for r in self._pending_rows) - 1)
                hist_iv = int(self.config.get("history_interval", DEFAULT_CONFIG["history_interval"]) or 60)
                self.db.cleanup(self.config.get("retention_days", 7), archive_enabled=archive,
                                daily_target=dtarget, default_dt=hist_iv)
            except Exception:
                pass

        # 月初补全已并入上面的 cleanup（水位线归档：上月数据在每月 1 日首次整点维护时
        # 一次性完整归档，任何数据只计入一次；旧版月初 1-3 日各累加一次的重复计数已修复）

        # ---- Docker（每 30 秒；docker ps 为外部进程调用，容器列表变化慢，无需高频） ----
        if now - self._last_docker_ts >= 30:
            self._last_docker = collect_docker()
            self._last_docker_ts = now
            # 容器实时网速：与上一轮的累计字节差分（约 30 秒窗口均值）
            try:
                self._ctr_net_prev = container_net_rates(
                    self._ctr_net_prev, self._last_docker.get("containers") or [],
                    self._last_docker.get("sampled_at") or now)
            except Exception:
                traceback.print_exc()
        snapshot["docker"] = self._last_docker

        # ---- 功能模块（每 60 秒；systemctl / docker images / ss 均为外部进程调用） ----
        try:
            if now - self._last_modules_ts >= 60:
                self._last_modules = collect_modules(self._last_docker)
                self._last_modules_ts = now
        except Exception:
            traceback.print_exc()
        snapshot["modules"] = self._last_modules

        # ---- 端口占用（每 60 秒） ----
        try:
            if not _skip("ports") and now - self._last_ports_ts >= 60:
                self._last_ports = collect_ports(self._last_docker)
                self._last_ports_ts = now
        except Exception:
            traceback.print_exc()
        snapshot["ports"] = self._last_ports

        # ---- 硬件信息（每 120 秒） ----
        if now - self._last_hardware_ts >= 120:
            self._last_hardware = collect_hardware()
            self._last_hardware_ts = now
        snapshot["hardware"] = self._last_hardware

        # ---- RAID 状态（每 120 秒） ----
        if now - self._last_raid_ts >= 120:
            self._last_raid = collect_raid()
            self._last_raid_ts = now
        snapshot["raid"] = self._last_raid

        # ---- 阵列卡（每 300 秒） ----
        if now - self._last_raidcard_ts >= 300:
            self._last_raidcard = collect_raid_card()
            self._last_raidcard_ts = now
        snapshot["raidcard"] = self._last_raidcard

        # ---- 传感器：温度分类 / 风扇 / 电压（每 15 秒） ----
        # 带外 iDRAC 读数一并传入：Dell 机的风扇只由 iDRAC 管，内核里没有通道
        if not _skip("sensors") and now - self._last_sensors_ts >= 15:
            self._last_sensors = collect_sensors(self._idrac_fast())
            self._last_sensors_ts = now
        snapshot["sensors"] = self._last_sensors

        # ---- 风扇通道枚举（每 15 秒，供控制面板使用） ----
        if not _skip("fans") and now - self._last_fans_ts >= 15:
            self._last_fans = _hwmon_fans()
            self._last_fans_ts = now
        snapshot["fans"] = self._last_fans

        # ---- 内置应用统计（相册/影视/音乐，每 10 分钟；目录遍历 + 数据库 COUNT 为重操作，手动刷新按钮可即时更新） ----
        # 数据盘休眠时跳过本轮（不更新时间戳，醒来后尽快补采），避免目录扫描唤醒机械硬盘
        if not _skip("apps") and now - self._last_apps_ts >= 600:
            try:
                if RUNTIME.get("standby_protect", True) and _builtin_appdirs_sleeping():
                    pass
                else:
                    self._last_apps = collect_app_stats()
                    self._last_apps_ts = now
            except Exception:
                self._last_apps = collect_app_stats()
                self._last_apps_ts = now
        snapshot["apps"] = self._last_apps

        # ---- 在线更新自动检查（每 6 小时）----
        # update_autoupdate（自动更新）：检查到新版本后自动下载并安装（解包覆盖 + 重启服务）
        # update_autocheck/update_autodownload（旧版兼容）：仅检查 / 仅下载到数据目录
        # 网络请求（最多 5 个镜像 × 60s 超时）放到独立后台线程，绝不阻塞采集循环
        # 应用中心商店版：UPDATE_DISABLED=True 时整个块停跑，不再发起任何 GitHub 请求
        if not UPDATE_DISABLED and self.updater and (self.config.get("update_autoupdate") or self.config.get("update_autocheck")):
            if now - self.updater._last_check >= UPDATE_CHECK_INTERVAL:
                self.updater.start_auto_job(bool(self.config.get("update_autoupdate")),
                                            bool(self.config.get("update_autodownload")),
                                            dest_dir=self.config.get("update_download_dir"))

        # ---- 硬件告警定时发送（每 30 秒判断一次是否到点；读取与发信都在后台线程）----
        # 与上面的硬盘巡检通知完全独立：硬盘「有变化立刻发」，硬件「到点统一发」
        try:
            notify_hw_schedule(self.data_dir, self.config)
        except Exception:
            traceback.print_exc()

        # ---- 定时推送报告（按用户设定的周期汇总各模块数据推送）----
        try:
            notify_report_schedule(self.data_dir, self.config, snapshot, vms_monitor=self.vms, db=self.db)
        except Exception:
            traceback.print_exc()

        # ---- 阈值警告推送（每 60 秒评估一次；与硬盘巡检告警相互独立）----
        try:
            threshold_notify_tick(self.data_dir, self.config, snapshot)
        except Exception:
            traceback.print_exc()

        with self._lock:
            self.latest = snapshot

    def get_snapshot(self):
        with self._lock:
            return dict(self.latest or {})


# ---------------------------------------------------------------------------
# 在线更新（GitHub Release）
# ---------------------------------------------------------------------------
def _ver_tuple(v):
    """'v2.9.0' / '2.9.0' -> (2, 9, 0)，用于版本比较。"""
    try:
        return tuple(int(x) for x in re.findall(r"\d+", str(v))[:3])
    except Exception:
        return (0, 0, 0)


def _gh_open(url, timeout=30, mirrors=None):
    """打开 GitHub 下载地址：直连失败后自动尝试加速镜像（返回 response，全失败抛最后异常）。
    注意：镜像只用于传输字节，内容必须再经官方 SHA256 校验后才能使用。"""
    last = None
    for m in (GH_MIRRORS if mirrors is None else mirrors):
        u = (m + url) if m else url
        try:
            return urllib.request.urlopen(
                urllib.request.Request(u, headers={"User-Agent": "fnmonitor"}), timeout=timeout)
        except Exception as e:
            last = e
    raise last or RuntimeError("无可用下载地址")


MAX_PACKAGE_BYTES = 64 * 1024 * 1024    # 安装包正常约 300KB，上限防止恶意镜像撑爆内存
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _safe_extract(t, dest):
    """安全解包：逐项校验——拒绝绝对路径、'..'、指向目标目录之外（或含 '..'）的链接、
    设备 / FIFO 等特殊文件，并去掉 setuid 位；Python 支持时再叠加 filter='data'。"""
    import tarfile
    root = os.path.realpath(dest)

    def _inside(p):
        rp = os.path.realpath(p)
        return rp == root or rp.startswith(root + os.sep)

    members = []
    for m in t.getmembers():
        name = m.name.replace("\\", "/")
        parts = [x for x in name.split("/") if x not in ("", ".")]
        if name.startswith("/") or re.match(r"^[A-Za-z]:", name) or ".." in parts:
            raise ValueError("安装包含非法路径: %s" % m.name)
        target = os.path.join(root, *parts) if parts else root
        if not _inside(target):
            raise ValueError("安装包路径越界: %s" % m.name)
        if m.issym() or m.islnk():
            ln = m.linkname.replace("\\", "/")
            lparts = [x for x in ln.split("/") if x not in ("", ".")]
            if ln.startswith("/") or ".." in lparts:
                raise ValueError("安装包含越界链接: %s -> %s" % (m.name, m.linkname))
            base = os.path.dirname(target) if m.issym() else root
            if not _inside(os.path.join(base, *lparts)):
                raise ValueError("安装包含越界链接: %s -> %s" % (m.name, m.linkname))
        elif not (m.isfile() or m.isdir()):
            raise ValueError("安装包含特殊文件: %s" % m.name)
        m.mode = m.mode & 0o755
        m.uid = m.gid = 0
        members.append(m)
    if hasattr(tarfile, "data_filter"):
        t.extractall(dest, members=members, filter="data")   # 逐项校验之外再叠加官方过滤器
    else:
        t.extractall(dest, members=members)


def _mf_version(base):
    """读取某个应用目录下 manifest 的 version，读不到返回空串。"""
    try:
        with open(os.path.join(base, "manifest"), "r", encoding="utf-8",
                  errors="ignore") as f:
            for line in f:
                m = re.match(r'\s*version\s*=\s*"?([^"\r\n]+?)"?\s*$', line)
                if m and re.match(r'^\d+\.\d+\.\d+$', m.group(1)):
                    return m.group(1)
    except Exception:
        pass
    return ""


def _ver_key(v):
    try:
        return tuple(int(x) for x in str(v).split("."))
    except Exception:
        return ()


def _fnos_registry_roots():
    """fnOS 应用注册根目录候选；存储池编号随机器不同，需动态枚举。"""
    out = ["/var/apps", "/usr/local/apps/@appcenter", "/usr/trim/apps", "/var/lib/fnos/apps"]
    out.extend([v + "/@appcenter" for v in _vol_mounts()])
    return out


def _app_registry_dirs(app_dir):
    """枚举本应用在 fnOS 各候选根目录下的注册目录（不含应用自身目录）。"""
    app_name = os.environ.get("TRIM_APPNAME", "") or "fnmonitor.appstore"
    out = []
    for root in _fnos_registry_roots():
        p = os.path.join(root, app_name)
        if os.path.isdir(p) and os.path.abspath(p) != os.path.abspath(app_dir):
            out.append(p)
    if out:
        return out
    # 精确目录不存在时按 manifest 的 appname 兜底匹配（个别系统用自定义目录名）
    for root in _fnos_registry_roots():
        if not os.path.isdir(root):
            continue
        try:
            entries = os.listdir(root)
        except Exception:
            continue
        for entry in entries:
            full = os.path.join(root, entry)
            mf = os.path.join(full, "manifest")
            if not os.path.isfile(mf) or os.path.abspath(full) == os.path.abspath(app_dir):
                continue
            try:
                with open(mf, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        t = line.strip()
                        if t.startswith("appname"):
                            _, _, v = t.partition("=")
                            if v.strip().strip('"').strip("'") == app_name:
                                out.append(full)
                            break
            except Exception:
                continue
    return out


def sync_app_registry(app_dir=None):
    """把应用目录里较新的 manifest / 图标写入 fnOS 应用注册目录（只增不改目录结构）。

    应用内更新只覆盖 TRIM_APPDEST 下的文件，而应用中心展示的版本号取自注册目录
    （/var/apps/{app} 或 /vol1/@appcenter/{app} 等）的 manifest，不同步就一直是旧版本。
    这里只覆盖 manifest 与两个图标文件，绝不改动 cmd / ui 目录结构——删除或替换
    注册目录下的 ui 会让应用中心判定应用损坏并回滚。
    返回已更新的路径列表。"""
    app_dir = app_dir or os.path.dirname(os.path.abspath(__file__))
    dest_ver = _mf_version(app_dir)
    if not dest_ver:
        return []
    done = []
    for reg in _app_registry_dirs(app_dir):
        reg_ver = _mf_version(reg)
        if _ver_key(reg_ver) and _ver_key(reg_ver) >= _ver_key(dest_ver):
            continue
        try:
            for item in ("manifest", "ICON.PNG", "ICON_256.PNG"):
                s = os.path.join(app_dir, item)
                if not os.path.isfile(s):
                    continue
                shutil.copy2(s, os.path.join(reg, item))
            done.append(reg)
        except Exception:
            pass
    return done


_APPCENTER_SOCKET = "/var/run/com.trim.app.center.sock"   # 首选路径
_APPCENTER_SOCKET_NAMES = ("com.trim.app.center.sock", "com.trim.appcenter.sock",
                           "trim.app.center.sock", "trim.appcenter.sock", "appcenter.sock")
_APPCENTER_SOCKET_DIRS = ("/var/run", "/run", "/var/run/trim", "/run/trim",
                          "/usr/trim/var/run", "/tmp")
_APPCENTER_SOCKET_CACHE = {"path": "", "candidates": [], "ts": 0.0}


class _AppCenterConnectError(RuntimeError):
    """仅表示连不上 daemon（socket 不存在/拒绝连接），可换下一个候选路径重试。"""


def _is_unix_socket(path):
    try:
        return stat.S_ISSOCK(os.stat(path).st_mode)
    except OSError:
        return False


def _appcenter_socket_candidates():
    """枚举可能的应用中心 socket：不同 fnOS 版本、安装方式路径不一致，不能写死单一路径。"""
    now = time.time()
    cache = _APPCENTER_SOCKET_CACHE
    if now - cache["ts"] < 60:
        found = [p for p in cache["candidates"] if _is_unix_socket(p)]
        if cache["path"] in found:
            found.remove(cache["path"])
            found.insert(0, cache["path"])
        if found:
            return found
    cands = []
    env = (os.environ.get("APPCENTER_SOCK") or "").strip()
    if env:
        cands.append(env)
    for name in _APPCENTER_SOCKET_NAMES:
        for d in ("/var/run", "/run"):
            cands.append(os.path.join(d, name))
    cands.append(_APPCENTER_SOCKET)
    for d in _APPCENTER_SOCKET_DIRS:
        try:
            entries = os.listdir(d)
        except OSError:
            continue
        for name in entries:
            low = name.lower()
            full = os.path.join(d, name)
            if low.endswith(".sock") and "app" in low and "center" in low:
                cands.append(full)
            elif "app" in low and "center" in low and os.path.isdir(full):
                # 有些版本把 socket 放在 .../app.center/ 之类目录里
                try:
                    for sub in os.listdir(full):
                        if sub.lower().endswith(".sock"):
                            cands.append(os.path.join(full, sub))
                except OSError:
                    continue
    out = []
    for p in cands:
        if p not in out and _is_unix_socket(p):
            out.append(p)
    if cache["path"] in out:
        out.remove(cache["path"])
        out.insert(0, cache["path"])
    cache.update({"candidates": out, "ts": now})
    return list(out)


def _appcenter_socket_path():
    cands = _appcenter_socket_candidates()
    return cands[0] if cands else ""


def _appcenter_daemon_available():
    return bool(_appcenter_socket_path())


def _appcenter_rpc(path, payload, timeout=60, socket_path=""):
    """调用应用中心 daemon；连不上时依次尝试其它候选 socket，业务错误直接上抛。"""
    if socket_path:
        return _appcenter_rpc_once(path, payload, timeout, socket_path)
    last = None
    for sp in _appcenter_socket_candidates():
        try:
            data = _appcenter_rpc_once(path, payload, timeout, sp)
            _APPCENTER_SOCKET_CACHE.update({"path": sp, "ts": time.time()})
            return data
        except _AppCenterConnectError as e:
            last = e
    if last is not None:
        raise last
    raise RuntimeError("未找到 fnOS 应用中心 socket，请在应用中心手动安装安装包")


def _appcenter_rpc_once(path, payload, timeout, socket_path):
    conn = http.client.HTTPConnection("localhost", timeout=timeout)
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(socket_path)
        conn.sock = sock
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        conn.request("POST", path, body=body,
                     headers={"Content-Type": "application/json", "Content-Length": str(len(body))})
        resp = conn.getresponse()
        raw = resp.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            raise RuntimeError("应用中心响应过大: %s" % path)
        if resp.status != 200:
            raise RuntimeError("应用中心 HTTP %s: %s" % (resp.status, path))
        try:
            envelope = json.loads(raw.decode("utf-8"))
        except Exception:
            raise RuntimeError("应用中心返回了无法识别的响应: %s" % path)
        if not isinstance(envelope, dict):
            raise RuntimeError("应用中心返回了无法识别的响应: %s" % path)
        if "code" not in envelope:
            # 兼容不做 code/data 包装的 daemon 实现：响应本身就是数据
            return envelope
        code = _as_int(envelope.get("code"), -1)
        if code != 0:
            msg = str(envelope.get("msg") or envelope.get("message") or "")
            if not msg:
                # 无文案时回显响应原文，便于接口字段漂移后定位
                msg = raw.decode("utf-8", "replace")[:200] or path
            raise RuntimeError("应用中心返回错误 %s: %s" % (code, msg))
        data = envelope.get("data")
        return data if isinstance(data, dict) else {}
    except RuntimeError:
        raise
    except Exception as e:
        raise _AppCenterConnectError("连接 fnOS 应用中心失败: %s" % e)
    finally:
        conn.close()


def _appcenter_install_marker(fpk_path):
    # 旧 .appcenter 标记属于无效的 install-fpk 路径，不能阻止新升级通道补装修复。
    return fpk_path + ".appcenter-rpc"


def _write_appcenter_install_marker(fpk_path):
    """在提交升级前落标记；升级会终止本进程，不能等返回后再写。"""
    with open(_appcenter_install_marker(fpk_path), "w", encoding="utf-8") as f:
        f.write("%s\n%s\n" % (VERSION, time.strftime("%Y-%m-%d %H:%M:%S")))


def _appcenter_update_log(log_path, message):
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), message))
    except OSError:
        pass


_APPCENTER_TASK_STATES = {
    "pending": 0, "waiting": 0, "queued": 0, "created": 0,
    "running": 1, "processing": 1, "downloading": 1, "installing": 1, "upgrading": 1,
    "success": 2, "succeeded": 2, "finished": 2, "done": 2, "completed": 2,
    "failed": 3, "error": 3, "cancelled": 4, "canceled": 4,
}
# 提交升级后只做短时观察：升级会重启应用，不能让 HTTP 请求一直挂着等任务结束
_APPCENTER_UPGRADE_GRACE = 20


def _as_int(v, default=0):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _pick(data, keys, depth=2):
    """按顺序取第一个非空字段，并允许在嵌套字典里查找（各版 fnOS 响应层级不一致）。"""
    if not isinstance(data, dict):
        return None
    for k in keys:
        v = data.get(k)
        if v not in (None, "", [], {}):
            return v
    if depth > 0:
        for v in data.values():
            if isinstance(v, dict):
                got = _pick(v, keys, depth - 1)
                if got not in (None, "", [], {}):
                    return got
    return None


def _task_status(data):
    """解析应用中心任务状态：兼容数字状态码与常见状态词，未知返回 -1。"""
    for key in ("status", "state", "taskStatus"):
        v = data.get(key)
        if isinstance(v, bool):
            continue
        if isinstance(v, (int, float)):
            return int(v)
        if isinstance(v, str):
            s = v.strip().lower()
            if s.isdigit():
                return int(s)
            if s in _APPCENTER_TASK_STATES:
                return _APPCENTER_TASK_STATES[s]
    return -1


def _wait_appcenter_task(route, id_key, task_id, timeout, allow_pending=False):
    """轮询任务直到完成；allow_pending 时超时按「仍在进行」返回最近一次状态。"""
    deadline = time.monotonic() + timeout
    failures = 0
    last = {}
    while time.monotonic() < deadline:
        try:
            data = _appcenter_rpc(route, {id_key: task_id})
            failures = 0
        except RuntimeError:
            failures += 1
            if failures >= 5:
                raise
            time.sleep(2)
            continue
        last = data
        status = _task_status(data)
        if status == 2:
            return data
        if status not in (0, 1):
            detail = str(data.get("message") or data.get("outputText") or "")
            if status == 5:
                raise RuntimeError("应用中心已丢失升级任务状态，请先核对应用中心版本，勿重复安装")
            raise RuntimeError("应用中心任务失败（状态 %s）%s" %
                               (status, ("：" + detail) if detail else ""))
        time.sleep(1 if route == "/rpc/v1/download/status" else 2)
    if allow_pending:
        return last
    raise RuntimeError("等待应用中心任务完成超时")


def _appcenter_installed_version(info):
    """从 update/info 响应里尽力取出应用中心登记的当前版本，取不到返回空串。"""
    v = _pick(info, ("installedVersion", "installedVersionName", "currentVersion", "appVersion"))
    return str(v) if v not in (None, "") else ""


def _try_install_local_cli(fpk_path, app_name, version):
    """fnOS 1.2.1201+ daemon 会在后台拒掉 RPC 接受的任务（code=10900）。
    此时退而求其次走 appcenter-cli 命令行通道，它可能绕过那道后台授权检查。
    返回 (ok, message)。注意：install-local 对已装应用可能做卸载+重装，
    但 fnmonitor 的数据放在 @appdata 下，卸载不删数据。"""
    import subprocess
    cli_candidates = (
        "/usr/bin/appcenter-cli",
        "/usr/local/bin/appcenter-cli",
        "/usr/trim/bin/appcenter-cli",
        "/opt/appcenter-cli/bin/appcenter-cli",
        "/sbin/appcenter-cli",
        "appcenter-cli",                     # 兜底：PATH 里
    )
    cli_path = ""
    for c in cli_candidates:
        try:
            if os.path.isfile(c) and os.access(c, os.X_OK):
                cli_path = c
                break
        except OSError:
            continue
    if not cli_path:
        return False, "未找到 appcenter-cli 可执行文件"
    # 尝试两种子命令：install-local（整包安装，可能先卸后装）、install-fpk（已装应用仅输出 is installed）
    for sub in ("install-local", "install-fpk"):
        try:
            cmd = [cli_path, sub, fpk_path]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            out = (proc.stdout or "") + (proc.stderr or "")
            # install-fpk 对已装应用会输出 is installed 后退出（exit=2/非 0），没真正安装
            if sub == "install-fpk" and proc.returncode != 0 and "installed" in out.lower():
                continue
            if proc.returncode == 0:
                return True, "appcenter-cli %s 执行成功: %s" % (sub, out.strip()[:200])
        except subprocess.TimeoutExpired:
            return False, "appcenter-cli %s 超时" % sub
        except OSError as e:
            continue
    return False, "appcenter-cli 执行失败（所有子命令均返回非 0），最后输出: %s" % out.strip()[:300] if 'out' in dir() else "appcenter-cli 执行失败"


def _start_appcenter_upgrade(fpk_path, log_path):
    """通过应用中心原生升级通道更新已装应用，保留数据并同步登记版本。

    appcenter-cli install-fpk 对已安装应用只会输出 is installed 后退出；
    install-local 则可能先卸载再重装。daemon 的 update RPC 才是 Web UI 使用的
    数据保留升级链路。升级过程中 daemon 会停止并重启当前应用。
    """
    fpk_path = os.path.abspath(fpk_path)
    if not os.path.isfile(fpk_path):
        return False, "安装包不存在: %s" % fpk_path
    try:
        _appcenter_update_log(log_path, "开始暂存安装包: %s" % fpk_path)
        # 各版 daemon 对本地文件来源的命名不一致，逐个变体尝试（失败才换下一个）
        task, last_err = None, None
        for src in ("file", "local", None):
            payload = {"path": fpk_path}
            if src:
                payload["packageSourceType"] = src
            try:
                task = _appcenter_rpc("/rpc/v1/download/task", payload)
                break
            except RuntimeError as e:
                last_err = e
                _appcenter_update_log(log_path, "安装包暂存请求失败（source=%s）: %s" % (src or "-", e))
        if task is None:
            raise RuntimeError(str(last_err) if last_err else "应用中心未接受安装包暂存请求")
        download_id = str(_pick(task, ("downloadTaskId", "taskId", "downloadId", "id"), depth=1) or "")
        if not download_id:
            raise RuntimeError("应用中心未返回安装包暂存任务 ID")
        staged = _wait_appcenter_task("/rpc/v1/download/status", "downloadTaskId",
                                      download_id, timeout=180)
        app_name = str(_pick(staged, ("appName", "appname", "app_name")) or "")
        version = str(_pick(staged, ("version", "versionName", "appVersion")) or "")
        package_type = str(_pick(staged, ("packageType", "pkgType")) or "")
        if app_name not in ("fnmonitor", os.environ.get("TRIM_APPNAME") or "fnmonitor.appstore") \
                or not version or not package_type:
            raise RuntimeError("应用中心无法识别安装包内容")
        if _pick(staged, ("installed", "isInstalled")) is False:
            raise RuntimeError("fnmonitor 尚未安装，不能走应用内升级通道")

        _appcenter_update_log(log_path, "安装包暂存完成，执行升级前检查: %s" % version)
        info = _appcenter_rpc("/rpc/v1/update/info", {
            "appName": app_name, "updateVersion": version,
            "packageType": package_type, "language": "zh-CN"})
        _appcenter_update_log(log_path, "update/info 完整响应: %s" %
                              json.dumps(info, ensure_ascii=False)[:2000])
        installed_ver = _appcenter_installed_version(info)
        if installed_ver and _ver_tuple(installed_ver) >= _ver_tuple(version):
            msg = "应用中心登记版本已是 %s，无需重复升级" % installed_ver
            _appcenter_update_log(log_path, msg)
            return True, msg
        volume = _as_int(_pick(info, ("installedVolumeID", "installedVolumeId",
                                      "installVolumeID", "volumeID", "volumeId")), 0)
        if volume <= 0:
            raise RuntimeError("无法确定当前安装存储卷，已中止升级以保护现有数据")

        # 1. 从 update/info 响应里提取完整 systemParameters 默认值（fnOS 1.2.1201+
        #    对 update/task 做了严格校验——必须包含应用中心预设的全部 systemParameters
        #    字段，不能只发我们已知的少数几个）。
        info_sp = _pick(info, (
            "systemParameters", "defaultSystemParameters",
            "expectedSystemParameters", "requiredSystemParameters",
            "installParameters", "defaultParameters"), depth=3) or {}
        if not isinstance(info_sp, dict):
            info_sp = {}
        _appcenter_update_log(log_path, "update/info 返回 systemParameters 键: %s" %
                              (sorted(info_sp.keys()) if info_sp else "(空)"))

        def _build_system_parameters(vol_int, vol_str):
            sp = dict(info_sp)    # 从 daemon 预设值起步，保留其默认字段
            # 覆盖我们已知且必须的业务字段
            sp["agreedToProtocol"] = True
            sp["installVolumeID"] = vol_int
            sp["installVolumeId"] = vol_int
            sp["dataVolumeId"] = vol_int
            sp["immediateStart"] = False
            # 兼容 volume 字段被 fnOS 1.2.1201 改为字符串类型的情况：
            # 同时传 int 与 str 两种命名，哪个被实际校验用哪个
            sp.setdefault("installVolumeStr", vol_str)
            sp.setdefault("dataVolumeStr", vol_str)
            return sp

        vol_int = volume
        vol_str = str(volume)
        systemParameters = _build_system_parameters(vol_int, vol_str)

        update_payload = {
            "appName": app_name, "updateVersion": version,
            "packageType": package_type,
            "systemParameters": systemParameters,
            "customParameters": [], "language": "zh-CN"}

        task, task_submit_err = None, None
        # 第一次提交：完整合并后的 systemParameters
        try:
            _appcenter_update_log(log_path, "提交升级任务（systemParameters keys=%s）" %
                                  sorted(systemParameters.keys()))
            task = _appcenter_rpc("/rpc/v1/update/task", update_payload)
        except RuntimeError as e:
            task_submit_err = e
            _appcenter_update_log(log_path, "升级任务提交失败: %s" % e)

        # fnOS 1.2.1201 引入了 code=10900 作为「需要用户确认安装设置」类业务错误——
        # 不是 fatal error，而是 daemon 要求补齐某些参数。尝试从错误 data 里提取
        # daemon 返回的补充 systemParameters 后再重试一次。
        if task is None and task_submit_err:
            err_text = str(task_submit_err)
            if "10900" in err_text:
                _appcenter_update_log(log_path, "检测到 fnOS 1.2.1201+ 业务错误码 10900，尝试补齐参数重试")
                # 从错误消息里提取可能的补充 systemParameters（如果 daemon 带了的话）
                hint_sp = {}
                try:
                    m = re.search(r'\{.*"systemParameters"\s*:\s*(\{.*?\}).*\}', err_text, re.S)
                    if m:
                        hint_sp = json.loads(m.group(1))
                except Exception:
                    hint_sp = {}
                # 用 hint 里的字段覆盖现有 systemParameters 后重试
                if hint_sp:
                    _appcenter_update_log(log_path, "daemon 提示补充字段: %s" % sorted(hint_sp.keys()))
                    retry_sp = _build_system_parameters(vol_int, vol_str)
                    retry_sp.update(hint_sp)
                    update_payload["systemParameters"] = retry_sp
                    try:
                        task = _appcenter_rpc("/rpc/v1/update/task", update_payload)
                        _appcenter_update_log(log_path, "补齐参数后重试成功")
                    except RuntimeError as e2:
                        _appcenter_update_log(log_path, "重试仍失败: %s" % e2)
                        task_submit_err = e2
                else:
                    # 没拿到 daemon 的补充提示，10900 说明用户需要在应用中心 Web UI
                    # 手动确认安装设置（如授权目录、隐私协议等）。直接上抛特殊错误。
                    raise RuntimeError(
                        "应用中心返回错误 10900: 该 fnOS 版本要求在应用中心 Web UI "
                        "确认安装设置后才能自动升级；请先在应用中心手动升级一次，"
                        "或在应用中心设置页完成相关授权确认") from task_submit_err

        if task is None:
            raise task_submit_err

        task_id = str(_pick(task, ("taskId", "taskID", "id"), depth=1) or "")
        if not task_id:
            raise RuntimeError("应用中心未返回升级任务 ID，daemon 原始响应: %s" % task)
        _appcenter_update_log(log_path, "升级任务已提交: %s" % task_id)
        _appcenter_update_log(log_path, "update/task 原始响应: %s" %
                              json.dumps(task, ensure_ascii=False)[:1000])
        # 只观察一小段时间：能当场失败（状态 5/3）就回显；仍在进行则按已提交处理，
        # 由应用中心继续升级并重启应用，避免 HTTP 请求长时间挂起
        _wait_err = None
        try:
            done = _wait_appcenter_task("/rpc/v1/common/status", "taskId", task_id,
                                        timeout=_APPCENTER_UPGRADE_GRACE, allow_pending=True)
        except RuntimeError as e:
            _wait_err = e
            _appcenter_update_log(log_path, "任务状态轮询返回错误: %s" % e)
        if _wait_err is not None and "10900" in str(_wait_err):
            # fnOS 1.2.1201+ 的 daemon 会在后台把 RPC 接受的任务拒掉（code=10900），
            # 这是「需要用户确认安装设置」类业务错误，不是 fatal error。此时 taskId
            # 也会被 daemon 清空，daemon 要求走另一条通道（CLI install-local）或让
            # 用户在 Web UI 手动升级。
            _appcenter_update_log(log_path,
                                  "检测到 fnOS 1.2.1201+ daemon 后台拒单（10900），"
                                  "尝试 CLI install-local fallback")
            try:
                cli_ok, cli_msg = _try_install_local_cli(fpk_path, app_name, version)
                if cli_ok:
                    _appcenter_update_log(log_path,
                                          "CLI install-local fallback 成功: %s" % cli_msg)
                    return True, cli_msg + "，服务将自动重启…"
                _appcenter_update_log(log_path,
                                      "CLI install-local fallback 失败: %s" % cli_msg)
            except Exception as e3:
                _appcenter_update_log(log_path,
                                      "CLI install-local fallback 异常: %s" % e3)
            # CLI 也失败，给友好提示
            raise RuntimeError(
                "应用中心后台拒绝升级（code=10900）：该 fnOS 版本要求在应用中心 Web UI "
                "确认安装设置后才能自动升级；请先在应用中心手动升级一次。"
                " 错误详情: %s" % _wait_err) from _wait_err
        if _wait_err is not None:
            raise _wait_err
        if _task_status(done) == 2:
            msg = "fnOS 应用中心升级完成，应用登记版本已更新为 %s" % version
        else:
            msg = "升级任务已提交，飞牛应用中心正在升级到 %s（页面可能短暂断开）" % version
        _appcenter_update_log(log_path, msg)
        return True, msg + "，服务将自动重启…"
    except Exception as e:
        msg = "应用中心升级失败: %s" % e
        _appcenter_update_log(log_path, msg)
        return False, msg + "；可在应用中心手动安装: %s" % fpk_path


class UpdateManager:
    """基于 GitHub Releases 的在线更新：检查新版本、把安装包下载到 NAS（代理下载，
    解决浏览器直连 GitHub 慢的问题）。自动检查由采集线程按周期在后台线程中触发。

    供应链加固（v2.18.0）：
    - 每个安装包都必须有官方 SHA256：优先 GitHub Release 资产的 digest 字段；缺失时
      直连 raw.githubusercontent.com 读取仓库 fnpack.json 中该版本的 sha256（不走镜像）；
      两者都没有则拒绝下载 / 安装（fail-closed）。
    - 镜像只用于传输字节，下载结果校验通过才会落盘或发给浏览器。
    - 安装包名须精确匹配 fnmonitor-<版本>-<架构>.fpk；安全解包；安装互斥锁；拒绝降级 / 同版本重装。"""

    def __init__(self, data_dir):
        self.data_dir = data_dir
        self._lock = threading.Lock()
        self._install_lock = threading.Lock()
        self._job = None
        self._last_check = 0.0
        self._cache = None            # 最近一次 check() 完整结果（30 分钟缓存）
        self._status = {"last_check": "", "latest": "", "has_update": False,
                        "downloading": False, "installing": False, "downloaded_file": "",
                        "download_dir": "", "error": ""}
        self._upgrade_submitted = False   # 升级已交给应用中心，等待其重启应用
        self.config = {}              # 由 MonitorApp 启动时注入，用于读取 update_autoclean / update_download_dir

    def _config_get(self, key, default=None):
        try:
            v = (self.config or {}).get(key, default)
            return default if v is None else v
        except Exception:
            return default

    def _cleanup_old_pkgs(self, keep_path):
        """issue #48：清理保存目录里除 keep_path 外的全部 fnmonitor-*.fpk 旧包。
        只扫两个位置：自定义保存目录 + 默认 update/ 目录。"""
        import glob
        keep = os.path.abspath(keep_path or "")
        dirs = set()
        ddir = self._config_get("update_download_dir", "")
        if ddir and os.path.isabs(ddir):
            dirs.add(ddir)
        dirs.add(self.update_dir())
        removed = 0
        total_bytes = 0
        for d in dirs:
            if not os.path.isdir(d):
                continue
            for p in glob.glob(os.path.join(d, "fnmonitor-*.fpk")):
                try:
                    ap = os.path.abspath(p)
                    if ap == keep:
                        continue
                    sz = os.path.getsize(ap)
                    os.remove(ap)
                    removed += 1
                    total_bytes += sz
                except Exception:
                    continue
        if removed:
            print("[fnmonitor] 已清理 %d 个旧更新包（释放 %.1f MB）" % (removed, total_bytes / 1048576.0))

    # ---- 工具 ----
    def detect_arch(self):
        """本机架构 -> 安装包平台名（x86 / arm）。"""
        try:
            m = os.uname().machine.lower()
        except Exception:
            m = ""
        return "arm" if ("aarch64" in m or m.startswith("arm")) else "x86"

    def update_dir(self):
        return os.path.join(self.data_dir, "update")

    def status(self):
        with self._lock:
            return dict(self._status)

    def _fnpack_sha256(self, version, arch):
        """从仓库 fnpack.json（直连 raw.githubusercontent.com，不经镜像）读取指定版本的 sha256。"""
        url = "https://raw.githubusercontent.com/%s/main/fnpack.json" % UPDATE_REPO
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "fnmonitor"})
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read(4 * 1024 * 1024).decode("utf-8", "ignore"))
            for app in (data.get("apps") or {}).values():
                rel = ((app or {}).get("releases") or {}).get(version) or {}
                sha = str(((rel.get("packages") or {}).get(arch) or {}).get("sha256") or "").lower()
                if _SHA256_RE.match(sha):
                    return sha
        except Exception:
            pass
        return ""

    # ---- 检查 ----
    def check(self, force=False):
        """查询 GitHub 最新 Release。结果缓存 30 分钟；force=True 跳过缓存。"""
        with self._lock:
            if not force and self._cache and time.time() - self._last_check < 1800:
                return dict(self._cache)
        arch = self.detect_arch()
        info = {"ok": False, "current": VERSION, "arch": arch, "latest": "",
                "has_update": False, "notes": "", "published_at": "", "html_url":
                "https://github.com/%s/releases/latest" % UPDATE_REPO,
                "asset": None, "error": ""}
        try:
            req = urllib.request.Request(
                "https://api.github.com/repos/%s/releases/latest" % UPDATE_REPO,
                headers={"Accept": "application/vnd.github+json", "User-Agent": "fnmonitor"})
            with urllib.request.urlopen(req, timeout=10) as r:
                rel = json.loads(r.read(8 * 1024 * 1024).decode("utf-8", "ignore"))
            latest = str(rel.get("tag_name") or "").lstrip("vV")
            if not re.match(r"^\d+(\.\d+){1,3}$", latest):
                raise ValueError("Release 版本号格式异常: %s" % latest[:40])
            info["ok"] = True
            info["latest"] = latest
            # 版本未知（manifest 缺失）时不判定「有新版本」，避免哨兵值恒小于线上版本而误报
            info["has_update"] = VERSION != "0.0.0" and _ver_tuple(latest) > _ver_tuple(VERSION)
            info["notes"] = str(rel.get("body") or "")[:3000]
            info["published_at"] = str(rel.get("published_at") or "")[:40]
            hu = str(rel.get("html_url") or "")
            if hu.startswith("https://github.com/"):
                info["html_url"] = hu
            # 只接受精确命名的当前架构安装包（去掉旧版「任一同平台包」兜底）
            want = "fnmonitor-%s-%s.fpk" % (latest, arch)
            for a in rel.get("assets") or []:
                if str(a.get("name")) == want:
                    url = str(a.get("browser_download_url") or "")
                    if not url.startswith("https://github.com/"):
                        break
                    digest = str(a.get("digest") or "").lower()
                    digest = digest[7:] if digest.startswith("sha256:") else ""
                    src = "github"
                    if not _SHA256_RE.match(digest):
                        digest, src = self._fnpack_sha256(latest, arch), "fnpack.json"
                    info["asset"] = {"name": want, "size": int(a.get("size") or 0),
                                     "download_url": url,
                                     "digest": digest if _SHA256_RE.match(digest or "") else "",
                                     "digest_source": src if digest else ""}
                    break
        except Exception as e:
            info["error"] = str(e)[:300]
        with self._lock:
            self._cache = dict(info)
            self._last_check = time.time()
            st = self._status
            st["error"] = info["error"]
            if info["ok"]:
                st["latest"] = info["latest"]
                st["has_update"] = info["has_update"]
                st["last_check"] = time.strftime("%Y-%m-%d %H:%M:%S")
        return info

    # ---- 下载（镜像传输 + 官方 SHA256 校验） ----
    def fetch_verified(self, asset):
        """依次尝试直连 / 各镜像下载安装包到内存，SHA256 与官方值一致才返回。
        返回 (bytes, None) 或 (None, 错误信息)。"""
        expect = str((asset or {}).get("digest") or "").lower()
        if not _SHA256_RE.match(expect):
            return None, "缺少官方 SHA256 校验值（Release digest 与 fnpack.json 均未提供），已拒绝下载"
        url = (asset or {}).get("download_url") or ""
        if not url.startswith("https://github.com/"):
            return None, "安装包下载地址异常"
        last = "下载失败"
        with self._lock:
            self._status["downloading"] = True
        try:
            for m in GH_MIRRORS:
                try:
                    with _gh_open(url, timeout=60, mirrors=[m]) as r:
                        buf = io.BytesIO()
                        while True:
                            chunk = r.read(65536)
                            if not chunk:
                                break
                            buf.write(chunk)
                            if buf.tell() > MAX_PACKAGE_BYTES:
                                raise ValueError("安装包体积异常")
                    data = buf.getvalue()
                    if hmac.compare_digest(hashlib.sha256(data).hexdigest(), expect):
                        return data, None
                    last = "安装包 SHA256 校验失败（%s）" % ("直连" if not m else "镜像 " + m)
                except Exception as e:
                    last = str(e)[:200]
            return None, last
        finally:
            with self._lock:
                self._status["downloading"] = False

    @staticmethod
    def _dest_allowed(ddir, default_dir):
        """NAS 下载目录只允许：默认 数据目录/update，或存储池/挂载目录下的路径。"""
        if not os.path.isabs(ddir):
            return False
        rp = os.path.realpath(ddir)
        if rp == os.path.realpath(default_dir):
            return True
        # 存储池编号随机器不同，按当前机器实际挂载点判断，不写死 /vol1
        roots = list(_vol_mounts()) + ["/mnt", "/media", "/run/media", "/srv"]
        for root in roots:
            root = os.path.realpath(root).rstrip("/")
            if root and (rp == root or rp.startswith(root + "/")):
                return True
        return False

    def download_to_nas(self, asset, dest_dir=None):
        """把安装包下载并校验后保存到指定目录（默认 数据目录/update/）。返回 (成功?, 文件路径/错误)。"""
        name = (asset or {}).get("name") or ""
        if not re.match(r"^fnmonitor-[0-9.]+-(x86|arm)\.fpk$", name):
            return False, "安装包文件名异常"
        ddir = dest_dir or self.update_dir()
        if not self._dest_allowed(ddir, self.update_dir()):
            return False, "保存目录须为存储池下的绝对路径（如 /vol1/更新包）"
        data, err = self.fetch_verified(asset)
        if data is None:
            return False, err
        final = os.path.join(ddir, name)
        tmp = final + ".tmp"
        try:
            os.makedirs(ddir, exist_ok=True)
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, final)
            if dest_dir is None:  # 仅记录默认目录的下载状态
                with self._lock:
                    self._status["downloaded_file"] = final
                    self._status["download_dir"] = ddir
            return True, final
        except Exception as e:
            try:
                os.remove(tmp)
            except Exception:
                pass
            return False, str(e)

    # ---- 一键更新：检查 → 下载校验 → 安装（互斥、拒绝降级） ----
    def install_latest(self, force_check=False, dest_dir=None):
        if self._upgrade_submitted:
            return {"ok": True, "note": "升级已提交，飞牛应用中心正在重启应用，请稍后刷新页面"}
        if not self._install_lock.acquire(blocking=False):
            return {"ok": False, "error": "正在安装更新，请稍候"}
        try:
            with self._lock:
                self._status["installing"] = True
            info = self.check(force=force_check)
            if not info.get("ok"):
                return {"ok": False, "error": info.get("error") or "检查更新失败"}
            if _ver_tuple(info.get("latest")) <= _ver_tuple(VERSION):
                return {"ok": False, "error": "当前已是最新版本（%s），不执行降级或重复安装" % VERSION}
            asset = info.get("asset")
            if not asset:
                return {"ok": False, "error": "Release 中未找到 %s 平台安装包" % info.get("arch")}
            ok, fpk = self.download_to_nas(asset, dest_dir=dest_dir)
            if not ok:
                return {"ok": False, "error": "下载失败: %s" % fpk}
            ok, msg = self.install_fpk(fpk, expect_sha256=asset.get("digest"))
            if ok:
                # issue #48：安装成功后清理保存目录里的旧版本 fpk（保留当前刚安装的包），
                # 避免 /vol1/@appdata/fnmonitor 下越积越多。用户可在设置里关掉。
                try:
                    if self._config_get("update_autoclean", 1):
                        self._cleanup_old_pkgs(fpk)
                except Exception:
                    traceback.print_exc()
                self._upgrade_submitted = True
                return {"ok": True, "note": msg, "version": info.get("latest")}
            return {"ok": False, "error": msg}
        finally:
            with self._lock:
                self._status["installing"] = False
            self._install_lock.release()

    def start_auto_job(self, autoupdate, autodownload, dest_dir=None):
        """采集线程调用：在后台线程执行自动检查 / 下载 / 安装，已有任务在跑则跳过。"""
        if self._job and self._job.is_alive():
            return

        def _run():
            try:
                uinfo = self.check(force=True)
                if uinfo.get("has_update") and uinfo.get("asset"):
                    if autoupdate:
                        self.install_latest(dest_dir=dest_dir)
                    elif autodownload and not self.downloaded_path():
                        self.download_to_nas(uinfo["asset"], dest_dir=dest_dir)
            except Exception:
                traceback.print_exc()

        self._job = threading.Thread(target=_run, name="fnmonitor-update", daemon=True)
        self._job.start()

    # ---- 自动安装（fnOS 走应用中心原生升级通道；非 fnOS 开发环境保留直接解包兜底） ----
    def install_fpk(self, fpk_path, expect_sha256=None):
        """通过应用中心 daemon 执行数据保留升级，同步版本记录与生命周期回调。"""
        import shutil
        import sys
        import tarfile
        if expect_sha256:
            h = hashlib.sha256()
            try:
                with open(fpk_path, "rb") as f:
                    for chunk in iter(lambda: f.read(65536), b""):
                        h.update(chunk)
            except Exception as e:
                return False, "读取安装包失败: %s" % e
            if not hmac.compare_digest(h.hexdigest(), str(expect_sha256).lower()):
                return False, "安装包 SHA256 校验失败，已拒绝安装"
        if _appcenter_daemon_available():
            try:
                _write_appcenter_install_marker(fpk_path)
            except OSError:
                pass
            log_path = os.path.join(self.data_dir, "update", "appcenter-install.log")
            return _start_appcenter_upgrade(fpk_path, log_path)
        # 判定为 fnOS 就绝不直接覆盖安装（不同机型安装目录/启动方式不同，覆盖后登记版本不会刷新）
        fnos_markers = ("/var/apps", "/usr/trim", "/usr/trim/var/apps")
        if os.name != "nt" and (os.environ.get("TRIM_APPDEST")
                                or any(os.path.isdir(x) for x in fnos_markers)):
            return False, "未找到 fnOS 应用中心升级通道，已停止直接覆盖安装；请在应用中心手动安装: %s" % fpk_path
        app_dir = os.path.dirname(os.path.abspath(__file__))       # 应用安装目录（NAS 上 server.py 平铺于 TRIM_APPDEST）
        tmp = os.path.join(self.data_dir, "update", "_extract")
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp, exist_ok=True)
        try:
            # fpk 结构：app.tgz（app 内容压缩包）+ cmd/ + manifest，均为平铺
            with tarfile.open(fpk_path, "r:*") as t:
                _safe_extract(t, tmp)
            inner = os.path.join(tmp, "app.tgz")
            if os.path.isfile(inner) and not os.path.islink(inner):
                app_src = os.path.join(tmp, "app")
                os.makedirs(app_src, exist_ok=True)
                with tarfile.open(inner, "r:*") as t2:
                    _safe_extract(t2, app_src)                     # server.py、ui/ 等平铺在内
            else:
                app_src = tmp if os.path.exists(os.path.join(tmp, "server.py")) else None
            if not app_src or not os.path.exists(os.path.join(app_src, "server.py")):
                shutil.rmtree(tmp, ignore_errors=True)
                return False, "fpk 包内未找到 app 内容（app.tgz）"
            if not os.path.exists(os.path.join(tmp, "manifest")):
                shutil.rmtree(tmp, ignore_errors=True)
                return False, "fpk 包内缺少 manifest"
        except Exception as e:
            shutil.rmtree(tmp, ignore_errors=True)
            return False, "安装包解压失败: %s" % e
        # 备份当前 app/，失败可回滚。
        # 不能放在应用目录同级：fnOS 会把带 manifest/cmd 的目录当成一个应用扫描出来，
        # 遗留的 fnmonitor.bak 会在应用管理里显示成幽灵应用，所以放到数据目录下。
        bak = os.path.join(self.data_dir, "update", "_rollback")
        shutil.rmtree(bak, ignore_errors=True)
        try:
            os.makedirs(os.path.dirname(bak), exist_ok=True)
            shutil.copytree(app_dir, bak)
        except Exception as e:
            shutil.rmtree(tmp, ignore_errors=True)
            return False, "备份当前程序失败: %s" % e
        try:
            # 覆盖 app 目录内容（保留旧 __pycache__ 无碍，编译校验以新源码为准）
            shutil.copytree(app_src, app_dir, dirs_exist_ok=True)
            for item in ("manifest", "cmd", "ICON.PNG"):
                s = os.path.join(tmp, item)
                if not os.path.exists(s):
                    continue
                d = os.path.join(app_dir, item)  # 覆盖到应用目录内；此前误写上级目录导致管理中心读到的 manifest 版本不更新
                if os.path.isdir(s):
                    shutil.copytree(s, d, dirs_exist_ok=True)
                else:
                    shutil.copy2(s, d)
            # 清掉旧字节码避免 Python 误用缓存，再对新代码做语法自检，失败自动回滚
            pycache = os.path.join(app_dir, "__pycache__")
            shutil.rmtree(pycache, ignore_errors=True)
            import py_compile
            py_compile.compile(os.path.join(app_dir, "server.py"), doraise=True)
        except Exception as e:
            shutil.rmtree(app_dir, ignore_errors=True)
            shutil.copytree(bak, app_dir)
            shutil.rmtree(tmp, ignore_errors=True)
            return False, "安装失败已回滚: %s" % e
        # 安装成功，删除备份，避免长期占用空间与误留回滚目录
        shutil.rmtree(bak, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)
        # 把新 manifest / 图标同步到全部候选注册目录，否则应用中心读到的仍是旧
        # manifest，版本号不刷新（详见 sync_app_registry）
        try:
            _synced = sync_app_registry(app_dir)
            if _synced:
                print("[fnmonitor] 应用注册目录已同步: %s" % "、".join(_synced))
        except Exception as e:
            print("[fnmonitor] 应用注册目录同步失败: %s" % e)
        # 升级包会覆盖 app/ui/config（type 固定为 iframe）；open_mode 不再回写
        # ui/config，打开方式由前端在 iframe 内按 /api/config 的 open_mode 自动决定；
        # 监听端口若被覆盖回默认值，进程重启后的启动逻辑会重新同步。
        # 延迟替换进程重启（先让 HTTP 响应送达前端）
        def _restart():
            try:
                os.execv(sys.executable, [sys.executable] + sys.argv)
            except Exception:
                os._exit(3)  # 兜底：退出交由系统服务拉起
        timer = threading.Timer(1.5, _restart)
        timer.daemon = False
        timer.start()
        return True, "新版本已安装，服务正在重启…"

    def downloaded_path(self):
        with self._lock:
            return self._status.get("downloaded_file") or ""


def _reinstall_legacy_update(updater):
    """旧版直接解包升级后，用留下的已校验 FPK 补走一次原生升级。

    新代码第一次随旧版内置更新启动时，应用中心记录仍可能停留在升级前版本。
    每个 FPK 只补装一次，避免升级失败或服务重启造成循环。
    """
    if not re.match(r"^\d+\.\d+\.\d+$", VERSION or ""):
        return False, ""
    if not _appcenter_daemon_available():
        return False, ""
    name = "fnmonitor-%s-%s.fpk" % (VERSION, updater.detect_arch())
    fpk_path = os.path.join(updater.update_dir(), name)
    if not os.path.isfile(fpk_path) or os.path.exists(_appcenter_install_marker(fpk_path)):
        return False, ""
    try:
        _write_appcenter_install_marker(fpk_path)
    except OSError as e:
        return False, "记录应用中心升级状态失败: %s" % e
    log_path = os.path.join(updater.update_dir(), "appcenter-install.log")
    ok, msg = _start_appcenter_upgrade(fpk_path, log_path)
    if ok:
        return True, "检测到旧版直接覆盖升级，已通过应用中心原生升级刷新登记版本"
    return False, msg


# ---------------------------------------------------------------------------
# HTTP 服务
# ---------------------------------------------------------------------------
class MonitorApp:
    def __init__(self, data_dir, config, host="0.0.0.0", port=8777, cfg_dir=None):
        self.data_dir = data_dir
        self._cfg_dir = cfg_dir or data_dir  # 配置（config.json）固定写默认目录，data_dir 只存数据文件
        self.config = config
        self.host = host
        self.port = port
        self.updater = UpdateManager(data_dir)  # 在线更新（须先于 Collector 创建）
        self.updater.config = config             # issue #48：让 updater 能读 update_autoclean / update_download_dir
        self.vms = VmMonitor()   # 虚拟机：按需采集（只在打开虚拟机页时轮询）；共享给 Collector 供定时报告现采
        self.collector = Collector(data_dir, config, cfg_dir=self._cfg_dir, updater=self.updater, vms=self.vms)
        self.www_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "www")
        self.db_path = os.path.join(data_dir, "monitor.db")
        self._weather_cache = None
        # ---- API 响应缓存：多客户端轮询时复用，避免重复查库 / 序列化（CPU 优化核心之一） ----
        self._overview_bytes = b""
        self._overview_ts = 0.0
        self._sysinfo_cache = None
        self._sysinfo_ts = 0.0
        self._hist_cache = {}
        self._weather_ts = 0.0
        # 流量/功耗统计 API 缓存（5s TTL，同 overview 模式）
        self._traffic_cache = None
        self._traffic_ts = 0.0
        self._power_stats_cache = None
        self._power_stats_ts = 0.0
        self._daily_cache = {}   # days → (ts, 每日汇总)，60 秒复用
        self._disk_standby_cache = None
        self._disk_standby_ts = 0.0
        # ---- 登录鉴权：会话持久化到 配置目录/sessions.json（0600，只存 sid 哈希），内存缓存加速校验 ----
        self._sessions = {}
        self._sessions_lock = threading.RLock()
        self.limiter = LoginLimiter()
        self._load_sessions()
        self._static_cache = {}
        self._export_sem = threading.BoundedSemaphore(2)   # 报告 / 导出并发上限
        self._apps_refresh_ts = 0.0
        # P3: fnOS 日志事件监控 runtime（由 main() 创建后通过 set_monitor_runtime 注入）
        self._monitor_runtime = None

    def set_monitor_runtime(self, runtime):
        """main() 里创建 MonitorRuntime 后注入，供 api_monitor_save 重启用。"""
        self._monitor_runtime = runtime

    def restart_monitor_runtime(self, cfg):
        """保存 monitor 配置后调用：停旧 runtime → 启新 runtime。
        实际启停放到后台线程：停止轮询器要等 journalctl / docker 事件读取退出，
        同步做会让「点击保存」卡 3 秒左右。"""
        if not _MONITOR_RUNTIME_AVAILABLE:
            return False
        if getattr(self, "_monitor_restarting", False):
            # 上一次重启还没收尾：配置已落盘，本次忽略即可
            return True
        self._monitor_restarting = True
        # 重启期间再次保存：记住最新配置，后台线程收尾时用最新的
        self._monitor_pending_cfg = cfg

        def _do_restart():
            try:
                rt = self._monitor_runtime
                if rt is not None:
                    try:
                        rt.stop()
                    except Exception:
                        pass
                cursor_dir = os.path.join(self.data_dir, "cursor")
                os.makedirs(cursor_dir, exist_ok=True)
                latest_cfg = getattr(self, "_monitor_pending_cfg", cfg) or {}

                def _notify(t, b):
                    try:
                        # 通知渠道在 notify.json（不是 config.json），必须现读
                        _ok, _res = notify_send_all(notify_load(self.data_dir), t, b)
                        if not _ok:
                            print("[fnmonitor] 日志事件推送失败：%s" % (_res,))
                    except Exception as _ne:
                        print("[fnmonitor] 日志事件推送异常：%s" % _ne)

                new_rt = _monitor_runtime_mod.MonitorRuntime(
                    cursor_dir=cursor_dir,
                    notify_fn=_notify,
                    cfg=latest_cfg,
                )
                new_rt.start()
                self._monitor_runtime = new_rt
                print("[fnmonitor] 日志事件监控运行时已重启（后台完成）")
            except Exception as exc:
                print("[fnmonitor] monitor runtime 重启失败：%s" % exc)
            finally:
                self._monitor_restarting = False

        threading.Thread(target=_do_restart, name="MonitorRestart", daemon=True).start()
        return True

    def make_handler(self):
        app = self

        # ------------------------------------------------------------------
        # 请求安全规则（v2.18.0）
        # 1) Host 策略（防 DNS rebinding）：未启用登录口令时，Host 必须是 IP 字面量 /
        #    localhost / 单标签主机名 / .local .lan .home .internal .localdomain 等局域网
        #    后缀，否则 403（API 返回 JSON，页面返回中文说明页）；启用口令后任意 Host 均可。
        # 2) CSRF：所有改变状态的接口只接受 POST，且必须同时满足
        #    Content-Type: application/json、请求头 X-FNM-Request: 1，否则 403 JSON。
        #    自定义请求头会强制跨站请求走 CORS 预检，而本服务从不放行 CORS；不比对 Origin
        #    （飞牛官方 app 与反向代理会改写 Host，见 _csrf_reject_reason）。
        #    GET 只用于读取（例外：/api/update/download?to=browser 仅流式回传已校验的安装包）。
        # 3) 资源上限：请求体 ≤ 1 MiB（超出 413，不读取）；空闲长连接 30 秒超时；
        #    并发连接（处理线程）总数与单 IP 数量有上限，超出直接 503（见 BoundedHTTPServerMixin）。
        # ------------------------------------------------------------------
        CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
               "img-src 'self' data:; connect-src 'self'; frame-ancestors *")
        POST_ONLY = {"/api/auth/password", "/api/auth/setup", "/api/auth/logout", "/api/docker/action",
                     "/api/vm/action", "/api/config/save", "/api/update/install",
                     "/api/notify/save", "/api/notify/test", "/api/notify/report_test", "/api/disk_scan/now",
                     "/api/idrac/save", "/api/idrac/test", "/api/idrac/refresh",
                     "/api/scan_log/clear",
                     "/api/ups/save"}

        class Handler(BaseHTTPRequestHandler):
            # HTTP/1.1 长连接：浏览器复用 TCP 连接，避免每请求新建线程；timeout 保证空闲连接
            # 30 秒内回收（并发连接数另有上限）
            protocol_version = "HTTP/1.1"
            # 长连接下必须关闭 Nagle：否则小响应要等对端延迟 ACK，每个请求白等约 40ms（浏览器轮询全走长连接）
            disable_nagle_algorithm = True
            timeout = 30
            server_version = "fnMonitor"
            sys_version = ""
            # 统一网关路径前缀：fnOS 统一网关把 /app/<appname>/... 转发到 Unix Socket。
            # Handler 收到网关请求后先 strip 掉该前缀，后续路由判断完全复用。
            # 动态读取 TRIM_APPNAME，避免硬编码包名导致 404。

            # ---- 关键 override：让 Handler 同时兼容 TCP 和 Unix Socket ----
            # BaseHTTPRequestHandler 继承 StreamRequestHandler，后者 setup() 里在
            # disable_nagle_algorithm=True 时调 setsockopt(IPPROTO_TCP, TCP_NODELAY)。
            # Python 3.11 的 UnixStreamServer（继承 TCPServer）走同一套 RequestHandler，
            # 但 Unix Socket 不支持 IPPROTO_TCP，会抛 OSError 95。try/except 掉即可。
            def setup(self):
                self.connection = self.request
                if self.timeout is not None:
                    self.connection.settimeout(self.timeout)
                if self.disable_nagle_algorithm:
                    try:
                        self.connection.setsockopt(
                            socket.IPPROTO_TCP, socket.TCP_NODELAY, True)
                    except (OSError, ValueError):
                        pass  # Unix Socket / 非 TCP socket 不支持，忽略
                self.rfile = self.connection.makefile('rb', self.rbufsize)
                if self.wbufsize == 0:
                    from socketserver import _SocketWriter
                    self.wfile = _SocketWriter(self.connection)
                else:
                    self.wfile = self.connection.makefile('wb', self.wbufsize)

            # ---- 公共：安全头 / 发送 ----
            def end_headers(self):
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "same-origin")
                self.send_header("Content-Security-Policy", CSP)
                super().end_headers()

            @property
            def client_ip(self):
                return norm_ip(self.client_address[0] if self.client_address else "")

            @property
            def via_gateway(self):
                """是否来自统一网关。
                fnOS 网关已校验用户登录态，无需再要求应用自己的口令。

                判定不能只看 client_address：网关回退为 TCP 回源连应用端口时，
                client_address 是 127.0.0.1（例如安装时 socket 尚未创建、
                fnOS 一次性快照 gateway_socket 留空的场景），单看传输方式会把
                网关请求误判为独立访问，要求应用 cookie 会话——而浏览器在网关
                iframe 里存不下应用自己的 fnmp_sid，导致「输入密码后又被踢回
                登录页」的死循环。因此与 _host_ok 一致，优先以网关注入的
                X-Trim-* 请求头为准，传输方式作为兜底。"""
                if self.headers.get("X-Trim-Userid") or self.headers.get("X-Trim-Username"):
                    return True
                if self.client_address is None:
                    return True
                if isinstance(self.client_address, tuple):
                    return not self.client_address[0]
                # Unix Socket：client_address 是空字符串
                return not self.client_address

            @property
            def GATEWAY_PREFIX(self):
                """网关前缀：/app/fnmonitor（不含点号，符合官方规范）"""
                return "/app/fnmonitor"

            def _accepts_gzip(self):
                return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

            def _send(self, status, body, ctype, headers=None, cache="no-store", compress=True):
                gz = False
                if compress and len(body) > 1024 and self._accepts_gzip():
                    body = gzip.compress(body, 5)
                    gz = True
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                if cache:
                    self.send_header("Cache-Control", cache)
                if compress:
                    self.send_header("Vary", "Accept-Encoding")
                if gz:
                    self.send_header("Content-Encoding", "gzip")
                for k, v in (headers or []):
                    self.send_header(k, v)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def _json(self, obj, status=200, cookie=None, headers=None):
                """发送 JSON。cookie=(sid, max_age) 设置会话；cookie="clear" 清除。"""
                hdrs = list(headers or [])
                if cookie == "clear":
                    hdrs.append(("Set-Cookie", "fnmp_sid=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"))
                elif cookie:
                    hdrs.append(("Set-Cookie", "fnmp_sid=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax"
                                 % (cookie[0], cookie[1])))
                self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                           "application/json; charset=utf-8", hdrs)

            def _send_bytes(self, body):
                self._send(200, body, "application/json; charset=utf-8")

            def _download(self, body, ctype, filename):
                self._send(200, body, ctype, [("Content-Disposition", 'attachment; filename="%s"' % filename)],
                           compress=False)

            def _download_stream(self, chunks, ctype, filename):
                """分块传输（Transfer-Encoding: chunked）流式下载，内存占用与数据量无关。"""
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Disposition", 'attachment; filename="%s"' % filename)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                try:
                    pending = []
                    size = 0
                    for c in chunks:
                        if not c:
                            continue
                        pending.append(c)
                        size += len(c)
                        if size >= 65536:
                            data = b"".join(pending)
                            self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
                            pending, size = [], 0
                    if pending:
                        data = b"".join(pending)
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
                    self.wfile.write(b"0\r\n\r\n")
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True
                except Exception:
                    traceback.print_exc()
                    self.close_connection = True   # 已发出部分数据：只能断开连接

            def _serve_html(self, name):
                """静态页面：no-store 彻底禁缓存 + gzip。
                fnOS 统一网关/中继/直连 三种场景下前端需要 GW_PREFIX 检测，
                浏览器缓存旧版 HTML 会导致 API 请求根路径 → 404。"""
                ent = app._static_entry(name)
                if ent is None:
                    self.send_error(404, "Not Found")
                    return
                body, gz, _ = ent
                use_gz = gz is not None and self._accepts_gzip()
                data = gz if use_gz else body
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                self.send_header("Pragma", "no-cache")
                self.send_header("Vary", "Accept-Encoding")
                if use_gz:
                    self.send_header("Content-Encoding", "gzip")
                self.end_headers()
                self.wfile.write(data)

            def _deny(self, status, code, message, path):
                self.close_connection = True  # 可能有未读取的请求体，不复用连接
                if path.startswith("/api/") or self.command == "POST":
                    self._json({"ok": False, "error": code, "message": message}, status=status)
                else:
                    self._send(status, HOST_BLOCKED_HTML if code == "host_not_allowed" else
                               ("<h3>%s</h3>" % message).encode("utf-8"), "text/html; charset=utf-8")

            def _host_ok(self):
                # 统一网关请求已过 fnOS 登录态校验，带 X-Trim-* Header，
                # 跳过本应用自己的 Host 白名单（网关 Host 是门户域名，不一定是局域网）
                if self.headers.get("X-Trim-Userid") or self.headers.get("X-Trim-Username"):
                    return True
                if app._auth_required():
                    return True
                return host_is_lan(self.headers.get("Host") or "")

            def _unauthorized(self, path):
                if path.startswith("/api/"):
                    self._json({"ok": False, "error": "未登录", "auth_required": True}, status=401)
                else:
                    self.send_error(401, "Unauthorized")

            def _wrap(self, fn):
                try:
                    fn()
                except (BrokenPipeError, ConnectionResetError, socket.timeout):
                    self.close_connection = True
                except Exception:
                    traceback.print_exc()
                    try:
                        self.send_error(500)
                    except Exception:
                        pass

            def do_GET(self):
                self._wrap(self._handle)

            def do_POST(self):
                self._wrap(self._handle_post)

            # ---- GET：只读接口 ----
            def _handle(self):
                parsed = urlparse(self.path)
                path = parsed.path
                # 统一网关入口：/app/fnmonitor/xxx → /xxx，保持原有路由不变
                if path == self.GATEWAY_PREFIX:
                    path = "/"
                elif path.startswith(self.GATEWAY_PREFIX + "/"):
                    path = path[len(self.GATEWAY_PREFIX):]
                qs = parse_qs(parsed.query)

                if not self._host_ok():
                    self._deny(403, "host_not_allowed", "通过域名访问前请先在局域网内开启登录口令", path)
                    return
                # 改变状态的接口不接受 GET（前端收到 405 才回退旧接口）
                if path in POST_ONLY or (path == "/api/update/download"
                                         and (qs.get("to") or ["nas"])[0] != "browser"):
                    self._json({"ok": False, "error": "method_not_allowed", "message": "该接口仅支持 POST"},
                               status=405, headers=[("Allow", "POST")])
                    return

                # ---- 鉴权：登录页与登录接口始终可访问（无需会话） ----
                if path == "/login.html":
                    self._serve_html("login.html")
                    return
                if path == "/api/auth/session":
                    self._json(app.api_auth_session(self.headers))
                    return
                if path == "/api/auth/config":
                    self._json(app.api_auth_config())
                    return
                # ---- 鉴权拦截：启用口令且未登录时，HTML 跳登录页 / API 返 401 ----
                if not app._check_auth(self.headers, via_gateway=self.via_gateway):
                    if path in ("/", "/index.html"):
                        self._serve_html("login.html")
                        return
                    self._unauthorized(path)
                    return

                if path in ("/", "/index.html"):
                    self._serve_html("index.html")
                    return
                if path == "/favicon.ico":
                    self.send_response(204)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if path == "/api/overview":
                    self._send_bytes(app.api_overview())
                    return
                if path == "/api/smart":
                    # 按需读取单盘 SMART 明细：只在详情面板打开时由前端调用
                    self._json(app.api_smart((qs.get("dev") or [""])[0]))
                    return
                if path == "/api/disk_health":
                    # 盘位健康分级：只读巡检缓存，不触发 smartctl
                    self._json(app.api_disk_health())
                    return
                if path == "/api/scan_log":
                    self._json(app.api_scan_log(qs))
                    return
                if path == "/api/notify":
                    self._json(app.api_notify_get())
                    return
                if path == "/api/notify-stats":
                    # 推送历史统计：总条数 + 当日条数
                    try:
                        self._json(_push_history.get_stats())
                    except Exception:
                        self._json({"total": {"total": 0, "success": 0, "fail": 0},
                                    "today": {"total": 0, "success": 0, "fail": 0}})
                    return
                if path == "/api/notify-history":
                    # 推送历史列表：limit / offset / success（true/false）
                    try:
                        _l = min(100, max(1, int((qs.get("limit") or ["50"])[0])))
                    except Exception:
                        _l = 50
                    try:
                        _o = max(0, int((qs.get("offset") or ["0"])[0]))
                    except Exception:
                        _o = 0
                    _sf = None
                    _sf_raw = (qs.get("success") or [""])[0].strip().lower()
                    if _sf_raw in ("1", "true", "yes"):
                        _sf = True
                    elif _sf_raw in ("0", "false", "no"):
                        _sf = False
                    try:
                        self._json(_push_history.list_records(limit=_l, offset=_o, success_filter=_sf))
                    except Exception:
                        self._json([])
                    return
                if path == "/api/monitor":
                    # 返回 monitor 配置（含自动探测的默认路径）
                    try:
                        self._json(app.api_monitor_get())
                    except Exception as _e:
                        self._json({"ok": False, "error": str(_e), "config": {}})
                    return
                if path.startswith("/api/notify-history/"):
                    # 推送历史单条详情 /api/notify-history/<id>
                    try:
                        _rid = int(path.rsplit("/", 1)[1])
                        self._json(_push_history.get_record(_rid))
                    except Exception:
                        self._json(None)
                    return
                if path == "/api/monitor/diagnostics":
                    # 权限探测：把 monitor cfg 里的数据源路径都扫一遍
                    if _MONITOR_RUNTIME_AVAILABLE and _access_diag_mod is not None:
                        # monitor 配置单独存于 monitor.json，不在 app.config 里；
                        # 这里曾写成未定义的 config，导致该接口 100% NameError（issue #28）
                        _mc = (load_config(app._cfg_dir) or {}).get("monitor") or {}
                        try:
                            self._json(_access_diag_mod.run_all(
                                logger_db_path=_mc.get("logger_db_path", ""),
                                backup_db_path=_mc.get("backup_db_path", ""),
                                trim_media_db_path=_mc.get("trim_media_db_path", ""),
                                trim_activity_db_path=_mc.get("trim_activity_db_path", ""),
                                photo_db_path=_mc.get("photo_db_path", ""),
                                music_db_path=_mc.get("music_db_path", ""),
                                docker_socket_path=_mc.get("docker_socket_path", "/var/run/docker.sock"),
                            ))
                        except Exception:
                            self._json([])
                    else:
                        self._json([])
                    return
                if path == "/api/monitor/status":
                    # 监控运行时状态：各轮询器是否在跑
                    if app._monitor_runtime is not None:
                        try:
                            self._json(app._monitor_runtime.status())
                        except Exception:
                            self._json({"started": False, "pollers": {}})
                    else:
                        self._json({"started": False, "pollers": {}})
                    return
                if path == "/api/monitor/event-formatter-test":
                    # 调试接口：传入 event_type + event_data → 返回 (title, body)
                    from utils import event_formatter as _ef
                    try:
                        et = (qs.get("event_type") or [""])[0]
                        eds = (qs.get("event_data") or ["{}"])[0]
                        edj = json.loads(eds) if eds else {}
                        msg = _ef.build_message(et, edj) if et else None
                        self._json({"event_type": et, "msg": msg})
                    except Exception as _e:
                        self._json({"error": str(_e)})
                    return
                if path == "/api/idrac":
                    self._json(app.api_idrac_get(qs))
                    return
                if path == "/api/ups":
                    self._json(app.api_ups_get())
                    return
                if path == "/api/ups/list":
                    self._json(app.api_ups_list())
                    return
                if path == "/api/ups/diag":
                    self._json(app.api_ups_diag())
                    return
                if path == "/api/idrac/sel":
                    self._json(app.api_idrac_sel(qs))
                    return
                if path == "/api/docker":
                    self._json(app.api_docker())
                    return
                if path == "/api/vms":
                    # probe=1：只判断本机是否有 virsh（前端据此决定是否显示「虚拟机」页），不调用 libvirt
                    if (qs.get("probe") or ["0"])[0] in ("1", "true", "yes"):
                        self._json({"installed": bool(virsh_path()), "kvm": os.path.exists("/dev/kvm")})
                    else:
                        self._json(app.vms.collect())
                    return
                if path == "/api/modules":
                    self._json(app.api_modules())
                    return
                if path == "/api/processes":
                    self._json(app.api_processes())
                    return
                if path == "/api/history":
                    metric = (qs.get("metric") or ["cpu"])[0]
                    range_ = (qs.get("range") or ["1h"])[0]
                    self._json(app.api_history(metric, range_))
                    return
                if path == "/api/system":
                    self._json(app.api_system())
                    return
                if path == "/api/config":
                    self._json(app.api_config())
                    return
                if path == "/api/apps":
                    force = (qs.get("refresh") or ["0"])[0] in ("1", "true", "yes")
                    self._json(app.api_apps(refresh=force))
                    return
                if path == "/api/ports":
                    self._json(app.api_ports())
                    return
                if path == "/api/hardware":
                    self._json(app.api_hardware())
                    return
                if path == "/api/disk_ident":
                    self._json({"ok": True, "rows": detect_disks_for_power()})
                    return
                if path == "/api/ui":
                    self._json(app.api_ui_get())
                    return
                if path == "/api/history/diag":
                    self._json(app.api_history_diag())
                    return
                if path == "/api/sensors":
                    self._json(app.api_sensors())
                    return
                if path == "/api/fans":
                    self._json(app.api_fans())
                    return
                if path == "/api/fan_diag":
                    self._json(app.api_fan_diag())
                    return
                if path == "/api/raidcard":
                    self._json(app.api_raidcard())
                    return
                if path == "/api/power":
                    self._json(app.api_power())
                    return
                if path == "/api/traffic":
                    self._json(app.api_traffic())
                    return
                if path == "/api/power_stats":
                    self._json(app.api_power_stats())
                    return
                if path == "/api/gpu":
                    self._json(app.api_gpu(diag=(qs.get("diag") or ["0"])[0] in ("1", "true"),
                                           refresh=(qs.get("refresh") or ["0"])[0] in ("1", "true", "yes")))
                    return
                if path == "/api/memory":
                    self._json(app.api_memory())
                    return
                if path == "/api/weather":
                    self._json(app.api_weather())
                    return
                if path == "/api/monthly_summary":
                    self._json(app.api_monthly_summary())
                    return
                if path == "/api/daily":
                    self._json(app.api_daily((qs.get("days") or ["30"])[0]))
                    return
                if path == "/api/update/check":
                    force = (qs.get("force") or ["0"])[0] in ("1", "true", "yes")
                    self._json(app.api_update_check(force=force))
                    return
                if path == "/api/update/download":
                    # to=browser：NAS 端代理下载 → 官方 SHA256 校验通过后才发给浏览器
                    asset, err = app.api_update_asset()
                    data = None
                    if not err:
                        data, err = app.updater.fetch_verified(asset)
                    if err or data is None:
                        self._json({"ok": False, "error": err or "下载失败"})
                        return
                    self._send(200, data, "application/octet-stream",
                               [("Content-Disposition", 'attachment; filename="%s"' % asset["name"]),
                                ("X-Content-SHA256", asset.get("digest") or "")], compress=False)
                    return
                if path in ("/api/report", "/api/export"):
                    if not app._export_sem.acquire(blocking=False):
                        self._json({"ok": False, "error": "已有导出 / 报告任务在进行，请稍后再试"}, status=503,
                                   headers=[("Retry-After", "5")])
                        return
                    try:
                        self._handle_export(path, qs)
                    finally:
                        app._export_sem.release()
                    return
                self.send_error(404, "Not Found")

            def _handle_export(self, path, qs):
                stamp = time.strftime("%Y%m%d_%H%M%S")
                if path == "/api/report":
                    fmt = (qs.get("format") or ["json"])[0]
                    if fmt == "html":
                        self._download(app.api_report_html(), "text/html; charset=utf-8",
                                       "fnmonitor_report_%s.html" % stamp)
                    else:
                        self._json(app.api_report())
                    return
                export_type = (qs.get("type") or ["history"])[0]
                range_ = (qs.get("range") or ["7d"])[0]
                if export_type == "status":
                    body = json.dumps(app.api_export_status(), ensure_ascii=False, indent=2).encode("utf-8")
                    self._download(body, "application/json; charset=utf-8", "fnmonitor_status_%s.json" % stamp)
                elif export_type == "traffic":
                    self._download_stream(app.iter_traffic_csv(range_), "text/csv; charset=utf-8",
                                          "fnmonitor_traffic_%s.csv" % stamp)
                elif export_type == "power":
                    self._download_stream(app.iter_power_csv(range_), "text/csv; charset=utf-8",
                                          "fnmonitor_power_%s.csv" % stamp)
                else:
                    self._download_stream(app.iter_history_csv(range_), "text/csv; charset=utf-8",
                                          "fnmonitor_history_%s.csv" % stamp)

            # ---- POST：改变状态的接口 ----
            def _csrf_log(self, gate, detail):
                """CSRF 拒绝时落一行日志到 server.log：便于定位 app 内嵌 WebView 等特殊来源。"""
                print("[fnmonitor] POST 请求被 CSRF 检查拒绝（闸门 %s：%s，来源 %s，路径 %s）"
                      % (gate, detail, self.client_ip, urlparse(self.path).path))

            def _csrf_reject_reason(self):
                """CSRF 检查：通过返回空串，否则返回被拒的闸门名（content_type / header）。

                跨站防护只靠这两道闸：自定义请求头与 application/json 都会让浏览器的跨站请求
                先走 CORS 预检，而本服务从不应答预检（没有 do_OPTIONS、不发 Access-Control-*），
                跨站页面因此发不出这种请求。不比对 Origin：飞牛官方手机 app（FN Connect 远程 /
                局域网模式）与反向代理都会改写 Host，Origin 是官方域名或 app 内部来源，比对只会
                误伤；它也挡不住 DNS rebinding（由 Host 策略负责）。"""
                ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if ctype != "application/json":
                    self._csrf_log("content_type", ctype or "空")
                    return "content_type"
                if (self.headers.get("X-FNM-Request") or "").strip() != "1":
                    self._csrf_log("header", "缺少 X-FNM-Request")
                    return "header"
                return ""

            def _read_body(self):
                """读取并解析 JSON 请求体；超限 / 格式错误时已发送错误响应并返回 None。"""
                if self.headers.get("Transfer-Encoding"):
                    self._deny(411, "length_required", "请求须带 Content-Length", "/api/")
                    return None
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = -1
                if length < 0 or length > MAX_BODY_BYTES:
                    self._deny(413, "payload_too_large", "请求体过大（上限 1 MiB）", "/api/")
                    return None
                body = self.rfile.read(length) if length else b""
                try:
                    data = json.loads(body.decode("utf-8", "strict") or "{}")
                except Exception:
                    data = None
                if not isinstance(data, dict):
                    self._json({"ok": False, "error": "bad_json", "message": "请求体须为 JSON 对象"}, status=400)
                    return None
                return data

            def _handle_post(self):
                path = urlparse(self.path).path
                # 统一网关入口：/app/fnmonitor/xxx → /xxx，保持原有路由不变
                if path == self.GATEWAY_PREFIX:
                    path = "/"
                elif path.startswith(self.GATEWAY_PREFIX + "/"):
                    path = path[len(self.GATEWAY_PREFIX):]
                if not self._host_ok():
                    self._deny(403, "host_not_allowed", "通过域名访问前请先在局域网内开启登录口令", path)
                    return
                gate = self._csrf_reject_reason()
                if gate:
                    self._deny(403, "csrf_rejected",
                               "请求被拒绝：缺少 X-FNM-Request 头或 Content-Type 不是 application/json"
                               "（闸门 %s）" % gate, path)
                    return
                data = self._read_body()
                if data is None:
                    return
                ip = self.client_ip

                # ---- 鉴权：登录 / 初始化 / 登出接口始终可访问 ----
                if path == "/api/auth/password":
                    wait = app.limiter.retry_after(ip)
                    if wait:
                        self._json({"ok": False, "error": "尝试次数过多，请 %d 秒后再试" % wait,
                                    "retry_after": wait}, status=429, headers=[("Retry-After", str(wait))])
                        return
                    resp, cookie = app.api_auth_password(data, ip)
                    self._json(resp, cookie=cookie)
                    return
                if path == "/api/auth/setup":
                    resp, cookie = app.api_auth_setup(data, ip)
                    self._json(resp, cookie=cookie)
                    return
                if path == "/api/auth/logout":
                    self._json(app.api_auth_logout(self.headers), cookie="clear")
                    return
                if not app._check_auth(self.headers, via_gateway=self.via_gateway):
                    self._unauthorized(path)
                    return

                if path == "/api/docker/action":
                    cid = str(data.get("id") or "").strip()
                    act = str(data.get("action") or "").strip()
                    self._json(app.api_docker_action(cid, act))
                    return
                if path == "/api/vm/action":
                    uid = str(data.get("uuid") or "").strip()
                    act = str(data.get("action") or "").strip()
                    self._json(app.api_vm_action(uid, act))
                    return
                if path == "/api/ui":
                    self._json(app.api_ui_set(data))
                    return
                if path == "/api/config/save":
                    resp, status, cookie = app.api_config_save(data, self.headers, ip)
                    hdrs = [("Retry-After", str(resp.get("retry_after")))] if status == 429 else None
                    self._json(resp, status=status, cookie=cookie, headers=hdrs)
                    return
                if path == "/api/notify/save":
                    self._json(app.api_notify_save(data))
                    return
                if path == "/api/notify/test":
                    self._json(app.api_notify_test(data))
                    return
                if path == "/api/notify/report_test":
                    self._json(app.api_notify_report_test(data))
                    return
                if path == "/api/idrac/save":
                    self._json(app.api_idrac_save(data))
                    return
                if path == "/api/ups/save":
                    self._json(app.api_ups_save(data))
                    return
                if path == "/api/idrac/test":
                    self._json(app.api_idrac_test(data))
                    return
                if path == "/api/idrac/refresh":
                    self._json(app.api_idrac_refresh_static())
                    return
                if path == "/api/disk_scan/now":
                    self._json(app.api_disk_scan_now())
                    return
                if path == "/api/scan_log/clear":
                    self._json(app.api_scan_log_clear(data))
                    return
                if path == "/api/update/install":
                    self._json(app.api_update_install())
                    return
                if path == "/api/update/download":
                    dest = str(data.get("path") or "").strip()
                    self._json(app.api_update_download_nas(dest_dir=dest or None))
                    return
                if path == "/api/monitor/save":
                    self._json(app.api_monitor_save(data))
                    return
                if path == "/api/history/clear":
                    # 清空推送历史（P2）
                    try:
                        _push_history.clear_all()
                        self._json({"ok": True})
                    except Exception as _e:
                        self._json({"ok": False, "error": str(_e)})
                    return
                self._json({"ok": False, "error": "not_found"}, status=404)

            def log_message(self, fmt, *args):
                pass  # 静默访问日志

        return Handler

    def _static_entry(self, name):
        """静态页面缓存：(原文, gzip 版本, ETag)，文件 mtime/size 变化（升级覆盖）后自动失效。"""
        path = os.path.join(self.www_dir, name)
        try:
            st = os.stat(path)
        except Exception:
            return None
        key = (st.st_mtime_ns, st.st_size)
        ent = self._static_cache.get(name)
        if ent and ent[0] == key:
            return ent[1]
        try:
            with open(path, "rb") as f:
                body = f.read()
        except Exception:
            return None
        etag = 'W/"%s"' % hashlib.sha256(body).hexdigest()[:20]
        gz = gzip.compress(body, 6) if len(body) > 1024 else None
        val = (body, gz, etag)
        self._static_cache[name] = (key, val)
        return val

    # ---- API 实现 ----
    def _public_config(self):
        """对外配置：去掉口令哈希，附加 auth_password_set / auth_has_password（旧前端兼容）。"""
        c = public_config(self.config)
        c["auth_has_password"] = c["auth_password_set"]
        return c

    def api_smart(self, dev):
        """按需读取单块硬盘的 SMART 明细（详情面板打开时才调用，5 分钟内复用缓存）。

        只接受内核设备名形式的参数（sda / nvme0n1 / vda），避免把任意路径拼进
        smartctl 的 argv；返回值直接透出 smart_detail 的解析结果，前端按协议取用。
        """
        dev = str(dev or "")
        if not _DEV_NAME_RE.match(dev):
            return {"error": "invalid device"}
        if not is_linux():
            return {"error": "unsupported platform"}
        d = smart_detail_cached(dev)
        d["dev"] = dev
        d["ts"] = int(time.time())
        return d

    def api_disk_scan_now(self):
        """手动触发一轮巡检：立刻返回，不等结果（前端隔十几秒刷新盘位即可）。

        换盘、调间隔、刚装完想马上看到分级都靠它，不用等下一个周期。"""
        if disk_scan_interval_h(self.config) <= 0:
            return {"ok": False, "error": "disabled", "message": "硬盘巡检已关闭，先在设置里打开"}
        if _DISK_SCAN_LOCK.locked() or _disk_scan_state.get("running"):
            return {"ok": False, "error": "busy", "message": "巡检正在进行中，稍等十几秒"}
        threading.Thread(target=disk_scan_once, args=(self.collector.db, self.config),
                         name="disk-scan-manual", daemon=True).start()
        return {"ok": True, "started": True, "message": "已开始巡检，约 15–20 秒后刷新"}

    def api_scan_log(self, query=None):
        """巡检流水：每次巡检一行，有变化记变化内容、没变化记未见异常。

        「未见异常」7 天后自动清；有变化的永久保留，只有手动清理才删。
        """
        limit = 200
        try:
            limit = int((query or {}).get("limit") or 200)
        except Exception:
            pass
        try:
            items = self.collector.db.disk_scan_log_read(limit) or []
        except Exception:
            items = []
        # 老记录里写死的是写入当时的设备名（sdk），而那时还没有槽位显示。读的时候
        # 按当前序列号→槽位映射补一遍，历史记录也能看懂说的是哪块盘。新记录已经
        # 是「插槽 6（sdk）」，relabel 会跳过已标注的设备名，不会套娃。
        try:
            mp = dev_slot_map(self.collector.db)
        except Exception:
            mp = {}
        if mp:
            for it in items:
                if it.get("summary"):
                    it["summary"] = relabel_disk_devs(it["summary"], mp)
        return {"ok": True, "items": items,
                "keep_ok_days": int(DISK_SCAN_LOG_KEEP_OK // 86400)}

    def api_scan_log_clear(self, data=None):
        """手动清理巡检流水。默认全清；body 传 {"only_ok": true} 只清「未见异常」。"""
        only_ok = bool((data or {}).get("only_ok"))
        try:
            n = self.collector.db.disk_scan_log_clear(only_ok=only_ok)
        except Exception as e:
            return {"ok": False, "error": str(e)[:120]}
        return {"ok": True, "removed": n,
                "message": ("已清理 %d 条「未见异常」记录" % n) if only_ok else ("已清理 %d 条记录" % n)}

    def api_disk_health(self):
        """盘位卡片的健康分级（只读巡检缓存，不触发任何 smartctl）。

        首装 / 缓存为空时全部为 unknown —— 绝不能显示「正常」，那是在骗人。"""
        now = time.time()
        rows = {}
        try:
            rows = self.collector.db.disk_health_read() or {}
        except Exception:
            rows = {}
        hours = disk_scan_interval_h(self.config)
        items, last = {}, 0.0
        for dev, r in rows.items():
            ts = float(r.get("scan_ts") or 0)
            last = max(last, ts)
            items[dev] = {
                "dev": dev,
                "grade": r.get("grade") or "unknown",
                "detail": r.get("detail") or "",
                "health": r.get("health") or "",
                "serial": r.get("serial") or "",
                "model": r.get("model") or "",
                "proto": r.get("proto") or "",
                "defects": r.get("defects"),
                "pending_defects": r.get("pending_defects"),
                "uncorr": r.get("uncorr"),
                "temp_c": r.get("temp_c"),
                "power_on_hours": r.get("power_on_hours"),
                "rpm": r.get("rpm") or "",
                "manufactured": r.get("manufactured") or "",
                "standby": bool(r.get("standby")),
                "scan_ts": ts,
                "age": int(now - ts) if ts else None,
            }
        state = dict(_disk_scan_state)
        return {
            "ok": True,
            "enabled": hours > 0,
            "interval_h": hours,
            "presets": list(DISK_SCAN_PRESETS_H),
            "last_ts": last or state.get("last_ts") or 0,
            "next_ts": ((last or state.get("last_ts") or 0) + hours * 3600) if hours else 0,
            "scanning": bool(state.get("running")),
            "summary": state.get("summary") or {},
            "error": state.get("error") or "",
            "items": items,
            "now": now,
        }

    def api_notify_get(self):
        """通知配置（不回传授权码 / URL / Token，只给「是否已填」与上次发送结果）。"""
        cfg = notify_load(self.data_dir)
        out = notify_public(cfg)
        out["ok"] = True
        out["providers"] = [{"id": p[0], "label": p[1], "host": p[2], "port": p[3], "secure": p[4]}
                            for p in NOTIFY_PROVIDERS]
        out["channel_types"] = [{"id": cid, "label": lab}
                                for cid, lab, _fn in NOTIFY_CHANNELS]
        st = notify_state_load(self.data_dir)
        out["last"] = st.get("last") or {}
        out["notified"] = st.get("notified") or {}
        return out

    def api_notify_save(self, data):
        """保存通知配置。空密码 / URL / Token 视为「不改」，需要清除时传 clear_*。"""
        cfg, err = notify_save(self.data_dir, data if isinstance(data, dict) else {})
        if err:
            return {"ok": False, "error": err, "notify": notify_public(cfg)}
        cnt = len([c for c in (cfg.get("channels") or []) if c.get("enabled")])
        print("[fnmonitor] 通知配置已更新：共 %d 个渠道，%d 个已启用"
              % (len(cfg.get("channels") or []), cnt))
        return {"ok": True, "notify": notify_public(cfg)}

    # ── P3: fnOS 日志事件监控配置 ──────────────────────────────
    # fnOS 标准数据源路径（与 FNMessageBots 保持一致）
    _MONITOR_DEFAULT_PATHS = {
        "logger_db_path": "/usr/trim/var/eventlogger_service/logger_data.db3",
        "backup_db_path": "/usr/trim/var/backup_service/basic_backup.db3",
        # 内置应用数据目录可能在各存储池，启动时按实际存在的文件定位
        "trim_media_db_path": _app_data_file("trim.media", "database/trimmedia.db"),
        "trim_activity_db_path": _app_data_file("trim.media", "database/trimactivity.db"),
        "photo_db_path": _app_data_file("trim.photos", "db/photo.db"),
        "music_db_path": _app_data_file("trim.music", "db/music.db"),
        "docker_socket_path": "/var/run/docker.sock",
    }

    def _monitor_discover_path(self, key, configured=""):
        """空配置时尝试探测：先已知默认路径、再回退其他候选。"""
        cur = (configured or "").strip()
        if cur:
            return cur
        default = self._MONITOR_DEFAULT_PATHS.get(key, "")
        if default and os.path.exists(default):
            return default
        # 没找到也返回默认值（让 UI 能显示出来）
        return default or cur

    def _discover_vm_event_ids(self, db_path):
        """从主日志库读取实际出现过的 VM 事件 ID。
        虚拟机事件名是动态的（CREATE_VM / START_VM / STATUS_PAUSED_VM …），
        静态清单只有 4 个兜底项，界面里选不到的事件会因 "VM" 白名单放行而无条件推送。"""
        if not db_path or not os.path.isfile(db_path):
            return []
        conn = None
        try:
            conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=2)
            rows = conn.execute(
                "SELECT DISTINCT eventId FROM log WHERE eventId IS NOT NULL "
                "AND UPPER(eventId) LIKE '%VM%' ORDER BY eventId ASC"
            ).fetchall()
            return [str(r[0]).strip() for r in rows if r and str(r[0]).strip()]
        except Exception:
            return []
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def api_monitor_get(self):
        """返回 monitor 配置 + 事件分类列表 + 默认选中事件（UI 渲染用）。"""
        cfg = load_config(self._cfg_dir) if _MONITOR_RUNTIME_AVAILABLE else {}
        mon = dict(cfg.get("monitor") or {})
        # 显式补全布尔开关默认值，避免前端拿到 undefined 后各处判定不一致
        mon.setdefault("enable", False)
        mon.setdefault("enable_docker", True)
        mon.setdefault("enable_ssh_journal", True)
        mon.setdefault("enable_ssh_open_watch", True)
        mon.setdefault("enable_wan_ip", True)
        mon.setdefault("ignore_ssh_loopback", False)
        mon.setdefault("ignore_ssh_lan", False)
        mon.setdefault("poll_interval", 5)
        mon.setdefault("ssh_open_remind_minutes", 30)
        mon.setdefault("wan_ip_poll_interval", 600)
        mon.setdefault("source_enabled", {})
        # 推送聚合：同类事件合并 / 磁盘唤醒休眠合并 / 影视音乐静默汇总
        mon.setdefault("aggregate_enabled", False)
        mon.setdefault("aggregate_window", 30)
        mon.setdefault("disk_aggregate_enabled", True)
        mon.setdefault("disk_aggregate_window", 60)
        mon.setdefault("media_aggregate_enabled", True)
        mon.setdefault("media_silence_window", 60)
        # 空路径自动填默认值/探测值，但只对「配置里从未出现过」的键做探测：
        # 用户把路径清空后保存（键存在且为空串）必须保持为空，否则一刷新地址又被填回去，
        # 看起来「删不掉」。想临时停用某个数据源请用右侧开关，而不是删路径。
        for path_key in self._MONITOR_DEFAULT_PATHS:
            if path_key in mon:
                continue
            mon[path_key] = self._monitor_discover_path(path_key, "")
        # 不能让前端传进来的路径决定 runtime 重启时机——runtime 只在保存时重启
        if _MONITOR_RUNTIME_AVAILABLE:
            try:
                from utils import event_formatter as _ef
                defaults_set = set(_ef.DEFAULT_SELECTED_EVENTS)
                cats = []
                for label, ids in _ef.EVENT_CATEGORIES:
                    events = []
                    for eid in ids:
                        raw = _ef.EVENT_TITLES.get(eid) or eid
                        # 界面只显示可读的事件名，去掉 {user}/{IP} 等占位符；
                        # 顺便收掉去掉占位符后残留的尾部 @ / ：/ - 等分隔符
                        title = re.sub(r"\s*\{[^}]*\}", "", raw)
                        title = re.sub(r"[\s@：:|·\-]+$", "", title).strip() or eid
                        events.append({
                            "id": eid,
                            "title": title,
                            "recommended": eid in defaults_set,
                        })
                    cats.append({"label": label, "ids": list(ids), "events": events})
                # 动态 VM 事件补齐（库里实际出现过的事件名才有意义）
                vm_ids = self._discover_vm_event_ids(mon.get("logger_db_path") or "")
                if vm_ids:
                    for c in cats:
                        if c["label"].startswith("虚拟机"):
                            exist = {e["id"] for e in c["events"]}
                            for vid in vm_ids:
                                if vid in exist:
                                    continue
                                c["ids"].append(vid)
                                c["events"].append({
                                    "id": vid,
                                    "title": "虚拟机事件：" + vid,
                                    "recommended": False,
                                })
                            break
                defaults = list(_ef.DEFAULT_SELECTED_EVENTS)
                allowed = list(_ef.MONITOR_EVENT_IDS)
            except Exception:
                cats, defaults, allowed = [], [], []
        else:
            cats, defaults, allowed = [], [], []
        out = {
            "ok": True,
            "config": mon,
            "categories": cats,
            "default_selected": defaults,
            "allowed_events": allowed,
            "runtime": _monitor_runtime_mod.MonitorRuntime.__name__ if _MONITOR_RUNTIME_AVAILABLE else None,
        }
        return out

    def api_monitor_save(self, data):
        """保存 monitor 配置到 config.json + 重启 monitor_runtime + 返回 diagnostics。"""
        if not isinstance(data, dict):
            return {"ok": False, "error": "invalid_body"}
        cfg = load_config(self._cfg_dir)
        # 合并并清洗
        mon_prev = cfg.get("monitor") or {}

        def _pick(key, default=None):
            """前端显式传了就用前端的值（空字符串 / 空列表也算显式），没传才回退旧配置。
            之前统一用 `or 旧值`，导致「清空事件 / 清空路径」保存后又被旧值盖回去。"""
            if key in data:
                return data[key]
            if key in mon_prev:
                return mon_prev[key]
            return default

        # 数据源开关：键与路径键一一对应，缺省视为启用（兼容旧配置 / 旧前端）
        _src_prev = _pick("source_enabled") or {}
        if not isinstance(_src_prev, dict):
            _src_prev = {}
        source_enabled = {
            k: bool(_src_prev.get(k, True))
            for k in ("logger_db_path", "backup_db_path", "trim_media_db_path",
                      "trim_activity_db_path", "photo_db_path", "music_db_path")
        }
        mon_new = {
            "enable": bool(_pick("enable", True)),
            "monitor_events": [str(x) for x in (_pick("monitor_events") or [])],
            "poll_interval": max(3, int(_pick("poll_interval") or 5)),
            "logger_db_path": str(_pick("logger_db_path") or "").strip(),
            "backup_db_path": str(_pick("backup_db_path") or "").strip(),
            "trim_media_db_path": str(_pick("trim_media_db_path") or "").strip(),
            "trim_activity_db_path": str(_pick("trim_activity_db_path") or "").strip(),
            "photo_db_path": str(_pick("photo_db_path") or "").strip(),
            "music_db_path": str(_pick("music_db_path") or "").strip(),
            "docker_socket_path": str(_pick("docker_socket_path") or "/var/run/docker.sock").strip(),
            "source_enabled": source_enabled,
            "enable_docker": bool(_pick("enable_docker", True)),
            "enable_ssh_journal": bool(_pick("enable_ssh_journal", True)),
            "enable_ssh_open_watch": bool(_pick("enable_ssh_open_watch", True)),
            "ssh_open_remind_minutes": max(5, int(_pick("ssh_open_remind_minutes") or 30)),
            "enable_wan_ip": bool(_pick("enable_wan_ip", True)),
            "wan_ip_poll_interval": max(60, int(_pick("wan_ip_poll_interval") or 600)),
            "ignore_ssh_loopback": bool(_pick("ignore_ssh_loopback", False)),
            "ignore_ssh_lan": bool(_pick("ignore_ssh_lan", False)),
            # 推送聚合（与 event_aggregator 同名字段）
            "aggregate_enabled": bool(_pick("aggregate_enabled", False)),
            "aggregate_window": max(5, min(3600, int(_pick("aggregate_window") or 30))),
            "disk_aggregate_enabled": bool(_pick("disk_aggregate_enabled", True)),
            "disk_aggregate_window": max(5, min(3600, int(_pick("disk_aggregate_window") or 60))),
            "media_aggregate_enabled": bool(_pick("media_aggregate_enabled", True)),
            "media_silence_window": max(10, min(600, int(_pick("media_silence_window") or 60))),
        }
        cfg["monitor"] = mon_new
        try:
            self._update_config_file({"monitor": mon_new})
        except Exception as exc:
            return {"ok": False, "error": "保存 config.json 失败：" + str(exc)}
        # 重启/停止 runtime：关闭监控时必须真的停掉正在跑的轮询线程
        started_count = 0
        if _MONITOR_RUNTIME_AVAILABLE:
            try:
                if mon_new.get("enable"):
                    self.restart_monitor_runtime(mon_new)
                elif self._monitor_runtime is not None:
                    # 停止同样放后台：关监控后立刻返回「已关闭」，不让保存按钮等待线程退出
                    threading.Thread(target=self._monitor_runtime.stop, name="MonitorStop", daemon=True).start()
                    print("[fnmonitor] 日志事件监控已关闭，轮询器正在后台停止")
            except Exception as exc:
                print("[fnmonitor] monitor runtime 启停异常：%s" % exc)
        # 跑 diagnostics（保存后立刻给用户反馈哪些数据源可用/不可用）
        diagnostics = []
        if _access_diag_mod is not None:
            try:
                diagnostics = _access_diag_mod.run_all(
                    logger_db_path=mon_new.get("logger_db_path", ""),
                    backup_db_path=mon_new.get("backup_db_path", ""),
                    trim_media_db_path=mon_new.get("trim_media_db_path", ""),
                    trim_activity_db_path=mon_new.get("trim_activity_db_path", ""),
                    photo_db_path=mon_new.get("photo_db_path", ""),
                    music_db_path=mon_new.get("music_db_path", ""),
                    docker_socket_path=mon_new.get("docker_socket_path", "/var/run/docker.sock"),
                )
            except Exception:
                diagnostics = []
        print("[fnmonitor] fnOS 日志事件监控配置已更新")
        return {"ok": True, "config": mon_new, "diagnostics": diagnostics}

    def api_notify_test(self, data):
        """立刻发一条测试消息。channel 传渠道 id，只测该渠道；不传测全部已启用渠道。"""
        ch = data.get("channel") if isinstance(data, dict) else ""
        single = isinstance(data, dict) and data.get("single") is True
        return notify_test(self.data_dir, ch, single=single)

    def api_notify_report_test(self, data):
        """立刻发一条定时推送报告（测试用），用当前采集快照组装。"""
        snap = self.collector.get_snapshot() if self.collector else {}
        cfg = notify_load(self.data_dir)
        if not any(c.get("enabled") for c in (cfg.get("channels") or [])):
            return {"ok": False, "error": "没有已启用的推送渠道"}
        # 天气不在 collector 快照里，用 App 层缓存
        extra = {}
        if "weather" in (cfg.get("report_modules") or []):
            try:
                extra["weather"] = self.api_weather()
            except Exception:
                extra["weather"] = {}
        # kWh / 电费也不在此快照里，复用功耗统计（含每日汇总口径）
        if "power" in (cfg.get("report_modules") or []):
            try:
                _ps = self.api_power_stats() or {}
                _e, _c = _ps.get("energy") or {}, _ps.get("cost") or {}
                if _e:
                    extra["power_stats"] = {"today_kwh": _e.get("today_kwh"), "month_kwh": _e.get("month_kwh"),
                                            "today_yuan": _c.get("today_yuan"), "month_yuan": _c.get("month_yuan")}
            except Exception:
                pass
        try:
            payload = notify_report_collect(snap, self.data_dir, cfg, extra=extra, vms_monitor=self.vms)
            now = time.time()
            body = notify_report_build(cfg, payload, now)
        except Exception as e:
            return {"ok": False, "error": "报告采集失败：%s" % e}
        prefix = cfg.get("notify_title_prefix") or "fnMonitor"
        subject = "[%s] 定时报告（测试）· %s" % (prefix, time.strftime("%Y-%m-%d %H:%M", time.localtime(now)))
        # 测试报告同样绕过极简推送，让用户看到完整的报告样式
        ok, res = notify_send_all(cfg, subject, body, skip_minimal=True)
        if ok:
            return {"ok": True, "message": "报告测试已发送"}
        # res 是 {渠道id: {ok, err}}，拼成可读错误
        if isinstance(res, dict):
            errs = ["%s：%s" % (k, v.get("err") or "发送失败") for k, v in res.items() if isinstance(v, dict) and not v.get("ok")]
            if errs:
                return {"ok": False, "error": "；".join(errs)}
        return {"ok": False, "error": "发送失败"}

    def api_idrac_get(self, query=None):
        """iDRAC 全量：实时组（机型/健康/风扇/温度/功耗/SEL）+ 固定信息台账
        （CPU/内存条/阵列卡/物理盘槽位/卷/固件）。

        固定信息只读一次，normalize 时从 idrac-static.json 灌回内存，页面刷新
        是纯内存操作；想更新走 POST /api/idrac/refresh。
        query 带 refresh=1 会强制重读快组（固定信息不跟着走，太重）。
        没配置时不报错，回 ok=False + 默认配置，设置页据此渲染「未配置」状态。"""
        cfg = idrac_load(self.data_dir)
        pub = idrac_public(cfg)
        if not pub["host"]:
            return {"ok": False, "configured": False, "error": "", "config": pub,
                    "fans": [], "temps": [], "psu": [], "disks": [], "dimms": [],
                    "volumes": [], "controllers": [], "cpus": []}
        force = bool((query or {}).get("refresh"))
        if force:
            d = idrac_collect(cfg, force=True)
            slow = idrac_collect_slow(cfg, force=True, data_dir=self.data_dir)
        else:
            # 不强制时只读缓存：iDRAC8 一个请求 5 秒，页面刷新绝不能去等它。
            # 缓存还没热（应用刚起来 / 刚配好账号）就回 warming，前端过一会儿再来取。
            with _IDRAC_LOCK:
                cached = _IDRAC_CACHE.get("fast")
            if not cached or not cached.get("ok"):
                # 快组还没热（开机头二十来秒）也要把台账的读取时间给出：
                # 否则设置页会写「还没读到」，可实际上槽位早就有了。
                # 只读文件，绝不在这里去拉慢组（那要 1.5~3 分钟）。
                _led = idrac_static_read(self.data_dir, cfg) or {}
                # 缓存里带着真实失败原因（超时/认证失败/TLS），透传给前端排障，
                # 否则设置页只显示「未知错误」，与「测试连接」的逐步报错设计自相矛盾
                return {"ok": False, "warming": not cached,
                        "configured": True, "error": (cached or {}).get("error") or "", "config": pub,
                        "fans": [], "temps": [], "psu": [], "disks": [], "dimms": [],
                        "volumes": [], "controllers": [], "cpus": [],
                        "idrac_fw": "", "problems": [],
                        "static_ts": _led.get("static_ts"),
                        "static_from": "disk" if _led else "",
                        "static_host": pub["host"]}
            d = dict(cached)
            slow = idrac_collect_slow(cfg, data_dir=self.data_dir)
        for k in ("cpus", "dimms", "disks", "volumes", "controllers",
                  "idrac_fw", "idrac_model", "idrac_time", "idrac_offset",
                  "idrac_health", "dimm_count", "dimm_gib", "dimm_bad",
                  "disk_total", "disk_bad", "vol_bad"):
            if k in slow:
                d[k] = slow[k]
        d["problems"] = idrac_problems(d, slow)
        # 固定信息的元信息：什么时候读的、从文件还是刚拉的。前端据此显示
        # 「固定信息 · 10-21 07:50 读取」，让「这是台账不是实时」一眼可见。
        d["static_ts"] = slow.get("static_ts")
        d["static_from"] = "disk" if slow.get("from_disk") else ("fetch" if slow else "")
        d["static_host"] = str(cfg.get("host") or "")
        if slow.get("refresh_error"):
            d["static_error"] = slow.get("refresh_error")
        if not slow.get("disks"):
            # 台账还是空的才补一轮（幂等，已经有一轮在跑会直接返回）
            idrac_ensure_slow_async(self.data_dir)
        d["diag"] = idrac_diag()
        d["configured"] = True
        d["config"] = pub
        if (query or {}).get("sel"):
            # 只读缓存，前端取前几条——按 limit=5 单独请求会多等 5 秒
            with _IDRAC_LOCK:
                sel_cache = _IDRAC_CACHE.get("sel")
            if sel_cache:
                d["sel"] = dict(sel_cache["v"])
        return d

    def api_idrac_save(self, data):
        cfg, err = idrac_save(self.data_dir, data if isinstance(data, dict) else {})
        if err:
            return {"ok": False, "error": err, "config": idrac_public(cfg)}
        print("[fnmonitor] iDRAC 配置已更新：%s 地址=%s"
              % ("开" if cfg.get("enabled") else "关", cfg.get("host") or "-"))
        return {"ok": True, "error": "", "config": idrac_public(cfg),
                "message": "已保存" if cfg.get("enabled") else "已保存（iDRAC 未启用）"}

    # ---------- UPS 电源 ----------
    def api_ups_get(self):
        """UPS 实时快照 + 配置。未启用/不可用时返回 ok=False + 默认配置。"""
        if not _UPS_AVAILABLE:
            return {"ok": False, "enabled": 0, "state": "no_module",
                    "error": "UPS 模块不可用",
                    "device": {}, "live": {}, "config": {},
                    "upsc": "", "ups_list": []}
        cfg = _ups_mod.ups_load(self.data_dir)
        if not cfg.get("enabled"):
            return _ups_mod.ups_off_snapshot(cfg)
        snap = _ups_mod.ups_latest()
        if not snap:
            snap = {"ok": False, "enabled": 1, "state": "init", "ts": 0,
                    "stale": 0, "error": "采集线程尚未产出数据",
                    "device": {}, "live": {}, "ups_list": [], "poll": cfg.get("poll_interval")}
        snap["config"] = _ups_mod.ups_public(cfg)
        snap["upsc"] = _ups_mod._upsc_path()
        return snap

    def api_ups_save(self, data):
        """保存 UPS 配置（开关 + UPS 名称 + 通知事件）。"""
        if not _UPS_AVAILABLE:
            return {"ok": False, "error": "UPS 模块不可用"}
        cfg, err = _ups_mod.ups_save(self.data_dir, data if isinstance(data, dict) else {})
        if err:
            return {"ok": False, "error": err}
        print("[fnmonitor] UPS 配置已更新：%s name=%s interval=%ss"
              % ("开" if cfg.get("enabled") else "关", cfg.get("ups_name") or "自动",
                 cfg.get("poll_interval") or 5))
        return {"ok": True, "error": "", "config": _ups_mod.ups_public(cfg),
                "message": "已保存" if cfg.get("enabled") else "已保存（UPS 未启用）"}

    def api_ups_list(self):
        """列出当前 NUT 发现的 UPS 实例名（供设置页下拉选择）。"""
        if not _UPS_AVAILABLE:
            return {"ok": False, "error": "UPS 模块不可用", "upsc": "", "ups_list": []}
        exe = _ups_mod._upsc_path()
        if not exe:
            return {"ok": False, "error": "未找到 upsc 命令（需启用飞牛「UPS 电源管理」）",
                    "upsc": "", "ups_list": [], "diag": _ups_mod.ups_diag()}
        cfg = _ups_mod.ups_load(self.data_dir)
        try:
            names = _ups_mod.ups_list(cfg)
        except _ups_mod.UpsError as e:
            return {"ok": False, "error": e.message, "hint": e.hint,
                    "upsc": exe, "ups_list": [], "diag": _ups_mod.ups_diag(cfg)}
        return {"ok": True, "upsc": exe, "ups_list": list(names)}

    def api_ups_diag(self):
        """UPS 识别诊断（只读）：upsc 探测、NUT 配置、系统 USB 设备。"""
        if not _UPS_AVAILABLE:
            return {"ok": False, "error": "UPS 模块不可用"}
        d = _ups_mod.ups_diag(_ups_mod.ups_load(self.data_dir))
        d["ok"] = True
        return d

    def api_idrac_refresh_static(self):
        """设置页「刷新固定信息」：后台重读一轮 CPU / 内存 / 阵列卡 / 盘 / 卷 / 固件。

        固定信息只读一次，换盘、加内存之后要靠这个按钮才更新。一轮 1.5~3 分钟，
        不能同步等，所以起线程立刻返回；前端轮询 /api/idrac 看 static_ts 变了
        就知道读完了。
        """
        return idrac_refresh_static_async(self.data_dir)

    def api_idrac_test(self, data):
        """设置页「测试连接」：真连一次，把每一步的结果原样回给前端排障用。"""
        cfg = idrac_load(self.data_dir)
        data = data if isinstance(data, dict) else {}
        # 允许用页面上还没保存的值直接试（密码留空则用已存的那份）
        if data.get("host"):
            cfg["host"] = str(data["host"]).strip()
        if data.get("user"):
            cfg["user"] = str(data["user"])
        if data.get("password"):
            cfg["password"] = str(data["password"])
        if not cfg.get("host"):
            return {"ok": False, "error": "请先填写 iDRAC 地址"}
        # iDRAC8 每个请求实测 4.5~6 秒，超时给 6 秒会被误判成"连接超时"
        root, err = _idrac_request(cfg, "", timeout=IDRAC_TIMEOUT)
        out = {"ok": False, "host": cfg.get("host"), "steps": []}
        if err:
            out["error"] = err
            out["steps"].append({"name": "服务根 /redfish/v1", "ok": False, "error": err})
            return out
        out["steps"].append({"name": "服务根 /redfish/v1", "ok": True,
                             "detail": "Redfish %s" % (root.get("RedfishVersion") or "?")})
        out["redfish"] = str(root.get("RedfishVersion") or "")
        out["service_tag"] = str(((root.get("Oem") or {}).get("Dell") or {}).get("ServiceTag") or "")
        ov = idrac_collect(cfg, force=True)
        out["steps"].append({"name": "整机信息 /Systems", "ok": bool(ov.get("ok")),
                             "error": ov.get("error") or ""})
        out["overview"] = {k: ov.get(k) for k in
                           ("model", "service_tag", "bios", "health", "power_state",
                            "power_watts", "fan_summary")}
        # 固定信息台账：Storage / Memory / Processors 各一次 $expand 取全，14 块盘逐条补，
        # 一轮 1.5~3 分钟。测试连接成功就会落盘，之后启动直接读文件、不再发请求。
        slow = idrac_collect_slow(cfg, force=True, data_dir=self.data_dir)
        out["steps"].append({
            "name": "固定信息 /Storage /Memory /Processors",
            "ok": bool(slow.get("ok")),
            "detail": "物理盘 %s 块 · 内存 %s 条 · 卷 %s 个 · 控制器 %s 个"
                      % (len(slow.get("disks") or []), len(slow.get("dimms") or []),
                         len(slow.get("volumes") or []), len(slow.get("controllers") or [])),
            "error": slow.get("error") or ""})
        for k in ("cpus", "dimms", "disks", "volumes", "controllers",
                  "idrac_fw", "idrac_model", "idrac_time", "idrac_offset"):
            if k in slow:
                out[k] = slow[k]
        sel = idrac_sel(cfg)
        out["steps"].append({"name": "硬件日志 SEL", "ok": bool(sel.get("ok")),
                             "detail": "共 %s 条，活跃告警 %s 条" % (sel.get("count") or 0,
                                                                  len(sel.get("active") or [])),
                             "error": sel.get("error") or ""})
        out["sel"] = {"count": sel.get("count") or 0,
                      "active": (sel.get("active") or [])[:5],
                      "error": sel.get("error") or ""}
        out["ok"] = bool(ov.get("ok"))
        out["error"] = "" if out["ok"] else (ov.get("error") or "读取失败")
        return out

    def api_idrac_sel(self, query=None):
        """硬件日志（SEL）最近若干条，含 Assert/Deassert 与活跃告警。"""
        cfg = idrac_load(self.data_dir)
        if not idrac_public(cfg)["host"]:
            return {"ok": False, "error": "未配置 iDRAC", "entries": [], "active": []}
        try:
            limit = int((query or {}).get("limit") or IDRAC_SEL_LIMIT)
        except Exception:
            limit = IDRAC_SEL_LIMIT
        return idrac_sel(cfg, limit=max(1, min(limit, 100)))

    def api_overview(self):
        """总览快照（返回预序列化 bytes，5 秒内多客户端复用同一份）。

        轮询接口每 5 秒被每个打开的页面调用一次；快照本身每 interval 秒才更新，
        序列化结果在更新周期内完全一致，直接复用可省掉每客户端的 json.dumps 与
        system_info() 的 /proc 读取。"""
        now = time.time()
        if self._overview_bytes and now - self._overview_ts < 5:
            return self._overview_bytes
        snap = self.collector.get_snapshot()
        snap["system"] = self._cached_system_info(now)
        snap["config"] = self._public_config()
        self._overview_bytes = json.dumps(snap, ensure_ascii=False).encode("utf-8")
        self._overview_ts = now
        return self._overview_bytes

    def _cached_system_info(self, now):
        if self._sysinfo_cache is None or now - self._sysinfo_ts >= 60:
            self._sysinfo_cache = system_info()
            self._sysinfo_ts = now
        return self._sysinfo_cache

    def api_docker(self):
        snap = self.collector.get_snapshot()
        if snap.get("docker"):
            return snap["docker"]
        return collect_docker()

    def api_modules(self):
        snap = self.collector.get_snapshot()
        if snap.get("modules"):
            return {"modules": snap["modules"]}
        return {"modules": collect_modules()}

    def api_processes(self):
        """进程 Top 列表。

        数据来自 ProcSampler 每 10 秒刷新一次的内存快照，这里不再做二次缓存：
        读快照只是切片加拷贝，缓存只会让首页数据比真实情况更滞后。"""
        return {"processes": top_processes()}

    _RANGE_SECONDS = {"10m": 600, "1h": 3600, "6h": 21600, "24h": 86400, "7d": 604800, "all": 0}
    _METRIC_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,200}$")   # 指标名含挂载路径，可能有中文

    def _span(self, seconds):
        """「全部」范围的时间跨度：按保留天数估算（用于计算降采样桶宽）。"""
        return seconds or max(1, int(self.config.get("retention_days", 7) or 7)) * 86400

    def api_history(self, metric, range_):
        """趋势查询（结果缓存 25 秒）。

        历史数据每 history_interval(默认 60) 秒才新增一个点；查询在 SQL 内按时间桶
        降采样（最多约 720 点），缓存后同周期内只查一次库。缓存项上限 48 个。"""
        if not self._METRIC_RE.match(str(metric or "")):
            return {"metric": "", "range": range_, "points": []}
        if range_ not in self._RANGE_SECONDS:
            range_ = "1h"
        key = (metric, range_)
        now = time.time()
        cached = self._hist_cache.get(key)
        if cached and now - cached[0] < 25:
            return cached[1]
        if len(self._hist_cache) > 48:
            self._hist_cache.clear()
        data = self._api_history_impl(metric, range_)
        self._hist_cache[key] = (now, data)
        return data

    def _api_history_impl(self, metric, range_):
        seconds = self._RANGE_SECONDS.get(range_, 3600)
        if metric == "net":
            return self.api_net_history(range_)
        if metric == "net_bytes":
            return self.api_net_bytes_history(range_)
        if metric == "ctr_in":
            return self.api_ctr_history(range_)
        if metric == "diskio":
            return self.api_diskio_history(range_)
        rows = self.collector.db.query_series(metric, seconds, span=self._span(seconds))
        # 实时兜底：历史为空或最新点过旧时，附加当前实时值，保证趋势图始终有数据
        now = time.time()
        latest_ts = rows[-1][0] if rows else 0
        if now - latest_ts > 60:
            val = self._live_value(metric, self.collector.get_snapshot())
            if val is not None:
                rows = list(rows) + [(now, val)]
        return {"metric": metric, "range": range_, "points": [[t, round(v, 2) if isinstance(v, float) else v]
                                                             for t, v in rows]}

    def _live_value(self, metric, snap):
        """从最新实时快照取指定指标的当前值（用于历史不足时的趋势兜底）。"""
        try:
            if metric == "cpu":
                return snap.get("cpu", {}).get("percent")
            if metric == "mem":
                return snap.get("mem", {}).get("percent")
            if metric == "disk_total":
                return snap.get("disk_total")
            if metric == "load1":
                return snap.get("cpu", {}).get("load", [None])[0]
            if metric == "temp":
                return snap.get("temp", {}).get("cpu")
            if metric == "temp_mb":
                return snap.get("temp", {}).get("system")
            if metric == "power":
                p = snap.get("power", {})
                return p.get("total") if p.get("ok") else None
            if metric == "power_est":
                p = snap.get("power", {})
                if p.get("source") == "estimated":
                    return p.get("total")
                return None
            if metric == "fan_avg":
                fans = snap.get("sensors", {}).get("fans", [])
                rpms = [f.get("rpm") for f in fans if f.get("rpm")]
                return round(sum(rpms) / len(rpms), 1) if rpms else None
        except Exception:
            pass
        return None

    def api_diskio_history(self, range_):
        """磁盘 IO 历史：聚合全部磁盘读/写速率（MB/s），返回 {r:[], w:[]}（SQL 内降采样）。"""
        seconds = self._RANGE_SECONDS.get(range_, 3600)
        db = self.collector.db
        span = self._span(seconds)
        mr, mw = db.metrics_with_prefix("diskio_r:"), db.metrics_with_prefix("diskio_w:")
        bk = db.bucket_for(mr + mw, seconds)
        r = [(t, round(v, 2)) for t, v in db.sum_series(mr, seconds, span=span, bucket=bk)]
        w = [(t, round(v, 2)) for t, v in db.sum_series(mw, seconds, span=span, bucket=bk)]
        # 实时兜底：历史为空或最新点过旧时，附加当前实时读写速率，保证趋势图始终有数据
        now = time.time()
        latest_ts = 0.0
        if r:
            latest_ts = max(latest_ts, r[-1][0])
        if w:
            latest_ts = max(latest_ts, w[-1][0])
        if now - latest_ts > 120:
            try:
                snap = self.collector.get_snapshot()
                io_now = snap.get("diskio", []) or []
                rr = sum(float(d.get("read_rate", 0) or 0) for d in io_now)
                wr = sum(float(d.get("write_rate", 0) or 0) for d in io_now)
                if rr > 0 or wr > 0:
                    r = r + [(now, round(rr / 1048576.0, 2))]
                    w = w + [(now, round(wr / 1048576.0, 2))]
            except Exception:
                pass
        return {"metric": "diskio", "range": range_, "r": r, "w": w}

    def api_history_diag(self):
        """趋势诊断：历史库状态与最近写入情况，便于定位数据不显示问题。"""
        db = self.collector.db
        info = {"data_dir": self.data_dir, "db_file": db.db_path,
                "db_exists": os.path.exists(db.db_path), "db_size": db.metrics_size()}
        try:
            info.update(db.diag())
        except Exception as e:
            info["db_error"] = str(e)
        info["snapshot_ts"] = self.collector.get_snapshot().get("ts")
        return info

    def api_net_history(self, range_):
        """聚合所有物理网卡的上下行速率历史（排除虚拟网卡），返回 {rx:[...], tx:[...]}。"""
        seconds = self._RANGE_SECONDS.get(range_, 3600)
        db = self.collector.db
        virt = ("docker", "veth", "br-", "virbr", "tun", "tap", "vnet", "lxc", "kube", "lo", "wg")

        def phys(prefix):
            return [m for m in db.metrics_with_prefix(prefix) if not m.split(":", 1)[1].startswith(virt)]

        span = self._span(seconds)
        pr, pt = phys("net_rx:"), phys("net_tx:")
        bk = db.bucket_for(pr + pt, seconds)
        rx = db.sum_series(pr, seconds, span=span, bucket=bk)
        tx = db.sum_series(pt, seconds, span=span, bucket=bk)
        return {"range": range_, "rx": [[t, round(v, 1)] for t, v in rx],
                "tx": [[t, round(v, 1)] for t, v in tx]}

    def api_system(self):
        info = system_info()
        info["version"] = VERSION
        info["db_size"] = self.collector.db.metrics_size()
        info["data_dir"] = self.data_dir
        return info

    def api_config(self):
        c = self._public_config()
        c["data_dir_actual"] = self.data_dir
        c["ui_file"] = os.path.join(self.data_dir, "ui.json")  # 界面同步设置文件实际位置
        c["version"] = VERSION
        c["arch"] = self.updater.detect_arch()
        c["update_status"] = self.updater.status()
        # 应用中心商店版：内置更新已禁用（UPDATE_DISABLED=True），前端据此隐藏「软件更新」分组
        c["update_disabled"] = bool(UPDATE_DISABLED)
        c["listen_port"] = self.port
        # 鉴权状态（绝不回传口令或哈希，前端只关心开关与是否已设口令）
        c["auth_enabled"] = 1 if str(self.config.get("auth_enabled") or "0") in ("1", "true", "on") else 0
        c["auth_session_days"] = int(self.config.get("auth_session_days") or 7)
        c["password_min_len"] = PASSWORD_MIN_LEN
        return {"config": c}

    # ------------------------------------------------------------------
    # 登录鉴权：会话管理 + 口令登录 / 初始化 / 登出
    # 会话文件 sessions.json 固定放在配置目录（不随自定义数据目录进入共享文件夹），
    # 权限 0600，只保存 sha256(sid)，文件泄露也无法直接冒用会话。
    # ------------------------------------------------------------------
    def _sessions_path(self):
        return os.path.join(self._cfg_dir, "sessions.json")

    @staticmethod
    def _sid_key(sid):
        return hashlib.sha256(str(sid).encode("utf-8")).hexdigest()

    def _load_sessions(self):
        """从磁盘加载会话表（兼容旧版明文 sid 键与旧位置 data_dir/sessions.json），清理过期会话。"""
        sessions, migrated = {}, False
        paths = [self._sessions_path()]
        legacy = os.path.join(self.data_dir, "sessions.json")
        if os.path.abspath(legacy) != os.path.abspath(paths[0]):
            paths.append(legacy)
        for p in paths:
            try:
                with open(p, "r", errors="ignore") as f:
                    raw = json.load(f)
            except Exception:
                continue
            if not isinstance(raw, dict):
                continue
            for k, v in raw.items():
                if not isinstance(v, dict):
                    continue
                if v.get("h") == 1:
                    sessions[k] = v
                else:                       # 旧版：键为明文 sid → 转为哈希键
                    v = dict(v, h=1)
                    sessions[self._sid_key(k)] = v
                    migrated = True
            if p != paths[0]:
                migrated = True
                try:
                    os.remove(p)
                except Exception:
                    pass
        now = time.time()
        expired = [k for k, s in sessions.items() if float(s.get("expires") or 0) < now]
        for k in expired:
            sessions.pop(k, None)
        with self._sessions_lock:
            self._sessions = sessions
        if expired or migrated:
            self._save_sessions()

    def _save_sessions(self):
        """原子写入会话表（0600，临时文件 + os.replace；加锁避免并发迭代 / 写坏）。"""
        with self._sessions_lock:
            snap = dict(self._sessions)
            try:
                write_json_secure(self._sessions_path(), snap)
            except Exception:
                traceback.print_exc()

    def _create_session(self, user, via):
        """创建会话，返回 (sid, max_age_seconds)。"""
        days = max(1, min(365, int(self.config.get("auth_session_days") or 7)))
        max_age = days * 86400
        sid = hashlib.sha256(os.urandom(32)).hexdigest()
        now = time.time()
        with self._sessions_lock:
            self._sessions[self._sid_key(sid)] = {"user": user, "via": via, "h": 1,
                                                  "created": now, "expires": now + max_age}
        self._save_sessions()
        return sid, max_age

    def _check_session(self, sid):
        """校验会话有效性，返回 True/False；过期会话自动清理。"""
        if not sid or len(sid) > 128:
            return False
        key = self._sid_key(sid)
        with self._sessions_lock:
            s = self._sessions.get(key)
        if not s:
            return False
        if float(s.get("expires") or 0) < time.time():
            with self._sessions_lock:
                self._sessions.pop(key, None)
            self._save_sessions()
            return False
        return True

    def _revoke_other_sessions(self, keep_sid=None):
        keep = self._sid_key(keep_sid) if keep_sid else None
        with self._sessions_lock:
            self._sessions = {k: v for k, v in self._sessions.items() if k == keep}
        self._save_sessions()

    def _has_password(self):
        return bool(str(self.config.get("auth_password_hash") or "").strip())

    def _auth_required(self):
        """是否需要鉴权：应用中心版强制启用——只要监听 0.0.0.0 就必须鉴权。
        
        逻辑：
        - 已设口令：auth_enabled=1 时强制鉴权
        - 未设口令：也强制鉴权（所有 API 返回 401），但 setup_mode 放行设置口令接口
        """
        # 应用中心版：未设口令时也强制鉴权（匿名不能访问任何数据 API）
        if not self._has_password():
            return True
        # 已设口令：auth_enabled=1 时强制鉴权
        if str(self.config.get("auth_enabled") or "0") not in ("1", "true", "on"):
            return True  # 应用中心版：即使 auth_enabled=0，已设口令也必须鉴权
        return True

    def _get_cookie_sid(self, headers):
        """从 Cookie 头解析 fnmp_sid 值。"""
        cookie = headers.get("Cookie") or ""
        for part in cookie.split(";"):
            kv = part.strip().split("=", 1)
            if len(kv) == 2 and kv[0].strip() == "fnmp_sid":
                return kv[1].strip()
        return ""

    def _check_auth(self, headers, via_gateway=False):
        """鉴权检查：返回 True=已登录或无需鉴权。

        - 网关请求（via_gateway=True）：fnOS 已校验登录态，本应放行；
          但**应用中心版要求强制设置口令**——未设口令时即使走网关也拦截，
          让用户首次打开必须先设置口令（官方上架合规要求）。
        - 独立端口（8777）：未设口令时所有 API 返回 401（setup_mode 放行设置口令）
        - 已设口令：校验 session cookie（网关场景下因为 fnOS 已登录，直接放行）
        """
        if not self._auth_required():
            return True
        # setup_mode（未设口令）：无论是否走网关，都强制拦截
        # 白名单（/api/auth/session、/api/auth/config、/api/auth/password、/api/auth/setup）
        # 在路由层放行，走到 _check_auth 的请求都必须是已设口令 + 已登录
        if not self._has_password():
            return False
        # 已设口令：网关走 fnOS 登录态直接放行；独立端口校验 session cookie
        if via_gateway:
            return True
        return self._check_session(self._get_cookie_sid(headers))

    def api_auth_session(self, headers):
        """查询当前登录态。"""
        if not self._auth_required():
            return {"ok": True, "logged_in": True, "auth_required": False}
        sid = self._get_cookie_sid(headers)
        if self._check_session(sid):
            with self._sessions_lock:
                s = dict(self._sessions.get(self._sid_key(sid), {}))
            return {"ok": True, "logged_in": True, "auth_required": True,
                    "user": s.get("user", ""), "via": s.get("via", "")}
        return {"ok": True, "logged_in": False, "auth_required": True}

    def api_auth_config(self):
        """返回鉴权配置（供登录页判断模式）。"""
        has = self._has_password()
        return {"auth_enabled": 1 if str(self.config.get("auth_enabled") or "0") in ("1", "true", "on") else 0,
                "requires_password": has, "setup_mode": not has, "password_min_len": PASSWORD_MIN_LEN}

    def _verify_with_limit(self, pw, ip):
        """口令校验（共用失败限速）。返回 True / False。"""
        with self.limiter.verify_sem:
            ok = verify_password(pw, self.config.get("auth_password_hash"))
        if ok:
            self.limiter.success(ip)
        else:
            self.limiter.fail(ip)
        return ok

    def api_auth_password(self, data, ip=""):
        """口令登录：校验 → 建会话。返回 (响应, cookie)。限速在 Handler 中先行检查。"""
        if not self._has_password():
            return {"ok": False, "error": "未配置登录口令"}, None
        inp = str((data or {}).get("password") or "")
        if not inp or len(inp) > 256 or not self._verify_with_limit(inp, ip):
            print("[fnmonitor] 登录失败（来源 %s）" % ip)
            resp = {"ok": False, "error": "口令错误"}
            wait = self.limiter.retry_after(ip)
            if wait:
                resp["retry_after"] = wait
            return resp, None
        print("[fnmonitor] 登录成功（来源 %s）" % ip)
        sid, ma = self._create_session("(登录口令)", "password")
        return {"ok": True}, (sid, ma)

    def _update_config_file(self, updates, remove=()):
        """读改写 config.json（加锁 + 0600 原子写），并清除遗留明文口令。返回写入后的内容。"""
        path = os.path.join(self._cfg_dir, "config.json")
        with _CFG_WRITE_LOCK:
            try:
                with open(path, "r", errors="ignore") as f:
                    cur = json.load(f)
                if not isinstance(cur, dict):
                    cur = {}
            except Exception:
                cur = {}
            cur.update(updates)
            for k in tuple(remove) + ("auth_password",):
                cur.pop(k, None)
            write_json_secure(path, cur)
        return cur

    def api_auth_setup(self, data, ip=""):
        """首次初始化口令：仅在未设口令时可用（口令 ≥ PASSWORD_MIN_LEN 位），设置后启用登录保护。"""
        inp = str((data or {}).get("password") or "")
        if len(inp) < PASSWORD_MIN_LEN or len(inp) > 256:
            return {"ok": False, "error": "口令至少 %d 位" % PASSWORD_MIN_LEN}, None
        with _CFG_WRITE_LOCK:
            if self._has_password():
                return {"ok": False, "error": "已设置口令，请使用登录修改"}, None
            h = hash_password(inp)
            try:
                self._update_config_file({"auth_password_hash": h, "auth_enabled": 1})
            except Exception as e:
                return {"ok": False, "error": "保存失败: %s" % e}, None
            self.config["auth_password_hash"] = h
            self.config["auth_enabled"] = 1
            self._overview_bytes = b""
        print("[fnmonitor] 已通过 /api/auth/setup 初始化登录口令并启用登录保护（来源 %s）" % ip)
        self._revoke_other_sessions()
        sid, ma = self._create_session("(初始化)", "setup")
        return {"ok": True}, (sid, ma)

    def api_auth_logout(self, headers):
        """登出：删会话 + 清 Cookie。"""
        sid = self._get_cookie_sid(headers)
        if sid:
            with self._sessions_lock:
                removed = self._sessions.pop(self._sid_key(sid), None)
            if removed:
                self._save_sessions()
        return {"ok": True}

    def api_update_check(self, force=False):
        if UPDATE_DISABLED:
            return {"ok": False, "disabled": True,
                    "error": "应用中心商店版已禁用内置更新，请通过飞牛应用中心升级",
                    "current": VERSION, "has_update": False}
        return self.updater.check(force=force)

    def api_update_download_nas(self, dest_dir=None):
        """下载当前线上最新版安装包到 NAS 指定目录（不比较版本；必须通过官方 SHA256 校验）。"""
        if UPDATE_DISABLED:
            return {"ok": False, "disabled": True,
                    "error": "应用中心商店版已禁用内置更新，请通过飞牛应用中心升级"}
        info = self.updater.check()  # 走缓存，已有结果不重复请求
        if not info.get("ok"):
            return {"ok": False, "error": info.get("error") or "检查更新失败"}
        asset = info.get("asset")
        if not asset:
            return {"ok": False, "error": "Release 中未找到 %s 平台安装包" % info.get("arch")}
        ok, path = self.updater.download_to_nas(asset, dest_dir=dest_dir)
        if ok:
            note = "已保存到 NAS（SHA256 已校验），可在飞牛文件管理中查看；也可在应用中心「手动安装」选择该文件完成升级"
            return {"ok": True, "file": os.path.basename(path), "path": path,
                    "latest": info.get("latest"), "sha256": asset.get("digest"), "note": note}
        return {"ok": False, "error": path}

    def api_update_install(self):
        """在线更新：检查 → 下载并校验 SHA256 → 安全解包覆盖 → 自动重启服务（互斥，拒绝降级）。"""
        if UPDATE_DISABLED:
            return {"ok": False, "disabled": True,
                    "error": "应用中心商店版已禁用内置更新，请通过飞牛应用中心升级"}
        return self.updater.install_latest(dest_dir=self.config.get("update_download_dir"))

    def api_update_asset(self):
        """返回当前架构最新安装包资产信息（供浏览器代理下载）。"""
        if UPDATE_DISABLED:
            return None, "应用中心商店版已禁用内置更新"
        info = self.updater.check()
        if not info.get("ok"):
            return None, info.get("error") or "检查更新失败"
        asset = info.get("asset")
        if not asset or not asset.get("download_url"):
            return None, "Release 中未找到 %s 平台安装包" % info.get("arch")
        return asset, None

    def api_apps(self, refresh=False):
        # 手动刷新：重新扫描内置应用（目录遍历 + 数据库 COUNT 为重操作，60 秒冷却防止被刷）
        if refresh and time.time() - self._apps_refresh_ts >= 60:
            self._apps_refresh_ts = time.time()
            try:
                self.collector._last_apps = collect_app_stats()
                self.collector._last_apps_ts = time.time()
                with self.collector._lock:
                    if self.collector.latest:
                        self.collector.latest["apps"] = self.collector._last_apps
            except Exception:
                traceback.print_exc()
        snap = self.collector.get_snapshot()
        return {"apps": snap.get("apps", [])}

    def api_ports(self):
        snap = self.collector.get_snapshot()
        return {"ports": snap.get("ports", {"apps": [], "docker": [], "listeners": []})}

    def api_hardware(self):
        snap = self.collector.get_snapshot()
        return {"hardware": snap.get("hardware", {}), "raid": snap.get("raid", [])}

    def _ui_config_path(self):
        return os.path.join(self.data_dir, "ui.json")

    def api_ui_get(self):
        # 主文件读取失败（损坏/并发写入中断）时回退备份，避免用户界面配置整体丢失
        for p in (self._ui_config_path(), self._ui_config_path() + ".bak"):
            try:
                with open(p, "r", errors="ignore") as f:
                    return {"ui": json.load(f)}
            except Exception:
                continue
        return {"ui": {}}

    def api_ui_set(self, data):
        """保存前端 UI 配置（主题/面板顺序/隐藏/模块隐藏）到本地文件，跨设备不重置。
        写入前备份上一份有效配置，并用临时文件 + 原子替换落盘（多端并发写入不会写坏 ui.json）。"""
        clean = {}
        # 注意：layoutVersion / tab 必须一并持久化，否则前端 loadUI 会因
        # 服务器端 layoutVersion 恒为 0 < 本地版本而每次刷新重置布局
        # v2.18 新界面：主色 / 点阵数字 / 动效 / 分区布局与显示 / 提醒阈值；旧字段保留以兼容回退
        for k in ("theme", "layoutVersion", "panelOrder", "hiddenPanels", "hiddenMods", "range", "tab", "sideCollapsed", "fontScale",
                  "accent", "dotMatrix", "motion", "layout", "hidden"):
            if k in data:
                clean[k] = data[k]
        if "thresholds" in data:
            clean["thresholds"] = sanitize_thresholds(data.get("thresholds"))
        if "ignored" in data:
            clean["ignored"] = sanitize_ignored(data.get("ignored"))
        # 主色只接受十六进制颜色或简单的主题色名（防止值被拼进 style / HTML 形成注入）
        if "accent" in clean and not re.match(r"^(#[0-9a-fA-F]{3,8}|[A-Za-z0-9_-]{1,32})$", str(clean["accent"])):
            clean.pop("accent", None)
        # 防止异常客户端写入超大配置（正常 ui.json 只有几 KB）
        if len(json.dumps(clean, ensure_ascii=False)) > 256 * 1024:
            return {"ok": False, "error": "ui config too large"}
        path = self._ui_config_path()
        try:
            try:
                with open(path, "rb") as f:
                    bak = f.read()
                with open(path + ".bak", "wb") as f:
                    f.write(bak)
            except Exception:
                pass
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(clean, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def api_config_save(self, data, headers=None, ip=""):
        """保存配置（采集间隔/保留天数/服务端口/数据目录/口令…），端口修改需重启应用后生效。

        返回 (响应, HTTP 状态码, cookie)。口令修改规则：
        - 已设口令时必须提供 old_password 且校验通过，否则 403 {"error":"old_password_invalid"}
          （校验失败计入登录限速，锁定期间返回 429 + retry_after）；
        - 首次设置只需 auth_password；新口令至少 PASSWORD_MIN_LEN 位；
        - 修改成功后吊销其他所有会话，保留当前请求的会话。
        所有校验在写文件前完成，任一失败则整个保存不生效。"""
        headers = headers or {}
        caller_sid = self._get_cookie_sid(headers) if hasattr(headers, "get") else ""
        caller_valid = bool(caller_sid) and self._check_session(caller_sid)
        had_password = self._has_password()
        updates, remove = {}, []
        changed_port = False

        # ---- 口令（先校验，失败直接返回） ----
        new_hash = None
        if "auth_password" in data:
            pw = str(data.get("auth_password") or "")
            if pw:  # 空字符串=不改密码
                if len(pw) < PASSWORD_MIN_LEN or len(pw) > 256:
                    return {"ok": False, "error": "口令至少 %d 位" % PASSWORD_MIN_LEN}, 200, None
                if self._has_password():
                    wait = self.limiter.retry_after(ip)
                    if wait:
                        return {"ok": False, "error": "尝试次数过多，请 %d 秒后再试" % wait,
                                "retry_after": wait}, 429, None
                    old = str(data.get("old_password") or "")
                    if not old or len(old) > 256 or not self._verify_with_limit(old, ip):
                        print("[fnmonitor] 修改口令失败：当前口令校验未通过（来源 %s）" % ip)
                        return {"ok": False, "error": "old_password_invalid",
                                "message": "当前口令不正确"}, 403, None
                new_hash = hash_password(pw)
                updates["auth_password_hash"] = new_hash

        # ---- 端口：1024–65535（0 = 恢复默认端口），且不能被其他进程占用 ----
        if "port" in data:
            try:
                v = int(data["port"])
            except Exception:
                return {"ok": False, "error": "端口须为整数"}, 200, None
            if v != 0 and not (1024 <= v <= 65535):
                return {"ok": False, "error": "端口须在 1024–65535 之间（0 表示恢复默认端口）"}, 200, None
            if v != 0 and v != self.port and not port_available(v):
                return {"ok": False, "error": "端口 %d 已被其他程序占用，请换一个端口" % v}, 200, None
            cur_port = int(self.config.get("port") or 0)
            if cur_port != v:
                changed_port = True
            updates["port"] = v

        for k in ("interval", "retention_days", "history_interval"):
            if k in data:
                try:
                    v = int(data[k])
                except Exception:
                    continue
                if k == "interval":
                    v = max(2, min(v, 3600))
                elif k == "retention_days":
                    v = max(1, min(v, 365))
                else:
                    v = max(60, min(v, 86400))
                updates[k] = v
        if "weather_city" in data:
            updates["weather_city"] = clean_text(data.get("weather_city"), 64)
            self._weather_cache = None  # 位置变化后清缓存
        onoff = lambda x: 1 if str(x).lower() in ("1", "true", "on") else 0
        for k in ("update_autocheck", "update_autodownload", "update_autoupdate", "update_autoclean",
                  "traffic_exclude_bridge", "traffic_exclude_lan",
                  "disk_standby_protect", "monthly_summary_enabled", "auth_enabled", "ec_fan_probe", "fan_driver_probe",
                  "disk_scan_enabled", "disk_scan_notify", "threshold_notify", "ipv6_listen",
                  "lan_tcp_listen"):
            if k in data:
                updates[k] = onoff(data[k])
        # 硬盘巡检间隔：0 = 关闭；其余就近取档位（6/12/24/72/168 小时）
        if "disk_scan_interval_h" in data:
            try:
                h = int(data["disk_scan_interval_h"])
            except Exception:
                h = DEFAULT_CONFIG["disk_scan_interval_h"]
            updates["disk_scan_interval_h"] = 0 if h <= 0 else min(
                DISK_SCAN_PRESETS_H, key=lambda x: abs(x - h))
        for k in ("power_tdp_w", "power_disk_typical_w", "power_nic_fixed_w",
                  "power_rate_yuan", "power_base_w", "power_extra_w"):
            if k in data:
                try:
                    fv = float(data[k])
                    if math.isfinite(fv):
                        v = max(0.0, min(500.0, fv))
                        # 电价保留 3 位小数（issue #36），其余按输入值
                        updates[k] = round(v, 3) if k == "power_rate_yuan" else v
                except Exception:
                    pass
        if "power_price_periods" in data:
            updates["power_price_periods"] = sanitize_price_periods(data.get("power_price_periods"))
        if "power_disks" in data:
            updates["power_disks"] = sanitize_power_disks(data.get("power_disks"))
        if "power_gpus" in data:
            updates["power_gpus"] = sanitize_power_gpus(data.get("power_gpus"))
        if "power_extras" in data:
            updates["power_extras"] = sanitize_power_extras(data.get("power_extras"))
        if "data_dir" in data:
            nd = str(data.get("data_dir") or "").strip()
            if nd:
                ok_dir, why = validate_data_dir(nd)
                if not ok_dir:
                    return {"ok": False, "error": why}, 200, None
                updates["data_dir"] = os.path.normpath(nd)
            else:
                remove.append("data_dir")
        if "update_download_dir" in data:
            v = str(data.get("update_download_dir") or "").strip()
            updates["update_download_dir"] = v if v.startswith("/") else ""
        # 飞牛桌面打开方式：iframe=点击图标在飞牛窗口内打开 / url=点击图标直接在
        # 浏览器新标签页打开。保存到 config.json；同时写入桌面入口 ui/config 的
        # type 并同步应用中心数据库，使 fnOS 桌面按新模式打开（刷新桌面页后生效）
        if "open_mode" in data:
            m = str(data["open_mode"]).lower()
            if m in ("iframe", "url"):
                # 商店版 url 模式桌面图标指向统一网关路径（不带端口），可在浏览器新标签打开
                updates["open_mode"] = m
        if "auth_session_days" in data:
            try:
                updates["auth_session_days"] = max(1, min(365, int(data["auth_session_days"])))
            except Exception:
                pass
        try:
            cur = self._update_config_file(updates, remove)
        except Exception as e:
            return {"ok": False, "error": str(e)}, 200, None

        # ---- 同步到内存，即时生效 ----
        for k, v in updates.items():
            if k == "interval":
                self.config[k] = max(2, int(v))
            elif k == "retention_days":
                self.config[k] = max(1, int(v))
            elif k == "history_interval":
                self.config[k] = max(60, int(v))
            elif k not in ("open_mode",):
                self.config[k] = v
        for k in remove:
            self.config[k] = ""
        self._overview_bytes = b""
        open_mode_changed = False
        new_mode = str(updates.get("open_mode", "")).lower()
        if new_mode in ("iframe", "url"):
            open_mode_changed = (str(self.config.get("open_mode") or "") != new_mode)
            self.config["open_mode"] = new_mode

        # ---- 会话：改口令后吊销其他会话；保存后需要登录而调用方没有有效会话时补发一个 ----
        cookie = None
        if new_hash:
            print("[fnmonitor] 登录口令已%s（来源 %s），已吊销其他会话"
                  % ("修改" if had_password else "设置", ip))
            self._revoke_other_sessions(caller_sid if caller_valid else None)
        if self._auth_required() and not caller_valid:
            sid, ma = self._create_session("(设置页)", "config")
            cookie = (sid, ma)

        # 桌面入口同步：端口变更同步 port；打开方式变更同步 type。除写 ui/config
        # 文件外，apply_launcher_entry 内部还会同步 fnOS 应用中心数据库（真机
        # 实证桌面点击行为由数据库决定）——刷新飞牛桌面页（F5）后点击桌面图标
        # 即按新模式打开，无需重启任何系统服务。
        launcher_ok, launcher_msg = True, ""
        if changed_port:
            try:
                ok_p, msg_p = apply_launcher_entry(port=int(cur.get("port") or 0))
                print("[fnmonitor] 桌面入口端口同步: %s" % msg_p)
            except Exception as e:
                print("[fnmonitor] 桌面入口端口同步异常: %s" % e)
        if new_mode in ("iframe", "url"):
            try:
                launcher_ok, launcher_msg = apply_launcher_entry(mode=new_mode, port=int(cur.get("port") or 0))
            except Exception as e:
                launcher_ok, launcher_msg = False, str(e)
            print("[fnmonitor] 桌面入口配置: %s" % launcher_msg)
        self.collector._cfg_mtime = 0.0  # 强制采集线程下次重载
        note_parts = []
        if changed_port:
            note_parts.append("端口修改需在应用中心重启「fnMonitor」后生效")
        if open_mode_changed:
            # 运行期对系统路径 ui/config 与应用中心数据库的写入，本来就只能在
            # install/upgrade_callback（root）里一次性完成。手动安装的未签名包回调
            # 被降权为非 root，运行期写这些系统路径必然 Permission denied、sudo 也要
            # 密码——这些是预期现象，必须静默（只写 server.log），绝不弹给用户，否则
            # 小白会误判为「访问不了」。用户实际可直接用 TCP 8777 访问，不受影响。
            note_parts.append("打开方式已切换，刷新飞牛桌面页面（F5）或重新登录后，点击桌面图标将直接按「%s」打开"
                              % ("飞牛窗口" if new_mode == "iframe" else "浏览器新标签页"))
        return {"ok": True, "config": self._public_config(), "port_changed": changed_port,
                "open_mode_changed": open_mode_changed, "password_changed": bool(new_hash),
                "launcher_ok": launcher_ok, "launcher_msg": launcher_msg,
                "note": "；".join(note_parts)}, 200, cookie

    def api_sensors(self):
        return self.collector.get_snapshot().get("sensors", {"temps": [], "fans": [], "volts": [], "available": False, "fans_source": ""})

    def api_fans(self):
        return {"fans": self.collector.get_snapshot().get("fans", [])}

    def api_fan_diag(self):
        """Issue #46 诊断：返回 hwmon 完整结构 + it87/nct6775 驱动状态 + /dev/port 状态。
        用户在前端打开后贴出结果，即可精准定位风扇通道。"""
        diag = {"hwmon": [], "lsmod_it87": False, "lsmod_nct6775": False,
                "dev_port": False, "superio_chip": _SUPERIO_STATE.get("chip", ""),
                "cooling_devices": [],
                "it87_direct": {"base": None, "index_port": None, "fans": [], "volts": []}}
        base = "/sys/class/hwmon"
        if os.path.isdir(base):
            try:
                for hw in sorted(os.listdir(base)):
                    hpath = os.path.join(base, hw)
                    if not os.path.isdir(hpath):
                        continue
                    hname = read_text(os.path.join(hpath, "name")).strip()
                    entries = []
                    for d in (hpath, os.path.join(hpath, "device")):
                        if os.path.isdir(d):
                            try:
                                entries.extend(sorted(os.listdir(d)))
                            except Exception:
                                pass
                    diag["hwmon"].append({"dir": hw, "name": hname,
                                          "has_fan_input": any(e.startswith("fan") and e.endswith("_input") for e in entries),
                                          "has_pwm": any(e.startswith("pwm") for e in entries),
                                          "files": sorted(set(entries))[:50]})
            except Exception:
                pass
        try:
            import subprocess
            out = subprocess.run(["lsmod"], capture_output=True, text=True, timeout=5).stdout
            diag["lsmod_it87"] = "it87" in out
            diag["lsmod_nct6775"] = "nct6775" in out
        except Exception:
            pass
        diag["dev_port"] = os.path.exists("/dev/port")
        # issue #46：IT8613E 直读通道的实际端口与读数
        try:
            diag["it87_direct"]["fans"] = _it87_direct_fans()
            diag["it87_direct"]["volts"] = _it87_direct_volts()
            if _IT87_DIRECT_PORT:
                diag["it87_direct"]["base"] = hex(_IT87_DIRECT_PORT[2])
                diag["it87_direct"]["index_port"] = hex(_IT87_DIRECT_PORT[0])
        except Exception:
            pass
        tbase = "/sys/class/thermal"
        if os.path.isdir(tbase):
            try:
                for name in sorted(os.listdir(tbase)):
                    if not name.startswith("cooling_device"):
                        continue
                    d = os.path.join(tbase, name)
                    ctype = read_text(os.path.join(d, "type")).strip()
                    diag["cooling_devices"].append({"name": name, "type": ctype})
            except Exception:
                pass
        return diag

    def api_raidcard(self):
        return self.collector.get_snapshot().get("raidcard", {"type": "none", "label": "", "detail": ""})

    def api_power(self):
        """实时功耗（RAPL）。"""
        return self.collector.get_snapshot().get("power", {"ok": False})

    def api_traffic(self):
        """流量统计：实时速率 + 各网卡累计/丢包/错误 + 今日/本月/开机累计 + 容器流量 TOP。"""
        now = time.time()
        if self._traffic_cache and now - self._traffic_ts < 5:
            return self._traffic_cache
        snap = self.collector.get_snapshot()
        ifaces = snap.get("net", [])
        virt_prefixes = VIRT_IFACE_PREFIXES
        exclude_bridge = bool(self.config.get("traffic_exclude_bridge", 0))
        exclude_lan = bool(self.config.get("traffic_exclude_lan", 0))
        # 实时速率汇总
        total_rx_rate = sum(it.get("rx_rate", 0) for it in ifaces)
        total_tx_rate = sum(it.get("tx_rate", 0) for it in ifaces)
        # 开机累计（/proc/net/dev 计数器开机归零，当前值即开机以来累计）
        boot_rx = sum(it.get("rx_bytes", 0) for it in ifaces if it["iface"] != "lo" and not (it["iface"].startswith(virt_prefixes) and exclude_bridge))
        boot_tx = sum(it.get("tx_bytes", 0) for it in ifaces if it["iface"] != "lo" and not (it["iface"].startswith(virt_prefixes) and exclude_bridge))
        # 同网段旁路累计（conntrack 实时值；仅开关开启且模块可用时才有意义）
        lan_rx_cum = lan_tx_cum = 0
        lan_ok = False
        if exclude_lan:
            try:
                lan_rx_cum, lan_tx_cum, lan_ok = read_conntrack_lan_bytes()
            except Exception:
                lan_ok = False
        if lan_ok:
            boot_rx = max(0, boot_rx - lan_rx_cum)
            boot_tx = max(0, boot_tx - lan_tx_cum)
        # 今日/本月周期汇总：从历史累计字节计算差值
        import datetime
        _now = datetime.datetime.now()
        today_start = datetime.datetime(_now.year, _now.month, _now.day).timestamp()
        month_start = datetime.datetime(_now.year, _now.month, 1).timestamp()
        today_sec = now - today_start
        month_sec = now - month_start
        def _period_totals(prefix, seconds):
            # 每个网卡只取区间首尾两行（索引 seek），不再把整月累计字节行读进 Python
            db = self.collector.db
            cutoff = now - seconds
            total = 0.0
            for metric in db.metrics_with_prefix(prefix):
                iface = metric.split(":", 1)[1] if ":" in metric else metric
                if exclude_bridge and iface.startswith(virt_prefixes):
                    continue
                if iface == "lo":
                    continue
                fl = db.first_last(metric, cutoff)
                if fl:
                    total += max(0, fl[1] - fl[0])
            return total
        # 优先用每日汇总（与「近 30 天流量」柱同源：跨重启的计数器归零也能正确累加，
        # 本月合计不受 retention_days 截断）；不可用时回退为区间首尾差
        dm = self._daily_today_month()
        if dm and dm["has_net"]:
            today_rx, today_tx = dm["today_rx"] or 0, dm["today_tx"] or 0
            month_rx, month_tx = dm["month_rx"] or 0, dm["month_tx"] or 0
            totals_basis = "daily"
        else:
            today_rx = _period_totals("net_rx_bytes:", today_sec)
            today_tx = _period_totals("net_tx_bytes:", today_sec)
            month_rx = _period_totals("net_rx_bytes:", month_sec)
            month_tx = _period_totals("net_tx_bytes:", month_sec)
            totals_basis = "history"
        # 开启「排除内网流量」时，从今日/本月累计中减去同网段旁路字节增量
        if exclude_lan and lan_ok:
            _db = self.collector.db
            def _lan_period(cutoff):
                lr = lt = 0.0
                for metric in ("net_rx_lan_bytes", "net_tx_lan_bytes"):
                    fl = _db.first_last(metric, cutoff)
                    if fl:
                        d = max(0, fl[1] - fl[0])
                        if "rx" in metric:
                            lr += d
                        else:
                            lt += d
                return lr, lt
            try:
                lr_t, lt_t = _lan_period(today_start)
                today_rx = max(0, today_rx - lr_t)
                today_tx = max(0, today_tx - lt_t)
                lr_m, lt_m = _lan_period(month_start)
                month_rx = max(0, month_rx - lr_m)
                month_tx = max(0, month_tx - lt_m)
            except Exception:
                pass
        # 容器流量 TOP
        containers = []
        docker_data = snap.get("docker", {})
        if docker_data.get("available"):
            for c in docker_data.get("containers", []):
                if c.get("state") != "running":
                    continue
                in_b = c.get("net_in_bytes", 0)
                out_b = c.get("net_out_bytes", 0)
                containers.append({
                    "name": c.get("name", ""),
                    "in_bytes": in_b,
                    "out_bytes": out_b,
                    "total_bytes": in_b + out_b,
                    "rx_rate": c.get("rx_rate"),
                    "tx_rate": c.get("tx_rate"),
                })
            containers.sort(key=lambda x: -x["total_bytes"])
        result = {
            "realtime": {"rx_rate": round(total_rx_rate, 1), "tx_rate": round(total_tx_rate, 1)},
            "ifaces": ifaces,
            "totals": {
                "boot_rx": boot_rx, "boot_tx": boot_tx,
                "today_rx": today_rx, "today_tx": today_tx,
                "month_rx": month_rx, "month_tx": month_tx,
                "basis": totals_basis,
            },
            "containers": containers[:20],
            "config": {"exclude_bridge": exclude_bridge, "exclude_lan": exclude_lan and lan_ok},
        }
        self._traffic_cache = result
        self._traffic_ts = now
        return result

    def api_power_stats(self):
        """功耗统计：实时功耗 + kWh 能耗 + 电费 + 硬盘休眠状态。"""
        now = time.time()
        if self._power_stats_cache and now - self._power_stats_ts < 5:
            return self._power_stats_cache
        snap = self.collector.get_snapshot()
        power = snap.get("power", {"ok": False})
        source = power.get("source", "unknown")
        power_w = power.get("total", 0) if power.get("ok") else 0
        # kWh 计算：从 power 历史按时间累加
        hist_interval = int(self.config.get("history_interval", 60))
        import datetime
        _now = datetime.datetime.now()
        today_start = datetime.datetime(_now.year, _now.month, _now.day).timestamp()
        month_start = datetime.datetime(_now.year, _now.month, 1).timestamp()
        today_sec = now - today_start
        month_sec = now - month_start
        # 优先用每日汇总（与「近 30 天用电」柱同源；本月合计不受 retention_days 截断），
        # 汇总不可用时回退为直接对保留期内的功率历史按时间累加
        rate = float(self.config.get("power_rate_yuan", 0.6))
        periods = sanitize_price_periods(self.config.get("power_price_periods"))
        dm = self._daily_today_month()
        if dm and dm["has_power"]:
            today_kwh = round(dm["today_kwh"] or 0.0, 4)
            month_kwh = round(dm["month_kwh"] or 0.0, 4)
            today_yuan = round(dm.get("today_cost") or 0.0, 2)
            month_yuan = round(dm.get("month_cost") or 0.0, 2)
            energy_basis = "daily"
        else:
            today_kwh, today_yuan = self.collector.db.energy_cost(
                today_sec, periods, rate, default_dt=hist_interval)
            month_kwh, month_yuan = self.collector.db.energy_cost(
                month_sec, periods, rate, default_dt=hist_interval)
            energy_basis = "history"
        # 开机累计估算
        uptime = snap.get("uptime", 0)
        boot_kwh = round(power_w * uptime / 3_600_000, 4) if uptime > 0 else 0.0
        # 硬盘休眠状态（60s 缓存），并与「硬盘信息」(lsblk 物理盘) 校对，只保留物理硬盘
        if now - self._disk_standby_ts >= 60:
            self._disk_standby_cache = read_disk_standby_states()
            self._disk_standby_ts = now
        standby = self._disk_standby_cache or []
        phy_names = {d.get("name") for d in (getattr(self.collector, "_last_disks_detail", None) or []) if d.get("name")}
        if phy_names:
            standby = [d for d in standby if d.get("name") in phy_names]
        result = {
            # 整机口径：RAPL 模式下 power_w = CPU 封装 + DRAM + 主板等固定底座 + 活动硬盘
            "realtime": {"power_w": power_w, "source": source,
                         "package": power.get("package", 0), "core": power.get("core", 0),
                         "dram": power.get("dram", 0),
                         "base": power.get("base"),
                         "disks_w": power.get("disks_w", 0),
                         "disks_active": power.get("disks_active")},
            "energy": {"today_kwh": today_kwh, "month_kwh": month_kwh, "boot_kwh": boot_kwh,
                       "basis": energy_basis},
            "cost": {"today_yuan": today_yuan, "month_yuan": month_yuan, "rate_yuan_per_kwh": rate},
            "disks": standby,
            "standby_protect": bool(int(self.config.get("disk_standby_protect", 1) or 0)),
            "estimation_params": {
                "tdp_w": float(self.config.get("power_tdp_w", 65)),
                "disk_typical_w": float(self.config.get("power_disk_typical_w", 8)),
                "nic_fixed_w": float(self.config.get("power_nic_fixed_w", 5)),
                "base_w": float(self.config.get("power_base_w", 8)),
            },
        }
        self._power_stats_cache = result
        self._power_stats_ts = now
        return result

    def _daily_data(self, days):
        """每日汇总（60 秒缓存；多客户端 / 多面板共用）。"""
        days = max(1, min(int(days), History.DAILY_KEEP_DAYS))
        now = time.time()
        c = self._daily_cache.get(days)
        if c and now - c[0] < 60:
            return c[1]
        hist_iv = int(self.config.get("history_interval", DEFAULT_CONFIG["history_interval"]) or 60)
        data = self.collector.db.daily_rows(days, default_dt=hist_iv)
        if len(self._daily_cache) > 8:
            self._daily_cache.clear()
        self._daily_cache[days] = (now, data)
        return data

    def api_daily(self, days=30):
        """近 N 天（含今天，本地自然日）的每日汇总：用电 kWh / 电费 / 物理网口流量 / CPU。

        days 列表按日期升序、每天一项；某项没有任何数据时该字段为 null（不是 0），
        has_data=false 表示当天完全没有采样（未运行 / 早于安装）。
        kwh 为功率历史按时间累加（RAPL 实测或模型估算，与能耗面板同源）；power_h 为当天有功率数据
        覆盖的小时数，< 24 表示当天数据不完整。rx/tx 口径与流量统计一致：排除 lo，
        traffic_exclude_bridge 开启时排除 docker/veth 等虚拟网口。"""
        try:
            days = int(days)
        except Exception:
            days = 30
        days = max(1, min(days, History.DAILY_KEEP_DAYS))
        data = self._daily_data(max(days, 31)) or {}   # 统一取 ≥31 天，图表与今日/本月合计共用一份缓存
        meta = data.get("_meta") or {}
        rate = float(self.config.get("power_rate_yuan", 0.6) or 0)
        periods = sanitize_price_periods(self.config.get("power_price_periods"))
        exclude_bridge = bool(int(self.config.get("traffic_exclude_bridge", 0) or 0))
        exclude_lan = bool(int(self.config.get("traffic_exclude_lan", 0) or 0))
        now = time.time()
        start = History._day_start(now)
        out = []
        for i in range(days - 1, -1, -1):
            day = time.strftime("%Y-%m-%d", time.localtime(start - i * 86400 + 3600))
            d = data.get(day) or {}
            kwh = d.get("kwh") if "power_s" in d else None
            hourly = {h: d.get("kwh@%02d" % h) for h in range(24)}
            cost = day_cost(kwh, hourly, periods, rate) if kwh is not None else None
            has_net = any(k in d for k in ("rx_phys", "tx_phys", "rx_virt", "tx_virt", "rx_lan", "tx_lan"))
            rx = tx = None
            if has_net:
                rx = d.get("rx_phys", 0.0) + (0.0 if exclude_bridge else d.get("rx_virt", 0.0))
                tx = d.get("tx_phys", 0.0) + (0.0 if exclude_bridge else d.get("tx_virt", 0.0))
                if exclude_lan:
                    rx = max(0.0, rx - d.get("rx_lan", 0.0))
                    tx = max(0.0, tx - d.get("tx_lan", 0.0))
            n = d.get("cpu_n") or 0
            out.append({
                "day": day,
                "has_data": bool(d),
                "kwh": round(kwh, 4) if kwh is not None else None,
                "cost": round(cost, 2) if cost is not None else None,
                "power_h": round(d["power_s"] / 3600.0, 2) if "power_s" in d else None,
                "avg_w": round(kwh * 3600000.0 / d["power_s"], 1) if kwh is not None and d.get("power_s") else None,
                "rx": int(rx) if rx is not None else None,
                "tx": int(tx) if tx is not None else None,
                "cpu_avg": round(d.get("cpu_sum", 0.0) / n, 1) if n else None,
                "cpu_max": round(d["cpu_max"], 1) if n and "cpu_max" in d else None,
            })
        return {"days": out, "rate": rate, "today": out[-1]["day"] if out else None,
                "exclude_bridge": exclude_bridge, "exclude_lan": exclude_lan, "missing": "null",
                "archived_until": meta.get("archived_until"),
                "power_source": (self.collector.get_snapshot().get("power") or {}).get("source")}

    def _daily_today_month(self):
        """今日 / 本月合计（来自每日汇总，不受 retention 影响）。读不到返回 None。"""
        try:
            now = time.time()
            mday = time.localtime(now).tm_mday
            j = self.api_daily(max(mday, 1))
        except Exception:
            traceback.print_exc()
            return None
        days = j.get("days") or []
        if not days or not days[-1].get("has_data"):
            return None
        month = time.strftime("%Y-%m-", time.localtime(now))
        mine = [d for d in days if d["day"].startswith(month)]
        sm = lambda k: sum((d.get(k) or 0) for d in mine)
        t = days[-1]
        return {"today_kwh": t.get("kwh"), "month_kwh": sm("kwh"),
                "today_cost": t.get("cost"), "month_cost": round(sm("cost"), 2),
                "today_rx": t.get("rx"), "today_tx": t.get("tx"),
                "month_rx": sm("rx"), "month_tx": sm("tx"),
                "has_power": t.get("kwh") is not None, "has_net": t.get("rx") is not None}

    def api_net_bytes_history(self, range_):
        """各网卡累计字节时间序列（聚合 net_rx_bytes:* / net_tx_bytes:*，SQL 内降采样）。"""
        seconds = self._RANGE_SECONDS.get(range_, 3600)
        db = self.collector.db
        span = self._span(seconds)
        mr, mt = db.metrics_with_prefix("net_rx_bytes:"), db.metrics_with_prefix("net_tx_bytes:")
        bk = db.bucket_for(mr + mt, seconds)
        rx = db.sum_series(mr, seconds, span=span, bucket=bk)
        tx = db.sum_series(mt, seconds, span=span, bucket=bk)
        return self._merge_pair(rx, tx, "rx", "tx")

    @staticmethod
    def _merge_pair(a, b, ka, kb):
        """两条序列按时间戳对齐（缺失补 0），与旧版输出格式一致。"""
        am, bm = dict(a), dict(b)
        order = sorted(set(am) | set(bm))
        return {ka: [[t, round(am.get(t, 0), 1)] for t in order],
                kb: [[t, round(bm.get(t, 0), 1)] for t in order]}

    def api_ctr_history(self, range_):
        """容器累计流量时间序列（聚合 ctr_in:* / ctr_out:*，SQL 内降采样）。"""
        seconds = self._RANGE_SECONDS.get(range_, 3600)
        db = self.collector.db
        span = self._span(seconds)
        mi, mo = db.metrics_with_prefix("ctr_in:"), db.metrics_with_prefix("ctr_out:")
        bk = db.bucket_for(mi + mo, seconds)
        ci = db.sum_series(mi, seconds, span=span, bucket=bk)
        co = db.sum_series(mo, seconds, span=span, bucket=bk)
        return self._merge_pair(ci, co, "points", "out")

    @staticmethod
    def _csv_line(row):
        buf = io.StringIO()
        csv.writer(buf).writerow(row)
        return buf.getvalue().encode("utf-8")

    @staticmethod
    def _iso(ts):
        try:
            return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
        except Exception:
            return str(ts)

    def _iter_wide_csv(self, seconds, cols, rows, empty_lines):
        """宽表 CSV 生成器：rows 为按 ts 排序的 (ts, metric, value) 迭代器，逐时刻输出一行。"""
        if not cols:
            yield "\ufeff".encode("utf-8")
            for line in empty_lines:
                yield self._csv_line(line)
            return
        yield "\ufeff".encode("utf-8")   # 加 BOM，Excel/WPS 直接打开不乱码
        yield self._csv_line(["时间(本地)", "unix_ts"] + cols)
        cur_ts, cur = None, {}
        for ts, metric, value in rows:
            try:
                ts = float(ts)
                value = float(value)
                if not math.isfinite(value):
                    continue
            except Exception:
                continue
            if ts != cur_ts:
                if cur_ts is not None:
                    yield self._csv_line([self._iso(cur_ts), "%.3f" % cur_ts] + [cur.get(c, "") for c in cols])
                cur_ts, cur = ts, {}
            cur[metric] = value
        if cur_ts is not None:
            yield self._csv_line([self._iso(cur_ts), "%.3f" % cur_ts] + [cur.get(c, "") for c in cols])

    def iter_traffic_csv(self, range_):
        """导出流量统计 CSV（流式）。"""
        seconds = self._RANGE_SECONDS.get(range_, 604800) if range_ in self._RANGE_SECONDS else 604800
        db = self.collector.db
        pf = ["net_", "ctr_"]
        cols = db.export_columns(seconds, prefixes=pf)
        return self._iter_wide_csv(seconds, cols, db.iter_rows(seconds, prefixes=pf),
                                   [["说明", "流量历史库暂无采样数据"]])

    def iter_power_csv(self, range_):
        """导出功耗统计 CSV（流式，完整区间；旧版受 7200 行上限截断）。"""
        seconds = self._RANGE_SECONDS.get(range_, 604800) if range_ in self._RANGE_SECONDS else 604800
        db = self.collector.db

        def gen():
            yield "\ufeff".encode("utf-8")
            yield self._csv_line(["时间(本地)", "unix_ts", "功耗(W)", "估算功耗(W)"])
            cur_ts, cur = None, {}
            for ts, metric, value in db.iter_rows(seconds, metrics=["power", "power_est"]):
                if ts != cur_ts:
                    if cur_ts is not None and "power" in cur:
                        yield self._csv_line([self._iso(cur_ts), "%.3f" % cur_ts, cur["power"],
                                              cur.get("power_est", "")])
                    cur_ts, cur = ts, {}
                cur[metric] = value
            if cur_ts is not None and "power" in cur:
                yield self._csv_line([self._iso(cur_ts), "%.3f" % cur_ts, cur["power"], cur.get("power_est", "")])
        return gen()

    def api_gpu(self, diag=False, refresh=False):
        """GPU 实时监控；diag=True 时附带核显读数诊断（PMU / RC6 / 驱动，可直接贴到问题反馈）。
        refresh=True 时强制刷新 _GPU_IDENT_CACHE（用户在设置页点「重新检测显卡」用）。"""
        if refresh:
            _GPU_IDENT_CACHE.update(ts=0.0, list=None)
            # 同时强制下一轮采集立即重跑 collect_gpu
            try:
                self.collector._last_gpu_ts = 0.0
            except Exception:
                pass
        gpus = self.collector.get_snapshot().get("gpu", [])
        out = {"gpu": gpus}
        if diag:
            intel = [g for g in gpus if g.get("vendor") == "8086"]
            pci = intel[0].get("pci") if intel else None
            try:
                out["diag"] = intel_gpu_diag(pci)
                out["diag"]["intel_gpu_found"] = bool(intel)
                out["diag"]["version"] = VERSION
            except Exception as e:
                out["diag"] = {"error": str(e)[:200]}
        return out

    def api_memory(self):
        """内存插槽 SPD。"""
        return self.collector.get_snapshot().get("memory", {"items": [], "dual": False})

    def api_weather(self):
        """实时天气（需外网，成功缓存 30 分钟，失败只缓存 2 分钟便于尽快恢复）。"""
        now = time.time()
        if self._weather_cache:
            ttl = 1800 if self._weather_cache.get("ok") else 120
            if (now - self._weather_ts) < ttl:
                return self._weather_cache
        w = fetch_weather(self.config.get("weather_city") or "")
        self._weather_cache = w
        self._weather_ts = now
        return w

    def api_report(self):
        """一键健康报告：从历史库聚合生成 JSON / CSV / HTML。"""
        try:
            snap = self.collector.get_snapshot()
        except Exception:
            traceback.print_exc()
            snap = {}
        seconds = 86400 * 7  # 最近 7 天
        try:
            # SQL 内逐指标聚合（旧版 fetchall 7 天全部行，Docker 主机约 200 万行 / 400MB 峰值内存）
            agg = self.collector.db.report_stats(seconds)
        except Exception:
            traceback.print_exc()
            agg = {}
        summary = {}
        for metric, a in agg.items():
            summary[metric] = {
                "last": round(a["last"], 2),
                "max": round(a["max"], 2),
                "avg": round(a["sum"] / a["n"], 2) if a["n"] else None,
                "samples": a["n"],
            }
        # 阈值判定：与界面「设置 → 提醒阈值」同口径（ui.json thresholds，缺省用 THRESHOLD_SPEC 默认值）
        th = sanitize_thresholds((self.api_ui_get().get("ui") or {}).get("thresholds"))
        alerts = []

        def _judge(metric, stat, item, warn_k, crit_k, unit):
            v = (summary.get(metric) or {}).get(stat)
            if v is None:
                return
            if v >= th[crit_k]:
                alerts.append({"level": "crit", "item": item, "value": v, "threshold": "≥%s%s" % (th[crit_k], unit)})
            elif v >= th[warn_k]:
                alerts.append({"level": "warn", "item": item, "value": v, "threshold": "≥%s%s" % (th[warn_k], unit)})

        _judge("temp", "max", "CPU 温度（峰值）", "tempWarn", "tempCrit", "°C")
        _judge("cpu", "avg", "CPU 占用（平均）", "cpuWarn", "cpuCrit", "%")
        _judge("mem", "max", "内存占用（峰值）", "memWarn", "memCrit", "%")
        _judge("disk_total", "max", "存储占用（峰值）", "capWarn", "capCrit", "%")
        return {
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "version": VERSION,
            "summary": summary,
            "alerts": alerts,
            "thresholds": th,
            "overview": snap,
        }

    def api_report_html(self):
        """生成健康报告 HTML（内嵌迷你趋势条）。"""
        try:
            data = self.api_report()
            s = data["summary"] or {}
            rows_html = ""
            for m in ("cpu", "mem", "load1", "disk_total", "temp", "temp_mb", "power", "fan_avg"):
                a = s.get(m)
                if not isinstance(a, dict):
                    continue
                def _fmt(v):
                    try:
                        f = float(v)
                        return "--" if not math.isfinite(f) else ("%.2f" % f)
                    except Exception:
                        return "--"
                rows_html += (
                    "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>"
                    % (_metric_label(m), _fmt(a.get("avg")), _fmt(a.get("max")),
                       _fmt(a.get("last")), a.get("samples", 0))
                )
            alerts_html = ""
            if data["alerts"]:
                for al in data["alerts"]:
                    color = "#f59e0b" if al.get("level") == "warn" else "#ef4444"
                    alerts_html += '<div style="color:%s">⚠ %s：%s（阈值 %s）</div>' % (
                        color, al.get("item", ""), al.get("value", "--"), al.get("threshold", ""))
            else:
                alerts_html = '<div style="color:#10b981">✓ 当前无活动告警</div>'
            html = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>fnMonitor 健康报告</title><style>
body{font-family:system-ui,'PingFang SC',sans-serif;background:#f1f5f9;margin:0;padding:24px;color:#0f172a}
.card{background:#fff;border-radius:16px;padding:24px;margin:16px 0;box-shadow:0 1px 3px rgba(0,0,0,.08)}
h1{font-size:22px;margin:0 0 4px}h2{font-size:16px;color:#334155;margin:0 0 12px}
table{width:100%%;border-collapse:collapse}th,td{text-align:left;padding:8px 12px;border-bottom:1px solid #e2e8f0}
th{color:#64748b;font-weight:600;font-size:13px}.meta{color:#94a3b8;font-size:13px}
.badge{display:inline-block;background:#ecfdf5;color:#059669;border-radius:999px;padding:2px 10px;font-size:12px}
</style></head><body>
<h1>fnMonitor · 健康报告</h1><div class="meta">生成时间：%(t)s ｜ 版本 v%(v)s</div>
<div class="card"><h2>告警摘要</h2>%(alerts)s</div>
<div class="card"><h2>指标统计（最近 7 天）</h2>
<table><tr><th>指标</th><th>平均</th><th>最大</th><th>最近</th><th>样本数</th></tr>%(rows)s</table></div>
</body></html>""" % {
                "t": data["generated_at"], "v": VERSION,
                "alerts": alerts_html, "rows": rows_html,
            }
            return html.encode("utf-8")
        except Exception:
            traceback.print_exc()
            return ("<html><body><h2>报告生成失败</h2>"
                    "<p>生成健康报告时发生错误，请查看服务日志（journalctl / 应用日志）中的异常堆栈。</p>"
                    "</body></html>").encode("utf-8")

    def api_docker_action(self, cid, action):
        if not cid:
            return {"ok": False, "error": "缺少容器 ID"}
        result = docker_action(cid, action)
        # 操作成功后立即刷新 docker 缓存，前端可马上看到新状态
        if result.get("ok"):
            try:
                self.collector._last_docker = collect_docker()
                self.collector._last_docker_ts = time.time()
            except Exception:
                pass
        return result

    def api_vm_action(self, uuid, action):
        if not uuid:
            return {"ok": False, "error": "缺少虚拟机 UUID"}
        result = vm_action(uuid, action)
        # 无论成败都丢弃缓存：前端随后轮询能立刻看到新状态
        self.vms.invalidate()
        return result

    def iter_history_csv(self, range_):
        """历史指标导出为 CSV 宽表（每行一个时间点，各指标一列），流式输出。"""
        seconds = {"1h": 3600, "6h": 21600, "24h": 86400, "7d": 604800, "all": 0}.get(range_, 604800)
        db = self.collector.db
        try:
            found = db.export_columns(seconds)
        except Exception:
            traceback.print_exc()
            found = []
        # 固定核心指标靠前，其余（分区/网卡等）按出现顺序追加
        fixed = ["cpu", "mem", "load1", "disk_total", "temp"]
        cols = [m for m in fixed if m in found] + [m for m in found if m not in fixed]
        return self._iter_wide_csv(seconds, cols, db.iter_rows(seconds), [
            ["说明", "历史库暂无采样数据"],
            ["提示", "历史数据每 60 秒写入一条，请等待后台采集后再导出；若持续为空，可访问 /api/history/diag 查看历史库状态"]])

    def api_monthly_summary(self):
        """返回最近的月度汇总数据（上月优先，无则取最近一条）。

        数据来自 monthly_summary 表（水位线归档：cleanup 前与月初各数据只计入一次）。
        速率型指标返回 avg/max/min；累计型指标（流量）返回月内差值 = last_val - first_val。
        """
        enabled = bool(int(self.config.get("monthly_summary_enabled", 0) or 0))
        retention = int(self.config.get("retention_days", 7))
        try:
            got = self.collector.db.monthly_rows()   # 休眠保护：硬盘休眠时返回上次结果，不读库
        except Exception:
            traceback.print_exc()
            got = None
        if not got:
            return {"available": False, "enabled": enabled,
                    "retention_days": retention,
                    "note": "暂无汇总数据（需开启开关后等待后台采集归档）"}
        y, m, rows = got
        hist_interval = int(self.config.get("history_interval", 60))
        result = {"year": y, "month": m, "available": True, "enabled": enabled,
                  "retention_days": retention}
        net_rx_total = 0
        net_tx_total = 0
        for metric, s, cnt, mx, mn, fv, lv in rows:
            avg = (s / cnt) if cnt else 0
            if metric == "cpu":
                result["cpu"] = {"avg": round(avg, 1), "max": round(mx or 0, 1), "min": round(mn or 0, 1)}
            elif metric == "mem":
                result["mem"] = {"avg": round(avg, 1), "max": round(mx or 0, 1), "min": round(mn or 0, 1)}
            elif metric == "disk_total":
                result["disk"] = {"avg": round(avg, 1), "max": round(mx or 0, 1)}
            elif metric == "temp":
                result["temp"] = {"avg": round(avg, 1), "max": round(mx or 0, 1), "min": round(mn or 0, 1)}
            elif metric == "power":
                kwh = round((s or 0) * hist_interval / 3_600_000, 2)
                rate = float(self.config.get("power_rate_yuan", 0.6))
                result["power"] = {"avg_w": round(avg, 1), "max_w": round(mx or 0, 1),
                                   "kwh": kwh, "yuan": round(kwh * rate, 2)}
            elif metric == "load1":
                result["load1"] = {"avg": round(avg, 2), "max": round(mx or 0, 2)}
            elif metric == "fan_avg":
                result["fan"] = {"avg": round(avg, 0)}
            elif metric.startswith("net_rx_bytes:"):
                net_rx_total += max(0, (lv or 0) - (fv or 0))
            elif metric.startswith("net_tx_bytes:"):
                net_tx_total += max(0, (lv or 0) - (fv or 0))
        result["net_rx"] = net_rx_total
        result["net_tx"] = net_tx_total
        # 提示：retention 不足整月时告知用户已启用叠加保存
        if enabled and retention < 31:
            result["note"] = "历史保留天数 %d 不足整月，已自动叠加保存汇总统计" % retention
        return result

    def api_export_status(self):
        """当前状态全量快照导出为 JSON。"""
        return {
            "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "version": VERSION,
            "overview": json.loads(self.api_overview().decode("utf-8")),   # 已去除口令哈希等敏感字段
            "docker": self.api_docker(),
            "modules": self.api_modules(),
            "processes": self.api_processes(),
            "apps": self.api_apps(),
            "system": self.api_system(),
        }


def _metric_label(m):
    """历史指标名 → 中文标签（健康报告用）。"""
    return {
        "cpu": "CPU 使用率 %", "mem": "内存占用 %", "load1": "系统负载",
        "disk_total": "磁盘占用 %", "temp": "CPU 温度 °C", "temp_mb": "主板温度 °C",
        "power": "整机功耗 W", "fan_avg": "风扇平均 RPM", "net_rx": "网络下行", "net_tx": "网络上行",
    }.get(m, m)


_SECRET_ARG_RE = re.compile(
    r"(?i)((?:^|[\s\-])(?:[\w.-]*(?:pass(?:word|wd)?|pwd|token|secret|api[_-]?key|access[_-]?key|auth[_-]?key)"
    r"[\w.-]*)(?:=|:|\s+))(\S+)")


def _redact_args(args):
    """进程命令行脱敏：password=xxx / --token xxx 等参数值替换为 ***。"""
    try:
        return _SECRET_ARG_RE.sub(lambda m: m.group(1) + "***", args)
    except Exception:
        return args


def _clk_tck():
    """USER_HZ（每秒时钟滴答数），/proc/[pid]/stat 的 utime/stime 单位。"""
    try:
        v = int(os.sysconf("SC_CLK_TCK"))
        return v if v > 0 else 100
    except Exception:
        return 100


def _page_size():
    try:
        v = int(os.sysconf("SC_PAGE_SIZE"))
        return v if v > 0 else 4096
    except Exception:
        return 4096


def _uptime_seconds(proc_root="/proc"):
    try:
        return float(read_text(os.path.join(proc_root, "uptime")).split()[0])
    except Exception:
        return 0.0


def _proc_stat_snapshot(proc_root="/proc"):
    """遍历 {proc_root}/[pid]/stat，返回 {pid: (cpu_ticks, starttime, rss_bytes, comm)}。

    只读 stat 一个文件：utime+stime 用于算 CPU 增量，starttime 用于识别 PID 复用
    （同一 PID 换了进程就不能相减），rss（页数）用于内存占比，comm 直接从括号段取。
    进程退出时的竞态用 try/except 跳过，不影响整体。proc_root 可注入，便于用假
    /proc 目录做回归测试。"""
    snap = {}
    try:
        names = os.listdir(proc_root)
    except Exception:
        return snap
    page = _page_size()
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(os.path.join(proc_root, name, "stat"), "rb") as fh:
                raw = fh.read().decode("utf-8", "replace")
        except Exception:
            continue
        # comm 可能含空格和括号，取最后一个 ')' 才是字段起点
        lp = raw.rfind(")")
        sp = raw.find("(")
        if lp < 0 or sp < 0 or sp > lp:
            continue
        fields = raw[lp + 2:].split()
        if len(fields) < 22:      # 需要到第 24 列 rss
            continue
        try:
            ticks = int(fields[11]) + int(fields[12])   # utime + stime（第 14、15 列）
            start = int(fields[19])                     # starttime（第 22 列）
            rss = int(fields[21]) * page                # rss 页数 → 字节（第 24 列）
        except Exception:
            continue
        snap[int(name)] = (ticks, start, rss, raw[sp + 1:lp])
    return snap


_UID_NAMES = None
_UID_NAMES_LOCK = threading.Lock()


def _uid_names():
    """uid → 用户名映射。直接读 /etc/passwd，不走 NSS，避免 LDAP/AD 环境下卡住。"""
    global _UID_NAMES
    with _UID_NAMES_LOCK:
        if _UID_NAMES is None:
            table = {0: "root"}
            for line in read_text("/etc/passwd").splitlines():
                parts = line.split(":")
                if len(parts) >= 3 and parts[2].isdigit():
                    table.setdefault(int(parts[2]), parts[0])
            _UID_NAMES = table
        return _UID_NAMES


def _proc_uid(pid, proc_root="/proc"):
    for line in read_text(os.path.join(proc_root, str(pid), "status")).splitlines():
        if line.startswith("Uid:"):
            try:
                return int(line.split()[1])     # 第一个是 real uid
            except Exception:
                return -1
    return -1


def _proc_args(pid, comm, proc_root="/proc"):
    """完整命令行；内核线程没有 cmdline，按 ps 的惯例显示 [comm]。"""
    raw = read_text(os.path.join(proc_root, str(pid), "cmdline")).replace("\x00", " ").strip()
    if raw:
        return raw
    return "[%s]" % comm if comm else "[%d]" % pid


class ProcSampler(threading.Thread):
    """后台线程：每 10 秒采一次进程快照，算出这一区间的平均 CPU 占用。

    为什么不再调 ps —— 三个问题都在 ps 的 %CPU 口径上：
    1. ps 自己会出现在结果里。它的 %CPU = 累计CPU时间 ÷ 进程存活时间，而它只活
       几十毫秒又要扫几千个进程，分母极小，于是首页进程卡永远挂着一条假的 600%。
       fnOS 资源管理器按秒级采样，短命的 ps 根本抓不到，两边自然对不上。
    2. ps 的 pcpu 是进程整个生命周期的平均值，不是当前占用，长跑进程会严重滞后。
    3. 每次刷新都要 fork+exec 一次 ps，在这台机器上本身就是笔开销。
    改为直接读 /proc/[pid]/stat 并与上一轮快照做差：得到真实的区间占用百分比，
    不产生任何新进程，也不会再出现采集器污染列表的情况。
    """
    INTERVAL = 10.0

    def __init__(self, proc_root="/proc"):
        super().__init__(daemon=True, name="fnm-proc-sampler")
        self._proc_root = proc_root
        self._lock = threading.Lock()
        self._tick_lock = threading.Lock()
        self._rows = []
        self._snap = {}
        self._ts = 0.0
        self._unsupported = False

    def run(self):
        while True:
            try:
                # 「进程」版块被隐藏时停采：这条线程每 10 秒全量扫一遍 /proc，
                # 是纯 CPU 开销，且进程数据只被首页进程卡使用，停掉不影响别的面板
                if RUNTIME.get("collect_procs", True):
                    self.tick()
            except Exception:
                pass
            time.sleep(self.INTERVAL)

    def tick(self, bootstrap=False):
        with self._tick_lock:
            self._tick(bootstrap)

    def _tick(self, bootstrap=False):
        if self._unsupported:
            return
        now = time.time()
        snap = _proc_stat_snapshot(self._proc_root)
        if not snap:
            # 非 Linux 或 /proc 不可读：标记后不再重复扫
            self._unsupported = not is_linux()
            return
        clk = _clk_tck()
        prev, prev_ts = self._snap, self._ts
        dt = now - prev_ts if prev_ts > 0 else 0.0
        need_uptime = bootstrap or dt < 1.0
        uptime = _uptime_seconds(self._proc_root) if need_uptime else 0.0

        scored = []
        for pid, (ticks, start, rss, comm) in snap.items():
            old = prev.get(pid)
            if old is not None and old[1] == start and dt >= 1.0:
                pct = (ticks - old[0]) * 100.0 / (clk * dt)     # 区间平均占用
            else:
                # 首次采样或新进程：退化为生命周期平均值，下一轮就转为区间值
                elapsed = uptime - start / float(clk) if uptime > 0 else 0.0
                pct = ticks * 100.0 / (clk * elapsed) if elapsed > 0.05 else 0.0
            scored.append((max(0.0, pct), rss, pid, comm))

        # CPU 相同的按内存降序，0% 的进程也能给出有用的排序
        scored.sort(key=lambda item: (-item[0], -item[1]))
        total = read_meminfo().get("total") or 0
        names = _uid_names()
        rows = []
        for pct, rss, pid, comm in scored[:30]:
            uid = _proc_uid(pid, self._proc_root)
            rows.append({
                "pid": pid,
                "user": names.get(uid, str(uid) if uid >= 0 else "?"),
                "cpu": round(pct, 1),
                "mem": round(rss * 100.0 / total, 1) if total else 0.0,
                "rss": rss,
                "comm": comm,
                "args": _redact_args(_proc_args(pid, comm, self._proc_root))[:160],
            })

        self._snap = snap
        self._ts = now
        with self._lock:
            self._rows = rows

    def top(self, limit=20):
        if not self._rows:
            self.tick(bootstrap=True)      # 首次调用同步出一份，避免首页空白
        with self._lock:
            return [dict(row) for row in self._rows[:limit]]


_PROC_SAMPLER = None
_PROC_SAMPLER_LOCK = threading.Lock()


def _proc_sampler():
    global _PROC_SAMPLER
    with _PROC_SAMPLER_LOCK:
        if _PROC_SAMPLER is None:
            sampler = ProcSampler()
            sampler.tick(bootstrap=True)
            sampler.start()
            _PROC_SAMPLER = sampler
        return _PROC_SAMPLER


def top_processes(limit=20):
    """进程 TOP（按区间 CPU 占用降序）。数据来自 ProcSampler 的后台快照。"""
    return _proc_sampler().top(limit)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def _launcher_cfg_candidates():
    """桌面入口 ui/config 的全部候选位置。
    关键：应用可执行目录（target，server.py 所在）下的 ui/config 与应用基础目录
    /var/apps/{appname}/ui/config 是两个不同文件——fnOS 应用中心 / 桌面从基础目录
    读取入口配置（同 v2.12.1 发现 manifest 从基础目录读取）。只写 target 下的文件
    对桌面无效（v2.16.0 切换不生效的根因）。返回 [(路径, 是否允许新建), ...]，
    允许新建仅限 fnOS 应用基础目录（缺失时用应用内原始配置补建）。"""
    app_dir = os.path.dirname(os.path.abspath(__file__))
    app_name = os.environ.get("TRIM_APPNAME", "") or "fnmonitor.appstore"
    cands = [(os.path.join(app_dir, "ui", "config"), True)]
    seen = {os.path.abspath(os.path.normpath(c[0])) for c in cands}
    bases = [os.path.dirname(app_dir),           # target 的父目录即基础目录的布局
             "/var/apps/%s" % app_name,          # fnOS 应用基础目录（桌面实际读取）
             "/usr/trim/apps/%s" % app_name,
             "/var/lib/fnos/apps/%s" % app_name,
             "/usr/local/apps/@appcenter/%s" % app_name]
    # 应用可能装在任意存储池的 @appcenter 下，按当前机器实际存在的根目录补齐
    bases.extend([os.path.join(root, app_name) for root in _appcenter_roots()])
    for base in bases:
        if not base or not base.strip("/"):
            continue
        p = os.path.join(base, "ui", "config")
        ap = os.path.abspath(os.path.normpath(p))
        if ap in seen:
            continue
        seen.add(ap)
        allow_new = bool(re.match(
            r"^/(var/apps|usr/trim/apps|var/lib/fnos/apps|usr/local/apps/@appcenter|vol\d+/@appcenter)/",
            ap.replace("\\", "/")))
        cands.append((p, allow_new))
    return cands


def apply_launcher_entry(mode=None, port=None):
    """把打开方式（type）与监听端口（port）写入桌面入口 ui/config（.url 条目），
    同步写入全部候选位置（应用可执行目录 + /var/apps/{appname} 基础目录等），
    基础目录缺失 ui/config 时用应用内原始配置补建；随后调用 sync_launcher_db
    同步 fnOS 应用中心数据库——真机实证桌面点击行为由数据库决定（磁盘 ui/config
    仅在安装/升级时被物化进库），只改文件无效。
    mode: "iframe"=点击桌面图标在飞牛内嵌窗口打开；"url"=点击桌面图标直接在浏览器
          新标签页打开（不再弹出内嵌窗口）；None=不修改 type。
    port: 服务实际监听端口（桌面图标按该端口连接）；None=不修改 port。
    用户切换打开方式时由保存接口调用本函数（改完刷新桌面页即生效）；升级包会覆盖
    ui/config 并把数据库重置为包默认 iframe，故应用启动时也按用户配置重新应用一次
    （不重启任何服务，由前端占位页兜底）。
    返回 (是否成功, 说明)，说明含各位置写入与数据库同步结果，便于真机排查。"""
    if mode is not None and mode not in ("iframe", "url"):
        return False, "不支持的打开方式: %s" % mode
    try:
        port = None if port is None else int(port)
    except Exception:
        return False, "端口无效: %r" % (port,)
    if port is not None and port <= 0:
        port = None
    # 商店版下即使 mode/port 都没变，也要检查并删除 ui/config 里残留的 port 字段
    # （否则 fnOS 看到 port 字段会把应用判定为独立端口模式，网关 404）。
    if mode is None and port is None and not APPSTORE_MODE:
        return True, "无变更"
    default_raw = None
    wrote, any_change, failed = [], False, []
    for cfg_path, allow_new in _launcher_cfg_candidates():
        try:
            if os.path.isfile(cfg_path):
                with open(cfg_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            elif allow_new and default_raw:
                # 基础目录缺少 ui/config：以应用可执行目录当前配置补建（桌面从此读取）
                data = json.loads(default_raw)
                os.makedirs(os.path.dirname(cfg_path), exist_ok=True)
            else:
                continue
        except Exception as e:
            failed.append("%s: %s" % (cfg_path, e))
            continue
        if default_raw is None and os.path.isfile(cfg_path):
            try:
                with open(cfg_path, "r", encoding="utf-8") as f:
                    default_raw = f.read()
            except Exception:
                pass
        try:
            changed = False
            for entry in (data.get(".url") or {}).values():
                if not isinstance(entry, dict):
                    continue
                if mode is not None and entry.get("type") != mode:
                    entry["type"] = mode
                    changed = True
                # 商店版（port=None 且 APPSTORE_MODE）：如果 ui/config 里残留 port 字段，
                # 删掉它——否则 fnOS 看到 port 字段就把应用判定为"独立端口模式"，网关 404。
                if port is None and APPSTORE_MODE and "port" in entry:
                    del entry["port"]
                    changed = True
                elif port is not None and str(entry.get("port") or "") != str(port):
                    entry["port"] = str(port)
                    changed = True
            if changed:
                any_change = True
                tmp = cfg_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=4)
                os.replace(tmp, cfg_path)
            wrote.append(cfg_path)
        except Exception as e:
            failed.append("%s: %s" % (cfg_path, e))
    file_ok = not failed
    # 去 root 后，运行期 fnmonitor 用户无法写系统路径的 ui/config。
    # 只要应用自身目录的 ui/config（第一个候选）写成功，就算核心成功；
    # 系统路径的写入失败降级为警告，不阻塞用户操作，留到升级时由回调同步。
    if not wrote:
        file_msg = ("桌面入口写入失败: %s" % "; ".join(failed)) if failed else \
            "未找到任何可写的桌面入口配置 ui/config"
    elif not any_change:
        file_msg = "桌面入口已一致（%d 处，无需变更）" % len(wrote)
    else:
        file_msg = "桌面入口已更新 %d 处%s" % (len(wrote),
              ("（含 %s）" % "、".join(wrote[1:])) if len(wrote) > 1 else "")
        if failed:
            file_msg += "；部分失败: %s" % "; ".join(failed)
    db_ok, db_msg = sync_launcher_db(mode=mode, port=port)
    # 运行期非 root：系统路径（ui/config）写入已降级为警告，不再当失败；
    # 但 psql 落库必须按真实结果返回——PR #60 起 fnmonitor 用户经
    # /etc/sudoers.d/fnmonitor_psql 白名单可跑 psql，若白名单未生效
    # （手动安装通道无 root 回调等），不能再吞掉失败让用户拿到假成功。
    _euid = os.geteuid() if hasattr(os, "geteuid") else 0
    if _euid != 0:
        file_ok = True  # 系统路径写入失败已降级为警告
    return (file_ok and db_ok), file_msg + (("；" + db_msg) if db_msg else "")


def _launcher_launchname():
    """桌面入口标识（manifest 的 desktop_applaunchname，即 ui/config .url 下的 key）。
    fnOS 数据库以该标识定位应用的入口记录（app_service.service_name 等）。从首个
    存在的 ui/config 候选读取。"""
    for cfg_path, _allow_new in _launcher_cfg_candidates():
        try:
            if os.path.isfile(cfg_path):
                with open(cfg_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                keys = [k for k in (data.get(".url") or {}) if k]
                if keys:
                    return keys[0]
        except Exception:
            continue
    return None


def sync_launcher_db(mode=None, port=None):
    """把打开方式/端口同步进 fnOS 的 PostgreSQL 数据库。
    真机实证的最终生效链路：磁盘 ui/config 仅在安装/升级时被物化进库，此后桌面
    点击行为完全由数据库决定——appcenter.app_service.type 是终极数据源（应用中心
    重启约 20 秒后系统据此全量重建 trim_sac.entry 表），appcenter.app_open.open_type
    同期物化；trim_sac.entry 是桌面会话当前的入口数据，直接更新后刷新桌面页即生效，
    无需重启任何系统服务。升级/重装会把库重置为包默认 iframe，故应用启动时也调用
    本函数拉齐。应用以 root 运行，经 sudo -u postgres psql 执行（SQL 走 stdin 避开
    shell 引号转义），逐表 SELECT 当前值、不一致才 UPDATE。非 fnOS 环境（Windows
    开发机）或非 root 运行时跳过并视为成功。返回 (是否成功, 说明)。"""
    if os.name == "nt":
        return True, ""
    # 不再限定 root：fnmonitor 用户通过 sudoers 白名单也能跑 psql（见 _priv_init.sh）
    # 这样商店版（fnmonitor 用户跑）启动时也能自动修复 entry/app_service 表。
    launch = _launcher_launchname()
    if not launch:
        return True, ""

    # 不依赖当前进程的 PATH：不同系统 sudo/psql 的安装位置不同
    sudo_bin = shutil.which("sudo") or next(
        (p for p in ("/usr/bin/sudo", "/bin/sudo") if os.path.isfile(p)), "")
    psql_bin = shutil.which("psql") or next(
        (p for p in ("/usr/bin/psql", "/usr/local/bin/psql") if os.path.isfile(p)), "")
    if not sudo_bin or not psql_bin:
        print("[fnmonitor] 未找到 sudo/psql，跳过桌面入口数据库同步", flush=True)
        return True, ""

    def psql(db, sql):
        r = subprocess.run(
            [sudo_bin, "-u", "postgres", psql_bin, "-U", "postgres", "-d", db,
             "-At", "-v", "ON_ERROR_STOP=1"],
            input=sql.encode("utf-8"), capture_output=True, timeout=25)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.decode("utf-8", "ignore").strip()
                               or "psql 退出码 %d" % r.returncode)
        return r.stdout.decode("utf-8", "ignore").strip()

    def lit(v):
        # SQL 字符串字面量用 dollar-quoting，避开引号转义问题
        return "$fn$%s$fn$" % v

    changed = []
    try:
        if mode is not None:
            # 应用中心库：type 为终极数据源，open_type 与之同期物化
            cur = psql("appcenter",
                       "SELECT COALESCE((SELECT type FROM app_service WHERE service_name = %s), '')"
                       " || '|' || COALESCE((SELECT open_type FROM app_open WHERE content = %s), '');"
                       % (lit(launch), lit(launch)))
            svc_type, _, open_type = cur.partition("|")
            if svc_type != mode:
                psql("appcenter",
                     "UPDATE app_service SET type = %s WHERE service_name = %s;"
                     % (lit(mode), lit(launch)))
                changed.append("app_service.type")
            if open_type != mode:
                psql("appcenter",
                     "UPDATE app_open SET open_type = %s WHERE content = %s;"
                     % (lit(mode), lit(launch)))
                changed.append("app_open.open_type")
            # 桌面入口表：直接改即可让当前桌面会话生效（应用中心重启后会被系统重建）
            cur = psql("trim_sac",
                       "SELECT COALESCE((SELECT open_type FROM entry WHERE service_name = %s), '');"
                       % lit(launch))
            if cur != mode:
                psql("trim_sac",
                     "UPDATE entry SET open_type = %s WHERE service_name = %s;"
                     % (lit(mode), lit(launch)))
                changed.append("entry.open_type")
        if port is not None:
            # 应用中心库 url/default_url 规范形如 http://${host}:<port>/（保留原协议）。
            # 2.42.42-44 的网关残留同步曾把 db 污染成 http://${host}/app/fnmonitor/
            # 与 entry.url 的 path=/app/fnmonitor/ + port=""，旧正则只匹配带端口的地址
            # 不会复位（issue #64 追加）。这里统一按规范值比对，偏离即复位。
            cur = psql("appcenter",
                       "SELECT COALESCE(url, ''), COALESCE(default_url, '') "
                       "FROM app_service WHERE service_name = %s LIMIT 1;"
                       % lit(launch))
            cur_url, _, cur_default = cur.partition("|")
            m = re.match(r"^([a-z]+)://", cur_url or "")
            scheme = m.group(1) if m else "http"
            want_url = "%s://${host}:%d/" % (scheme, port)
            if cur_url and (cur_url != want_url or cur_default != want_url):
                psql("appcenter",
                     "UPDATE app_service SET url = %s, default_url = %s WHERE service_name = %s;"
                     % (lit(want_url), lit(want_url), lit(launch)))
                changed.append("app_service.url")
            # 桌面入口表 url 为 JSON（protocol/port/path），桌面据此拼出完整地址；
            # 被污染的 path=/app/fnmonitor/、port="" 也一并复位成根路径 + 本机端口。
            cur = psql("trim_sac",
                       "SELECT COALESCE((SELECT url FROM entry WHERE service_name = %s), '');"
                       % lit(launch))
            try:
                eurl = json.loads(cur) if cur else {}
            except Exception:
                eurl = {}
            if isinstance(eurl, dict) and (
                    str(eurl.get("port") or "") != str(port)
                    or str(eurl.get("path") or "/") != "/"):
                new_eurl = json.dumps(
                    {"protocol": eurl.get("protocol") or "",
                     "port": str(port),
                     "path": "/"},
                    separators=(",", ":"), ensure_ascii=False)
                psql("trim_sac",
                     "UPDATE entry SET url = %s WHERE service_name = %s;"
                     % (lit(new_eurl), lit(launch)))
                changed.append("entry.url")
        # ---- 统一网关字段：只清除历史残留，不再主动写入（Issue #64）----
        # 2.42.43 起改用 fnOS 标准反代（manifest service_port=8777 + ui/config
        # 的 port 字段），运行期不再创建 unix socket。旧版本会把
        # gateway_socket / gateway_prefix 写进 appcenter.app_service，
        # fnOS 按它去连一个并不存在的 socket → 桌面图标 502。
        # 这里只把残留字段清空，url / entry.url 一律不碰：/app/fnmonitor/
        # 走标准反代即可，避免改动正在正常工作的路由。
        cur = psql("appcenter",
                   "SELECT COALESCE(gateway_socket, '') || '|' || COALESCE(gateway_prefix, '') "
                   "FROM app_service WHERE service_name = %s LIMIT 1;"
                   % lit(launch))
        cur_socket, _, cur_prefix = (cur or "").partition("|")
        if cur_socket or cur_prefix:
            psql("appcenter",
                 "UPDATE app_service SET gateway_socket = '', gateway_prefix = '' "
                 "WHERE service_name = %s;" % lit(launch))
            changed.append("app_service(清除网关残留)")
    except Exception as e:
        return False, "桌面入口数据库同步失败: %s" % e
    if changed:
        return True, "桌面入口数据库已更新: %s" % "、".join(changed)
    return True, "入口数据库已一致"


def load_config(data_dir):
    """读取 config.json（逐项容错：单个字段格式错误不影响其余字段，尤其不能让鉴权静默失效）。
    发现旧版明文 auth_password 时自动迁移为 PBKDF2 哈希、删除明文并以 0600 重写文件。"""
    cfg = dict(DEFAULT_CONFIG)
    cfg_path = os.path.join(data_dir, "config.json")
    try:
        with open(cfg_path, "r", errors="ignore") as f:
            user = json.load(f)
        if not isinstance(user, dict):
            user = {}
    except Exception:
        user = {}
    onoff = lambda x: 1 if str(x).lower() in ("1", "true", "on") else 0
    for k in ("interval", "retention_days", "port", "history_interval"):
        if k in user:
            try:
                cfg[k] = int(user[k])
            except Exception:
                pass
    # 开关类（在线更新 / 流量 / 休眠保护 / 上月汇总 / 鉴权 / EC 风扇探测 / 硬盘巡检）必须随配置恢复
    for k in ("update_autocheck", "update_autodownload", "update_autoupdate", "update_autoclean",
              "traffic_exclude_bridge", "traffic_exclude_lan",
              "disk_standby_protect", "monthly_summary_enabled", "auth_enabled", "ec_fan_probe", "fan_driver_probe",
              "disk_scan_enabled", "disk_scan_notify", "threshold_notify", "ipv6_listen",
              "lan_tcp_listen"):
        if k in user:
            cfg[k] = onoff(user[k])
    if "disk_scan_interval_h" in user:
        try:
            cfg["disk_scan_interval_h"] = int(user["disk_scan_interval_h"])
        except Exception:
            pass
    if "update_download_dir" in user:
        v = str(user.get("update_download_dir") or "").strip()
        cfg["update_download_dir"] = v if v.startswith("/") else ""
    for k in ("power_tdp_w", "power_disk_typical_w", "power_nic_fixed_w",
              "power_rate_yuan", "power_base_w", "power_extra_w"):
        if k in user:
            try:
                cfg[k] = float(user[k])
            except Exception:
                pass
    if "power_price_periods" in user:
        cfg["power_price_periods"] = sanitize_price_periods(user["power_price_periods"])
    if "power_disks" in user:
        cfg["power_disks"] = sanitize_power_disks(user["power_disks"])
    if "power_gpus" in user:
        cfg["power_gpus"] = sanitize_power_gpus(user["power_gpus"])
    if "power_extras" in user:
        cfg["power_extras"] = sanitize_power_extras(user["power_extras"])
    if "weather_city" in user:
        cfg["weather_city"] = clean_text(user["weather_city"], 64)
    if "data_dir" in user:
        cfg["data_dir"] = str(user["data_dir"]).strip()
    # fnOS 日志事件监控配置（独立节点，整体透传，具体字段在 api_monitor_get/save 内清洗）
    if isinstance(user.get("monitor"), dict):
        cfg["monitor"] = user["monitor"]
    # 飞牛桌面打开方式（iframe=飞牛窗口内打开 / url=浏览器新标签页）
    # 商店版 url 模式桌面图标走统一网关路径（/app/fnmonitor/），浏览器新标签可直接打开
    if str(user.get("open_mode", "")).lower() in ("iframe", "url"):
        cfg["open_mode"] = str(user["open_mode"]).lower()
    if "auth_session_days" in user:
        try:
            cfg["auth_session_days"] = max(1, min(365, int(user["auth_session_days"])))
        except Exception:
            pass
    h = str(user.get("auth_password_hash") or "").strip()
    if h.startswith("pbkdf2_sha256$"):
        cfg["auth_password_hash"] = h
    legacy = str(user.get("auth_password") or "")
    if "auth_password" not in user and os.path.exists(cfg_path) and _file_mode(cfg_path) & 0o077:
        try:
            os.chmod(cfg_path, 0o600)    # 旧版 / 安装脚本创建的 0644 配置文件收紧权限
        except Exception:
            pass
    if "auth_password" in user:
        # 迁移：明文 → 哈希（已有哈希时只删除明文），以 0600 原子重写
        if legacy.strip() and not cfg["auth_password_hash"]:
            cfg["auth_password_hash"] = hash_password(legacy.strip())
            print("[fnmonitor] 已将 config.json 中的明文登录口令迁移为 PBKDF2 哈希")
        try:
            with _CFG_WRITE_LOCK:
                new = dict(user)
                new.pop("auth_password", None)
                if cfg["auth_password_hash"]:
                    new["auth_password_hash"] = cfg["auth_password_hash"]
                write_json_secure(cfg_path, new)
        except Exception:
            traceback.print_exc()
    return cfg


def _file_mode(path):
    try:
        return os.stat(path).st_mode & 0o777
    except Exception:
        return 0


def port_available(port):
    """测试端口能否被本进程绑定（双栈优先；SO_REUSEADDR 与 HTTPServer 一致，TIME_WAIT 不误判）。"""
    for fam, addr in ((socket.AF_INET6, "::"), (socket.AF_INET, "0.0.0.0")):
        try:
            sk = socket.socket(fam, socket.SOCK_STREAM)
        except OSError:
            continue
        try:
            sk.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if fam == socket.AF_INET6:
                try:
                    sk.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                except Exception:
                    pass
            sk.bind((addr, int(port)))
            return True
        except (OSError, OverflowError, ValueError) as e:
            if fam == socket.AF_INET6 and getattr(e, "errno", None) in (97, 99, 22):  # 无 IPv6：退回 IPv4 测试
                continue
            return False
        finally:
            sk.close()
    return False


_SYSTEM_DIR_PREFIXES = ("/proc", "/sys", "/dev", "/run", "/etc", "/boot", "/usr", "/bin", "/sbin",
                        "/lib", "/lib32", "/lib64", "/libx32", "/var/apps", "/var/lib/dpkg")


def validate_data_dir(nd):
    """自定义数据目录：须为绝对路径，不能落在系统目录内。返回 (ok, 原因)。"""
    if not os.path.isabs(nd):
        return False, "数据目录须为以 / 开头的绝对路径"
    rp = os.path.realpath(os.path.normpath(nd))
    if rp == "/" or any(rp == p or rp.startswith(p + "/") for p in _SYSTEM_DIR_PREFIXES):
        return False, "数据目录不能位于系统目录（%s）" % rp
    return True, ""


class BoundedHTTPServerMixin:
    """限制并发处理线程：总数 MAX_CONN、单 IP MAX_PER_IP，超出的连接立即回 503 并关闭，
    防止半开连接 / 慢速请求耗尽线程与文件描述符。"""
    MAX_CONN = 64
    MAX_PER_IP = 24
    daemon_threads = True
    _BUSY = (b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json; charset=utf-8\r\n"
             b"Retry-After: 2\r\nConnection: close\r\nContent-Length: 27\r\n\r\n"
             b'{"ok":false,"error":"busy"}')

    def _slot_init(self):
        if not hasattr(self, "_slot_lock"):
            self._slot_lock = threading.Lock()
            self._slot_total = 0
            self._slot_ips = {}

    def process_request(self, request, client_address):
        self._slot_init()
        ip = norm_ip(client_address[0] if client_address else "")
        with self._slot_lock:
            ok = self._slot_total < self.MAX_CONN and self._slot_ips.get(ip, 0) < self.MAX_PER_IP
            if ok:
                self._slot_total += 1
                self._slot_ips[ip] = self._slot_ips.get(ip, 0) + 1
        if not ok:
            try:
                request.settimeout(1.0)
                request.sendall(self._BUSY)
            except Exception:
                pass
            self.shutdown_request(request)
            return
        t = threading.Thread(target=self._slot_run, args=(request, client_address, ip),
                             name="http-%s" % ip, daemon=True)
        try:
            t.start()
        except Exception:
            self._slot_release(ip)
            self.shutdown_request(request)

    def _slot_run(self, request, client_address, ip):
        try:
            self.process_request_thread(request, client_address)
        finally:
            self._slot_release(ip)

    def _slot_release(self, ip):
        with self._slot_lock:
            self._slot_total -= 1
            n = self._slot_ips.get(ip, 1) - 1
            if n <= 0:
                self._slot_ips.pop(ip, None)
            else:
                self._slot_ips[ip] = n


class BoundedHTTPServer(BoundedHTTPServerMixin, ThreadingHTTPServer):
    pass


class DualStackHTTPServer(BoundedHTTPServer):
    """双栈 HTTP 服务：同时监听 IPv4 与 IPv6（IPV6_V6ONLY=0）。

    默认 ThreadingHTTPServer 监听 0.0.0.0 仅支持 IPv4，导致 IPv6 地址 / IPv6 公网
    域名 + 端口无法直接访问。本类使用 AF_INET6 + V6ONLY=0，一个 socket 同时服务
    IPv4 与 IPv6 连接。
    """
    address_family = socket.AF_INET6

    def server_bind(self):
        try:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        except Exception:
            pass
        super().server_bind()


def _bind_server(bind_host, port, handler, ipv6_listen=False):
    """创建并绑定 HTTP 服务；失败抛异常。返回 (httpd, 监听说明)。

    审核合规要求：默认只监听 IPv4（0.0.0.0），不绑定 IPv6，避免服务
    直接暴露到公网 IPv6。仅当用户在「设置 → 服务·采集」中主动开启
    ipv6_listen 时才升级为 IPv4+IPv6 双栈监听。"""
    if bind_host in ("0.0.0.0", "", None):
        if ipv6_listen:
            try:
                return DualStackHTTPServer(("::", port), handler), ":: (IPv4+IPv6)"
            except (OSError, OverflowError) as e:
                if isinstance(e, OverflowError) or getattr(e, "errno", None) == 98:
                    raise        # 端口越界 / 被占用：IPv4 回退同样会失败
                traceback.print_exc()
        return BoundedHTTPServer(("0.0.0.0", port), handler), "0.0.0.0 (IPv4)"
    return BoundedHTTPServer((bind_host, port), handler), bind_host


def _bind_gateway_socket(handler):
    """创建并绑定 fnOS 统一网关的 Unix Socket。

    统一网关转发 /app/fnmonitor/xxx 到本 Socket，TLS 由 fnOS 网关终结。
    路径前缀在 Handler 里 strip，路由完全复用 TCP 通路。
    返回 (httpd, socket_path)；失败返回 None。
    不抛异常：网关入口是增强特性，TCP 主服务不能因它挂掉。

    路径必须用 fnOS 标准路径 /var/apps/<app>/target/<app>.sock，
    不能用 TRIM_APPDEST 拿到的物理路径——
    fnOS 网关框架只认 /var/apps/<app>/target/ 这条标准路径。
    """
    if os.name == "nt":
        return None  # Windows 不支持 AF_UNIX（开发环境跳过）
    try:
        # fnOS 标准路径（硬编码，其他应用都这么用；/var/apps/<app>/target
        # 是 symlink 到物理路径的，bind 在此创建的 sock 文件物理上落到
        # 与 TRIM_APPDEST 下 target 目录相同的位置）
        appname = os.environ.get("TRIM_APPNAME", "fnmonitor.appstore")
        target_dir = "/var/apps/%s/target" % appname
        os.makedirs(target_dir, exist_ok=True)
        socket_path = os.path.join(target_dir, "fnmonitor.sock")
        # 清理残留（上次进程异常退出留下的 socket 文件会导致 bind EADDRINUSE）
        try:
            os.unlink(socket_path)
        except OSError:
            pass

        # 关键：不能继承 ThreadingHTTPServer（= ThreadingMixIn + HTTPServer=TCPServer）。
        # TCPServer 走 socketserver.BaseRequestHandler.setup()，而 Python 3.11 在该方法里
        # 加了 `self.connection.setsockopt(IPPROTO_TCP, ...)`，Unix Socket 不支持 IPPROTO_TCP，
        # 会在每次 accept 后立刻抛 OSError 95 "Operation not supported"。
        # 正确做法：ThreadingMixIn + UnixStreamServer，后者不继承 TCPServer，没有 TCP 特定操作。
        from socketserver import ThreadingMixIn, UnixStreamServer

        class _GatewayHTTPServer(ThreadingMixIn, UnixStreamServer):
            """Unix Socket HTTP 服务：ThreadingMixIn 提供并发处理，
            UnixStreamServer 提供 AF_UNIX socket 绑定（不走 TCPServer 的 TCP 特定路径）。"""
            address_family = socket.AF_UNIX
            allow_reuse_address = True
            daemon_threads = True
            timeout = 30
            request_queue_size = 16

        httpd = _GatewayHTTPServer(socket_path, handler)
        # socket 文件给全组读写：fnOS 网关进程需要能连进来
        try:
            os.chmod(socket_path, 0o666)
        except Exception:
            pass
        return httpd, socket_path
    except Exception as e:
        print("[fnmonitor] 统一网关 Socket 启动失败（不影响主服务）：%s" % e, flush=True)
        return None


def _set_process_name(name="fnmonitor"):
    """把内核进程名（/proc/<pid>/comm）改成应用名。

    启动命令是 `python3 server.py`，内核默认 comm 为 python3，fnOS 任务管理器 /
    top 里只能看到 python3；改名后显示 fnmonitor（PR_SET_NAME 上限 15 字符）。
    仅修改进程名，命令行、PID 文件与启停逻辑不受影响。
    """
    if not sys.platform.startswith("linux"):
        return
    try:
        import ctypes
        ctypes.CDLL(None).prctl(15, name.encode("utf-8"), 0, 0, 0)  # PR_SET_NAME
    except Exception:
        pass


def _cleanup_legacy_app_backup():
    """清理旧版内置更新遗留在应用目录同级的 <app_dir>.bak。

    该目录带 manifest/cmd，会被 fnOS 应用管理误扫描成「fnmonitor.bak」幽灵应用，
    启动时顺手删除；新版更新已把回滚备份改到数据目录。
    """
    try:
        import shutil
        legacy = os.path.dirname(os.path.abspath(__file__)) + ".bak"
        if os.path.isdir(legacy):
            shutil.rmtree(legacy, ignore_errors=True)
            print("[fnmonitor] 已清理旧版更新遗留目录: %s" % legacy, flush=True)
    except Exception:
        pass


class _RotatingStream:
    """把 stdout/stderr 包一层，按文件大小截断：超过阈值时把当前文件
    truncate 成只保留尾部 keep_bytes（避免历史日志一夜刷爆磁盘）。
    仅当底层 fd 确实指向磁盘文件时生效（终端/管道直接透传）。"""
    MAX_BYTES = 8 * 1024 * 1024     # server.log 超过 8MB 触发截断
    KEEP_BYTES = 1 * 1024 * 1024    # 截断后保留尾部 1MB（最新的问题现场）

    def __init__(self, raw):
        self._raw = raw
        self._fd = None
        try:
            self._fd = raw.fileno()
        except Exception:
            return
        # 只对常规文件（磁盘日志）生效，管道/终端不管
        try:
            self._is_file = os.path.isfile(raw.name) if hasattr(raw, "name") else False
        except Exception:
            self._is_file = False

    def _maybe_rotate(self):
        if not self._is_file or self._fd is None:
            return
        try:
            size = os.lseek(self._fd, 0, os.SEEK_END)
            if size <= self.MAX_BYTES:
                return
            # 保留尾部 KEEP_BYTES：先读出来、truncate、再写回
            keep = self.KEEP_BYTES
            tail_offset = max(0, size - keep)
            os.lseek(self._fd, tail_offset, os.SEEK_SET)
            tail = os.read(self._fd, keep)
            os.ftruncate(self._fd, 0)
            os.lseek(self._fd, 0, os.SEEK_SET)
            os.write(self._fd, tail)
        except Exception:
            # 任何失败都静默退化为普通写，不影响主流程
            pass

    def write(self, s):
        self._maybe_rotate()
        return self._raw.write(s)

    def flush(self):
        return self._raw.flush()

    def __getattr__(self, name):
        return getattr(self._raw, name)


def _wrap_log_rotation():
    """给 stdout/stderr 套一层按大小截断的包装，防 server.log 运行期无限增长。"""
    try:
        sys.stdout = _RotatingStream(sys.stdout)
        sys.stderr = _RotatingStream(sys.stderr)
    except Exception:
        pass


def main():
    _set_process_name()
    _cleanup_legacy_app_backup()
    # 应用中心审核要求：长期运行进程必须以非 root 用户运行。
    # cmd/main 用 runuser 降权启动到 fnmonitor 用户；若发现自己是 root，打印警告但不退出
    # （某些场景下 runuser 缺失会退回 root 直跑，需用户自行排查）。
    try:
        _euid = os.geteuid()
        _uname = pwd.getpwuid(_euid).pw_name if (pwd and _euid != 0) else ("root" if _euid == 0 else "unknown")
        print("[fnmonitor] 运行用户: %s (euid=%d)" % (_uname, _euid), flush=True)
        if _euid == 0:
            print("[fnmonitor] 警告：当前以 root 运行，应用中心审核要求非 root，"
                  "请检查 cmd/main 的 runuser 路径与 config/privilege 的 run-as=package", flush=True)
    except Exception:
        pass
    # 启动自检：逐项检查关键资源可读性，把结果打到日志（用户可据此排查权限问题）
    _diag_paths = [
        ("/proc/stat", "/proc/stat"),
        ("/sys/class/hwmon", "/sys/class/hwmon"),
        ("/var/run/docker.sock", "docker.sock"),
        ("/var/run/libvirt/libvirt-sock", "libvirt-sock"),
        ("/usr/trim/var/eventlogger_service/logger_data.db3", "fnOS 主日志库"),
        ("/usr/trim/var/backup_service/basic_backup.db3", "fnOS 备份库"),
        ("/dev/port", "/dev/port (x86 SuperIO)"),
        ("/dev/sda", "/dev/sda"),
    ]
    for _p, _label in _diag_paths:
        try:
            if os.path.exists(_p):
                _ok = os.access(_p, os.R_OK)
                print("[fnmonitor] 自检 %s: %s" % (_label, "✅ 可读" if _ok else "❌ 不可读"), flush=True)
            else:
                print("[fnmonitor] 自检 %s: ⚪ 不存在（跳过）" % _label, flush=True)
        except Exception as _e:
            print("[fnmonitor] 自检 %s: ⚠️ 异常 %s" % (_label, _e), flush=True)
    ap = argparse.ArgumentParser(description="fnMonitor - fnOS 系统监控后端")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8777)
    ap.add_argument("--data-dir", default=os.environ.get("TRIM_PKGVAR", "/tmp/fnmonitor-data"))
    args = ap.parse_args()
    # 日志行缓冲：stdout 重定向到 server.log 时登录失败等安全日志即时落盘
    for _st in (sys.stdout, sys.stderr):
        try:
            _st.reconfigure(line_buffering=True)
        except Exception:
            pass
    # 运行期日志轮转：cmd/main 只在启动时把 server.log 轮成 .1，运行期 >> 追加
    # 无限增长；某个轮询器连续报错（如每 5s 失败一次）一天能刷数百 MB。
    # 这里把 stdout/stderr 包一层：写到超过阈值就自动 truncate 到当前尾部 1MB。
    _wrap_log_rotation()

    os.makedirs(args.data_dir, exist_ok=True)
    original_dir = args.data_dir
    # 单实例锁：同一配置目录只允许一个服务进程（防止 PID 文件失效时重复启动，
    # 第二个实例经端口回退在另一端口起来并与第一个实例同时写库）。重启时等待旧进程退出
    _lock_fh = None
    try:
        import fcntl
        _lock_fh = open(os.path.join(original_dir, ".server.lock"), "a")
        for _i in range(30):
            try:
                fcntl.flock(_lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                time.sleep(0.5)
        else:
            raise SystemExit("[fnmonitor] 已有一个fnMonitor实例在使用 %s，本次启动退出" % original_dir)
    except ImportError:
        pass
    config = load_config(args.data_dir)
    # 数据保存目录：默认 = 应用数据目录/localdata 子文件夹；用户可在设置页自定义（data_dir 配置覆盖）
    custom_dir = str(config.get("data_dir") or "").strip()
    if not (custom_dir and os.path.isabs(custom_dir) and validate_data_dir(custom_dir)[0]):
        custom_dir = os.path.join(args.data_dir, "localdata")
    try:
        os.makedirs(custom_dir, exist_ok=True)
        # 迁移历史数据 / 界面设置到目标目录（新目录缺失时才复制，不覆盖；config.json 固定留默认配置目录）
        for fn in ("monitor.db", "ui.json"):
            src = os.path.join(args.data_dir, fn)
            dst = os.path.join(custom_dir, fn)
            if os.path.exists(src) and not os.path.exists(dst):
                try:
                    shutil.copy2(src, dst)
                except Exception:
                    pass
        args.data_dir = custom_dir
        # 注意：config 仍从默认配置目录（original_dir）读取，切目录不重载
    except Exception:
        # 目录创建/迁移失败绝不能静默继续：否则 monitor.db 会因目录不存在
        # 而 "unable to open database file"，历史趋势将永远为空。回退到默认数据目录。
        traceback.print_exc()
        print("[fnmonitor] 自定义数据目录不可用，回退到 %s" % original_dir)
        args.data_dir = original_dir

    # 推送历史 SQLite：与 monitor.db / ui.json 共用 data_dir
    try:
        _push_history.init(args.data_dir)
    except Exception as _ph_e:
        print("[fnmonitor] 推送历史初始化失败（不影响主流程）：%s" % _ph_e)

    app = MonitorApp(args.data_dir, config, args.host, args.port, cfg_dir=original_dir)
    handler = app.make_handler()

    httpd, listen_hint, port, last_err = None, "", None, None
    # IPv6 监听开关：审核要求默认只监听 IPv4（0.0.0.0），不暴露公网 IPv6；
    # 用户在设置页主动开启后才升级为 IPv4+IPv6 双栈（::）。
    _ipv6_listen = bool(config.get("ipv6_listen"))
    # fnOS 标准反代机制：manifest 声明 service_port=8777 + ui/config 声明
    # port:"8777" → fnOS 自动配置 nginx 反代 /app/fnmonitor/ → 127.0.0.1:8777。
    # 商店版必须始终监听 TCP 8777（IPv4 only），否则 fnOS 不知道往哪转发。
    want = int(config.get("port") or 0) or args.port
    candidates = []
    for p in (want, args.port, 8777):
        if p not in candidates:
            candidates.append(p)
    for p in candidates:
        if not (1 <= int(p) <= 65535):
            print("[fnmonitor] 配置端口 %s 无效（须 1–65535），尝试回退" % p)
            continue
        try:
            httpd, listen_hint = _bind_server(args.host, int(p), handler, ipv6_listen=_ipv6_listen)
            port = int(p)
            break
        except Exception as e:
            last_err = e
            print("[fnmonitor] 端口 %s 绑定失败（%s），尝试回退" % (p, e))
    if httpd is None:
        raise SystemExit("[fnmonitor] 无可用端口: %s" % last_err)
    if port != want:
        print("[fnmonitor] 已回退到端口 %d（配置端口 %s 不可用）" % (port, want))
    app.port = port
    # 按用户配置同步桌面入口（升级包会覆盖 ui/config 并把应用中心数据库重置为
    # 包默认；apply_launcher_entry 内部会同步 fnOS 应用中心数据库——桌面点击
    # 行为由数据库决定）。使用实际监听端口。
    # 去 root 后，运行期 fnmonitor 用户对系统路径的 ui/config 无写权限，
    # 这些写入会静默失败（不影响功能），系统路径同步由 install/upgrade 回调完成。
    try:
        _m = str(config.get("open_mode") or "").lower()
        ok_l, msg_l = apply_launcher_entry(mode=(_m or None), port=port)
        if not ok_l and os.geteuid() == 0:
            print("[fnmonitor] 桌面入口配置同步失败: %s" % msg_l)
    except Exception as e:
        if os.geteuid() == 0:
            print("[fnmonitor] 桌面入口配置同步异常: %s" % e)
    # manifest 同步只修正磁盘文件；应用中心登记必须由应用中心 daemon 升级完成。
    # 旧版直接解包升级留下的 FPK 在新版首次启动时补走一次原生升级，整个过程
    # 放在后台线程，避免阻塞 HTTP 服务健康检查。
    def _bg_sync_registry():
        try:
            _reg = sync_app_registry(os.path.dirname(os.path.abspath(__file__)))
            if _reg:
                print("[fnmonitor] 应用注册目录已同步: %s" % "、".join(_reg))
        except Exception as e:
            print("[fnmonitor] 应用注册目录同步失败: %s" % e)
        try:
            time.sleep(3.0)
            _official_ok, _official_msg = _reinstall_legacy_update(app.updater)
            if _official_msg:
                print("[fnmonitor] %s" % _official_msg, flush=True)
        except Exception as e:
            print("[fnmonitor] 应用中心升级补登失败: %s" % e, flush=True)
    threading.Thread(target=_bg_sync_registry, name="registry-sync",
                     daemon=True).start()
    app.collector.start()
    # 硬盘巡检独立线程：与采集循环解耦，全盘 smartctl 不再拖慢 10 秒采样
    scanner = DiskScanner(app.collector.db, config)
    scanner.start()
    # iDRAC 后台轮询：每次 Redfish 请求 5 秒，只能自己一条线程刷缓存，
    # 采集循环和页面都只读缓存（面板卡不卡，全看这条线程有没有隔开）
    idrac_poller = IdracPoller(app.collector.data_dir)
    idrac_poller.start()
    # 慢组（CPU/内存/物理盘/卷）另起一条：14 块盘逐个取要 1.5~3 分钟，
    # 同线程会把风扇和功耗的 20 秒刷新整轮堵住
    idrac_slow = IdracSlowPoller(app.collector.data_dir)
    idrac_slow.start()
    # ── UPS 电源采集（NUT upsc）────────────────────────────────────
    if _UPS_AVAILABLE:
        try:
            _ups_mod.ups_poller_ensure(app.collector.data_dir, config)
            # 注入通知函数：让 UpsPoller 能调用我们已有的 7 渠道通知体系
            _ups_mod.ups_apply_notify_fn(notify_load, notify_send_all)
            print("[fnmonitor] UPS 电源采集线程已启动"
                  if (_ups_mod.ups_load(app.collector.data_dir).get("enabled"))
                  else "[fnmonitor] UPS 电源未启用")
        except Exception as _ups_start_e:
            print("[fnmonitor] UPS 启动异常（不影响主流程）：%s" % str(_ups_start_e)[:120])
    # ── P3: fnOS 日志事件监控运行时 ──────────────────────────────
    _monitor_runtime = None
    if _MONITOR_RUNTIME_AVAILABLE:
        _monitor_cfg = config.get("monitor") or {}
        if _monitor_cfg.get("enable", True):
            try:
                _cursor_dir = os.path.join(app.collector.data_dir, "cursor")
                os.makedirs(_cursor_dir, exist_ok=True)

                def _notify_monitor(title, body):
                    # 包装 notify_send_all(cfg, subject, body)，runtime 只管 (title, body)
                    try:
                        _ok, _res = notify_send_all(notify_load(app.collector.data_dir), title, body)
                        if not _ok:
                            print("[fnmonitor] 日志事件推送失败：%s" % (_res,))
                    except Exception as _ne:
                        print("[fnmonitor] 日志事件推送异常：%s" % _ne)

                _monitor_runtime = _monitor_runtime_mod.MonitorRuntime(
                    cursor_dir=_cursor_dir,
                    notify_fn=_notify_monitor,
                    cfg=_monitor_cfg,
                )
                _monitor_runtime.start()
                app.set_monitor_runtime(_monitor_runtime)
                print("[fnmonitor] fnOS 日志事件监控已启动（数据源数量：%d）" %
                      sum(1 for v in _monitor_runtime.status().get("pollers", {}).values() if v))
            except Exception as _mr_start_e:
                print("[fnmonitor] fnOS 日志事件监控启动失败（不影响主流程）：%s" % _mr_start_e)

    # ── 勿扰结束自动汇总：不依赖「下一条推送」触发 ──────────────────────
    def _dnd_watch_loop():
        while True:
            time.sleep(15)
            try:
                notify_dnd_watch_tick(app.collector.data_dir)
            except Exception as _dnd_e:
                print("[fnmonitor] 勿扰汇总检查异常（忽略）：%s" % _dnd_e)

    threading.Thread(target=_dnd_watch_loop, name="NotifyDndWatch", daemon=True).start()

    # 线程 CPU 看门狗：长期占满单核时把线程名与栈打进日志（issue #28）
    start_thread_watchdog()

    def shutdown(sig, frame):
        app.collector.stop()
        scanner.stop()
        idrac_poller.stop()
        idrac_slow.stop()
        # P3: 停掉所有轮询器
        if _monitor_runtime is not None:
            try:
                _monitor_runtime.stop()
            except Exception:
                pass
        if httpd is not None:
            threading.Thread(target=httpd.shutdown, daemon=True).start()
        sys.exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    print("fnMonitor %s listening on %s" % (VERSION, listen_hint))
    print("data-dir: %s" % args.data_dir)
    if not app._auth_required():
        print("[fnmonitor] 提示：未启用登录口令，仅允许通过 IP / 局域网主机名访问（Host 白名单）")
    try:
        httpd.serve_forever()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        app.collector.stop()


if __name__ == "__main__":
    main()

