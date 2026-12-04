"""Run local queries and dispatch plans, or start model-backed chat."""

import argparse
import json
import sqlite3
import sys
import webbrowser
from pathlib import Path
from urllib.error import URLError

from .agent import Agent
from .auto_events import DEFAULT_LEDGER, export_report, watch_events
from .data import DEFAULT_DB, download_source, import_data, read_day, summarize_day
from .dispatch import compare_dispatch_plans, render_dispatch
from .hvac_dispatch import compare_hvac_dispatch, render_hvac_dispatch
from .model_config import configure_deepseek
from .policy_store import DEFAULT_CORPUS, DEFAULT_POLICY_DB, PolicyStore, build_policy_db
from .rolling import render_intraday, render_replay_state, replay_intraday, replay_state
from .savings import BASELINES, render_savings, replay_period, report_savings


def print_json(result: dict) -> None:
    print(json.dumps(result, ensure_ascii=False, indent=2))


def print_answer(result: dict, *, as_json: bool) -> None:
    if as_json:
        print_json(result)
    else:
        print(result["answer"])


def add_dispatch_options(parser, *, ev_required=False):
    parser.add_argument("--minimum-soc", type=float, required=True, help="最低 SOC 百分数，例如 50")
    parser.add_argument("--import-limit", type=float, help="联合排程的购电功率上限（kW），默认 12")
    parser.add_argument("--ev", nargs=4, metavar=("ARRIVAL", "DEPARTURE", "KWH", "KW"),
                        required=ev_required, help="车辆到站整点、离场整点、需求电量和固定功率")


def dispatch_arguments(args):
    result = {"minimum_soc_pct": args.minimum_soc}
    if args.ev:
        arrival, departure, energy, power = args.ev
        result["ev"] = {"arrival_hour": int(arrival), "departure_hour": int(departure),
                        "energy_kwh": float(energy), "power_kw": float(power)}
    if args.import_limit is not None:
        result["import_limit_kw"] = args.import_limit
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="建筑用能回放与储能调度")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    commands = parser.add_subparsers(dest="command", required=True)
    demo = commands.add_parser("demo", help="打开随仓库提供的离线交互回放")
    demo.add_argument("--path-only", action="store_true", help="仅打印 HTML 文件位置")
    importer = commands.add_parser("import", help="导入固定版本 CityLearn 数据")
    importer.add_argument("--source-dir", type=Path, default=Path("data/citylearn"))
    importer.add_argument("--download", action="store_true")
    day = commands.add_parser("day", help="查询单个回放日的无储能账单")
    day.add_argument("date")
    day.add_argument("--hourly", action="store_true")
    dispatch = commands.add_parser("dispatch", help="直接生成并比较三种储能方案")
    dispatch.add_argument("date")
    add_dispatch_options(dispatch)
    replay = commands.add_parser("replay", help="批量回放相同车辆任务下的光储充方案")
    replay.add_argument("start_date")
    replay.add_argument("end_date")
    replay.add_argument("--jobs", type=int, default=1, help="同时求解的天数，默认 1")
    add_dispatch_options(replay, ev_required=True)
    report = commands.add_parser("savings", help="生成每日和累计节费图表")
    report.add_argument("start_date")
    report.add_argument("end_date")
    report.add_argument("--baseline", choices=BASELINES, default="battery_only")
    report.add_argument("--replay-id", help="指定 replay 命令返回的批次编号")
    rolling = commands.add_parser("intraday", help="比较固定日前方案与日内滚动仿真")
    rolling.add_argument("replay_id")
    rolling.add_argument("--date", help="仅测试一个回放日")
    rolling.add_argument("--events", type=json.loads, default=[], help="JSON 事件列表，格式见 README")
    rolling.add_argument("--margin", type=float, default=0.35, help="购电预留功率（kW）")
    state = commands.add_parser("replay-state", help="查询已完成滚动回放某小时的仿真状态")
    state.add_argument("rolling_id")
    state.add_argument("date")
    state.add_argument("hour", type=int)
    hvac = commands.add_parser("hvac-dispatch", help="比较恒温、独立预冷和光储充空调联合滚动回放")
    hvac.add_argument("replay_id")
    hvac.add_argument("--date", help="仅测试一个回放日")
    hvac.add_argument("--margin", type=float, default=0.35, help="购电预留功率（kW）")
    hvac.add_argument("--ev-departure", type=int, help="在规划前替换车辆离场整点")
    auto = commands.add_parser("auto-watch", help="自动处理本地事件并记录调度与节费")
    auto.add_argument("inbox", type=Path, help="按文件名和文件内顺序读取 JSON 事件")
    auto.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER)
    auto.add_argument("--site-sim", type=Path, help="为 site_tick 加载本地站点数据源 JSON")
    auto.add_argument("--policy-db", type=Path, help="启用独立规程 Agent 与既有调度 Agent")
    auto.add_argument("--once", action="store_true", help="处理当前队列后退出")
    policy_db = commands.add_parser("policy-db", help="从规程语料构建本地 SQLite 检索库")
    policy_db.add_argument("--source", type=Path, default=DEFAULT_CORPUS)
    policy_db.add_argument("--output", type=Path, default=DEFAULT_POLICY_DB)
    search = commands.add_parser("policy-search", help="按站点及回放时刻搜索已发布的规程")
    search.add_argument("site")
    search.add_argument("date")
    search.add_argument("hour", type=int)
    search.add_argument("query")
    search.add_argument("--policy-db", type=Path, default=DEFAULT_POLICY_DB)
    automatic_report = commands.add_parser("auto-report", help="导出已结算的自动调度费用和事件记录")
    automatic_report.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER)
    commands.add_parser("configure", help="一次性保存 DeepSeek API Key")
    chat = commands.add_parser("ask", help="发送查询或储能排程请求，也可进入连续对话")
    chat.add_argument("--json", action="store_true", help="输出完整回答和工具调用明细")
    chat.add_argument("question", nargs="?")
    args = parser.parse_args()
    try:
        if args.command == "demo":
            page = Path(__file__).resolve().parents[1] / "docs/demo/index.html"
            if not page.is_file():
                raise FileNotFoundError(page)
            print(page)
            if not args.path_only:
                webbrowser.open(page.as_uri())
        elif args.command == "import":
            if args.download:
                download_source(args.source_dir)
            print_json(import_data(args.source_dir, args.db))
        elif args.command == "day":
            result = summarize_day(args.db, args.date)
            if args.hourly:
                result["hourly"] = read_day(args.db, args.date)
            print_json(result)
        elif args.command == "dispatch":
            result = compare_dispatch_plans(args.db, {"target_date": args.date, **dispatch_arguments(args)})
            print_json({"answer": render_dispatch(result), "output": result})
        elif args.command == "replay":
            manifest = replay_period(args.db, args.start_date, args.end_date, dispatch_arguments(args), jobs=args.jobs)
            print_json(manifest)
        elif args.command == "savings":
            summary = report_savings({"start_date": args.start_date, "end_date": args.end_date,
                                      "baseline": args.baseline, "replay_id": args.replay_id})
            print(render_savings(summary))
        elif args.command == "intraday":
            summary = replay_intraday({"replay_id": args.replay_id, "target_date": args.date,
                                       "events": args.events, "margin_kw": args.margin})
            print(render_intraday(summary))
        elif args.command == "replay-state":
            result = replay_state({"rolling_id": args.rolling_id, "target_date": args.date, "hour": args.hour})
            print(render_replay_state(result))
        elif args.command == "hvac-dispatch":
            summary = compare_hvac_dispatch(args.db, {"replay_id": args.replay_id, "target_date": args.date,
                                                     "margin_kw": args.margin, "ev_departure_hour": args.ev_departure})
            print(render_hvac_dispatch(summary))
        elif args.command == "auto-watch":
            watch_events(args.inbox, args.ledger, once=args.once, sources=args.site_sim, policy_db=args.policy_db)
        elif args.command == "policy-db":
            print_json(build_policy_db(args.source, args.output))
        elif args.command == "policy-search":
            print_json(PolicyStore(args.policy_db).available(args.site, args.date, args.hour, args.query))
        elif args.command == "auto-report":
            print_json(export_report(args.ledger))
        elif args.command == "configure":
            configure_deepseek()
            print("DeepSeek 配置已保存。现在可以运行 python3 -m energy_dispatch ask")
        else:
            agent = Agent(args.db)
            if args.question is not None:
                print_answer(agent.ask(args.question), as_json=args.json)
            else:
                while True:
                    question = input("你 > ").strip()
                    if question:
                        print_answer(agent.ask(question), as_json=args.json)
        return 0
    except (EOFError, KeyboardInterrupt):
        return 0
    except (ValueError, OSError, URLError, sqlite3.Error) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
