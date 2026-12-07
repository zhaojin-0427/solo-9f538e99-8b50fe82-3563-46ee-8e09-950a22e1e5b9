"""复检诊断推理引擎（纯标准库，无 IO 依赖，便于测试）。

领域规则
--------
* 登记两类部件：灯条(light) 与低压插口(socket)，每类最多 12 件。
* 每类各有一个故障件数上限 ``cap``（0..2），即所有可行解释中，
  该类故障件数量不得超过上限。
* 每条有效检测记录对应“实际试过的一对”``(light, socket)`` 与亮灭结果：
  - ``on``  灯亮：两件都完好（light 好 且 socket 好）；
  - ``off`` 灯灭：至少一件故障（light 坏 或 socket 坏）。
* 综合全部有效记录，枚举满足约束与上限的所有故障组合：
  - 某部件在所有组合中都完好 -> 确定好(good)
  - 某部件在所有组合中都故障 -> 确定坏(bad)
  - 其余 -> 待查(pending)

状态只由“有效记录(active)”推导；被退回(rejected)与已撤回(withdrawn)
的记录不参与推理。
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations
from typing import Iterable, Sequence

# 结果
RESULT_ON = "on"
RESULT_OFF = "off"

# 记录状态
STATUS_ACTIVE = "active"
STATUS_WITHDRAWN = "withdrawn"
STATUS_REJECTED = "rejected"

# 部件判定
VERDICT_GOOD = "good"
VERDICT_BAD = "bad"
VERDICT_PENDING = "pending"

KIND_LIGHT = "light"
KIND_SOCKET = "socket"

MAX_COMPONENTS_PER_KIND = 12
MAX_FAULT_CAP = 2


@dataclass(frozen=True)
class Component:
    """登记的部件。"""

    id: str
    label: str


@dataclass(frozen=True)
class TestRecord:
    """推理所需的记录视图（数据库行映射而来）。"""

    light_id: str
    socket_id: str
    result: str  # "on" | "off"
    id: int | None = None
    status: str = STATUS_ACTIVE


# 一个故障组合 = (故障灯条集合, 故障插口集合)；集合外的部件视为完好。
FaultAssignment = tuple[frozenset[str], frozenset[str]]


def fault_choices(component_ids: Sequence[str], cap: int) -> list[frozenset[str]]:
    """枚举某一类部件在故障数 <= cap 时所有可能的“故障件集合”。"""
    cap = max(0, min(cap, len(component_ids)))
    choices: list[frozenset[str]] = []
    for k in range(cap + 1):
        for combo in combinations(component_ids, k):
            choices.append(frozenset(combo))
    return choices


def record_holds(record: TestRecord, bad_lights: frozenset[str],
                 bad_sockets: frozenset[str]) -> bool:
    """判断一条记录在给定故障组合下是否成立。"""
    if record.result == RESULT_ON:
        # 灯亮 => 灯条与插口都必须完好
        return record.light_id not in bad_lights and record.socket_id not in bad_sockets
    if record.result == RESULT_OFF:
        # 灯灭 => 至少一件故障
        return record.light_id in bad_lights or record.socket_id in bad_sockets
    raise ValueError(f"未知检测结果: {record.result!r}")


def enumerate_feasible(
    light_ids: Sequence[str],
    socket_ids: Sequence[str],
    max_faulty_lights: int,
    max_faulty_sockets: int,
    records: Iterable[TestRecord],
) -> list[FaultAssignment]:
    """枚举满足全部记录与两类故障上限的故障组合。"""
    active = [r for r in records if r.status == STATUS_ACTIVE]
    light_choices = fault_choices(light_ids, max_faulty_lights)
    socket_choices = fault_choices(socket_ids, max_faulty_sockets)
    feasible: list[FaultAssignment] = []
    for bad_lights in light_choices:
        for bad_sockets in socket_choices:
            if all(record_holds(r, bad_lights, bad_sockets) for r in active):
                feasible.append((bad_lights, bad_sockets))
    return feasible


def classify_ids(component_ids: Sequence[str], feasible: Sequence[FaultAssignment],
                 side: int) -> dict[str, str]:
    """对某一类部件逐件判定 good/bad/pending。

    side=0 看故障灯集合，side=1 看故障插口集合。
    """
    verdicts: dict[str, str] = {}
    total = len(feasible)
    for cid in component_ids:
        bad_count = sum(cid in assignment[side] for assignment in feasible)
        if total > 0 and bad_count == total:
            verdicts[cid] = VERDICT_BAD
        elif bad_count == 0:
            verdicts[cid] = VERDICT_GOOD
        else:
            verdicts[cid] = VERDICT_PENDING
    return verdicts


def _basis(verdict: str, cid: str, feasible: Sequence[FaultAssignment],
           side: int, label: str) -> str:
    total = len(feasible)
    bad_count = sum(cid in a[side] for a in feasible)
    good_count = total - bad_count
    if verdict == VERDICT_GOOD:
        return (f"在全部 {total} 种满足有效记录与故障上限的故障组合中，"
                f"“{label}”均为完好。")
    if verdict == VERDICT_BAD:
        return (f"在全部 {total} 种满足有效记录与故障上限的故障组合中，"
                f"“{label}”均为故障件。")
    return (f"现有记录下存在 {good_count} 种组合判定“{label}”完好、"
            f"{bad_count} 种组合判定其故障，需继续换插试验。")


def _confirmations(
    branch: Sequence[FaultAssignment],
    lights: Sequence[Component],
    sockets: Sequence[Component],
    current_light: dict[str, str],
    current_socket: dict[str, str],
) -> list[dict]:
    """给定某一假设结果对应的可行组合子集，列出其中可确定好坏的部件。

    只返回在该分支下被强制为 good/bad 的部件；``newly_confirmed`` 表示
    它在当前（未含该假设结果）判定中还是待查。
    """
    light_v = classify_ids([c.id for c in lights], branch, 0)
    socket_v = classify_ids([c.id for c in sockets], branch, 1)
    items: list[dict] = []
    for comp in lights:
        v = light_v[comp.id]
        if v in (VERDICT_GOOD, VERDICT_BAD):
            items.append({
                "kind": KIND_LIGHT,
                "id": comp.id,
                "label": comp.label,
                "verdict": v,
                "newly_confirmed": current_light.get(comp.id) == VERDICT_PENDING,
            })
    for comp in sockets:
        v = socket_v[comp.id]
        if v in (VERDICT_GOOD, VERDICT_BAD):
            items.append({
                "kind": KIND_SOCKET,
                "id": comp.id,
                "label": comp.label,
                "verdict": v,
                "newly_confirmed": current_socket.get(comp.id) == VERDICT_PENDING,
            })
    return items


def _split_branch(feasible: Sequence[FaultAssignment], light_id: str,
                  socket_id: str) -> tuple[list[FaultAssignment], list[FaultAssignment]]:
    on_branch = [a for a in feasible
                 if light_id not in a[0] and socket_id not in a[1]]
    off_branch = [a for a in feasible
                  if light_id in a[0] or socket_id in a[1]]
    return on_branch, off_branch


def build_recommendation(
    lights: Sequence[Component],
    sockets: Sequence[Component],
    feasible: Sequence[FaultAssignment],
    light_verdicts: dict[str, str],
    socket_verdicts: dict[str, str],
    active_pairs: set[tuple[str, str]],
) -> tuple[dict | None, str | None, str | None]:
    """选择下一对最值得试的 (灯条, 插口)。

    准入条件：候选对在现有可行组合下，假设亮与假设灭两个分支都非空——
    即两种结果都能排除一部分故障组合（结果不是被现有信息唯一预判的）。

    排序（确定性）：先最大化“两种结果下各自新确认部件数的较小值”，
    再最大化新确认总数，再优先两个端点都待查的组合，最后按 id 字典序。

    返回 ``(recommendation, code, reason)``；无法推荐时 recommendation 为 None，
    并给出 code 与面向布展员的中文原因。
    """
    pending_lights = [c.id for c in lights
                      if light_verdicts.get(c.id) == VERDICT_PENDING]
    pending_sockets = [c.id for c in sockets
                        if socket_verdicts.get(c.id) == VERDICT_PENDING]

    if not pending_lights and not pending_sockets:
        return None, "ALL_DETERMINED", (
            "所有登记的灯条与插口都已判定为确定好或确定坏，没有待查件，"
            "无需继续试验；可按判定结果更换灯条或送修测试台插口。"
        )

    candidates = [(l, s) for l in lights for s in sockets
                  if (l.id, s.id) not in active_pairs]
    if not candidates:
        total_pairs = len(lights) * len(sockets)
        return None, "ALL_PAIRS_TESTED", (
            f"全部 {total_pairs} 个“灯条×插口”组合都已有有效检测记录，"
            "没有尚未试过的对。若怀疑某条误报，可先撤回对应记录后再重新换插。"
        )

    scored: list[dict] = []
    for light, socket in candidates:
        if (light.id, socket.id) in active_pairs:
            continue
        on_branch, off_branch = _split_branch(
            feasible, light.id, socket.id)
        # 两个结果分支都必须能排除组合（两个分支都非空）
        if not on_branch or not off_branch:
            continue
        conf_on = _confirmations(
            on_branch, lights, sockets, light_verdicts, socket_verdicts)
        conf_off = _confirmations(
            off_branch, lights, sockets, light_verdicts, socket_verdicts)
        new_on = sum(1 for item in conf_on if item["newly_confirmed"])
        new_off = sum(1 for item in conf_off if item["newly_confirmed"])
        endpoints_pending = (
            1 if light_verdicts.get(light.id) == VERDICT_PENDING else 0
        ) + (1 if socket_verdicts.get(socket.id) == VERDICT_PENDING else 0)
        scored.append({
            "light": light,
            "socket": socket,
            "on_branch": on_branch,
            "off_branch": off_branch,
            "conf_on": conf_on,
            "conf_off": conf_off,
            "new_on": new_on,
            "new_off": new_off,
            "min_gain": min(new_on, new_off),
            "sum_gain": new_on + new_off,
            "endpoints_pending": endpoints_pending,
        })

    if not scored:
        return None, "NO_INFORMATIVE_PAIR", _no_informative_reason(
            lights, sockets, light_verdicts, socket_verdicts,
            active_pairs, feasible)

    best = sorted(
        scored,
        key=lambda x: (
            -x["min_gain"], -x["sum_gain"], -x["endpoints_pending"],
            x["light"].id, x["socket"].id,
        ),
    )[0]

    total_f = len(feasible)
    rec = {
        "light_id": best["light"].id,
        "light_label": best["light"].label,
        "socket_id": best["socket"].id,
        "socket_label": best["socket"].label,
        "selection": {
            "informative_candidate_count": len(scored),
            "total_candidate_count": len(candidates),
            "min_newly_confirmed": best["min_gain"],
            "total_newly_confirmed": best["sum_gain"],
        },
        "rationale": (
            f"推荐试 “{best['light'].label}”（{best['light'].id}）+"
            f"“{best['socket'].label}”（{best['socket'].id}）：该对尚无有效记录，"
            f"且在当前 {total_f} 种可能故障组合下，亮与灭两种结果都不是必然——"
            f"亮会排除 {total_f - len(best['on_branch'])} 种组合、"
            f"灭会排除 {total_f - len(best['off_branch'])} 种组合；"
            f"两种结果下分别最多可新确认 {best['new_on']} / {best['new_off']} 件部件。"
        ),
        "if_on": {
            "outcome": RESULT_ON,
            "remaining_combinations": len(best["on_branch"]),
            "eliminated_combinations": total_f - len(best["on_branch"]),
            "newly_confirmed_count": best["new_on"],
            "confirmed": best["conf_on"],
        },
        "if_off": {
            "outcome": RESULT_OFF,
            "remaining_combinations": len(best["off_branch"]),
            "eliminated_combinations": total_f - len(best["off_branch"]),
            "newly_confirmed_count": best["new_off"],
            "confirmed": best["conf_off"],
        },
    }
    return rec, None, None


def _no_informative_reason(
    lights: Sequence[Component],
    sockets: Sequence[Component],
    light_verdicts: dict[str, str],
    socket_verdicts: dict[str, str],
    active_pairs: set[tuple[str, str]],
    feasible: Sequence[FaultAssignment],
) -> str:
    """解释为什么不存在“两种结果都能排除组合”的试法。"""
    tested_pairs = len(active_pairs)
    untested = [(l, s) for l in lights for s in sockets
                if (l.id, s.id) not in active_pairs]
    good_lights = [c.id for c in lights
                   if light_verdicts.get(c.id) == VERDICT_GOOD]
    good_sockets = [c.id for c in sockets
                    if socket_verdicts.get(c.id) == VERDICT_GOOD]
    bad_sockets = [c.id for c in sockets
                   if socket_verdicts.get(c.id) == VERDICT_BAD]
    bad_lights = [c.id for c in lights
                  if light_verdicts.get(c.id) == VERDICT_BAD]

    parts = [f"尚有 {len(untested)} 个未试组合，但在现有记录与故障上限"
             f"（当前保留 {len(feasible)} 种故障组合）下，每个未试对的亮灭结果"
             "都已被唯一预判，无法做到“亮、灭都能排除一部分组合”。"]
    if bad_sockets and not good_sockets:
        parts.append(
            f"插口 {('、'.join(bad_sockets))} 已全部确定为坏，而没有任何"
            "确定好的插口；凡接到坏插口的组合必然灭，无法借此区分灯条。"
            "请先更换或送修测试台、取得一只确认完好的低压插口后再登记/换插。")
    elif bad_lights and not good_lights:
        parts.append(
            f"灯条 {('、'.join(bad_lights))} 已全部确定为坏，而没有任何"
            "确定好的灯条；凡接到坏灯条的组合必然灭，无法借此区分插口。"
            "请先更换或取一条确认完好的灯条后再试。")
    elif good_lights or good_sockets:
        parts.append(
            "可优先用已确定完好的部件与待查部件重新配对，并核对是否有记录"
            "被误报；若怀疑历史记录有误，可撤回后重判。")
    else:
        parts.append("建议撤回可能误报的记录，或登记新的灯条/插口后再试。")
    parts.append(f"（已有有效记录 {tested_pairs} 条。）")
    return "".join(parts)


def find_conflict_core(
    light_ids: Sequence[str],
    socket_ids: Sequence[str],
    max_faulty_lights: int,
    max_faulty_sockets: int,
    records: Sequence[TestRecord],
    candidate: TestRecord,
) -> list[TestRecord]:
    """在“现有记录 + 新记录”不可行时，求一个极小矛盾核心（删除法）。

    返回按输入顺序保留的核心记录（含 candidate）。调用方可用其中带 id 的
    既有记录向布展员指出与哪些记录冲突。
    """
    full = list(records) + [candidate]
    core = list(full)
    i = 0
    while i < len(core):
        trial = core[:i] + core[i + 1:]
        if enumerate_feasible(
            light_ids, socket_ids, max_faulty_lights,
            max_faulty_sockets, trial,
        ):
            # 删掉这条后恢复可行 => 它是矛盾核心的必要成员，保留
            i += 1
        else:
            # 删掉后仍不可行 => 它不是极小核心成员，移除
            core.pop(i)
    return core


def build_diagnosis_payload(
    lights: Sequence[Component],
    sockets: Sequence[Component],
    max_faulty_lights: int,
    max_faulty_sockets: int,
    records: Sequence[TestRecord],
) -> dict:
    """汇总一次完整复检判定（供 API 直接序列化）。"""
    active = [r for r in records if r.status == STATUS_ACTIVE]
    light_ids = [c.id for c in lights]
    socket_ids = [c.id for c in sockets]

    feasible = enumerate_feasible(
        light_ids, socket_ids, max_faulty_lights, max_faulty_sockets, active)
    if not feasible:
        # 不变量：所有入库的 active 集合都经过可行性校验，撤回只会缩小约束。
        raise RuntimeError("有效记录集合出现不可行状态，数据一致性被破坏")

    light_verdicts = classify_ids(light_ids, feasible, 0)
    socket_verdicts = classify_ids(socket_ids, feasible, 1)

    components: list[dict] = []
    for comp in lights:
        v = light_verdicts[comp.id]
        components.append({
            "kind": KIND_LIGHT,
            "id": comp.id,
            "label": comp.label,
            "verdict": v,
            "basis": _basis(v, comp.id, feasible, 0, comp.label),
        })
    for comp in sockets:
        v = socket_verdicts[comp.id]
        components.append({
            "kind": KIND_SOCKET,
            "id": comp.id,
            "label": comp.label,
            "verdict": v,
            "basis": _basis(v, comp.id, feasible, 1, comp.label),
        })

    active_pairs = {(r.light_id, r.socket_id) for r in active}
    recommendation, rec_code, rec_reason = build_recommendation(
        lights, sockets, feasible, light_verdicts, socket_verdicts, active_pairs)

    def count_verdict(verdicts: dict[str, str], target: str) -> int:
        return sum(1 for v in verdicts.values() if v == target)

    return {
        "max_faulty_lights": max_faulty_lights,
        "max_faulty_sockets": max_faulty_sockets,
        "counts": {
            "lights_registered": len(lights),
            "sockets_registered": len(sockets),
            "active_records": len(active),
            "records_total": len(records),
        },
        "feasible_assignment_count": len(feasible),
        "verdict_summary": {
            "light": {
                "good": count_verdict(light_verdicts, VERDICT_GOOD),
                "bad": count_verdict(light_verdicts, VERDICT_BAD),
                "pending": count_verdict(light_verdicts, VERDICT_PENDING),
            },
            "socket": {
                "good": count_verdict(socket_verdicts, VERDICT_GOOD),
                "bad": count_verdict(socket_verdicts, VERDICT_BAD),
                "pending": count_verdict(socket_verdicts, VERDICT_PENDING),
            },
            "pending_total": (
                count_verdict(light_verdicts, VERDICT_PENDING)
                + count_verdict(socket_verdicts, VERDICT_PENDING)
            ),
            "determined_good_total": (
                count_verdict(light_verdicts, VERDICT_GOOD)
                + count_verdict(socket_verdicts, VERDICT_GOOD)
            ),
            "determined_bad_total": (
                count_verdict(light_verdicts, VERDICT_BAD)
                + count_verdict(socket_verdicts, VERDICT_BAD)
            ),
        },
        "components": components,
        "recommendation": recommendation,
        "recommendation_code": rec_code,
        "recommendation_reason": rec_reason,
    }
