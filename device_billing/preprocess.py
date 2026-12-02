"""证据预处理：驱动心跳聚合成会话、同 Pod 相邻区间合并。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Iterable, Optional

from .model import DriverSample, DriverSession


def sessions_from_samples(
    samples: Iterable[DriverSample],
    heartbeat_interval: timedelta,
    grace: Optional[timedelta] = None,
) -> tuple[DriverSession, ...]:
    """把驱动心跳采样聚合成占用会话。

    规则：
    - ``pod_id=None`` 的采样表示驱动观察到设备空闲，不生成会话；
    - 同设备相邻采样指向同一 Pod、且间隔不超过
      ``heartbeat_interval + grace`` 时合并为同一会话，断档则拆开；
    - 会话端点按采样点外延半个心跳间隔（半开区间）。相邻 Pod 的会话
      在重分配边界恰好首尾相接，不产生重叠也不留缝。
    """
    grace = grace or timedelta(0)
    by_device: dict[str, list[DriverSample]] = {}
    for s in samples:
        by_device.setdefault(s.device_id, []).append(s)

    sessions: list[DriverSession] = []
    half = heartbeat_interval / 2

    for device_id, rows in by_device.items():
        rows.sort(key=lambda s: s.ts)
        cur_pod: Optional[str] = None
        cur_start: Optional[datetime] = None
        cur_end: Optional[datetime] = None
        last_ts: Optional[datetime] = None
        last_reported: Optional[datetime] = None
        seq = 0

        def flush() -> None:
            nonlocal seq, cur_pod, cur_start, cur_end
            if (
                cur_pod is not None
                and cur_start is not None
                and cur_end is not None
                and cur_end > cur_start
            ):
                seq += 1
                sessions.append(
                    DriverSession(
                        record_id=f"{device_id}-drv-{seq}",
                        device_id=device_id,
                        pod_id=cur_pod,
                        start=cur_start,
                        end=cur_end,
                        reported_at=last_reported or cur_end,
                    )
                )
            cur_pod, cur_start, cur_end = None, None, None

        for s in rows:
            if s.pod_id is None:
                flush()
                last_ts, last_reported = s.ts, s.reported_at
                continue

            gap_ok = (
                last_ts is not None
                and s.ts - last_ts <= heartbeat_interval + grace
            )
            if cur_pod == s.pod_id and gap_ok:
                cur_end = s.ts + half  # 延续同一会话
            else:
                flush()
                cur_pod = s.pod_id
                cur_start = s.ts - half
                cur_end = s.ts + half
            last_ts = s.ts
            last_reported = s.reported_at
        flush()
    return tuple(sessions)


def merge_by_pod(
    intervals: Iterable[tuple[datetime, datetime, str, str]],
) -> tuple[tuple[datetime, datetime, frozenset[str], frozenset[str]], ...]:
    """合并同一证据源内同 Pod 的相邻/重叠区间。

    入参元素为 ``(start, end, pod_id, source_id)``；
    出参元素为 ``(start, end, pods, source_ids)``。

    不同 Pod 的区间重叠时不合并，输出切片的 ``pods`` 含多个 Pod，
    由结算阶段判定为 ``AMBIGUOUS_SOURCE``（证据不足）。
    同一时间点先收尾后开始，使相邻区间首尾相接而非重叠。
    """
    events: list[tuple[datetime, int, str, str]] = []
    for start, end, pod, sid in intervals:
        if end <= start:
            continue
        events.append((start, +1, pod, sid))
        events.append((end, -1, pod, sid))
    events.sort(key=lambda e: (e[0], e[1]))

    pod_count: dict[str, int] = {}
    active_sources: set[str] = set()
    out: list[tuple[datetime, datetime, frozenset[str], frozenset[str]]] = []
    seg_start: Optional[datetime] = None
    prev: Optional[datetime] = None

    for ts, delta, pod, sid in events:
        if seg_start is not None and prev is not None and ts > prev and pod_count:
            pods, srcs = frozenset(pod_count), frozenset(active_sources)
            # 相邻切片的 Pod 集合一致即合并（首尾相接的同 Pod 区间），来源取并集
            if out and out[-1][1] == seg_start and out[-1][2] == pods:
                prev_start, _prev_end, prev_pods, prev_srcs = out.pop()
                out.append((prev_start, ts, prev_pods, prev_srcs | srcs))
            else:
                out.append((seg_start, ts, pods, srcs))
        if delta == +1:
            pod_count[pod] = pod_count.get(pod, 0) + 1
            active_sources.add(sid)
        else:
            pod_count[pod] -= 1
            if pod_count[pod] == 0:
                del pod_count[pod]
            active_sources.discard(sid)
        seg_start = ts
        prev = ts
    return tuple(out)
