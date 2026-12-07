"""FastAPI 应用：展柜灯条 × 低压插口 复检接口。

启动（本地）：
    uvicorn app.main:app --reload --port 8000
容器：
    docker compose up --build
交互式文档：http://localhost:8000/docs
"""

from __future__ import annotations

import os
from typing import Any

from fastapi import Body, Depends, FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from . import database as dbmod
from .database import Database, record_to_dict
from .demo import DEMO_CONTRADICTION, DEMO_REGISTRY, DEMO_REPORTS
from .engine import (
    STATUS_ACTIVE,
    STATUS_REJECTED,
    Component,
    TestRecord,
    build_diagnosis_payload,
    enumerate_feasible,
    find_conflict_core,
)
from .schemas import (
    DiagnosisOut,
    RegistryInit,
    RegistryViewOut,
    RecordOut,
    TestReportIn,
    TestReportResponse,
    WithdrawIn,
    WithdrawResponse,
)

APP_TITLE = "展柜灯条复检诊断 API"
APP_VERSION = "1.0.0"
APP_DESCRIPTION = """
布展员在展柜前遇到「灯条插上不亮」时，用本服务登记至多 12 条灯条与 12 个
低压插口（两类故障件数上限各 ≤ 2），逐条上报**实际试过的一对**及其亮灭结果：

- `on` 灯亮 ⇒ 灯条与插口**都好**；
- `off` 灯灭 ⇒ 至少一件坏（灯条坏或插口坏）。

服务枚举满足全部有效记录与故障上限的故障组合，把每个部件判为
**确定好 / 确定坏 / 待查**；矛盾记录会被退回（HTTP 409，不参与判定），
误报可撤回（撤回后自动重判）。存在待查件时，给出下一对推荐试法，
并分别预览「亮」「灭」两种结果下能新确认好坏的部件；若不存在
两种结果都能排除组合的试法，会说明原因。

数据持久化在 SQLite（容器内 `/data/inspection.db`，Compose 已挂载卷）。
在 `/docs` 中可按「登记 → 换插上报 → 查看诊断/推荐 → 矛盾退回 → 撤回重判」
的顺序直接 Try it out。
"""


def _json_request_body_extra(schema_name: str, examples: dict[str, Any]) -> dict[str, Any]:
    """通过 openapi_extra 显式注入请求体示例（/docs 的 Try it out 可直接选用）。"""
    return {
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"$ref": f"#/components/schemas/{schema_name}"},
                    "examples": examples,
                }
            },
        }
    }


REGISTRY_BODY_EXAMPLES = {
    "demo-4x4": {
        "summary": "4 条灯条 + 4 个插口，两类上限各 2",
        "value": DEMO_REGISTRY.model_dump(),
    },
    "minimal-1x1": {
        "summary": "最小场景：1 灯条 + 1 插口",
        "value": {
            "lights": ["L1"],
            "sockets": ["S1"],
            "max_faulty_lights": 2,
            "max_faulty_sockets": 2,
        },
    },
}

RESET_BODY_EXAMPLES = {
    "demo-4x4": {
        "summary": "恢复 4×4 演示登记",
        "value": DEMO_REGISTRY.model_dump(),
    },
}

TEST_BODY_EXAMPLES = {
    "swap-off": {
        "summary": "换插后灯灭（最初现象）",
        "value": {"light_id": "L1", "socket_id": "S3",
                  "result": "off", "note": "左灯条插中层板插口，不亮"},
    },
    "swap-on": {
        "summary": "换插后灯亮（两件都好）",
        "value": {"light_id": "L1", "socket_id": "S1",
                  "result": "on", "note": "换测试台插口，灯亮"},
    },
    "contradiction": {
        "summary": "矛盾记录（会被 409 退回）",
        "value": DEMO_CONTRADICTION,
    },
}


class APIError(Exception):
    """统一业务错误，渲染为 {"error": {"code", "message", "details"}}。"""

    def __init__(self, status_code: int, code: str, message: str,
                 details: dict[str, Any] | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


def create_app(db_path: str | None = None) -> FastAPI:
    app = FastAPI(
        title=APP_TITLE,
        version=APP_VERSION,
        description=APP_DESCRIPTION,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_tags=[
            {"name": "系统", "description": "健康检查与首页"},
            {"name": "登记", "description": "登记灯条、低压插口与两类故障上限"},
            {"name": "检测记录", "description": "上报换插试验、查询与撤回记录"},
            {"name": "复检诊断", "description": "综合判定、矛盾核心与下一对推荐"},
            {"name": "演示", "description": "一键载入演示场景"},
        ],
    )
    app.state.db = Database(db_path)

    @app.exception_handler(APIError)
    async def _api_error_handler(_request, exc: APIError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {
                "code": exc.code,
                "message": exc.message,
                "details": exc.details,
            }},
        )

    def get_db() -> Database:
        return app.state.db

    # ------------------------------------------------------------------
    # 辅助
    # ------------------------------------------------------------------

    def _load_diagnosis(conn) -> dict[str, Any]:
        reg = dbmod.get_registry(conn)
        if reg is None:
            raise APIError(
                404, "REGISTRY_NOT_FOUND",
                "尚未登记灯条与插口，请先调用 POST /api/registry 或 POST /api/demo/seed。",
            )
        light_rows = dbmod.list_components(conn, "lights")
        socket_rows = dbmod.list_components(conn, "sockets")
        lights = [Component(r["id"], r["label"]) for r in light_rows]
        sockets = [Component(r["id"], r["label"]) for r in socket_rows]
        engine_records = dbmod.list_engine_records(conn)
        payload = build_diagnosis_payload(
            lights, sockets,
            reg["max_faulty_lights"], reg["max_faulty_sockets"],
            engine_records,
        )
        active_rows = dbmod.list_records(conn, status=STATUS_ACTIVE, limit=100000)
        payload["active_records"] = [record_to_dict(r) for r in active_rows]
        return payload

    def _registry_view(conn) -> dict[str, Any]:
        reg = dbmod.get_registry(conn)
        if reg is None:
            return {"registered": False, "lights": [], "sockets": []}
        lights = [{"id": r["id"], "label": r["label"]}
                  for r in dbmod.list_components(conn, "lights")]
        sockets = [{"id": r["id"], "label": r["label"]}
                   for r in dbmod.list_components(conn, "sockets")]
        return {
            "registered": True,
            "max_faulty_lights": reg["max_faulty_lights"],
            "max_faulty_sockets": reg["max_faulty_sockets"],
            "created_at": reg["created_at"],
            "lights": lights,
            "sockets": sockets,
        }

    def _perform_withdraw(db: Database, record_id: int,
                           reason: str | None) -> dict[str, Any]:
        with db.transaction() as conn:
            row = dbmod.get_record(conn, record_id)
            if row is None:
                raise APIError(
                    404, "RECORD_NOT_FOUND", f"找不到 id={record_id} 的检测记录。")
            if row["status"] != STATUS_ACTIVE:
                raise APIError(
                    409, "RECORD_NOT_ACTIVE",
                    f"记录 #{record_id} 当前状态为 {row['status']}，只有有效(active)记录可以撤回。",
                    {"record_id": record_id, "status": row["status"]},
                )
            dbmod.mark_withdrawn(conn, record_id, reason)
            diagnosis = _load_diagnosis(conn)
            updated = dbmod.get_record(conn, record_id)
            return {"record": record_to_dict(updated), "diagnosis": diagnosis}

    # ------------------------------------------------------------------
    # 系统 / 首页
    # ------------------------------------------------------------------

    @app.get("/api/health", tags=["系统"], summary="健康检查")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "display-light-recheck",
                "version": APP_VERSION}

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def landing() -> HTMLResponse:
        return HTMLResponse(LANDING_HTML)

    # ------------------------------------------------------------------
    # 登记
    # ------------------------------------------------------------------

    @app.post(
        "/api/registry",
        response_model=DiagnosisOut,
        status_code=201,
        tags=["登记"],
        summary="登记复检台的灯条、插口与故障上限",
        openapi_extra=_json_request_body_extra("RegistryInit", REGISTRY_BODY_EXAMPLES),
        responses={
            409: {"description": "复检台已登记，需先 reset"},
            422: {"description": "参数校验失败（数量/上限/重复 id 等）"},
        },
    )
    def create_registry(
        body: RegistryInit,
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        lights, sockets = body.normalized()
        with db.transaction() as conn:
            if dbmod.get_registry(conn) is not None:
                raise APIError(
                    409, "REGISTRY_EXISTS",
                    "本服务已登记过一次复检台；重复登记请改用 POST /api/registry/reset 清空重建。",
                    {"hint": "POST /api/registry/reset"},
                )
            dbmod.insert_registry(
                conn,
                max_faulty_lights=body.max_faulty_lights,
                max_faulty_sockets=body.max_faulty_sockets,
                lights=lights,
                sockets=sockets,
            )
            return _load_diagnosis(conn)

    @app.post(
        "/api/registry/reset",
        response_model=DiagnosisOut,
        tags=["登记"],
        summary="清空全部记录并重新登记（演示/复测用）",
        openapi_extra=_json_request_body_extra("RegistryInit", RESET_BODY_EXAMPLES),
    )
    def reset_registry(
        body: RegistryInit,
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        lights, sockets = body.normalized()
        with db.transaction() as conn:
            dbmod.replace_registry(
                conn,
                max_faulty_lights=body.max_faulty_lights,
                max_faulty_sockets=body.max_faulty_sockets,
                lights=lights,
                sockets=sockets,
            )
            return _load_diagnosis(conn)

    @app.get("/api/registry", response_model=RegistryViewOut, tags=["登记"],
             summary="查看当前登记")
    def get_registry_view(db: Database = Depends(get_db)) -> dict[str, Any]:
        with db.read_connection() as conn:
            return _registry_view(conn)

    # ------------------------------------------------------------------
    # 演示种子
    # ------------------------------------------------------------------

    @app.post(
        "/api/demo/seed",
        response_model=DiagnosisOut,
        tags=["演示"],
        summary="一键载入 4 灯条 + 4 插口演示场景（会清空现有数据）",
    )
    def demo_seed(db: Database = Depends(get_db)) -> dict[str, Any]:
        lights, sockets = DEMO_REGISTRY.normalized()
        with db.transaction() as conn:
            dbmod.replace_registry(
                conn,
                max_faulty_lights=DEMO_REGISTRY.max_faulty_lights,
                max_faulty_sockets=DEMO_REGISTRY.max_faulty_sockets,
                lights=lights,
                sockets=sockets,
            )
            return _load_diagnosis(conn)

    @app.get("/api/demo/script", tags=["演示"],
             summary="查看 /docs 演示叙述中推荐的上报步骤（只读说明）")
    def demo_script() -> dict[str, Any]:
        return {
            "registry": DEMO_REGISTRY.model_dump(),
            "reports": DEMO_REPORTS,
            "contradiction_example": DEMO_CONTRADICTION,
            "false_report_example": {
                "light_id": "L4", "socket_id": "S1", "result": "off",
                "note": "误报示例：L1 已在 S1 上验证为好，故该记录会把 L4 误判为坏；撤回后重判恢复",
            },
            "walkthrough": [
                "POST /api/demo/seed 载入场景",
                "按 reports 顺序 POST /api/tests 完成换插",
                "GET /api/diagnosis 查看判定与 recommendation",
                "POST /api/tests 提交 contradiction_example，观察 409 矛盾退回",
                "POST /api/tests 提交误报 (L4,S1,off)，GET /diagnosis 看到 L4 被误判坏",
                "POST /api/records/{误报id}/withdraw 撤回，GET /diagnosis 确认重判恢复",
            ],
        }

    # ------------------------------------------------------------------
    # 检测记录
    # ------------------------------------------------------------------

    @app.post(
        "/api/tests",
        response_model=TestReportResponse,
        status_code=201,
        tags=["检测记录"],
        summary="上报一次实际换插试验（一对灯条+插口及亮灭）",
        openapi_extra=_json_request_body_extra("TestReportIn", TEST_BODY_EXAMPLES),
        responses={
            404: {"description": "未登记或部件不存在"},
            409: {"description": "同对已有有效记录，或记录与现有约束/上限矛盾被退回"},
            422: {"description": "参数校验失败"},
        },
    )
    def submit_test(
        body: TestReportIn,
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        conflict_error: APIError | None = None
        with db.transaction() as conn:
            reg = dbmod.get_registry(conn)
            if reg is None:
                raise APIError(404, "REGISTRY_NOT_FOUND",
                               "请先登记灯条与插口（POST /api/registry 或 /api/demo/seed）。")
            if dbmod.get_component(conn, "lights", body.light_id) is None:
                raise APIError(404, "COMPONENT_NOT_FOUND",
                               f"灯条 {body.light_id} 未登记。",
                               {"kind": "light", "id": body.light_id})
            if dbmod.get_component(conn, "sockets", body.socket_id) is None:
                raise APIError(404, "COMPONENT_NOT_FOUND",
                               f"插口 {body.socket_id} 未登记。",
                               {"kind": "socket", "id": body.socket_id})

            duplicate = dbmod.find_active_pair(conn, body.light_id, body.socket_id)
            if duplicate is not None:
                raise APIError(
                    409, "DUPLICATE_ACTIVE_RECORD",
                    f"灯条 {body.light_id} 与插口 {body.socket_id} 已有一条有效记录 "
                    f"#{duplicate['id']}（结果 {duplicate['result']}）。同一对不能重复上报；"
                    "若原记录是误报，请先撤回它再重新上报。",
                    {"existing_record_id": duplicate["id"],
                     "light_id": body.light_id, "socket_id": body.socket_id},
                )

            light_ids = [r["id"] for r in dbmod.list_components(conn, "lights")]
            socket_ids = [r["id"] for r in dbmod.list_components(conn, "sockets")]
            all_records = dbmod.list_engine_records(conn)
            candidate = TestRecord(
                light_id=body.light_id, socket_id=body.socket_id,
                result=body.result, status=STATUS_ACTIVE,
            )
            active_plus_candidate = [r for r in all_records
                                     if r.status == STATUS_ACTIVE] + [candidate]
            feasible = enumerate_feasible(
                light_ids, socket_ids,
                reg["max_faulty_lights"], reg["max_faulty_sockets"],
                active_plus_candidate,
            )

            if feasible:
                record_id = dbmod.insert_record(
                    conn, light_id=body.light_id, socket_id=body.socket_id,
                    result=body.result, status=STATUS_ACTIVE, note=body.note)
                diagnosis = _load_diagnosis(conn)
                row = dbmod.get_record(conn, record_id)
                return {"record": record_to_dict(row), "diagnosis": diagnosis}

            # 矛盾：求极小冲突核心，并把这次退回的上报留痕为 rejected。
            core = find_conflict_core(
                light_ids, socket_ids,
                reg["max_faulty_lights"], reg["max_faulty_sockets"],
                all_records, candidate,
            )
            rejected_id = dbmod.insert_record(
                conn, light_id=body.light_id, socket_id=body.socket_id,
                result=body.result, status=STATUS_REJECTED,
                note=body.note,
            )
            core_view = [
                {"id": r.id, "light_id": r.light_id, "socket_id": r.socket_id,
                 "result": r.result, "status": r.status}
                for r in core
            ]
            conflicting_ids = [r.id for r in core if r.id is not None]
            conflict_error = APIError(
                409, "CONTRADICTORY_RECORD",
                "该记录与现有有效记录及故障件数上限矛盾，已退回且不计入复检判定。"
                "请核对实际亮灭、部件编号或故障上限；若某条历史记录为误报，可撤回后再试。",
                {
                    "submitted": {
                        "light_id": body.light_id,
                        "socket_id": body.socket_id,
                        "result": body.result,
                    },
                    "rejected_record_id": rejected_id,
                    "conflicting_record_ids": conflicting_ids,
                    "conflict_core": core_view,
                    "max_faulty_lights": reg["max_faulty_lights"],
                    "max_faulty_sockets": reg["max_faulty_sockets"],
                },
            )
        # 事务块正常退出，rejected 留痕已提交；再把矛盾作为 409 返回。
        assert conflict_error is not None
        raise conflict_error

    @app.get("/api/records", response_model=list[RecordOut], tags=["检测记录"],
             summary="查询检测记录（可按状态/部件过滤）")
    def list_records(
        status: str | None = None,
        light_id: str | None = None,
        socket_id: str | None = None,
        limit: int = 500,
        db: Database = Depends(get_db),
    ) -> list[dict[str, Any]]:
        if status is not None and status not in ("active", "withdrawn", "rejected"):
            raise APIError(422, "INVALID_FILTER",
                           "status 只能是 active / withdrawn / rejected。")
        limit = max(1, min(limit, 5000))
        with db.read_connection() as conn:
            rows = dbmod.list_records(
                conn, status=status, light_id=light_id,
                socket_id=socket_id, limit=limit)
            return [record_to_dict(r) for r in rows]

    @app.get("/api/records/{record_id}", response_model=RecordOut,
             tags=["检测记录"], summary="查询单条记录")
    def get_record(record_id: int, db: Database = Depends(get_db)) -> dict[str, Any]:
        with db.read_connection() as conn:
            row = dbmod.get_record(conn, record_id)
            if row is None:
                raise APIError(404, "RECORD_NOT_FOUND", f"找不到 id={record_id} 的记录。")
            return record_to_dict(row)

    @app.post("/api/records/{record_id}/withdraw",
              response_model=WithdrawResponse, tags=["检测记录"],
              summary="撤回一条有效（误报）记录，撤回后自动重判")
    def withdraw_record(
        record_id: int,
        body: WithdrawIn | None = Body(default=None),
        db: Database = Depends(get_db),
    ) -> dict[str, Any]:
        reason = body.reason if body is not None else None
        return _perform_withdraw(db, record_id, reason)

    @app.delete("/api/records/{record_id}",
                response_model=WithdrawResponse, tags=["检测记录"],
                summary="撤回记录（DELETE 别名，等价于 POST .../withdraw）")
    def delete_record(record_id: int, reason: str | None = None,
                      db: Database = Depends(get_db)) -> dict[str, Any]:
        return _perform_withdraw(db, record_id, reason)

    # ------------------------------------------------------------------
    # 诊断
    # ------------------------------------------------------------------

    @app.get("/api/diagnosis", response_model=DiagnosisOut, tags=["复检诊断"],
             summary="获取综合判定与下一对推荐")
    def diagnosis(db: Database = Depends(get_db)) -> dict[str, Any]:
        with db.read_connection() as conn:
            return _load_diagnosis(conn)

    return app


app = create_app(os.environ.get("INSPECTION_DB") or None)


LANDING_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>展柜灯条复检诊断 API</title>
<style>
  :root { color-scheme: light; }
  body { font-family: -apple-system, "PingFang SC", "Microsoft YaHei", Segoe UI, sans-serif;
         margin: 0; background: #f4f6f9; color: #1f2937; line-height: 1.6; }
  .wrap { max-width: 960px; margin: 0 auto; padding: 32px 20px 64px; }
  h1 { font-size: 26px; margin: 0 0 8px; }
  .sub { color: #6b7280; margin-bottom: 24px; }
  .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 14px; }
  .card { background: #fff; border: 1px solid #e5e7eb; border-radius: 12px; padding: 18px;
          box-shadow: 0 1px 2px rgba(0,0,0,.04); }
  .card h3 { margin: 0 0 8px; font-size: 16px; }
  .num { display:inline-block; width:24px; height:24px; border-radius:50%; background:#2563eb;
         color:#fff; text-align:center; line-height:24px; font-size:13px; margin-right:6px; }
  a.btn { display:inline-block; background:#2563eb; color:#fff !important; text-decoration:none;
          padding:10px 18px; border-radius:8px; margin: 8px 8px 0 0; font-weight:600; }
  a.btn.secondary { background:#fff; color:#2563eb !important; border:1px solid #2563eb; }
  pre { background:#0f172a; color:#e2e8f0; padding:14px 16px; border-radius:10px; overflow:auto;
        font-size:13px; }
  table { border-collapse: collapse; width: 100%; background:#fff; border-radius:12px; overflow:hidden; }
  th, td { border: 1px solid #e5e7eb; padding: 8px 10px; text-align: left; font-size: 14px; }
  th { background:#f1f5f9; }
  .good { color:#15803d; font-weight:700; }
  .bad { color:#b91c1c; font-weight:700; }
  .pending { color:#b45309; font-weight:700; }
  #board { margin-top: 22px; }
  .muted { color:#6b7280; font-size:13px; }
  code { background:#eef2ff; padding:1px 6px; border-radius:4px; }
</style>
</head>
<body>
<div class="wrap">
  <h1>💡 展柜灯条复检诊断服务</h1>
  <div class="sub">FastAPI + SQLite · 灯条/插口各至多 12 件、故障上限各至多 2 件 · 亮则两件都好，灭则至少一件坏</div>

  <p>
    <a class="btn" href="/docs">打开 /docs 交互式演示（推荐）</a>
    <a class="btn secondary" href="/redoc">ReDoc 文档</a>
    <a class="btn secondary" href="/api/diagnosis">查看 /api/diagnosis</a>
    <a class="btn secondary" href="/api/health">健康检查</a>
  </p>

  <div class="cards" style="margin-top:24px">
    <div class="card"><h3><span class="num">1</span>登记</h3>
      <div class="muted">在 <code>/docs</code> 调用 <code>POST /api/demo/seed</code> 一键载入 4×4 演示场景，或 <code>POST /api/registry</code> 登记自己的部件与上限。</div></div>
    <div class="card"><h3><span class="num">2</span>换插上报</h3>
      <div class="muted">每次调用 <code>POST /api/tests</code>，只报<b>实际试过</b>的一对灯条+插口与 <code>on/off</code>。</div></div>
    <div class="card"><h3><span class="num">3</span>综合判定</h3>
      <div class="muted"><code>GET /api/diagnosis</code> 给出每件 <span class="good">确定好</span>/<span class="bad">确定坏</span>/<span class="pending">待查</span>，并推荐下一对。</div></div>
    <div class="card"><h3><span class="num">4</span>退回与撤回</h3>
      <div class="muted">矛盾记录返回 409 并附冲突核心；误报用 <code>POST /api/records/{id}/withdraw</code> 撤回，自动重判。</div></div>
  </div>

  <div id="board" class="card">
    <h3>当前诊断看板 <span class="muted" id="board-status">（加载中…）</span></h3>
    <div id="board-body" class="muted">正在读取 /api/diagnosis …</div>
  </div>

  <h2 style="font-size:19px;margin-top:32px">/docs 演示顺序（换插 → 矛盾退回 → 撤回重判）</h2>
  <pre>POST /api/demo/seed
POST /api/tests  {"light_id":"L1","socket_id":"S3","result":"off"}
POST /api/tests  {"light_id":"L1","socket_id":"S1","result":"on"}
POST /api/tests  {"light_id":"L2","socket_id":"S1","result":"off"}
GET  /api/diagnosis
POST /api/tests  {"light_id":"L4","socket_id":"S1","result":"off"}   # 误报：L4 被误判坏
POST /api/records/&lt;误报id&gt;/withdraw                                      # 撤回后重判恢复
POST /api/tests  {"light_id":"L1","socket_id":"S2","result":"on"}     # 矛盾记录 -> 409 退回</pre>
  <p class="muted">完整自动化脚本：<code>scripts/demo.sh</code>；自测：<code>pytest -q</code>。</p>
</div>
<script>
async function refreshBoard() {
  const status = document.getElementById('board-status');
  const body = document.getElementById('board-body');
  try {
    const h = await fetch('/api/health').then(r => r.json());
    const d = await fetch('/api/diagnosis').then(r => r.json());
    if (!d.registered && d.max_faulty_lights === undefined && d.components === undefined) {
      // 404 错误体
      status.textContent = '（尚未登记）';
      body.innerHTML = '请先到 <a href="/docs">/docs</a> 调用 <code>POST /api/demo/seed</code>。';
      return;
    }
    status.textContent = `（可行故障组合 ${d.feasible_assignment_count} 种 · 有效记录 ${d.counts.active_records} 条）`;
    const rows = d.components.map(c =>
      `<tr><td>${c.kind === 'light' ? '灯条' : '插口'}</td><td>${c.id}</td><td>${c.label}</td>` +
      `<td class="${c.verdict}">${ {good:'确定好',bad:'确定坏',pending:'待查'}[c.verdict] }</td></tr>`).join('');
    let rec = '';
    if (d.recommendation) {
      const r = d.recommendation;
      const fmt = b => b.confirmed.filter(x=>x.newly_confirmed)
        .map(x => `${x.id}→${x.verdict==='good'?'好':'坏'}`).join('、') || '无新确认';
      rec = `<p style="margin-top:12px"><b>推荐下一对：</b>${r.light_id}（${r.light_label}）+ ${r.socket_id}（${r.socket_label}）<br>
        <span class="muted">若亮：排除 ${r.if_on.eliminated_combinations} 种组合，新确认 ${fmt(r.if_on)}；
        若灭：排除 ${r.if_off.eliminated_combinations} 种组合，新确认 ${fmt(r.if_off)}。</span></p>`;
    } else {
      rec = `<p style="margin-top:12px"><b>暂无推荐试法：</b>${d.recommendation_reason || ''}</p>`;
    }
    body.innerHTML = `<table><thead><tr><th>类型</th><th>编号</th><th>名称</th><th>判定</th></tr></thead>
      <tbody>${rows}</tbody></table>${rec}`;
  } catch (e) {
    status.textContent = '（读取失败）';
    body.textContent = String(e);
  }
}
refreshBoard();
</script>
</body>
</html>
"""
