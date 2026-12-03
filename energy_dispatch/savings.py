"""Run comparable daily replays and report the signed electricity cost difference."""

import csv
import json
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from html import escape
from math import fsum
from pathlib import Path

from .dispatch import DEFAULT_RUNS, POLICY_LABELS, compare_dispatch_plans, dispatch_date
from .emhass import COMPARISON_TOLERANCE, InfeasiblePlan, write_json

BASELINES = ("battery_only", "immediate_charge")


def replay_period(database, start_date, end_date, scenario, *, jobs=1, runs=DEFAULT_RUNS):
    start, end = dispatch_date(start_date), dispatch_date(end_date)
    if start > end or jobs < 1:
        raise ValueError("请提供有序的回放日期和正数并行任务数")
    if scenario.get("ev") is None:
        raise ValueError("多日联合回放需要车辆充电任务")
    runs.mkdir(parents=True, exist_ok=True)
    batch = Path(tempfile.mkdtemp(prefix="replay-", dir=runs.resolve()))
    days = [(start + timedelta(days=offset)).isoformat() for offset in range((end - start).days + 1)]

    def run_day(day):
        try:
            result = compare_dispatch_plans(database, {**scenario, "target_date": day}, runs=batch)
        except InfeasiblePlan as exc:
            return {"target_date": day, "status": "Infeasible", "reason": str(exc)}
        return {"target_date": day, "status": "Optimal", "run_id": Path(result["run_directory"]).name}

    with ThreadPoolExecutor(max_workers=jobs) as executor:
        outcomes = list(executor.map(run_day, days))
    manifest = {"replay_id": batch.name, "start_date": start_date, "end_date": end_date,
                "scenario": scenario, "days": outcomes}
    pending = batch / "manifest.json.tmp"
    write_json(pending, manifest)
    pending.replace(batch / "manifest.json")
    return manifest


def report_savings(arguments, *, runs=DEFAULT_RUNS):
    if not isinstance(arguments, dict) or arguments.keys() - {"start_date", "end_date", "baseline", "replay_id"}:
        raise ValueError("节费报告只接收起止日期、基线和可选的回放批次编号")
    start = dispatch_date(arguments.get("start_date"))
    end = dispatch_date(arguments.get("end_date"))
    if end < start:
        raise ValueError("结束日期须不早于开始日期")
    baseline = arguments.get("baseline", "battery_only")
    if baseline not in BASELINES:
        raise ValueError("基线须为 battery_only 或 immediate_charge")
    replay_id = arguments.get("replay_id")
    excluded = {}
    if replay_id is not None:
        if not isinstance(replay_id, str) or not re.fullmatch(r"replay-[a-z0-9_]+", replay_id):
            raise ValueError("回放批次编号须为 replay 命令返回的 replay_id")
        batch = runs / replay_id
        if not (batch / "manifest.json").is_file():
            raise ValueError(f"找不到已完成的回放批次 {replay_id}")
        manifest = json.loads((batch / "manifest.json").read_text(encoding="utf-8"))
        paths = []
        for day in manifest["days"]:
            if day["status"] == "Optimal":
                paths.append(batch / day["run_id"] / "result.json")
            else:
                excluded[day["target_date"]] = "联合排程不可行"
    else:
        paths = runs.glob("joint-*/result.json")

    latest = {}
    for path in paths:
        plan = json.loads(path.read_text(encoding="utf-8"))
        day = plan["scenario"]["target_date"]
        if start.isoformat() <= day <= end.isoformat():
            ordering = (plan["finished_at"], path.parent.name)
            if day not in latest or ordering > latest[day][0]:
                latest[day] = (ordering, plan)

    if not latest and replay_id is None:
        # Use one complete batch when no saved daily plan matches the range.
        candidates = sorted(runs.glob("replay-*/manifest.json"), key=lambda path: path.stat().st_mtime,
                            reverse=True)
        for path in candidates:
            batch = json.loads(path.read_text(encoding="utf-8"))
            if batch["start_date"] <= start.isoformat() and batch["end_date"] >= end.isoformat():
                return report_savings({**arguments, "replay_id": path.parent.name}, runs=runs)

    rows = []
    savings = []
    for offset in range((end - start).days + 1):
        day = (start + timedelta(days=offset)).isoformat()
        row = {
            "date": day, "run_id": "", "status": excluded.get(day, "无已保存方案"),
            "baseline_cost": None, "joint_cost": None, "saved_cost": None, "cumulative_saved_cost": None,
            "baseline_peak_kw": None, "joint_peak_kw": None, "import_limit_kw": None,
            "baseline_limit_exceeded_hours": None, "joint_limit_exceeded_hours": None,
        }
        if day in latest:
            (_, run_id), plan = latest[day]
            original, joint = plan["policies"][baseline], plan["policies"]["joint"]
            row.update(run_id=run_id, import_limit_kw=plan["scenario"]["import_limit_kw"])
            if original["status"] == "Feasible":
                before, after = original["replay"], joint["replay"]
                saved = before["cost"] - after["cost"]
                savings.append(saved)
                row.update(status="已比较", baseline_cost=before["cost"], joint_cost=after["cost"],
                           saved_cost=saved, cumulative_saved_cost=fsum(savings),
                           baseline_peak_kw=before["peak_kw"], joint_peak_kw=after["peak_kw"],
                           baseline_limit_exceeded_hours=len(original["import_limit_exceeded_hours"]["replay"]),
                           joint_limit_exceeded_hours=len(joint["import_limit_exceeded_hours"]["replay"]))
            else:
                row["status"] = "基线无可行方案" if original["status"] == "Infeasible" else "基线预测已超限"
        rows.append(row)

    if not latest and not any(row["date"] in excluded for row in rows):
        raise ValueError("该范围没有联合排程记录，请先生成每日方案或运行 replay")
    matched = [row for row in rows if row["saved_cost"] is not None]
    baseline_cost = fsum(row["baseline_cost"] for row in matched)
    net_savings = fsum(savings)
    summary = {
        "source": replay_id or "latest_daily_plan",
        "start_date": start.isoformat(), "end_date": end.isoformat(),
        "billing_basis": "historical_replay_purchase_energy_only", "currency": "数据集货币单位",
        "baseline": baseline, "baseline_label": POLICY_LABELS[baseline],
        "requested_days": len(rows), "compared_days": len(matched),
        "baseline_cost": baseline_cost, "joint_cost": fsum(row["joint_cost"] for row in matched),
        "net_savings": net_savings if matched else None,
        "savings_pct": 100 * net_savings / baseline_cost if baseline_cost > 0 else None,
        "cheaper_days": sum(value > COMPARISON_TOLERANCE for value in savings),
        "dearer_days": sum(value < -COMPARISON_TOLERANCE for value in savings),
        "joint_replay_over_limit_days": sum(row["joint_limit_exceeded_hours"] > 0 for row in matched),
        "excluded_days": [{"date": row["date"], "reason": row["status"]}
                          for row in rows if row["saved_cost"] is None],
    }
    report = Path(tempfile.mkdtemp(prefix="savings-", dir=runs.resolve()))
    csv_path, html_path = report / "daily.csv", report / "index.html"
    with csv_path.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    html_path.write_text(report_html(summary, rows), encoding="utf-8")
    summary.update(html_path=str(html_path), csv_path=str(csv_path))
    write_json(report / "summary.json", summary)
    return summary


def render_savings(summary):
    source = "各日最新保存方案" if summary["source"] == "latest_daily_plan" else summary["source"]
    lines = [
        f"回放期 {summary['start_date']} 至 {summary['end_date']}，"
        f"基线为「{summary['baseline_label']}」。"
        f"有 {summary['compared_days']}/{summary['requested_days']} 天可比较。",
        f"来源 {source}。",
    ]
    if summary["compared_days"]:
        rate = summary["savings_pct"]
        percent = f"（{rate:+.2f}%）" if rate is not None else ""
        lines.append(
            f"基线费用 {summary['baseline_cost']:.2f}，联合方案费用 {summary['joint_cost']:.2f}，"
            f"净节费 {summary['net_savings']:+.2f}{percent}，均为数据集货币单位。"
            f"费用下降 {summary['cheaper_days']} 天，上升 {summary['dearer_days']} 天。"
            f"联合方案回放超购电上限 {summary['joint_replay_over_limit_days']} 天。"
        )
    if summary["excluded_days"]:
        lines.append(f"{len(summary['excluded_days'])} 天缺少可比结果，原因可在每日明细查看。")
    lines.append("金额为历史回放估算。")
    if "html_path" in summary:
        lines.extend([f"图表 {summary['html_path']}", f"每日明细 {summary['csv_path']}"])
    return "\n".join(lines)


def report_html(summary, rows):
    def cell(value):
        if value is None:
            return "—"
        return escape(f"{value:.4f}" if isinstance(value, float) else str(value))

    columns = ("date", "status", "baseline_cost", "joint_cost", "saved_cost",
               "cumulative_saved_cost", "joint_peak_kw", "joint_limit_exceeded_hours")
    rows_html = "\n".join(
        "<tr>" + "".join(f"<td>{cell(row[key])}</td>" for key in columns) + "</tr>" for row in rows
    )
    chart_data = [[row["date"], row["saved_cost"], row["cumulative_saved_cost"]] for row in rows]
    template = Path(__file__).with_name("savings_report.html").read_text(encoding="utf-8")
    return (template.replace("{{summary}}", escape(render_savings(summary)))
            .replace("{{rows}}", rows_html)
            .replace("{{data}}", json.dumps(chart_data, allow_nan=False)))
