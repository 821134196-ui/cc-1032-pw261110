"""单设备时间线：块的增删查、空档计算、冷热判定。"""

from __future__ import annotations

from .model import Block, BlockType, Device


class DeviceTimeline:
    def __init__(self, device: Device) -> None:
        self.device = device
        self._blocks: list[Block] = []

    # ---- 基础访问 -------------------------------------------------------
    @property
    def blocks(self) -> list[Block]:
        """按开始时间排序的全部块。"""
        return sorted(self._blocks, key=lambda b: (b.start, b.end))

    def blocks_in(self, start: int, end: int) -> list[Block]:
        """与窗口 [start, end) 有任何交集的块，包含窗口起点落在块内的情况。"""
        return [b for b in self._blocks if b.start < end and b.end > start]

    def overlaps(self, start: int, end: int) -> bool:
        return any(b.start < end and b.end > start for b in self._blocks)

    # ---- 变更 -----------------------------------------------------------
    def add(self, block: Block) -> None:
        if block.duration <= 0:
            raise ValueError(f"时间块时长必须为正: {block}")
        if self.overlaps(block.start, block.end):
            clash = self.blocks_in(block.start, block.end)[0]
            raise ValueError(
                f"设备 {self.device.device_id} 时间冲突: 新块 {block.start}-{block.end} "
                f"与已有块 {clash.start}-{clash.end}({clash.type.value}) 重叠"
            )
        self._blocks.append(block)

    def remove_reservation(self, reservation_id: str) -> list[Block]:
        """摘除一条预约的全部块（预热+作业），返回被摘除的块。"""
        removed = [b for b in self._blocks if b.reservation_id == reservation_id]
        self._blocks = [b for b in self._blocks if b.reservation_id != reservation_id]
        return removed

    def add_maintenance(self, start: int, end: int) -> Block:
        if self.overlaps(start, end):
            clash = self.blocks_in(start, end)[0]
            raise ValueError(
                f"维修窗口 {start}-{end} 与块 {clash.start}-{clash.end} 冲突，"
                "请先驱逐冲突预约"
            )
        block = Block(start, end, BlockType.MAINTENANCE)
        self._blocks.append(block)
        return block

    # ---- 空档与冷热 ------------------------------------------------------
    def free_gaps(self, window_start: int, window_end: int) -> list[tuple[int, int]]:
        """返回窗口内的全部空闲空档（已按时间排序，长度为正）。

        与窗口部分重叠的块只裁剪其伸出窗口的部分；完全包含窗口起点的块
        不会被错误截断到窗口起点（否则会吞掉窗口内、块结束前的空档）。
        """
        if window_end <= window_start:
            return []
        busy = sorted(
            (bs, be)
            for b in self.blocks_in(window_start, window_end)
            for bs, be in [(max(b.start, window_start), min(b.end, window_end))]
            if be > bs
        )
        gaps: list[tuple[int, int]] = []
        cursor = window_start
        for bs, be in busy:
            if bs > cursor:
                gaps.append((cursor, bs))
            cursor = max(cursor, be)
        if cursor < window_end:
            gaps.append((cursor, window_end))
        return gaps

    def is_cold_at(self, t: int) -> bool:
        """时刻 t 设备是否为冷机（需要预热）。

        冷机条件：t 之前没有任何块，或最近一个块是维修，
        或最近一个块结束距 t 已超过保温时长 warm_hold。
        相邻块首尾相接（间隔 0）视为连续使用，不重新预热。
        判断点是「空档起点」t：只要该起点仍在保温窗口内即视为热机，
        作业在同一空档内开始，无需预热。
        """
        prior = [b for b in self._blocks if b.end <= t]
        if not prior:
            return True
        last = max(prior, key=lambda b: b.end)
        if last.type is BlockType.MAINTENANCE:
            return True
        return t - last.end > self.device.warm_hold

    def warmup_due_at(self, t: int) -> int:
        """时刻 t 开始使用设备需要承担的预热分钟数。"""
        return self.device.warmup if self.is_cold_at(t) else 0

    def warmup_due_at_planned(self, t: int) -> int:
        """排程时刻 t 开始使用所需的预热，按完整时间线模拟冷热演化。

        与 is_cold_at 的区别：后者只看最近的历史块，适用于运行时查询；
        排程发生在「现在」之前的未来时刻，必须沿时间线滑动判定——
        特别是维修块即使尚未发生，也会使其后的设备变冷。
        """
        if self.is_cold_at_planned(t):
            return self.device.warmup
        return 0

    def is_cold_at_planned(self, t: int) -> bool:
        """沿时间线按顺序演化到 t，判定 t 是否冷机（供未来时刻排程用）。"""
        cold = True
        last_end: int | None = None
        for b in self.blocks:
            if b.start >= t:
                break
            if b.type is BlockType.MAINTENANCE:
                cold = True  # 维修后设备必冷，且冷态保持到下一个预热块
            elif b.type is BlockType.WARMUP:
                cold = False  # 预热块把设备带热
            # 作业块不改变冷热：冷机时它前面必有同预约的预热块已置热
            last_end = b.end
        if cold:
            return True
        if last_end is None:
            return True
        return t - last_end > self.device.warm_hold

    def warmup_ledger(self) -> list[tuple[int, int, str]]:
        """预热归属台账：(预热开始, 预热结束, 预约ID)。"""
        return [
            (b.start, b.end, b.reservation_id)
            for b in sorted(self._blocks, key=lambda b: b.start)
            if b.type is BlockType.WARMUP
        ]
