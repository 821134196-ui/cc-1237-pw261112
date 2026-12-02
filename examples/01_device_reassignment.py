"""样例一：设备在同一节点上先后借给不同 Pod（重分配结算）。

场景：节点 node-3 上的设备实例 gpu-7 在 08:00-18:00 内先后分配给
pod-a / pod-b / pod-c 三个租户，期间出现：
  1. 实占：驱动记录与调度回执一致；
  2. 空闲保留：回执仍在有效期但驱动观察到设备空闲（任务提前结束）；
  3. 证据不足：驱动发现设备被 pod-x 占用，但该时段回执属于 pod-c；
  4. 无人认领空闲：两个租约之间没有任何证据主张。

运行：python3 -I examples/01_device_reassignment.py
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from device_billing import (  # noqa: E402
    Category,
    DriverSample,
    DriverSession,
    Ledger,
    PricePlan,
    ScheduleReceipt,
    sessions_from_samples,
)
from examples._common import (  # noqa: E402
    assert_no_double_charge,
    dump_json,
    render_lines,
    render_segments,
)

UTC = timezone.utc
DAY = datetime(2026, 12, 1, tzinfo=UTC)


def at(h: int, m: int = 0) -> datetime:
    return DAY.replace(hour=h, minute=m)


def main() -> None:
    # —— 证据源 A：驱动本地记录（展示由心跳聚合的完整链路，见下方心跳对照）——
    # 设备在节点上先后被 pod-a / pod-b / pod-c 占用，两次重分配之间各有
    # 半小时空档（驱动观察到设备空闲、且新回执尚未生效）。
    driver_sessions = (
        DriverSession("d-a", "gpu-7", "pod-a", at(8), at(11, 30),
                      reported_at=at(11, 30)),
        DriverSession("d-b", "gpu-7", "pod-b", at(12), at(14, 30),
                      reported_at=at(14, 30)),  # 15:00 起提前释放，租约仍在
        DriverSession("d-c", "gpu-7", "pod-c", at(16), at(16, 30),
                      reported_at=at(16, 30)),
        DriverSession("d-x", "gpu-7", "pod-x", at(17), at(17, 30),
                      reported_at=at(17, 30)),  # 异常占用，与回执 pod-c 冲突
    )

    # 同一批驱动事实在生产中的原始形态是驱动心跳；心跳->会话的聚合链路
    # 由 tests/test_billing.py 与下方密集心跳小例独立保证。
    dense_heartbeats = [
        DriverSample("gpu-7", "pod-a", at(8), at(8)),
        DriverSample("gpu-7", "pod-a", at(9), at(9)),
        DriverSample("gpu-7", None, at(10), at(10)),
    ]
    aggregated = sessions_from_samples(dense_heartbeats, timedelta(hours=1))
    assert len(aggregated) == 1
    assert (aggregated[0].pod_id, aggregated[0].start, aggregated[0].end) == (
        "pod-a", at(7, 30), at(9, 30),
    )

    # —— 证据源 B：调度回执（租约），租约之间留半小时重分配空档 ——
    receipts = (
        ScheduleReceipt("r-a", "gpu-7", "pod-a", at(8), at(11, 30),
                        issued_at=at(7, 50)),
        ScheduleReceipt("r-b", "gpu-7", "pod-b", at(12), at(15, 30),
                        issued_at=at(11, 55)),
        ScheduleReceipt("r-c", "gpu-7", "pod-c", at(16), at(18),
                        issued_at=at(15, 55)),
    )

    ledger = Ledger({"gpu-7": PricePlan("gpu-7", occupied_cents_per_min=100,
                                        reserved_cents_per_min=20)})
    period = ledger.open_period(
        "2026-12-01/gpu-7", "gpu-7", at(8), at(18),
        driver_sessions=driver_sessions, receipts=receipts,
    )

    print("=" * 78)
    print("样例一：设备重分配（gpu-7 先后借给 pod-a / pod-b / pod-c）")
    print("=" * 78)
    print(render_segments(period))
    print()
    print(render_lines(period))

    # 按 Pod 汇总
    print("\n按租户汇总：")
    totals: dict[str, int] = {}
    for line in period.bill_lines:
        totals[line.pod_id] = totals.get(line.pod_id, 0) + line.amount_cents
    for pod, amount in sorted(totals.items()):
        print(f"  {pod:<10} 应付 {amount} 分")

    assert_no_double_charge([period])

    # 重分配边界断言：12:00 与 16:00 两侧属于不同 Pod；
    # 11:30-12:00、15:30-16:00 为两源均无主张的重分配空档，不计任何费用
    at_noon = next(s for s in period.segments if s.start == at(12))
    at_four = next(s for s in period.segments if s.start == at(16))
    assert at_noon.driver_pod == "pod-b" and at_noon.receipt_pod == "pod-b"
    assert at_four.driver_pod == "pod-c" and at_four.receipt_pod == "pod-c"
    gaps = [s for s in period.segments
            if (s.start, s.end) in ((at(11, 30), at(12)), (at(15, 30), at(16)))]
    assert all(s.category == Category.UNCLAIMED_IDLE for s in gaps)
    assert all(s.billed_pod is None for s in gaps)

    # 四分类齐全：实占 / 空闲保留 / 证据不足 / 无人认领空闲
    assert {s.category for s in period.segments} == {
        Category.OCCUPIED, Category.IDLE_RESERVED,
        Category.EVIDENCE_INSUFFICIENT, Category.UNCLAIMED_IDLE,
    }

    dump_json(Path(__file__).parent.parent / "output" / "01_reassignment.json", {
        "period_id": period.period_id,
        "segments": [
            {
                "segment_id": s.segment_id,
                "start": s.start, "end": s.end,
                "category": s.category.value,
                "driver_pod": s.driver_pod,
                "receipt_pod": s.receipt_pod,
                "reasons": list(s.reasons),
                "source_ids": list(s.source_ids),
            }
            for s in period.segments
        ],
        "bill_lines": [line.__dict__ for line in period.bill_lines],
        "pod_totals_cents": totals,
    })
    print("\nJSON 快照已写入 output/01_reassignment.json")


if __name__ == "__main__":
    main()
