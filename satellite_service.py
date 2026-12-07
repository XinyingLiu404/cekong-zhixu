# -*- coding: utf-8 -*-
"""
测控智序 SatScheduler - 核心逻辑模块
包含：TLE 加载（联网 / 本地缓存 / 内置根数 三级兜底 + 关注清单过滤）、
skyfield 过境计算、候选任务生成、资源竞争冲突检查、冲突消解决策。
本模块函数尽量纯函数化，便于测试。
"""

import io
import os
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests
from skyfield.api import load, wgs84, EarthSatellite

import satellite_config as cfg
from scheduler import (
    est_switch_minutes, device_slot_check, normalize_tasks, derive_task_type,
    matched_maintenance, GAP_EPSILON, TASK_COLUMNS,
)

# 北京时间时区（UTC+8），用于界面友好展示
BEIJING_TZ = timezone(timedelta(hours=8))

# 数据文件与本模块同目录，避免从其他工作目录启动时找不到文件
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _path(filename: str) -> str:
    return filename if os.path.isabs(filename) else os.path.join(_BASE_DIR, filename)


# skyfield 时间标尺是只读单例，重复构造纯属浪费
_TS = None


def get_timescale():
    global _TS
    if _TS is None:
        _TS = load.timescale()
    return _TS


# ======================================================================
# 一、TLE 数据加载（三级兜底 + 关注清单）
# ======================================================================
def _download_tle(url: str, timeout: int = 8) -> str:
    resp = requests.get(url, timeout=timeout, headers={"User-Agent": "Mozilla/5.0"})
    resp.raise_for_status()
    text = resp.text.strip()
    if not text:
        raise ValueError("返回内容为空")
    if text.startswith(("1 ", "0 ")):
        return text
    return _parse_tle_csv(text)


def _parse_tle_csv(text: str) -> str:
    """把 CelesTrak 返回的 CSV 格式转成标准 TLE 三行文本（兼容处理）。"""
    df = pd.read_csv(io.StringIO(text))
    name_col = _pick(df.columns, ["Object Name", "Name", "卫星名称", "name"])
    l1_col = _pick(df.columns, ["TLE Line1", "TLE_LINE1", "tle_line1"])
    l2_col = _pick(df.columns, ["TLE Line2", "TLE_LINE2", "tle_line2"])
    if not (name_col and l1_col and l2_col):
        raise ValueError("CSV 缺少 TLE 必要列")
    lines = []
    for _, row in df.iterrows():
        lines.append(str(row[name_col]))
        lines.append(str(row[l1_col]).strip())
        lines.append(str(row[l2_col]).strip())
    return "\n".join(lines)


def _pick(columns, candidates):
    for c in candidates:
        if c in columns:
            return c
    return None


def _save_tle_cache(text: str) -> None:
    try:
        with open(_path(cfg.TLE_CACHE_FILE), "w", encoding="utf-8") as fh:
            fh.write(text)
    except OSError:
        pass


def _load_tle_cache() -> str:
    try:
        with open(_path(cfg.TLE_CACHE_FILE), "r", encoding="utf-8") as fh:
            text = fh.read().strip()
        return text or ""
    except OSError:
        return ""


def fetch_tle(url: str = cfg.CELESTRAK_URL) -> tuple:
    """
    拉取 TLE：联网 → 本地缓存 → 内置示例根数，逐级兜底，保证页面永不崩溃。
    返回 (tle_text, source_note)。
    """
    try:
        text = _download_tle(url)
        _save_tle_cache(text)
        n = len(parse_satellites(text))
        return text, f"已联网拉取 CelesTrak 实时 TLE（{n} 颗卫星，已缓存到本地）"
    except Exception:
        cached = _load_tle_cache()
        if cached:
            age = _cache_age_hours(cfg.TLE_CACHE_FILE)
            return cached, f"联网失败，使用本地 TLE 缓存（{age:.1f} 小时前拉取）"
        return cfg.BUILTIN_TLE, "联网失败且无本地缓存，使用内置示例根数（离线兜底模式）"


def _cache_age_hours(filename: str) -> float:
    try:
        mtime = os.path.getmtime(_path(filename))
        return max((datetime.now().timestamp() - mtime) / 3600.0, 0.0)
    except OSError:
        return 0.0


def tle_epoch_report(tle_text: str) -> dict:
    """
    解析 TLE 第一行第 19-32 位的历元字段（YYDDD.DDDDDDDD），
    返回最旧历元的年龄（天）与是否过期，用于前端标注数据新鲜度。
    """
    ages = []
    now = datetime.now(timezone.utc)
    for line in (tle_text or "").splitlines():
        line = line.strip()
        if not line.startswith("1 ") or len(line) < 32:
            continue
        try:
            yy = int(line[18:20])
            doy = float(line[20:32])
            year = 2000 + yy if yy < 57 else 1900 + yy
            epoch = (datetime(year, 1, 1, tzinfo=timezone.utc)
                     + timedelta(days=doy - 1.0))
            ages.append((now - epoch).total_seconds() / 86400.0)
        except (ValueError, IndexError):
            continue
    if not ages:
        return {"oldest_days": None, "expired": False, "count": 0}
    oldest = max(ages)
    return {
        "oldest_days": round(oldest, 1),
        "expired": oldest > cfg.TLE_MAX_AGE_DAYS,
        "count": len(ages),
    }


def load_watchlist(path: str = cfg.WATCHLIST_FILE) -> tuple:
    """
    读取关注清单（TLE.csv：卫星名称 / 卫星代号 / TLE编号）。
    返回 (归一化名称集合, NORAD 编号集合)，文件不存在时返回两个空集合。
    """
    try:
        df = pd.read_csv(_path(path), encoding="utf-8-sig")
    except Exception:
        return set(), set()
    names, ids = set(), set()
    for col in df.columns:
        key = str(col).strip()
        for value in df[col].dropna().tolist():
            token = _norm(value)
            if not token:
                continue
            if token.isdigit():
                ids.add(token)
            else:
                names.add(token)
    return names, ids


def _norm(value) -> str:
    return "".join(str(value).split()).upper()


def filter_satellites(satellites, watchlist=None, limit: int = cfg.MAX_SATELLITES):
    """
    只保留关注清单内的卫星（按 NORAD 编号或名称匹配），
    清单为空或匹配不到时按 limit 截断，避免全量星历计算拖慢首屏。
    返回 (保留的卫星列表, 提示语)。
    """
    if watchlist is not None and (watchlist[0] or watchlist[1]):
        names, ids = watchlist
        keep = []
        for sat in satellites:
            satnum = str(getattr(sat.model, "satnum", ""))
            name = _norm(getattr(sat, "name", ""))
            if satnum in ids or name in names or any(n and n in name for n in names):
                keep.append(sat)
        if keep:
            return keep[:limit], f"按关注清单筛选出 {len(keep)} 颗卫星"
        return satellites[:limit], f"关注清单未匹配到卫星，回退为前 {limit} 颗"
    return satellites[:limit], f"未配置关注清单，仅预报前 {limit} 颗卫星"


def parse_satellites(tle_text: str, strict: bool = False) -> list:
    """
    用 skyfield 解析 TLE 文本，返回卫星对象列表（EarthSatellite）。
    strict=True 时遇到坏根数直接抛出，便于测试定位数据问题。
    """
    ts = get_timescale()
    lines = [ln.strip() for ln in (tle_text or "").splitlines() if ln.strip()]
    satellites = []
    i = 0
    while i + 2 < len(lines):
        name, line1, line2 = lines[i], lines[i + 1], lines[i + 2]
        if line1.startswith("1 ") and line2.startswith("2 "):
            try:
                satellites.append(EarthSatellite(line1, line2, name, ts))
            except Exception as exc:
                if strict:
                    raise ValueError(f"无法解析 {name} 的 TLE：{exc}") from exc
            i += 3
        else:
            i += 1
    return satellites


# ======================================================================
# 二、过境计算（skyfield）
# ======================================================================
def _get_station():
    return wgs84.latlon(
        cfg.GROUND_STATION.latitude,
        cfg.GROUND_STATION.longitude,
        cfg.GROUND_STATION.elevation_m,
    )


def compute_passes(satellites, hours: int = cfg.FORECAST_HOURS) -> pd.DataFrame:
    """
    计算每颗卫星未来 hours 小时的过境窗口（前后各加1分钟余量模拟设备预热/收尾）。
    同时记录升落方位角，供排班引擎按「方位角差」估算真实切换时间。
    """
    ts = get_timescale()
    station = _get_station()
    t0 = ts.now()
    t_end = ts.utc(datetime.now(timezone.utc) + timedelta(hours=hours))

    rows = []
    for sat in satellites:
        name = getattr(sat, "name", "未知卫星")
        norad = getattr(sat.model, "satnum", "")
        try:
            t, events = sat.find_events(station, t0, t_end,
                                        altitude_degrees=cfg.MIN_ELEVATION_DEG)
        except Exception:
            continue
        rise = culminate = None
        for ti, ev in zip(t, events):
            if ev == 0:                      # 升起
                rise, culminate = ti, None
            elif ev == 1:                    # 过顶
                culminate = ti
            elif ev == 2:                    # 落下
                if rise is None:
                    # 预报起点时卫星已经在地平线以上：find_events 不会给 rise 事件，
                    # 直接跳过会把「正在过境」的整段窗口丢掉，这里用 t0 兜住。
                    rise = t0
                culm = culminate if culminate is not None else rise
                rise_dt = rise.utc_datetime().astimezone(BEIJING_TZ) - timedelta(minutes=1)
                set_dt = ti.utc_datetime().astimezone(BEIJING_TZ) + timedelta(minutes=1)
                rows.append({
                    "satellite_name": name,
                    "norad_id": str(norad),
                    "rise_time": rise_dt,
                    "culminate_time": culm.utc_datetime().astimezone(BEIJING_TZ),
                    "set_time": set_dt,
                    "max_elevation_deg": round(_elevation_at(sat, station, culm), 1),
                    "azimuth_rise_deg": round(_azimuth_at(sat, station, rise), 1),
                    "azimuth_set_deg": round(_azimuth_at(sat, station, ti), 1),
                    "duration_minutes": round((set_dt - rise_dt).total_seconds() / 60.0, 1),
                })
                rise = culminate = None
    return pd.DataFrame(rows, columns=[
        "satellite_name", "norad_id", "rise_time", "culminate_time", "set_time",
        "max_elevation_deg", "azimuth_rise_deg", "azimuth_set_deg", "duration_minutes",
    ])


def _altaz_at(sat, station, t):
    alt, az, _ = (sat - station).at(t).altaz()
    return alt.degrees, az.degrees


def _elevation_at(sat, station, t) -> float:
    try:
        return _altaz_at(sat, station, t)[0]
    except Exception:
        return float("nan")


def _azimuth_at(sat, station, t) -> float:
    try:
        return _altaz_at(sat, station, t)[1]
    except Exception:
        return float("nan")


# ======================================================================
# 三、实时卫星位置（用于实时跟踪页的极坐标图和位置表）
# ======================================================================
def compute_current_positions(satellites) -> pd.DataFrame:
    """
    计算所有卫星当前的位置信息：仰角/方位角/轨道高度/经纬度/速度/是否可见。
    用于实时跟踪页的天空极坐标图和底部卫星状态表。
    """
    if not satellites:
        return pd.DataFrame()
    ts = get_timescale()
    t = ts.now()
    station = _get_station()
    rows = []
    for sat in satellites:
        name = getattr(sat, "name", "未知卫星")
        try:
            topocentric = (sat - station).at(t)
            alt, az, distance = topocentric.altaz()
            geocentric = sat.at(t)
            subpoint = wgs84.subpoint(geocentric)
            try:
                vel = geocentric.velocity.km_per_s
                speed = sum(v * v for v in vel) ** 0.5
            except Exception:
                speed = float("nan")
            rows.append({
                "satellite_name": name,
                "elevation_deg": round(alt.degrees, 2),
                "azimuth_deg": round(az.degrees, 2),
                "altitude_km": round(subpoint.elevation.km, 1),
                "latitude": round(subpoint.latitude.degrees, 2),
                "longitude": round(subpoint.longitude.degrees, 2),
                "speed_km_s": round(speed, 2),
                "distance_km": round(distance.km, 1),
                "visible": alt.degrees > 0,
            })
        except Exception:
            pass
    return pd.DataFrame(rows)


# ======================================================================
# 三点五、过境弧段剖面（用于过境预报页的仰角/方位角/斜距曲线）
# ======================================================================
def find_satellite(satellites, name: str):
    """按名称在卫星列表里找对象（过境表只存名称，画剖面图时需要对象）。"""
    for sat in satellites or []:
        if getattr(sat, "name", "") == name:
            return sat
    return None


def compute_pass_profile(sat, rise_time, set_time, points: int = 60) -> pd.DataFrame:
    """
    采样一段过境窗口内的仰角/方位角/斜距，绘制弧段剖面图。
    展示「这段弧值不值得跟」：仰角抬得多高、方位角扫过多大、斜距怎么变。
    """
    if sat is None:
        return pd.DataFrame(columns=["time", "elevation_deg", "azimuth_deg", "range_km"])
    ts = get_timescale()
    station = _get_station()
    t0 = ts.from_datetime(pd.Timestamp(rise_time).to_pydatetime())
    t1 = ts.from_datetime(pd.Timestamp(set_time).to_pydatetime())
    samples = ts.linspace(t0, t1, max(int(points), 2))
    try:
        alt, az, distance = (sat - station).at(samples).altaz()
        elevations = list(getattr(alt.degrees, "tolist", lambda: alt.degrees)())
        azimuths = list(getattr(az.degrees, "tolist", lambda: az.degrees)())
        ranges = list(getattr(distance.km, "tolist", lambda: distance.km)())
    except Exception:
        return pd.DataFrame(columns=["time", "elevation_deg", "azimuth_deg", "range_km"])
    times = [t.utc_datetime().astimezone(BEIJING_TZ) for t in samples]
    return pd.DataFrame({
        "time": times,
        "elevation_deg": elevations,
        "azimuth_deg": azimuths,
        "range_km": ranges,
    })


# ======================================================================
# 四、候选任务生成（过境窗口 -> 待排班任务）
# ======================================================================
def generate_tasks_from_passes(passes: pd.DataFrame, devices: dict = None) -> pd.DataFrame:
    """
    把过境窗口转成「候选任务」，此时不分配天线（device 留空），
    由 scheduler.schedule_tasks 按频段支持、时间窗、切换间隔统一排班。
    频段由任务类型映射得到（测控 S，数传 X/Ka），而不是「天线支持什么就写什么」。
    """
    devices = devices or cfg.DEVICES
    columns = TASK_COLUMNS
    if passes is None or passes.empty:
        return pd.DataFrame(columns=columns)

    ordered = passes.sort_values("rise_time").reset_index(drop=True)
    rows = []
    for idx, p in ordered.iterrows():
        task_type, priority = derive_task_type(p.get("max_elevation_deg"), idx)
        bands = cfg.TASK_TYPE_BANDS.get(task_type, [cfg.BANDS[0]])
        rows.append({
            "task_id": f"T{idx + 1:03d}",
            "satellite_name": p["satellite_name"],
            "norad_id": p["norad_id"],
            "start_time": p["rise_time"],
            "end_time": p["set_time"],
            "window_start": p["rise_time"],
            "window_end": p["set_time"],
            "device": "",
            "band": bands[0],
            "task_type": task_type,
            "priority": priority,
            "max_elevation_deg": p.get("max_elevation_deg"),
            "azimuth_rise_deg": p.get("azimuth_rise_deg"),
            "azimuth_set_deg": p.get("azimuth_set_deg"),
            "duration_minutes": p.get("duration_minutes"),
            "locked": False,
            "status": "",
            "note": "",
        })
    return pd.DataFrame(rows, columns=columns)


def inject_demo_tasks(base_tasks: pd.DataFrame, anchor: datetime = None) -> pd.DataFrame:
    """
    注入演示任务，覆盖五类检查各自的可演示样例：
    3 处时间重叠 + 1 处切换间隔不足 + 2 处频段不匹配 + 1 处卫星重复占用。
    anchor 用于固定演示时间基准：传入同一个 anchor 可保证多次重跑的时刻一致，
    避免「每刷新一次页面冲突数就变」。
    """
    now = anchor or datetime.now(BEIJING_TZ)
    cols = TASK_COLUMNS
    demo = [
        {"task_id": "D001", "satellite_name": "实践二十号", "norad_id": "45000",
         "start_time": now + timedelta(minutes=10), "end_time": now + timedelta(minutes=42),
         "device": "天线A", "band": "S", "task_type": "测控", "priority": 1,
         "max_elevation_deg": 45.2, "azimuth_rise_deg": 120.0, "azimuth_set_deg": 250.0},
        {"task_id": "D002", "satellite_name": "遥感三十二号", "norad_id": "46000",
         "start_time": now + timedelta(minutes=28), "end_time": now + timedelta(minutes=58),
         "device": "天线A", "band": "X", "task_type": "数传", "priority": 2,
         "max_elevation_deg": 38.6, "azimuth_rise_deg": 200.0, "azimuth_set_deg": 300.0},
        {"task_id": "D003", "satellite_name": "北斗MEO-12", "norad_id": "43000",
         "start_time": now + timedelta(minutes=65), "end_time": now + timedelta(minutes=95),
         "device": "天线B", "band": "X", "task_type": "测控", "priority": 1,
         "max_elevation_deg": 52.1, "azimuth_rise_deg": 80.0, "azimuth_set_deg": 210.0},
        {"task_id": "D004", "satellite_name": "珞珈一号", "norad_id": "47000",
         "start_time": now + timedelta(minutes=80), "end_time": now + timedelta(minutes=110),
         "device": "天线B", "band": "Ka", "task_type": "数传", "priority": 3,
         "max_elevation_deg": 41.3, "azimuth_rise_deg": 300.0, "azimuth_set_deg": 60.0},
        {"task_id": "D005", "satellite_name": "海洋二号", "norad_id": "48000",
         "start_time": now + timedelta(minutes=125), "end_time": now + timedelta(minutes=155),
         "device": "天线C", "band": "X", "task_type": "数传", "priority": 2,
         "max_elevation_deg": 33.7, "azimuth_rise_deg": 150.0, "azimuth_set_deg": 280.0},
        {"task_id": "D006", "satellite_name": "高分多模", "norad_id": "49000",
         "start_time": now + timedelta(minutes=165), "end_time": now + timedelta(minutes=195),
         "device": "天线A", "band": "Ka", "task_type": "数传", "priority": 1,
         "max_elevation_deg": 47.8, "azimuth_rise_deg": 40.0, "azimuth_set_deg": 190.0},
        {"task_id": "D007", "satellite_name": "环境减灾二号", "norad_id": "50000",
         "start_time": now + timedelta(minutes=210), "end_time": now + timedelta(minutes=240),
         "device": "天线C", "band": "S", "task_type": "遥测接收", "priority": 2,
         "max_elevation_deg": 36.4, "azimuth_rise_deg": 95.0, "azimuth_set_deg": 230.0},
        {"task_id": "D008", "satellite_name": "资源三号", "norad_id": "51000",
         "start_time": now + timedelta(minutes=225), "end_time": now + timedelta(minutes=255),
         "device": "天线C", "band": "S", "task_type": "测控", "priority": 1,
         "max_elevation_deg": 44.9, "azimuth_rise_deg": 20.0, "azimuth_set_deg": 160.0},
        # 切换间隔不足：紧接 D006（方位 190°）之后，却要转到 10°，需要约 10 分钟
        {"task_id": "D009", "satellite_name": "风云四号B", "norad_id": "52000",
         "start_time": now + timedelta(minutes=197), "end_time": now + timedelta(minutes=217),
         "device": "天线A", "band": "S", "task_type": "遥测接收", "priority": 3,
         "max_elevation_deg": 28.5, "azimuth_rise_deg": 10.0, "azimuth_set_deg": 220.0},
        # 卫星重复占用：与 D001 同一颗目标，却由另一台天线同时跟踪
        {"task_id": "D010", "satellite_name": "实践二十号", "norad_id": "45000",
         "start_time": now + timedelta(minutes=20), "end_time": now + timedelta(minutes=40),
         "device": "天线B", "band": "X", "task_type": "数传", "priority": 2,
         "max_elevation_deg": 33.0, "azimuth_rise_deg": 30.0, "azimuth_set_deg": 90.0},
    ]
    for item in demo:
        item["window_start"] = item["start_time"]
        item["window_end"] = item["end_time"]
        item["duration_minutes"] = (item["end_time"] - item["start_time"]).total_seconds() / 60.0
        item["locked"] = True          # 演示任务的人工排布要被保留，才能呈现冲突场景
        item["status"] = cfg.STATUS_LOCKED
        item["note"] = "路演演示任务"
    demo_df = pd.DataFrame(demo, columns=cols)
    if base_tasks is None or base_tasks.empty:
        return normalize_tasks(demo_df)
    return normalize_tasks(pd.concat([base_tasks, demo_df], ignore_index=True))


# ======================================================================
# 五、资源竞争冲突检查
# ======================================================================
def check_conflicts(tasks: pd.DataFrame) -> dict:
    """
    五类资源冲突：
    - 时间重叠：同一天线同一时段被两个任务占用
    - 切换时间不足：同一天线相邻任务的间隔小于「转向 + 准备」所需时间（不重复统计重叠对）
    - 维护时段：任务落在该天线的维护窗口内
    - 频段不匹配：任务选用频段不被该天线支持
    - 卫星重复占用：同一颗卫星同一时段被两台天线同时跟踪
    """
    return {
        "时间重叠": _check_time_overlap(tasks),
        "切换时间不足": _check_switch_gap(tasks),
        "维护时段": _check_maintenance_conflict(tasks),
        "频段不匹配": _check_freq_mismatch(tasks),
        "卫星重复占用": _check_satellite_duplicate(tasks),
    }


def conflict_total(results: dict) -> int:
    """冲突条目总数（四类相加，四类之间已去重，不会重复计同一条问题）。"""
    return sum(len(df) for df in results.values())


def _check_time_overlap(tasks: pd.DataFrame) -> pd.DataFrame:
    cols = ["device", "task_a", "task_b", "start_a", "end_a", "start_b", "end_b"]
    tasks = normalize_tasks(tasks)
    if tasks.empty:
        return pd.DataFrame(columns=cols)
    # 未排定任务没有占用天线，不参与冲突判定
    tasks = tasks[~tasks["status"].isin([cfg.STATUS_UNSCHEDULED, cfg.STATUS_CANCELLED])]
    records = []
    for device, group in tasks.groupby("device"):
        g = group.sort_values("start_time").reset_index(drop=True)
        for i in range(len(g)):
            for j in range(i + 1, len(g)):
                a, b = g.loc[i], g.loc[j]
                if b["start_time"] < a["end_time"]:
                    records.append({
                        "device": device, "task_a": a["task_id"], "task_b": b["task_id"],
                        "start_a": a["start_time"], "end_a": a["end_time"],
                        "start_b": b["start_time"], "end_b": b["end_time"],
                    })
    return pd.DataFrame(records, columns=cols)


def _check_switch_gap(tasks: pd.DataFrame,
                      min_gap: float = cfg.MIN_SWITCH_GAP_MINUTES) -> pd.DataFrame:
    """
    切换时间不足只统计「没有重叠、但间隔不够」的相邻任务对。
    重叠任务的间隔是负数，属于「时间重叠」的范畴，这里跳过以免同一问题被报两次。
    """
    cols = ["device", "prev_task", "next_task", "prev_end", "next_start",
            "gap_minutes", "need_minutes"]
    tasks = normalize_tasks(tasks)
    if tasks.empty:
        return pd.DataFrame(columns=cols)
    tasks = tasks[~tasks["status"].isin([cfg.STATUS_UNSCHEDULED, cfg.STATUS_CANCELLED])]
    records = []
    for device, group in tasks.groupby("device"):
        g = group.sort_values("start_time").reset_index(drop=True)
        for i in range(len(g) - 1):
            prev, nxt = g.loc[i], g.loc[i + 1]
            gap = (nxt["start_time"] - prev["end_time"]).total_seconds() / 60.0
            if gap < 0:                       # 已由「时间重叠」覆盖
                continue
            need = est_switch_minutes(prev["azimuth_set_deg"], nxt["azimuth_rise_deg"],
                                      fallback=min_gap)
            if gap < need - GAP_EPSILON:
                records.append({
                    "device": device, "prev_task": prev["task_id"], "next_task": nxt["task_id"],
                    "prev_end": prev["end_time"], "next_start": nxt["start_time"],
                    "gap_minutes": round(gap, 2), "need_minutes": round(need, 1),
                })
    return pd.DataFrame(records, columns=cols)


def _check_maintenance_conflict(tasks: pd.DataFrame,
                                devices: dict = None) -> pd.DataFrame:
    """
    维护时段：任务被执行时间落在该天线的每日维护窗口内（设备检修、校准）。
    排班引擎本就在插入时避开维护窗口，这里再对人工录入/锁定任务做一次兜底校验。
    """
    cols = ["device", "task_id", "start_time", "end_time", "window_start", "window_end"]
    devices = devices or cfg.DEVICES
    tasks = normalize_tasks(tasks)
    if tasks.empty:
        return pd.DataFrame(columns=cols)
    tasks = tasks[~tasks["status"].isin([cfg.STATUS_UNSCHEDULED, cfg.STATUS_CANCELLED])]
    records = []
    for _, t in tasks.iterrows():
        dev = t["device"]
        if not dev or dev not in devices:
            continue
        hit = matched_maintenance(dev, t["start_time"], t["end_time"], devices)
        if hit:
            records.append({
                "device": dev, "task_id": t["task_id"],
                "start_time": t["start_time"], "end_time": t["end_time"],
                "window_start": hit[0], "window_end": hit[1],
            })
    return pd.DataFrame(records, columns=cols)


def _check_freq_mismatch(tasks: pd.DataFrame, devices: dict = None) -> pd.DataFrame:
    cols = ["task_id", "device", "band", "supported_bands"]
    devices = devices or cfg.DEVICES
    tasks = normalize_tasks(tasks)
    if tasks.empty:
        return pd.DataFrame(columns=cols)
    records = []
    for _, t in tasks.iterrows():
        dev = t["device"]
        if t["status"] in (cfg.STATUS_UNSCHEDULED, cfg.STATUS_CANCELLED) or not dev or dev not in devices:
            continue
        if t["band"] and t["band"] not in devices[dev]["bands"]:
            records.append({
                "task_id": t["task_id"], "device": dev, "band": t["band"],
                "supported_bands": "、".join(devices[dev]["bands"]),
            })
    return pd.DataFrame(records, columns=cols)


def _check_satellite_duplicate(tasks: pd.DataFrame) -> pd.DataFrame:
    """同一颗卫星同一时段被两台天线同时跟踪 —— 物理上只能是其中一台在做主跟。"""
    cols = ["satellite_name", "device_a", "device_b", "task_a", "task_b",
            "start_a", "end_a", "start_b", "end_b"]
    tasks = normalize_tasks(tasks)
    if tasks.empty:
        return pd.DataFrame(columns=cols)
    tasks = tasks[~tasks["status"].isin([cfg.STATUS_UNSCHEDULED, cfg.STATUS_CANCELLED])]
    records = []
    for sat, group in tasks.groupby("satellite_name"):
        g = group.sort_values("start_time").reset_index(drop=True)
        for i in range(len(g)):
            for j in range(i + 1, len(g)):
                a, b = g.loc[i], g.loc[j]
                if a["device"] == b["device"]:
                    continue                  # 同天线的重复由「时间重叠」负责
                if b["start_time"] < a["end_time"]:
                    records.append({
                        "satellite_name": sat,
                        "device_a": a["device"], "device_b": b["device"],
                        "task_a": a["task_id"], "task_b": b["task_id"],
                        "start_a": a["start_time"], "end_a": a["end_time"],
                        "start_b": b["start_time"], "end_b": b["end_time"],
                    })
    return pd.DataFrame(records, columns=cols)


# ======================================================================
# 六、冲突消解决策（每项给出可执行建议，并明确标注物理可行性）
# ======================================================================
def _window(row):
    """任务的可执行时间窗：优先用过境窗口，缺失时退回任务起止。"""
    ws = row.get("window_start")
    we = row.get("window_end")
    ws = ws if pd.notna(ws) else row["start_time"]
    we = we if pd.notna(we) else row["end_time"]
    return ws, we


def _shift_minutes(prev_az_out, next_az_in) -> float:
    """排班时实际需要的位移量 = 转向时间 + 固定余量（与文本建议、实际落地保持一致）。"""
    return est_switch_minutes(prev_az_out, next_az_in) + cfg.SWITCH_BUFFER_MINUTES


def _priority(row) -> int:
    try:
        return int(row["priority"])
    except (TypeError, ValueError):
        return 3


def _victim_and_keeper(task_a, task_b):
    """优先级低的一方作为被调整对象；同优先级时按任务类型次序决定。"""
    pa, pb = _priority(task_a), _priority(task_b)
    if pa != pb:
        return (task_b, task_a) if pb >= pa else (task_a, task_b)
    ra = cfg.TASK_TYPE_RANK.get(task_a["task_type"], 9)
    rb = cfg.TASK_TYPE_RANK.get(task_b["task_type"], 9)
    return (task_b, task_a) if rb >= ra else (task_a, task_b)


def resolve_conflict_strategy(tasks: pd.DataFrame, conflict_row, strategy: str) -> str:
    """
    根据选定策略，给出针对该冲突的具体可执行建议。
    每个建议都做过物理可行性校验：过境窗口不能任意平移，天线必须真的空闲。
    """
    df = normalize_tasks(tasks)
    if df.empty:
        return "无可用任务数据"

    ta_rows = df[df["task_id"] == conflict_row.get("task_a")]
    tb_rows = df[df["task_id"] == conflict_row.get("task_b")]
    if ta_rows.empty or tb_rows.empty:
        return "任务信息缺失"
    task_a, task_b = ta_rows.iloc[0], tb_rows.iloc[0]
    victim, keeper = _victim_and_keeper(task_a, task_b)
    v_id, k_id = victim["task_id"], keeper["task_id"]

    if strategy == "换天线":
        band = victim["band"]
        current_dev = victim["device"]
        candidates = [d for d, info in cfg.DEVICES.items()
                      if d != current_dev and band in info["bands"]]
        if not candidates:
            return (f"⚠️ 没有其他天线支持 {band} 频段，无法换天线\n"
                    f"　建议改用「缩短窗口」或「优先级抢占」")
        feasible, tried = [], []
        for dev in candidates:
            ok, why = device_slot_check(df, dev, victim["start_time"], victim["end_time"],
                                        az_in=victim["azimuth_rise_deg"],
                                        az_out=victim["azimuth_set_deg"],
                                        exclude_ids={v_id, k_id})
            (feasible if ok else tried).append(dev if ok else f"{dev}（{why}）")
        if feasible:
            return (f"将任务 {v_id} 从 {current_dev} 转移到 {feasible[0]}\n"
                    f"　（{feasible[0]} 支持 {band} 频段，且该时段空闲，无需重新调参）")
        return (f"⚠️ 其余支持 {band} 频段的天线在该时段均不可用：\n　"
                + "\n　".join(tried)
                + "\n　建议改用「缩短窗口」或「优先级抢占」")

    if strategy == "缩短窗口":
        ws, we = _window(victim)
        gap = _shift_minutes(keeper["azimuth_set_deg"], victim["azimuth_rise_deg"])
        shift = timedelta(minutes=gap)
        # 方案一：裁到 keeper 之前结束
        end_before = keeper["start_time"] - shift
        dur_before = (end_before - victim["start_time"]).total_seconds() / 60.0
        # 方案二：从 keeper 之后开始
        start_after = keeper["end_time"] + shift
        dur_after = (victim["end_time"] - start_after).total_seconds() / 60.0
        options = []
        if dur_before >= cfg.MIN_TASK_DURATION_MINUTES:
            options.append(f"　① 前段执行：{victim['start_time']:%m-%d %H:%M:%S} → "
                           f"{end_before:%m-%d %H:%M:%S}（可用 {dur_before:.0f} 分钟）")
        if dur_after >= cfg.MIN_TASK_DURATION_MINUTES:
            options.append(f"　② 后段执行：{start_after:%m-%d %H:%M:%S} → "
                           f"{victim['end_time']:%m-%d %H:%M:%S}（可用 {dur_after:.0f} 分钟）")
        if options:
            return (f"任务 {v_id} 的过境窗口 {ws:%H:%M:%S}-{we:%H:%M:%S} 内仍有可用弧段：\n"
                    + "\n".join(options)
                    + f"\n　（已扣除与 {k_id} 的切换间隔 {gap:.0f} 分钟）")
        return (f"⚠️ 任务 {v_id} 与 {k_id} 几乎完全重叠，缩短后不足 "
                f"{cfg.MIN_TASK_DURATION_MINUTES} 分钟，无法在本窗口内完成\n"
                f"　建议改用「优先级抢占」或改派到后续过境窗口")

    if strategy == "优先级抢占":
        pa, pb = _priority(task_a), _priority(task_b)
        if pa != pb:
            win, lose = (task_a, task_b) if pa < pb else (task_b, task_a)
            return (f"保留 {win['task_id']}（优先级 P{_priority(win)}，更高）\n"
                    f"　取消/顺延 {lose['task_id']}（优先级 P{_priority(lose)}）"
                    f"并释放 {lose['device']} 该时段占用")
        ra = cfg.TASK_TYPE_RANK.get(task_a["task_type"], 9)
        rb = cfg.TASK_TYPE_RANK.get(task_b["task_type"], 9)
        if ra != rb:
            win, lose = (task_a, task_b) if ra < rb else (task_b, task_a)
            return (f"两任务优先级相同（P{pa}），按任务类型次序保留 {win['task_id']}"
                    f"（{win['task_type']}）\n　顺延 {lose['task_id']}（{lose['task_type']}）\n"
                    f"　次序：测控/遥控指令 > 数传 > 遥测接收")
        win = task_a if (task_a["max_elevation_deg"] or 0) >= (task_b["max_elevation_deg"] or 0) \
            else task_b
        lose = task_b if win is task_a else task_a
        return (f"两任务优先级与类型均相同（P{pa}），建议保留仰角更高的 {win['task_id']}"
                f"（{win['max_elevation_deg']}°）\n　顺延 {lose['task_id']}"
                f"（{lose['max_elevation_deg']}°），跟踪质量更差")

    if strategy == "顺延时间":
        ws, we = _window(victim)
        gap = _shift_minutes(keeper["azimuth_set_deg"], victim["azimuth_rise_deg"])
        new_start = keeper["end_time"] + timedelta(minutes=gap)
        duration = victim["end_time"] - victim["start_time"]
        new_end = new_start + duration
        if new_end <= we:
            return (f"将任务 {v_id} 顺延到 {k_id} 之后\n"
                    f"　新开始：{new_start:%m-%d %H:%M:%S}\n"
                    f"　新结束：{new_end:%m-%d %H:%M:%S}\n"
                    f"　（仍在过境窗口 {ws:%H:%M:%S}-{we:%H:%M:%S} 内，物理可行）")
        over = (new_end - we).total_seconds() / 60.0
        return (f"⚠️ 物理不可行：任务 {v_id} 顺延后需在 {new_end:%H:%M:%S} 结束，"
                f"已超出过境窗口 {we:%H:%M:%S} {over:.0f} 分钟\n"
                f"　卫星此时已落地平线，无法继续跟踪\n"
                f"　建议改用「缩短窗口」「换天线」或「优先级抢占」")

    return ""


# ======================================================================
# 七、策略「真落地」：把消解建议变成任务表的实际改动
# ======================================================================
def _set_row(df: pd.DataFrame, task_id: str, **fields) -> bool:
    """按任务编号就地改字段，返回是否命中。"""
    idx = df.index[df["task_id"] == task_id]
    if len(idx) == 0:
        return False
    for key, value in fields.items():
        df.at[idx[0], key] = value
    return True


def apply_strategy(tasks: pd.DataFrame, conflict_row, strategy: str) -> tuple:
    """
    真正执行一条消解策略，返回 (新任务表, 结果说明, 被改动的任务编号集合)。
    与 resolve_conflict_strategy 的文本建议严格对应，保证「说什么就做什么」；
    落不了地的策略（物理不可行 / 无冗余天线）不会改动任何数据，只回告原因。
    """
    df = normalize_tasks(tasks)
    if df.empty:
        return df, "无可用任务数据", set()

    ta = df[df["task_id"] == conflict_row.get("task_a")]
    tb = df[df["task_id"] == conflict_row.get("task_b")]
    if ta.empty or tb.empty:
        return df, "任务信息缺失", set()
    task_a, task_b = ta.iloc[0], tb.iloc[0]
    victim, keeper = _victim_and_keeper(task_a, task_b)
    v_id, k_id = victim["task_id"], keeper["task_id"]
    exclude = {v_id, k_id}

    if strategy == "换天线":
        band, current = victim["band"], victim["device"]
        for dev, info in cfg.DEVICES.items():
            if dev == current or band not in info["bands"]:
                continue
            ok, _why = device_slot_check(
                df, dev, victim["start_time"], victim["end_time"],
                az_in=victim["azimuth_rise_deg"], az_out=victim["azimuth_set_deg"],
                exclude_ids=exclude,
            )
            if ok:
                _set_row(df, v_id, device=dev, band=band,
                         status=cfg.STATUS_SCHEDULED,
                         note=f"冲突消解：由 {current} 改派 {dev}")
                return df, f"已把 {v_id} 从 {current} 改派到 {dev}", {v_id}
        return df, "⚠️ 其余天线在该时段均不可用，未做任何改动", set()

    if strategy == "缩短窗口":
        gap = _shift_minutes(keeper["azimuth_set_deg"], victim["azimuth_rise_deg"])
        shift = timedelta(minutes=gap)
        options = []
        end_before = keeper["start_time"] - shift
        dur_before = (end_before - victim["start_time"]).total_seconds() / 60.0
        if dur_before >= cfg.MIN_TASK_DURATION_MINUTES:
            options.append(("前段", victim["start_time"], end_before))
        start_after = keeper["end_time"] + shift
        dur_after = (victim["end_time"] - start_after).total_seconds() / 60.0
        if dur_after >= cfg.MIN_TASK_DURATION_MINUTES:
            options.append(("后段", start_after, victim["end_time"]))
        if not options:
            return (df, f"⚠️ 任务 {v_id} 与 {k_id} 几乎完全重叠，缩短后不足 "
                        f"{cfg.MIN_TASK_DURATION_MINUTES} 分钟，未做任何改动", set())
        part, new_start, new_end = max(
            options, key=lambda o: (o[2] - o[1]).total_seconds())
        _set_row(df, v_id, start_time=new_start, end_time=new_end,
                 duration_minutes=(new_end - new_start).total_seconds() / 60.0,
                 status=cfg.STATUS_SCHEDULED,
                 note=f"冲突消解：缩短为{part}弧段执行")
        return (df, f"已把 {v_id} 缩短为{part}弧段 "
                    f"{new_start:%H:%M:%S}-{new_end:%H:%M:%S}", {v_id})

    if strategy == "优先级抢占":
        _set_row(df, v_id, status=cfg.STATUS_CANCELLED,
                 note=f"冲突消解：被 {k_id} 抢占取消")
        return df, f"已取消 {v_id}（优先级更低），释放 {victim['device']} 该时段", {v_id}

    if strategy == "顺延时间":
        ws, we = _window(victim)
        gap = _shift_minutes(keeper["azimuth_set_deg"], victim["azimuth_rise_deg"])
        new_start = keeper["end_time"] + timedelta(minutes=gap)
        new_end = new_start + (victim["end_time"] - victim["start_time"])
        if new_end > we:
            over = (new_end - we).total_seconds() / 60.0
            return (df, f"⚠️ 物理不可行：顺延后超出过境窗口 {over:.0f} 分钟，"
                        f"卫星此时已落地平线，未做任何改动", set())
        if victim["device"]:
            ok, why = device_slot_check(
                df, victim["device"], new_start, new_end,
                az_in=victim["azimuth_rise_deg"], az_out=victim["azimuth_set_deg"],
                exclude_ids=exclude,
            )
            if not ok:
                return df, f"⚠️ 顺延后目标天线不可用（{why}），未做任何改动", set()
        _set_row(df, v_id, start_time=new_start, end_time=new_end,
                 status=cfg.STATUS_SCHEDULED,
                 note=f"冲突消解：顺延到 {k_id} 之后")
        return (df, f"已把 {v_id} 顺延到 {new_start:%H:%M:%S}-{new_end:%H:%M:%S}"
                    f"（仍在过境窗口内）", {v_id})

    return df, f"未知策略：{strategy}", set()
