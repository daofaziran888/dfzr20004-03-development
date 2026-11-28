"""通用接口契约；模块字段由领域服务持有，不再为每个模块复制一份模型类。"""
from __future__ import annotations

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field

T = TypeVar("T")


class PageResult(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int = 1
    size: int = 20


class ActionResult(BaseModel):
    ok: bool
    message: str
    entry: dict[str, Any] | None = None


class EntryPayload(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)
    remark: str | None = None


class ActionPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    action: str
    remark: str | None = None
    # 动作参数：试航时段、关联航次、签收人等业务字段随动作一起提交。
    # 保持默认空字典，旧的前端/脚本只传 action 时行为不变。
    values: dict[str, Any] = Field(default_factory=dict)

    def action_values(self) -> dict[str, Any]:
        """兼容两种写法：参数放在 values 里，或直接平铺在请求体顶层。"""
        merged = dict(self.values)
        for key, value in (self.model_extra or {}).items():
            merged.setdefault(key, value)
        return merged
