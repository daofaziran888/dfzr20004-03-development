"""船舶占用时段协调：试航时段与货运航次共用同一条船，签收/排船前必须互斥校验。

这里集中处理三件事：
- 时间解析与格式化（示例数据里有日期、也有日期+时分两种写法）；
- 从复航交接单、航次计划中收集“试航占用”“货运使用”时段；
- 用同一把可重入锁包住“校验 + 写入”，避免两份请求同时通过校验后都落库。
"""
from __future__ import annotations

from datetime import datetime
from threading import RLock
from typing import Any, Iterator

from app.store import store

# 试航签收、航次排定、完工申报都会先拿这把锁，再读占用、再写记录。
RESERVATION_LOCK = RLock()

# 已经签收试航（待调度交接）和已经生效的交接单，其试航时段都算被占用。
TRIAL_RESERVED_STATUSES = ("待调度交接", "已生效")
# 尚未办结的交接单：船舶仍处于待试航/待调度交接，不能直接派用。
HANDOVER_PENDING_STATUSES = ("待机务签收", "待调度交接")
# 已作废/已撤回的交接单不占时段，也不参与可派用判断。
# （状态集合直接用于筛选，撤回的航次也不在 CARGO_* 里。）
# 已提交但还没排定的航次请求（待确认）也要算占用；
# 只有排定后（已确认）或已完成的航次才真正占住货运时段，草稿可以重新挑时间。
CARGO_RESERVED_STATUSES = ("已确认", "已完成")
CARGO_REQUEST_STATUSES = ("待确认", "已确认", "已完成")

_TIME_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%Y/%m/%d %H:%M",
    "%Y/%m/%d",
)


def parse_time(value: Any) -> datetime | None:
    """把业务字段里的时间文本解析成 datetime；无法识别时返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip()
    if not text:
        return None
    normalized = text.replace("T", " ").replace("Z", "").strip()
    for fmt in _TIME_FORMATS:
        try:
            return datetime.strptime(normalized, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(normalized)
    except ValueError:
        return None


def format_time(value: datetime) -> str:
    """统一按“日期 时:分”回写，秒为 0 时不带秒。"""
    if value.second or value.microsecond:
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return value.strftime("%Y-%m-%d %H:%M")


def overlaps(
    first_start: datetime, first_end: datetime,
    second_start: datetime, second_end: datetime,
) -> bool:
    """半开区间判断：首尾相接（前一段结束 = 后一段开始）不算重叠。"""
    return first_start < second_end and second_start < first_end


def same_id(left: Any, right: Any) -> bool:
    if left is None or right is None or left == "" or right == "":
        return False
    return str(left) == str(right)


def trial_windows(
    vessel_id: Any, *, exclude_handover_id: Any = None,
) -> Iterator[dict[str, Any]]:
    """该船已经占用的试航时段。"""
    for row in store.rows("revival_handover"):
        if not same_id(row.get("vessel_id"), vessel_id):
            continue
        if exclude_handover_id is not None and same_id(row.get("id"), exclude_handover_id):
            continue
        if row.get("status") not in TRIAL_RESERVED_STATUSES:
            continue
        start = parse_time(row.get("试航开始"))
        end = parse_time(row.get("试航结束"))
        if start is None or end is None or end <= start:
            continue
        yield {
            "kind": "试航",
            "handover_id": row.get("id"),
            "number": row.get("交接单号", ""),
            "start": start,
            "end": end,
            "status": row.get("status", ""),
        }


def cargo_windows(
    vessel_id: Any, *, exclude_voyage_id: Any = None,
    statuses: tuple[str, ...] = CARGO_RESERVED_STATUSES,
) -> Iterator[dict[str, Any]]:
    """该船的货运使用时段；按状态集合取已排定（或已提交）的航次。"""
    for row in store.rows("voyage"):
        if not same_id(row.get("vessel_id"), vessel_id):
            continue
        if exclude_voyage_id is not None and same_id(row.get("id"), exclude_voyage_id):
            continue
        if row.get("status") not in statuses:
            continue
        start = parse_time(row.get("计划开航"))
        end = parse_time(row.get("预计到达"))
        if start is None or end is None or end <= start:
            continue
        yield {
            "kind": "货运",
            "voyage_id": row.get("id"),
            "number": row.get("航次编号", ""),
            "start": start,
            "end": end,
            "status": row.get("status", ""),
        }


def find_trial_conflict(
    vessel_id: Any,
    start: datetime,
    end: datetime,
    *,
    exclude_handover_id: Any = None,
) -> dict[str, Any] | None:
    """找与给定试航时段重叠的占用；试航本身和货运航次都会返回。"""
    for window in trial_windows(vessel_id, exclude_handover_id=exclude_handover_id):
        if overlaps(start, end, window["start"], window["end"]):
            return window
    for window in cargo_windows(vessel_id, statuses=CARGO_REQUEST_STATUSES):
        if overlaps(start, end, window["start"], window["end"]):
            return window
    return None


def find_cargo_conflict(
    vessel_id: Any,
    start: datetime,
    end: datetime,
    *,
    exclude_voyage_id: Any = None,
    exclude_handover_id: Any = None,
) -> dict[str, Any] | None:
    """货运占用与已有试航时段的冲突；货运之间是否重叠不在本模块处理。"""
    for window in trial_windows(vessel_id, exclude_handover_id=exclude_handover_id):
        if overlaps(start, end, window["start"], window["end"]):
            return window
    # 另一份还在等确认的排船请求也不能同时占住同一时段。
    for window in cargo_windows(
            vessel_id, exclude_voyage_id=exclude_voyage_id,
            statuses=("待确认",)):
        if overlaps(start, end, window["start"], window["end"]):
            return window
    return None


def describe_conflict(conflict: dict[str, Any]) -> str:
    return (
        f"{conflict['kind']}占用 {format_time(conflict['start'])} 至 "
        f"{format_time(conflict['end'])}（{conflict.get('number') or conflict.get('id')}）"
    )


def handovers_for_vessel(vessel_id: Any) -> list[dict[str, Any]]:
    return [
        row for row in store.rows("revival_handover")
        if same_id(row.get("vessel_id"), vessel_id)
    ]


def latest_effective_handover(vessel_id: Any) -> dict[str, Any] | None:
    # 只认尚未被后续作废/撤回的交接单；停航历史仍留在原记录里可查。
    effective = [
        row for row in handovers_for_vessel(vessel_id)
        if row.get("status") == "已生效"
    ]
    if not effective:
        return None
    return max(
        effective,
        key=lambda row: (
            parse_time(row.get("实际释放时间")) or datetime.min,
            int(row.get("id", 0)),
        ),
    )
