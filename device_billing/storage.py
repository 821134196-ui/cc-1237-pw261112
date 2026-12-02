"""账期 JSON 快照持久化（可选）：把账本状态导出/恢复为纯 JSON。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Optional

from .billing import Ledger, Period, PricePlan
from .model import (
    AdjustmentVoucher,
    BillLine,
    Category,
    DriverSession,
    LineChange,
    ScheduleReceipt,
    Segment,
)


def _parse(ts: Optional[str]) -> Optional[datetime]:
    return datetime.fromisoformat(ts) if ts else None


def _segment(d: dict) -> Segment:
    return Segment(
        segment_id=d["segment_id"],
        device_id=d["device_id"],
        start=_parse(d["start"]),
        end=_parse(d["end"]),
        category=Category(d["category"]),
        driver_pod=d["driver_pod"],
        receipt_pod=d["receipt_pod"],
        reasons=tuple(d["reasons"]),
        source_ids=tuple(d["source_ids"]),
    )


def _line(d: dict) -> BillLine:
    return BillLine(
        segment_id=d["segment_id"],
        device_id=d["device_id"],
        pod_id=d["pod_id"],
        category=Category(d["category"]),
        start=_parse(d["start"]),
        end=_parse(d["end"]),
        seconds=d["seconds"],
        rate_cents_per_min=d["rate_cents_per_min"],
        amount_cents=d["amount_cents"],
    )


def _voucher(d: dict) -> AdjustmentVoucher:
    return AdjustmentVoucher(
        voucher_id=d["voucher_id"],
        period_id=d["period_id"],
        device_id=d["device_id"],
        reason=d["reason"],
        created_at=_parse(d["created_at"]),
        line_changes=tuple(
            LineChange(
                segment_id=ch["segment_id"],
                before=_line(ch["before"]) if ch.get("before") else None,
                after=_line(ch["after"]) if ch.get("after") else None,
            )
            for ch in d["line_changes"]
        ),
        segment_annotations=tuple(tuple(x) for x in d["segment_annotations"]),
    )


def export_ledger(ledger: Ledger) -> dict:
    """导出整个账本（含已冻结原始账单与全部更正凭证）。"""
    payload: dict = {
        "plans": [
            {
                "device_id": p.device_id,
                "occupied_cents_per_min": p.occupied_cents_per_min,
                "reserved_cents_per_min": p.reserved_cents_per_min,
            }
            for p in ledger.plans.values()
        ],
        "periods": [],
    }
    for period in ledger._periods.values():  # noqa: SLF001
        payload["periods"].append(
            {
                "period_id": period.period_id,
                "device_id": period.device_id,
                "window_start": period.window_start.isoformat(),
                "window_end": period.window_end.isoformat(),
                "status": period.status,
                "driver_sessions": [
                    {
                        "record_id": s.record_id,
                        "device_id": s.device_id,
                        "pod_id": s.pod_id,
                        "start": s.start.isoformat(),
                        "end": s.end.isoformat(),
                        "reported_at": s.reported_at.isoformat(),
                        "supersedes": list(s.supersedes),
                    }
                    for s in period.driver_sessions
                ],
                "receipts": [
                    {
                        "receipt_id": r.receipt_id,
                        "device_id": r.device_id,
                        "pod_id": r.pod_id,
                        "start": r.start.isoformat(),
                        "end": r.end.isoformat(),
                        "issued_at": r.issued_at.isoformat(),
                        "supersedes": list(r.supersedes),
                    }
                    for r in period.receipts
                ],
                "segments": [
                    {
                        "segment_id": s.segment_id,
                        "device_id": s.device_id,
                        "start": s.start.isoformat(),
                        "end": s.end.isoformat(),
                        "category": s.category.value,
                        "driver_pod": s.driver_pod,
                        "receipt_pod": s.receipt_pod,
                        "reasons": list(s.reasons),
                        "source_ids": list(s.source_ids),
                    }
                    for s in period.segments
                ],
                "bill_lines": [line.__dict__ for line in period.bill_lines],
                "finalized_fingerprint": period.finalized_fingerprint,
                "current_fingerprint": period.current_fingerprint,
                "finalized_at": period.finalized_at.isoformat()
                if period.finalized_at
                else None,
                "finalized_segments": [
                    s.segment_id for s in period.finalized_segments
                ],
                "vouchers": [
                    {
                        "voucher_id": v.voucher_id,
                        "period_id": v.period_id,
                        "device_id": v.device_id,
                        "reason": v.reason,
                        "created_at": v.created_at.isoformat(),
                        "line_changes": [
                            {
                                "segment_id": ch.segment_id,
                                "before": ch.before.__dict__ if ch.before else None,
                                "after": ch.after.__dict__ if ch.after else None,
                            }
                            for ch in v.line_changes
                        ],
                        "segment_annotations": [
                            list(a) for a in v.segment_annotations
                        ],
                    }
                    for v in period.vouchers
                ],
            }
        )
    return payload


def save_ledger(ledger: Ledger, path: str | Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    def _default(obj):
        if isinstance(obj, datetime):
            return obj.isoformat()
        if isinstance(obj, (tuple, set, frozenset)):
            return list(obj)
        raise TypeError(f"不可序列化: {type(obj)}")

    path.write_text(
        json.dumps(export_ledger(ledger), ensure_ascii=False, indent=2,
                   default=_default),
        encoding="utf-8",
    )


def load_ledger(path: str | Path) -> Ledger:
    """从 JSON 快照恢复账本，恢复后保持 FINALIZED 与凭证链不变。"""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    plans = {
        p["device_id"]: PricePlan(
            device_id=p["device_id"],
            occupied_cents_per_min=p["occupied_cents_per_min"],
            reserved_cents_per_min=p["reserved_cents_per_min"],
        )
        for p in payload["plans"]
    }
    ledger = Ledger(plans)
    for d in payload["periods"]:
        drivers = tuple(
            DriverSession(
                record_id=s["record_id"],
                device_id=s["device_id"],
                pod_id=s["pod_id"],
                start=_parse(s["start"]),
                end=_parse(s["end"]),
                reported_at=_parse(s["reported_at"]),
                supersedes=tuple(s.get("supersedes", ())),
            )
            for s in d["driver_sessions"]
        )
        receipts = tuple(
            ScheduleReceipt(
                receipt_id=r["receipt_id"],
                device_id=r["device_id"],
                pod_id=r["pod_id"],
                start=_parse(r["start"]),
                end=_parse(r["end"]),
                issued_at=_parse(r["issued_at"]),
                supersedes=tuple(r.get("supersedes", ())),
            )
            for r in d["receipts"]
        )
        period = Period(
            period_id=d["period_id"],
            device_id=d["device_id"],
            window_start=_parse(d["window_start"]),
            window_end=_parse(d["window_end"]),
            status=d["status"],
            driver_sessions=drivers,
            receipts=receipts,
            segments=tuple(_segment(s) for s in d["segments"]),
            bill_lines=tuple(_line(l) for l in d["bill_lines"]),
            finalized_fingerprint=d["finalized_fingerprint"],
            finalized_at=_parse(d["finalized_at"]),
            current_fingerprint=d.get("current_fingerprint"),
            vouchers=[_voucher(v) for v in d["vouchers"]],
        )
        # 恢复核对时的切片快照（按 segment_id 对照当前切片表）
        by_id = {s.segment_id: s for s in period.segments}
        period.finalized_segments = tuple(
            by_id[sid] for sid in d["finalized_segments"] if sid in by_id
        )
        ledger._periods[period.period_id] = period  # noqa: SLF001
    return ledger
