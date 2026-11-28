#!/usr/bin/env python3
"""端到端演示：一台共享测试设备一天的预约、诊断填空档、维修重排、超时级联。

时间以 08:00 为零点（单位：分钟）。
"""

import os
import sys

# 兼容 `python3 -I`（隔离模式不自动把脚本目录加入 sys.path）
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from scheduler import Device, JobKind, Scheduler
from scheduler.simulator import Simulator
from scheduler.report import (
    fmt_time,
    print_holder,
    print_reservations,
    print_unfulfillable,
    print_warmup_ledger,
    render_timeline,
)

BASE = 8 * 60  # 零点 08:00
T = lambda hh, mm: hh * 60 + mm - BASE  # noqa: E731


def section(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def main() -> None:
    sched = Scheduler()
    dev = Device(device_id="DEV-1", name="共享信号测试仪", warmup=15, warm_hold=20)
    sched.register_device(dev)

    section("一、预约阶段（固件必须连续；诊断可暂停填空档）")
    bookings = [
        # id, 用户, 类型, 窗口起, 窗口止, 作业时长
        ("R-A", "固件组", JobKind.FIRMWARE,   T(8, 0),  T(9, 40), 60),
        ("R-C", "芯片组", JobKind.FIRMWARE,   T(9, 20), T(11, 0), 70),
        # 短固件屏障：紧随 R-C 热机，占 10:30-10:50，无需预热
        ("R-D", "固件组", JobKind.FIRMWARE,   T(10, 30), T(11, 20), 20),
        # 诊断窗口起点早于 R-C，R-C 与屏障 R-D 把窗口切成两个短空档：
        # 80 前的窗口头段 + 170 之后的尾段，单段都放不下 45 分，必须暂停跨段
        ("R-B", "诊断组", JobKind.DIAGNOSTIC, T(9, 0), T(11, 30), 45),
        # 固件窗口内最大连续空档不足 60 分（且不能拼空档），预约被拒
        ("R-E", "新固件组", JobKind.FIRMWARE, T(10, 50), T(11, 40), 60),
        # 维修前仅余 35 分空档，冷机需 15 分预热 + 20 分作业，恰好放下
        ("R-F", "固件组", JobKind.FIRMWARE,   T(11, 40), T(12, 40), 20),
        # 与稍后宣布的维修窗口冲突，重排后窗口内容纳不下 -> 无法兑现
        ("R-G", "芯片组", JobKind.FIRMWARE,   T(12, 40), T(14, 30), 60),
        # 维修后第一个预约：设备冷机，由它承担预热
        ("R-H", "固件组", JobKind.FIRMWARE,   T(14, 0), T(15, 30), 40),
        ("R-J", "芯片组", JobKind.FIRMWARE,   T(15, 0), T(16, 30), 30),
        ("R-K", "诊断组", JobKind.DIAGNOSTIC, T(15, 40), T(16, 40), 20),
        # 窗口只留 25 分，级联后移 25 分即溢出 -> 无法兑现
        ("R-L", "新固件组", JobKind.FIRMWARE, T(16, 0), T(16, 25), 20),
    ]
    for rid, user, kind, ws, we, dur in bookings:
        res = sched.book("DEV-1", rid, user, kind, ws, we, dur, now=T(8, 0))
        flag = "✓" if res.accepted else "✗"
        print(f"  {flag} {rid} {user:<5} {kind.label:<2} 窗口"
              f"[{fmt_time(ws, BASE)},{fmt_time(we, BASE)}) 需{dur:>2}分 -> {res.message}")

    section("二、设备 13:00-14:00 维修提前通知：驱逐冲突预约并重排")
    sim = Simulator(sched, start_time=T(8, 0))
    sim.inject_maintenance(at=T(12, 0), device_id="DEV-1",
                           start=T(13, 0), end=T(14, 0))
    # 运行中注入超时：R-H 作业段 14:15-14:55，在 14:30 报告超时 25 分钟
    sim.inject_overtime(at=T(14, 30), reservation_id="R-H", extra=25)

    section("三、模拟器推进 08:00 -> 17:00（设备状态机事件日志）")
    sim.run_until(T(17, 0))
    sim.print_log()

    section("四、核对：谁握有当前使用权（含预热期间归属）")
    for t in [T(8, 0), T(8, 10), T(8, 30), T(10, 0), T(10, 10), T(11, 10),
              T(12, 20), T(13, 30), T(14, 10), T(14, 30), T(15, 30), T(16, 40)]:
        print_holder(sim, "DEV-1", t, BASE)

    section("五、核对：预热时间归谁")
    print_warmup_ledger(sim, "DEV-1", BASE)

    section("六、时间线总览")
    print(render_timeline(sched, "DEV-1", T(8, 0), T(17, 0),
                          cell_minutes=5, base=BASE))

    print_reservations(sched, "DEV-1", BASE)
    print_unfulfillable(sim, BASE)

    section("七、关键结论自动核对")
    checks = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append(ok)
        print(f"  {'✓' if ok else '✗'} {name} {detail}")

    # 1. 冷机首预约承担预热
    check("冷机后第一个预约 R-A 承担 15 分钟预热",
          sched.reservations["R-A"].total_warmup == 15)
    # 2. 背靠背热机不重复预热
    check("背靠背的 R-C 设备仍热，不承担预热",
          sched.reservations["R-C"].total_warmup == 0)
    # 3. 诊断拆两段填短空档并暂停恢复
    rb = sched.reservations["R-B"]
    check("诊断 R-B 可暂停，拆为多段填入短空档",
          len(rb.work_segments) >= 2,
          f"段={[(fmt_time(s, BASE), fmt_time(e, BASE)) for s, e in rb.work_segments]}")
    # 4. 固件因连续时间不足被拒
    check("固件 R-E 窗口内连续时间不足，预约被拒",
          sched.reservations["R-E"].status.value == "rejected")
    # 5. 维修驱逐后无法兑现
    check("维修驱逐 R-G 后其窗口内无处可移，标记无法兑现",
          sched.reservations["R-G"].status.value == "unfulfillable")
    # 6. 维修后冷机，第一个预约 R-H 承担预热
    check("维修后设备变冷，R-H 重新承担 15 分钟预热",
          sched.reservations["R-H"].total_warmup == 15)
    # 7. 超时级联：后续固件后移
    rh = sched.reservations["R-H"]
    rj = sched.reservations["R-J"]
    check("R-H 超时后实际作业结束于 15:20",
          rh.scheduled_end == T(15, 20), f"end={fmt_time(rh.scheduled_end, BASE)}")
    check("R-J 被超时级联后移到 15:20 之后",
          rj.scheduled_start is not None and rj.scheduled_start >= T(15, 20),
          f"start={fmt_time(rj.scheduled_start or 0, BASE)}")
    # 8. 级联末尾窗口溢出 -> 无法兑现
    check("级联末端 R-L 窗口溢出，标记无法兑现",
          sched.reservations["R-L"].status.value == "unfulfillable")
    # 9. 短固件屏障 R-D 热机紧随，无需预热
    check("屏障 R-D 热机紧随 R-C，不承担预热",
          sched.reservations["R-D"].total_warmup == 0)
    # 10. 使用权核对：预热期间持有者就是承担预热的预约
    snap = sim.holder_at("DEV-1", T(8, 10))
    check("08:10 预热期间使用权持有者为 R-A",
          snap.holder_reservation_id == "R-A" and snap.state.value == "warming")
    # 11. 维修期间无人持有
    snap_m = sim.holder_at("DEV-1", T(13, 30))
    check("13:30 维修期间无人持有使用权",
          snap_m.holder_reservation_id is None and snap_m.state.value == "maintenance")

    print(f"\n结论：{sum(checks)}/{len(checks)} 项核对通过")
    if not all(checks):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
