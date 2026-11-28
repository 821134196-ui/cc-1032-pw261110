"""调度器：预约落位、维修插入、超时级联重排。

排程原则
--------
1. 固件测试（不可暂停）：在申请窗口内寻找第一个能容纳
   「所需预热（若冷机）+ 全量作业」的连续空档，整段放入；
   找不到即拒绝/标记无法兑现。
2. 诊断（可暂停）：贪心遍历窗口内空档逐段填充，每个空档独立判断
   是否需要预热；所有空档加起来仍放不下才算无法兑现。
3. 预热块归属于触发它的预约，且计入该预约占用的连续时间。
4. 维修与超时均采用「先摘除冲突预约块 -> 落锁/延长 -> 按窗口起点
   顺序逐个重排」的确定性级联策略；先重排者优先占用资源。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .model import (
    Block,
    BlockType,
    Device,
    JobKind,
    RejectReason,
    Reservation,
    ReservationStatus,
)
from .timeline import DeviceTimeline

Placement = tuple[list[tuple[int, int]], list[tuple[int, int]]]


@dataclass
class BookingResult:
    accepted: bool
    reservation: Reservation | None = None
    reason: RejectReason | None = None
    message: str = ""


@dataclass
class MaintenanceResult:
    device_id: str
    start: int
    end: int
    evicted: list[Reservation] = field(default_factory=list)
    unfulfillable: list[Reservation] = field(default_factory=list)


@dataclass
class OvertimeResult:
    reservation: Reservation
    requested_extra: int
    actual_extra: int
    extended_to: int
    clipped: bool
    evicted: list[Reservation] = field(default_factory=list)
    unfulfillable: list[Reservation] = field(default_factory=list)


class Scheduler:
    def __init__(self) -> None:
        self.devices: dict[str, DeviceTimeline] = {}
        self.reservations: dict[str, Reservation] = {}

    def register_device(self, device: Device) -> DeviceTimeline:
        if device.device_id in self.devices:
            raise ValueError(f"设备 {device.device_id} 已注册")
        tl = DeviceTimeline(device)
        self.devices[device.device_id] = tl
        return tl

    def timeline_of(self, device_id: str) -> DeviceTimeline:
        try:
            return self.devices[device_id]
        except KeyError:
            raise KeyError(f"未知设备: {device_id}") from None

    # ---- 落位算法（纯计算，不修改时间线） --------------------------------
    def _try_place(
        self,
        tl: DeviceTimeline,
        kind: JobKind,
        window_start: int,
        window_end: int,
        duration: int,
    ) -> Placement | None:
        if kind is JobKind.FIRMWARE:
            return self._place_firmware(tl, window_start, window_end, duration)
        return self._place_diagnostic(tl, window_start, window_end, duration)

    def _place_firmware(
        self, tl: DeviceTimeline, ws: int, we: int, duration: int
    ) -> Placement | None:
        for gs, ge in tl.free_gaps(ws, we):
            warmup = tl.warmup_due_at_planned(gs)
            if ge - gs >= warmup + duration:
                if warmup:
                    return (
                        [(gs + warmup, gs + warmup + duration)],
                        [(gs, gs + warmup)],
                    )
                return ([(gs, gs + duration)], [])
        return None

    def _place_diagnostic(
        self, tl: DeviceTimeline, ws: int, we: int, duration: int
    ) -> Placement | None:
        remaining = duration
        work_segments: list[tuple[int, int]] = []
        warmup_segments: list[tuple[int, int]] = []
        for gs, ge in tl.free_gaps(ws, we):
            warmup = tl.warmup_due_at_planned(gs)
            usable = (ge - gs) - warmup
            if usable <= 0:
                continue  # 空档连预热都放不下，放弃该空档
            take = min(remaining, usable)
            if warmup:
                warmup_segments.append((gs, gs + warmup))
            work_segments.append((gs + warmup, gs + warmup + take))
            remaining -= take
            if remaining == 0:
                return work_segments, warmup_segments
        return None

    def _materialize(
        self,
        tl: DeviceTimeline,
        r: Reservation,
        plan: Placement,
    ) -> None:
        work_segments, warmup_segments = plan
        for s, e in warmup_segments:
            tl.add(Block(s, e, BlockType.WARMUP, r.reservation_id))
        for s, e in work_segments:
            tl.add(Block(s, e, BlockType.WORK, r.reservation_id))
        r.work_segments = list(work_segments)
        r.warmup_segments = list(warmup_segments)
        r.remaining = r.duration
        r.reject_reason = None
        r.detail = ""

    # ---- 预约 ------------------------------------------------------------
    def book(
        self,
        device_id: str,
        reservation_id: str,
        user: str,
        kind: JobKind,
        window_start: int,
        window_end: int,
        duration: int,
        now: int = 0,
    ) -> BookingResult:
        if reservation_id in self.reservations:
            return BookingResult(False, None, None, f"预约号 {reservation_id} 已存在")
        tl = self.timeline_of(device_id)
        if duration <= 0:
            return self._reject_new(
                device_id, reservation_id, user, kind,
                window_start, window_end, duration,
                RejectReason.EMPTY_DURATION, "作业时长必须为正",
            )
        if window_end <= window_start:
            return self._reject_new(
                device_id, reservation_id, user, kind,
                window_start, window_end, duration,
                RejectReason.INVALID_WINDOW, "预约窗口非法（结束不晚于开始）",
            )
        if window_end <= now:
            return self._reject_new(
                device_id, reservation_id, user, kind,
                window_start, window_end, duration,
                RejectReason.WINDOW_CLOSED, f"窗口已在当前时刻 {now} 前关闭",
            )

        r = Reservation(
            reservation_id=reservation_id,
            device_id=device_id,
            user=user,
            kind=kind,
            window_start=window_start,
            window_end=window_end,
            duration=duration,
        )
        # 维修是物理停用的硬窗口，预约不可跨越
        if any(b.is_maintenance for b in tl.blocks_in(window_start, window_end)):
            r.status = ReservationStatus.REJECTED
            r.reject_reason = RejectReason.OVERLAP_MAINTENANCE
            r.detail = f"窗口 [{window_start},{window_end}) 与已锁定的维修窗口冲突，预约不可跨越维修"
            self.reservations[reservation_id] = r
            return BookingResult(False, r, RejectReason.OVERLAP_MAINTENANCE, r.detail)
        effective_start = max(window_start, now)
        plan = self._try_place(tl, kind, effective_start, window_end, duration)
        if plan is None:
            r.status = ReservationStatus.REJECTED
            r.reject_reason = RejectReason.NO_CONTIGUOUS_TIME
            r.detail = (
                f"窗口 [{window_start},{window_end}) 内无法为 {kind.label}作业"
                f"凑出 {duration} 分钟连续时间（含必要预热）"
            )
            self.reservations[reservation_id] = r
            return BookingResult(False, r, RejectReason.NO_CONTIGUOUS_TIME, r.detail)

        self._materialize(tl, r, plan)
        self.reservations[reservation_id] = r
        warm = r.total_warmup
        note = f"，承担预热 {warm} 分钟" if warm else ""
        seg_desc = (
            f"{r.scheduled_start}-{r.scheduled_end}"
            if len(r.work_segments) == 1
            else "段:" + ",".join(f"{s}-{e}" for s, e in r.work_segments)
        )
        return BookingResult(
            True, r, None,
            f"{user} 的{kind.label}预约 {reservation_id} 已排程 {seg_desc}{note}",
        )

    def _reject_new(
        self, device_id, rid, user, kind, ws, we, duration, reason, msg
    ) -> BookingResult:
        r = Reservation(
            reservation_id=rid, device_id=device_id, user=user, kind=kind,
            window_start=ws, window_end=we, duration=duration,
            status=ReservationStatus.REJECTED, reject_reason=reason, detail=msg,
        )
        self.reservations[rid] = r
        return BookingResult(False, r, reason, msg)

    # ---- 维修 ------------------------------------------------------------
    def add_maintenance(
        self, device_id: str, start: int, end: int, now: int = 0
    ) -> MaintenanceResult:
        tl = self.timeline_of(device_id)
        if end <= start:
            raise ValueError("维修窗口非法")
        # 1. 驱逐所有与维修窗口冲突的预约；与维修首尾相邻（块起点==维修结束）
        #    的预约也要驱逐重排——维修后设备冷机，其原先按热机排的时间不再成立
        evicted_ids = sorted({
            b.reservation_id
            for b in tl.blocks
            if b.reservation_id is not None
            and b.start < end
            and b.end > start
        } | {
            b.reservation_id
            for b in tl.blocks
            if b.reservation_id is not None and b.start == end
        })
        evicted = [self.reservations[rid] for rid in evicted_ids]
        for rid in evicted_ids:
            tl.remove_reservation(rid)
        # 2. 维修落锁（维修后设备变冷，由时间线的冷热判定自然体现）
        tl.add_maintenance(start, end)
        # 3. 级联重排
        unfulfillable = self._cascade_replan(tl, evicted, now)
        return MaintenanceResult(device_id, start, end, evicted, unfulfillable)

    # ---- 超时 ------------------------------------------------------------
    def apply_overtime(
        self, reservation_id: str, extra: int, now: int
    ) -> OvertimeResult:
        """运行中的作业超时延长，级联重排后续预约。

        运行中的作业优先握有设备：延长会挤占后续预约的时间，被挤占的
        「整条未来尾巴」全部摘除后按窗口起点顺序重排。维修是不可逾越的
        硬边界（物理停用），延长在维修起点处截断。
        """
        if extra <= 0:
            raise ValueError("超时时长必须为正")
        r = self.reservations.get(reservation_id)
        if r is None:
            raise KeyError(f"未知预约: {reservation_id}")
        if r.status is not ReservationStatus.RUNNING:
            raise RuntimeError(f"预约 {reservation_id} 当前状态 {r.status.value}，不处于运行中")
        tl = self.timeline_of(r.device_id)

        # 当前正在执行的作业段（超时报告时刻允许落在段结束点上）
        current = next(
            (seg for seg in r.work_segments if seg[0] <= now <= seg[1]), None
        )
        if current is None:
            raise RuntimeError(f"时刻 {now} 预约 {reservation_id} 没有进行中的作业段")
        seg_start, seg_end = current
        target_end = seg_end + extra

        # 硬边界：now 之后的第一个维修窗口
        hard_stops = [
            b.start for b in tl.blocks
            if b.is_maintenance and b.start >= now
        ]
        clamped_end = min(target_end, hard_stops[0]) if hard_stops else target_end
        actual_extra = clamped_end - seg_end
        clipped = target_end > clamped_end

        # 先摘除整条未来尾巴（起点不早于 now 的其他预约），再延长自身，
        # 否则延长段会与尚未摘除的后续块在时间线上相撞
        evicted_ids = sorted({
            b.reservation_id
            for b in tl.blocks
            if b.start >= now
            and b.reservation_id is not None
            and b.reservation_id != reservation_id
            and self.reservations[b.reservation_id].status
            is not ReservationStatus.COMPLETED
        })
        evicted = [self.reservations[rid] for rid in evicted_ids]
        for rid in evicted_ids:
            tl.remove_reservation(rid)

        # 延长当前作业段
        tl.remove_reservation(reservation_id)
        new_segments = [
            (seg_start, clamped_end) if seg == current else seg
            for seg in r.work_segments
        ]
        r.work_segments = new_segments
        for s, e in r.warmup_segments:
            tl.add(Block(s, e, BlockType.WARMUP, reservation_id))
        for s, e in new_segments:
            tl.add(Block(s, e, BlockType.WORK, reservation_id))
        if r.kind is JobKind.FIRMWARE:
            r.duration += actual_extra
        else:
            r.remaining += actual_extra

        unfulfillable = self._cascade_replan(tl, evicted, now)
        if clipped:
            r.detail = (
                f"请求超时 {extra} 分钟，受后续块限制实际延长 {actual_extra} 分钟，"
                f"止于 {clamped_end}"
            )
        return OvertimeResult(
            reservation=r,
            requested_extra=extra,
            actual_extra=actual_extra,
            extended_to=clamped_end,
            clipped=clipped,
            evicted=evicted,
            unfulfillable=unfulfillable,
        )

    # ---- 级联重排 ---------------------------------------------------------
    def _cascade_replan(
        self, tl: DeviceTimeline, evicted: list[Reservation], now: int
    ) -> list[Reservation]:
        unfulfillable: list[Reservation] = []
        ordered = sorted(evicted, key=lambda x: (x.window_start, x.reservation_id))
        for r in ordered:
            in_flight_diag = (
                r.kind is JobKind.DIAGNOSTIC
                and r.status in (ReservationStatus.RUNNING, ReservationStatus.PAUSED)
                and r.remaining > 0
            )
            duration = r.remaining if in_flight_diag else r.duration
            r.work_segments = []
            r.warmup_segments = []
            effective_start = max(r.window_start, now)
            plan = self._try_place(
                tl, r.kind, effective_start, r.window_end, duration
            )
            if plan is None:
                r.status = ReservationStatus.UNFULFILLABLE
                r.reject_reason = RejectReason.NO_CONTIGUOUS_TIME
                r.detail = (
                    f"重排失败：窗口 [{r.window_start},{r.window_end}) 内剩余空档"
                    f"无法凑出 {duration} 分钟"
                    + ("连续" if r.kind is JobKind.FIRMWARE else "")
                    + "时间（含必要预热）"
                )
                unfulfillable.append(r)
                continue
            self._materialize(tl, r, plan)
            if in_flight_diag:
                r.status = ReservationStatus.PAUSED  # 等待下一个排程段恢复
        return unfulfillable

    # ---- 查询 -------------------------------------------------------------
    def reservations_of(self, device_id: str) -> list[Reservation]:
        return sorted(
            (r for r in self.reservations.values() if r.device_id == device_id),
            key=lambda r: (r.window_start, r.reservation_id),
        )

    def unfulfillable(self, device_id: str | None = None) -> list[Reservation]:
        rows = [
            r for r in self.reservations.values()
            if r.status in (ReservationStatus.UNFULFILLABLE, ReservationStatus.REJECTED)
        ]
        if device_id is not None:
            rows = [r for r in rows if r.device_id == device_id]
        return sorted(rows, key=lambda r: (r.window_start, r.reservation_id))
