"""样例公共工具：时间线/账单渲染、JSON 快照落盘。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from device_billing import Category
from device_billing.billing import Period
from device_billing.model import AdjustmentVoucher

CATEGORY_CN = {
    Category.OCCUPIED: "实占",
    Category.IDLE_RESERVED: "空闲保留",
    Category.EVIDENCE_INSUFFICIENT: "证据不足",
    Category.UNCLAIMED_IDLE: "无人认领空闲",
}


def _hhmm(ts: datetime) -> str:
    return ts.strftime("%H:%M")


def render_segments(period: Period) -> str:
    width = 11
    lines = [
        f"账期 {period.period_id} [{_hhmm(period.window_start)}-"
        f"{_hhmm(period.window_end)}] 状态={period.status}",
        "  切片                时段            Pod              类别         依据",
    ]
    for s in period.segments:
        pod = s.billed_pod or s.driver_pod or s.receipt_pod or "-"
        reason = ",".join(s.reasons) if s.reasons else ""
        lines.append(
            f"  {s.segment_id:<{width}} "
            f"{_hhmm(s.start)}-{_hhmm(s.end):<5} "
            f"{pod:<16} {CATEGORY_CN[s.category]:<6} {reason}"
        )
    return "\n".join(lines)


def render_lines(period: Period, effective: bool = False) -> str:
    lines = period.effective_lines() if effective else period.bill_lines
    title = "有效账单（含更正）" if effective else "原始账单（已冻结）"
    head = f"  {title}：{period.period_id}  合计 {period.total_cents() if effective else sum(l.amount_cents for l in lines)} 分"
    rows = [head]
    for l in lines:
        rows.append(
            f"    {_hhmm(l.start)}-{_hhmm(l.end)}  {l.pod_id:<10} "
            f"{CATEGORY_CN[l.category]:<4} {l.seconds:>5}s  "
            f"费率{l.rate_cents_per_min}分/分  金额 {l.amount_cents} 分"
        )
    return "\n".join(rows)


def render_voucher(voucher: AdjustmentVoucher) -> str:
    rows = [
        f"更正凭证 {voucher.voucher_id}（账期 {voucher.period_id}，"
        f"原因：{voucher.reason}）净额 {voucher.net_delta_cents} 分",
    ]
    for ch in voucher.line_changes:
        b = ch.before
        a = ch.after
        before = f"{CATEGORY_CN[b.category]}/{b.pod_id}/{b.amount_cents}分" if b else "无"
        after = f"{CATEGORY_CN[a.category]}/{a.pod_id}/{a.amount_cents}分" if a else "撤销"
        rows.append(f"    {ch.segment_id}: {before}  ->  {after}")
    for sid, old, new in voucher.segment_annotations:
        rows.append(f"    [附注] {sid} 切片类别: {old} -> {new}")
    return "\n".join(rows)


def assert_no_double_charge(periods: list[Period]) -> None:
    """结构不变量校验：有效账单中的任意两条计费行时间上不得重叠。"""
    for period in periods:
        rows = sorted(period.effective_lines(), key=lambda l: l.start)
        for a, b in zip(rows, rows[1:]):
            assert a.end <= b.start, f"重复收费！{a.segment_id} 与 {b.segment_id} 重叠"
    print("校验通过：同一时段不存在两笔计费（半开区间互不重叠）")


def dump_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default),
        encoding="utf-8",
    )


def _json_default(obj):
    if isinstance(obj, datetime):
        return obj.isoformat()
    if hasattr(obj, "__dict__"):
        return {k: v for k, v in obj.__dict__.items()}
    if isinstance(obj, (tuple, set, frozenset)):
        return list(obj)
    raise TypeError(f"不可序列化: {type(obj)}")
