"""样例二：已核对账期的补报更正，且邻接账期不受影响。

时间线（设备 gpu-7，两个相邻账期，各 4 小时）：

  账期 P1 08:00-12:00（先核对）
    09:00-11:00 调度回执租给 pod-a，但驱动会话迟到，初次结算只能算空闲保留
  账期 P2 12:00-16:00（随后核对，作为邻接对照）
    13:00-14:00 驱动报 pod-x 而回执是 pod-b，冲突 -> 证据不足，暂不出账
    15:00-16:00 回执 pod-c，驱动无占用 -> 空闲保留

  17:00 收到两份补报：
    1) pod-a 的驱动会话日志（09-11），P1 的空闲保留应更正为实占；
    2) 驱动修正记录，声明旧记录 d-bad 作废（pod 标记错误），
       P2 的证据不足冲突解除，转为 pod-b 实占。

补报只允许追加更正凭证：原始账单行冻结、红冲+补记，
P1 的更正不得改变 P2 的切片指纹与账单。

运行：python3 -I examples/02_late_report_correction.py
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from device_billing import (  # noqa: E402
    DriverSession,
    Ledger,
    PricePlan,
    ScheduleReceipt,
    segment_fingerprint,
)
from examples._common import (  # noqa: E402
    assert_no_double_charge,
    dump_json,
    render_lines,
    render_segments,
    render_voucher,
)

UTC = timezone.utc
DAY = datetime(2026, 12, 1, tzinfo=UTC)


def at(h: int, m: int = 0) -> datetime:
    return DAY.replace(hour=h, minute=m)


def main() -> None:
    ledger = Ledger({"gpu-7": PricePlan("gpu-7", 100, 20)})

    # —— 初次结算 ——
    p1 = ledger.open_period(
        "P1", "gpu-7", at(8), at(12),
        driver_sessions=(),  # pod-a 的驱动日志尚未到达
        receipts=(ScheduleReceipt("r-a", "gpu-7", "pod-a", at(9), at(11),
                                  issued_at=at(8, 50)),),
    )
    p2 = ledger.open_period(
        "P2", "gpu-7", at(12), at(16),
        driver_sessions=(
            DriverSession("d-bad", "gpu-7", "pod-x", at(13), at(14),
                          reported_at=at(14)),
        ),
        receipts=(
            ScheduleReceipt("r-b", "gpu-7", "pod-b", at(13), at(14),
                            issued_at=at(12, 55)),
            ScheduleReceipt("r-c", "gpu-7", "pod-c", at(15), at(16),
                            issued_at=at(14, 55)),
        ),
    )

    print("=" * 78)
    print("样例二：补报更正（原始账单冻结，邻接账期不受影响）")
    print("=" * 78)
    print("--- 初次结算 ---")
    print(render_segments(p1))
    print(render_lines(p1))
    print()
    print(render_segments(p2))
    print(render_lines(p2))

    # —— 核对两个账期 ——
    ledger.finalize_period("P1", at(16, 30))
    ledger.finalize_period("P2", at(16, 30))
    fp1_after_finalize = segment_fingerprint(p1.segments)
    fp2_after_finalize = segment_fingerprint(p2.segments)
    p1_original_lines = tuple(p1.bill_lines)
    p2_original_lines = tuple(p2.bill_lines)
    print("\n两个账期均已核对（FINALIZED），原始账单行冻结。")

    # —— 17:00 补报到达 ——
    print("\n--- 17:00 补报到达 ---")
    v1 = ledger.apply_late_evidence(
        "P1",
        late_driver_sessions=(
            DriverSession("d-a-late", "gpu-7", "pod-a", at(9), at(11),
                          reported_at=at(17)),
        ),
        late_receipts=(),
        reason="驱动会话日志延迟上传",
        created_at=at(17),
    )
    # 关键不变量：P1 的补报重算结束后，邻接账期 P2 的切片指纹与核对时完全一致
    assert segment_fingerprint(p2.segments) == fp2_after_finalize
    print("P1 补报后校验：邻接 P2 指纹与核对时一致，未被波及。")

    v2 = ledger.apply_late_evidence(
        "P2",
        late_driver_sessions=(
            DriverSession("d-fix", "gpu-7", "pod-b", at(13), at(14),
                          reported_at=at(17), supersedes=("d-bad",)),
        ),
        late_receipts=(),
        reason="驱动修正：pod 标记错误，d-bad 作废",
        created_at=at(17),
    )
    print(render_voucher(v1))
    print()
    print(render_voucher(v2))

    # —— 更正后的结果 ——
    print("\n--- 更正后有效账单（原始行仍保留，凭证红冲+补记） ---")
    print(render_lines(p1, effective=True))
    print()
    print(render_lines(p2, effective=True))

    # —— 不变量校验 ——
    # 1) 原始账单行未被改写（凭证只追加）
    assert tuple(p1.bill_lines) == p1_original_lines
    assert tuple(p2.bill_lines) == p2_original_lines
    # 2) P1 发生了实质更正；P2 的变化只来自它自己的补报凭证
    assert segment_fingerprint(p1.segments) != fp1_after_finalize
    assert len(p1.vouchers) == 1 and len(p2.vouchers) == 1
    # 3) 全局不存在重叠计费
    assert_no_double_charge([p1, p2])
    print("校验通过：原始账单未改写；各账期只被自己的补报更正，邻接账期互不影响。")

    dump_json(Path(__file__).parent.parent / "output" / "02_late_report.json", {
        "P1": {
            "original_lines": [l.__dict__ for l in p1.bill_lines],
            "vouchers": [
                {
                    "voucher_id": v.voucher_id,
                    "reason": v.reason,
                    "net_delta_cents": v.net_delta_cents,
                    "reversing": [l.__dict__ for l in v.reversing_lines],
                    "new_lines": [l.__dict__ for l in v.new_lines],
                    "segment_annotations": list(v.segment_annotations),
                }
                for v in p1.vouchers
            ],
            "effective_lines": [l.__dict__ for l in p1.effective_lines()],
            "total_cents": p1.total_cents(),
        },
        "P2": {
            "original_lines": [l.__dict__ for l in p2.bill_lines],
            "vouchers": [
                {
                    "voucher_id": v.voucher_id,
                    "reason": v.reason,
                    "net_delta_cents": v.net_delta_cents,
                    "reversing": [l.__dict__ for l in v.reversing_lines],
                    "new_lines": [l.__dict__ for l in v.new_lines],
                    "segment_annotations": list(v.segment_annotations),
                }
                for v in p2.vouchers
            ],
            "effective_lines": [l.__dict__ for l in p2.effective_lines()],
            "total_cents": p2.total_cents(),
            "voucher_count": len(p2.vouchers),
            "original_lines_immutable": tuple(p2.bill_lines) == p2_original_lines,
        },
    })
    print("\nJSON 快照已写入 output/02_late_report.json")


if __name__ == "__main__":
    main()
