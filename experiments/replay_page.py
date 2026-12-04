"""Render an offline event replay from the simulated site's settled event log."""

import json
from html import escape
from math import ceil
from pathlib import Path

TEMPLATE = Path(__file__).with_name("replay_page.html")
LABELS = {
    "calendar_load": "临时办公活动",
    "early_departure": "车辆提前离场",
    "pv_factor": "光伏预报修订",
    "policy_reserve": "规程备用电量",
}
TOOL_LABELS = {
    "get_calendar_events": "读取企业日历", "get_weather_forecast": "读取辐照预报",
    "get_device_state": "读取设备状态", "inspect_plan": "检查剩余计划",
    "search_policy": "检索现行规程", "confirm_policy": "确认交接条款",
    "try_dispatch": "试算候选方案", "select_dispatch": "选定方案", "request_review": "转人工复核",
}


def purchase_chart(hours, limit, notices):
    maximum = ceil(max(limit, *(max(h["baseline_import_kwh"], h["adjusted_import_kwh"]) for h in hours)) / 2) * 2
    def x(hour):
        return 42 + hour * 29

    def y(kw):
        return 195 - kw * 155 / maximum

    parts = ['<svg viewBox="0 0 790 225" role="img" aria-label="各小时平均购电功率，虚线为日前计划，实线为调整后">']
    parts.append(f'<rect x="42" y="35" width="{29 * min(notices)}" height="160" fill="#edf1ee"/>')
    for tick in range(0, maximum + 1, 2):
        parts.append(f'<path class="grid" d="M42 {y(tick)}h696"/><text x="32" y="{y(tick)+4}" text-anchor="end">{tick}</text>')
    for hour in range(0, 25, 4):
        parts.append(f'<text x="{x(hour)}" y="217" text-anchor="middle">{hour:02}:00</text>')
    for hour in notices:
        parts.append(f'<path class="notice" d="M{x(hour)} 32V195"/><text x="{x(hour)}" y="23" text-anchor="middle">{hour:02}:00</text>')
    parts.append(f'<path class="limit" d="M42 {y(limit)}h696"/><text x="746" y="{y(limit)+4}">{limit:g} kW</text>')
    for series in ("baseline", "adjusted"):
        points = []
        for row in hours:
            height = y(row[f"{series}_import_kwh"])
            points.extend([f'{x(row["hour"])},{height:.2f}', f'{x(row["hour"]+1)},{height:.2f}'])
        parts.append(f'<polyline class="{series}" points="{" ".join(points)}"/>')
    return "".join(parts) + "</svg>"


def tool_step(step):
    name = step.get("tool")
    if not name:
        return "<li>本轮没有工具调用</li>"
    result = step["result"]
    brief = TOOL_LABELS.get(name, name)
    if name == "try_dispatch" and "eligible" in result:
        verdict = "通过" if result["eligible"] else "未通过"
        brief += f' · {result["candidate_id"]} · {result["margin_kw"]:g} kW 预留 · {verdict}'
    body = json.dumps({"arguments": step.get("arguments", {}), "result": result}, ensure_ascii=False, indent=2)
    return (f'<li><details><summary>{escape(brief)} <code>{escape(name)}</code></summary>'
            f'<pre>{escape(body)}</pre></details></li>')


def event_card(row):
    changes = row["resolved_changes"]
    descriptions = []
    for change in changes:
        if change["type"] == "calendar_load":
            descriptions.append(f'{change["start_hour"]}:00–{change["end_hour"]}:00 增加 {change["extra_kw"]:g} kW 负荷')
        elif change["type"] == "policy_reserve":
            descriptions.append(f'{change["start_hour"]:02}:00–{change["end_hour"]:02}:00 SOC ≥ {change["minimum_soc_pct"]}%')
        elif change["type"] == "early_departure":
            descriptions.append(f'车辆改在 {change["departure_hour"]}:00 离场')
        elif change["type"] == "pv_factor":
            descriptions.append(f'光伏预测调整为基准的 {100 * change["fraction"]:.0f}%')
    changes_html = "".join(f'<tr><td>{h["hour"]:02}:00</td>'
                           + "".join(f'<td>{h[p][k]:.2f}</td>' for k in ("battery_kw", "ev_kw") for p in ("before", "after"))
                           + "</tr>" for h in row["changed_hours"])
    decision = {"adopted": "采用新计划", "retained": "保留原计划", "needs_review": "等待人工复核"}[row["status"]]
    steps = "".join(tool_step(step) for step in row["trace"])
    policy_html = ""
    if policy := row.get("policy"):
        policy_steps = "".join(tool_step(step) for step in policy["trace"])
        sources = "".join(
            f'<li><b>{escape(source["document"])} · {escape(source["section"])} · '
            f'v{escape(source["version"])}</b> <code>{escape(source["id"])}</code><br>'
            f'{escape(source["text"])}<br><small>发布 {escape(source["published_at"])}，'
            f'有效期 {escape(source["valid_from"])} 至 {escape(source["valid_until"])}（结束日除外）</small></li>'
            for source in policy["evidence"]
        )
        handoff = ("条款与约束已交接给调度 Agent" if policy["status"] == "confirmed"
                   else "转人工复核")
        if sources:
            policy_html += f"<ul>{sources}</ul>"
        if policy_steps:
            policy_html += f"<ol>{policy_steps}</ol>"
        actor = "规程 Agent" if policy["agent"] == "policy" else "调度 Agent · 规程阶段"
        policy_html = (f'<h4>{actor}</h4><p>{escape(policy["reason"])} · {handoff}</p>{policy_html}'
                       + ('<h4>调度 Agent</h4>' if steps else ''))
    return f'''<article><h3>{row["event"]["hour"]:02}:00　{escape("；".join(descriptions))}</h3>
    {policy_html}<ol>{steps}</ol><p><b>{decision}</b> · {escape(row["reason"])}</p>
    <details><summary>查看本次改变的 {len(row["changed_hours"])} 个时段</summary>
    <table><caption>功率单位 kW，电池正值为放电</caption><tr><th>时段</th><th>原电池</th><th>新电池</th><th>原充电桩</th><th>新充电桩</th></tr>{changes_html}</table></details></article>'''


def render_page(log, limit, *, intro=None):
    days = {}
    for line in log.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        day = days.setdefault(row["event"]["target_date"], {"events": []})
        if row["status"] == "settled":
            day["bill"] = row["settlement"]
        elif row.get("resolved_changes"):
            day["events"].append(row)
    links, panels = [], []
    # Lead with the calendar case, which includes both a rejected and an accepted candidate.
    for date, day in sorted(days.items(), key=lambda item: (
            not any(c["type"] == "calendar_load" for e in item[1]["events"] for c in e["resolved_changes"]), item[0])):
        events, bill = day["events"], day["bill"]
        title = " / ".join(dict.fromkeys(LABELS[c["type"]] for e in events for c in e["resolved_changes"]))
        if hold := next((e for e in events if e.get("policy_unresolved")), None):
            title = "规程冲突 · 等待复核" if "冲突" in hold["reason"] else "规程证据 · 等待复核"
        links.append(f'<a href="#d{date}">{escape(title)}</a>')
        base, adjusted = bill["baseline"], bill["adjusted"]
        cost = f'{bill["savings_usd"]:+.2f} USD' if bill["comparable"] else "服务水平不同"
        if bill.get("policy_unresolved"):
            cost = "规程待确认"
        chart = purchase_chart(bill["hourly"], limit, [e["event"]["hour"] for e in events])
        hourly = "".join(f'<tr><td>{h["hour"]:02}:00</td><td>{h["baseline_import_kwh"]:.2f}</td>'
                         f'<td>{h["adjusted_import_kwh"]:.2f}</td><td>{h["price_usd_kwh"]:.2f}</td>'
                         f'<td>{h["baseline_cost_usd"]:.4f}</td><td>{h["adjusted_cost_usd"]:.4f}</td></tr>' for h in bill["hourly"])
        panels.append(f'''<section id="d{date}" class="day"><p class="date">{date} · Building_1</p><h2>{escape(title)}</h2>
        <div class="metrics"><div>购电峰值（kW）<strong>{base["peak_kw"]:.2f} → {adjusted["peak_kw"]:.2f}</strong></div>
        <div>车辆缺电（kWh）<strong>{base["ev_shortfall_kwh"]:.0f} → {adjusted["ev_shortfall_kwh"]:.0f}</strong></div>
        <div>同等服务净节费<strong>{cost}</strong></div></div>
        <h3>全天购电功率</h3><p class="legend">┄ 日前计划　<span>━ 调整后</span>　红色虚线为购电目标</p>{chart}
        <small>阴影为首次通知前已执行的时段，竖线标记每次通知。曲线按最终日结记录绘制。</small>
        <h3>事件与工具调用</h3>{"".join(event_card(e) for e in events)}
        <details class="billing"><summary>逐小时账单 · 24 条</summary><table><caption>电量 kWh，电价 USD/kWh，费用 USD</caption>
        <tr><th>时段</th><th>原购电</th><th>新购电</th><th>电价</th><th>原费用</th><th>新费用</th></tr>{hourly}</table></details></section>''')
    html = TEMPLATE.read_text(encoding="utf-8").replace("<!--nav-->", "".join(links)).replace("<!--days-->", "".join(panels))
    if intro:
        html = html.replace("CityLearn 历史负荷与光伏 · 模拟站点通知及模型响应 · 真实优化求解", escape(intro))
    return html
