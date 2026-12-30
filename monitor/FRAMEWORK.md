# 通用投研与风控分析框架（5 层引擎 · Crypto + 股票 / ETF）

> 将原先为 Starknet 打造的深度分析与日常监控体系，抽象为覆盖 **Crypto 与全球股票/ETF** 的标准化投研与风控引擎。  
> **原则**：零依赖标准库、终端命令一键管理（无需手改 JSON）、只信一手事实、用红绿灯与红线取代情绪追涨杀跌。  
> **理论基石**：整合 Global Liquidity、Expectations Investing、REV/Monetary Gravity/DAAY、Fractional Kelly 与 Multi-Agent Bull/Bear 投研框架。

---

## 一、五层投研与风控分析栈（The 5-Layer Analysis Stack）

### Layer 1：宏观流动性阀门层（Macro Liquidity Valve）
决定整个风险资产（Crypto + 成长股）的 **Beta 天花板**：
- **核心锚点**：Fed 基准利率、Core PCE、失业率、**US2Y 两年期美债收益率**（降息领先指标）。
- **Live macro 当前字段**：`keel macro --live` 采集 SOMA / TGA / RRP 净流动性，以及 US2Y、US10Y、MOVE、DXY。Core PCE 与失业率仍来自 snapshot / 配置展示，本阶段不做 live 采集。US2Y 分类带读取 `macro.thresholds.us2y_yield_low_pct`（默认 easing `< 3.75`，tightening `>= 4.25`）。
- **日历与情绪**：NFP 非农、CPI、FOMC 决议倒计时。BTC 恐慌贪婪指数属于手工补录字段，`fetch.py` 不采集。

### Layer 2：供给、筹码与日历博弈层（Supply, Cap Table & Catalysts）
- **Crypto 维度**：
  - 机械解锁日历（`<= 3` 天预警）、硬顶/增发曲线 $S_0 + E_1/d$、质押退队、回购覆盖通胀率；
  - 链上地址**角色化**监控（`treasury` / `cex_route` / `bridge` / `cex`），过滤内部调拨误报；
  - 实体激励与安全预算压力测试。
- **股票 / ETF 维度**：
  - **财报与业绩指引日历**（`earnings_schedule`，默认提前 `<= 5` 天预警，防范事件波动）；
  - 股权稀释（SBC 股权激励占比） vs **股票回购注销率**；
  - 52 周高低区间位置（触及 52 周低点附近触发均值回归/基本面复核绿灯）。

### Layer 3：真实需求与资金流层（Real Demand & Capital Flows）
- **Crypto**：美国现货 ETF 净流、DeFi TVL、稳定币存量、协议 30d 真实费用、OI/MCap 与 8h 资金费率拥挤度。这些 `web_enrichment.metrics` 目前是手工补录字段；`fetch.py` 只采集现货、链上、GitHub 与论坛等确定性源。
- **股票 / ETF**：季度营收 YoY、毛利率趋势、Forward P/E 估值分位、管理层指引上调/下修，以及行业 ETF 资金流向。Forward P/E 与 ETF 净流同样是手工字段，不是内置采集器。

### Layer 4：一手信源验真层（First-Hand Verification）
- **Crypto**：GitHub 仓库 commit 与 `README.md` 状态表 Diff、Discourse 官方治理论坛关键词命中、Snapshot 投票。
- **股票**：Yahoo Finance 一手行情接口校验（`query1`/`query2` 自动容灾）、SEC 财报/业绩电话会核心财务指标核验。

### Layer 5：状态机与红绿灯决策层（State Machine & Signal Hygiene）
- 每日不可变 JSON 快照 + `latest.json`、`active_alerts`（`NEW` vs `ONGOING` 去重）、全部标的压缩进 1 屏中文日报，未触边界一律静默持有。

---

## 二、六大估值原型（3 Crypto + 3 股票/ETF）

| 大类 | 原型 (`archetype`) | 适用标的示例 | 核心定价锚点 | 重点监控指标 | 常见误区 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Crypto** | **`monetary_scarcity`** | BTC、ZEC、STRK | 硬顶、递减曲线、安全预算、筹码公平度 | 发行硬顶、国库/CEX 流向、ETF、宏观 | 高预挖下忽视国库锁仓约束 |
| **Crypto** | **`cashflow_buyback`** | NEAR、HYPE、AAVE | 协议收入 × Take Rate 回购覆盖通胀率 | 30d 毛费、回购覆盖率（50/80/100%） | 单笔费率压缩导致增量不增收 |
| **Crypto** | **`platform_ecosystem`** | ETH、SOL、SUI | 稳定币沉淀、质押净流向、生态升级 | 稳币存量、退队 ETH、Gas、升级交付 | 只看空转 TVL 忽视资金净流出 |
| **股票** | **`equity_growth`** | NVDA、TSLA、COIN | 营收增速、毛利率、Forward P/E、财报预期差 | Forward P/E、营收 YoY、财报倒计时、支撑/突破位 | 忽视估值倍数的利率敏感性（US2Y） |
| **股票** | **`equity_value_dividend`** | 0700.HK、AAPL、MSFT | 自由现金流收益率、回购 + 分红总回报 | FCF Yield、PE_TTM、股息率、52W 低位区间 | 把衰退型“低 PE”误当成价值陷阱反转 |
| **股票** | **`equity_etf_macro`** | SPY、QQQ、TLT、GLD | 宏观利率、资金净申购、指数波动与趋势位 | 日净流、US2Y 锚、支撑/突破关键位 | 用个股 PE 逻辑套用到宏观工具 ETF |

---

## 三、终端命令行一键管理（`keel` / `./monitor/keel`，无需手改 JSON）

所有新增、修改、开关与巡检均可直接在终端完成（支持实时联网校验标的代码与名称）：

```bash
# 1. 免建档秒查实时行情与 52W 区间（自动识别股票/Crypto）
keel quote NVDA 0700.HK SOL

# 2. 查看当前全部资产配置（支持 --class / --archetype / --enabled-only 过滤）
keel list

# 3. 交互式向导（先联网展示现价与 52W 区间，再提示填写支撑/突破位）
keel add

# 4. 命令行一键新增美股 / 港股 / 大盘 ETF（自动校验 Yahoo Finance）
keel add equity NVDA --archetype equity_growth --support 125 --breakout 160 --earnings 2027-02-26
keel add equity 0700.HK --archetype equity_value_dividend --support 320 --breakout 400
keel add equity SPY --archetype equity_etf_macro --support 700 --breakout 760

# 5. 命令行一键新增 Crypto（自动校验 Binance 交易对，失败不污染批请求）
keel add crypto SOL --archetype platform_ecosystem --support 90 --breakout 140
keel enable zec   # 开启预置示例

# 6. 修改或移除参数（支持删除旧财报日/钱包/GitHub，或用 $EDITOR 编辑并自动校验 JSON）
keel set nvda --support 130 --earnings 2027-05-27 --rm-earnings 2027-02-26
keel set strk --add-wallet 0x123400000000000000000000000000000000abcd:NewSafe:treasury
keel edit nvda

# 7. 投研终端高频只读命令（支持空格/逗号多标的、距离阈值 %、可读红绿灯、宏观与催化剂日历）
keel check
keel check strk nvda 0700_hk
keel macro
keel cal --days 45
keel alerts --live
keel report

# 8. 停用或删除
keel disable nvda
keel remove nvda --force
```

---

## 四、`Keel` 个人迷你多策略基金工作台（PostgreSQL · 宏观流动性 · 估值 · 多空辩论）

`Keel` 在零外部 Python 依赖下引入本地 PostgreSQL 账本（配置于 `KEEL_DATABASE_URL`，默认 `postgresql:///keel`），严格隔离真实仓位隐私（真实数量/成本仅存于库内，日报只展示权重 %）。

```bash
# 1. 初始化与查看 PostgreSQL 账本（6 张核心表：positions/trades/thesis_notes/macro_snapshots/metric_history/debates）
keel db init && keel db status

# 2. 隐私安全的交易记账与实时持仓 / 再平衡 / 护栏检查（单山寨<=25%，单股票<=20%，核心+现金>=30%）
keel trade deposit 50000 --note "Initial USD"
keel trade buy strk --qty 20000 --price 0.045 --target-weight 10
keel portfolio --rebalance
keel portfolio --weights-only

# 3. 宏观净流动性监测（NY Fed SOMA - Treasury TGA - ON RRP + MOVE/DXY/US2Y + Regime 自动判定）
keel macro --live --save
keel history macro --days 30

# 4. 估值与仓位计算器（SEC EDGAR XBRL 反向 DCF 需设置 KEEL_SEC_USER_AGENT；另含 DAAY、回购覆盖、1/4 Kelly、跨资产比率）
export KEEL_SEC_USER_AGENT="Example Research research@example.com"
keel calc rdcf NVDA
keel calc daay strk --fdv 400000000 --annual-fees 2000000 --take-rate 0.5 --annual-emissions 24000000
keel calc buyback near --daily-fees 20000,50000,100000,250000 --take-rate 0.5 --daily-emissions 120000
keel calc kelly strk --win-prob 0.55 --upside 2.5 --downside 0.4
keel ratio eth/btc

# 5. 投研论点、研究简报（Context Vault）、混合模式 Bull vs Bear 对抗辩论、实时面板
keel thesis set strk --summary "硬顶+AuxPoW+3月解锁归零" --invalidation "硬顶>150B或主网跳票"
keel note strk "Snapshot governance poll active"
keel brief strk
keel debate strk --focus "评估硬顶确定前是否加仓"
keel dash --watch
# `--watch` 默认 300 秒；每次刷新都会重新拉取外部行情
```

---

## 五、Homebrew 全局安装（任意终端直接运行 `keel`）

```bash
# 本地一键打包并安装到 /opt/homebrew/bin/keel（详见 HOMEBREW.md）
./scripts/brew-install-local.sh
keel --version

# 可选：让全局 keel 直接读写本仓库的 monitor/ 配置与快照（否则默认使用 ~/.config/keel/）
export KEEL_HOME="/path/to/keel/monitor"
```
