"""对账核心：合并驱动记录与调度回执，切出互不重叠的结算切片。

切片规则（半开区间，窗口 [window_start, window_end) 内全覆盖）：

============================== ============================================
证据形态                        分类
============================== ============================================
驱动与回执同时指向同一 Pod       OCCUPIED（实占，向该 Pod 计费）
仅调度回执、驱动无占用           IDLE_RESERVED（空闲保留，向持有人计费）
仅驱动记录、无调度回执           EVIDENCE_INSUFFICIENT / DRIVER_ONLY
驱动 Pod 与回执 Pod 不一致       EVIDENCE_INSUFFICIENT / POD_MISMATCH
同一证据源内多方主张重叠         EVIDENCE_INSUFFICIENT / AMBIGUOUS_SOURCE
两源均无主张                     UNCLAIMED_IDLE（不计费）
============================== ============================================

所有切片首尾相接且互不相交，因此同一时刻最多只有一条计费行，
从结构上杜绝两个 Pod 被重复收费。
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from .model import (
    Category,
    DriverSession,
    EvidenceReason,
    ScheduleReceipt,
    Segment,
)
from .preprocess import merge_by_pod


def _clip(
    start: datetime, end: datetime, ws: datetime, we: datetime
) -> Optional[tuple[datetime, datetime]]:
    s, e = max(start, ws), min(end, we)
    return (s, e) if e > s else None


def _drop_superseded(records):
    """剔除被其他记录通过 supersedes 声明作废的记录（修正而非叠加）。"""
    def rid(r):
        return getattr(r, "record_id", None) or getattr(r, "receipt_id")

    dead: set[str] = set()
    for r in records:
        dead.update(r.supersedes)
    return tuple(r for r in records if rid(r) not in dead)


def reconcile_device(
    device_id: str,
    window_start: datetime,
    window_end: datetime,
    driver_sessions: tuple[DriverSession, ...],
    receipts: tuple[ScheduleReceipt, ...],
    id_prefix: str = "",
) -> tuple[Segment, ...]:
    """对单台设备实例在一个对账窗口内做证据合并与切片。"""
    if window_end <= window_start:
        raise ValueError("window_end 必须晚于 window_start")

    driver_sessions = _drop_superseded(driver_sessions)
    receipts = _drop_superseded(receipts)

    for s in driver_sessions:
        if s.device_id != device_id:
            raise ValueError(f"驱动记录 {s.record_id} 不属于设备 {device_id}")
    for r in receipts:
        if r.device_id != device_id:
            raise ValueError(f"调度回执 {r.receipt_id} 不属于设备 {device_id}")

    # 1) 各证据源先裁剪到窗口，再按 Pod 合并（重叠的多方主张保留为多 Pod 集合）
    driver_iv = merge_by_pod(
        (
            (c[0], c[1], s.pod_id or "UNKNOWN", s.record_id)
            for s in driver_sessions
            if (c := _clip(s.start, s.end, window_start, window_end))
        )
    )
    receipt_iv = merge_by_pod(
        (
            (c[0], c[1], r.pod_id, r.receipt_id)
            for r in receipts
            if (c := _clip(r.start, r.end, window_start, window_end))
        )
    )

    # 2) 收集窗口内全部端点，构造最小切片
    endpoints = {window_start, window_end}
    for start, end, _pods, _srcs in (*driver_iv, *receipt_iv):
        endpoints.add(start)
        endpoints.add(end)
    timeline = sorted(endpoints)

    def cover_at(
        t: datetime,
        iv: tuple[tuple[datetime, datetime, frozenset[str], frozenset[str]], ...],
    ) -> tuple[frozenset[str], frozenset[str]]:
        for start, end, pods, srcs in iv:
            if start <= t < end:
                return pods, srcs
        return frozenset(), frozenset()

    # 3) 逐切片分类
    segments: list[Segment] = []
    seq = 0
    for a, b in zip(timeline, timeline[1:]):
        if b <= a:
            continue
        mid = a + (b - a) / 2
        d_pods, d_srcs = cover_at(mid, driver_iv)
        r_pods, r_srcs = cover_at(mid, receipt_iv)

        reasons: list[str] = []
        if len(d_pods) > 1 or len(r_pods) > 1:
            category = Category.EVIDENCE_INSUFFICIENT
            reasons.append(EvidenceReason.AMBIGUOUS_SOURCE.value)
        elif d_pods and r_pods:
            if d_pods == r_pods:
                category = Category.OCCUPIED
            else:
                category = Category.EVIDENCE_INSUFFICIENT
                reasons.append(EvidenceReason.POD_MISMATCH.value)
        elif d_pods:
            category = Category.EVIDENCE_INSUFFICIENT
            reasons.append(EvidenceReason.DRIVER_ONLY.value)
        elif r_pods:
            category = Category.IDLE_RESERVED
        else:
            category = Category.UNCLAIMED_IDLE

        driver_pod = next(iter(d_pods)) if len(d_pods) == 1 else (
            "|".join(sorted(d_pods)) if d_pods else None
        )
        receipt_pod = next(iter(r_pods)) if len(r_pods) == 1 else (
            "|".join(sorted(r_pods)) if r_pods else None
        )

        seq += 1
        segments.append(
            Segment(
                segment_id=f"{id_prefix}{device_id}-seg-{seq:04d}",
                device_id=device_id,
                start=a,
                end=b,
                category=category,
                driver_pod=driver_pod,
                receipt_pod=receipt_pod,
                reasons=tuple(reasons),
                source_ids=tuple(sorted(d_srcs | r_srcs)),
            )
        )
    return tuple(segments)


def segment_fingerprint(segments: tuple[Segment, ...]) -> str:
    """内容指纹：与 segment_id 无关，只取决于时间边界、分类、Pod 与证据。

    账期核对后保存该指纹；补报重算时比对指纹，即可证明邻接的已核对
    账期切片内容没有被改动。
    """
    import hashlib

    h = hashlib.sha256()
    for s in segments:
        # 指纹只覆盖时间边界、分类、Pod 与判定原因，不含证据记录 ID：
        # 重复上报同一事实不应改变账期内容，也不应触发更正凭证。
        row = (
            s.start.isoformat(),
            s.end.isoformat(),
            s.category.value,
            s.driver_pod or "",
            s.receipt_pod or "",
            ",".join(s.reasons),
        )
        h.update("|".join(row).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()
