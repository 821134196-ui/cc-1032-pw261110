"""实验室共享测试设备预约服务。

模块划分：
- model:     领域模型（设备、预约、维修、时间块、枚举）
- timeline:  单设备时间线（时间块管理、空档计算、冷热判定）
- scheduler: 预约/维修/超时的调度与重排
- simulator: 事件驱动的设备模拟器（使用权、预热归属、暂停恢复、状态机）
- report:    文本报告与时间线渲染
"""

from .model import (
    Block,
    BlockType,
    Device,
    DeviceState,
    JobKind,
    Reservation,
    ReservationStatus,
    RejectReason,
)
from .scheduler import Scheduler, BookingResult, OvertimeResult
from .simulator import Simulator, HolderSnapshot

__all__ = [
    "Block",
    "BlockType",
    "Device",
    "DeviceState",
    "JobKind",
    "Reservation",
    "ReservationStatus",
    "RejectReason",
    "Scheduler",
    "BookingResult",
    "OvertimeResult",
    "Simulator",
    "HolderSnapshot",
]
