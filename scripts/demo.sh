#!/usr/bin/env bash
# 展柜灯条复检流程的命令行演示：换插上报 -> 综合判定/推荐 -> 矛盾退回 -> 误报撤回重判。
# 用法：先启动服务（docker compose up --build 或 uvicorn app.main:app --port 8000），
#       然后 bash scripts/demo.sh [BASE_URL]
set -euo pipefail

BASE="${1:-http://localhost:8000}"
PY="${PYTHON:-python3}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FMT="$PY $SCRIPT_DIR/demo_format.py"

if ! command -v curl >/dev/null 2>&1; then
  echo "需要 curl" >&2; exit 1
fi

echo "==> 等待服务 ${BASE}/api/health ..."
for i in $(seq 1 30); do
  if curl -fsS "${BASE}/api/health" >/dev/null 2>&1; then break; fi
  sleep 1
  if [ "$i" = 30 ]; then echo "服务未就绪" >&2; exit 1; fi
done
curl -sS "${BASE}/api/health"; echo

post() { # post <path> <json>
  curl -sS -X POST "${BASE}${1}" -H 'Content-Type: application/json' -d "$2"
}

echo; echo "==> 1) 一键载入 4 灯条 + 4 插口演示场景（会清空旧数据）"
post /api/demo/seed '{}' | $FMT diag

echo; echo "==> 2) 换插试验 1：L1 插 S3（中层板插口），灯灭"
post /api/tests '{"light_id":"L1","socket_id":"S3","result":"off","note":"最初不亮"}' | $FMT diag

echo; echo "==> 3) 换插试验 2：L1 改插 S1（测试台插口），灯亮 => L1、S1 都好"
post /api/tests '{"light_id":"L1","socket_id":"S1","result":"on","note":"换测试台插口亮"}' | $FMT diag

echo; echo "==> 4) 换插试验 3：L2 插已确认好的 S1，灯灭 => L2 确定坏；连带 S3 确定坏"
post /api/tests '{"light_id":"L2","socket_id":"S1","result":"off","note":"换中灯条仍灭"}' | $FMT diag

echo; echo "==> 5) 误报：把尚未验证的 L4+S1 猜成灭（S1 已好 => L4 被误判坏）"
FALSE_BODY="$(post /api/tests '{"light_id":"L4","socket_id":"S1","result":"off","note":"演示误报"}')"
printf '%s' "$FALSE_BODY" | $FMT diag
FALSE_ID="$(printf '%s' "$FALSE_BODY" | "$PY" -c 'import sys,json; print(json.load(sys.stdin)["record"]["id"])')"
echo "    误报记录 id = ${FALSE_ID}"

echo; echo "==> 6) 撤回误报 #${FALSE_ID} => 自动重判，L4/L3 回到待查"
post "/api/records/${FALSE_ID}/withdraw" '{"reason":"现场核对为误记"}' | $FMT diag

echo; echo "==> 7) 继续换插：L3+S2 灭、L4+S2 灭（上限联动 => S2 坏、S4 必好）"
post /api/tests '{"light_id":"L3","socket_id":"S2","result":"off"}' >/dev/null
post /api/tests '{"light_id":"L4","socket_id":"S2","result":"off"}' | $FMT diag

echo; echo "==> 8) 矛盾记录：L1+S2 上报亮（与 #2/#3/#5/#6 及上限冲突）=> 期望 HTTP 409 退回"
set +e
curl -sS -X POST "${BASE}/api/tests" -H 'Content-Type: application/json' \
  -d '{"light_id":"L1","socket_id":"S2","result":"on","note":"演示矛盾"}' \
  -o /tmp/demo_conflict.json -w '%{http_code}' > /tmp/demo_conflict.code
set -e
echo "    HTTP 状态: $(cat /tmp/demo_conflict.code)"
"$PY" -m json.tool /tmp/demo_conflict.json

echo; echo "==> 9) 同对重复上报 L1+S1=on => 期望 409 DUPLICATE_ACTIVE_RECORD"
curl -sS -o /tmp/demo_dup.json -w 'HTTP %{http_code}\n' -X POST "${BASE}/api/tests" \
  -H 'Content-Type: application/json' \
  -d '{"light_id":"L1","socket_id":"S1","result":"on"}'
"$PY" -c 'import json; e=json.load(open("/tmp/demo_dup.json"))["error"]; print("  ", e["code"], "-", e["message"])'

echo; echo "==> 10) 记录列表（active / rejected / withdrawn 各状态）"
curl -sS "${BASE}/api/records?limit=20" | $FMT records

echo; echo "==> 演示完成。浏览器打开 ${BASE}/docs 可手动复现以上每一步。"
