"""航次计划领域服务：关联船舶、航线，是跨模块数据流的核心枢纽。

排船时必须关联复航交接单：
- 船舶还在维保/待试航（交接单未生效）时不许排成“已确认”，不能用完工申报直接开航；
- 排定时用交接单的实际释放时间作为最早可派时间，早于它的计划开航要改；
- 排定的计划开航至预计到达同样不能压住别船的试航占用。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService, DomainError
from app.services import occupancy
from app.store import store


class VoyageService(BaseModuleService):
    MODULE = "voyage"
    ENTITY = "航次"
    OPERATION_TERM = "排定航次"
    LIST_FIELDS = ["航次编号", "计划开航", "预计到达", "承运货类", "复航交接单号", "实际释放时间", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["航次编号", "计划开航", "预计到达"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"排定航次": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = []

    REF_FIELDS = ["vessel_id", "route_id", "revival_handover_id"]

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super().create_entry(values)
        if entry is None:
            return entry, missing
        # 登记时就把挂靠的交接单固化成可读编号和实际释放时间，
        # 后面排定时即使交接单被作废也查得到当时挂的是哪一张。
        handover = self._lookup_handover(values.get("revival_handover_id"))
        if handover is not None:
            entry["复航交接单号"] = handover.get("交接单号")
            entry["实际释放时间"] = handover.get("实际释放时间") or ""
        return entry, missing

    def run_action(
        self,
        entry_id: int,
        action: str,
        values: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        values = dict(values or {})
        if action == "提交确认":
            return self._submit(voyage_id=entry_id)
        if action != "排定航次":
            return super().run_action(entry_id, action, values)
        with occupancy.RESERVATION_LOCK:
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            return self._schedule(entry, values)

    def _submit(self, voyage_id: int) -> tuple[dict[str, Any] | None, str]:
        """提交确认只占住“待确认”的排船请求，真正的开航资格在排定时再校验。"""
        with occupancy.RESERVATION_LOCK:
            entry = store.find(self.MODULE, voyage_id)
            if entry is None:
                return None, f"{self.ENTITY} {voyage_id} 不存在或已归档"
            entry["status"] = "待确认"
            entry["pending"] = True
            entry["abnormal"] = False
            return entry, f"{self.ENTITY}已提交确认，等待调度排定"

    def _schedule(
        self, entry: dict[str, Any], values: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, str]:
        if entry.get("status") == "已确认" and not values:
            return entry, f"{self.ENTITY}已排定，返回原结果（{entry.get('航次编号')}）"
        vessel_id = entry.get("vessel_id")
        if vessel_id in (None, ""):
            raise DomainError(f"{self.ENTITY} {entry.get('航次编号')} 未关联船舶，不能排船")

        handover = self._lookup_handover(
            values.get("revival_handover_id") or entry.get("revival_handover_id"))
        pending_handover = self._pending_handover(vessel_id)
        if handover is None and pending_handover is not None:
            return None, (
                "排船必须关联复航交接单："
                f"船舶仍有未办结的复航交接单 {pending_handover.get('交接单号')}"
                f"（{pending_handover.get('status')}），"
                "须机务签收试航、值班调度交接生效后才能排定航次"
            )
        if handover is None and self._awaiting_trial(vessel_id):
            return None, (
                "待试航的船不能凭完工申报直接开航："
                "请先办理复航交接（机务签收试航 + 值班调度交接），排船时关联生效的交接单"
            )
        if handover is None:
            # 从未进过维保的船本来就是可派用状态，按普通排船处理。
            start = occupancy.parse_time(values.get("计划开航") or entry.get("计划开航"))
            end = occupancy.parse_time(values.get("预计到达") or entry.get("预计到达"))
            if start is None or end is None:
                return None, "排定航次需要有效的“计划开航”和“预计到达”"
            if end <= start:
                return None, "预计到达必须晚于计划开航"
            entry["计划开航"] = occupancy.format_time(start)
            entry["预计到达"] = occupancy.format_time(end)
            entry["status"] = "已确认"
            entry["pending"] = False
            entry["abnormal"] = False
            return entry, f"{self.ENTITY}已排定（该船无需复航交接）"
        if not occupancy.same_id(handover.get("vessel_id"), vessel_id):
            return None, (
                f"复航交接单 {handover.get('交接单号')} 不属于本航次的船舶，不能用于排船"
            )
        if handover.get("status") != "已生效":
            return None, (
                f"复航交接单 {handover.get('交接单号')} 当前状态为 {handover.get('status')}，"
                "尚未生效：待试航的船不能凭完工申报直接开航"
            )

        start = occupancy.parse_time(values.get("计划开航") or entry.get("计划开航"))
        end = occupancy.parse_time(values.get("预计到达") or entry.get("预计到达"))
        if start is None or end is None:
            return None, "排定航次需要有效的“计划开航”和“预计到达”"
        if end <= start:
            return None, "预计到达必须晚于计划开航"

        if values.get("实际释放时间"):
            release = occupancy.parse_time(values["实际释放时间"])
        else:
            release = occupancy.parse_time(handover.get("实际释放时间"))
        if release is None:
            return None, f"复航交接单 {handover.get('交接单号')} 没有实际释放时间，不能排船"
        if start < release:
            return None, (
                f"计划开航 {occupancy.format_time(start)} 早于复航交接实际释放时间 "
                f"{occupancy.format_time(release)}，请按可派时间 {occupancy.format_time(release)} 重新排船"
            )

        # 排定后这条航次自己就占用了货运时段，校验时把它排除；
        # 其它还在等确认的航次请求由 find_cargo_conflict 一并检查。
        conflict = occupancy.find_cargo_conflict(
            vessel_id, start, end, exclude_voyage_id=entry.get("id"))
        if conflict is not None:
            return None, (
                "试航占用与货运使用时间不能重叠："
                f"本航次 {occupancy.format_time(start)} 至 {occupancy.format_time(end)}，"
                f"与{occupancy.describe_conflict(conflict)}冲突"
            )

        entry["计划开航"] = occupancy.format_time(start)
        entry["预计到达"] = occupancy.format_time(end)
        entry["revival_handover_id"] = handover.get("id")
        entry["复航交接单号"] = handover.get("交接单号")
        entry["实际释放时间"] = occupancy.format_time(release)
        entry["可派时间"] = occupancy.format_time(release)
        entry["status"] = "已确认"
        entry["pending"] = False
        entry["abnormal"] = False
        return entry, (
            f"{self.ENTITY}已排定，关联复航交接单 {handover.get('交接单号')}，"
            f"实际释放时间 {occupancy.format_time(release)}"
        )

    @staticmethod
    def _lookup_handover(handover_id: Any) -> dict[str, Any] | None:
        if handover_id in (None, ""):
            return None
        try:
            entry_id = int(handover_id)
        except (TypeError, ValueError):
            return None
        return store.find("revival_handover", entry_id)

    @staticmethod
    def _pending_handover(vessel_id: Any) -> dict[str, Any] | None:
        for row in occupancy.handovers_for_vessel(vessel_id):
            if row.get("status") in occupancy.HANDOVER_PENDING_STATUSES:
                return row
        return None

    @staticmethod
    def _awaiting_trial(vessel_id: Any) -> bool:
        return any(
            row.get("status") == "待试航"
            for row in store.rows("maintenance")
            if occupancy.same_id(row.get("vessel_id"), vessel_id)
        )

    def get_lock_bookings(self, voyage_id: int) -> list[dict[str, Any]]:
        """获取该航次的过闸排班。"""
        return [r for r in store.rows("lock_booking") if r.get("voyage_id") == voyage_id]

    def get_cargo_manifests(self, voyage_id: int) -> list[dict[str, Any]]:
        """获取该航次的货物运单。"""
        return [r for r in store.rows("cargo_manifest") if r.get("voyage_id") == voyage_id]

    def get_load_plans(self, voyage_id: int) -> list[dict[str, Any]]:
        """获取该航次的配载方案。"""
        return [r for r in store.rows("load_plan") if r.get("voyage_id") == voyage_id]

    def get_fuel_supplies(self, voyage_id: int) -> list[dict[str, Any]]:
        """获取该航次的燃油补给。"""
        return [r for r in store.rows("fuel_supply") if r.get("voyage_id") == voyage_id]

    def get_port_berths(self, voyage_id: int) -> list[dict[str, Any]]:
        """获取该航次的港口泊位。"""
        return [r for r in store.rows("port_berth") if r.get("voyage_id") == voyage_id]

    def get_discharges(self, voyage_id: int) -> list[dict[str, Any]]:
        """获取该航次的卸货记录。"""
        return [r for r in store.rows("discharge") if r.get("voyage_id") == voyage_id]

    def get_incident_logs(self, voyage_id: int) -> list[dict[str, Any]]:
        """获取该航次的航行事件。"""
        return [r for r in store.rows("incident_log") if r.get("voyage_id") == voyage_id]

    def get_ais_tracks(self, voyage_id: int) -> list[dict[str, Any]]:
        """获取该航次的航迹。"""
        return [r for r in store.rows("ais_track") if r.get("voyage_id") == voyage_id]

    def get_toll_fees(self, voyage_id: int) -> list[dict[str, Any]]:
        """获取该航次的规费。"""
        return [r for r in store.rows("toll_fee") if r.get("voyage_id") == voyage_id]

    def get_cargo_damages(self, voyage_id: int) -> list[dict[str, Any]]:
        """获取该航次的货损记录。"""
        return [r for r in store.rows("cargo_damage") if r.get("voyage_id") == voyage_id]
