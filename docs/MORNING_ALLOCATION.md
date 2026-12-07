# 两站早班查询单分配（押金下调当班）

西湾押金公告由 15 分更正为 10 分后，两个离线回收点各自持有早班查询单名单。
`plan-morning-allocation` 动作把两张离线名单合并成一份**当班可执行分配建议**，
在硬约束下求最优，并给出推迟清单与“换一种分配能挽回谁”的反事实分析。

实现：`service/domain/morning_plan.py`（纯标准库，精确 0/1 背包 + 字典序目标）；
示例名单：`fixtures/morning-shifts.json`（2026-12-07 当班，15 张单 / 18 条站级记录）；
回归测试：`tests/test_morning_plan.py`。

## 业务规则与口径

1. **旧单失效**：上游补正版（示例 `morning-1207` → `correction-1207`，15→10）生效后，
   旧查询单复核为 `evidence_changed`，不能再按 15 分取证；未作原额承诺的单按新版
   10 分重新核验办理（规划器置为 `settle_corrected`）。
   该失效链路由押金服务自身保证，见 `scripts/verify_evidence_lifecycle.py` 与
   `reports/evidence-lifecycle.json`。
2. **出车前承诺按原额认**：`promised_before_departure=true` 且预约/承诺时间不晚于
   `shift.departure_cutoff` 的单，若当班办理，只能按 `policy.old_rate_cents`（15）
   认（`honor_original`），不允许悄悄降为 10；担保额度不够时只能**推迟**。
3. **财务担保 30 分**：默认口径 `guarantee_basis="differential"`，担保占用 =
   `(承诺单价 − 新单价) × 瓶数`，即 5 分/瓶的差额；补正前已经按旧额付出的差额
   （`paid_already=true`）同样计入台账且不可追回。硬约束：
   `已付差额 + 本次批准原额认单差额 ≤ guarantee_cents`。
   若财务改按“担保全额旧押金”口径，把 `guarantee_basis` 设为 `full_old` 即可，
   求解与校验自动切换（示例数据在该口径下仅已付 45 分就超过 30，会直接报输入不可行）。
4. **同一单只付一次**：`slips[].id` 是查询单全局编号；同 id 出现在多个
   `memberships` 中即两站冲突。每张单有且仅有一个 `station_id` 付款站；
   已服务的冲突单按“偏远保护 → 主站默认 → 名单首站”裁决，未获额度的冲突单在
   两站名单上都标记推迟并注明恢复时只办一次。
5. **目标次序**：① 当天办成的不同顾客数最多；② 同人数下
   `remote_last_chance=true`（错过不再来的偏远点客户）服务数最多；
   ③ 再按 `appointment_time` 先到先得。求解用基数编码把该字典序目标编码为可加
   标量，DP 精确求最优；`tests/test_morning_plan.py` 用 2^n 穷举预言机复核。

## 输入模式

```json
{
  "shift": {"id": "2026-12-07-morning", "day": "2026-12-07",
            "departure_cutoff": "2026-12-07T07:50"},
  "policy": {"old_rate_cents": 15, "new_rate_cents": 10,
             "guarantee_cents": 30, "guarantee_basis": "differential",
             "priority": "throughput"},
  "correction": {"old_revision": "morning-1207", "new_revision": "correction-1207",
                 "effective_at": "2026-12-07T08:05", "barcode": "4006381333931",
                 "market": "west-bay", "material": "pet", "capacity_ml": 500},
  "remote_station": "dukou",
  "main_station": "jiekou",
  "stations": [
    {"id": "jiekou", "name": "西湾街口回收点", "kind": "main"},
    {"id": "dukou", "name": "芦滩渡口回收点", "kind": "remote"}
  ],
  "slips": [
    {
      "id": "XW-AM-09", "customer": "苏玉珍",
      "barcode": "4006381333931", "market": "west-bay",
      "material": "pet", "capacity_ml": 500, "qty": 1,
      "appointment_time": "2026-12-07T06:50",
      "memberships": [{"station": "dukou", "ordinal": 6}],
      "promised_before_departure": true, "promise_at": "2026-12-07T06:40",
      "paid_already": false, "remote_last_chance": true, "note": "…"
    }
  ]
}
```

字段要点：

- `barcode` 必须通过服务同款 GS1 加权校验位并归一为 14 位；`market` 走辖区格式校验。
- `memberships` 支持字符串（站点 id）或 `{"station", "ordinal"}`；`ordinal` 是该站
  纸质名单上的行序，站长名单按它排序。
- 补正前已付款的单：`paid_already=true`，可带 `paid_station`（多站名单时必填且
  必须在 memberships 中）、`paid_amount_cents`（整单实付总额，缺省=承诺单价×qty）。
- 真实离线名单录入时，两张纸单上相同的查询单编号必须使用同一个 `id`；这是冲突去重
  唯一依据。

## 运行

```sh
# 直接出 JSON（CLI 与 HTTP 共用同一动作）
python3 -m service plan-morning-allocation --input fixtures/morning-shifts.json
python3 -m service --db state/live.sqlite3 serve   # 然后 POST /v1/actions/plan-morning-allocation

# 生成站长阅读的 Markdown 报告与完整 JSON 产物
python3 scripts/build_morning_report.py
# -> reports/morning-plan-2026-12-07.md
# -> reports/morning-plan-2026-12-07.json

# 核验旧查询单在补正后失效的服务链路
python3 scripts/verify_evidence_lifecycle.py
```

## 输出怎么读

- `recommended.station_lists.<station_id>`：**当班各自能认的名单**，每行带
  `view`（`paid_here` / `recognized_old_here` / `recognized_new_here` /
  `assigned_elsewhere` / `deferred_here`）、认定金额与担保差额。
- `recommended.station_totals`：每站办成人数、瓶数、资金、担保占用、推迟行与转出单。
- `recommended.deferred`：**哪些预约被推迟**，含原因码、所需担保差额与改约建议。
- `recommended.conflicts`：每张两站同单的唯一付款站与裁决规则。
- `alternatives.fifo_greedy.versus_recommended`：朴素先到先得相对推荐方案
  `recovered` / `lost` 的顾客名单。
- `alternatives.recovery[]`：对每张推迟单做“强制纳入该单”的精确最优反事实，
  给出 `alternative_plan`、`displaced_slips`（换分配会挤掉谁）、`served_delta`
  与中文 `headline`；若在担保上限内根本无法纳入，`feasible=false` 并说明原因。

示例数据的结论：推荐方案当天办成 11/15 人、担保 30/30 用满；街口站认 5 人、
渡口偏远站认 6 人；推迟 S10 马长河、S12 胡永强、S13 林志成、S15 罗启明。
等额度互换可零人数代价换回 S13 或 S15（替换 S11）；重排为 `{S10,S09}` 可挽回
偏远两瓶的 S10，但当天办成降为 10 人并推迟 S11、S14——选择权与代价都在报告里。
