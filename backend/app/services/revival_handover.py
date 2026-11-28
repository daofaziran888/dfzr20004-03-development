"""维保复航交接领域服务：机务签收试航 + 值班调度交接，把船从“待试航”交回“可派用”。

状态链：
    待机务签收 --机务签收试航--> 待调度交接 --调度交接--> 已生效
    待机务签收/待调度交接 --作废交接--> 已作废

两条硬约束：
- 同一艘船的试航占用与货运使用时段不能重叠，签收前同时检查试航记录和航次计划；
- 交接单一旦生效，再次提交签收/交接只返回原结果，不再改字段、不再触发冲突校验。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService, DomainError
from app.services import occupancy
from app.store import store


class RevivalHandoverService(BaseModuleService):
    MODULE = "revival_handover"
    ENTITY = "复航交接单"
    OPERATION_TERM = "办理复航交接"
    LIST_FIELDS = [
        "交接单号", "试航开始", "试航结束", "签收人", "值班调度",
        "实际释放时间", "停航记录", "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS: list[str] = []
    STATUS_ORDER = ["待机务签收", "待调度交接", "已生效", "已作废"]
    ACTION_RULES = {
        "机务签收试航": "待调度交接",
        "调度交接": "已生效",
        "作废交接": "已作废",
    }
    NEGATIVE_ACTIONS: list[str] = []
    REF_FIELDS = ["vessel_id", "maintenance_id"]

    # ── 登记 ─────────────────────────────────────────────────────────

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        values = dict(values or {})
        with occupancy.RESERVATION_LOCK:
            if not str(values.get("vessel_id") or "").strip():
                return None, ["vessel_id"]
            try:
                vessel_id = int(values["vessel_id"])
            except (TypeError, ValueError):
                raise DomainError(f"船舶编号无法识别：{values['vessel_id']}")
            vessel = store.find("vessel", vessel_id)
            if vessel is None:
                raise DomainError(f"船舶 {vessel_id} 不存在，不能登记复航交接单")

            # 同一艘船只保留一张未办结的交接单；重复登记直接回原单。
            for row in store.rows(self.MODULE):
                if (occupancy.same_id(row.get("vessel_id"), vessel_id)
                        and row.get("status") in occupancy.HANDOVER_PENDING_STATUSES):
                    return row, []

            entries = store.rows(self.MODULE)
            entry_id = max((int(row.get("id", 0)) for row in entries), default=0) + 1
            number = str(values.get("交接单号") or "").strip() or self._next_number(entries)
            maintenance = self._resolve_maintenance(values.get("maintenance_id"), vessel_id)
            entry: dict[str, Any] = {
                "id": entry_id,
                "vessel_id": vessel_id,
                "maintenance_id": int(maintenance["id"]) if maintenance else None,
                "交接单号": number,
                "试航开始": str(values.get("试航开始") or ""),
                "试航结束": str(values.get("试航结束") or ""),
                "签收人": str(values.get("签收人") or ""),
                "值班调度": str(values.get("值班调度") or ""),
                "实际释放时间": str(values.get("实际释放时间") or ""),
                "停航记录": str(values.get("停航记录") or self._suspension_note(maintenance)),
                "登记编号": str(values.get("登记编号") or f"REVI-{entry_id:04d}"),
                "负责人": str(values.get("负责人") or ""),
                "生效版本": str(values.get("生效版本") or "v1.0"),
                "备注说明": str(values.get("备注说明") or ""),
                "status": self.STATUS_ORDER[0],
                "pending": True,
                "abnormal": False,
            }
            entries.append(entry)
            return entry, []

    def _next_number(self, entries: list[dict[str, Any]]) -> str:
        used = 0
        for row in entries:
            text = str(row.get("交接单号", ""))
            if text.startswith("FHJD-"):
                try:
                    used = max(used, int(text.rsplit("-", 1)[-1]))
                except ValueError:
                    continue
        return f"FHJD-2026-{used + 1:03d}"

    def _resolve_maintenance(
        self, maintenance_id: Any, vessel_id: Any,
    ) -> dict[str, Any] | None:
        if maintenance_id not in (None, ""):
            try:
                return store.find("maintenance", int(maintenance_id))
            except (TypeError, ValueError):
                return None
        candidates = [
            row for row in store.rows("maintenance")
            if occupancy.same_id(row.get("vessel_id"), vessel_id)
            and row.get("status") == "待试航"
        ]
        return max(candidates, key=lambda row: int(row.get("id", 0)), default=None)

    @staticmethod
    def _suspension_note(maintenance: dict[str, Any] | None) -> str:
        if not maintenance:
            return ""
        item = maintenance.get("维保项目", "")
        start = maintenance.get("停航时间", "")
        done = maintenance.get("完工日期", "")
        span = " 至 ".join(part for part in (str(start), str(done)) if part)
        return f"{maintenance.get('登记编号', '')} {item}".strip() + (f"（{span}）" if span else "")

    # ── 动作 ─────────────────────────────────────────────────────────

    def run_action(
        self,
        entry_id: int,
        action: str,
        values: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        values = dict(values or {})
        if action not in self.ACTION_RULES:
            return super().run_action(entry_id, action, values)
        with occupancy.RESERVATION_LOCK:
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            if action == "机务签收试航":
                return self._sign_trial(entry, values)
            if action == "调度交接":
                return self._dispatch_handover(entry, values)
            return self._void(entry)

    def _sign_trial(
        self, entry: dict[str, Any], values: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, str]:
        # 已生效 = 只回原结果；重复签收也不覆盖第一次的试航时段。
        if entry.get("status") == "已生效":
            return entry, f"{self.ENTITY}已生效，返回原结果（{entry.get('交接单号')}）"
        if entry.get("status") == "已作废":
            return None, f"{self.ENTITY} {entry.get('交接单号')} 已作废，不能再签收试航"
        if entry.get("status") == "待调度交接":
            return entry, f"{self.ENTITY}试航已签收，返回原结果（{entry.get('交接单号')}）"

        start = occupancy.parse_time(values.get("试航开始"))
        end = occupancy.parse_time(values.get("试航结束"))
        if start is None or end is None:
            return None, "机务签收试航需要同时提交“试航开始”和“试航结束”"
        if end <= start:
            return None, "试航结束必须晚于试航开始"

        conflict = occupancy.find_trial_conflict(
            entry.get("vessel_id"), start, end,
            exclude_handover_id=entry.get("id"),
        )
        if conflict is not None:
            return None, (
                "试航占用与货运使用时间不能重叠："
                f"拟定试航 {occupancy.format_time(start)} 至 {occupancy.format_time(end)}，"
                f"与{occupancy.describe_conflict(conflict)}冲突"
            )

        entry["试航开始"] = occupancy.format_time(start)
        entry["试航结束"] = occupancy.format_time(end)
        if values.get("签收人"):
            entry["签收人"] = str(values["签收人"])
        entry["试航占用"] = (
            f"{occupancy.format_time(start)} 至 {occupancy.format_time(end)}"
        )
        entry["status"] = "待调度交接"
        entry["pending"] = True
        entry["abnormal"] = False
        return entry, f"{self.ENTITY}试航已签收，等待值班调度交接"

    def _dispatch_handover(
        self, entry: dict[str, Any], values: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, str]:
        if entry.get("status") == "已生效":
            return entry, f"{self.ENTITY}已生效，返回原结果（{entry.get('交接单号')}）"
        if entry.get("status") == "已作废":
            return None, f"{self.ENTITY} {entry.get('交接单号')} 已作废，不能办理调度交接"
        if entry.get("status") == "待机务签收":
            return None, "机务尚未签收试航，不能直接办理调度交接"

        trial_start = occupancy.parse_time(entry.get("试航开始"))
        trial_end = occupancy.parse_time(entry.get("试航结束"))
        if trial_start is None or trial_end is None:
            return None, "交接单缺少试航时段，不能办理调度交接"

        raw_release = values.get("实际释放时间") or entry.get("实际释放时间") or entry.get("试航结束")
        release = occupancy.parse_time(raw_release)
        if release is None:
            return None, "调度交接需要提交“实际释放时间”"
        if release < trial_end:
            return None, "实际释放时间不能早于试航结束时间"

        # 试航占用的完整区间是 [试航开始, 实际释放时间)，货运不能插进来。
        # 本单自己的试航时段要排除，否则每次交接都会和自己的签收记录“冲突”。
        conflict = occupancy.find_cargo_conflict(
            entry.get("vessel_id"), trial_start, release,
            exclude_handover_id=entry.get("id"),
        )
        if conflict is not None:
            return None, (
                "试航占用与货运使用时间不能重叠："
                f"试航占用 {occupancy.format_time(trial_start)} 至 {occupancy.format_time(release)}，"
                f"与{occupancy.describe_conflict(conflict)}冲突"
            )

        entry["实际释放时间"] = occupancy.format_time(release)
        if values.get("值班调度"):
            entry["值班调度"] = str(values["值班调度"])
        entry["status"] = "已生效"
        entry["pending"] = False
        entry["abnormal"] = False
        entry["生效时间"] = occupancy.format_time(release)
        self._mark_maintenance_resumed(entry, release)
        # 停航记录是交接单的归档字段，交接生效后仍保留，供后续查询追溯。
        entry.setdefault("停航记录", "")
        return entry, (
            f"{self.ENTITY}已生效，{entry.get('交接单号')} 实际释放时间 "
            f"{occupancy.format_time(release)}，船舶交回调度可派用"
        )

    def _void(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        if entry.get("status") == "已生效":
            return None, f"{self.ENTITY}已生效，不能作废"
        if entry.get("status") == "已作废":
            return entry, f"{self.ENTITY}已作废，返回原结果（{entry.get('交接单号')}）"
        entry["status"] = "已作废"
        entry["pending"] = False
        entry["abnormal"] = False
        return entry, f"{self.ENTITY}已作废"

    def _mark_maintenance_resumed(self, entry: dict[str, Any], release: datetime) -> None:
        """交接生效后维保记录转为“已复航”，记录本身保留，停航历史仍可查。"""
        maintenance = None
        if entry.get("maintenance_id") not in (None, ""):
            try:
                maintenance = store.find("maintenance", int(entry["maintenance_id"]))
            except (TypeError, ValueError):
                maintenance = None
        candidates = [maintenance] if maintenance else [
            row for row in store.rows("maintenance")
            if occupancy.same_id(row.get("vessel_id"), entry.get("vessel_id"))
            and row.get("status") == "待试航"
        ]
        for row in candidates:
            if row is None:
                continue
            row["status"] = "已复航"
            row["pending"] = False
            row["复航时间"] = occupancy.format_time(release)
            row["复航交接单号"] = entry.get("交接单号")
            row["交接单id"] = entry.get("id")
            # 交接单上的停航记录回写到维保记录，停航历史两处都能查。
            if entry.get("停航记录") and not row.get("停航记录"):
                row["停航记录"] = entry["停航记录"]

    # ── 供其他模块使用 ───────────────────────────────────────────────

    def ensure_pending(
        self, vessel_id: Any, maintenance_id: Any = None,
    ) -> dict[str, Any]:
        """给某艘船保证有一张待机务签收的交接单，供完工申报调用。"""
        with occupancy.RESERVATION_LOCK:
            for row in store.rows(self.MODULE):
                if (occupancy.same_id(row.get("vessel_id"), vessel_id)
                        and row.get("status") in occupancy.HANDOVER_PENDING_STATUSES):
                    return row
            entry, missing = self.create_entry({
                "vessel_id": vessel_id,
                "maintenance_id": maintenance_id,
            })
            if entry is None:
                raise DomainError(f"复航交接单登记失败：{'、'.join(missing)}")
            return entry

    def get_arrangement(self, entry_id: int) -> dict[str, Any] | None:
        """交接单的试航安排视图，供跨模块编排读取。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None
        return {
            "handover_id": entry.get("id"),
            "number": entry.get("交接单号"),
            "vessel_id": entry.get("vessel_id"),
            "status": entry.get("status"),
            "trial_start": entry.get("试航开始"),
            "trial_end": entry.get("试航结束"),
            "actual_release": entry.get("实际释放时间"),
            "signer": entry.get("签收人"),
            "dispatcher": entry.get("值班调度"),
            "suspension_record": entry.get("停航记录"),
            "maintenance_id": entry.get("maintenance_id"),
        }
