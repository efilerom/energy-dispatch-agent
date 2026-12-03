"""Connect CityLearn queries and dispatch planning to an OpenAI-compatible model."""

import json
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .data import FIRST_FULL_DAY, LAST_FULL_DAY, summarize_day
from .dispatch import FIRST_TARGET_DAY, compare_dispatch_plans, render_dispatch
from .hvac_dispatch import compare_hvac_dispatch, render_hvac_dispatch
from .model_config import model_settings
from .rolling import render_intraday, render_replay_state, replay_intraday, replay_state
from .savings import BASELINES, render_savings, report_savings

TOOL_NAME = "query_replay_days"
DISPATCH_TOOL_NAME = "compare_dispatch_plans"
SAVINGS_TOOL_NAME = "report_savings"
ROLLING_TOOL_NAME = "replay_intraday"
REPLAY_STATE_TOOL_NAME = "get_replay_state"
HVAC_TOOL_NAME = "compare_hvac_dispatch"
TOOLS = [{
    "type": "function",
    "function": {
        "name": TOOL_NAME,
        "description": "查询一个完整回放日的负荷、峰值、光伏和无电池购电费用，或比较两个回放日。",
        "parameters": {
            "type": "object",
            "properties": {
                "replay_dates": {
                    "type": "array",
                    "description": "一或两个互不相同的 YYYY-MM-DD 回放日期，按用户给出的顺序。",
                    "items": {"type": "string"},
                },
            },
            "required": ["replay_dates"],
            "additionalProperties": False,
        },
    },
}, {
    "type": "function",
    "function": {
        "name": DISPATCH_TOOL_NAME,
        "description": "为目标回放日生成并比较 24 小时方案。可输入单车任务和购电上限做光储充联合排程。"
        "首次指定目标日及最低 SOC。有成功方案后只传用户要求修改的字段，沿用其余参数。",
        "parameters": {
            "type": "object",
            "properties": {
                "target_date": {
                    "type": "string",
                    "description": "实际要排程的回放目标日，YYYY-MM-DD。若用户给的是回放锚点和明天，则传次日。",
                },
                "minimum_soc_pct": {
                    "type": "number",
                    "description": "电池的最低 SOC 百分数，例如 50% 传 50。",
                },
                "ev": {
                    "type": ["object", "null"],
                    "description": "车辆的完整固定功率充电任务。省略沿用前次任务，null 清除任务。",
                    "properties": {
                        "arrival_hour": {"type": "integer", "description": "当地回放时间到站整点，0 至 23。"},
                        "departure_hour": {"type": "integer", "description": "当地回放时间离场整点，24 为当天结束。"},
                        "energy_kwh": {"type": "number", "description": "离场前所需充电电量（kWh）。"},
                        "power_kw": {"type": "number", "description": "固定充电功率（kW）。"},
                    },
                    "required": ["arrival_hour", "departure_hour", "energy_kwh", "power_kw"],
                    "additionalProperties": False,
                },
                "import_limit_kw": {
                    "type": "number",
                    "description": "联合排程购电功率上限（kW），大于 0 且最多 12。",
                },
            },
            "additionalProperties": False,
        },
    },
}, {
    "type": "function",
    "function": {
        "name": SAVINGS_TOOL_NAME,
        "description": "汇总已保存的光储充方案的回放购电费用，生成每日和累计节费图表与 CSV。",
        "parameters": {
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "首个目标回放日（含），YYYY-MM-DD。"},
                "end_date": {"type": "string", "description": "最后目标回放日（含），YYYY-MM-DD。"},
                "baseline": {"type": "string", "enum": list(BASELINES),
                             "description": "默认 battery_only 为车辆到站即充、仅优化电池。"
                             "immediate_charge 为车辆到站即充、停用电池。"},
                "replay_id": {"type": "string", "description": "用户提供的回放批次编号。默认优先读取每日方案，其次使用覆盖完整区间的最新批次。"},
            },
            "required": ["start_date", "end_date"],
            "additionalProperties": False,
        },
    },
}, {
    "type": "function",
    "function": {
        "name": ROLLING_TOOL_NAME,
        "description": "沿已有光储充回放批次验证日内自动重排，比较固定日前方案与滚动方案。",
        "parameters": {
            "type": "object",
            "properties": {
                "replay_id": {"type": "string", "description": "已有批次编号。演示 30 天批次为 replay-qi6l1725。"},
                "target_date": {"type": "string", "description": "仅仿真该日期，省略则仿真批次所有日期。"},
                "margin_kw": {"type": "number", "description": "可选购电预留功率，单位 kW，默认 0.35。"},
                "events": {
                    "type": "array",
                    "description": "可省略。每个事件须为下列三类之一，仅填写该类型对应字段，均为回放整点。",
                    "items": {
                        "type": "object",
                        "properties": {
                            "type": {"type": "string", "enum": ["early_departure", "soc_reserve", "pv_drop"],
                                     "description": "early_departure 只用 announced_hour 和 departure_hour。"
                                     "soc_reserve 只用 announced_hour、start_hour、end_hour、minimum_soc_pct。"
                                     "pv_drop 只用 start_hour、end_hour、fraction。"},
                            "announced_hour": {"type": "integer", "description": "事件通知时刻。"},
                            "departure_hour": {"type": "integer", "description": "提前后的车辆离场时刻。"},
                            "start_hour": {"type": "integer", "description": "事件开始时刻。"},
                            "end_hour": {"type": "integer", "description": "事件结束时刻，不含该小时。"},
                            "minimum_soc_pct": {"type": "number", "description": "时段末最低 SOC，百分数。"},
                            "fraction": {"type": "number", "description": "光伏剩余比例，下降 60% 时传 0.4。"},
                        },
                        "required": ["type"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["replay_id"],
            "additionalProperties": False,
        },
    },
}, {
    "type": "function",
    "function": {
        "name": REPLAY_STATE_TOOL_NAME,
        "description": "从已完成的滚动仿真查询某小时的记录，包括 SOC、车况和购电功率。",
        "parameters": {
            "type": "object",
            "properties": {
                "rolling_id": {"type": "string", "description": "滚动回放返回的 rolling-… 编号。"},
                "target_date": {"type": "string", "description": "回放目标日，YYYY-MM-DD。"},
                "hour": {"type": "integer", "description": "回放时段起点，0–23。"},
            },
            "required": ["rolling_id", "target_date", "hour"],
            "additionalProperties": False,
        },
    },
}, {
    "type": "function",
    "function": {
        "name": HVAC_TOOL_NAME,
        "description": "用已有光储充回放比较合成办公室的恒温、独立预冷和空调与电池、充电桩联合滚动排程。",
        "parameters": {
            "type": "object",
            "properties": {
                "replay_id": {"type": "string", "description": "已有联合回放批次编号，演示批次为 replay-qi6l1725。"},
                "target_date": {"type": "string", "description": "仅仿真该日期，省略则仿真批次所有日期。"},
                "margin_kw": {"type": "number", "description": "可选购电预留功率，单位 kW，默认 0.35。"},
                "ev_departure_hour": {"type": "integer", "description": "可选的已知车辆离场整点，从当天开始就生效。"},
            },
            "required": ["replay_id"],
            "additionalProperties": False,
        },
    },
}]
SYSTEM = f"""你是能管人员的历史能耗查询和储能排程助手，用中文对话。
完整回放日期为 {FIRST_FULL_DAY} 至 {LAST_FULL_DAY}，回放日期独立于真实日期。
用户给出清楚的一个或两个回放日期并查询负荷、峰值、光伏、账单或两天比较时，
调用 query_replay_days。日期可由上文或唯一的回放月份及日确定。
“第一天”指首个完整回放日。没有明确回放锚点时，遇到今天、昨天、明天要先询问日期。
日期、范围或峰值指标有歧义且会影响查询时，先提出一个简短澄清问题。
需要日前储能计划、费用比较或重新求解已有方案时，调用 compare_dispatch_plans。
可排程的目标日为 {FIRST_TARGET_DAY} 至 {LAST_FULL_DAY}。以 2022-08-01 为回放日期预测明天时，
目标日是 2022-08-02。首次调用需要明确目标日和最低 SOC 百分比，缺少时先询问。
用户说「应急电量」时，按最低 SOC 理解。修改已有成功方案时只传用户修改的字段。
例如「最低 SOC 提到 70%，其余照旧」只传 {{"minimum_soc_pct": 70}}。上一轮失败时以最近的成功方案为准。
储能方案用昨日同小时负荷及光伏作预测，目标日电价假定可知。联合排程还支持单车的到站整点、离场整点、
充电需求、固定功率和购电上限。在首次添加或修改车辆任务时传完整 ev，缺少必要字段时先询问。
用户要求汇总一个范围的节费或绘图时，调用 report_savings。它只读取已保存的回放，金额是估算值。
用户要求日内滚动回放、验证提前离场、模拟光伏降幅或临时备用 SOC 时，调用 replay_intraday。
日内事件采用模拟回放，先明确所选日期和事件时刻，日期可沿用上文。用户查询某时段仿真状态时，
调用 get_replay_state，可从上文取得 rolling_id。仿真数据不能当成现场状态。
用户要验证办公空调预冷与光储充联合排程、比较室温和购电峰值时，调用 compare_hvac_dispatch。
它对合成单区办公场景做回放，车辆离场变更若有提供则从规划开始可知，不能模拟临时通知。
遇到无法支持的约束或超出范围的请求，说明当前能力。不要编造分析结果或工具调用。
"""


def complete(messages: list[dict], *, tools=TOOLS) -> dict:
    model, base_url, key = model_settings()
    is_deepseek = urlsplit(base_url).hostname == "api.deepseek.com"
    payload = {
        "model": model, "messages": messages, "tools": tools, "tool_choice": "auto",
    }
    if is_deepseek:
        # The conversation history does not carry DeepSeek's reasoning_content.
        payload["thinking"] = {"type": "disabled"}
    request = Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
    )
    try:
        with urlopen(request, timeout=60) as response:
            return json.load(response)["choices"][0]["message"]
    except HTTPError as exc:
        raise ValueError(f"模型 API 返回 HTTP {exc.code}，请核对模型与服务端配置") from None
    except (URLError, TimeoutError):
        raise ValueError("无法连接模型 API，请核对网络与服务端地址") from None
    except (IndexError, KeyError, TypeError, json.JSONDecodeError):
        raise ValueError("模型 API 返回的消息结构不受支持") from None


def query_replay_days(database: Path, arguments: dict) -> dict:
    if not isinstance(arguments, dict) or arguments.keys() != {"replay_dates"}:
        raise ValueError("查询工具需要 replay_dates 参数")
    dates = arguments["replay_dates"]
    if (
        not isinstance(dates, list)
        or not 1 <= len(dates) <= 2
        or any(not isinstance(day, str) for day in dates)
        or len(set(dates)) != len(dates)
    ):
        raise ValueError("请提供一或两个互不相同的完整回放日期")
    days = [summarize_day(database, day) for day in dates]
    result = {"days": days}
    if len(days) == 2:
        compared_fields = {
            "load_kwh": 4, "pv_kwh": 4, "load_peak_kw": 4,
            "grid_import_kwh": 4, "grid_import_peak_kw": 4, "grid_cost": 6,
        }
        result["second_minus_first"] = {
            field: round(days[1][field] - days[0][field], digits)
            for field, digits in compared_fields.items()
        }
    return result


def render_result(result: dict) -> str:
    lines = []
    for day in result["days"]:
        hours = "、".join(f"{hour:02d}:00" for hour in day["load_peak_hours"])
        lines.append(
            f"回放日期 {day['replay_date']}，固定负荷 {day['load_kwh']:.4f} kWh，"
            f"负荷峰值 {day['load_peak_kw']:.4f} kW（时段起点 {hours}），"
            f"光伏 {day['pv_kwh']:.4f} kWh。"
            f"无储能购电 {day['grid_import_kwh']:.4f} kWh，"
            f"购电峰值 {day['grid_import_peak_kw']:.4f} kW，"
            f"购电费用 {day['grid_cost']:.6f}（数据集货币单位）。"
        )
    if "second_minus_first" in result:
        change = result["second_minus_first"]
        lines.append(
            f"第二天减第一天，固定负荷 {change['load_kwh']:+.4f} kWh，"
            f"负荷峰值 {change['load_peak_kw']:+.4f} kW，"
            f"光伏 {change['pv_kwh']:+.4f} kWh，"
            f"购电量 {change['grid_import_kwh']:+.4f} kWh，"
            f"购电峰值 {change['grid_import_peak_kw']:+.4f} kW，"
            f"费用 {change['grid_cost']:+.6f}（数据集货币单位）。"
        )
    return "\n".join(lines)


class Agent:
    def __init__(self, database: Path):
        self.database = database
        self.messages = [{"role": "system", "content": SYSTEM}]
        self.dispatch_result: dict | None = None

    def ask(self, question: str) -> dict:
        messages = [*self.messages, {"role": "user", "content": question}]
        response = complete(messages)
        calls = response.get("tool_calls") or []
        trace = []
        answers = []
        if calls:
            messages.append({
                "role": "assistant", "content": response.get("content"), "tool_calls": calls,
            })
            for call in calls:
                function = call["function"]
                name = function["name"]
                arguments = function["arguments"]
                try:
                    arguments = json.loads(arguments)
                    if name == TOOL_NAME:
                        output = query_replay_days(self.database, arguments)
                        answers.append(render_result(output))
                    elif name == DISPATCH_TOOL_NAME:
                        output = compare_dispatch_plans(self.database, arguments, self.dispatch_result)
                        answers.append(render_dispatch(output))
                        self.dispatch_result = output
                    elif name == SAVINGS_TOOL_NAME:
                        output = report_savings(arguments)
                        answers.append(render_savings(output))
                    elif name == ROLLING_TOOL_NAME:
                        output = replay_intraday(arguments)
                        answers.append(render_intraday(output))
                    elif name == REPLAY_STATE_TOOL_NAME:
                        output = replay_state(arguments)
                        answers.append(render_replay_state(output))
                    elif name == HVAC_TOOL_NAME:
                        output = compare_hvac_dispatch(self.database, arguments)
                        answers.append(render_hvac_dispatch(output))
                    else:
                        raise ValueError("请求的工具不可用")
                except json.JSONDecodeError:
                    output = {"error": "工具参数无法解析，请重新说明要查询或调整的内容。"}
                    answers.append(output["error"])
                except ValueError as exc:
                    output = {"error": str(exc)}
                    answers.append(str(exc))
                trace.append({"tool": name, "arguments": arguments, "output": output})
                context = output
                if name == DISPATCH_TOOL_NAME and "scenario" in output:
                    context = {
                        "status": output["status"], "scenario": output["scenario"],
                        "policies": {
                            policy: {key: metrics[key] for key in ("forecast", "replay", "minimum_soc", "terminal_soc")}
                            for policy, metrics in output["policies"].items()
                        },
                    }
                messages.append({
                    "role": "tool", "tool_call_id": call["id"],
                    "content": json.dumps(context, ensure_ascii=False),
                })
        else:
            answers.append(response.get("content") or "请说明要查询的回放日期或要调整的储能参数。")
        answer = "\n".join(answers)
        messages.append({"role": "assistant", "content": answer})
        self.messages = messages
        return {"answer": answer, "tool_calls": trace}
