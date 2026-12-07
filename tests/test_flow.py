"""复检流程端到端自测：通过 FastAPI TestClient 走真实 HTTP 层 + SQLite。

覆盖：
- 登记校验（数量上限 12、故障上限 0..2、重复 id）
- 完整演示叙事：换插判定 → 误报被误判 → 撤回重判 → 推荐双结果预览
- 矛盾记录 409 退回（含冲突核心）与 rejected 留痕
- 重复有效对 409、撤回状态机错误
- 无推荐的三种原因：全部确定 / 全部组合试过 / 不存在双分支试法
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "recheck-test.db"))
    with TestClient(app) as c:
        yield c


def verdict_map(diagnosis: dict) -> dict[tuple[str, str], str]:
    return {(c["kind"], c["id"]): c["verdict"] for c in diagnosis["components"]}


def post_report(client: TestClient, light: str, socket: str, result: str,
                note: str | None = None):
    payload = {"light_id": light, "socket_id": socket, "result": result}
    if note is not None:
        payload["note"] = note
    return client.post("/api/tests", json=payload)


def seed_demo(client: TestClient) -> dict:
    r = client.post("/api/demo/seed")
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------
# 基础与文档
# ---------------------------------------------------------------------------

def test_health_docs_and_openapi(client: TestClient):
    assert client.get("/api/health").json()["status"] == "ok"
    assert client.get("/docs").status_code == 200
    assert client.get("/redoc").status_code == 200
    assert client.get("/").status_code == 200
    schema = client.get("/openapi.json").json()
    assert schema["info"]["title"] == "展柜灯条复检诊断 API"
    paths = schema["paths"]
    for path in ["/api/registry", "/api/tests", "/api/diagnosis",
                 "/api/records/{record_id}/withdraw", "/api/demo/seed"]:
        assert path in paths


def test_registry_validation_limits(client: TestClient):
    # 超过 12 条灯
    r = client.post("/api/registry", json={
        "lights": [f"L{i}" for i in range(13)],
        "sockets": ["S1"],
    })
    assert r.status_code == 422

    # 故障上限超过 2
    r = client.post("/api/registry", json={
        "lights": ["L1"], "sockets": ["S1"],
        "max_faulty_lights": 3,
    })
    assert r.status_code == 422

    # 重复 id
    r = client.post("/api/registry", json={
        "lights": ["L1", "L1"], "sockets": ["S1"],
    })
    assert r.status_code == 422

    # 恰好 12 + 12 可以登记
    r = client.post("/api/registry", json={
        "lights": [f"L{i}" for i in range(1, 13)],
        "sockets": [f"S{i}" for i in range(1, 13)],
    })
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["counts"]["lights_registered"] == 12
    assert d["counts"]["sockets_registered"] == 12

    # 再次登记 -> 409
    r = client.post("/api/registry", json={"lights": ["L1"], "sockets": ["S1"]})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "REGISTRY_EXISTS"


def test_report_unknown_component_and_no_registry(client: TestClient):
    # 全新库未登记 -> 404
    r = post_report(client, "L1", "S1", "on")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "REGISTRY_NOT_FOUND"

    # 登记后报不存在的部件
    seed_demo(client)
    r = post_report(client, "L99", "S1", "on")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "COMPONENT_NOT_FOUND"
    r = post_report(client, "L1", "S99", "on")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "COMPONENT_NOT_FOUND"

    # 非法结果
    r = client.post("/api/tests", json={"light_id": "L1", "socket_id": "S1",
                                        "result": "maybe"})
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# 完整叙事：换插 -> 判定 -> 误报 -> 撤回 -> 推荐 -> 矛盾退回
# ---------------------------------------------------------------------------

def test_full_demo_narrative_with_withdraw_and_contradiction(client: TestClient):
    seed_demo(client)

    # 步骤 1-3：换插链
    r1 = post_report(client, "L1", "S3", "off", "最初不亮")
    assert r1.status_code == 201, r1.text
    r2 = post_report(client, "L1", "S1", "on", "换测试台插口亮")
    assert r2.status_code == 201, r2.text
    r3 = post_report(client, "L2", "S1", "off", "换中灯条仍灭")
    assert r3.status_code == 201, r3.text

    v = verdict_map(r3.json()["diagnosis"])
    assert v[("light", "L1")] == "good"      # on 记录直接锁定
    assert v[("socket", "S1")] == "good"
    assert v[("light", "L2")] == "bad"       # S1 好 + off => L2 坏
    assert v[("socket", "S3")] == "bad"      # L1 好 + R1 off => S3 坏
    assert v[("light", "L3")] == "pending"
    assert v[("socket", "S2")] == "pending"

    # 误报：(L4,S1) 报灭；S1 已确定好 => L4 被误判坏，且上限联动使 L3 转好
    rf = post_report(client, "L4", "S1", "off", "猜测性误报")
    assert rf.status_code == 201, rf.text
    false_id = rf.json()["record"]["id"]
    vf = verdict_map(rf.json()["diagnosis"])
    assert vf[("light", "L4")] == "bad"
    assert vf[("light", "L3")] == "good"   # 灯条上限 2 已被 L2/L4 占满

    # 撤回误报 -> 重判恢复
    rw = client.post(f"/api/records/{false_id}/withdraw",
                     json={"reason": "现场核对为误记"})
    assert rw.status_code == 200, rw.text
    wbody = rw.json()
    assert wbody["record"]["status"] == "withdrawn"
    assert wbody["record"]["withdrawal_reason"] == "现场核对为误记"
    vw = verdict_map(wbody["diagnosis"])
    assert vw[("light", "L4")] == "pending"
    assert vw[("light", "L3")] == "pending"
    assert wbody["diagnosis"]["counts"]["active_records"] == 3

    # 步骤 5-6：同一插口 S2 上两条灭 + 灯条上限 1? 本场景上限 2，
    # 但 L2 已占一个坏灯名额，L3/L4 若都坏则共 3 件 > 2 => S2 必坏，
    # 且插口坏名额 S2+S3 占满 => S4 必好。
    r5 = post_report(client, "L3", "S2", "off")
    assert r5.status_code == 201, r5.text
    r6 = post_report(client, "L4", "S2", "off")
    assert r6.status_code == 201, r6.text
    d = r6.json()["diagnosis"]
    v = verdict_map(d)
    assert v == {
        ("light", "L1"): "good",
        ("light", "L2"): "bad",
        ("light", "L3"): "pending",
        ("light", "L4"): "pending",
        ("socket", "S1"): "good",
        ("socket", "S2"): "bad",
        ("socket", "S3"): "bad",
        ("socket", "S4"): "good",
    }
    assert d["verdict_summary"]["pending_total"] == 2

    # 推荐：唯一信息量最优的平局取 id 序最前者 (L3,S1)
    rec = d["recommendation"]
    assert rec is not None
    assert (rec["light_id"], rec["socket_id"]) == ("L3", "S1")
    assert rec["selection"]["informative_candidate_count"] == 4
    on_new = [(x["id"], x["verdict"])
              for x in rec["if_on"]["confirmed"] if x["newly_confirmed"]]
    off_new = [(x["id"], x["verdict"])
               for x in rec["if_off"]["confirmed"] if x["newly_confirmed"]]
    assert on_new == [("L3", "good")]
    assert off_new == [("L3", "bad"), ("L4", "good")]
    # 两个结果都确实排除了组合且分支非空
    assert rec["if_on"]["eliminated_combinations"] > 0
    assert rec["if_on"]["remaining_combinations"] > 0
    assert rec["if_off"]["eliminated_combinations"] > 0
    assert rec["if_off"]["remaining_combinations"] > 0
    assert rec["if_on"]["remaining_combinations"] + \
        rec["if_off"]["remaining_combinations"] == d["feasible_assignment_count"]

    # 矛盾记录：(L1,S2) 报亮，与 R2/R3/R5/R6 + 上限冲突 -> 409 退回
    rc = post_report(client, "L1", "S2", "on", "故意矛盾的上报")
    assert rc.status_code == 409
    err = rc.json()["error"]
    assert err["code"] == "CONTRADICTORY_RECORD"
    details = err["details"]
    assert details["conflicting_record_ids"] == [2, 3, 5, 6]
    assert len(details["conflict_core"]) == 5
    rejected_id = details["rejected_record_id"]
    assert rejected_id == 7

    # rejected 留痕可查，且不影响诊断
    rl = client.get("/api/records", params={"status": "rejected"})
    assert rl.status_code == 200
    rej = rl.json()
    assert len(rej) == 1 and rej[0]["id"] == rejected_id and rej[0]["status"] == "rejected"
    d2 = client.get("/api/diagnosis").json()
    assert d2["counts"]["active_records"] == 5
    assert d2["recommendation"]["light_id"] == "L3"

    # 同对重复有效上报 -> 409（提示先撤回）
    dup = post_report(client, "L1", "S1", "on")
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "DUPLICATE_ACTIVE_RECORD"
    assert dup.json()["error"]["details"]["existing_record_id"] == 2

    # 撤回关键 on 记录 R2 -> 重判；重复撤回 -> 409；撤回不存在 -> 404
    w2 = client.post("/api/records/2/withdraw", json={"reason": "测试撤回关键记录"})
    assert w2.status_code == 200
    assert w2.json()["record"]["status"] == "withdrawn"
    assert w2.json()["diagnosis"]["counts"]["active_records"] == 4
    again = client.post("/api/records/2/withdraw", json={})
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "RECORD_NOT_ACTIVE"
    missing = client.post("/api/records/9999/withdraw", json={})
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "RECORD_NOT_FOUND"

    # DELETE 别名也能撤回一条 active 记录（R1）
    dele = client.delete("/api/records/1", params={"reason": "delete alias"})
    assert dele.status_code == 200
    assert dele.json()["record"]["status"] == "withdrawn"


def test_cap_driven_contradiction_core(client: TestClient):
    r = client.post("/api/registry", json={
        "lights": ["L1", "L2"],
        "sockets": ["S1", "S2"],
        "max_faulty_lights": 1,
        "max_faulty_sockets": 1,
    })
    assert r.status_code == 201, r.text

    assert post_report(client, "L1", "S1", "off").status_code == 201
    assert post_report(client, "L2", "S1", "off").status_code == 201
    assert post_report(client, "L1", "S2", "off").status_code == 201
    # 第四条迫使 L2 也坏 -> 灯故障 2 件超过上限 1 -> 矛盾
    c = post_report(client, "L2", "S2", "off")
    assert c.status_code == 409
    err = c.json()["error"]
    assert err["code"] == "CONTRADICTORY_RECORD"
    assert err["details"]["conflicting_record_ids"] == [1, 2, 3]
    core_pairs = {(x["light_id"], x["socket_id"], x["result"])
                  for x in err["details"]["conflict_core"]}
    assert ("L2", "S2", "off") in core_pairs

    # 诊断仍只有 3 条有效记录
    d = client.get("/api/diagnosis").json()
    assert d["counts"]["active_records"] == 3


def test_all_determined_no_recommendation(client: TestClient):
    r = client.post("/api/registry", json={"lights": ["L1"], "sockets": ["S1"]})
    assert r.status_code == 201
    d0 = r.json()
    assert d0["recommendation"] is not None
    assert (d0["recommendation"]["light_id"],
            d0["recommendation"]["socket_id"]) == ("L1", "S1")

    r = post_report(client, "L1", "S1", "on")
    assert r.status_code == 201
    d = r.json()["diagnosis"]
    assert verdict_map(d) == {("light", "L1"): "good", ("socket", "S1"): "good"}
    assert d["recommendation"] is None
    assert d["recommendation_code"] == "ALL_DETERMINED"
    assert "没有待查件" in d["recommendation_reason"]


def test_all_pairs_tested_reason(client: TestClient):
    client.post("/api/registry", json={"lights": ["L1"], "sockets": ["S1"]})
    r = post_report(client, "L1", "S1", "off")
    assert r.status_code == 201
    d = r.json()["diagnosis"]
    # 单次灭 + 上限 2：两件都仍待查，但唯一组合已试过
    assert verdict_map(d)[("light", "L1")] == "pending"
    assert d["recommendation"] is None
    assert d["recommendation_code"] == "ALL_PAIRS_TESTED"
    assert "全部 1 个" in d["recommendation_reason"]


def test_no_informative_pair_when_all_sockets_bad(client: TestClient):
    # 3 灯 × 2 插口，灯上限 1、插口上限 2；用两组“双灯同灭一插口”
    # 把 S1、S2 都逼成确定坏（插口名额恰好 2）。
    r = client.post("/api/registry", json={
        "lights": ["L1", "L2", "L3"],
        "sockets": ["S1", "S2"],
        "max_faulty_lights": 1,
        "max_faulty_sockets": 2,
    })
    assert r.status_code == 201, r.text
    for pair in [("L1", "S1"), ("L2", "S1"), ("L1", "S2"), ("L2", "S2")]:
        resp = post_report(client, *pair, "off")
        assert resp.status_code == 201, resp.text

    d = client.get("/api/diagnosis").json()
    v = verdict_map(d)
    assert v[("socket", "S1")] == "bad"
    assert v[("socket", "S2")] == "bad"
    assert d["recommendation"] is None
    assert d["recommendation_code"] == "NO_INFORMATIVE_PAIR"
    assert "已全部确定为坏" in d["recommendation_reason"]
    # 未试的只有 L3 与两个坏插口，结果必然灭
    assert d["counts"]["active_records"] == 4


def test_reset_clears_data_and_demo_script_endpoint(client: TestClient):
    seed_demo(client)
    post_report(client, "L1", "S1", "on")
    # reset 为 1×1 新场景
    r = client.post("/api/registry/reset", json={
        "lights": ["A1"], "sockets": ["B1"],
        "max_faulty_lights": 1, "max_faulty_sockets": 1,
    })
    assert r.status_code == 200
    d = r.json()
    assert d["counts"]["lights_registered"] == 1
    assert d["counts"]["active_records"] == 0
    # 无记录且上限为 1：A1/B1 都可能好（0 件坏）或坏（1 件坏）=> 待查
    assert verdict_map(d) == {("light", "A1"): "pending",
                               ("socket", "B1"): "pending"}
    assert d["recommendation"] is not None
    assert (d["recommendation"]["light_id"],
            d["recommendation"]["socket_id"]) == ("A1", "B1")

    script = client.get("/api/demo/script")
    assert script.status_code == 200
    assert len(script.json()["reports"]) == 4


def test_record_filters(client: TestClient):
    seed_demo(client)
    post_report(client, "L1", "S3", "off")
    post_report(client, "L1", "S1", "on")
    post_report(client, "L1", "S1", "off")  # 同对重复 -> 409，不产生 active
    # 列表默认按 id 倒序
    all_recs = client.get("/api/records").json()
    assert len(all_recs) >= 2
    active = client.get("/api/records", params={"status": "active"}).json()
    assert all(r["status"] == "active" for r in active)
    by_pair = client.get("/api/records",
                         params={"light_id": "L1", "socket_id": "S1"}).json()
    assert all(r["light_id"] == "L1" and r["socket_id"] == "S1" for r in by_pair)
    bad_filter = client.get("/api/records", params={"status": "bogus"})
    assert bad_filter.status_code == 422
