# -*- coding: utf-8 -*-
"""
测控智序 SatScheduler - 排班引擎
职责：
1. 任务需求模型（必需频段、过境时间窗、优先级、锁定状态）的列规范与归一化；
2. 天线切换时间估算（方位角差 / 伺服角速度 + 固定准备时间）；
3. 可行域贪心排班：按优先级依次插入天线时间轴，插不进去的进入「未排定」队列；
4. 过境「可执行性预报」：一条过境窗口到底能不能排上，提前给出结论；
5. 设备故障演练：模拟某天线停机窗口，重排受影响任务并给出影响评估；
6. 设备利用率等排班指标。

设计约定：
- 已锁定任务（人工指定 / 演示场景）永远不被引擎挪动，它们构成时间轴上的硬占用；
- 已取消任务既不占天线、也不参与冲突判定；
- 引擎只给「未锁定且无天线」的任务分配天线，并把失败原因写进 note 列；
- 所有时间在模块内统一为北京时区 tz-aware Timestamp。
"""

import math

import pandas as pd

import satellite_config as cfg

# 任务表的标准列（排班相关列在此集中定义，避免各处口径不一致）
TASK_COLUMNS = [
    "task_id", "satellite_name", "norad_id",
    "start_time", "end_time", "window_start", "window_end",
    "device", "band", "task_type", "priority", "max_elevation_deg",
    "azimuth_rise_deg", "azimuth_set_deg", "duration_minutes",
    "locked", "status", "note",
]

_DATETIME_COLUMNS = ["start_time", "end_time", "window_start", "window_end"]
_NUMERIC_COLUMNS = ["priority", "max_elevation_deg", "azimuth_rise_deg",
                    "azimuth_set_deg", "duration_minutes"]

# 不占用天线的任务状态
_INACTIVE_STATUS = (cfg.STATUS_UNSCHEDULED, cfg.STATUS_CANCELLED)

# 时间比较容差（分钟）：避免 6.3999999 与 6.4 这类浮点误差被误判成冲突
GAP_EPSILON = 1e-3


# ======================================================================
# 一、基础工具
# ======================================================================
def _az(value):
    """把可能为 None / NaN / 字符串的方位角转成 float，无法解析返回 None。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(v):
        return None
    return v % 360.0


def est_switch_minutes(az_from, az_to,
                       rate_deg_per_s: float = cfg.SERVO_RATE_DEG_PER_S,
                       overhead: float = cfg.SWITCH_OVERHEAD_MINUTES,
                       fallback: float = cfg.MIN_SWITCH_GAP_MINUTES) -> float:
    """
    估算天线从上一任务指向（az_from）转到下一任务指向（az_to）所需的最短间隔（分钟）。
    缺少方位角数据时退化为常量兜底值，保证手动录入任务也能参与检查。
    """
    a, b = _az(az_from), _az(az_to)
    if a is None or b is None:
        return float(fallback)
    delta = abs((b - a + 180.0) % 360.0 - 180.0)      # 最短转向角 0~180°
    return overhead + delta / max(float(rate_deg_per_s), 1e-6) / 60.0


def derive_task_type(max_elev, idx: int = 0):
    """
    由最大仰角推导任务类型与优先级（过境预报、任务生成、可执行性预报共用一套口径）：
    高仰角做测控（跟踪质量最好），中等仰角做数传/遥测，低仰角只做遥测。
    """
    elev = 0.0 if max_elev is None or pd.isna(max_elev) else float(max_elev)
    if elev > 40:
        return "测控", 1
    if elev > 20:
        return ("数传" if idx % 2 == 0 else "遥测接收"), 2
    return "遥测接收", 3


def normalize_tasks(tasks: pd.DataFrame) -> pd.DataFrame:
    """
    把任意来源（过境计算 / 演示 / 手动录入）的任务表统一成标准列与数据类型。
    时间列统一转成北京时区 tz-aware，避免 object dtype 混排导致格式化与排序失效。
    """
    if tasks is None:
        return pd.DataFrame(columns=TASK_COLUMNS)
    df = tasks.copy()
    for col in TASK_COLUMNS:
        if col not in df.columns:
            df[col] = None
    # 保留调用方自定义列（如手动任务的 manual_note），排在标准列之后
    extra = [c for c in df.columns if c not in TASK_COLUMNS]
    df = df[TASK_COLUMNS + extra]

    for col in _DATETIME_COLUMNS:
        df[col] = pd.to_datetime(df[col], errors="coerce", utc=True)
        df[col] = df[col].dt.tz_convert("Asia/Shanghai")

    for col in _NUMERIC_COLUMNS:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    # 缺失的时间窗用任务起止时间补齐（手动任务没有过境窗口的概念）
    df["window_start"] = df["window_start"].fillna(df["start_time"])
    df["window_end"] = df["window_end"].fillna(df["end_time"])

    df["locked"] = df["locked"].fillna(False).astype(bool)
    df["device"] = df["device"].fillna("").astype(str)
    df["band"] = df["band"].fillna("").astype(str)
    df["status"] = df["status"].fillna("").astype(str)
    df["note"] = df["note"].fillna("").astype(str)
    df["task_type"] = df["task_type"].fillna("测控").astype(str)
    df["priority"] = df["priority"].fillna(3).astype(int)
    df["satellite_name"] = df["satellite_name"].fillna("未知卫星").astype(str)
    df["norad_id"] = df["norad_id"].fillna("").astype(str)
    df["task_id"] = df["task_id"].fillna("").astype(str)

    # 锁定任务缺省状态、未处理任务缺省状态
    locked_no_status = (df["locked"]) & (df["status"] == "")
    df.loc[locked_no_status, "status"] = cfg.STATUS_LOCKED
    df.loc[df["status"] == "", "status"] = cfg.STATUS_UNSCHEDULED

    df["duration_minutes"] = df["duration_minutes"].fillna(
        (df["end_time"] - df["start_time"]).dt.total_seconds() / 60.0
    )
    return df.reset_index(drop=True)


def band_options(band: str, task_type: str) -> list:
    """任务可用频段：优先用任务自带频段，否则按任务类型映射。"""
    if band and band in cfg.BANDS:
        return [band]
    return list(cfg.TASK_TYPE_BANDS.get(task_type, []))


def matched_maintenance(device: str, start, end, devices=None):
    """
    返回 [start, end) 与该天线每日维护窗口的命中区间 (窗口起, 窗口止)；
    未命中返回 None。维护窗口以北京时间每日固定时段配置，跨日窗口也能覆盖。
    """
    devices = devices or cfg.DEVICES
    windows = (devices.get(device, {}) or {}).get("maintenance") or []
    for item in windows:
        try:
            h1, m1 = [int(x) for x in str(item[0]).split(":")]
            h2, m2 = [int(x) for x in str(item[1]).split(":")]
        except (ValueError, IndexError, TypeError):
            continue
        for day_offset in (0, 1):
            base = (start + pd.Timedelta(days=day_offset)).normalize()
            w_start = base + pd.Timedelta(hours=h1, minutes=m1)
            w_end = base + pd.Timedelta(hours=h2, minutes=m2)
            if start < w_end and end > w_start:
                return w_start, w_end
    return None


def _in_maintenance(device: str, start, end, devices=None) -> bool:
    """检查 [start, end) 是否落在该天线的每日维护窗口内。"""
    return matched_maintenance(device, start, end, devices) is not None


def _in_outage(device: str, start, end, outages) -> bool:
    """检查 [start, end) 是否落在该天线的故障停机窗口内。"""
    if not outages:
        return False
    for o_start, o_end in (outages.get(device) or []):
        if start < o_end and end > o_start:
            return True
    return False


def _device_intervals(tasks: pd.DataFrame, device: str, exclude_ids=()):
    """取出某天线上所有有效占用区间（未排定/已取消任务不占资源）。"""
    if tasks is None or tasks.empty:
        return []
    sub = tasks[(tasks["device"] == device) & (~tasks["status"].isin(_INACTIVE_STATUS))]
    if exclude_ids:
        sub = sub[~sub["task_id"].isin(list(exclude_ids))]
    out = []
    for _, r in sub.iterrows():
        if pd.isna(r["start_time"]) or pd.isna(r["end_time"]):
            continue
        out.append((r["start_time"], r["end_time"],
                    _az(r["azimuth_rise_deg"]), _az(r["azimuth_set_deg"]), r["task_id"]))
    return out


def device_slot_check(tasks: pd.DataFrame, device: str, start, end,
                      az_in=None, az_out=None, exclude_ids=(), devices=None,
                      outages=None):
    """
    判断某天线在 [start, end) 是否可接受一个新任务。
    返回 (是否可用, 不可用原因)。排班引擎、可执行性预报、冲突消解共用该判定。
    """
    devices = devices or cfg.DEVICES
    if not device or device not in devices:
        return False, f"天线「{device}」不存在"
    if pd.isna(start) or pd.isna(end):
        return False, "任务时间缺失"
    if start >= end:
        return False, "任务时长为零或倒挂"
    if _in_maintenance(device, start, end, devices):
        return False, f"{device} 处于维护窗口"
    if _in_outage(device, start, end, outages):
        return False, f"{device} 处于故障停机窗口"

    for s, e, a_in, a_out, tid in _device_intervals(tasks, device, exclude_ids):
        if start < e and end > s:
            return False, f"与 {tid} 时间重叠"
        if start >= e:      # 新任务排在已有任务之后
            gap = (start - e).total_seconds() / 60.0
            need = est_switch_minutes(a_out, az_in)
        else:               # 新任务排在已有任务之前
            gap = (s - end).total_seconds() / 60.0
            need = est_switch_minutes(az_out, a_in)
        if gap < need - GAP_EPSILON:
            return False, f"与 {tid} 间隔 {gap:.0f} 分钟，不足 {need:.0f} 分钟（含转向时间）"
    return True, ""


# ======================================================================
# 二、排班主流程
# ======================================================================
def schedule_tasks(tasks: pd.DataFrame, devices=None, respect_locked: bool = True,
                   outages=None) -> pd.DataFrame:
    """
    贪心可行域排班：
    1) 锁定任务原样占用天线时间轴；
    2) 其余任务按 (优先级, 最大仰角降序, 开始时间) 依次尝试；
    3) 候选天线按当前负载从轻到重排序，选第一根同时满足「频段支持 + 无时间重叠 + 切换间隔 + 不在维护/停机」的天线；
    4) 全部候选都不满足时，任务置为「未排定」并在 note 里写明每根天线的拒绝原因。
    """
    devices = devices or cfg.DEVICES
    df = normalize_tasks(tasks)
    if df.empty:
        return df

    active = df["status"] != cfg.STATUS_CANCELLED
    free_mask = (~df["locked"] if respect_locked else pd.Series(True, index=df.index)) & active
    # 未锁定任务先清空分配结果，重新排（已取消任务保持原样）
    df.loc[free_mask, "device"] = ""
    df.loc[free_mask, "status"] = ""
    df.loc[free_mask, "note"] = ""

    timeline = df[~free_mask].copy()          # 硬占用（锁定任务 + 已取消任务）
    load = {d: len(_device_intervals(timeline, d)) for d in devices}

    order = df[free_mask].sort_values(
        ["priority", "max_elevation_deg", "start_time"],
        ascending=[True, False, True],
    )

    for idx, row in order.iterrows():
        start, end = row["start_time"], row["end_time"]
        if pd.isna(start) or pd.isna(end):
            df.at[idx, "device"] = cfg.PENDING_DEVICE
            df.at[idx, "status"] = cfg.STATUS_UNSCHEDULED
            df.at[idx, "note"] = "缺少执行时间，无法排班"
            continue

        options = band_options(row["band"], row["task_type"])
        candidates = [d for d in devices
                      if any(b in devices[d]["bands"] for b in options)]
        candidates.sort(key=lambda d: (load.get(d, 0), list(devices).index(d)))

        reasons, placed = [], False
        for dev in candidates:
            usable = next(b for b in options if b in devices[dev]["bands"])
            ok, why = device_slot_check(
                timeline, dev, start, end,
                az_in=row["azimuth_rise_deg"], az_out=row["azimuth_set_deg"],
                exclude_ids={row["task_id"]}, devices=devices, outages=outages,
            )
            if ok:
                df.at[idx, "device"] = dev
                df.at[idx, "band"] = usable
                df.at[idx, "status"] = cfg.STATUS_SCHEDULED
                df.at[idx, "note"] = ""
                load[dev] = load.get(dev, 0) + 1
                timeline = pd.concat([timeline, df.loc[[idx]]], ignore_index=True)
                placed = True
                break
            reasons.append(f"{dev}: {why}")

        if not placed:
            df.at[idx, "device"] = cfg.PENDING_DEVICE
            df.at[idx, "status"] = cfg.STATUS_UNSCHEDULED
            df.at[idx, "note"] = ("无任何天线支持该频段：" + "/".join(options)
                                  if not candidates
                                  else "；".join(reasons))
    return df


# ======================================================================
# 三、过境「可执行性预报」
# ======================================================================
def forecast_feasibility(passes: pd.DataFrame, tasks: pd.DataFrame, devices=None):
    """
    把排班结论前移到过境预报层：对每条过境窗口先判一次「能不能排上」。
    返回在原过境表基础上追加 任务类型 / 建议优先级 / 候选天线 / 排班可行性 / 判定说明 的副本。
    """
    devices = devices or cfg.DEVICES
    if passes is None or passes.empty:
        return passes
    occupied = normalize_tasks(tasks)
    rows = []
    for idx, p in passes.iterrows():
        task_type, priority = derive_task_type(p.get("max_elevation_deg"), idx)
        options = cfg.TASK_TYPE_BANDS.get(task_type, [cfg.BANDS[0]])
        candidates = [d for d in devices if any(b in devices[d]["bands"] for b in options)]

        free_devs, preempt = [], []
        detail = []
        for dev in candidates:
            ok, why = device_slot_check(
                occupied, dev, p["rise_time"], p["set_time"],
                az_in=p.get("azimuth_rise_deg"), az_out=p.get("azimuth_set_deg"),
                devices=devices,
            )
            if ok:
                free_devs.append(dev)
                continue
            detail.append(f"{dev}: {why}")
            # 该天线上是否有更低优先级的任务挡路，可以抢占
            for s, e, _, _, tid in _device_intervals(occupied, dev):
                if s < p["set_time"] and e > p["rise_time"]:
                    other = occupied[occupied["task_id"] == tid]
                    if not other.empty and int(other.iloc[0]["priority"]) > priority:
                        preempt.append((dev, tid))
                        break

        if free_devs:
            verdict = f"✅ 可排（{free_devs[0]}）"
            note = f"{free_devs[0]} 在该时段空闲，可直接排入"
        elif preempt:
            verdict = f"⚠️ 需抢占 {preempt[0][1]}（{preempt[0][0]}）"
            note = f"{preempt[0][0]} 被低优先级任务 {preempt[0][1]} 占用，可抢占后执行"
        elif not candidates:
            verdict = "⛔ 排不进"
            note = f"没有天线支持 {'/'.join(options)} 频段"
        else:
            verdict = "⛔ 排不进"
            note = "；".join(detail[:2])

        rows.append({
            "任务类型": task_type, "建议优先级": f"P{priority}",
            "候选天线": "、".join(candidates) or "无",
            "排班可行性": verdict, "判定说明": note,
        })
    out = passes.copy().reset_index(drop=True)
    return pd.concat([out, pd.DataFrame(rows)], axis=1)


# ======================================================================
# 四、设备故障演练
# ======================================================================
def make_outage(device: str, start, duration_minutes: int) -> dict:
    """构造一个停机窗口：{设备: [(开始, 结束)]}。"""
    start = pd.Timestamp(start)
    end = start + pd.Timedelta(minutes=int(duration_minutes))
    return {"device": device, "start": start, "end": end,
            "outages": {device: [(start, end)]}}


def outage_impact(before: pd.DataFrame, after: pd.DataFrame, outage: dict) -> dict:
    """对比停机前后，输出影响评估：受影响、可恢复、必须放弃、完成率变化。"""
    device, start, end = outage["device"], outage["start"], outage["end"]
    before = normalize_tasks(before)
    after = normalize_tasks(after)
    hit = before[(before["device"] == device)
                 & (before["status"] != cfg.STATUS_UNSCHEDULED)
                 & (before["start_time"] < end) & (before["end_time"] > start)]
    hit_ids = set(hit["task_id"].tolist())
    after_hit = after[after["task_id"].isin(hit_ids)]
    recovered = after_hit[after_hit["status"] == cfg.STATUS_SCHEDULED]
    lost = after_hit[after_hit["status"] == cfg.STATUS_UNSCHEDULED]
    return {
        "device": device, "start": start, "end": end,
        "affected": len(hit_ids),
        "recovered": len(recovered),
        "lost": len(lost),
        "lost_ids": lost["task_id"].tolist(),
        "recovered_ids": recovered["task_id"].tolist(),
        "completion_before": _completion_rate(before),
        "completion_after": _completion_rate(after),
        "affected_rows": hit,
    }


def _completion_rate(tasks: pd.DataFrame) -> float:
    """任务完成率：非取消任务中，真正落到天线上的比例。"""
    df = normalize_tasks(tasks)
    active = df[df["status"] != cfg.STATUS_CANCELLED]
    if active.empty:
        return 0.0
    done = active[~active["status"].isin(_INACTIVE_STATUS)]
    return len(done) / len(active) * 100.0


def simulate_outage(tasks: pd.DataFrame, outage: dict, devices=None) -> tuple:
    """
    模拟某根天线在窗口内停机：把受影响任务摘下来重新插入其余天线，
    返回 (新任务表, 影响评估)。
    """
    devices = devices or cfg.DEVICES
    before = normalize_tasks(tasks)
    work = before.copy()
    device, start, end = outage["device"], outage["start"], outage["end"]

    hit_mask = ((work["device"] == device)
                & (~work["status"].isin(_INACTIVE_STATUS))
                & (work["start_time"] < end) & (work["end_time"] > start))
    work.loc[hit_mask, "device"] = ""
    work.loc[hit_mask, "status"] = ""
    work.loc[hit_mask, "locked"] = False
    work.loc[hit_mask, "note"] = "受设备故障影响，重新排班"

    after = schedule_tasks(work, devices=devices, outages=outage["outages"])
    # 被重排的任务若又落回同一根天线（不可能，因为已设停机），note 保留重排说明
    return after, outage_impact(before, after, outage)


# ======================================================================
# 五、排班指标
# ======================================================================
def device_utilization(tasks: pd.DataFrame, devices=None,
                       horizon_hours: float = cfg.FORECAST_HOURS) -> pd.DataFrame:
    """按天线统计任务数、占用时长与利用率（占用分钟 / 预报时长）。"""
    devices = devices or cfg.DEVICES
    df = normalize_tasks(tasks)
    rows = []
    for dev, info in devices.items():
        sub = df[(df["device"] == dev) & (~df["status"].isin(_INACTIVE_STATUS))]
        minutes = 0.0
        for s, e in zip(sub["start_time"], sub["end_time"]):
            if pd.notna(s) and pd.notna(e):
                minutes += max((e - s).total_seconds() / 60.0, 0.0)
        total = max(horizon_hours * 60.0, 1e-6)
        rows.append({
            "设备": info["label"],
            "支持频段": "、".join(cfg.BAND_USE.get(b, b) for b in info["bands"]),
            "任务数": int(len(sub)),
            "占用时长(分钟)": round(minutes, 1),
            "利用率": f"{min(minutes / total, 1.0) * 100:.1f}%",
            "维护窗口": "、".join(f"{a}-{b}" for a, b in (info.get("maintenance") or [])) or "无",
        })
    return pd.DataFrame(rows)


def schedule_summary(tasks: pd.DataFrame) -> dict:
    """返回排班结果的关键指标，供界面顶部展示与路演讲解。"""
    df = normalize_tasks(tasks)
    if df.empty:
        return {"总数": 0, "已排定": 0, "已锁定": 0, "未排定": 0, "已取消": 0,
                "排班成功率": "—", "总占用小时": 0.0}
    n_total = len(df)
    n_sched = int((df["status"] == cfg.STATUS_SCHEDULED).sum())
    n_lock = int((df["status"] == cfg.STATUS_LOCKED).sum())
    n_un = int((df["status"] == cfg.STATUS_UNSCHEDULED).sum())
    n_cancel = int((df["status"] == cfg.STATUS_CANCELLED).sum())
    active = n_total - n_cancel
    minutes = 0.0
    for s, e in zip(df["start_time"], df["end_time"]):
        if pd.notna(s) and pd.notna(e):
            minutes += max((e - s).total_seconds() / 60.0, 0.0)
    ok_rate = (active - n_un) / active * 100 if active else 0.0
    return {
        "总数": n_total, "已排定": n_sched, "已锁定": n_lock, "未排定": n_un,
        "已取消": n_cancel, "排班成功率": f"{ok_rate:.1f}%",
        "总占用小时": round(minutes / 60.0, 1),
    }
