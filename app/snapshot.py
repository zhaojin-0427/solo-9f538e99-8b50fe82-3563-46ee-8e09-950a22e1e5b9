"""诊断快照：保证一次查询只使用同一时点已入账的数据。

背景
----
诊断由四类数据共同决定：登记部件、两类故障上限、全部检测记录、状态版本。
若在多次独立 SELECT 之间发生了上报/撤回（另一笔写已提交），逐段拼接会得到
跨时点的自相矛盾结果——例如判定仍按已撤回的记录推理，附的有效记录清单却已
少了一条，或换批重建后用旧上限判新部件。

本模块在**同一个数据库连接/事务**内一次性读齐上述数据，冻结为不可变快照
``StateSnapshot``；随后的枚举、判定与推荐计算全部在锁外基于该快照进行，
计算期间其它合法写操作可以继续入账，但不会影响本快照对应的诊断结果。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Callable

from . import database as dbmod
from .database import Database, record_to_dict
from .engine import Component, TestRecord, build_diagnosis_payload

# 测试/演练用拦截点：读快照前后调用（默认空操作）。
ReadGate = Callable[[str], None]


class DiagnosisComputeError(RuntimeError):
    """基于已入账快照计算诊断（含推荐）时发生的异常。"""


@dataclass(frozen=True)
class StateSnapshot:
    """某一时点已入账状态的不可变副本。"""

    state_version: int
    max_faulty_lights: int
    max_faulty_sockets: int
    lights: tuple[Component, ...]
    sockets: tuple[Component, ...]
    records: tuple[TestRecord, ...]
    active_record_dicts: tuple[dict[str, Any], ...]

    def build_diagnosis(self) -> dict[str, Any]:
        """在锁外基于本快照计算完整诊断（判定 + 推荐 + 有效记录清单）。"""
        payload = build_diagnosis_payload(
            list(self.lights),
            list(self.sockets),
            self.max_faulty_lights,
            self.max_faulty_sockets,
            list(self.records),
        )
        # 有效记录清单与判定来自同一份快照，不可能出现跨时点错位。
        payload["active_records"] = list(self.active_record_dicts)
        payload["state_version"] = self.state_version
        return payload


def load_snapshot(conn: sqlite3.Connection) -> StateSnapshot:
    """在同一连接的同一事务时点内读齐诊断所需的全部数据。"""
    reg = dbmod.get_registry(conn)
    if reg is None:
        raise SnapshotRegistryMissing()

    light_rows = dbmod.list_components(conn, "lights")
    socket_rows = dbmod.list_components(conn, "sockets")
    lights = tuple(Component(r["id"], r["label"]) for r in light_rows)
    sockets = tuple(Component(r["id"], r["label"]) for r in socket_rows)
    records = tuple(dbmod.list_engine_records(conn))
    active_dicts = tuple(
        record_to_dict(r) for r in dbmod.list_active_records_with_labels(conn)
    )
    return StateSnapshot(
        state_version=dbmod.get_state_version(conn),
        max_faulty_lights=reg["max_faulty_lights"],
        max_faulty_sockets=reg["max_faulty_sockets"],
        lights=lights,
        sockets=sockets,
        records=records,
        active_record_dicts=active_dicts,
    )


class SnapshotRegistryMissing(Exception):
    """尚未登记（调用方据此转 404 REGISTRY_NOT_FOUND）。"""


def read_diagnosis_snapshot(db: Database) -> StateSnapshot:
    """只读路径入口：在一个只读快照事务内取齐同一时点的数据。"""
    with db.snapshot_read() as conn:
        return load_snapshot(conn)


def compute_diagnosis(snapshot: StateSnapshot,
                      gate: ReadGate | None = None) -> dict[str, Any]:
    """锁外计算诊断；任何异常统一包装为 DiagnosisComputeError。"""
    try:
        if gate is not None:
            gate("before_compute")
        payload = snapshot.build_diagnosis()
        if gate is not None:
            gate("after_compute")
        return payload
    except DiagnosisComputeError:
        raise
    except Exception as exc:  # 推荐/枚举异常：保留原始异常便于留痕
        raise DiagnosisComputeError(str(exc)) from exc
