# 建筑用能调度助手

第一阶段提供 CityLearn 数据导入、历史逐小时查询、无储能账单和自然语言查询。使用 Python 3.10+ 和标准库。

项目目标、验收标准与当前进度见 [项目方案](../PROJECT_PLAN.md)。

## 导入与核验

在项目目录运行以下命令。若 GitHub 下载受本机网络限制，可从[固定提交的数据目录](https://github.com/citylearn-project/CityLearn/tree/6f653334bd3a4826f01eca3ff0eabd767d95a05d/data/datasets/citylearn_challenge_2022_phase_1)取得 `Building_1.csv`、`pricing.csv`、`weather.csv` 和 `schema.json`，放到 `data/citylearn/` 后执行第二行。

```bash
python3 -m energy_dispatch import --download
python3 -m energy_dispatch import
python3 -m energy_dispatch day 2022-08-01
python3 -m energy_dispatch day 2022-08-01 --hourly
python3 -m unittest discover -s tests -v
```

导入检验固定提交的四份文件哈希和参与计算字段，按原始行号对齐三份 CSV，以 `(building_id, step_index)` 为主键。重新导入在单个事务里替换同一建筑的数据。两次导入均应返回 `rows = 8760`。查询使用只读连接。可以用 `python3 -m energy_dispatch --db <文件路径> ...` 指定数据库，也可以用 `import --source-dir <目录>` 指定源文件目录。

回放日历用合成日期标记。首个完整日 2022-08-01 对应 `step_index=1–24`，完整日范围至 2023-07-30。源数据用 1–24 表示小时终点，查询用 0–23 表示时段起点。首尾不足 24 小时的日期保留在库中。

| 首日核验项 | 预期结果 |
| --- | ---: |
| 固定负荷 | 38.5862 kWh |
| 光伏 | 22.8431 kWh |
| 固定负荷峰值 | 5.0085 kW |
| 购电费用 | 7.779084（数据集货币单位） |

固定负荷取 `non_shiftable_load`。光伏按 schema 的 4 kW 容量和源数据的 W/kW 换算为每小时 kWh。每小时购电量取 `max(负荷 − 光伏, 0)`，乘以当小时电价再求和。余电收益为零。峰值以一小时平均功率计。

## EMHASS 独立验证

在项目目录运行以下命令。验证脚本调用固定版本的独立 CLI，使用本地曲线，所需的 Python 3.12 和包依赖都装在 `data/emhass/runtime/`。如果已有 Python 3.12，可以跳过下载解释器，直接把 `uv venv` 的 `--python` 参数指向该解释器。[EMHASS 安装说明](https://emhass.readthedocs.io/en/stable/installation_methods.html) · [v0.18.11](https://github.com/davidusb-geek/emhass/releases/tag/v0.18.11)

```bash
export UV_PYTHON_INSTALL_DIR="$PWD/data/emhass/runtime/python"
export UV_CACHE_DIR="$PWD/data/emhass/runtime/cache"
uv python install 3.12 &&
uv venv --python 3.12 data/emhass/runtime/venv &&
uv pip install --python data/emhass/runtime/venv/bin/python 'emhass==0.18.11' &&
uv pip check --python data/emhass/runtime/venv/bin/python &&
python3 -m experiments.emhass_validation --emhass data/emhass/runtime/venv/bin/emhass
```

如果专用虚拟环境和依赖已就绪，直接运行最后一条验收命令。

每次验证生成独立的 `data/emhass/runs/validation-*/`，保存请求、配置、实际命令、日志及成功时的计划 CSV 和费用结果。EMHASS 的 MPC 入口至少需要五个时段，脚本在四时段案例后补一个空载时段，校验该时段电池待机，费用只按原四个时段核算。CityLearn 用 2022-08-01 的曲线预测 2022-08-02，目标日电价视为日前已知。两组方案均为 6.4 kWh、交流侧充放电各 3 kW、单向效率各 95%、初末 SOC 80%，仅最低 SOC 取 50% 或 70%。这些是本轮演示参数。允许低价购电充电和余电外送，外送收益为零，无需量费。回放按相同时段执行计划中的电池功率，使用目标日实际负荷和光伏重新计费。EMHASS 的输出时间戳是运行时的求解窗口，回放以 CSV 的时段顺序映射到 CityLearn 合成日期。

脚本使用本地配置和预测数组运行，自动跳过 Home Assistant 连接。脚本核对求解状态、输入曲线、功率和电量平衡、SOC 上下限与期末 SOC。EMHASS 的 CSV 只有净电池功率，充放电互斥依赖上游求解模型的二元约束。项目已用 Python 3.12.14 和 EMHASS 0.18.11 完成实测，结果见 [项目方案](../PROJECT_PLAN.md#emhass-独立验证)。

## 固定策略与优化排程回放

在项目目录运行以下命令。默认回放 Building_1 的所有 363 个可排程目标日，范围为 2022-08-02 至 2023-07-30。可用 `--start` 和 `--end` 指定连续日期。

```bash
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 python3 -m experiments.emhass_backtest --jobs 6
```

- 每天用昨日同小时的负荷和光伏、假定已公布的目标日电价，为固定策略和 EMHASS 各自生成 24 小时计划。计划生成后，再用目标日实际负荷和光伏重算购电量、费用与峰值。两种计划均按原功率执行。
- 固定策略在高峰前的低价时段充满，允许光伏和电网充电。高峰按预测净负荷放电，遇到光伏富余时可充电。高峰结束后的低价时段恢复期末 SOC，电量高于目标时用电池供负荷以回到目标。
- 对照沿用 6.4 kWh、交流侧充放电各 3 kW、单向效率各 95%，SOC 上限为 100%。每天独立从 80% 开始并回到 80%，分别设置最低 SOC 50% 和 70%。本次多日场景给两种方案统一设置 12 kW 的进出电网功率上限。只计购电电量费用，外送收益、需量费用和电池衰减费用均为零。

`data/emhass/runs/backtest-*/` 中的 `summary.json` 汇总三种策略的费用、购电量和峰值，并列出 EMHASS 较贵的日期。`daily.csv` 保存各日期和 SOC 下限的预计及回放结果。`manifest.json`、每日输入、调度计划和求解日志用于复算。停用电池作为辅助参照，优化器的增量收益按固定策略回放费用减去优化方案回放费用计算。

## 模型查询

首次使用 DeepSeek 官方 API 时，在项目目录运行 `configure`。在提示处粘贴原有 API Key 并回车，输入内容不会显示。此后每个新终端进到项目目录即可直接运行 `ask`。

```bash
python3 -m energy_dispatch configure
python3 -m energy_dispatch ask
```

密钥以明文保存在项目本地的 `data/deepseek-api-key`，文件权限为 `600`，`data/` 已在 Git 忽略规则中。更换密钥时重新运行 `configure`。默认模型为 `deepseek-flash`，程序会对 DeepSeek 官方接口关闭思考模式，以匹配多轮工具调用消息格式。[DeepSeek 工具调用文档](https://api-docs.deepseek.com/guides/tool_calls/)

临时切换模型或使用其他兼容服务时，仍可在启动终端设置 `ENERGY_MODEL` 和 `ENERGY_MODEL_API_KEY`（兼容服务也可使用 `OPENAI_API_KEY`），并用 `ENERGY_MODEL_BASE_URL` 指定 API 基地址。模型需支持 Chat Completions 工具调用。单次查询和连续对话分别用以下命令：

```bash
python3 -m energy_dispatch ask '查第一个完整回放日的用电量和固定负荷峰值'
python3 -m energy_dispatch ask
```

连续对话可先问「昨天用了多少电」，再回答「回放日期 2022-08-01」，最后追问「和后一天比较」。`ask` 默认直接显示回答文本。调试工具调用或需要程序读取输出时运行 `python3 -m energy_dispatch ask --json`，可查看 `answer` 和 `tool_calls`，包括模型选择的工具、实际参数和计算结果。Python 直接用工具结果生成数值文本，两日差值按显示精度计算。对话通过模型服务处理，包含同一会话此前的模型及工具消息。

本地测试使用真实的固定版本 CSV 和 SQLite，以模拟的模型 API 响应覆盖参数传递、日期澄清和两日比较。配置模型后运行上述自然语言查询即可验收实际模型行为。

查询工具设计参考了 HEMA 中分析 Agent 对查询与峰值工具的注册方式，项目代码独立实现。[HEMA 分析 Agent](https://github.com/humanbuildingsynergy/HEMA/blob/40d365f3c51fd9872caf96905db503e0fde0334c/agents/specialized/analysis_agent.py)

## Agent 储能排程

先导入 CityLearn SQLite、部署 EMHASS 0.18.11 并完成模型配置。在项目目录运行 `python3 -m energy_dispatch ask`，在同一个会话依次输入两条请求。

1. 以 2022-08-01 为回放日期，预测明天的用电和光伏。电池全天至少保留 50% 电量，给我一套计划，再和停用电池比较。
2. 应急电量提高到 70%，其他条件照旧。

Agent 的 `compare_dispatch_plans` 工具首轮接收 `{"target_date":"2022-08-02","minimum_soc_pct":50}`。次轮只需 `{"minimum_soc_pct":70}`，程序沿用最近成功方案的目标日和输入曲线，并重新求解。目标日期范围为 2022-08-02 至 2023-07-30。起始和期末 SOC 固定为 80%，最低 SOC 可设为 0% 至 80%。失败请求保留上一份成功方案。

对话回答展示停用电池、固定峰谷和 EMHASS 的预计及回放购电费用、购电峰值，以及 EMHASS 的充放电时段和 SOC。同日重算还给出相对上一轮的费用和峰值差。结构化结果包含 24 小时负荷和光伏曲线、目标日电价、每小时购电量、净电池功率和小时末 SOC。正功率为放电，负功率为充电，结构化 SOC 以 0 至 1 的比例表示。每次成功调用保存 `data/emhass/runs/dispatch-*/result.json`，同目录下的 `emhass/` 保存求解请求、配置、日志和 CSV。费用以数据集货币单位计。

也可以直接调用同一个排程工具及运行本地测试。排程命令只依赖本地数据库和 EMHASS，测试通过模拟模型 API 响应驱动两轮真实求解。

```bash
python3 -m energy_dispatch dispatch 2022-08-02 --minimum-soc 50
python3 -m unittest discover -s tests -v
```

## 光储充联合排程和节费图表

`dispatch` 传入 `--ev ARRIVAL DEPARTURE KWH KW` 可同时调度固定功率车辆与站点电池。到站和离场使用同一回放日的整点，`24` 表示当日结束。充电需求等于固定功率乘以整数小时。用 `--import-limit` 设置购电上限，默认 12 kW。

```bash
python3 -m energy_dispatch dispatch 2022-08-02 --minimum-soc 50 --ev 16 23 6 3 --import-limit 6
python3 -m energy_dispatch replay 2022-08-02 2022-08-31 --minimum-soc 50 --ev 16 23 6 3 --import-limit 6 --jobs 4
python3 -m energy_dispatch savings 2022-08-02 2022-08-31 --replay-id replay-qi6l1725
```

第二条命令逐日复用同一个模拟车辆任务，返回本次的 `replay_id`。第三条命令中的编号是本机验收示例，复现时可替换为自己的批次编号。省略编号时，工具选取每个目标日最新成功保存的单日联合方案。如果请求区间里没有单日方案，则选用覆盖完整区间的最新回放批次。

节费为同日电价下的**基线回放购电费用减联合方案回放购电费用**。默认基线是车辆到站即充且电池独立优化，`--baseline immediate_charge` 可切换为到站即充且停用电池。缺失方案、联合排程不可行及预测阶段基线不可行或超限的日期在报告中单列。回放阶段仍按冻结的计划计算费用，并单列购电超限小时。统计口径为 CityLearn 数据集货币单位的购电电量费，不含需量费、设备折旧或外送收益。

报告保存在 `data/emhass/runs/savings-*/`。用浏览器打开 `index.html` 查看每日节费和累计净节费，`daily.csv` 保存可复算的费用、方案编号和超限小时，`summary.json` 保存总计和统计口径。配置模型后，可在 `ask` 中输入「汇总 2022-08-02 到 2022-08-31 的节费，画出每日和累计图」，Agent 会调用 `report_savings`。

升级代码后，退出已运行的 `ask` 并重新启动。在同一会话分三轮输入以下请求，可验证联合排程、参数继承和报告工具。

1. 给我生成 2022-08-02 的光储充联合方案。最低 SOC 50%，购电上限 12 kW。车辆 16:00 到站、23:00 离场，离场前需充 6 kWh，固定充电功率 3 kW。
2. 把购电上限从 12 kW 改成 6 kW，日期、车辆任务和最低 SOC 都保持原样，重新排程。
3. 查询回放批次 replay-qi6l1725 从 2022-08-02 到 2022-08-31 的节费，给出每日和累计图表。

报告工具返回图表文件路径。用浏览器打开该文件即可查看图表。

## 日内滚动仿真

`intraday` 从已完成的联合回放批次读取固定日前方案，逐小时模拟滚动重排，并保存 `summary.json`、`daily.csv` 和逐小时 `details.json`。每次重排只使用已完成时段的负荷、光伏和模拟设备状态，目标日未来的实测值用于结算。日前方案继续由 EMHASS 生成，滚动仿真复用同一虚拟环境中的 SciPy/HiGHS。

```bash
python3 -m energy_dispatch intraday replay-qi6l1725 --margin 1.5
python3 -m energy_dispatch intraday replay-qi6l1725 --date 2022-08-02 \
  --events '[{"type":"early_departure","announced_hour":17,"departure_hour":20}]'
python3 -m energy_dispatch replay-state rolling-e7lxlkli 2022-08-02 19
```

把示例中的编号换成本次生成的编号即可。运行 `ask` 后也可直接说「用 replay-qi6l1725 做 2022-08-02 的日内滚动仿真，17:00 通知车辆改为 20:00 离场」，再问「看刚才回放中 19:00 的 SOC、剩余电量和购电功率」。

| 事件 | 字段与含义 |
| --- | --- |
| `early_departure` | `announced_hour`、`departure_hour`。通知前沿用原离场时间。 |
| `pv_drop` | `start_hour`、`end_hour`、`fraction`。例如系数 0.4 表示实际光伏出力下降 60%，规划程序只能在完成该小时之后看到实测变化。 |
| `soc_reserve` | `announced_hour`、`start_hour`、`end_hour`、`minimum_soc_pct`。临时要求适用于开始时刻至结束前各小时的期末 SOC，期满自动恢复。 |

所有事件以回放整点计，批量运行时同一事件作用于所选各日。`--margin` 默认 0.35 kW，1.5 kW 是本批次测过的敏感性选项。无法同时满足目标时，仿真优先满足基础电池边界和期末 SOC，再尽量满足人工备用、车辆充电与购电目标，并逐项记录差额。购电上限是回放中检查的运行目标，固定功率计划受小时平均负荷及预测误差影响。两种策略都满足车辆电量和人工备用约束时，才把这一天计入可比费用差额。

## 办公室空调初步仿真

```bash
data/emhass/runtime/venv/bin/python -m experiments.hvac_simulation 2022-08-02 --outdoor-offset 6
```

该命令用 CityLearn 天气和电价构造室外温度整体加 6 °C 的模拟热天。对同一个合成单区办公室比较占用时段恒温和按分时电价预冷，统一初末室温、占用温度区间和制冷功率上限。结果含空调用电量、电量费、峰值和舒适度，保存在 `data/emhass/runs/hvac-*/`。五区模型的独立验收见下文。

## 办公室空调与光储充联合回放

`hvac-dispatch` 沿用一个光储充回放批次的负荷、光伏、电价和设备约束，并叠加同样的合成单区制冷模型。比较恒温、按电价独立预冷、按站点净负荷联合调度三种策略。三种策略的电池和充电桩都逐小时重排。联合策略还同时决定空调功率。目标日的室外温度曲线视为已知，目标日负荷和光伏只在完成时段后用于校正预测。比较统一每日初末室温、占用温度区间、电池和车辆要求。

```bash
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 python3 -m energy_dispatch hvac-dispatch replay-qi6l1725 --margin 1.5
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 python3 -m energy_dispatch hvac-dispatch replay-qi6l1725 --margin 1.5 --ev-departure 18
python3 -m energy_dispatch hvac-dispatch replay-qi6l1725 --date 2022-08-02 --margin 1.5 --ev-departure 18
```

`--ev-departure` 设置规划开始时就已知的离场整点，窗口须容纳批次的固定充电需求。省略该参数时沿用批次离场时刻。`--date` 用于单日核对，`--margin` 默认 0.35 kW。使用 `ask` 时可输入「用 replay-qi6l1725 验证 2022-08-02 的办公楼空调联合调度，比较恒温、独立预冷和联合排程，车辆预定 18:00 离场，购电预留 1.5 kW」。

结果保存在 `data/emhass/runs/hvac-joint-*/`。`summary.json` 提供各策略汇总和同等室温及车辆服务下的费用差，`daily.csv` 和 `hourly.csv` 可复核费用、温度、车辆电量及站点购电功率。「全部目标达标天数」还要求全天购电未超批次所设目标。费用为 CityLearn 电价下的购电电量费，超限和峰值按小时平均功率计算。购电目标可在预测冲突时放宽，回放中的预测误差也可能造成超限。

## BOPTEST 五区办公室验证

此实验在 Linux x86-64 本地直接运行 [BOPTEST v0.9.0 的五区办公室 FMU](https://github.com/ibpsa/project1-boptest/blob/v0.9.0/testcases/multizone_office_simple_air/models/wrapped.fmu)，复用项目虚拟环境的 NumPy 和 SciPy。FMPy 和旧版 Fortran 运行库可单独放在实验目录。

```bash
office_runtime=$(mktemp -d)
curl -fL https://raw.githubusercontent.com/ibpsa/project1-boptest/v0.9.0/testcases/multizone_office_simple_air/models/wrapped.fmu -o "$office_runtime/wrapped.fmu"
UV_CACHE_DIR="$office_runtime/cache" uv pip install --python data/emhass/runtime/venv/bin/python \
  --target "$office_runtime/python" --no-deps 'fmpy==0.3.29' 'lxml==6.1.3' 'attrs==26.1.0'
curl -fL https://conda.anaconda.org/conda-forge/linux-64/libgfortran4-7.5.0-h14aa051_20.tar.bz2 -o "$office_runtime/libgfortran4.tar.bz2"
tar -xjf "$office_runtime/libgfortran4.tar.bz2" -C "$office_runtime" lib/libgfortran.so.4 lib/libgfortran.so.4.0.0
PYTHONPATH="$office_runtime/python" LD_LIBRARY_PATH="$office_runtime/lib" OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
  data/emhass/runtime/venv/bin/python -m experiments.boptest_office "$office_runtime/wrapped.fmu" --jobs 5
```

脚本运行典型制冷日与峰值制冷日，使用 06:00 至 19:00 的 21–26°C 温度区间。峰值日的西区在 15:00 至 18:00 采用更严格的 24.5°C 上限，表示临时办公活动的舒适要求，保留 FMU 原有人员散热。车辆同一天 16:00 到达，典型日 23:00 离场，峰值日 18:00 离场。使用 FMU 逐区温度和暖通电功率，站点非暖通负荷、光伏容量、电池、车辆、电价及购电目标为模拟输入。每个工况的所有候选使用同一套输入。脚本使用候选 FMU 轨迹进行日前策略筛选，后续如需接入实时滚动，应使用当时可取得的观测和预测。

输出在 `data/emhass/runs/boptest-office-*/`，含策略汇总 `summary.json`、逐小时购电 CSV 和五分钟分区温度 CSV。筛选要求完成充电，并逐区核对过热、过冷和温度偏差时长，候选通过后优先减少超限电量，再按购电电量费选取。基线使用 BOPTEST 默认暖通控制，由同一个求解器安排电池和车辆。

## 自动调度 Agent

`auto-watch` 轮询本地 JSON 事件目录。收到变化后，模型读取当前计划和约束，逐轮调用试算与选择工具，工具返回后再决定下一步。模型可以换购电预留试算、采用候选、保留原计划，或交人工复核。已执行时段保持冻结，写入计划前由程序检查车辆电量、临时 SOC 和购电目标。程序还对近期两个小时分别增加 0.75 kW 负荷做压力检验。采用的方案须通过检验，且在已试过的合格候选中费用最低。

先按[模型查询](#模型查询)配置模型，准备光储充回放批次。本机验证示例使用 `replay-qi6l1725`。新安装如使用其他批次，把事件里的批次号换成该实例编号。

```bash
mkdir -p data/auto-inbox
python3 -m energy_dispatch auto-watch data/auto-inbox
```

在另一个终端投递示例事件，先写临时文件再重命名为 `.json`。使用 `--once` 可让服务处理现有队列后退出。多次投递相同编号及内容只处理一次。

```bash
cp experiments/auto_events_demo.json data/auto-inbox/demo.tmp
mv data/auto-inbox/demo.tmp data/auto-inbox/demo.json
python3 -m energy_dispatch auto-report
```

事件文件可以是一条记录或一个列表，按文件名和列表顺序处理。每条记录提供 `id`、`type`、`replay_id` 和 `target_date`。`change` 另带通知整点 `hour` 和 `changes`。所有调整从通知整点或之后生效，同一回放日按时间顺序处理。`close_day` 用来模拟 24:00 收到的日终通知，触发结算，结算后当日停止接收新变更。

| 变化类型 | 业务字段 |
| --- | --- |
| `early_departure` | `departure_hour`，提前后的离场整点。 |
| `soc_reserve` | `start_hour`、`end_hour`、`minimum_soc_pct`。适用时段的人工备用下限取较高值。 |
| `pv_drop` | `start_hour`、`end_hour`、`fraction`。表示收到的已知光伏出力预测系数。 |
| `calendar_load` | `start_hour`、`end_hour`、`extra_kw`。把活动转换为时段内的额外负荷。 |
| `tariff_change` | `start_hour`、`end_hour`、`price_per_kwh`，覆盖适用时段。 |

默认计划及结算存入 `data/auto_dispatch.sqlite3`，可用 `--ledger` 指定独立账本。服务处理事件文件后自动刷新对应的 `*-reports/` 目录。`event_log.jsonl` 含事件、逐轮工具调用、决定理由、预留、改变时段和 24 小时计划。`hourly.csv` 记录同一用电、光伏和电价下的前后购电量与费用，`daily.csv` 和 `summary.json` 汇总日期、累计净节费及购电量变化，浏览器打开 `index.html` 可看每天及累计节费图。两种计划均满足车辆与人工备用要求时计入节费，正负差额均保留。峰值或超限单独记录。结算属于历史数据和模拟事件，用于复算购电电量费。

### 企业日历、天气与设备的模拟工具

下面的命令使用本地模拟模型响应、真实求解器和 `experiments/site_sources_demo.json`。它生成本地 `site_tick` 通知，经同一监听器进入 Agent，调用来源工具，并在日终自动输出费用和工具日志。样例覆盖 2022-08-02 至 2022-08-04，需要包含这三日的光储充回放批次。

```bash
python3 -m experiments.site_sources_replay --replay-id replay-qi6l1725
```

| Agent 工具 | 数据及模拟方式 |
| --- | --- |
| `get_calendar_events` | 新发布活动的生效整点和人数。每人 0.12 kW 是活动负荷的演示假设。 |
| `get_weather_forecast` | 以 W/m² 保存基准与最新短波辐照，用二者的比值调整已有光伏预报。新发布的预报只覆盖通知后的时段。 |
| `get_device_state` | 用已执行的模拟功率回算电池 SOC 和车辆剩余电量，并读取本次设备通知。经复核采用时另外保存当前时段的模拟功率设定值。 |

`SiteSources` 定义日历、天气与设备通知的读取契约。普通 `auto-watch` 使用 `--site-sim experiments/site_sources_demo.json` 即可加载同一数据源；其模型端仍沿用原有配置。`site_tick` 只提供时间和回放上下文，格式如下。监听器会从同一份源快照提取该发布时间的变更。没有新变更的时刻写入 `no_change`，并跳过模型调用。

```json
{"id":"site-0803-18","type":"site_tick","replay_id":"replay-qi6l1725","target_date":"2022-08-03","hour":18}
```

模型取数与优化沿用本项目的整点回放。实时电表读数融合、真机命令与回执、五区日内调度和外部数据源接入仍需现场验收。结算把辐照变化视为同口径的模拟扰动应用于两种方案，台账保留费用增加。

### 工作人员修订待复核的方案

当事件日志记录 `needs_review`，工作人员可向同一事件目录投递 `review`。下面的例子将车辆离场时间确认到 23:00。替换批次和原事件编号后投递，原事件必须是该日最近一条待复核决定。复核沿用站点、既有计划和其他业务要求，重新调用模型和求解器。复核记录与原事件均可在账本中查询。

```json
{"id":"operator-01","type":"review","review_of":"pending-01","target_date":"2022-08-03","replay_id":"replay-example","hour":16,"changes":[{"type":"set_departure","departure_hour":23}]}
```

`set_reserve` 接收 `start_hour`、`end_hour` 和 `minimum_soc_pct`，可修订生效窗口内的临时备用要求，最低值受电池基础下限约束。修改离场时间须在原离场整点或之前提交。历史已执行时段、已结算日期和已处理的重复请求沿用原有保护。
