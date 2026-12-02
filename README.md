# 设备用量结算服务（按设备实例计费）

一台设备在同一节点上会先后借给不同 Pod。本服务把**设备驱动的本地记录**
与**调度回执**两类证据合并，按设备实例、按时间片结算，严格区分：

| 类别 | 判定条件 | 是否计费 | 向谁收 |
|---|---|---|---|
| `OCCUPIED` 实占 | 驱动记录与调度回执同时指向同一 Pod | 是（实占费率） | 占用 Pod |
| `IDLE_RESERVED` 空闲保留 | 仅有调度回执、驱动观察到设备空闲 | 是（保留费率） | 回执持有人 |
| `EVIDENCE_INSUFFICIENT` 证据不足 | 驱动单边记录 / Pod 冲突 / 同源多方重叠 | **否，挂账待人工** | — |
| `UNCLAIMED_IDLE` 无人认领空闲 | 两源均无主张（如重分配空档） | 否 | — |

## 设计如何满足三条硬约束

1. **同一时段不得被两边收费**
   所有证据区间取并集端点，切成首尾相接、互不重叠的最小半开区间
   `[start, end)`；每个切片至多有一个 `billed_pod`，账单行由切片 1:1
   生成，结构上不可能出现重叠计费。样例运行时带断言校验。

2. **修正旧账不能改掉已核对的邻接时段**
   账期状态机 `OPEN -> FINALIZED`。核对时冻结原始账单行并保存切片内容
   指纹（`segment_fingerprint`，只含边界/分类/Pod/原因，不含记录 ID）。
   补报走 `Ledger.apply_late_evidence`：只允许**追加** `AdjustmentVoucher`
   （红冲旧行 + 补记新行），原始行永不改写；重算指纹与当前已生效指纹
   一致时幂等返回、不出凭证。账期窗口隔离 + 确定性切片，保证一个账期
   的补报不可能改变任何邻接账期（样例二有断言）。

3. **修正而非叠加**
   补报记录可带 `supersedes` 声明旧记录作废；被作废记录在切片前剔除，
   避免错误记录与修正记录并存被误判为多方冲突。

## 目录结构

```
device_billing/
  model.py       证据记录、切片、账单行、更正凭证
  preprocess.py  驱动心跳 -> 占用会话；同 Pod 相邻区间合并
  reconcile.py   两源证据合并、四分类切片、内容指纹
  billing.py     计价、账期账本、冻结与补报更正凭证
  storage.py     账本 JSON 快照导出/恢复
examples/
  01_device_reassignment.py     设备重分配样例（三 Pod + 四类时段）
  02_late_report_correction.py  补报/修正样例（冻结、红冲、邻接不变）
tests/test_billing.py           15 个单元测试
```

## 运行

```bash
# 单元测试（-I 隔离模式，不加载当前目录第三方模块）
python3 -I -m unittest discover -s tests -t . -v

# 两个交付样例
python3 -I examples/01_device_reassignment.py
python3 -I examples/02_late_report_correction.py
```

样例的 JSON 快照输出到 `output/`。金额一律为整数分，分钟计价
ROUND_HALF_UP；时间全部使用带时区的半开区间。

## 证据模型

- `DriverSession(record_id, device_id, pod_id, start, end, reported_at, supersedes)`
  驱动本地占用会话；原始形态可以是心跳 `DriverSample`，由
  `sessions_from_samples` 按心跳间隔聚合（断档拆段、空闲采样断会话）。
- `ScheduleReceipt(receipt_id, device_id, pod_id, start, end, issued_at, supersedes)`
  调度器下发的租约回执。

证据不足的细分原因：`DRIVER_ONLY`（驱动单边）、`POD_MISMATCH`（两源
Pod 不一致）、`AMBIGUOUS_SOURCE`（同一证据源内多方主张重叠）。
