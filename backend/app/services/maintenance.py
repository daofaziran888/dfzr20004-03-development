"""船舶维保领域服务：安排 → 完工申报 → 待试航 →（复航交接）→ 已复航。

维保记录只负责“船修完了、停在待试航”，不直接放船开航；
真正的放行由复航交接单的机务签收 + 调度交接完成。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService, DomainError
from app.services import occupancy
from app.store import store


class MaintenanceService(BaseModuleService):
    MODULE = "maintenance"
    ENTITY = "维保记录"
    OPERATION_TERM = "安排维保"
    LIST_FIELDS = [
        "维保项目", "维保周期", "上次维保日", "下次到期", "停航时间", "完工日期",
        "复航交接单号", "停航记录", "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["维保项目", "维保周期"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "待试航", "已复航", "已撤回"]
    ACTION_RULES = {
        "安排维保": "已确认",
        # 完工申报由 _report_completion 处理，这里只登记动作名，
        # 不写目标状态，避免被通用状态流转直接改掉。
        "完工申报": "待试航",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
    }
    NEGATIVE_ACTIONS = []

    REF_FIELDS = ["vessel_id"]

    # 动作别名：口头说法不同，但落到同一个业务动作。
    ACTION_ALIASES = {"申报完工": "完工申报", "完工报验": "完工申报"}

    def run_action(
        self,
        entry_id: int,
        action: str,
        values: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        values = dict(values or {})
        action = self.ACTION_ALIASES.get(action, action)
        if action == "完工申报":
            return self._report_completion(entry_id, values)
        # 通用状态流转（安排维保/提交确认/撤回）遇到已复航、已撤回的记录时，
        # 不再允许把状态倒回去。
        entry = store.find(self.MODULE, entry_id)
        if entry is not None and entry.get("status") in ("已复航", "已撤回"):
            return None, (
                f"{self.ENTITY}当前状态为 {entry.get('status')}，"
                f"不能再执行「{action}」"
            )
        entry, message = super().run_action(entry_id, action, values)
        if entry is not None and action in ("安排维保", "提交确认"):
            entry["pending"] = action == "提交确认"
        if entry is not None and action == "撤回记录":
            entry["pending"] = False
        return entry, message

    def _report_completion(
        self, entry_id: int, values: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, str]:
        with occupancy.RESERVATION_LOCK:
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            if entry.get("status") == "已复航":
                return entry, f"{self.ENTITY}已复航，返回原结果（{entry.get('复航交接单号')}）"
            if entry.get("status") == "已撤回":
                return None, f"{self.ENTITY}已撤回，不能申报完工"
            if entry.get("status") in ("草稿", "待确认"):
                return None, (
                    f"{self.ENTITY}当前状态为 {entry.get('status')}，"
                    "先安排维保并确认后才能申报完工"
                )
            if not str(entry.get("vessel_id") or "").strip():
                raise DomainError("维保记录未关联船舶，不能申报完工")

            completion = str(values.get("完工日期") or entry.get("完工日期") or "").strip()
            if not completion:
                return None, "完工申报需要提交“完工日期”"
            if occupancy.parse_time(completion) is None:
                return None, f"完工日期格式无法识别：{completion}"

            if values.get("停航时间"):
                entry["停航时间"] = str(values["停航时间"])
            elif not entry.get("停航时间"):
                entry["停航时间"] = str(entry.get("上次维保日") or "")
            entry["完工日期"] = completion
            entry["status"] = "待试航"
            entry["pending"] = True
            entry["abnormal"] = False

            # 完工只把船交到“待试航”，同时开出一张待机务签收的复航交接单。
            handover = self._ensure_handover(entry)
            entry["复航交接单号"] = handover.get("交接单号")
            entry["交接单id"] = handover.get("id")
            entry["停航记录"] = handover.get("停航记录")
            return entry, (
                f"{self.ENTITY}完工已申报，状态待试航；"
                f"已生成复航交接单 {handover.get('交接单号')}，须机务签收试航后才能派船"
            )

    def _ensure_handover(self, entry: dict[str, Any]) -> dict[str, Any]:
        from app.services import service_for

        service = service_for("revival_handover")
        assert service is not None
        return service.ensure_pending(entry.get("vessel_id"), entry.get("id"))

    def vessel_status(self, vessel_id: Any) -> dict[str, Any]:
        """给调度看这艘船现在能不能派：维保状态 + 复航交接状态。"""
        maintenances = [
            row for row in store.rows(self.MODULE)
            if occupancy.same_id(row.get("vessel_id"), vessel_id)
        ]
        handovers = occupancy.handovers_for_vessel(vessel_id)
        pending_handover = next(
            (row for row in handovers
             if row.get("status") in occupancy.HANDOVER_PENDING_STATUSES),
            None,
        )
        awaiting_trial = [
            row for row in maintenances
            if row.get("status") == "待试航"
        ]
        effective = occupancy.latest_effective_handover(vessel_id)
        # 从未进过维保的船默认可派；进过维保的船必须有一张已生效的交接单。
        ever_in_maintenance = any(
            row.get("复航交接单号") or row.get("交接单id") for row in maintenances
        )
        eligible = (
            pending_handover is None
            and not awaiting_trial
            and (effective is not None or not ever_in_maintenance)
        )
        return {
            "vessel_id": vessel_id,
            "eligible": eligible,
            "maintenance_status": (
                max(maintenances, key=lambda row: int(row.get("id", 0))).get("status")
                if maintenances else None
            ),
            "awaiting_trial": [row.get("id") for row in awaiting_trial],
            "pending_handover_id": pending_handover.get("id") if pending_handover else None,
            "effective_handover_id": effective.get("id") if effective else None,
            "release_time": effective.get("实际释放时间") if effective else None,
        }
