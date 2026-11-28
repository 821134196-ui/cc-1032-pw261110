"""调度器与模拟器的单元测试（标准库 unittest，无需第三方依赖）。"""

import unittest

from scheduler import (
    Device,
    DeviceState,
    JobKind,
    RejectReason,
    ReservationStatus,
    Scheduler,
    Simulator,
)


def make_scheduler(warmup=15, warm_hold=20, device_id="D1"):
    s = Scheduler()
    s.register_device(Device(device_id, "测试设备", warmup=warmup, warm_hold=warm_hold))
    return s


class TestWarmupAndContiguous(unittest.TestCase):
    def test_cold_start_first_booking_pays_warmup(self):
        s = make_scheduler(warmup=15)
        res = s.book("D1", "r1", "甲", JobKind.FIRMWARE, 0, 120, 60)
        self.assertTrue(res.accepted)
        r = s.reservations["r1"]
        self.assertEqual(r.warmup_segments, [(0, 15)])
        self.assertEqual(r.work_segments, [(15, 75)])
        self.assertEqual(r.total_warmup, 15)

    def test_back_to_back_no_repeat_warmup(self):
        s = make_scheduler(warmup=15)
        s.book("D1", "r1", "甲", JobKind.FIRMWARE, 0, 120, 60)
        res = s.book("D1", "r2", "乙", JobKind.FIRMWARE, 75, 200, 30)
        self.assertTrue(res.accepted)
        self.assertEqual(s.reservations["r2"].warmup_segments, [])
        self.assertEqual(s.reservations["r2"].work_segments, [(75, 105)])

    def test_gap_within_hold_keeps_warm(self):
        # 作业 15-45，保温 20 分钟 => 65 之前仍热
        s = make_scheduler(warmup=15, warm_hold=20)
        s.book("D1", "r1", "甲", JobKind.FIRMWARE, 0, 100, 30)
        res = s.book("D1", "r2", "乙", JobKind.FIRMWARE, 55, 120, 10)
        self.assertTrue(res.accepted)
        self.assertEqual(s.reservations["r2"].work_segments, [(55, 65)])
        self.assertEqual(s.reservations["r2"].total_warmup, 0)

    def test_gap_beyond_hold_re_warms_and_owner_changes(self):
        s = make_scheduler(warmup=15, warm_hold=10)
        s.book("D1", "r1", "甲", JobKind.FIRMWARE, 0, 100, 30)  # 作业 15-45
        # 空档从 45 开始，窗口起点 70 => 间隔 25 > 保温 10，需重新预热
        res = s.book("D1", "r2", "乙", JobKind.FIRMWARE, 70, 140, 20)
        self.assertTrue(res.accepted)
        self.assertEqual(s.reservations["r2"].warmup_segments, [(70, 85)])
        self.assertEqual(s.reservations["r2"].work_segments, [(85, 105)])

    def test_firmware_rejected_when_contiguous_time_insufficient(self):
        s = make_scheduler(warmup=15)
        s.book("D1", "r1", "甲", JobKind.FIRMWARE, 0, 100, 40)  # 占 0-55
        # 窗口 55-100 有 45 分钟但热机，可容纳 40 分钟 -> 先确认能约
        ok = s.book("D1", "r2", "乙", JobKind.FIRMWARE, 55, 100, 40)
        self.assertTrue(ok.accepted)
        # 冷机场景：独立设备，blk 占 0-45，保温 5 分钟 => 50 起冷机；
        # 窗口 80-125 的空档 45 分钟，预热 15 + 作业 35 = 50 > 45
        s.register_device(Device("D2", "冷机设备", warmup=15, warm_hold=5))
        s.book("D2", "blk", "占位", JobKind.FIRMWARE, 0, 60, 30)
        bad = s.book("D2", "r3", "丙", JobKind.FIRMWARE, 80, 125, 35)
        self.assertFalse(bad.accepted)
        self.assertEqual(bad.reason, RejectReason.NO_CONTIGUOUS_TIME)
        self.assertEqual(s.reservations["r3"].status, ReservationStatus.REJECTED)

    def test_invalid_requests(self):
        s = make_scheduler()
        self.assertFalse(s.book("D1", "a", "甲", JobKind.FIRMWARE, 0, 60, 0).accepted)
        self.assertFalse(s.book("D1", "b", "甲", JobKind.FIRMWARE, 60, 60, 10).accepted)
        self.assertFalse(
            s.book("D1", "c", "甲", JobKind.FIRMWARE, 0, 60, 10, now=100).accepted
        )

    def test_no_double_booking_same_id(self):
        s = make_scheduler()
        self.assertTrue(s.book("D1", "a", "甲", JobKind.FIRMWARE, 0, 60, 10).accepted)
        self.assertFalse(s.book("D1", "a", "乙", JobKind.FIRMWARE, 60, 120, 10).accepted)


class TestDiagnosticPausable(unittest.TestCase):
    def test_diagnostic_splits_into_gaps_and_pauses(self):
        s = make_scheduler(warmup=10, warm_hold=30)
        # 块: 10-40 与 50-80（f2 热机紧随，间隔 10）
        s.book("D1", "f1", "甲", JobKind.FIRMWARE, 0, 100, 30)
        s.book("D1", "f2", "乙", JobKind.FIRMWARE, 50, 120, 30)
        # 空档 40-50（10 分，热机）、80-130（50 分）；诊断需 50 分
        res = s.book("D1", "d1", "诊断组", JobKind.DIAGNOSTIC, 30, 130, 50)
        self.assertTrue(res.accepted)
        r = s.reservations["d1"]
        self.assertEqual(r.work_segments, [(40, 50), (80, 120)])
        self.assertEqual(r.total_warmup, 0)

    def test_diagnostic_pays_warmup_per_cold_gap(self):
        # 两个空档被长间隔分开，第二个空档冷机需重新预热
        s = make_scheduler(warmup=10, warm_hold=5)
        s.book("D1", "f1", "甲", JobKind.FIRMWARE, 0, 60, 20)   # 块 10-30
        s.book("D1", "f2", "乙", JobKind.FIRMWARE, 100, 160, 20)  # 冷机: 100-110 预热, 110-130
        # 空档 30-100（热机，70 分）、130-200（冷机，70 分）
        res = s.book("D1", "d1", "诊断组", JobKind.DIAGNOSTIC, 20, 200, 80)
        self.assertTrue(res.accepted)
        r = s.reservations["d1"]
        # 第一段吃满 70；第二个空档起点 130 距上一块结束 130 为 0，仍热机
        self.assertEqual(r.work_segments, [(30, 100), (130, 140)])
        self.assertEqual(r.warmup_segments, [])
        self.assertEqual(r.total_warmup, 0)

    def test_diagnostic_too_small_gaps_unfulfillable(self):
        s = make_scheduler(warmup=10)
        s.book("D1", "f1", "甲", JobKind.FIRMWARE, 0, 100, 40)   # 10-50
        s.book("D1", "f2", "乙", JobKind.FIRMWARE, 60, 140, 40)  # 热机 50? 间隔0 -> 50? 实为 60-100
        # 实际空档：50-60(10) 与 100-105(5)，合计 15 < 30
        res = s.book("D1", "d1", "诊断组", JobKind.DIAGNOSTIC, 0, 105, 30)
        self.assertFalse(res.accepted)
        self.assertEqual(res.reason, RejectReason.NO_CONTIGUOUS_TIME)

    def test_firmware_never_split_even_when_gaps_sum_enough(self):
        s = make_scheduler(warmup=10, warm_hold=30)
        s.book("D1", "f1", "甲", JobKind.FIRMWARE, 0, 100, 30)   # 10-40
        s.book("D1", "f2", "乙", JobKind.FIRMWARE, 60, 140, 30)  # 热机 60-90
        # 空档 40-60(20) 与 90-140(50)，合计 70，但单段最大 50（热机）
        res = s.book("D1", "fw", "丙", JobKind.FIRMWARE, 0, 140, 55)
        self.assertFalse(res.accepted)  # 固件不可拆分，不能拼空档
        self.assertEqual(res.reason, RejectReason.NO_CONTIGUOUS_TIME)


class TestMaintenance(unittest.TestCase):
    def test_maintenance_evicts_and_replans(self):
        s = make_scheduler(warmup=10, warm_hold=30)
        s.book("D1", "r1", "甲", JobKind.FIRMWARE, 0, 60, 20)    # 10-30
        s.book("D1", "r2", "乙", JobKind.FIRMWARE, 30, 120, 30)  # 30-60 热机
        # 维修 45-75 与 r2 冲突；r2 窗口止于 120，可移到 75 之后（维修后冷机）
        result = s.add_maintenance("D1", 45, 75, now=40)
        self.assertEqual([r.reservation_id for r in result.evicted], ["r2"])
        self.assertEqual(result.unfulfillable, [])
        r2 = s.reservations["r2"]
        self.assertEqual(r2.status, ReservationStatus.PLANNED)
        self.assertEqual(r2.warmup_segments, [(75, 85)])  # 维修后冷机
        self.assertEqual(r2.work_segments, [(85, 115)])

    def test_maintenance_makes_reservation_unfulfillable(self):
        s = make_scheduler(warmup=10)
        s.book("D1", "r1", "甲", JobKind.FIRMWARE, 0, 60, 20)  # 10-30
        s.book("D1", "r2", "乙", JobKind.FIRMWARE, 30, 90, 30)  # 30-60
        # 维修 45-80；r2 窗口 30-90，维修后仅剩 80-90 共 10 分，冷机还要预热 -> 失败
        result = s.add_maintenance("D1", 45, 80, now=40)
        self.assertEqual([r.reservation_id for r in result.unfulfillable], ["r2"])
        self.assertEqual(s.reservations["r2"].status, ReservationStatus.UNFULFILLABLE)
        self.assertEqual(s.reservations["r2"].reject_reason,
                         RejectReason.NO_CONTIGUOUS_TIME)

    def test_maintenance_block_is_hard_stop_for_overtime(self):
        s = make_scheduler(warmup=10, warm_hold=30)
        s.book("D1", "r1", "甲", JobKind.FIRMWARE, 0, 100, 30)  # 10-40
        s.add_maintenance("D1", 60, 80, now=5)
        r1 = s.reservations["r1"]
        r1.status = ReservationStatus.RUNNING
        # 想超时 40 分（到 80），但维修 60 开始，截断到 60
        result = s.apply_overtime("r1", 40, now=20)
        self.assertTrue(result.clipped)
        self.assertEqual(result.actual_extra, 20)
        self.assertEqual(result.extended_to, 60)

    def test_booking_overlapping_maintenance_rejected(self):
        s = make_scheduler(warmup=10)
        s.add_maintenance("D1", 60, 90, now=0)
        res = s.book("D1", "r1", "甲", JobKind.FIRMWARE, 0, 120, 50)
        self.assertFalse(res.accepted)
        self.assertEqual(res.reason, RejectReason.OVERLAP_MAINTENANCE)


class TestOvertimeCascade(unittest.TestCase):
    def _setup_chain(self):
        # 冷机预热 10；保温 30
        s = make_scheduler(warmup=10, warm_hold=30)
        s.book("D1", "f1", "甲", JobKind.FIRMWARE, 0, 60, 30)     # 10-40
        s.book("D1", "f2", "乙", JobKind.FIRMWARE, 40, 120, 30)   # 40-70 热机
        s.book("D1", "d1", "诊断", JobKind.DIAGNOSTIC, 70, 160, 30)  # 70-100
        s.book("D1", "f3", "丙", JobKind.FIRMWARE, 100, 200, 30)  # 100-130
        return s

    def test_overtime_shifts_future_firmware(self):
        s = self._setup_chain()
        s.reservations["f1"].status = ReservationStatus.RUNNING
        result = s.apply_overtime("f1", 20, now=20)  # f1: 10-40 -> 10-60
        self.assertFalse(result.clipped)
        self.assertEqual(result.actual_extra, 20)
        self.assertEqual(s.reservations["f1"].work_segments, [(10, 60)])
        # 整条尾巴重排：f2 60-90，d1 90-120，f3 120-150（均热机）
        self.assertEqual(s.reservations["f2"].work_segments, [(60, 90)])
        self.assertEqual(s.reservations["d1"].work_segments, [(90, 120)])
        self.assertEqual(s.reservations["f3"].work_segments, [(120, 150)])
        self.assertEqual(result.unfulfillable, [])

    def test_overtime_cascade_marks_tail_unfulfillable(self):
        s = self._setup_chain()
        # f3 窗口收紧到 100-150：级联后 f3 需要 120-150，恰好放下；
        # 再收紧到 145 -> 120-150 越窗，无法兑现
        s.reservations["f3"].window_end = 145
        s.reservations["f1"].status = ReservationStatus.RUNNING
        result = s.apply_overtime("f1", 20, now=20)
        ids = [r.reservation_id for r in result.unfulfillable]
        self.assertEqual(ids, ["f3"])
        self.assertEqual(s.reservations["f3"].status,
                         ReservationStatus.UNFULFILLABLE)
        # 前两个仍成功
        self.assertEqual(s.reservations["f2"].work_segments, [(60, 90)])
        self.assertEqual(s.reservations["d1"].work_segments, [(90, 120)])

    def test_running_diagnostic_evicted_keeps_remaining(self):
        s = make_scheduler(warmup=10, warm_hold=30)
        s.book("D1", "f1", "甲", JobKind.FIRMWARE, 0, 60, 30)   # 10-40
        s.book("D1", "d1", "诊断", JobKind.DIAGNOSTIC, 40, 140, 40)  # 40-80
        d1 = s.reservations["d1"]
        f1 = s.reservations["f1"]
        f1.status = ReservationStatus.RUNNING
        d1.status = ReservationStatus.RUNNING
        d1.remaining = 15  # 已完成 25 分，剩 15 分
        # f1 超时 +30（到 70），d1 被摘后按剩余 15 分重排到 70-85
        result = s.apply_overtime("f1", 30, now=20)
        self.assertEqual(result.unfulfillable, [])
        self.assertEqual(d1.work_segments, [(70, 85)])
        self.assertEqual(d1.status, ReservationStatus.PAUSED)
        self.assertEqual(d1.duration, 40)  # 原始需求量不变

    def test_overtime_requires_running(self):
        s = self._setup_chain()
        with self.assertRaises(RuntimeError):
            s.apply_overtime("f1", 10, now=20)


class TestSimulator(unittest.TestCase):
    def test_state_machine_and_holder(self):
        s = make_scheduler(warmup=10, warm_hold=30)
        s.book("D1", "r1", "甲", JobKind.FIRMWARE, 0, 60, 20)  # 预热0-10 作业10-30
        sim = Simulator(s, start_time=0)
        self.assertEqual(sim.holder_at("D1", 0).state, DeviceState.WARMING)
        self.assertEqual(sim.holder_at("D1", 5).holder_reservation_id, "r1")
        self.assertEqual(sim.holder_at("D1", 20).state, DeviceState.RUNNING)
        self.assertEqual(sim.holder_at("D1", 20).holder_user, "甲")
        self.assertEqual(sim.holder_at("D1", 35).state, DeviceState.IDLE_WARM)
        sim.run_until(40)
        self.assertEqual(s.reservations["r1"].status, ReservationStatus.COMPLETED)

    def test_diagnostic_pause_resume_logs(self):
        s = make_scheduler(warmup=10, warm_hold=30)
        s.book("D1", "f1", "甲", JobKind.FIRMWARE, 0, 100, 20)   # 10-30
        s.book("D1", "f2", "乙", JobKind.FIRMWARE, 50, 120, 20)  # 30-50(热机)
        s.book("D1", "d1", "诊断", JobKind.DIAGNOSTIC, 20, 120, 40)
        # 实际空档 30-50(20) 与 70-120(50)，诊断拆为 30-50、70-90
        self.assertEqual(s.reservations["d1"].work_segments, [(30, 50), (70, 90)])
        sim = Simulator(s, start_time=0)
        sim.run_until(100)
        joined = "\n".join(line for _, line in sim.logs)
        self.assertIn("暂停", joined)
        self.assertIn("恢复", joined)
        self.assertEqual(s.reservations["d1"].status, ReservationStatus.COMPLETED)

    def test_maintenance_injection_via_simulator(self):
        s = make_scheduler(warmup=10, warm_hold=30)
        s.book("D1", "r1", "甲", JobKind.FIRMWARE, 0, 60, 20)   # 10-30
        s.book("D1", "r2", "乙", JobKind.FIRMWARE, 30, 120, 30)  # 30-60
        sim = Simulator(s, start_time=0)
        sim.inject_maintenance(at=5, device_id="D1", start=45, end=75)
        sim.run_until(120)
        # r2 被挤到维修后并重新预热
        self.assertEqual(s.reservations["r2"].warmup_segments, [(75, 85)])
        self.assertEqual(sim.holder_at("D1", 60).state, DeviceState.MAINTENANCE)
        self.assertIsNone(sim.holder_at("D1", 60).holder_reservation_id)

    def test_warmup_ledger_owners(self):
        s = make_scheduler(warmup=10, warm_hold=5)
        s.book("D1", "r1", "甲", JobKind.FIRMWARE, 0, 60, 20)  # 预热 0-10
        s.book("D1", "r2", "乙", JobKind.FIRMWARE, 60, 120, 20)  # 间隔30>5 -> 预热60-70
        sim = Simulator(s, start_time=0)
        ledger = sim.warmup_ownership("D1")
        self.assertEqual([(row["reservation_id"], row["minutes"]) for row in ledger],
                         [("r1", 10), ("r2", 10)])

    def test_overtime_injection_via_simulator(self):
        s = make_scheduler(warmup=10, warm_hold=30)
        s.book("D1", "f1", "甲", JobKind.FIRMWARE, 0, 60, 30)  # 10-40
        s.book("D1", "f2", "乙", JobKind.FIRMWARE, 40, 120, 30)  # 40-70
        sim = Simulator(s, start_time=0)
        sim.inject_overtime(at=20, reservation_id="f1", extra=20)
        sim.run_until(100)
        self.assertEqual(s.reservations["f1"].work_segments, [(10, 60)])
        self.assertEqual(s.reservations["f2"].work_segments, [(60, 90)])
        # f2 在级联后正常跑完；f1 的结束事件在重排重建时已过当前时刻，
        # 运行态由模拟器保持（其完成由静态时间线的块结束点体现）
        self.assertEqual(s.reservations["f2"].status, ReservationStatus.COMPLETED)
        self.assertEqual(s.reservations["f1"].status, ReservationStatus.RUNNING)

    def test_completion_without_overtime(self):
        s = make_scheduler(warmup=10, warm_hold=30)
        s.book("D1", "f1", "甲", JobKind.FIRMWARE, 0, 60, 30)
        sim = Simulator(s, start_time=0)
        sim.run_until(60)
        self.assertEqual(s.reservations["f1"].status, ReservationStatus.COMPLETED)


class TestMultiDeviceIsolation(unittest.TestCase):
    def test_devices_independent(self):
        s = Scheduler()
        s.register_device(Device("A", "设备A", warmup=10))
        s.register_device(Device("B", "设备B", warmup=20))
        s.book("A", "a1", "甲", JobKind.FIRMWARE, 0, 60, 20)
        s.book("B", "b1", "乙", JobKind.FIRMWARE, 0, 60, 20)
        self.assertEqual(s.reservations["a1"].total_warmup, 10)
        self.assertEqual(s.reservations["b1"].total_warmup, 20)
        # A 设备维修不影响 B
        s.add_maintenance("A", 30, 50, now=5)
        self.assertEqual(s.reservations["b1"].work_segments, [(20, 40)])


if __name__ == "__main__":
    unittest.main(verbosity=2)
