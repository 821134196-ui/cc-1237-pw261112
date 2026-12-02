"""领域模型：证据记录、结算切片、账单行与更正凭证。"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional


class Category(str, enum.Enum):
    """时间片结算类别。"""

    OCCUPIED = "OCCUPIED"                       # 实占：两源一致指向同一 Pod
    IDLE_RESERVED = "IDLE_RESERVED"             # 空闲保留：仅有调度回执，驱动无占用
    EVIDENCE_INSUFFICIENT = "EVIDENCE_INSUFFICIENT"  # 证据不足：单边记录或两源冲突
    UNCLAIMED_IDLE = "UNCLAIMED_IDLE"           # 无人认领的空闲：两源均无主张，不计费


# 计费类别：证据不足与无人认领均不得自动出账
BILLABLE_CATEGORIES = frozenset({Category.OCCUPIED, Category.IDLE_RESERVED})


class EvidenceReason(str, enum.Enum):
    DRIVER_ONLY = "DRIVER_ONLY"            # 驱动报占用但无调度回执
    POD_MISMATCH = "POD_MISMATCH"          # 驱动 Pod 与回执持有人不一致
    AMBIGUOUS_SOURCE = "AMBIGUOUS_SOURCE"  # 同一证据源内出现重叠的多方主张


@dataclass(frozen=True)
class DriverSession:
    """驱动本地记录：一次设备占用会话（半开区间）。"""

    record_id: str
    device_id: str
    pod_id: Optional[str]
    start: datetime
    end: datetime
    reported_at: datetime  # 证据到达时间，用于区分准时上报与补报
    # 补报修正：本记录生效时，声明作废的旧记录 ID
    supersedes: tuple[str, ...] = ()


@dataclass(frozen=True)
class DriverSample:
    """驱动心跳采样点：session 之前的原始形态。"""

    device_id: str
    pod_id: Optional[str]
    ts: datetime
    reported_at: datetime


@dataclass(frozen=True)
class ScheduleReceipt:
    """调度回执：调度器授予某 Pod 在 [start, end) 内租用设备。"""

    receipt_id: str
    device_id: str
    pod_id: str
    start: datetime
    end: datetime
    issued_at: datetime
    # 补报修正：本回执生效时，声明作废的旧回执 ID
    supersedes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Segment:
    """时间线上的最小不可再分切片，任一时刻只属于一个切片。"""

    segment_id: str
    device_id: str
    start: datetime
    end: datetime
    category: Category
    driver_pod: Optional[str]      # 该切片内驱动记录指向的 Pod
    receipt_pod: Optional[str]     # 该切片内调度回执指向的 Pod
    reasons: tuple[str, ...]       # 证据不足时的判定原因
    source_ids: tuple[str, ...]    # 贡献证据的记录 ID，便于审计

    @property
    def seconds(self) -> int:
        return int((self.end - self.start).total_seconds())

    @property
    def billed_pod(self) -> Optional[str]:
        if self.category is Category.OCCUPIED:
            return self.driver_pod
        if self.category is Category.IDLE_RESERVED:
            return self.receipt_pod
        return None


@dataclass(frozen=True)
class BillLine:
    """一条计费行，金额为整数分（cents），只从可计费切片生成。"""

    segment_id: str
    device_id: str
    pod_id: str
    category: Category
    start: datetime
    end: datetime
    seconds: int
    rate_cents_per_min: int
    amount_cents: int


@dataclass(frozen=True)
class PricePlan:
    """单设备实例的计价：实占费率与空闲保留费率（分/分钟）。"""

    device_id: str
    occupied_cents_per_min: int
    reserved_cents_per_min: int


@dataclass(frozen=True)
class LineChange:
    """更正凭证中的单行变化：before/after 任一为 None 表示新增或撤销。"""

    segment_id: str
    before: Optional[BillLine]
    after: Optional[BillLine]


@dataclass(frozen=True)
class AdjustmentVoucher:
    """已核对账期的更正凭证：只追加、不改写原始账单。"""

    voucher_id: str
    period_id: str
    device_id: str
    reason: str
    created_at: datetime
    line_changes: tuple[LineChange, ...]
    # 非计费切片（证据不足/无人认领）的类别变迁，仅作审计附注
    segment_annotations: tuple[tuple[str, str, str], ...]

    @property
    def reversing_lines(self) -> tuple[BillLine, ...]:
        """红冲行：对旧计费行取负。"""
        out = []
        for ch in self.line_changes:
            if ch.before is not None:
                out.append(
                    BillLine(
                        segment_id=ch.before.segment_id,
                        device_id=ch.before.device_id,
                        pod_id=ch.before.pod_id,
                        category=ch.before.category,
                        start=ch.before.start,
                        end=ch.before.end,
                        seconds=ch.before.seconds,
                        rate_cents_per_min=ch.before.rate_cents_per_min,
                        amount_cents=-ch.before.amount_cents,
                    )
                )
        return tuple(out)

    @property
    def new_lines(self) -> tuple[BillLine, ...]:
        return tuple(ch.after for ch in self.line_changes if ch.after is not None)

    @property
    def net_delta_cents(self) -> int:
        return sum(line.amount_cents for line in self.new_lines) - sum(
            ch.before.amount_cents for ch in self.line_changes if ch.before is not None
        )
