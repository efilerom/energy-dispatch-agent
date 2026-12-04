# Energy Dispatch Agent · 园区能源调度智能体

用自然语言安排次日用电计划，收到企业活动、光伏预报或设备变更后，自动调整剩余时段的储能与充电计划。运营人员可以逐次查看工具调用、候选方案、约束校验和日终账单。

![三个事件的日结回放，展示调整前后的购电曲线、峰值与车辆缺电量](docs/demo/dispatch.gif)

## 打开演示

[下载单文件交互回放](https://github.com/efilerom/energy-dispatch-agent/raw/refs/heads/main/docs/demo/index.html)，在浏览器中打开即可体验。也可以在克隆或解压仓库后双击 **`docs/demo/index.html`**，或在项目根目录运行下方命令。页面可离线使用，无需安装求解器或配置模型密钥。

```bash
python3 -m energy_dispatch demo
```

先选 **临时办公活动**。18:00 收到 10 人活动通知，在本例中换算为 1.2 kW 额外负荷。展开两次 `try_dispatch` 可看到首个候选未通过压力检验，增加预留后第二个候选通过。再查看改动时段和逐小时账单。页面也能切换到车辆提前离场、同一天两次光伏预报修订。三个场景均由模拟来源和模拟模型响应驱动，采用实际求解器计算的计划与日终结算。

## 规程 RAG 与双 Agent

办公活动触发后，规程 Agent 按站点和当时已发布的版本检索制度，确认适用条款及生效时段。调度 Agent 接收结构化约束，调用既有求解器，交接记录随调度一起写入账本。打开 [规程回放页面](docs/demo/policy.html)，可查看 70% SOC 条款与重排结果，也可切换到两条有效规程互相冲突的场景。

```bash
python3 -m energy_dispatch policy-db
python3 -m energy_dispatch policy-search Building_1 2022-08-03 18 '晚间活动 备用 SOC'
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 python3 -m experiments.policy_replay
```

前两条命令只需要 Python 和 SQLite FTS5。最后一条使用下方安装步骤准备的 CityLearn 和 EMHASS 环境，可生成三种架构的对照、可展开的工具调用与逐时结算。六个用例中，单 Agent + RAG 和双 Agent + RAG 的决定均为 6/6，原单 Agent 为 2/6。实验采用模拟规程与模型响应，执行实际检索与求解。[详细设计、数据和验收](docs/policy-upgrade.md)

## 能体验什么

| 入口 | 业务操作 | 可核对的结果 |
| --- | --- | --- |
| 自然语言对话 | 生成次日光储充计划，第二轮仅修改购电上限 | 工具参数继承、峰值变化和车辆服务约束 |
| 事件监听 | 读取日历、辐照预报和设备状态，按需要试算、采用、保留或转人工复核 | 每轮工具输入输出、计划版本、冻结的已执行时段 |
| 人工复核 | 工作人员确认新离场时间或临时备用电量，继续处理待复核事件 | 原事件与修订记录、重新校验后的方案 |
| 节费结算 | 逐小时按相同电价回放，对可比日期汇总费用 | 购电峰值、车辆缺电、备用违约、每日及累计净节费 |
| 空调仿真 | 比较单区预冷与联合调度，并在 BOPTEST 五区办公室检验制冷策略 | 分区温度、舒适约束和电量费 |

### 调度 Agent 如何做决定

日前计划由 EMHASS 生成。收到新事件后，Agent 读取当时可获得的数据，选择工具并比较候选。Python 程序用 SciPy/HiGHS 求解剩余时段、检查设备边界与服务约束。被采用的方案写入仿真账本，日终以同一份负荷、光伏和电价结算。

```mermaid
flowchart TD
  A[日历、天气、设备通知] --> B[Agent 读取状态与计划]
  B --> C[试算候选方案]
  C --> D{检查服务、备用与购电约束}
  D -->|调整预留| C
  D -->|达标| E[采用候选或保留原计划]
  D -->|需要业务决定| F[工作人员修订约束]
  F --> B
  E --> G[逐时账单与日终结算]
```

## 仿真结果

| 实验与基线 | 结果 |
| --- | --- |
| 30 天日前联合排程，对比车辆到站即充、电池独立优化 | 同等车辆服务下，购电电量费从 **295.25 降到 250.72**，少 **44.53（15.08%）**。联合方案在实测曲线回放中有 12 天曾超出 6 kW 目标。 |
| 三天事件回放，对比原始日前计划 | 活动日峰值从 **7.26 降至 5.95 kW**，电量费持平。提前离场日车辆缺电从 **6 降至 0 kWh**。两天同等服务的可比日合计多花 **0.23 USD**。 |
| 分别施加车辆提前离场和临时备用要求的 30 天滚动回放 | 提前离场场景，充电达标从 **0/30 天提高到 30/30 天**。临时备用场景，低于要求的时长从 **37 小时降到 0 小时**。 |

计费仅包含购电电量费。CityLearn 的 Building_1 提供建筑历史曲线，车辆、活动及储能约束为模拟输入。各实验独立设置基线与工况，月度节费与事件响应收益分别统计。[30 天逐日明细](docs/demo/monthly-savings.csv) · [实验配置与验收记录](PROJECT_PLAN.md)

## 重新求解与启动对话

在 Linux、Python 3.10+ 和 uv 环境中运行以下命令。首次复算会下载固定版本的 CityLearn 数据和独立的 EMHASS 环境，生成新的日前批次、三个场景的事件日志、账单和交互页面。终端会打印新页面的位置。

```bash
bash scripts/replay-demo.sh
```

使用自己的模型配置可进入实际工具调用对话。连续对话可先说「给我生成 2022-08-02 的光储充计划，车辆 16 点到、23 点离场，需充 6 kWh、固定功率 3 kW，最低 SOC 50%，购电上限 12 kW」，再说「把购电上限改成 6 kW，其他条件照旧」。

```bash
python3 -m energy_dispatch configure
python3 -m energy_dispatch ask
```

[完整运行手册](docs/usage.md) · [对话工具](energy_dispatch/agent.py) · [事件处理与账本](energy_dispatch/auto_events.py) · [集成测试](tests/)

## 数据与开源组件

项目实现 Agent 工具调用、状态管理、事件重排、校验和费用回放。建筑数据来自 [CityLearn](https://github.com/citylearn-project/CityLearn/tree/6f653334bd3a4826f01eca3ff0eabd767d95a05d/data/datasets/citylearn_challenge_2022_phase_1)，日前优化使用 [EMHASS 0.18.11](https://github.com/davidusb-geek/emhass/tree/v0.18.11)，五区热工实验使用 [BOPTEST v0.9.0](https://github.com/ibpsa/project1-boptest/tree/v0.9.0)。运行手册列有版本、获取方式与复算参数。
