"""事件驱动的设备模拟器。

模拟器按分钟时钟推进，把调度器排出的时间线块转换成设备状态机事件：
冷机 -> 预热(WARMIN​​G，持有者=承担预热的预约) -> 作业(RUNNING) ->
空闲保温(IDLE_WARM) / 诊断暂停(PAUSED) / 冷机(OFF) / 维修(MAINTENANCE)。

维修插入与作业超时通过外部事件注入，注入后调度器级联重排，模拟器
重建未来事件堆继续推进，从而可核对：
1. 任意时刻谁握有当前使用权（含预热期间的持有者）；
2. 每段预热时间归谁（预热台账）；
3. 哪些预约因连续时间不足无法兑现。
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass

from .model import (
    Block,
    BlockType,
    DeviceState,
    JobKind,
    Reservation,
    ReservationStatus,
)
from .scheduler import Scheduler


@dataclass
class HolderSnapshot:
    """某时刻某设备的使用权快照。"""

    time: int
    device_id: str
    state: DeviceState
    holder_reservation_id: str | None
    holder_user: str | None
    job_kind: JobKind | None
    note: str = ""


@dataclass
class _Event:
    time: int
    seq: int
    kind: str          # warmup_start / work_start / work_end / maint_start / maint_end / overtime
    device_id: str
    block: Block | None = None
    payload: dict | None = None

    # 同时刻事件的处理优先级：外部注入（超时/维修宣布）最先，
    # 保证在段结束点报告的超时仍能找到进行中的作业段；
    # 其余按「先结束、后开始」排序，使交接日志先收尾再起新作业
    _PRIORITY = {
        "overtime": 0,
        "warmup_end": 1,
        "work_end": 1,
        "maint_end": 1,
        "warmup_start": 2,
        "work_start": 2,
        "maint_start": 2,
    }

    def _key(self):
        return (self.time, self._PRIORITY.get(self.kind, 9), self.seq)

    def __lt__(self, other: "_Event") -> bool:
        return self._key() < other._key()


class Simulator:
    def __init__(self, scheduler: Scheduler, start_time: int = 0) -> None:
        self.sched = scheduler
        self.now = start_time
        self.logs: list[tuple[int, str]] = []
        self.runtime: dict[str, dict] = {}
        for device_id in scheduler.devices:
            self.runtime[device_id] = {
                "state": DeviceState.OFF,
                "holder": None,
            }
        self._seq = 0
        self._heap: list[_Event] = []
        self._external: list[_Event] = []
        self._rebuild_heap()

    # ---- 事件堆 -----------------------------------------------------------
    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _rebuild_heap(self) -> None:
        """依据调度器当前时间线，重建 now 之后的全部块事件。"""
        self._heap = []
        for device_id, tl in self.sched.devices.items():
            for b in tl.blocks:
                # 起点已过的块不再生成事件；跨越 now 的块仅保留其未来事件
                if b.start < self.now:
                    continue
                if b.type is BlockType.WARMUP:
                    self._push(_Event(b.start, self._next_seq(),
                                      "warmup_start", device_id, b))
                    if b.end > self.now:
                        self._push(_Event(b.end, self._next_seq(),
                                          "warmup_end", device_id, b))
                elif b.type is BlockType.WORK:
                    self._push(_Event(b.start, self._next_seq(),
                                      "work_start", device_id, b))
                    if b.end > self.now:
                        self._push(_Event(b.end, self._next_seq(),
                                          "work_end", device_id, b))
                else:
                    self._push(_Event(b.start, self._next_seq(),
                                      "maint_start", device_id, b))
                    if b.end > self.now:
                        self._push(_Event(b.end, self._next_seq(),
                                          "maint_end", device_id, b))
        # 保留尚未触发的外部注入事件：重建可能发生在某事件的处理过程中，
        # 时刻不晚于 now 的事件要么正在处理要么已处理，必须剔除以防重复
        self._external = [e for e in self._external if e.time > self.now]
        for e in self._external:
            self._push(e)

    def _push(self, event: _Event) -> None:
        heapq.heappush(self._heap, event)

    def inject_overtime(self, at: int, reservation_id: str, extra: int) -> None:
        """预约在时刻 at 发生超时，需延长 extra 分钟。"""
        event = _Event(at, self._next_seq(), "overtime",
                       self.sched.reservations[reservation_id].device_id,
                       payload={"reservation_id": reservation_id, "extra": extra})
        self._external.append(event)
        self._push(event)

    def inject_maintenance(self, at: int, device_id: str, start: int, end: int) -> None:
        """在时刻 at 宣布/插入维修窗口 [start, end)。"""
        event = _Event(at, self._next_seq(), "overtime", device_id,
                       payload={"maintenance": (start, end)})
        self._external.append(event)
        self._push(event)

    # ---- 状态机 -----------------------------------------------------------
    def _state_of(self, device_id: str) -> DeviceState:
        return self.runtime[device_id]["state"]

    def _set_state(self, device_id: str, state: DeviceState,
                   holder: str | None = None) -> None:
        rt = self.runtime[device_id]
        old = rt["state"]
        rt["state"] = state
        rt["holder"] = holder
        if old is not state:
            self._log(device_id, f"状态 {old.value} -> {state.value}"
                      + (f"，持有者={holder}" if holder else ""))

    def _log(self, device_id: str, msg: str) -> None:
        self.logs.append((self.now, f"[t={self.now}][{device_id}] {msg}"))

    def _next_block_at(self, device_id: str, t: int) -> Block | None:
        tl = self.sched.timeline_of(device_id)
        candidates = [b for b in tl.blocks if b.start == t and b.end > self.now]
        if not candidates:
            return None
        return sorted(candidates, key=lambda b: (b.type is BlockType.WARMUP, b.start))[0]

    def _handle(self, event: _Event) -> None:
        dev = event.device_id
        rt = self.runtime[dev]
        b = event.block

        if event.kind == "warmup_start":
            r = self.sched.reservations[b.reservation_id]
            self._set_state(dev, DeviceState.WARMING, r.reservation_id)
            self._log(dev, f"开始预热（归属 {r.user}/{r.reservation_id}，"
                           f"{b.end - b.start} 分钟）")
            return

        if event.kind == "warmup_end":
            nxt = self._next_block_at(dev, event.time)
            if nxt is not None and nxt.type is BlockType.WORK:
                return  # 预热与作业首尾相接，由紧随的 work_start 直接切状态
            self._set_state(dev, DeviceState.IDLE_WARM, None)
            return

        if event.kind == "work_start":
            r = self.sched.reservations[b.reservation_id]
            if r.status is ReservationStatus.RUNNING and rt["holder"] == r.reservation_id:
                return  # 重排重建事件时该作业已在运行，避免重复日志
            is_resume = r.status is ReservationStatus.PAUSED or (
                r.remaining > 0 and r.remaining < r.duration
            )
            r.status = ReservationStatus.RUNNING
            self._set_state(dev, DeviceState.RUNNING, r.reservation_id)
            verb = "恢复" if is_resume else "开始"
            self._log(dev, f"{verb}{r.kind.label}作业 {r.reservation_id}（{r.user}）"
                           f"段 {b.start}-{b.end}")
            return

        if event.kind == "work_end":
            r = self.sched.reservations[b.reservation_id]
            later = [seg for seg in r.work_segments if seg[0] >= event.time]
            nxt = self._next_block_at(dev, event.time)
            if later:
                r.status = ReservationStatus.PAUSED
                if r.kind is JobKind.DIAGNOSTIC:
                    r.remaining = sum(e - s for s, e in later)
                self._set_state(dev, DeviceState.PAUSED, None)
                self._log(dev, f"诊断 {r.reservation_id} 暂停，剩余 "
                               f"{r.remaining} 分钟，让出设备")
            else:
                r.status = ReservationStatus.COMPLETED
                r.remaining = 0
                self._log(dev, f"作业 {r.reservation_id}（{r.user}）完成")
                if nxt is not None and nxt.type is BlockType.WARMUP:
                    pass  # 下一预约的预热马上开始，持有者切换交给 warmup_start
                else:
                    self._set_state(dev, DeviceState.IDLE_WARM, None)
            return

        if event.kind == "maint_start":
            self._set_state(dev, DeviceState.MAINTENANCE, None)
            self._log(dev, f"维修开始 {b.start}-{b.end}，设备停用并将在维修后变冷")
            return

        if event.kind == "maint_end":
            # 维修结束点可能与下一预约的预热/作业开始同刻；若同刻已有块
            # 接管设备，则状态交给该块的 start 事件，这里不覆盖
            nxt = self._next_block_at(dev, event.time)
            if nxt is not None and nxt.start == event.time:
                return
            self._set_state(dev, DeviceState.OFF, None)
            self._log(dev, "维修结束，设备已冷机")
            return

        if event.kind == "overtime":
            payload = event.payload or {}
            if "maintenance" in payload:
                ms, me = payload["maintenance"]
                self._log(dev, f"宣布维修窗口 [{ms},{me})，触发驱逐与重排")
                self.sched.add_maintenance(dev, ms, me, now=self.now)
            else:
                rid = payload["reservation_id"]
                extra = payload["extra"]
                self._log(dev, f"作业 {rid} 报告超时 +{extra} 分钟，触发级联重排")
                result = self.sched.apply_overtime(rid, extra, now=self.now)
                if result.clipped:
                    self._log(dev, f"超时被截断：实际仅延长 {result.actual_extra} 分钟")
                for u in result.unfulfillable:
                    self._log(dev, f"重排后 {u.reservation_id}（{u.user}）无法兑现：{u.detail}")
            self._rebuild_heap()
            return

    # ---- 主循环 ------------------------------------------------------------
    def run_until(self, end_time: int) -> None:
        while self._heap:
            event = self._heap[0]
            if event.time >= end_time:
                break
            # 同一时刻的事件全部处理完再推进
            batch: list[_Event] = []
            t = event.time
            while self._heap and self._heap[0].time == t:
                batch.append(heapq.heappop(self._heap))
            self.now = t
            for ev in batch:
                self._handle(ev)
        if self.now < end_time:
            self.now = end_time
            # 推进终点时把仍在运行/预热的设备状态保持原样（块尚未结束）
        self._rebuild_heap()

    # ---- 核对接口 ----------------------------------------------------------
    def holder_at(self, device_id: str, t: int) -> HolderSnapshot:
        """根据调度结果（静态时间线）查询时刻 t 的使用权，与运行进度无关。"""
        tl = self.sched.timeline_of(device_id)
        active = [b for b in tl.blocks if b.start <= t < b.end]
        state = DeviceState.OFF
        holder = None
        note = ""
        kind: JobKind | None = None
        if active:
            b = active[0]
            if b.type is BlockType.MAINTENANCE:
                state = DeviceState.MAINTENANCE
                note = "维修中，无人持有使用权"
            else:
                r = self.sched.reservations[b.reservation_id]
                holder = r.reservation_id
                kind = r.kind
                if b.type is BlockType.WARMUP:
                    state = DeviceState.WARMING
                    note = f"预热中，预热时间归 {r.user}"
                else:
                    state = DeviceState.RUNNING
                    note = f"{r.kind.label}作业执行中"
        else:
            if tl.is_cold_at(t):
                state = DeviceState.OFF
                note = "冷机"
            else:
                state = DeviceState.IDLE_WARM
                note = "空闲保温中，设备仍热"
        user = self.sched.reservations[holder].user if holder else None
        return HolderSnapshot(t, device_id, state, holder, user, kind, note)

    def warmup_ownership(self, device_id: str) -> list[dict]:
        """预热归属台账：每段预热的时间、归属预约与使用方。"""
        tl = self.sched.timeline_of(device_id)
        rows = []
        for s, e, rid in tl.warmup_ledger():
            r = self.sched.reservations[rid]
            rows.append({
                "start": s, "end": e, "minutes": e - s,
                "reservation_id": rid, "user": r.user, "kind": r.kind,
            })
        return rows

    def unfulfillable_report(self, device_id: str | None = None) -> list[Reservation]:
        return self.sched.unfulfillable(device_id)

    def print_log(self) -> None:
        for _, line in self.logs:
            print(line)
