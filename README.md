# 纸面基金穿透台（Paper Fund Look-Through Desk）

两只模拟基金互持时，认购一份基金到底增加多少行业敞口？本项目把这件事做成一套
**离线、精确有理数、可审计**的穿透结算与风险核准平台：

- 每个报告期只按**实际收到的成分份额表**结算；所有比例用 `fractions.Fraction`
  精确求解，非负且每只基金的落点（具名最终资产 / 登记现金 / 封闭循环未知质量）合计为 1。
- 支持任意深度的基金互持（线性吸收方程组 + 有理高斯消元 + SCC 封闭组识别）。
- 纯内部封闭组（全部价值永久循环、无任何终端出口）被**明列成组**，其质量作为
  “无法归属质量”单独列示并沿持仓边回查传入本户的路径，**绝不摊给任何行业**。
- 风险席合并**本户直接持仓 + 当季正式行业映射 + 拟申购金额**，逐行业核准绝对
  金额上限；只有“报告齐全 + 全部价值可穿透 + 每项在上限内”才签发模拟认购号；
  退件直接给出超限行业与**导致超限的底层资产**及其金额来源。
- 两类阻断原因使用不同状态码，可区分：
  `REPORTS_INCOMPLETE`（未收齐的季报 / 递归所需凭单缺失）与
  `CLOSED_LOOP_UNATTRIBUTABLE`（齐件后查明封闭循环）；另有交接运行态
  `SIGNED_REPORT_NOT_AVAILABLE`（逐件法未签发 / 穿透席停工）。
- 报告与风险单均为**带封签指纹的不可变快照**：新季成分变化、跨账户操作、
  行业重新分类都不会改写已冻结报告或旧风险单。
- 提供三套离线接口：**发报告**（ingest/freeze/issue）、**办认购**（review/
  submit_subscription）、**回查**（order/report/batch/trace），CLI 与 Python API 同构。

## 快速运行

```bash
# 端到端情景演示（45 项断言，覆盖题设全部情节），输出同时落到 out/demo_run.log
python3 demo.py

# 单元/情景测试（22 项）
python3 -m unittest discover -s tests -v

# 命令行手工走一遍
python3 -m paperfund.cli ingest   --state /tmp/state --package data/reports_2026Q1_ten.json
python3 -m paperfund.cli accounts --state /tmp/state --file data/accounts_demo.json
python3 -m paperfund.cli freeze   --state /tmp/state --period 2026Q1
python3 -m paperfund.cli review   --state /tmp/state --account ACCT_EMPTY --fund A \
    --period 2026Q1 --amount 12 \
    --mapping data/industry_map_2026Q1.json --limits data/limits_red4.json \
    --handoff batch
python3 -m paperfund.cli order   --state /tmp/state --no SIM-20260330-0001
python3 -m paperfund.cli trace   --state /tmp/state --account ACCT_LOOP --fund W \
    --period 2026Q3 --amount 76
```

无需联网、无需安装依赖（Python ≥ 3.10 标准库）。

## 目录结构

```
paperfund/
  fracutil.py    有理数编解码、JSON 精确序列化、封签 canonical bytes
  model.py       QuarterReport/ConstituentRow/IndustryMapping/Limits/Account/
                 LookThroughResult/ClosedGroupInfo/FundReportArtifact/RiskOrder/ClosedTrace
  graph.py       Kosaraju SCC、有理高斯-若尔当消元、可达性
  engine.py      穿透引擎：吸收方程组求解、封闭组识别、未知质量传播回查
  risk.py        风险席：直接持仓+穿透敞口聚合、逐行业绝对上限、退件资产溯源
  platform.py    离线台账：收表、整批冻结、逐件签发、审单发号、持久化与回查
  present.py     中文报告/风险单/追溯渲染
  loaders.py     映射/上限/报告包 JSON 加载
  cli.py         命令行接口
data/            题设夹具：2026Q1 十只基金季报、2026Q2 变更季、2026Q3 循环案、
                 2026Q4 缺报案、Q1/Q2/Q3/Q4 当季行业映射（含 Q1 重分类 v2 对照版）、
                 两套上限、三个账户
tests/           22 个 unittest
demo.py          九幕端到端演示 + 断言 + out/demo_summary.json
out/             演示日志、摘要、各模式状态目录（可随时删除重建）
```

## 结算数学

对一个报告期，把每只基金的成分表建成带权有向图：基金→基金为递归持有边
（权重 `w_ik`），基金→具名资产/登记现金为终端边（直接权重 `d_it`）；
每行权重非负，同一只基金的全部行权重之和严格等于 1（收表时校验）。

1. 用可达性把基金分为**开放集 O**（能沿正权重边到达任一终端）与**封闭区 C**
   （到不了任何终端）。
2. 对开放集解 `(I − W_OO) X_t = d_t`（多右端、`Fraction` 高斯消元），
   `X_{i,t}` 即一元基金 i 最终落到终端 t 的比例。互持循环（如 A↔B 且各自带
   终端泄漏）由此被精确解出，无需截断路径。
3. 未知质量直接解 `(I − W_OO) u = c`，其中 `c_i` 是 O 中基金直接流入 C 的
   权重；对 C 内基金 `u_i = 1`。恒等式
   `Σ_t X_{i,t} + u_i = 1` 对每只基金强制校验。
4. 在基金图上求 SCC：若一个 SCC 既没有到终端的正权重出口，也没有到 SCC 外
   基金的出口，则它是一个**纯内部封闭组**，显式登记成员与组内持仓边
   （如 `CG01={P,Q}`，`P→Q=1, Q→P=1`）。再对每个封闭组解边界系统，得到
   任意申购基金的价值落入该组的比例 `group_trap`。
5. 回查未知质量时，对每条“从开放区进入封闭组的入口边”解出根基金价值穿越
   该边的比例，并给出代表路径与权重积；账户层金额 = 申购金额 × 该比例。

### 题设两基金例（Q1）

```
A = 1/2 蓝股 + 1/2 B；  B = 1/2 红股 + 1/2 A
令 a=A→红比例：a = 1/2 · (1/2 + 1/2 a) = 1/4 + a/4  ⇒  a = 1/3
```

引擎结果：**A → 红股 1/3、蓝股 2/3**；B → 红股 2/3、蓝股 1/3。
空户认购 12 元 A、红类上限 4（其余宽松）：红类绝对额 `12 × 1/3 = 4`，
恰等于上限（按 ≤ 核准）→ **准入，发 `SIM-20260330-0001`**；蓝类 8 元不限。

若该户账上另有 1 元直接红股（仍沿用原 Q1 报告审同额 A）：红类
`4 + 1 = 5 > 4` → 退件，违规明细定位到底层资产 `STK_RED`
（直接 1 + 基金穿透 4，报告份额 1/3），超出 1 元。

### 新季变更与旧单冻结

Q2 成分变为 `B = 100% 红股`（A 仍为 1/2 蓝股 + 1/2 B）：
A → 红 = 1/2，认购 12 元的红类敞口由 4 增至 **6 > 4** → 新申请退件
（超限 2 元，溯源 `A→B→STK_RED`，基金穿透金额 6、份额 1/2）。
Q1 已发风险单与其批次文件在 Q2 冻结前后**字节不变**，回查仍是红类 4、
认购号有效。行业映射 v2 把红股改挂 `IND_RECLASS_RED` 后，新审单按新归类
核准（该类无上限→准入），而 Q1 报告的资产份额指纹与旧单快照均不变。

### 三节点互持 + 纯内部封闭组（Q3）

`W = 1/2 绿股 + 1/4 X + 1/4 P`；`X→蓝股 1/3、Y 2/3`；
`Y→红股 1/3、Z 2/3`；`Z→现金 1/3、X 2/3`（三节点循环带终端泄漏，可穿透，
解出 X：蓝 9/19、红 6/19、现金 4/19）；`P↔Q` 各以权重 1 互持，构成纯内部
封闭组 `CG01={P,Q}`。W 的精确落点：

| 落点 | 份额 | 认购 76 元对应金额 |
|---|---:|---:|
| 绿股 STK_GREEN | 1/2 | 38 |
| 蓝股 STK_BLUE | 9/76 | 9 |
| 红股 STK_RED | 3/38 | 6 |
| 登记现金 CASH | 1/19 | 4 |
| **封闭组未知质量 CG01** | **1/4** | **19** |

回查链路：`ACCT_LOOP —认购 76 元→ W —持仓 1/4→ P —1→ Q —1→ P …`，
19 元未知质量经入口边 `W→P`（解出的根穿越比例恰为 1/4）永久留在
`{P,Q}` 循环内。即使行业上限全部宽松，该申请仍以
`CLOSED_LOOP_UNATTRIBUTABLE` 阻断、不发认购号，风险单内嵌完整追溯。

### 未收齐季报 vs 封闭循环（Q4）

Q4 期望 `{PA,PB,PC}`，实到只有 PA、PB，且 `PA→PB→PC` 引用了缺失凭单：

- `freeze_batch` 抛 `BatchIncomplete(missing=["PC"])`；
- 逐件签发 PA 抛 `NecessaryReportMissing(chain=["PA","PB","PC"])`；
- 审单落 `BLOCKED / REPORTS_INCOMPLETE` 并带缺失链；
- 对比 Q3 单子 `BLOCKED / CLOSED_LOOP_UNATTRIBUTABLE`——前者是**资料没到**，
  后者是**资料齐了但结构上有永久封闭质量**，码位、明细、处置（补收 vs 明列组）
  均不同。补收 PC（全投白股）后批次可冻结，PA 解为绿 1/2、蓝 1/4、白 1/4，
  申请准入。

## 两种报告交接方式（同一引擎，两路同数）

| | 整批法 `handoff=batch` | 逐件法 `handoff=per_doc` |
|---|---|---|
| 穿透席动作 | 收齐同季报告包后 `freeze_batch`，**事前结算全部组合**并为每只基金生成带封签报告 | 冻结成分凭单台账；按申请涉及基金 `issue_named_report` 逐件签发（递归拉入所需凭单，保留递归持有与封闭组原据） |
| 第一天只问 A | 批次已含 A（且含全部 10 只） | 只签发 A |
| 停工时问从未办理的 C | 直接取**先前冻结的 C 件**审单，照常准入 | 无 C 签件 → `SIGNED_REPORT_NOT_AVAILABLE`，挂起等恢复；恢复后补签 |
| 同一冻结期同基金结果 | 份额/未知质量指纹 `fingerprint()` 与逐件件**完全相同**（演示与测试均断言） | 同左 |

审单时平台会用状态目录中封存的原始凭单**重新结算并校验签件封签与指纹**，
防止旧件与凭单不一致；报告编号区分 `RPT-<期>-BATCH-<基金>` 与
`RPT-<期>-DOC-<基金>`。

## 准入/阻断状态码

| code | status | 含义 | 是否发认购号 |
|---|---|---|---|
| `OK` | APPROVED | 报告齐全、价值全穿透、各行业 ≤ 上限 | 发 `SIM-yyyymmdd-####` |
| `LIMIT_EXCEEDED` | REJECTED | 可穿透但某行业绝对额超上限；violations 内带 `root_assets` 底层资产溯源 | 否 |
| `REPORTS_INCOMPLETE` | BLOCKED | 季报未收齐 / 递归所需基金凭单缺失（带缺失链） | 否 |
| `CLOSED_LOOP_UNATTRIBUTABLE` | BLOCKED | 齐件后查明纯内部封闭组，存在不可归属质量（带组与传播 trace） | 否 |
| `SIGNED_REPORT_NOT_AVAILABLE` | BLOCKED | 整批未冻结 / 逐件未签发或穿透席停工 / 签件校验不符 | 否 |
| `MAPPING_MISSING` | BLOCKED | 终端标的不在当季正式行业映射中 | 否 |

所有风险单（含退件/阻断单）都持久化在 `orders/`，可按内部单号或认购号回查；
APPROVED 单额外持有不可变快照：报告 id/封签/指纹、映射版本与指纹、上限指纹、
账户直接持仓快照、逐行业核对结果与资产级敞口。

## Python API 一瞥

```python
from paperfund import Platform
from paperfund.loaders import load_mapping, load_limits, load_package

pf = Platform("out/my_state")
pf.ingest_package(load_package("data/reports_2026Q1_ten.json"))
pf.load_accounts_file("data/accounts_demo.json")
pf.freeze_batch("2026Q1")                      # 整批法：全部组合
# pf.issue_named_report("2026Q1", "A")        # 逐件法：只签请求的基金

order = pf.submit_subscription(
    account_id="ACCT_EMPTY", fund_id="A", period="2026Q1", amount=12,
    mapping=load_mapping("data/industry_map_2026Q1.json"),
    limits=load_limits("data/limits_red4.json"),
    handoff="batch",                          # 或 "per_doc" / "report_id"
)
print(order.status, order.code, order.subscription_no)
print(pf.get_order(order.order_no))            # 回查（也可用认购号）
print(pf.trace_fund(account_id="ACCT_LOOP", fund_id="W", period="2026Q3", amount=76))
```

## 设计约束与边界

- 权重/金额全程精确有理数；JSON 中分数以 `"1/3"` 字符串保存，封签用
  `sort_keys + 紧凑分隔` 的 canonical JSON 的 SHA-256。
- 收表即校验：行非负、表非空、同基金权重和为 1；违反则 `ReportShapeError`。
- 行业映射只在风险席聚合时套用；穿透报告停留在**具名资产/现金**层面，
  因此换映射、跨账户调拨、新季出表都不会回写旧报告或旧风险单。
- 本平台是纸面模拟：认购号为模拟编号，不接任何交易/行情外部服务，全部数据为
  仓内夹具，可离线重复运行。
