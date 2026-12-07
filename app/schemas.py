"""API 请求/响应模型。"""

from __future__ import annotations

from typing import Literal, Optional, Union

from pydantic import BaseModel, Field, field_validator, model_validator

from .engine import MAX_COMPONENTS_PER_KIND, MAX_FAULT_CAP


class ComponentSpec(BaseModel):
    """登记一个部件；label 省略时用 id 作为展示名。"""

    id: str = Field(
        ..., min_length=1, max_length=64,
        description="部件编号，同一类内唯一，例如 L1、S2",
        examples=["L1"],
    )
    label: Optional[str] = Field(
        default=None, max_length=128,
        description="便于布展员识别的名称，例如“展柜左灯条”",
        examples=["展柜左灯条"],
    )

    @field_validator("id")
    @classmethod
    def _strip_id(cls, v: str) -> str:
        v = v.strip()
        if not v or any(ch.isspace() for ch in v):
            raise ValueError("部件 id 不能为空且不能包含空白字符")
        return v

    @field_validator("label")
    @classmethod
    def _strip_label(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None


# 既接受 "L1" 简写，也接受 {"id": "L1", "label": "..."} 完整写法。
ComponentInput = Union[str, ComponentSpec]


class RegistryInit(BaseModel):
    """登记一次复检台的全部灯条与低压插口。"""

    lights: list[ComponentInput] = Field(
        ..., min_length=1, max_length=MAX_COMPONENTS_PER_KIND,
        description=f"灯条清单，1..{MAX_COMPONENTS_PER_KIND} 条；可传字符串或对象",
    )
    sockets: list[ComponentInput] = Field(
        ..., min_length=1, max_length=MAX_COMPONENTS_PER_KIND,
        description=f"低压插口清单，1..{MAX_COMPONENTS_PER_KIND} 个；可传字符串或对象",
    )
    max_faulty_lights: int = Field(
        default=MAX_FAULT_CAP, ge=0, le=MAX_FAULT_CAP,
        description="灯条故障件数上限，取值 0..2（最多 2 件）",
    )
    max_faulty_sockets: int = Field(
        default=MAX_FAULT_CAP, ge=0, le=MAX_FAULT_CAP,
        description="低压插口故障件数上限，取值 0..2（最多 2 件）",
    )

    @model_validator(mode="after")
    def _check_unique(self) -> "RegistryInit":
        for name, items in (("lights", self.lights), ("sockets", self.sockets)):
            ids = [self._cid(item) for item in items]
            if len(set(ids)) != len(ids):
                raise ValueError(f"{name} 中存在重复的部件 id: {ids}")
        return self

    @staticmethod
    def _cid(item: ComponentInput) -> str:
        return item.strip() if isinstance(item, str) else item.id

    def normalized(self) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
        """返回 ((id, label), ...) 的灯条/插口清单，保持登记顺序。"""
        lights: list[tuple[str, str]] = []
        for item in self.lights:
            if isinstance(item, str):
                cid = item.strip()
                lights.append((cid, cid))
            else:
                lights.append((item.id, item.label or item.id))
        sockets: list[tuple[str, str]] = []
        for item in self.sockets:
            if isinstance(item, str):
                cid = item.strip()
                sockets.append((cid, cid))
            else:
                sockets.append((item.id, item.label or item.id))
        return lights, sockets


class TestReportIn(BaseModel):
    """上报一次“实际试过的一对 + 亮灭结果”。"""

    light_id: str = Field(..., min_length=1, max_length=64, description="实际插接的灯条编号")
    socket_id: str = Field(..., min_length=1, max_length=64, description="实际插接的低压插口编号")
    result: Literal["on", "off"] = Field(
        ...,
        description="on=灯亮（两件都好）；off=灯灭（至少一件坏）",
    )
    note: Optional[str] = Field(default=None, max_length=500, description="可选备注，如换插位置、现象")

    @field_validator("light_id", "socket_id")
    @classmethod
    def _strip_ids(cls, v: str) -> str:
        v = v.strip()
        if not v or any(ch.isspace() for ch in v):
            raise ValueError("部件 id 不能为空且不能包含空白字符")
        return v

    @field_validator("note")
    @classmethod
    def _strip_note(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None


class WithdrawIn(BaseModel):
    """撤回一条误报记录。"""

    reason: Optional[str] = Field(
        default=None, max_length=500, description="撤回原因，例如“现场确认是接触不良，误记为灯灭”",
    )


# ---------------------------------------------------------------------------
# 输出模型（主要用于 /docs 的响应 schema）
# ---------------------------------------------------------------------------

class RecordOut(BaseModel):
    id: int
    light_id: str
    socket_id: str
    light_label: Optional[str] = None
    socket_label: Optional[str] = None
    result: Literal["on", "off"]
    status: Literal["active", "withdrawn", "rejected"]
    note: Optional[str] = None
    created_at: str
    withdrawn_at: Optional[str] = None
    withdrawal_reason: Optional[str] = None


class ComponentVerdictOut(BaseModel):
    kind: Literal["light", "socket"]
    id: str
    label: str
    verdict: Literal["good", "bad", "pending"]
    basis: str


class ConfirmedItemOut(BaseModel):
    kind: Literal["light", "socket"]
    id: str
    label: str
    verdict: Literal["good", "bad"]
    newly_confirmed: bool


class BranchPreviewOut(BaseModel):
    outcome: Literal["on", "off"]
    remaining_combinations: int
    eliminated_combinations: int
    newly_confirmed_count: int
    confirmed: list[ConfirmedItemOut]


class RecommendationOut(BaseModel):
    light_id: str
    light_label: str
    socket_id: str
    socket_label: str
    selection: dict
    rationale: str
    if_on: BranchPreviewOut
    if_off: BranchPreviewOut


class VerdictSummaryOut(BaseModel):
    light: dict[str, int]
    socket: dict[str, int]
    pending_total: int
    determined_good_total: int
    determined_bad_total: int


class CountsOut(BaseModel):
    lights_registered: int
    sockets_registered: int
    active_records: int
    records_total: int


class DiagnosisOut(BaseModel):
    state_version: int = Field(
        ...,
        description="本诊断对应的数据状态版本：每笔已入账写操作 +1；"
        "同一回包内的部件、上限、判定、推荐与有效记录清单都来自该时点",
    )
    max_faulty_lights: int
    max_faulty_sockets: int
    counts: CountsOut
    feasible_assignment_count: int
    verdict_summary: VerdictSummaryOut
    components: list[ComponentVerdictOut]
    active_records: list[RecordOut]
    recommendation: Optional[RecommendationOut]
    recommendation_code: Optional[str] = None
    recommendation_reason: Optional[str] = None


class TestReportResponse(BaseModel):
    record: RecordOut
    diagnosis: DiagnosisOut


class WithdrawResponse(BaseModel):
    record: RecordOut
    diagnosis: DiagnosisOut


class RegistryViewOut(BaseModel):
    registered: bool
    max_faulty_lights: Optional[int] = None
    max_faulty_sockets: Optional[int] = None
    created_at: Optional[str] = None
    lights: list[ComponentSpec]
    sockets: list[ComponentSpec]
