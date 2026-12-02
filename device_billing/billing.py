"""计费与账期账本：切片出账、账期冻结、补报更正凭证。

账期状态机：``OPEN -> FINALIZED``。

- OPEN 账期可以反复用新证据重算；
- FINALIZED 账期的原始账单行冻结，任何补报都不允许改写，只能追加
  AdjustmentVoucher（红冲旧行 + 补记新行）；
- 补报重算后若切片内容指纹与核对时一致，则不产生任何凭证，从机制上
  保证修正旧账不会波及已经核对的邻接账期。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

from .model import (
    AdjustmentVoucher,
    BILLABLE_CATEGORIES,
    BillLine,
    Category,
    DriverSession,
    LineChange,
    PricePlan,
    ScheduleReceipt,
    Segment,
)
from .reconcile import reconcile_device, segment_fingerprint


def charge_cents(seconds: int, rate_cents_per_min: int) -> int:
    """按分钟计价、ROUND_HALF_UP 取整到分，金额可复现且不丢账。"""
    amount = (
        Decimal(seconds)
        * Decimal(rate_cents_per_min)
        / Decimal(60)
    )
    return int(amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def bill_segments(
    segments: tuple[Segment, ...], plans: dict[str, PricePlan]
) -> tuple[BillLine, ...]:
    """把可计费切片转成账单行；证据不足/无人认领切片不产生账单。"""
    lines: list[BillLine] = []
    for seg in segments:
        if seg.category not in BILLABLE_CATEGORIES or seg.billed_pod is None:
            continue
        plan = plans.get(seg.device_id)
        if plan is None:
            raise KeyError(f"设备 {seg.device_id} 缺少计价方案 PricePlan")
        rate = (
            plan.occupied_cents_per_min
            if seg.category is Category.OCCUPIED
            else plan.reserved_cents_per_min
        )
        lines.append(
            BillLine(
                segment_id=seg.segment_id,
                device_id=seg.device_id,
                pod_id=seg.billed_pod,
                category=seg.category,
                start=seg.start,
                end=seg.end,
                seconds=seg.seconds,
                rate_cents_per_min=rate,
                amount_cents=charge_cents(seg.seconds, rate),
            )
        )
    return tuple(lines)


@dataclass
class Period:
    """单设备实例上的一个对账账期。"""

    period_id: str
    device_id: str
    window_start: datetime
    window_end: datetime
    status: str = "OPEN"
    driver_sessions: tuple[DriverSession, ...] = ()
    receipts: tuple[ScheduleReceipt, ...] = ()
    segments: tuple[Segment, ...] = ()
    bill_lines: tuple[BillLine, ...] = ()
    finalized_fingerprint: Optional[str] = None
    finalized_at: Optional[datetime] = None
    finalized_segments: tuple[Segment, ...] = ()
    current_fingerprint: Optional[str] = None
    vouchers: list[AdjustmentVoucher] = field(default_factory=list)

    def effective_lines(self) -> tuple[BillLine, ...]:
        """叠加全部更正凭证后的有效账单（原始行 + 红冲 + 补记）。"""
        out: dict[str, BillLine] = {line.segment_id: line for line in self.bill_lines}
        for voucher in self.vouchers:
            for ch in voucher.line_changes:
                if ch.after is None:
                    out.pop(ch.segment_id, None)
                else:
                    out[ch.segment_id] = ch.after
        return tuple(sorted(out.values(), key=lambda x: (x.start, x.segment_id)))

    def total_cents(self) -> int:
        return sum(line.amount_cents for line in self.effective_lines())


class Ledger:
    """按设备实例管理账期、计价方案与补报更正的账本。"""

    def __init__(self, plans: dict[str, PricePlan]):
        self._plans = dict(plans)
        self._periods: dict[str, Period] = {}

    @property
    def plans(self) -> dict[str, PricePlan]:
        return dict(self._plans)

    def get_period(self, period_id: str) -> Period:
        return self._periods[period_id]

    def periods_of(self, device_id: str) -> tuple[Period, ...]:
        return tuple(
            sorted(
                (p for p in self._periods.values() if p.device_id == device_id),
                key=lambda p: p.window_start,
            )
        )

    def open_period(
        self,
        period_id: str,
        device_id: str,
        window_start: datetime,
        window_end: datetime,
        driver_sessions: tuple[DriverSession, ...] = (),
        receipts: tuple[ScheduleReceipt, ...] = (),
    ) -> Period:
        if period_id in self._periods:
            raise ValueError(f"账期 {period_id} 已存在")
        period = Period(
            period_id=period_id,
            device_id=device_id,
            window_start=window_start,
            window_end=window_end,
            driver_sessions=tuple(driver_sessions),
            receipts=tuple(receipts),
        )
        self._recompute(period)
        self._periods[period_id] = period
        return period

    def refresh_open_period(
        self,
        period_id: str,
        driver_sessions: Optional[tuple[DriverSession, ...]] = None,
        receipts: Optional[tuple[ScheduleReceipt, ...]] = None,
    ) -> Period:
        """OPEN 账期允许直接替换证据重算。"""
        period = self._periods[period_id]
        if period.status != "OPEN":
            raise ValueError(f"账期 {period_id} 已核对，不能直接重算，请走补报流程")
        if driver_sessions is not None:
            period.driver_sessions = tuple(driver_sessions)
        if receipts is not None:
            period.receipts = tuple(receipts)
        self._recompute(period)
        return period

    def finalize_period(self, period_id: str, finalized_at: datetime) -> Period:
        """核对账期：冻结账单行并记录切片指纹。"""
        period = self._periods[period_id]
        if period.status != "OPEN":
            raise ValueError(f"账期 {period_id} 已核对")
        period.status = "FINALIZED"
        period.finalized_at = finalized_at
        period.finalized_segments = period.segments
        period.finalized_fingerprint = segment_fingerprint(period.segments)
        period.current_fingerprint = period.finalized_fingerprint
        return period

    def apply_late_evidence(
        self,
        period_id: str,
        late_driver_sessions: tuple[DriverSession, ...],
        late_receipts: tuple[ScheduleReceipt, ...],
        reason: str,
        created_at: datetime,
    ) -> Optional[AdjustmentVoucher]:
        """对已核对账期应用补报证据。

        补报记录与原证据合并后整体重算（半开区间 + 确定性切片）。
        若重算指纹与核对时一致，直接返回 None——旧账无需修正，
        邻接账期更不可能被触碰。指纹变化时只生成追加式更正凭证。
        """
        period = self._periods[period_id]
        if period.status != "FINALIZED":
            raise ValueError("只有已核对账期才需要走补报更正流程")

        for s in late_driver_sessions:
            if s.device_id != period.device_id:
                raise ValueError(f"补报驱动记录 {s.record_id} 设备不匹配")
            if not (period.window_start <= s.start and s.end <= period.window_end):
                raise ValueError(f"补报驱动记录 {s.record_id} 落在账期窗口之外")
        for r in late_receipts:
            if r.device_id != period.device_id:
                raise ValueError(f"补报回执 {r.receipt_id} 设备不匹配")
            if not (period.window_start <= r.start and r.end <= period.window_end):
                raise ValueError(f"补报回执 {r.receipt_id} 落在账期窗口之外")

        merged_drivers = period.driver_sessions + tuple(late_driver_sessions)
        merged_receipts = period.receipts + tuple(late_receipts)
        new_segments = reconcile_device(
            period.device_id,
            period.window_start,
            period.window_end,
            merged_drivers,
            merged_receipts,
            id_prefix=f"{period.period_id}:",
        )
        # 与当前已生效指纹比较：重复/无实质影响的补报幂等返回 None
        new_fingerprint = segment_fingerprint(new_segments)
        if new_fingerprint == period.current_fingerprint:
            return None
        # 与核对基线比较：若补报恰好把账恢复成核对时的样子，同样无需更正
        if new_fingerprint == period.finalized_fingerprint:
            period.current_fingerprint = new_fingerprint
            period.segments = new_segments
            period.driver_sessions = merged_drivers
            period.receipts = merged_receipts
            return None

        new_lines = bill_segments(new_segments, self._plans)
        # 账单差异始终以核对时冻结的原始快照为基线（红冲对象固定可审计）
        old_by_id = {line.segment_id: line for line in period.bill_lines}
        new_by_id = {line.segment_id: line for line in new_lines}

        changes: list[LineChange] = []
        for sid in sorted(set(old_by_id) | set(new_by_id)):
            before = old_by_id.get(sid)
            after = new_by_id.get(sid)
            if before == after:
                continue
            changes.append(LineChange(segment_id=sid, before=before, after=after))

        base_seg_by_id = {s.segment_id: s for s in period.finalized_segments}
        annotations = tuple(
            sorted(
                (
                    sid,
                    base_seg_by_id[sid].category.value,
                    seg.category.value,
                )
                for sid, seg in ((s.segment_id, s) for s in new_segments)
                if sid in base_seg_by_id
                and base_seg_by_id[sid].category != seg.category
            )
        )

        voucher = AdjustmentVoucher(
            voucher_id=(
                f"{period.period_id}-voucher-"
                f"{len(period.vouchers) + 1:02d}"
            ),
            period_id=period.period_id,
            device_id=period.device_id,
            reason=reason,
            created_at=created_at,
            line_changes=tuple(changes),
            segment_annotations=annotations,
        )
        period.vouchers.append(voucher)
        # 证据与新切片一并留痕，但 bill_lines 保持核对时的原始快照不变
        period.driver_sessions = merged_drivers
        period.receipts = merged_receipts
        period.segments = new_segments
        period.current_fingerprint = new_fingerprint
        return voucher

    def _recompute(self, period: Period) -> None:
        period.segments = reconcile_device(
            period.device_id,
            period.window_start,
            period.window_end,
            period.driver_sessions,
            period.receipts,
            id_prefix=f"{period.period_id}:",
        )
        period.current_fingerprint = segment_fingerprint(period.segments)
        period.bill_lines = bill_segments(period.segments, self._plans)
