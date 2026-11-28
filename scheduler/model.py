"""领域模型。

时间单位统一为「分钟（整数）」，所有区间均为左闭右开 [start, end)。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class JobKind(Enum):
    """作业类型。

    FIRMWARE: 固件测试——不可暂停、不可恢复，必须在一整段连续时间内完成，
              中间被打断只能整体重排，不能拆进短空档。
    DIAGNOSTIC: 诊断——可暂停、可恢复，允许拆分到多个（短）空档里执行。
    """

    FIRMWARE = "firmware"
    DIAGNOSTIC = "diagnostic"

    @property
    def pausable(self) -> bool:
        return self is JobKind.DIAGNOSTIC

    @property
    def label(self) -> str:
        return "固件" if self is JobKind.FIRMWARE else "诊断"


class BlockType(Enum):
    """时间线上的块类型。"""

    WARMUP = "warmup"      # 预热（设备独占，不可跑作业）
    WORK = "work"          # 实际作业（固件或诊断）
    MAINTENANCE = "maintenance"  # 维修（设备不可用，且维修后设备变冷）


class ReservationStatus(Enum):
    PLANNED = "planned"          # 已排程，等待执行
    RUNNING = "running"          # 正在执行
    PAUSED = "paused"            # 诊断被暂停（段与段之间让出设备）
    COMPLETED = "completed"      # 已完成
    UNFULFILLABLE = "unfulfillable"  # 连续时间不足，原窗口内无法兑现
    REJECTED = "rejected"        # 预约阶段即被拒绝（从未排上）


class DeviceState(Enum):
    OFF = "off"            # 冷机/关机
    WARMING = "warming"    # 预热中
    IDLE_WARM = "idle_warm"  # 已预热、空闲
    RUNNING = "running"    # 作业执行中
    PAUSED = "paused"      # 诊断暂停中（设备空闲但仍热）
    MAINTENANCE = "maintenance"  # 维修中


class RejectReason(Enum):
    WINDOW_CLOSED = "window_closed"                # 请求窗口已在当前时刻之前
    NO_CONTIGUOUS_TIME = "no_contiguous_time"      # 连续时间不足（含预热）
    EMPTY_DURATION = "empty_duration"              # 时长非正
    INVALID_WINDOW = "invalid_window"              # 窗口本身非法
    OVERLAP_MAINTENANCE = "overlap_maintenance"    # 与已锁定的维修冲突且无处可移


@dataclass(frozen=True)
class Block:
    """时间线上的一个不可分割时间块。"""

    start: int
    end: int
    type: BlockType
    reservation_id: str | None = None  # 归属预约（维修块为 None）

    @property
    def duration(self) -> int:
        return self.end - self.start

    @property
    def is_warmup(self) -> bool:
        return self.type is BlockType.WARMUP

    @property
    def is_work(self) -> bool:
        return self.type is BlockType.WORK

    @property
    def is_maintenance(self) -> bool:
        return self.type is BlockType.MAINTENANCE


@dataclass
class Device:
    """一台共享测试设备。

    warmup: 冷机 -> 可作业所需预热分钟数。
    warm_hold: 作业/预热结束后，设备保持「热」的空闲分钟数；
               超过该时长下一个使用者需重新承担预热。
    """

    device_id: str
    name: str
    warmup: int = 15
    warm_hold: int = 20

    def __post_init__(self) -> None:
        if self.warmup < 0 or self.warm_hold < 0:
            raise ValueError("预热与保温时长不能为负")


@dataclass
class Reservation:
    """一条预约。

    window: 使用方申请的可用窗口 [window_start, window_end)，重排不允许越出。
    duration: 实际作业所需分钟数（不含预热，预热由调度按冷热另行计入）。
    排程结果记录在 work_segments / warmup_segments。
    """

    reservation_id: str
    device_id: str
    user: str
    kind: JobKind
    window_start: int
    window_end: int
    duration: int
    status: ReservationStatus = ReservationStatus.PLANNED
    work_segments: list[tuple[int, int]] = field(default_factory=list)
    warmup_segments: list[tuple[int, int]] = field(default_factory=list)
    reject_reason: RejectReason | None = None
    detail: str = ""
    remaining: int = 0  # 诊断运行时尚待执行的分钟数（固件始终为 0 或全量）

    @property
    def window(self) -> tuple[int, int]:
        return self.window_start, self.window_end

    @property
    def scheduled_start(self) -> int | None:
        if not self.work_segments:
            return None
        return min(s for s, _ in self.work_segments)

    @property
    def scheduled_end(self) -> int | None:
        if not self.work_segments:
            return None
        return max(e for _, e in self.work_segments)

    @property
    def total_warmup(self) -> int:
        return sum(e - s for s, e in self.warmup_segments)
