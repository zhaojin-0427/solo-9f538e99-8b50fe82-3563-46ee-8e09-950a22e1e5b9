"""/docs 一键演示用的固定场景与脚本化叙述。

场景：4 条灯条 + 4 个低压插口，两类故障上限均为 2。
物理真相（仅用于脚本演示，服务本身只根据上报记录推理）：
    灯条 L2 故障、插口 S3 故障。
因此任意一对的真实亮灭为“两件都好才亮”。
"""

from .schemas import RegistryInit

DEMO_REGISTRY = RegistryInit(
    lights=[
        {"id": "L1", "label": "展柜左灯条"},
        {"id": "L2", "label": "展柜中灯条"},
        {"id": "L3", "label": "展柜右灯条"},
        {"id": "L4", "label": "展柜顶灯条"},
    ],
    sockets=[
        {"id": "S1", "label": "测试台低压插口"},
        {"id": "S2", "label": "柜顶层板插口"},
        {"id": "S3", "label": "柜中层板插口"},
        {"id": "S4", "label": "备用低压插口"},
    ],
    max_faulty_lights=2,
    max_faulty_sockets=2,
)

# 供 scripts/demo.sh 与文档引用的换插叙述（每一步都是一次真实上报）。
DEMO_REPORTS: list[dict] = [
    # 1) 最初现象：L1 插到 S3（中层层板插口），不亮
    {"light_id": "L1", "socket_id": "S3", "result": "off",
     "note": "最初故障现象：左灯条插中层板插口，不亮"},
    # 2) 换插口：L1 改插 S1（测试台插口），亮 -> L1、S1 都好
    {"light_id": "L1", "socket_id": "S1", "result": "on",
     "note": "换插到测试台插口，灯亮"},
    # 3) 换灯条：L2 插到已确认好的 S1，灭 -> L2 确定坏
    {"light_id": "L2", "socket_id": "S1", "result": "off",
     "note": "换中灯条插测试台插口，不亮"},
    # 4) 再验证插口：L3 插到 S3，灭 -> 结合前面可锁定 S3
    {"light_id": "L3", "socket_id": "S3", "result": "off",
     "note": "右灯条插中层板插口，不亮"},
]

# 一条自相矛盾的上报：L1+S1 已报过 on，再报 off 必须被退回。
DEMO_CONTRADICTION = {
    "light_id": "L1",
    "socket_id": "S1",
    "result": "off",
    "note": "演示矛盾记录：同一对又报灭",
}

# 一条“误报”：把 L4+S2 的实际结果错记成 on（实际两件都好，on 恰好为真，
# 不会造成矛盾；这里改用一条会误导判定的误报，随后撤回）。
# 为让撤回效果可见，误报内容为 L4 + S3 报 on —— 但 S3 已被锁定为坏，
# 该记录会与既有结论矛盾并被退回，因此误报脚本使用“看似合理但错误”的
# 另一组：在仅完成前两步时注入。完整演示脚本见 scripts/demo.sh。
DEMO_FALSE_REPORT = {
    "light_id": "L4",
    "socket_id": "S2",
    "result": "on",
    "note": "误报演示：现场暂未试这一对，先登记了一条猜测性的亮记录",
}
