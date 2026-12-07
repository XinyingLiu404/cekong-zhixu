# -*- coding: utf-8 -*-
"""
测控智序 SatScheduler - 主界面（Streamlit）
页面：过境预报 / 实时跟踪 / 任务列表 / 冲突检查 / 设备状态 / 作业准备清单 / 数据源状态 / 设置
运行：streamlit run app.py
"""

from datetime import datetime, timedelta, timezone

import pandas as pd
import streamlit as st

import satellite_config as cfg
import prep as prep_engine
from satellite_service import (
    fetch_tle, parse_satellites, filter_satellites, load_watchlist, tle_epoch_report,
    compute_passes, compute_current_positions, compute_pass_profile, find_satellite,
    generate_tasks_from_passes, inject_demo_tasks,
    check_conflicts, conflict_total, resolve_conflict_strategy, apply_strategy,
)
from scheduler import (
    normalize_tasks, schedule_tasks, device_utilization, schedule_summary,
    forecast_feasibility, simulate_outage, make_outage,
)

BEIJING_TZ = timezone(timedelta(hours=8))

# ----------------------------------------------------------------------
# 页面与视觉配置
# ----------------------------------------------------------------------
st.set_page_config(
    page_title="测控智序 SatScheduler",
    layout="wide",
    initial_sidebar_state="expanded",
)

_CSS = """
<style>
.stApp { background-color: #f0f2f5; }
/* 主内容区随视口伸缩，在大屏保留阅读上限，在小屏保留安全边距。 */
[data-testid="stMainBlockContainer"] {
    width: 100%;
    max-width: 1440px;
    box-sizing: border-box;
    margin-left: auto !important;
    margin-right: auto !important;
    padding-left: clamp(1rem, 3vw, 3rem);
    padding-right: clamp(1rem, 3vw, 3rem);
}
section[data-testid="stSidebar"] { background-color: #ffffff; border-right: 1px solid #e5e7eb; }
section[data-testid="stSidebar"] div[role="radiogroup"] label {
    display: block; margin-bottom: 10px; padding: 14px 16px;
    border: 1px solid #d0d7de; border-radius: 10px;
    font-size: 16px; font-weight: 600; background: #ffffff; transition: all .15s ease;
}
section[data-testid="stSidebar"] div[role="radiogroup"] label:hover {
    border-color: #1f6feb; background: #eef4ff;
}
section[data-testid="stSidebar"] div[role="radiogroup"] label:has(input:checked) {
    border-color: #1f6feb; background: #1f6feb; color: #ffffff;
}
h1 { color: #0f1b2d; }
h2, h3 { color: #1a2c47; }
[data-testid="stDataFrame"] thead th {
    background-color: #1f6feb !important; color: #ffffff !important; font-weight: 600;
}
/* Streamlit 表格和 Plotly 组件在列数较多时允许在容器内横向查看。 */
[data-testid="stDataFrame"] {
    width: 100%;
    overflow-x: auto;
}
[data-testid="stMainBlockContainer"] .stPlotlyChart,
[data-testid="stMainBlockContainer"] [data-testid="stDataFrame"] {
    max-width: 100%;
}
[data-testid="stMetricValue"] {
    font-size: clamp(1.25rem, 2vw, 2.25rem) !important;
    line-height: 1.15;
    overflow-wrap: anywhere;
}
@media (max-width: 900px) {
    [data-testid="stMainBlockContainer"] {
        width: 100%;
        max-width: 100%;
        padding-left: 0.75rem;
        padding-right: 0.75rem;
    }
    section[data-testid="stSidebar"] div[role="radiogroup"] label {
        margin-bottom: 6px;
        padding: 10px 12px;
        font-size: 14px;
    }
}
@media (max-width: 640px) {
    h1 { font-size: 1.65rem; }
    h2 { font-size: 1.35rem; }
    h3 { font-size: 1.15rem; }
    [data-testid="stMainBlockContainer"] {
        width: 100%;
        max-width: 100%;
        padding-left: 0.5rem;
        padding-right: 0.5rem;
    }
    [data-testid="stDataFrame"] {
        font-size: 0.8rem;
    }
    [data-testid="stMetricValue"] {
        font-size: clamp(1.25rem, 7vw, 2rem) !important;
        line-height: 1.2;
        overflow-wrap: anywhere;
    }
    [data-testid="stMetricLabel"] {
        font-size: 0.85rem !important;
    }
}
@media (min-width: 1800px) and (max-width: 2999px) {
    [data-testid="stMainBlockContainer"] {
        max-width: 1600px;
        padding-left: clamp(2rem, 3vw, 4rem);
        padding-right: clamp(2rem, 3vw, 4rem);
    }
    [data-testid="stMainBlockContainer"] [data-testid="stDataFrame"] {
        font-size: 1rem;
    }
    [data-testid="stMainBlockContainer"] h1 {
        font-size: 2.8rem;
    }
    [data-testid="stMainBlockContainer"] h2 {
        font-size: 2rem;
    }
}
@media (min-width: 3000px) {
    [data-testid="stMainBlockContainer"] {
        max-width: 2000px;
        padding-left: 4rem;
        padding-right: 4rem;
    }
}
</style>
"""
st.markdown(_CSS, unsafe_allow_html=True)

PAGES = ["过境预报", "实时跟踪", "任务列表", "冲突检查",
         "设备状态", "作业准备清单", "数据源状态", "设置"]

PASS_LABELS = {
    "satellite_name": "卫星名称", "norad_id": "NORAD编号",
    "rise_time": "升起时刻", "culminate_time": "过顶时刻",
    "set_time": "落下时刻", "max_elevation_deg": "最大仰角(°)",
    "azimuth_rise_deg": "升起方位(°)", "azimuth_set_deg": "落下方位(°)",
    "duration_minutes": "窗口时长(分)",
}
PASS_COLUMNS = ["satellite_name", "rise_time", "culminate_time", "set_time",
                "max_elevation_deg", "duration_minutes"]
FEASIBILITY_COLUMNS = ["任务类型", "建议优先级", "候选天线", "排班可行性", "判定说明"]
OVERLAP_LABELS = {
    "device": "天线", "task_a": "任务A", "task_b": "任务B",
    "start_a": "A开始", "end_a": "A结束", "start_b": "B开始", "end_b": "B结束",
}
STATUS_COLORS = {
    "✅ 已排定": "#2f80ed",
    "🔒 已锁定": "#8ab4f8",
    "⚠️ 冲突": "#d93025",
    "⛔ 未排定": "#9aa0a6",
}


# ----------------------------------------------------------------------
# 数据加载与方案状态
# ----------------------------------------------------------------------
@st.cache_data(ttl=600, show_spinner=False)
def _cached_fetch_tle():
    return fetch_tle()


def _fmt(df: pd.DataFrame) -> pd.DataFrame:
    """datetime 列格式化成「月-日 时:分:秒」字符串。"""
    out = df.copy()
    for col in out.columns:
        if isinstance(out[col].dtype, pd.DatetimeTZDtype) or pd.api.types.is_datetime64_any_dtype(out[col]):
            out[col] = out[col].dt.strftime("%m-%d %H:%M:%S")
    return out


def _merge_manual(tasks: pd.DataFrame) -> pd.DataFrame:
    """把手动录入任务并入待排班任务表（此时尚未排班）。"""
    manual = st.session_state.get("manual_tasks", [])
    if not manual:
        return tasks
    manual_df = normalize_tasks(pd.DataFrame(manual))
    merged = pd.concat([tasks, manual_df], ignore_index=True)
    return normalize_tasks(merged)


def _plan_key(base: pd.DataFrame, outage) -> tuple:
    """方案缓存键：任一输入变化（任务集/停机窗口/手动任务）就重排。"""
    outage = outage or {}
    manual = st.session_state.get("manual_tasks", [])
    return (
        len(base),
        str(st.session_state.get("demo_anchor")),
        str(outage.get("device")), str(outage.get("start")), str(outage.get("end")),
        tuple((m.get("task_id"), str(m.get("start_time"))) for m in manual),
    )


def _current_plan(base: pd.DataFrame, outage) -> pd.DataFrame:
    """
    取当前排班方案。
    - 输入变化时重排，并清空撤销栈与操作日志；
    - 用户应用消解策略后方案被就地更新，输入不变则不会重排，保证改动不被冲掉。
    """
    key = _plan_key(base, outage)
    if st.session_state.get("plan_key") != key:
        plan = schedule_tasks(base)
        st.session_state["plan_before_outage"] = plan
        if outage:
            plan, impact = simulate_outage(plan, outage)
            st.session_state["outage_impact"] = impact
        else:
            st.session_state.pop("outage_impact", None)
        st.session_state["plan"] = plan
        st.session_state["plan_key"] = key
        st.session_state["plan_version"] = st.session_state.get("plan_version", 0) + 1
        st.session_state["undo_stack"] = []
        st.session_state["action_log"] = []
    return st.session_state["plan"]


def _push_undo(plan: pd.DataFrame):
    stack = st.session_state.setdefault("undo_stack", [])
    stack.append(plan.copy())
    if len(stack) > 20:
        stack.pop(0)


def _log_action(text: str):
    st.session_state.setdefault("action_log", []).append(
        f"{datetime.now(BEIJING_TZ):%H:%M:%S} {text}")


def _conflict_task_ids(tasks: pd.DataFrame) -> set:
    if tasks is None or tasks.empty:
        return set()
    results = check_conflicts(tasks)
    ids = set()
    for _, c in results["时间重叠"].iterrows():
        ids.add(c["task_a"])
        ids.add(c["task_b"])
    for _, c in results["频段不匹配"].iterrows():
        ids.add(c["task_id"])
    for _, c in results["维护时段"].iterrows():
        ids.add(c["task_id"])
    for _, c in results["卫星重复占用"].iterrows():
        ids.add(c["task_a"])
        ids.add(c["task_b"])
    return ids


def _readiness_map(plan: pd.DataFrame) -> dict:
    """任务编号 -> 作业准备就绪状态（来自工序门禁）。"""
    prep_plan = prep_engine.build_prep_plan(plan)
    prep_plan = prep_engine.apply_confirmations(
        prep_plan, st.session_state.get("prep_confirmed", {}))
    readiness = prep_engine.prep_readiness(prep_plan)
    if readiness.empty:
        return {}
    return dict(zip(readiness["任务编号"], readiness["就绪状态"]))


def _task_table(df: pd.DataFrame, conflict_ids: set, readiness=None) -> pd.DataFrame:
    """把内部任务表渲染成中文表头视图，排班状态一列直接回答「这个任务到底排没排上」。"""
    readiness = readiness or {}
    rows = []
    for _, r in df.iterrows():
        if r["task_id"] in conflict_ids:
            status = "⚠️ 冲突"
        elif r["status"] == cfg.STATUS_UNSCHEDULED:
            status = "⛔ 未排定"
        elif r["status"] == cfg.STATUS_CANCELLED:
            status = "🚫 已取消"
        elif r["status"] == cfg.STATUS_LOCKED:
            status = "🔒 已锁定"
        else:
            status = "✅ 已排定"
        notes = [str(r.get("note") or ""), str(r.get("manual_note") or "")]
        rows.append({
            "任务编号": r["task_id"],
            "卫星名称": r["satellite_name"],
            "任务类型": r["task_type"],
            "优先级": f"P{int(r['priority'])}",
            "开始时间": r["start_time"].strftime("%m-%d %H:%M") if pd.notna(r["start_time"]) else "",
            "结束时间": r["end_time"].strftime("%m-%d %H:%M") if pd.notna(r["end_time"]) else "",
            "使用天线": r["device"] or cfg.PENDING_DEVICE,
            "频段": r["band"],
            "排班状态": status,
            "作业准备": readiness.get(r["task_id"], "—"),
            "说明": "；".join(n for n in notes if n),
        })
    return pd.DataFrame(rows)


# ----------------------------------------------------------------------
# 图：过境甘特 / 天线排班甘特 / 弧段剖面
# ----------------------------------------------------------------------
def _draw_pass_gantt(passes: pd.DataFrame):
    """过境甘特图（卫星 × 时间）+ 当前时间红线。"""
    import plotly.express as px
    fig = px.timeline(
        passes, x_start="rise_time", x_end="set_time", y="satellite_name",
        color="satellite_name", hover_data=["max_elevation_deg"],
    )
    fig.update_yaxes(autorange="reversed", title="卫星")
    fig.update_xaxes(title="时间（北京时间）", rangeslider=dict(visible=True, thickness=0.08))
    n_sats = passes["satellite_name"].nunique()
    fig.update_layout(
        height=260 + 40 * n_sats, legend_title_text="卫星",
        margin=dict(l=10, r=10, t=10, b=10),
    )
    now = pd.Timestamp.now(tz="Asia/Shanghai")
    fig.add_shape(type="line", x0=now, x1=now, y0=-0.5, y1=n_sats - 0.5,
                  line=dict(color="red", width=2, dash="dash"))
    fig.add_annotation(x=now, y=n_sats - 0.5, text="当前", showarrow=False,
                       font=dict(color="red", size=11))
    st.plotly_chart(fig, width="stretch")


def _gantt_frame(tasks: pd.DataFrame, conflict_ids: set) -> pd.DataFrame:
    rows = []
    for _, r in tasks.iterrows():
        if r["status"] == cfg.STATUS_CANCELLED:
            continue
        if r["task_id"] in conflict_ids:
            category = "⚠️ 冲突"
        elif r["status"] == cfg.STATUS_UNSCHEDULED:
            category = "⛔ 未排定"
        elif r["status"] == cfg.STATUS_LOCKED:
            category = "🔒 已锁定"
        else:
            category = "✅ 已排定"
        rows.append({
            "天线": r["device"] or cfg.PENDING_DEVICE,
            "开始": r["start_time"], "结束": r["end_time"],
            "类别": category, "任务": r["task_id"],
            "卫星": r["satellite_name"], "类型": r["task_type"],
            "频段": r["band"],
        })
    return pd.DataFrame(rows)


def _draw_schedule_gantt(tasks: pd.DataFrame, conflict_ids: set):
    """排班甘特图（天线 × 时间）——排班系统最标准的视图，红块即需处理的冲突。"""
    import plotly.express as px
    frame = _gantt_frame(tasks, conflict_ids)
    if frame.empty:
        st.info("暂无可绘制的排班任务。")
        return
    fig = px.timeline(
        frame, x_start="开始", x_end="结束", y="天线", color="类别",
        color_discrete_map=STATUS_COLORS,
        hover_data={"任务": True, "卫星": True, "类型": True, "频段": True,
                    "开始": False, "结束": False, "天线": False, "类别": False},
    )
    fig.update_yaxes(autorange="reversed", title="天线")
    fig.update_xaxes(title="时间（北京时间）", rangeslider=dict(visible=True, thickness=0.06))
    n_rows = frame["天线"].nunique()
    fig.update_layout(
        height=240 + 55 * n_rows, legend_title_text="状态",
        margin=dict(l=10, r=10, t=10, b=10),
    )
    now = pd.Timestamp.now(tz="Asia/Shanghai")
    fig.add_shape(type="line", x0=now, x1=now, y0=-0.5, y1=n_rows - 0.5,
                  line=dict(color="#d93025", width=2, dash="dash"))
    st.plotly_chart(fig, width="stretch")


def _draw_profile(profile: pd.DataFrame, title: str):
    """弧段剖面：仰角（左轴）+ 方位角（右轴），斜距放在悬浮提示里。"""
    import plotly.graph_objects as go
    fig = go.Figure()
    fig.add_trace(go.Scatter(
        x=profile["time"], y=profile["elevation_deg"], name="仰角(°)",
        line=dict(color="#1f6feb", width=3),
        customdata=profile["range_km"],
        hovertemplate="%{x|%H:%M:%S}<br>仰角 %{y:.1f}°<br>斜距 %{customdata:.0f} km<extra></extra>",
    ))
    fig.add_trace(go.Scatter(
        x=profile["time"], y=profile["azimuth_deg"], name="方位角(°)",
        yaxis="y2", line=dict(color="#f29900", width=2, dash="dot"),
        hovertemplate="%{x|%H:%M:%S}<br>方位 %{y:.0f}°<extra></extra>",
    ))
    fig.add_hline(y=cfg.MIN_ELEVATION_DEG, line=dict(color="#d93025", width=1, dash="dash"),
                  annotation_text=f"仰角门槛 {cfg.MIN_ELEVATION_DEG}°", annotation_font_color="#d93025")
    peak = profile.loc[profile["elevation_deg"].idxmax()]
    fig.add_annotation(x=peak["time"], y=peak["elevation_deg"],
                       text=f"最高 {peak['elevation_deg']:.1f}°",
                       showarrow=True, arrowhead=2, ay=-30, font=dict(color="#1f6feb"))
    fig.update_layout(
        title=title,
        yaxis=dict(title="仰角(°)", range=[0, 90]),
        yaxis2=dict(title="方位角(°)", overlaying="y", side="right", range=[0, 360]),
        xaxis=dict(title="时间（北京时间）"),
        height=380, margin=dict(l=10, r=10, t=50, b=10), legend=dict(orientation="h"),
    )
    st.plotly_chart(fig, width="stretch")


# ----------------------------------------------------------------------
# 各页面渲染
# ----------------------------------------------------------------------
def _render_pass_forecast(passes: pd.DataFrame, satellites, tasks: pd.DataFrame,
                          watch_note: str):
    st.subheader(f"过境预报（未来 {cfg.FORECAST_HOURS} 小时）")
    st.caption(f"地面站：{cfg.GROUND_STATION.name}（仰角门槛 {cfg.MIN_ELEVATION_DEG}°）· {watch_note}")
    if passes.empty:
        st.info("暂无过境预报（可能因当前无可用卫星数据，请检查数据源）。")
        return

    try:
        @st.fragment(run_every="3s")
        def _gantt_auto():
            _draw_pass_gantt(passes)
        _gantt_auto()
    except Exception:
        try:
            _draw_pass_gantt(passes)
        except Exception:
            pass

    feasible = forecast_feasibility(passes, tasks)
    cols = [c for c in PASS_COLUMNS if c in feasible.columns] + \
           [c for c in FEASIBILITY_COLUMNS if c in feasible.columns]
    show = _fmt(feasible[cols]).rename(columns=PASS_LABELS)
    st.markdown("### 过境窗口与可执行性")
    st.caption("「排班可行性」是排班引擎对每条过境窗口的预判：能不能排上、要不要抢占，在排班前就给出结论。")
    st.dataframe(show)

    st.markdown("### 弧段剖面")
    labels = [f"{r['satellite_name']}  {r['rise_time']:%m-%d %H:%M} 起（最高 {r['max_elevation_deg']}°）"
              for _, r in feasible.iterrows()]
    choice = st.selectbox("选择一条过境查看弧段剖面", labels, index=0)
    row = feasible.iloc[labels.index(choice)]
    sat = find_satellite(satellites, row["satellite_name"])
    profile = compute_pass_profile(sat, row["rise_time"], row["set_time"], points=90)
    if profile.empty:
        st.info("缺少该卫星的轨道对象，无法绘制剖面。")
    else:
        _draw_profile(profile, f"{row['satellite_name']} 过境弧段剖面")


def _render_live_tracking(passes: pd.DataFrame, satellites):
    """实时跟踪：顶部倒计时 + 中间极坐标天空图 + 底部卫星位置表。"""
    st.subheader("实时跟踪")

    if passes.empty:
        st.info("暂无过境数据。")
        return

    @st.fragment(run_every="1s")
    def _live_clock():
        now = pd.Timestamp.now(tz="Asia/Shanghai")
        tracking = passes[(passes["rise_time"] <= now) & (passes["set_time"] >= now)]
        future = passes[passes["rise_time"] > now].sort_values("rise_time")

        c1, c2 = st.columns(2)
        c1.metric("当前系统时间", now.strftime("%H:%M:%S"))
        if not tracking.empty:
            names = "、".join(tracking["satellite_name"].tolist())
            c2.metric("正在过境", f"{len(tracking)} 颗：{names}")
        elif not future.empty:
            nxt = future.iloc[0]
            cd = nxt["rise_time"] - now
            total_sec = int(cd.total_seconds())
            h, m, s = total_sec // 3600, (total_sec % 3600) // 60, total_sec % 60
            c2.metric("下一过境任务", f"{nxt['satellite_name']} 倒计时 {h:02d}:{m:02d}:{s:02d}")
        else:
            c2.metric("下一过境任务", "24小时内暂无")

    _live_clock()

    st.markdown("---")

    positions = compute_current_positions(satellites)
    if not positions.empty:
        try:
            import plotly.graph_objects as go
            fig = go.Figure()
            visible = positions[positions["visible"]]
            invisible = positions[~positions["visible"]]
            if not visible.empty:
                fig.add_trace(go.Scatterpolar(
                    r=[90 - e for e in visible["elevation_deg"]],
                    theta=visible["azimuth_deg"].tolist(),
                    mode="markers+text",
                    marker=dict(size=20, symbol="star", color="gold",
                                line=dict(color="black", width=1)),
                    text=visible["satellite_name"].tolist(),
                    textposition="top center", name="视野内",
                ))
            if not invisible.empty:
                fig.add_trace(go.Scatterpolar(
                    r=[min(90 - e, 100) for e in invisible["elevation_deg"]],
                    theta=invisible["azimuth_deg"].tolist(),
                    mode="markers+text",
                    marker=dict(size=7, color="gray", opacity=0.4),
                    text=invisible["satellite_name"].tolist(),
                    textposition="top center", name="地平线下",
                ))
            fig.update_layout(
                polar=dict(
                    domain=dict(x=[0.34, 0.66], y=[0.06, 0.88]),
                    radialaxis=dict(range=[0, 100],
                                    tickvals=[0, 30, 60, 90],
                                    ticktext=["天顶", "60°", "30°", "地平线"]),
                    angularaxis=dict(direction="clockwise", period=360,
                                     tickvals=[0, 90, 180, 270],
                                     ticktext=["北", "东", "南", "西"]),
                ),
                title="天空视图（圆心=天顶，外围=地平线）",
                height=400, width=860, showlegend=True,
                margin=dict(t=50, b=20, l=20, r=20),
            )
            st.plotly_chart(fig, width="stretch")
        except Exception:
            pass

        st.markdown("### 近期重点关注卫星")
        show = positions[["satellite_name", "elevation_deg", "azimuth_deg",
                          "altitude_km", "latitude", "longitude", "speed_km_s", "visible"]].copy()
        show.columns = ["卫星名称", "仰角(°)", "方位角(°)", "轨道高度(km)",
                        "纬度", "经度", "速度(km/s)", "可见"]
        show["可见"] = show["可见"].apply(lambda v: "✅ 是" if v else "❌ 否")
        st.dataframe(show)


def _render_task_list(tasks: pd.DataFrame):
    st.subheader("任务列表")
    if tasks.empty:
        st.info("暂无任务。")
        return

    summary = schedule_summary(tasks)
    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("任务总数", summary["总数"])
    c2.metric("已排定", summary["已排定"])
    c3.metric("已锁定", summary["已锁定"])
    c4.metric("未排定", summary["未排定"])
    c5.metric("已取消", summary["已取消"])
    c6.metric("排班成功率", summary["排班成功率"])

    conflict_ids = _conflict_task_ids(tasks)
    st.markdown("### 天线排班甘特图")
    st.caption("按天线的资源占用视图：红色=冲突需处理，灰色=未排定，蓝色=已排定/已锁定。")
    try:
        _draw_schedule_gantt(tasks, conflict_ids)
    except Exception as exc:
        st.caption(f"甘特图绘制失败：{exc}")

    readiness = _readiness_map(tasks)
    table = _task_table(tasks, conflict_ids, readiness)
    st.markdown("### 任务明细")
    st.dataframe(table)

    st.download_button(
        "⬇️ 导出排班表（CSV，含 BOM 可直接用 Excel 打开）",
        data=table.to_csv(index=False).encode("utf-8-sig"),
        file_name=f"sat_schedule_{datetime.now(BEIJING_TZ):%Y%m%d_%H%M}.csv",
        mime="text/csv",
    )

    unscheduled = tasks[tasks["status"] == cfg.STATUS_UNSCHEDULED]
    if not unscheduled.empty:
        with st.expander(f"⛔ 未排定任务（{len(unscheduled)} 项）· 需人工介入", expanded=True):
            st.caption("排班引擎已在所有支持该频段的天线上尝试插入，以下任务因时间冲突/切换间隔不足/维护窗口被退回。")
            st.dataframe(_task_table(unscheduled, set())[
                ["任务编号", "卫星名称", "任务类型", "优先级", "开始时间", "结束时间", "频段", "说明"]
            ])

    with st.expander("＋ 手动录入任务（可指定天线，或交给引擎自动找空档）"):
        with st.form("manual_task_form", clear_on_submit=True):
            c1, c2 = st.columns(2)
            sat_name = c1.text_input("卫星名称 / 目标", placeholder="例如：云遥宇航 056")
            task_type = c2.selectbox("任务类型", cfg.TASK_TYPES + ["自定义"])
            content = st.text_input("任务内容 / 要做什么事", placeholder="接收遥测数据 / 数传 / 遥控指令")
            c3, c4, c5 = st.columns(3)
            device_choice = c3.selectbox("天线", ["自动分配"] + list(cfg.DEVICES.keys()))
            duration = c4.number_input("执行时长（分钟）", min_value=cfg.MIN_TASK_DURATION_MINUTES,
                                       max_value=240, value=10, step=1)
            deadline = c5.text_input("截止时间（可选，如 2026-10-18 12:00）", value="")
            submitted = st.form_submit_button("添加任务")
        if submitted:
            now = pd.Timestamp.now(tz="Asia/Shanghai").floor("s")
            window_end = pd.to_datetime(deadline, errors="coerce")
            if pd.isna(window_end):
                window_end = now + pd.Timedelta(hours=2)
            elif window_end.tzinfo is None:
                window_end = window_end.tz_localize("Asia/Shanghai")
            manual = st.session_state.get("manual_tasks", [])
            bands = cfg.TASK_TYPE_BANDS.get(task_type, [cfg.BANDS[0]])
            auto = device_choice == "自动分配"
            manual.append({
                "task_id": f"M{len(manual) + 1:03d}",
                "satellite_name": sat_name or "未命名卫星",
                "norad_id": "",
                "start_time": now,
                "end_time": now + pd.Timedelta(minutes=int(duration)),
                "window_start": now,
                "window_end": max(window_end, now + pd.Timedelta(minutes=int(duration))),
                "device": "" if auto else device_choice,
                "band": bands[0],
                "task_type": task_type,
                "priority": 3,
                "max_elevation_deg": 0.0,
                "duration_minutes": float(duration),
                "locked": not auto,
                "status": "",
                "note": "手动录入",
                "manual_note": content or "",
            })
            st.session_state["manual_tasks"] = manual
            st.session_state.pop("plan_key", None)     # 强制重排
            st.rerun()


def _preview_strategy(tasks: pd.DataFrame, conflict_row, strategy: str) -> dict:
    """推演：在副本上跑一遍策略，返回「如果这么做会怎样」的对比结果。"""
    before = tasks
    after, message, changed = apply_strategy(tasks.copy(), conflict_row, strategy)
    if not changed:
        return {"ok": False, "message": message, "before": None, "after": None}
    return {
        "ok": True, "message": message,
        "before": schedule_summary(before), "after": schedule_summary(after),
        "conflicts_before": conflict_total(check_conflicts(before)),
        "conflicts_after": conflict_total(check_conflicts(after)),
        "after_table": after,
        "changed": changed,
    }


def _render_conflict_check(tasks: pd.DataFrame):
    st.subheader("冲突检查")
    if tasks.empty:
        st.info("暂无任务可供检查。")
        return

    results = check_conflicts(tasks)
    overlap = results["时间重叠"]
    switch = results["切换时间不足"]
    maint = results["维护时段"]
    freq = results["频段不匹配"]
    dup = results["卫星重复占用"]
    total = conflict_total(results)
    unscheduled = tasks[tasks["status"] == cfg.STATUS_UNSCHEDULED]

    if total:
        st.error(f"检测到 {total} 项资源冲突，需要额外排班 / 调整。请查看下方明细并逐项选择消解策略。")
    else:
        st.success("排班正常，无冲突，无需额外排班。")

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("时间重叠", f"{len(overlap)} 项")
    c2.metric("切换时间不足", f"{len(switch)} 项")
    c3.metric("维护时段", f"{len(maint)} 项")
    c4.metric("频段不匹配", f"{len(freq)} 项")
    c5.metric("卫星重复占用", f"{len(dup)} 项")
    st.markdown("---")
    st.caption(
        "判定规则：时间重叠 = 同一天线同一时段被两个任务占用；"
        "切换时间不足 = 间隔小于「方位角差 ÷ 伺服角速度 + 固定准备时间」（已排除重叠对，不重复计数）；"
        "维护时段 = 任务落在天线检修窗口内；频段不匹配 = 天线不支持该频段；"
        "卫星重复占用 = 同一颗星被两台天线同时跟踪。"
        f"兜底最小间隔 {cfg.MIN_SWITCH_GAP_MINUTES} 分钟。"
    )

    if not overlap.empty:
        st.error(f"【时间重叠】{len(overlap)} 项（同一天线时间重叠，真冲突）")
        overlap_show = _fmt(overlap).rename(columns=OVERLAP_LABELS)
        overlap_show["任务A"] = "⚠️ " + overlap_show["任务A"]
        overlap_show["任务B"] = "⚠️ " + overlap_show["任务B"]
        styled = overlap_show.style.set_properties(**{
            "background-color": "#fff0f0", "color": "#cc0000", "font-weight": "bold",
        })
        st.dataframe(styled)
    if not switch.empty:
        st.warning(f"【切换时间不足】{len(switch)} 项（同一天线相邻任务间隔不足所需转向时间）")
        st.dataframe(_fmt(switch).rename(columns={
            "device": "天线", "prev_task": "前一任务", "next_task": "后一任务",
            "prev_end": "前结束", "next_start": "后开始",
            "gap_minutes": "实际间隔(分钟)", "need_minutes": "所需间隔(分钟)",
        }))
    if not maint.empty:
        st.warning(f"【维护时段】{len(maint)} 项（任务落在天线检修窗口内）")
        st.dataframe(_fmt(maint).rename(columns={
            "device": "天线", "task_id": "任务编号",
            "start_time": "任务开始", "end_time": "任务结束",
            "window_start": "维护开始", "window_end": "维护结束",
        }))
    if not freq.empty:
        st.error(f"【频段不匹配】{len(freq)} 项（天线不支持该频段）")
        freq_show = freq.rename(columns={
            "task_id": "任务编号", "device": "天线", "band": "使用频段", "supported_bands": "天线支持",
        })
        freq_show["任务编号"] = "⚠️ " + freq_show["任务编号"]
        styled_f = freq_show.style.set_properties(**{
            "background-color": "#fff0f0", "color": "#cc0000", "font-weight": "bold",
        })
        st.dataframe(styled_f)
    if not dup.empty:
        st.error(f"【卫星重复占用】{len(dup)} 项（同一颗卫星被两台天线同时跟踪）")
        st.dataframe(_fmt(dup).rename(columns={
            "satellite_name": "卫星", "device_a": "天线A", "device_b": "天线B",
            "task_a": "任务A", "task_b": "任务B",
            "start_a": "A开始", "end_a": "A结束", "start_b": "B开始", "end_b": "B结束",
        }))

    if not unscheduled.empty:
        st.markdown("### 未排定任务")
        st.caption("这些任务没有落到任何天线上，本身不是「冲突」，但同样需要人工处理。")
        st.dataframe(_task_table(unscheduled, set())[
            ["任务编号", "卫星名称", "任务类型", "开始时间", "结束时间", "频段", "说明"]
        ])

    if overlap.empty:
        return

    st.markdown("### 冲突消解决策（可推演 · 可应用 · 可撤销）")
    st.caption("先「推演」看代价，再「应用」落地方案；应用后可随时撤销。落不了地的策略不会改动任何数据。")
    for idx, (_, c) in enumerate(overlap.iterrows()):
        with st.expander(
            f"冲突 {idx + 1}：{c['device']} 的 {c['task_a']} 与 {c['task_b']} 时间重叠",
            expanded=(idx == 0),
        ):
            col1, col2 = st.columns([2, 3])
            strategy = col1.selectbox("消解策略", cfg.RESOLVE_STRATEGIES, key=f"strategy_{idx}")
            suggestion = resolve_conflict_strategy(tasks, c, strategy)
            if suggestion.startswith("⚠️"):
                st.warning(suggestion)
            else:
                st.info(suggestion)

            b1, b2 = col1.columns(2)
            if b1.button("推演（不改动）", key=f"preview_{idx}"):
                st.session_state[f"preview_result_{idx}"] = _preview_strategy(tasks, c, strategy)
            preview = st.session_state.get(f"preview_result_{idx}")
            if preview:
                if not preview["ok"]:
                    st.warning(preview["message"])
                else:
                    before, after = preview["before"], preview["after"]
                    st.success(preview["message"])
                    m1, m2, m3 = st.columns(3)
                    m1.metric("冲突总数", f"{preview['conflicts_before']} → {preview['conflicts_after']}",
                              delta=preview["conflicts_after"] - preview["conflicts_before"],
                              delta_color="inverse")
                    m2.metric("未排定", f"{before['未排定']} → {after['未排定']}",
                              delta=after["未排定"] - before["未排定"], delta_color="inverse")
                    m3.metric("排班成功率", f"{before['排班成功率']} → {after['排班成功率']}")
                    st.caption(f"影响任务：{'、'.join(sorted(preview['changed']))}")
                    if b2.button("应用此方案", key=f"apply_{idx}", type="primary"):
                        _push_undo(tasks)
                        st.session_state["plan"] = preview["after_table"]
                        _log_action(f"应用「{strategy}」于冲突 {c['task_a']}×{c['task_b']}")
                        st.session_state.pop(f"preview_result_{idx}", None)
                        st.rerun()


def _render_device_status(tasks: pd.DataFrame, horizon_hours: float, outage):
    st.subheader("设备状态")
    if tasks.empty:
        st.info("暂无任务。")
        return
    st.dataframe(device_utilization(tasks, horizon_hours=horizon_hours))

    st.markdown("### 设备故障演练")
    st.caption("模拟某根天线在指定窗口内停机，系统会自动把受影响任务重排到其余天线，并给出影响评估。")
    c1, c2, c3 = st.columns([2, 2, 3])
    dev = c1.selectbox("模拟停机天线", list(cfg.DEVICES.keys()),
                       index=0 if not outage else list(cfg.DEVICES).index(outage["device"]))
    dur = c2.selectbox("停机时长（分钟）", cfg.OUTAGE_DURATIONS, index=1)

    base_plan = st.session_state.get("plan_before_outage", tasks)
    start = _outage_start(base_plan, dev)
    c3.markdown(f"**停机窗口**：{start:%m-%d %H:%M} → {(start + timedelta(minutes=dur)):%H:%M}")

    b1, b2 = st.columns([1, 4])
    if b1.button("模拟停机并自动重排", type="primary"):
        st.session_state["outage"] = make_outage(dev, start, dur)
        st.session_state.pop("plan_key", None)
        _log_action(f"模拟 {dev} 停机 {dur} 分钟")
        st.rerun()
    if outage and b2.button("恢复正常，撤销停机"):
        st.session_state.pop("outage", None)
        st.session_state.pop("plan_key", None)
        _log_action(f"解除 {outage['device']} 停机")
        st.rerun()

    impact = st.session_state.get("outage_impact")
    if impact:
        st.error(
            f"【故障影响评估】{impact['device']} 停机 "
            f"{impact['start']:%H:%M}-{impact['end']:%H:%M}："
            f"受影响 {impact['affected']} 项，自动恢复 {impact['recovered']} 项，"
            f"必须放弃 {impact['lost']} 项。"
        )
        m1, m2, m3 = st.columns(3)
        m1.metric("受影响任务", impact["affected"])
        m2.metric("可恢复", impact["recovered"])
        m3.metric("必须放弃", impact["lost"])
        st.caption(
            f"全站任务完成率 {impact['completion_before']:.1f}% → {impact['completion_after']:.1f}%"
        )
        if impact["recovered_ids"]:
            st.info("已自动改派：" + "、".join(impact["recovered_ids"]))
        if impact["lost_ids"]:
            st.warning("无法恢复（建议人工决策）：" + "、".join(impact["lost_ids"]))
        if not impact["affected_rows"].empty:
            with st.expander("查看停机窗口内受影响的任务明细"):
                st.dataframe(_task_table(impact["affected_rows"], set()))


def _outage_start(tasks: pd.DataFrame, device: str):
    """默认停机起点：该天线当天最早任务的开始前 5 分钟，取不到就用当前时间。"""
    sub = tasks[(tasks["device"] == device) & (tasks["status"] != cfg.STATUS_UNSCHEDULED)]
    if sub.empty:
        return pd.Timestamp.now(tz="Asia/Shanghai").floor("min")
    earliest = sub["start_time"].min()
    return (earliest - pd.Timedelta(minutes=5)).floor("min")


def _busy_level(n: int) -> str:
    if n == 0:
        return "空闲"
    if n <= 2:
        return "正常"
    return "繁忙"


def _render_prep_checklist(tasks: pd.DataFrame):
    st.subheader("作业准备清单")
    if tasks.empty:
        st.info("暂无任务。")
        return

    plan = prep_engine.build_prep_plan(tasks)
    confirmed = st.session_state.get("prep_confirmed", {})
    plan = prep_engine.apply_confirmations(plan, confirmed)
    summary = prep_engine.prep_summary(plan)

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("就绪任务", f"{summary['就绪']} / {summary['任务数']}")
    c2.metric("门禁未过", summary["门禁未过"])
    c3.metric("工序总数", summary["工序总数"])
    c4.metric("硬门禁", summary["硬门禁总数"])

    st.caption(
        "工序由任务画像自动派生：任务类型决定测控/数传工序，Ka 频段追加波束与雨衰项，"
        "首次跟踪该星追加校相，与前序任务间隔过短追加参数复核。硬门禁未确认的任务不允许开始执行。"
    )

    st.markdown("### 工序清单")
    scope = st.selectbox(
        "显示范围",
        ["全部工序", "只看未确认", "只看硬门禁", "只看未排定阻塞项"],
        index=0,
    )
    b1, b2, b3 = st.columns(3)
    if b1.button("✅ 确认全部软检查"):
        confirmed = dict(st.session_state.get("prep_confirmed", {}))
        for _, row in plan.iterrows():
            if row["gate"] == cfg.PREP_SOFT_GATE_LABEL:
                confirmed[row["uid"]] = True
        st.session_state["prep_confirmed"] = confirmed
        st.session_state["prep_nonce"] = st.session_state.get("prep_nonce", 0) + 1
        st.rerun()
    if b2.button("✅ 确认全部工序（演示用）"):
        st.session_state["prep_confirmed"] = {uid: True for uid in plan["uid"]}
        st.session_state["prep_nonce"] = st.session_state.get("prep_nonce", 0) + 1
        st.rerun()
    if b3.button("🧹 清空确认"):
        st.session_state["prep_confirmed"] = {}
        st.session_state["prep_nonce"] = st.session_state.get("prep_nonce", 0) + 1
        st.rerun()

    display = plan.copy()
    if scope == "只看未确认":
        display = display[~display["confirmed"]]
    elif scope == "只看硬门禁":
        display = display[display["gate"] == cfg.PREP_HARD_GATE_LABEL]
    elif scope == "只看未排定阻塞项":
        display = display[display["step_name"] == "等待天线分配"]
    if display.empty:
        st.success("该范围内没有待确认的工序。")
        display = plan.iloc[0:0]

    display["计划时刻"] = display["plan_time"].dt.strftime("%m-%d %H:%M:%S")
    display["任务开始"] = display["task_start"].dt.strftime("%m-%d %H:%M:%S")
    display["计划时刻"] = display["计划时刻"].fillna("—")
    display["T-分钟"] = display["lead_minutes"].apply(
        lambda v: f"T-{int(v)}" if pd.notna(v) else "—")
    view = pd.DataFrame({
        "任务编号": display["task_id"], "卫星": display["satellite_name"],
        "天线": display["device"], "任务类型": display["task_type"],
        "频段": display["band"], "序号": display["step_no"],
        "准备工序": display["step_name"], "责任岗位": display["role"],
        "T-分钟": display["T-分钟"], "计划时刻": display["计划时刻"],
        "门禁": display["gate"], "判定依据": display["basis"],
        "已确认": display["confirmed"].astype(bool),
    })
    edited = st.data_editor(
        view,
        key=f"prep_editor_{st.session_state.get('plan_version', 0)}"
            f"_{st.session_state.get('prep_nonce', 0)}_{scope}",
        hide_index=True,
        width="stretch",
        disabled=[c for c in view.columns if c != "已确认"],
        column_config={
            "已确认": st.column_config.CheckboxColumn("已确认", help="勾选即表示该工序已完成并复核"),
        },
    )
    confirmed_map = dict(st.session_state.get("prep_confirmed", {}))
    confirmed_map.update({
        uid: bool(value)
        for uid, value in zip(display["uid"], edited["已确认"].fillna(False).tolist())
    })
    st.session_state["prep_confirmed"] = confirmed_map

    plan = prep_engine.apply_confirmations(plan, st.session_state["prep_confirmed"])
    st.markdown("### 就绪度汇总")
    st.dataframe(prep_engine.prep_readiness(plan))

    st.download_button(
        "⬇️ 导出《作业准备单》（CSV）",
        data=prep_engine.export_prep_csv(plan),
        file_name=f"prep_checklist_{datetime.now(BEIJING_TZ):%Y%m%d_%H%M}.csv",
        mime="text/csv",
    )
    st.caption("交接班时打印或下发该表，班组按「计划时刻」逐项执行并回签。")


def _render_data_source(tle_text: str, source_note: str, watch_note: str):
    st.subheader("数据源状态")
    st.info(f"当前状态：{source_note}")
    st.caption(f"地面站：{cfg.GROUND_STATION.name}（演示配置）")
    st.caption(f"卫星筛选：{watch_note}")

    epoch = tle_epoch_report(tle_text)
    if epoch["oldest_days"] is None:
        st.warning("未能解析 TLE 历元，无法判断数据新鲜度。")
    elif epoch["expired"]:
        st.error(
            f"⚠️ TLE 历元已过期：最旧根数距今 {epoch['oldest_days']} 天"
            f"（阈值 {cfg.TLE_MAX_AGE_DAYS} 天），过境时刻误差会明显放大，"
            f"排班结果仅供参考。请联网更新或在本地缓存中放入最新根数。"
        )
    else:
        st.success(f"TLE 数据新鲜：最旧历元距今 {epoch['oldest_days']} 天（{epoch['count']} 组根数）。")

    line_count = len(tle_text.splitlines())
    st.caption(f"当前 TLE 数据共 {line_count} 行（每 3 行为一颗卫星）。")
    with st.expander("查看原始 TLE 数据"):
        st.code(tle_text[:2000], language=None)


def _render_settings():
    st.subheader("设置")
    st.markdown("### 当前站点配置")
    st.markdown(f"**站点名称**：{cfg.GROUND_STATION.name}")
    st.caption("真实站点参数不随代码发布；部署时通过环境变量 "
               "GS_NAME / GS_LAT / GS_LON / GS_ELEV_M 注入。")
    st.markdown("---")
    st.markdown("### 过境与排班参数")
    st.markdown(f"- 仰角门槛：{cfg.MIN_ELEVATION_DEG}°")
    st.markdown(f"- 过境预报时长：{cfg.FORECAST_HOURS} 小时")
    st.markdown(f"- 天线伺服角速度：{cfg.SERVO_RATE_DEG_PER_S} °/s")
    st.markdown(f"- 切换固定准备时间：{cfg.SWITCH_OVERHEAD_MINUTES} 分钟")
    st.markdown(f"- 切换间隔兜底值（无方位角数据时）：{cfg.MIN_SWITCH_GAP_MINUTES} 分钟")
    st.markdown(f"- 任务最短可执行时长：{cfg.MIN_TASK_DURATION_MINUTES} 分钟")
    st.markdown(f"- 参数重装订触发间隔：{cfg.PREP_QUICK_SWITCH_MINUTES} 分钟")
    st.markdown("---")
    st.markdown("### 任务类型与频段约束")
    for task_type, bands in cfg.TASK_TYPE_BANDS.items():
        st.markdown(f"- **{task_type}**：{' / '.join(cfg.BAND_USE.get(b, b) for b in bands)}")
    st.markdown("---")
    st.markdown("### 设备资源")
    for dev, info in cfg.DEVICES.items():
        band_desc = "、".join(cfg.BAND_USE.get(b, b) for b in info["bands"])
        maint = "、".join(f"{a}-{b}" for a, b in (info.get("maintenance") or [])) or "无"
        st.markdown(f"- **{info['label']}**：{band_desc}；维护窗口：{maint}")
    st.caption("目前为演示便利，配置写在配置文件中；真实部署时提供 Web 端可视化配置面板，值班员可自行勾选天线能力与频段。")


# ----------------------------------------------------------------------
# 侧边栏：演示开关 + 方案版本 / 撤销 / 重置
# ----------------------------------------------------------------------
def _render_sidebar_state():
    st.sidebar.markdown("### 排班方案")
    version = st.session_state.get("plan_version", 0)
    st.sidebar.caption(f"当前方案：v{version}")
    undo_stack = st.session_state.get("undo_stack", [])
    c1, c2 = st.sidebar.columns(2)
    if c1.button("↩️ 撤销", disabled=not undo_stack, width="stretch"):
        st.session_state["plan"] = undo_stack.pop()
        _log_action("撤销上一步方案调整")
        st.rerun()
    if c2.button("🔄 重置", width="stretch"):
        st.session_state.pop("plan_key", None)
        st.session_state.pop("outage", None)
        st.session_state["prep_confirmed"] = {}
        _log_action("重置为自动排班方案")
        st.rerun()

    log = st.session_state.get("action_log", [])
    if log:
        with st.sidebar.expander(f"操作日志（{len(log)}）"):
            for line in log[-12:]:
                st.caption(line)


# ----------------------------------------------------------------------
# 主入口
# ----------------------------------------------------------------------
def main():
    # 演示时间基准固定一次，避免每次重跑演示任务时刻漂移、冲突数跳变
    if "demo_anchor" not in st.session_state:
        st.session_state["demo_anchor"] = datetime.now(BEIJING_TZ).replace(
            second=0, microsecond=0)

    tle_text, source_note = _cached_fetch_tle()
    satellites = parse_satellites(tle_text)
    satellites, watch_note = filter_satellites(satellites, load_watchlist())
    passes = compute_passes(satellites)

    candidates = generate_tasks_from_passes(passes)
    demo_on = st.sidebar.checkbox("注入演示冲突任务", value=cfg.DEMO_MODE,
                                  help="关闭后只显示由真实过境计算得到的排班结果")
    seeded = (inject_demo_tasks(candidates, anchor=st.session_state["demo_anchor"])
              if demo_on else candidates)
    base = _merge_manual(seeded)
    outage = st.session_state.get("outage")
    tasks = _current_plan(base, outage)

    st.title("测控智序 SatScheduler")
    st.caption("地面站任务排班与作业准备辅助系统 · 真实 TLE 过境计算 · 方位角驱动切换约束 · 故障自适应重排")

    _render_sidebar_state()
    # 支持 ?page=冲突检查 这类深链接（截图、投屏、答辩时直接定位到某一页）
    default_index = 0
    requested = st.query_params.get("page")
    if requested in PAGES:
        default_index = PAGES.index(requested)
    page = st.sidebar.radio("导航", PAGES, index=default_index)

    if page == "过境预报":
        _render_pass_forecast(passes, satellites, tasks, watch_note)
    elif page == "实时跟踪":
        _render_live_tracking(passes, satellites)
    elif page == "任务列表":
        _render_task_list(tasks)
    elif page == "冲突检查":
        _render_conflict_check(tasks)
    elif page == "设备状态":
        _render_device_status(tasks, cfg.FORECAST_HOURS, outage)
    elif page == "作业准备清单":
        _render_prep_checklist(tasks)
    elif page == "数据源状态":
        _render_data_source(tle_text, source_note, watch_note)
    else:
        _render_settings()


if __name__ == "__main__":
    main()
