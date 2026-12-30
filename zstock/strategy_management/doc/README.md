# strategy_management（策略层 / 第 3 层）

## 概述

`strategy_management` 是量化交易系统的**策略层**：消费因子层 raw，产出买卖信号与目标持仓，再交给执行层下单。

系统分层：

```text
第 0 层：治理与监控层
        ↓
第 1 层：数据层（data_management）
        ↓
第 2 层：研究层（factor_management）—— 因子公式 / 预计算
        ↓
第 3 层：策略层（strategy_management）  ← 当前模块
        ↓
第 4 层：执行层（order_management）
```

配置单一真实源（SSOT）：`zstock/common/config/strategy_params.json`，经 `strategy_config.resolve_runtime_config` 派生运行态；信号与执行共用同一份参数，禁止旁路硬编码。

---

## 模块与类职责

### 编排入口

| 类 / 模块 | 作用 |
|---|---|
| **StrategyPipeline** | 策略总编排：取数 → 情绪+选股漏斗 → 红黄绿账户 → 组合/风控/换手。持有 `config`（原始 JSON）与 `runtime`（执行态）。 |
| **SignalFunnelMixin** | 挂在 Pipeline 上的信号漏斗：M1→M5 共用编排（现场算因子 / 读预计算文档走同一套打分与门禁）。 |

### 领域：情绪 · 选股 · 账户

| 类 / 模块 | 作用 |
|---|---|
| **sentiment** | 市场情绪：由市场因子算红/黄/绿、仓位缩放；`detect_style` 判动量/反转/中性。 |
| **selection** | 截面选股：板块打分(M2)、龙头打分(M3)、合力门禁(M4)、最终加权合成(M5)。 |
| **market_book** | 工具函数：读指数收盘、均线、波动率分位、小额漂移判断。没有跨日状态机。 |

### 组合执行

进攻日的股票权重分配和风控上限不是独立的"组合优化器/风控器"类，而是一组共用纯函数，直接嵌在 `StrategyPipeline` 的执行路径和 `sleeve_combine` 里（历史上确实存在过 `PortfolioOptimizer`/`RiskManager` 两个类，但它们从未被这条路径实际调用，是完全独立、重复的死代码，已删除）：

| 类 / 模块 | 作用 |
|---|---|
| **sleeve_combine** | 纯函数：股票先放、行业 ETF 每只 20% × 最低波动/自身波动、同行业股票 + ETF 合计不超过 20%，两者一起乘“灯 × 波动”，剩下全部给低波，合计为 1。 |
| **rank_hold**（`strategy_section`） | 当天候选裁剪（按名次、同板块限额）、新买要连续入选满确认天数才买、已持仓优先保留、权重按名额均分并按单股上限封顶；个股的移动止盈判断（买入以来最高收盘回撤到位就卖）也在这里。 |
| **TurnoverController** | 只估算换手成本：佣金、印花税、滑点。不改变目标仓。 |
| **退出规则**（`pipeline.py` 与 `rank_hold`） | 按收盘价判断止损和移动止盈，下一交易日卖出；没卖掉就一直保留卖出标记，直到持仓清空。盘中逻辑全部在 web 层。 |

### 信号契约与宇宙

| 类 / 模块 | 作用 |
|---|---|
| **schema**（`strategy_section`） | 信号 DataFrame 列约定、空表、候选去重与结果转表。 |
| **universe**（`strategy_section`） | 按日构建测评/隔夜宇宙：`full` / `prefilter` / `funnel`（漏斗按日算 M3，与实盘一致）。 |

### 脚本（回测 / 网格 / 隔夜）

| 类 / 模块 | 作用 |
|---|---|
| **Backtester** | 日频再平衡回测：拉 OHLCV、调 Pipeline、记账净值与换手。 |
| **BacktestResult** | 回测结果：净值曲线、回撤、成交、持仓日志、指标与导出。 |
| **RealGridSearchOptimizer** | 预计算路径上的参数网格搜索，整包 `strategy_params` 派生，无旁路 runtime。 |
| **overnight_backtest** | 隔夜批跑：预检、备份参数、多区间回测/敏感度/网格、报告。 |
| **run_style_detector** | 单独跑风格检测，便于诊断。 |

---

## 完整策略流程

### 1. 总览（单日）

```mermaid
flowchart TB
    A[交易日开始] --> B[加载配置<br/>strategy_params → runtime]
    B --> C{信号来源}
    C -->|现场| D[拉主板宇宙 / OHLCV / 资金流]
    C -->|预计算| E[读 Mongo 因子截面]
    D --> F[信号漏斗 M1→M5]
    E --> F
    F --> G[信号表 signals_df]
    A --> L[灯色 × 波动<br/>风险仓系数]
    G --> I[股票：选标的]
    A --> M[行业 ETF：选标的]
    A --> N[低波：选标的]
    I --> O[sleeve_combine 合成 100%]
    M --> O
    N --> O
    L --> O
    O --> P[回测记账 / 或交给执行层下单]
```

> **信号灯**：M1 只算一次，开仓和仓位缩放都读这盏灯。风格（动量/反转/中性）不是灯。


### 2. 信号漏斗（M1 → M5）

现场与预计算共用同一套打分；仅 raw 来源不同。

```mermaid
flowchart TB
    S0[入口：trade_date + 宇宙] --> M1

    subgraph M1[M1 市场情绪]
        M1A[收盘相对 120 日均线] --> M1D[灯色 + 仓位缩放因子]
    end

    M1D --> ST[风格检测<br/>动量 / 反转 / 中性]
    ST --> U{宇宙模式}
    U -->|full| U1[全量候选]
    U -->|prefilter / funnel| U2[主板·非ST·黑名单等过滤]

    U1 --> M2
    U2 --> M2

    subgraph M2[M2 板块层]
        M2A[板块因子 raw] --> M2B[按风格画像打分]
        M2B --> M2C[取 Top 板块]
    end

    M2C --> M3

    subgraph M3[M3 龙头层]
        M3A[各板块内个股因子] --> M3B[龙头打分]
        M3B --> M3C[每板块 Top N 候选]
        M3C --> M3D{有候选?}
        M3D -->|否| M3X[提前退出 no_candidates]
        M3D -->|是| M3E[候选去重]
    end

    M3E --> M4

    subgraph M4[M4 合力门禁]
        M4A[合力 / 资金流文档] --> M4B{过流入流出门槛?}
        M4B -->|缺文档| M4W[空文档 + 告警<br/>不静默丢票]
        M4B -->|未过| M4D[剔除]
        M4B -->|通过| M4E[保留]
        M4W --> M4E
    end

    M4E --> M5

    subgraph M5[M5 最终合成]
        M5A[板块分 + 龙头分 + 合力分<br/>按风格权重加权] --> M5B[排序 ranked_all]
        M5B --> M5C[按 regime 取 top_k<br/>写入买入信号]
    end

    M5C --> OUT[信号表 DataFrame]
    M3X --> OUT0[空表 + 退出原因]
```

### 3. 仓位：灯 × 波动

外层只有一个数：**风险仓系数 = 灯 × 波动**，同时乘在股票和行业 ETF 上，剩下的给低波。

| 灯（沪深 300 收盘 / MA120 − 1） | 系数 | 股票 |
|---|---|---|
| 绿：> 0 | 1 | 可以新开 |
| 黄：−3% ~ 0 | `yellow_risk_scale`（0.5） | 不新开，留下的照样乘系数 |
| 红：≤ −3% | 0 | 清仓 |

波动系数由 `volatility_brake` 按 20 日年化波动率的一年分位给出：1.0 / 0.8 / 0.5，连续 5 天确认才换档。缺波动数据时按高波档处理并报错误日志。

### 4. 单日执行

```mermaid
flowchart LR
    SIG[信号表] --> PICK[股票选标的<br/>连续入选满天数才新买]
    STOP[收盘止损 / 移动止盈] --> PICK
    PICK --> COMB
    ETF[行业 ETF 轮动<br/>同行业合计 ≤ 20%] --> COMB
    LOW[低波：国债 / 政金债 / 黄金] --> COMB
    COMB[股票 + ETF 一起乘 灯 × 波动<br/>剩余给低波] --> BAND{只是小额漂移?}
    BAND -->|是| KEEP[不调仓]
    BAND -->|否，或灯 / 波动档变了| OUT[新目标仓<br/>T 日收盘出信号，T+1 开盘成交]
```

### 5. 回测日循环（Backtester）

每个交易日用当日价更新净值；到再平衡日或灯色变化时，调用 `execute_full_pipeline` 得到目标仓，再扣佣金、印花税和滑点。低波标的免佣，但滑点照收。

### 6. 配置流（SSOT，无双轨）

```mermaid
flowchart LR
    JSON[strategy_params.json] --> LOAD[load_strategy_params]
    LOAD --> PIPE_CFG[StrategyPipeline.config]
    PIPE_CFG --> RT[build_runtime_config<br/>→ pipeline.runtime]
    JSON --> RES[resolve_runtime_config]
    RES --> BT[Backtester / 隔夜 / 网格]
    BT -->|config=| EXEC[execute_full_pipeline<br/>与 self.config 同源]
    RT --> EXEC
```

---

## 关键文件索引

| 路径 | 说明 |
|---|---|
| `pipeline.py` | StrategyPipeline：总编排；三个 sleeve 最终合成也在这里 |
| `sentiment.py` | 情绪红黄绿与风格判定 |
| `market_book.py` | 指数收盘、均线、波动率、小额漂移判断等工具函数 |
| `sleeve_combine.py` | 三 sleeve（股票 / 行业 ETF / 低波）合成目标仓的纯函数集合 |
| `strategy_etf/rotation.py` | 行业 ETF 轮动 sleeve（动量/相对强度/波动/均线位置这几个原始值来自 `factor_management.factors_etf`，本文件只做排名/缓冲/反波动加权） |
| `strategy_low/allocation.py` | 低波（国债 / 政金债 / 黄金 / 银行）sleeve（双均线趋势确认这个原始值来自 `factor_management.factors_low`，本文件只做选哪个标的、配多少权重） |
| `strategy_section/turnover_controller.py` | 换手成本估算 |
| `live_target.py` | 实盘当日目标仓的落盘/续读（买入确认天数、黄金冷却跨进程保留） |
| `strategy_section/funnel.py` | 信号漏斗 M1→M5 共用编排 |
| `strategy_section/selection.py` | 板块 / 龙头 / 合力门禁 / 最终合成打分 |
| `strategy_section/rank_hold.py` | 排名选股的候选裁剪、权重分配、移动止盈判断 |
| `strategy_section/schema.py` | 信号表列约定、空表、候选去重 |
| `strategy_section/universe.py` | 按日构建测评/隔夜宇宙 |
| `script/backtester.py` | 回测器 |
| `script/grid_search_real.py` | 预计算路径上的参数网格搜索 |
| `script/overnight_backtest.py` | 隔夜批跑：预检 / 备份 / 多区间回测 / 敏感度 / 网格 / 报告 |
| `script/run_style_detector.py` | 单独跑风格检测 |
| `script/run_night_backtests.py` | 过夜对照回测，`--suite book\|night\|xs_bull` 选择跑哪一组（原本是三个几乎同构的脚本，只有实验列表不同，已合并） |
| ~~`script/intraday_backtest.py` / `intraday_grid.py`~~ | 2026-12-16 迁至 `web/backend/job_scripts/`：日内逻辑全部归 web 层，zstock 不再做日内风控 |
| `script/analyze_holdings_vs_benchmark.py` / `rankic_live_fields.py` / `run_cross_section_dd.py` | 只读诊断 / 参数探索脚本，不进生产流水线，结果落在 `script/output/` 下 |
| ~~`script/run_opt_search.py`~~ | 2026-12-12 删除：全部 8 组实验都用了 `stock_sleeve_lock`/`drawdown_brake`/`yellow_same_rank`，这三个机制已经整段删除（代码不读、配置里也没有这几个键），每组跑出来都和 baseline 完全一样，不是在真的测方案——不是降低优先级，是确认过的死脚本。|

因子公式与预计算落库在 `factor_management`；本包**只消费 raw**，不重复定义因子。
