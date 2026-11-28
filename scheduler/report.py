"""文本报告：时间线渲染、预约清单、无法兑现清单、预热台账。"""

from __future__ import annotations

from .model import BlockType, Reservation, ReservationStatus
from .simulator import Simulator
from .scheduler import Scheduler

_GLYPH = {
    BlockType.WARMUP: "W",
    BlockType.WORK: "█",
    BlockType.MAINTENANCE: "M",
}


def fmt_time(t: int, base: int = 0) -> str:
    """分钟数转 HH:MM（base 为当天零点对应的分钟数）。"""
    x = base + t
    return f"{x // 60:02d}:{x % 60:02d}"


def render_timeline(
    sched: Scheduler,
    device_id: str,
    start: int,
    end: int,
    cell_minutes: int = 5,
    base: int = 0,
) -> str:
    """渲染单设备 ASCII 时间线，每个字符代表 cell_minutes 分钟。"""
    tl = sched.timeline_of(device_id)
    cells = (end - start) // cell_minutes
    grid = ["·"] * cells
    owner: list[str | None] = [None] * cells
    for b in tl.blocks:
        i0 = max(0, (b.start - start) // cell_minutes)
        i1 = min(cells, (b.end - start + cell_minutes - 1) // cell_minutes)
        for i in range(i0, i1):
            grid[i] = _GLYPH[b.type]
            owner[i] = b.reservation_id

    header_nums, header_ticks = [], []
    for i in range(cells + 1):
        t = start + i * cell_minutes
        if t % 60 == 0:
            label = fmt_time(t, base)
            header_nums.append(f"{label:^{cell_minutes * 2}}"[: cell_minutes * 2])
            header_ticks.append("|" + " " * (cell_minutes * 2 - 1))
        else:
            header_nums.append(" " * (cell_minutes * 2))
            header_ticks.append(" " * (cell_minutes * 2))
    ruler_num = "".join(header_nums).rstrip()
    ruler_tick = "".join(header_ticks).rstrip()
    bar = "".join(
        (ch * cell_minutes) if ch != "·" else ("·" + " " * (cell_minutes - 1))
        for ch in grid
    ).rstrip()

    lines = [
        f"设备 {device_id} 时间线（每字符 {cell_minutes} 分钟；"
        "█=作业 W=预热 M=维修 ·=空闲）",
        ruler_num,
        ruler_tick,
        bar,
    ]
    # 块归属明细
    for b in tl.blocks:
        if b.end <= start or b.start >= end:
            continue
        if b.type is BlockType.MAINTENANCE:
            who = "维修"
        else:
            r = sched.reservations[b.reservation_id]
            who = f"{b.reservation_id} {r.user} {r.kind.label}"
        lines.append(
            f"  {fmt_time(b.start, base)}-{fmt_time(b.end, base)} "
            f"{b.type.value:11s} {who}"
        )
    return "\n".join(lines)


def print_reservations(sched: Scheduler, device_id: str, base: int = 0) -> None:
    print(f"\n=== 设备 {device_id} 预约清单 ===")
    for r in sched.reservations_of(device_id):
        work = ", ".join(
            f"{fmt_time(s, base)}-{fmt_time(e, base)}" for s, e in r.work_segments
        ) or "—"
        warm = ", ".join(
            f"{fmt_time(s, base)}-{fmt_time(e, base)}" for s, e in r.warmup_segments
        ) or "无"
        print(
            f"{r.reservation_id:>4} | {r.user:<6} | {r.kind.label} | "
            f"窗口 {fmt_time(r.window_start, base)}-{fmt_time(r.window_end, base)} "
            f"需{r.duration:>3}分 | 状态 {r.status.value:13s} | 作业段 {work} | 预热 {warm}"
        )
        if r.status in (ReservationStatus.UNFULFILLABLE, ReservationStatus.REJECTED):
            print(f"       └─ {r.detail}")


def print_warmup_ledger(sim: Simulator, device_id: str, base: int = 0) -> None:
    print(f"\n=== 设备 {device_id} 预热归属台账 ===")
    rows = sim.warmup_ownership(device_id)
    if not rows:
        print("  （无预热记录）")
    for row in rows:
        print(
            f"  {fmt_time(row['start'], base)}-{fmt_time(row['end'], base)} "
            f"{row['minutes']:>2} 分钟 -> 预约 {row['reservation_id']} "
            f"（{row['user']}，{row['kind'].label}）"
        )


def print_unfulfillable(sim: Simulator, base: int = 0) -> None:
    rows = sim.unfulfillable_report()
    print("\n=== 因连续时间不足无法兑现/被拒的预约 ===")
    if not rows:
        print("  （无）")
    for r in rows:
        print(
            f"  {r.reservation_id}（{r.user}，{r.kind.label}）窗口 "
            f"{fmt_time(r.window_start, base)}-{fmt_time(r.window_end, base)} "
            f"需 {r.duration} 分：{r.detail}"
        )


def print_holder(sim: Simulator, device_id: str, t: int, base: int = 0) -> None:
    snap = sim.holder_at(device_id, t)
    print(
        f"  t={fmt_time(t, base)} 状态={snap.state.value:9s} "
        f"持有者={snap.holder_reservation_id or '-':>4} "
        f"({snap.holder_user or '无人'}) {snap.note}"
    )
