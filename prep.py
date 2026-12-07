# -*- coding: utf-8 -*-
"""
测控智序 SatScheduler - 作业准备工序引擎

把「排班结果」翻译成「班组能照着干的工单」：
任务画像（任务类型 / 频段 / 是否首次跟踪该星 / 前序任务间隔）→ 自动派生工序清单 →
按过境前 T-分钟倒排计划时刻 → 硬门禁未确认则任务判为「未就绪」。

设计原则：
- 工序不是写死的文案，每一条都能回答「为什么需要这一项」（basis 字段）；
- 硬门禁（gate=硬）与软检查（gate=软）分开，只有硬门禁影响任务能否开始；
- 未排定/已取消的任务不生成工序，而是给出「等待天线分配」的阻塞项。
"""

import pandas as pd

import satellite_config as cfg
from scheduler import normalize_tasks

PREP_COLUMNS = [
    "uid", "task_id", "satellite_name", "device", "task_type", "band",
    "task_start", "plan_time", "step_no", "step_name", "role",
    "lead_minutes", "gate", "basis", "confirmed",
]

# 不占天线的任务状态：不生成实际工序
_INACTIVE = (cfg.STATUS_UNSCHEDULED, cfg.STATUS_CANCELLED)


def _first_track_ids(tasks: pd.DataFrame) -> set:
    """预报周期内每颗星的第一次过境，视为「首次跟踪」，需要额外校相。"""
    active = tasks[~tasks["status"].isin(_INACTIVE)].sort_values("start_time")
    return set(active.drop_duplicates("satellite_name")["task_id"].tolist())


def _quick_switch_ids(tasks: pd.DataFrame) -> set:
    """同一天线上与前序任务间隔过短的任务，需要追加参数重装订复核。"""
    out = set()
    active = tasks[~tasks["status"].isin(_INACTIVE)].sort_values("start_time")
    for _dev, group in active.groupby("device"):
        prev = None
        for _, row in group.iterrows():
            if prev is not None:
                gap = (row["start_time"] - prev["end_time"]).total_seconds() / 60.0
                if gap < cfg.PREP_QUICK_SWITCH_MINUTES:
                    out.add(row["task_id"])
            prev = row
    return out


def _steps_for(task, first_track: bool, quick_switch: bool) -> list:
    """按任务画像派生工序清单：(工序名, 责任岗位, T-分钟, 门禁, 判定依据)。"""
    hard, soft = cfg.PREP_HARD_GATE_LABEL, cfg.PREP_SOFT_GATE_LABEL
    steps = [
        ("天线伺服预转", "操作岗", 30, hard,
         "过境开始前必须把天线预置到起始方位，否则会丢失入段数据"),
    ]
    if first_track:
        steps.append(("目标校相 / 角度标定", "技术岗", 40, hard,
                      "该星在本预报周期内首次跟踪，需先校相消除指向偏差"))
    if task["task_type"] in ("测控", "遥控指令"):
        steps += [
            ("测控基带参数装订", "操作岗", 20, hard,
             "测控任务必须装订测距/测速与遥测参数，参数错则整段无效"),
            ("上行载波加高压", "操作岗", 15, hard,
             "上行链路需提前建立并稳定功率，临场加高压易失锁"),
            ("测距音校零", "操作岗", 5, hard,
             "测距前校零，保证距离零值准确"),
        ]
    elif task["task_type"] == "数传":
        steps += [
            ("数传信道 / 解调参数设置", "操作岗", 20, hard,
             "数传速率与调制方式必须与卫星匹配，否则无法解出数据"),
            ("误码率门限核对", "技术岗", 10, soft,
             "核对 BER 门限，避免收到可用性不达标的数据"),
            ("存储阵列就绪", "技术岗", 5, hard,
             "数传数据量大，存储未就绪会直接丢数据"),
        ]
    else:
        steps.append(("遥测解调参数加载", "操作岗", 15, hard,
                      "遥测帧格式与解调参数需与卫星当前工作模式一致"))
    if task["band"] == "Ka":
        steps += [
            ("波束对准校验", "操作岗", 25, hard,
             "Ka 波束窄，指向偏差会直接导致失锁"),
            ("雨衰实时监测", "技术岗", 0, soft,
             "Ka 受降雨衰减影响显著，需临场评估链路余量"),
        ]
    if task["band"] == "X" and task["task_type"] == "数传":
        steps.append(("频谱监视", "技术岗", 15, soft,
                      "确认该频点无同频干扰"))
    if quick_switch:
        steps.append(("参数重装订复核", "操作岗", 15, hard,
                      f"与上一任务间隔不足 {cfg.PREP_QUICK_SWITCH_MINUTES} 分钟，"
                      f"参数可能未完全切换，需逐项复核"))
    steps += [
        ("主备岗人员就位", "指挥岗", 10, hard,
         "测控任务双岗值守要求，异常时需立即接管"),
        ("数据记录归档启动", "记录岗", 0, soft,
         "任务全过程留痕，便于事后复盘"),
    ]
    return steps


def build_prep_plan(tasks: pd.DataFrame) -> pd.DataFrame:
    """把任务表展开成工序清单（每个任务多条工序，按 T-分钟倒排编号）。"""
    df = normalize_tasks(tasks)
    if df.empty:
        return pd.DataFrame(columns=PREP_COLUMNS)

    first_track = _first_track_ids(df)
    quick_switch = _quick_switch_ids(df)

    rows = []
    for _, task in df.iterrows():
        tid = task["task_id"]
        if task["status"] in _INACTIVE:
            reason = ("任务尚未排定天线，无法开展预转与参数装订"
                      if task["status"] == cfg.STATUS_UNSCHEDULED
                      else "任务已被抢占取消，无需准备")
            rows.append({
                "uid": f"{tid}|0", "task_id": tid,
                "satellite_name": task["satellite_name"],
                "device": task["device"] or cfg.PENDING_DEVICE,
                "task_type": task["task_type"], "band": task["band"],
                "task_start": task["start_time"], "plan_time": pd.NaT,
                "step_no": 1, "step_name": "等待天线分配", "role": "指挥岗",
                "lead_minutes": None, "gate": cfg.PREP_HARD_GATE_LABEL,
                "basis": reason, "confirmed": False,
            })
            continue

        steps = _steps_for(task, tid in first_track, tid in quick_switch)
        steps.sort(key=lambda s: -s[2])          # T-40 在前，T-0 在后
        for i, (name, role, lead, gate, basis) in enumerate(steps, start=1):
            rows.append({
                "uid": f"{tid}|{i}",
                "task_id": tid,
                "satellite_name": task["satellite_name"],
                "device": task["device"],
                "task_type": task["task_type"],
                "band": task["band"],
                "task_start": task["start_time"],
                "plan_time": (task["start_time"] - pd.Timedelta(minutes=int(lead))
                              if pd.notna(task["start_time"]) else pd.NaT),
                "step_no": i,
                "step_name": name,
                "role": role,
                "lead_minutes": lead,
                "gate": gate,
                "basis": basis,
                "confirmed": False,
            })
    return pd.DataFrame(rows, columns=PREP_COLUMNS)


def apply_confirmations(plan: pd.DataFrame, confirmed_map: dict) -> pd.DataFrame:
    """把界面上勾选的确认状态合并回工序清单（uid -> bool）。"""
    if plan.empty:
        return plan
    plan = plan.copy()
    plan["confirmed"] = plan["uid"].map(confirmed_map).fillna(False).astype(bool)
    return plan


def prep_readiness(plan: pd.DataFrame) -> pd.DataFrame:
    """
    按任务汇总就绪度：硬门禁全部确认才算「就绪」。
    这一列直接决定任务能不能开始——门禁没过的任务不允许标记执行。
    """
    cols = ["任务编号", "卫星", "天线", "任务开始", "工序数", "已确认",
            "硬门禁缺口", "就绪状态"]
    if plan is None or plan.empty:
        return pd.DataFrame(columns=cols)

    rows = []
    for tid, group in plan.groupby("task_id", sort=False):
        first = group.iloc[0]
        total = len(group)
        done = int(group["confirmed"].sum())
        hard_rows = group[group["gate"] == cfg.PREP_HARD_GATE_LABEL]
        hard_missing = hard_rows[~hard_rows["confirmed"]]
        if _is_blocked_task(first):
            state = "⛔ 未排定"
        elif len(hard_missing) == 0:
            state = "🟢 就绪"
        else:
            state = f"🟠 门禁未过（{len(hard_missing)} 项）"
        rows.append({
            "任务编号": tid,
            "卫星": first["satellite_name"],
            "天线": first["device"],
            "任务开始": (first["task_start"].strftime("%m-%d %H:%M")
                         if pd.notna(first["task_start"]) else ""),
            "工序数": total,
            "已确认": done,
            "硬门禁缺口": len(hard_missing),
            "就绪状态": state,
        })
    return pd.DataFrame(rows, columns=cols)


def _is_blocked_task(row) -> bool:
    """工序清单里只有一条「等待天线分配」说明该任务根本没有执行条件。"""
    return row["step_name"] == "等待天线分配"


def prep_summary(plan: pd.DataFrame) -> dict:
    """准备度总览：任务数、就绪数、门禁未过数、工序总数、硬门禁总数。"""
    readiness = prep_readiness(plan)
    if readiness.empty:
        return {"任务数": 0, "就绪": 0, "门禁未过": 0, "未排定": 0,
                "工序总数": 0, "硬门禁总数": 0}
    states = readiness["就绪状态"].astype(str)
    return {
        "任务数": len(readiness),
        "就绪": int(states.str.startswith("🟢").sum()),
        "门禁未过": int(states.str.startswith("🟠").sum()),
        "未排定": int(states.str.startswith("⛔").sum()),
        "工序总数": int(len(plan)),
        "硬门禁总数": int((plan["gate"] == cfg.PREP_HARD_GATE_LABEL).sum()),
    }


def export_prep_csv(plan: pd.DataFrame) -> bytes:
    """导出《作业准备单》：交接班时打印给班组，带 BOM 便于 Excel 直接打开。"""
    if plan is None or plan.empty:
        return b""
    out = plan.copy()
    out["计划时刻"] = out["plan_time"].dt.strftime("%m-%d %H:%M:%S")
    out["任务开始"] = out["task_start"].dt.strftime("%m-%d %H:%M:%S")
    out["确认"] = out["confirmed"].map({True: "已确认", False: "未确认"})
    out = out.rename(columns={
        "task_id": "任务编号", "satellite_name": "卫星", "device": "天线",
        "task_type": "任务类型", "band": "频段", "step_no": "序号",
        "step_name": "准备工序", "role": "责任岗位", "lead_minutes": "T-分钟",
        "gate": "门禁", "basis": "判定依据",
    })
    cols = ["任务编号", "卫星", "天线", "任务类型", "频段", "任务开始",
            "序号", "准备工序", "责任岗位", "T-分钟", "计划时刻", "门禁",
            "确认", "判定依据"]
    return out[cols].to_csv(index=False).encode("utf-8-sig")
