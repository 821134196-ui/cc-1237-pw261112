"""设备用量结算服务。

证据来源：
- 驱动本地记录 DriverSession：设备驱动/插件在节点上记录的物理占用会话；
- 调度回执 ScheduleReceipt：调度器下发的设备租用回执，代表预留关系。

两类证据统一为半开区间 [start, end)，按设备实例合并后切分时间线，
逐片分类为实占 / 空闲保留 / 证据不足 / 无人认领空闲，再按账期出账。
"""

from .billing import BillLine, Ledger, Period, PricePlan, charge_cents
from .model import (
    Category,
    DriverSession,
    DriverSample,
    AdjustmentVoucher,
    LineChange,
    ScheduleReceipt,
    Segment,
)
from .preprocess import merge_by_pod, sessions_from_samples
from .reconcile import reconcile_device, segment_fingerprint

__all__ = [
    "Category",
    "DriverSession",
    "DriverSample",
    "ScheduleReceipt",
    "Segment",
    "BillLine",
    "PricePlan",
    "Ledger",
    "Period",
    "AdjustmentVoucher",
    "LineChange",
    "reconcile_device",
    "segment_fingerprint",
    "merge_by_pod",
    "sessions_from_samples",
    "charge_cents",
]
