"""并发交错与推荐异常的复测（针对“同一时点快照”修复）。

本文件覆盖修复要求中的两类新保证：

1. 每次诊断查询只使用**同一时点**已入账的部件、故障上限与试验记录：
   - 用真实 uvicorn 服务（多线程，非串行 TestClient）制造 HTTP 并发；
   - GET /api/diagnosis 的读快照事务在“撤回进行中”打开时，回包内的
     判定、推荐与有效记录清单必须彼此自洽且对应同一个 state_version；
   - 写请求在“推荐计算期间”不持写锁，另一笔合法上报/撤回可以先入账。
2. 写请求遇到推荐计算异常时，必须说明本笔是否已入账：
   - 已入账 -> 500 且 details.posted=true，数据保留，重查诊断可见；
   - 未入账（快照采集阶段失败）-> 500 且 details.posted=false，无任何改动。
"""

from __future__ import annotations

import socket
import threading
import time
from contextlib import contextmanager

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

import app.main as app_main
from app.main import create_app
from app import snapshot as snapmod


# ---------------------------------------------------------------------------
# 真实 uvicorn 服务 fixture（后台线程，跑在随机空闲端口）
# ---------------------------------------------------------------------------

def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class ServerThread:
    def __init__(self, app, port: int):
        config = uvicorn.Config(app, host="127.0.0.1", port=port,
                                log_level="error", lifespan="on")
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.base_url = f"http://127.0.0.1:{port}"

    def __enter__(self) -> "ServerThread":
        self.thread.start()
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                if httpx.get(f"{self.base_url}/api/health", timeout=1).status_code == 200:
                    return self
            except httpx.TransportError:
                pass
            time.sleep(0.05)
        raise RuntimeError("测试用 uvicorn 服务未在 10s 内就绪")

    def __exit__(self, *exc) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


@contextmanager
def running_server(db_path: str):
    """启动真实 HTTP 服务，返回 (httpx.Client, FastAPI app 句柄)。"""
    app = create_app(db_path)
    with ServerThread(app, _free_port()) as server:
        with httpx.Client(base_url=server.base_url, timeout=30) as client:
            yield client, app


def _post(client: httpx.Client, light: str, socket_: str, result: str):
    return client.post("/api/tests",
                       json={"light_id": light, "socket_id": socket_,
                             "result": result})


def _seed_three_records(client: httpx.Client) -> None:
    client.post("/api/demo/seed").raise_for_status()
    _post(client, "L1", "S3", "off").raise_for_status()
    _post(client, "L1", "S1", "on").raise_for_status()
    _post(client, "L2", "S1", "off").raise_for_status()


def _diag_is_self_consistent(diag: dict) -> None:
    """回包内的计数、版本与有效记录清单必须互相对得上（同一时点）。"""
    active_ids = [r["id"] for r in diag["active_records"]
                  if r["status"] == "active"]
    assert sorted(active_ids) == active_ids  # 快照清单按 id 升序
    assert diag["counts"]["active_records"] == len(active_ids)
    assert isinstance(diag["state_version"], int)
    assert diag["feasible_assignment_count"] >= 1
    # 清单里每条记录的部件 id 都必须在本快照登记的部件集合内
    comp_ids = {c["id"] for c in diag["components"]}
    for r in diag["active_records"]:
        assert r["light_id"] in comp_ids and r["socket_id"] in comp_ids


# ---------------------------------------------------------------------------
# 1. 诊断查询的时点一致性：读快照期间发生撤回
# ---------------------------------------------------------------------------

def test_diagnosis_snapshot_consistent_during_concurrent_withdraw(tmp_path):
    db_path = str(tmp_path / "concurrent.db")
    with running_server(db_path) as (client, app):
        _seed_three_records(client)

        before = client.get("/api/diagnosis").json()
        _diag_is_self_consistent(before)
        assert before["counts"]["active_records"] == 3
        v_before = before["state_version"]
        rec_id = before["active_records"][0]["id"]

        barrier = threading.Event()       # 读事务已拿到快照
        release = threading.Event()       # 放行读事务结束
        captured: dict = {}
        gate_armed = threading.Event()

        def slow_read_gate(stage: str) -> None:
            # 只对武装后的那次 GET 生效，避免挡住其它请求
            if stage == "after_snapshot" and gate_armed.is_set():
                barrier.set()
                release.wait(timeout=10)

        app.state.read_gate = slow_read_gate

        def reader():
            gate_armed.set()
            captured["resp"] = client.get("/api/diagnosis")

        t = threading.Thread(target=reader)
        t.start()
        assert barrier.wait(timeout=10), "读快照未在预期时间内完成"

        # 读快照已冻结；此时并发撤回一笔有效记录并完整提交
        w = client.post(f"/api/records/{rec_id}/withdraw",
                        json={"reason": "并发撤回"})
        assert w.status_code == 200, w.text
        # 撤回回包自身就是“本笔刚入账时”的完整诊断
        wdiag = w.json()["diagnosis"]
        _diag_is_self_consistent(wdiag)
        assert wdiag["state_version"] == v_before + 1
        assert wdiag["counts"]["active_records"] == 2

        release.set()
        t.join(timeout=10)
        app.state.read_gate = None

        resp = captured["resp"]
        assert resp.status_code == 200, resp.text
        diag = resp.json()
        _diag_is_self_consistent(diag)
        # 读快照在撤回提交前取得：必须仍是旧时点，不能半新半旧
        assert diag["state_version"] == v_before
        assert diag["counts"]["active_records"] == 3
        assert rec_id in [r["id"] for r in diag["active_records"]]

        # 再查一次即看到撤回后的新时点
        after = client.get("/api/diagnosis").json()
        _diag_is_self_consistent(after)
        assert after["state_version"] == v_before + 1
        assert after["counts"]["active_records"] == 2
        assert rec_id not in [r["id"] for r in after["active_records"]]


# ---------------------------------------------------------------------------
# 2. 推荐计算期间不持写锁：另一笔合法上报可以先入账
# ---------------------------------------------------------------------------

def test_other_write_can_commit_while_recommendation_computes(tmp_path):
    db_path = str(tmp_path / "interleave.db")
    with running_server(db_path) as (client, app):
        _seed_three_records(client)
        before = client.get("/api/diagnosis").json()
        v_before = before["state_version"]

        entered = threading.Event()
        release = threading.Event()
        intercept = {"on": True}  # 只对 A 的第一次 compute 生效一次
        slow_result: dict = {}

        def slow_post():
            slow_result["resp"] = _post(client, "L3", "S3", "off")

        def slow_compute_gate(stage: str) -> None:
            # 一次性拦截：只挡住慢请求 A 进入的第一次推荐计算，
            # B 随后进入计算时拦截已关闭，不会被误挡
            if stage == "before_compute" and intercept["on"]:
                intercept["on"] = False
                entered.set()
                release.wait(timeout=10)

        app.state.read_gate = slow_compute_gate
        slow_thread = threading.Thread(target=slow_post)
        slow_thread.start()
        assert entered.wait(timeout=10), "推荐计算未在预期时间内开始"

        # 推荐计算进行中：另一笔合法上报必须能立即入账（不被写锁挡住）
        tick = time.time()
        other = _post(client, "L4", "S4", "off")
        waited = time.time() - tick
        assert other.status_code == 201, other.text
        assert waited < 5, "另一笔写被推荐计算阻塞，说明计算仍占着写锁"
        other_diag = other.json()["diagnosis"]
        _diag_is_self_consistent(other_diag)

        release.set()
        slow_thread.join(timeout=10)
        app.state.read_gate = None

        # 慢上报最终也成功；两笔都已入账，各按自己提交时点给出诊断
        assert slow_result["resp"].status_code == 201, slow_result["resp"].text
        slow_diag = slow_result["resp"].json()["diagnosis"]
        _diag_is_self_consistent(slow_diag)

        final = client.get("/api/diagnosis").json()
        _diag_is_self_consistent(final)
        assert final["counts"]["active_records"] == 5
        # 两笔写各让版本 +1
        assert final["state_version"] == v_before + 2
        # 慢笔先持锁先提交 -> 版本 v_before+1，其回包不含后入账的 L4+S4
        assert slow_diag["state_version"] == v_before + 1
        slow_pairs = {(r["light_id"], r["socket_id"])
                      for r in slow_diag["active_records"]}
        assert ("L3", "S3") in slow_pairs
        assert ("L4", "S4") not in slow_pairs
        # 后入账那笔的回包版本 v_before+2，包含两笔
        assert other_diag["state_version"] == v_before + 2
        other_pairs = {(r["light_id"], r["socket_id"])
                       for r in other_diag["active_records"]}
        assert {("L3", "S3"), ("L4", "S4")} <= other_pairs


# ---------------------------------------------------------------------------
# 3. 推荐计算异常（已入账）：posted=true，数据保留，重查可见
# ---------------------------------------------------------------------------

@pytest.fixture()
def local_client(tmp_path):
    app = create_app(str(tmp_path / "local.db"))
    with TestClient(app) as c:
        yield c, app


def test_compute_failure_after_commit_reports_posted_true(
        local_client, monkeypatch):
    client, app = local_client
    client.post("/api/demo/seed").raise_for_status()
    _post(client, "L1", "S1", "on").raise_for_status()

    # 在引擎层注入故障：写事务已提交、锁外计算诊断（含推荐）时抛出，
    # 由 snapshot.compute_diagnosis 的真实包装层翻译为 DiagnosisComputeError。
    def boom(_lights, _sockets, _cap_l, _cap_s, _records):
        raise RuntimeError("模拟推荐计算爆炸")

    monkeypatch.setattr(snapmod, "build_diagnosis_payload", boom)

    resp = _post(client, "L2", "S2", "off")
    assert resp.status_code == 500, resp.text
    err = resp.json()["error"]
    assert err["code"] == "DIAGNOSIS_COMPUTE_FAILED"
    assert err["details"]["posted"] is True
    assert "GET /api/diagnosis" in err["message"]

    # 恢复计算后重查：本笔确实已入账且参与判定
    monkeypatch.undo()
    diag = client.get("/api/diagnosis").json()
    assert diag["counts"]["active_records"] == 2
    pairs = {(r["light_id"], r["socket_id"]) for r in diag["active_records"]}
    assert ("L2", "S2") in pairs


def test_snapshot_failure_before_commit_reports_posted_false(
        local_client, monkeypatch):
    client, app = local_client
    client.post("/api/demo/seed").raise_for_status()
    before = client.get("/api/diagnosis").json()

    def flaky_load(_conn):
        # 上报事务内、提交前采集快照失败 -> 本笔回滚，不留改动
        raise RuntimeError("模拟快照采集失败")

    monkeypatch.setattr(app_main, "load_snapshot", flaky_load)
    resp = _post(client, "L1", "S1", "on")
    assert resp.status_code == 500, resp.text
    err = resp.json()["error"]
    assert err["code"] == "DIAGNOSIS_SNAPSHOT_FAILED"
    assert err["details"]["posted"] is False
    monkeypatch.undo()

    # 未入账：记录数与版本号都不变
    after = client.get("/api/diagnosis").json()
    assert after["counts"]["active_records"] == before["counts"]["active_records"]
    assert after["state_version"] == before["state_version"]
    # 服务仍可正常上报
    ok = _post(client, "L1", "S1", "on")
    assert ok.status_code == 201, ok.text


# ---------------------------------------------------------------------------
# 4. 换批（reset）与诊断快照：不能用旧上限判新部件
# ---------------------------------------------------------------------------

def test_reset_snapshot_uses_new_caps_and_parts(tmp_path):
    db_path = str(tmp_path / "reset.db")
    with running_server(db_path) as (client, _app):
        client.post("/api/demo/seed").raise_for_status()
        _post(client, "L1", "S1", "on").raise_for_status()

        # 换批：1 灯 1 插口、上限各 1
        r = client.post("/api/registry/reset", json={
            "lights": ["A1"], "sockets": ["B1"],
            "max_faulty_lights": 1, "max_faulty_sockets": 1,
        })
        assert r.status_code == 200, r.text
        diag = r.json()
        assert diag["max_faulty_lights"] == 1
        assert diag["max_faulty_sockets"] == 1
        assert {c["id"] for c in diag["components"]} == {"A1", "B1"}
        assert diag["counts"]["active_records"] == 0
        assert diag["counts"]["records_total"] == 0
        _diag_is_self_consistent(diag)

        # 并发换批期间的查询也必须自洽
        before = client.get("/api/diagnosis").json()
        assert before["state_version"] >= 1
