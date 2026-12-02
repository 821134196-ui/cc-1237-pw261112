"""结算服务单元测试。"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from device_billing import (
    Category,
    DriverSample,
    DriverSession,
    Ledger,
    PricePlan,
    ScheduleReceipt,
    charge_cents,
    merge_by_pod,
    reconcile_device,
    segment_fingerprint,
    sessions_from_samples,
)

UTC = timezone.utc
T = lambda h, m=0: datetime(2026, 12, 1, h, m, tzinfo=UTC)  # noqa: E731


def drv(rid, pod, s, e, reported=None, supersedes=()):
    return DriverSession(rid, "gpu-7", pod, s, e, reported or e, supersedes)


def rcp(rid, pod, s, e):
    return ScheduleReceipt(rid, "gpu-7", pod, s, e, issued_at=s)


PLAN = PricePlan("gpu-7", occupied_cents_per_min=100, reserved_cents_per_min=20)


class PreprocessTests(unittest.TestCase):
    def test_merge_adjacent_same_pod(self):
        iv = merge_by_pod([(T(1), T(2), "a", "s1"), (T(2), T(3), "a", "s2")])
        self.assertEqual(len(iv), 1)
        self.assertEqual(iv[0][0], T(1))
        self.assertEqual(iv[0][1], T(3))
        self.assertEqual(iv[0][2], frozenset({"a"}))
        self.assertEqual(iv[0][3], frozenset({"s1", "s2"}))

    def test_merge_keeps_overlapping_distinct_pods(self):
        iv = merge_by_pod([(T(1), T(3), "a", "s1"), (T(2), T(4), "b", "s2")])
        # [1,2) 单 Pod，[2,3) 双 Pod，[3,4) 单 Pod
        self.assertEqual([(x[0], x[1], set(x[2])) for x in iv], [
            (T(1), T(2), {"a"}), (T(2), T(3), {"a", "b"}), (T(3), T(4), {"b"}),
        ])

    def test_sessions_from_samples_rotation(self):
        samples = [
            DriverSample("gpu-7", "pod-a", T(1), T(1)),
            DriverSample("gpu-7", "pod-a", T(1, 30), T(1, 30)),
            DriverSample("gpu-7", "pod-b", T(2), T(2)),
            DriverSample("gpu-7", "pod-b", T(2, 30), T(2, 30)),
        ]
        sessions = sessions_from_samples(samples, timedelta(minutes=30))
        self.assertEqual(len(sessions), 2)
        s1, s2 = sessions
        self.assertEqual(s1.pod_id, "pod-a")
        self.assertEqual(s2.pod_id, "pod-b")
        # 半开区间首尾相接，无重叠无缝隙
        self.assertEqual(s1.end, s2.start)

    def test_sessions_gap_splits(self):
        samples = [
            DriverSample("gpu-7", "pod-a", T(1), T(1)),
            DriverSample("gpu-7", "pod-a", T(3), T(3)),
        ]
        sessions = sessions_from_samples(
            samples, timedelta(minutes=30), grace=timedelta(0)
        )
        self.assertEqual(len(sessions), 2)


class ReconcileTests(unittest.TestCase):
    def test_four_categories_and_full_partition(self):
        segs = reconcile_device(
            "gpu-7", T(0), T(10),
            driver_sessions=(
                drv("d1", "pod-a", T(1), T(2)),                 # 实占
                drv("d2", "pod-a", T(5), T(6)),                 # 驱动单边
                drv("d3", "pod-x", T(7, 30), T(8, 30)),         # Pod 冲突
            ),
            receipts=(
                rcp("r1", "pod-a", T(1), T(2)),
                rcp("r2", "pod-b", T(3), T(4)),                 # 空闲保留
                rcp("r3", "pod-a", T(7), T(8)),
            ),
        )
        cats = {s.category for s in segs}
        self.assertEqual(
            cats,
            {
                Category.OCCUPIED,
                Category.IDLE_RESERVED,
                Category.EVIDENCE_INSUFFICIENT,
                Category.UNCLAIMED_IDLE,
            },
        )
        # 全覆盖且互不重叠
        self.assertEqual(segs[0].start, T(0))
        self.assertEqual(segs[-1].end, T(10))
        for a, b in zip(segs, segs[1:]):
            self.assertEqual(a.end, b.start)

        by_time = {(s.start, s.end): s for s in segs}
        self.assertEqual(by_time[(T(1), T(2))].billed_pod, "pod-a")
        self.assertEqual(by_time[(T(3), T(4))].billed_pod, "pod-b")
        mismatch = by_time[(T(7, 30), T(8))]
        self.assertIn("POD_MISMATCH", mismatch.reasons)
        self.assertIsNone(mismatch.billed_pod)
        driver_only = by_time[(T(5), T(6))]
        self.assertIn("DRIVER_ONLY", driver_only.reasons)

    def test_ambiguous_source_is_insufficient(self):
        segs = reconcile_device(
            "gpu-7", T(0), T(2),
            driver_sessions=(
                drv("d1", "pod-a", T(0), T(2)),
                drv("d2", "pod-b", T(1), T(2)),
            ),
            receipts=(),
        )
        overlap = next(s for s in segs if s.start == T(1))
        self.assertEqual(overlap.category, Category.EVIDENCE_INSUFFICIENT)
        self.assertIn("AMBIGUOUS_SOURCE", overlap.reasons)

    def test_window_clipping(self):
        segs = reconcile_device(
            "gpu-7", T(2), T(4),
            driver_sessions=(drv("d1", "pod-a", T(1), T(5)),),
            receipts=(),
        )
        self.assertEqual(segs[0].start, T(2))
        self.assertEqual(segs[-1].end, T(4))

    def test_no_slice_is_billed_twice(self):
        # 结构不变量：任意切片最多一个计费 Pod，且切片两两不重叠
        segs = reconcile_device(
            "gpu-7", T(0), T(10),
            driver_sessions=(drv("d1", "pod-a", T(1), T(9)),),
            receipts=(
                rcp("r1", "pod-a", T(0), T(5)),
                rcp("r2", "pod-b", T(5), T(10)),
            ),
        )
        billed = [s for s in segs if s.billed_pod is not None]
        for s in billed:
            self.assertIsInstance(s.billed_pod, str)
        for a, b in zip(segs, segs[1:]):
            self.assertLessEqual(a.end, b.start)


class BillingTests(unittest.TestCase):
    def test_charge_rounding_half_up(self):
        self.assertEqual(charge_cents(90, 100), 150)      # 1.5 分钟
        self.assertEqual(charge_cents(30, 10), 5)         # 0.5 分钟进位
        self.assertEqual(charge_cents(0, 100), 0)

    def _ledger(self):
        return Ledger({"gpu-7": PLAN})

    def test_finalize_freezes_bill_lines(self):
        ledger = self._ledger()
        p = ledger.open_period(
            "p1", "gpu-7", T(0), T(4),
            driver_sessions=(drv("d1", "pod-a", T(1), T(2)),),
            receipts=(rcp("r1", "pod-a", T(1), T(2)), rcp("r2", "pod-b", T(3), T(4))),
        )
        snapshot = tuple(p.bill_lines)
        ledger.finalize_period("p1", T(5))
        with self.assertRaises(ValueError):
            ledger.refresh_open_period("p1", driver_sessions=())
        self.assertEqual(tuple(p.bill_lines), snapshot)

    def test_late_evidence_voucher_and_neighbor_invariance(self):
        ledger = self._ledger()
        # 两个邻接账期
        p1 = ledger.open_period(
            "p1", "gpu-7", T(0), T(4),
            driver_sessions=(),
            receipts=(rcp("r1", "pod-a", T(1), T(3)),),
        )
        p2 = ledger.open_period(
            "p2", "gpu-7", T(4), T(8),
            driver_sessions=(drv("d2", "pod-b", T(5), T(6)),),
            receipts=(
                rcp("r2", "pod-b", T(5), T(6)),
                rcp("r3", "pod-c", T(7), T(8)),
            ),
        )
        ledger.finalize_period("p1", T(9))
        fp1 = segment_fingerprint(p1.segments)
        ledger.finalize_period("p2", T(9))
        fp2 = segment_fingerprint(p2.segments)
        original_p1_lines = tuple(p1.bill_lines)

        # 补报：pod-a 的驱动记录迟到，p1 内 [1,3) 从空闲保留转为实占
        voucher = ledger.apply_late_evidence(
            "p1",
            late_driver_sessions=(drv("d1-late", "pod-a", T(1), T(3), reported=T(10)),),
            late_receipts=(),
            reason="驱动补报：会话日志延迟上传",
            created_at=T(10),
        )
        self.assertIsNotNone(voucher)

        # 原始账单行冻结未改写
        self.assertEqual(tuple(p1.bill_lines), original_p1_lines)
        # 凭证含红冲与补记，净额 = 实占 - 空闲保留
        reversing = voucher.reversing_lines
        self.assertTrue(all(line.amount_cents < 0 for line in reversing))
        self.assertTrue(all(line.amount_cents > 0 for line in voucher.new_lines))
        self.assertEqual(
            voucher.net_delta_cents,
            charge_cents(2 * 3600, 100) - charge_cents(2 * 3600, 20),
        )
        # 有效账单反映更正后的结果
        eff = p1.effective_lines()
        self.assertEqual({line.category for line in eff}, {Category.OCCUPIED})

        # 邻接账期 p2 指纹与账单完全不变
        self.assertEqual(segment_fingerprint(p2.segments), fp2)
        self.assertEqual(segment_fingerprint(p1.segments) != fp1, True)

    def test_irrelevant_late_evidence_emits_no_voucher(self):
        ledger = self._ledger()
        ledger.open_period(
            "p1", "gpu-7", T(0), T(4),
            driver_sessions=(drv("d1", "pod-a", T(1), T(2)),),
            receipts=(rcp("r1", "pod-a", T(1), T(2)),),
        )
        ledger.finalize_period("p1", T(5))
        # 重复证据不改变切片内容
        voucher = ledger.apply_late_evidence(
            "p1",
            late_driver_sessions=(drv("d1-dup", "pod-a", T(1), T(2), reported=T(6)),),
            late_receipts=(),
            reason="重复上报",
            created_at=T(6),
        )
        self.assertIsNone(voucher)
        self.assertEqual(ledger.get_period("p1").vouchers, [])

    def test_late_evidence_resolves_conflict(self):
        ledger = self._ledger()
        ledger.open_period(
            "p1", "gpu-7", T(0), T(3),
            driver_sessions=(drv("d-bad", "pod-x", T(1), T(2)),),
            receipts=(rcp("r1", "pod-a", T(1), T(2)),),
        )
        ledger.finalize_period("p1", T(4))
        p = ledger.get_period("p1")
        # 冲突期无账单
        self.assertEqual(p.total_cents(), 0)

        voucher = ledger.apply_late_evidence(
            "p1",
            late_driver_sessions=(
                drv(
                    "d-fix", "pod-a", T(1), T(2),
                    reported=T(5), supersedes=("d-bad",),
                ),
            ),
            late_receipts=(),
            reason="驱动修正：错误 pod 标记已纠正，d-bad 作废",
            created_at=T(5),
        )
        self.assertIsNotNone(voucher)
        eff = p.effective_lines()
        self.assertEqual(len(eff), 1)
        self.assertEqual(eff[0].pod_id, "pod-a")
        self.assertEqual(eff[0].category, Category.OCCUPIED)
        # 类别变迁有审计附注
        self.assertTrue(
            any(a[2] == Category.OCCUPIED.value for a in voucher.segment_annotations)
        )

    def test_repeated_late_evidence_uses_finalized_baseline(self):
        ledger = self._ledger()
        ledger.open_period(
            "p1", "gpu-7", T(0), T(4),
            driver_sessions=(),
            receipts=(rcp("r1", "pod-a", T(1), T(2)),),
        )
        ledger.finalize_period("p1", T(5))
        p = ledger.get_period("p1")
        base_lines = tuple(p.bill_lines)

        # 第一次补报：空闲保留 -> 实占
        v1 = ledger.apply_late_evidence(
            "p1",
            late_driver_sessions=(drv("d1", "pod-a", T(1), T(2), reported=T(6)),),
            late_receipts=(),
            reason="首次补报",
            created_at=T(6),
        )
        self.assertIsNotNone(v1)
        # 第二次补报与已生效事实等价（不同 record_id、相同切片内容），幂等无凭证
        v2 = ledger.apply_late_evidence(
            "p1",
            late_driver_sessions=(drv("d1-dup", "pod-a", T(1), T(2), reported=T(7)),),
            late_receipts=(),
            reason="重复补报",
            created_at=T(7),
        )
        self.assertIsNone(v2)
        self.assertEqual(len(p.vouchers), 1)
        # 原始冻结行始终未被触碰，红冲基线始终是核对时快照
        self.assertEqual(tuple(p.bill_lines), base_lines)
        self.assertEqual(p.effective_lines()[0].category, Category.OCCUPIED)

    def test_late_evidence_rejected_outside_window(self):
        ledger = self._ledger()
        ledger.open_period("p1", "gpu-7", T(0), T(4), (), ())
        ledger.finalize_period("p1", T(5))
        with self.assertRaises(ValueError):
            ledger.apply_late_evidence(
                "p1",
                late_driver_sessions=(drv("d-x", "pod-a", T(4), T(5)),),
                late_receipts=(),
                reason="越界补报",
                created_at=T(6),
            )


class StorageTests(unittest.TestCase):
    def test_json_snapshot_roundtrip(self):
        from pathlib import Path
        import tempfile
        from device_billing.storage import save_ledger, load_ledger

        ledger = Ledger({"gpu-7": PLAN})
        ledger.open_period(
            "p1", "gpu-7", T(0), T(4),
            driver_sessions=(drv("d1", "pod-a", T(1), T(2)),),
            receipts=(rcp("r1", "pod-a", T(1), T(2)),),
        )
        ledger.finalize_period("p1", T(5))
        ledger.apply_late_evidence(
            "p1",
            late_driver_sessions=(drv("d2", "pod-a", T(2), T(3), reported=T(6)),),
            late_receipts=(),
            reason="补报",
            created_at=T(6),
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.json"
            save_ledger(ledger, path)
            restored = load_ledger(path)

        p_old = ledger.get_period("p1")
        p_new = restored.get_period("p1")
        self.assertEqual(p_new.status, "FINALIZED")
        self.assertEqual(p_new.bill_lines, p_old.bill_lines)
        self.assertEqual(p_new.total_cents(), p_old.total_cents())
        self.assertEqual(len(p_new.vouchers), len(p_old.vouchers))
        self.assertEqual(
            p_new.vouchers[0].net_delta_cents,
            p_old.vouchers[0].net_delta_cents,
        )
        self.assertEqual(segment_fingerprint(p_new.segments),
                         segment_fingerprint(p_old.segments))


if __name__ == "__main__":
    unittest.main()
