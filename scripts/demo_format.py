#!/usr/bin/env python3
"""demo.sh 的输出格式化辅助：从 stdin 读取服务 JSON 并打印中文摘要。

用法：
    demo_format.py diag     # Diagnosis 或 {record, diagnosis} 响应
    demo_format.py records  # RecordOut 列表
仅使用标准库。
"""
import json
import sys

VERDICT_CN = {"good": "确定好", "bad": "确定坏", "pending": "待查"}


def fmt_new(items):
    parts = []
    for x in items:
        if x.get("newly_confirmed"):
            cn = "好" if x["verdict"] == "good" else "坏"
            parts.append(f'{x["id"]}={cn}')
    return "、".join(parts) or "无新确认"


def show_diag(payload):
    d = payload.get("diagnosis", payload)
    print(f'  可行故障组合: {d["feasible_assignment_count"]}  '
          f'有效记录: {d["counts"]["active_records"]}')
    for c in d["components"]:
        kind = "灯条" if c["kind"] == "light" else "插口"
        print(f'  {kind} {c["id"]:>3} {c["label"]:<12} -> '
              f'{VERDICT_CN[c["verdict"]]}')
    r = d.get("recommendation")
    if r:
        print(f'  推荐下一对: {r["light_id"]} + {r["socket_id"]} '
              f'({r["light_label"]} + {r["socket_label"]})')
        on = r["if_on"]
        off = r["if_off"]
        print(f'    若亮: 排除 {on["eliminated_combinations"]} 组合, '
              f'新确认 [{fmt_new(on["confirmed"])}]')
        print(f'    若灭: 排除 {off["eliminated_combinations"]} 组合, '
              f'新确认 [{fmt_new(off["confirmed"])}]')
    else:
        print("  无推荐:", d.get("recommendation_code"),
              d.get("recommendation_reason", ""))


def show_records(records):
    for r in records:
        note = r.get("note") or ""
        print(f'  #{r["id"]:>2} {r["light_id"]}+{r["socket_id"]:<3} '
              f'{r["result"]:<3} {r["status"]:<9} {note}')


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "diag"
    data = json.load(sys.stdin)
    if mode == "records":
        show_records(data)
    else:
        show_diag(data)


if __name__ == "__main__":
    main()
