"""SQLite 持久化层：登记信息、部件、检测记录。

每个请求使用短连接；写操作在进程内用一把可重入锁串行化，
配合 SQLite 事务保证“校验-写入”的原子性。
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .engine import (
    STATUS_ACTIVE,
    STATUS_WITHDRAWN,
    TestRecord,
)

DEFAULT_DB_PATH = str(Path(__file__).resolve().parent.parent / "data" / "inspection.db")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS registry (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    max_faulty_lights INTEGER NOT NULL CHECK (max_faulty_lights BETWEEN 0 AND 2),
    max_faulty_sockets INTEGER NOT NULL CHECK (max_faulty_sockets BETWEEN 0 AND 2),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lights (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    sort_order INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sockets (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    sort_order INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    light_id TEXT NOT NULL,
    socket_id TEXT NOT NULL,
    result TEXT NOT NULL CHECK (result IN ('on', 'off')),
    status TEXT NOT NULL CHECK (status IN ('active', 'withdrawn', 'rejected')),
    note TEXT,
    created_at TEXT NOT NULL,
    withdrawn_at TEXT,
    withdrawal_reason TEXT,
    FOREIGN KEY (light_id) REFERENCES lights (id),
    FOREIGN KEY (socket_id) REFERENCES sockets (id)
);

-- 同一对部件至多有一条有效记录；撤回/退回后允许重新上报同一对。
CREATE UNIQUE INDEX IF NOT EXISTS ux_records_active_pair
    ON records (light_id, socket_id) WHERE status = 'active';

CREATE INDEX IF NOT EXISTS ix_records_status ON records (status);
CREATE INDEX IF NOT EXISTS ix_records_pair ON records (light_id, socket_id);

-- 单行状态元数据：state_version 随每笔已入账写操作 +1，
-- 诊断快照携带该版本，调用方可核对“本回包对应哪个时点”。
CREATE TABLE IF NOT EXISTS state_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    state_version INTEGER NOT NULL DEFAULT 0
);

INSERT INTO state_meta (id, state_version)
VALUES (1, 0)
ON CONFLICT(id) DO NOTHING;
"""


class Database:
    """SQLite 数据库句柄（路径可指向临时文件用于测试）。"""

    def __init__(self, path: str | None = None):
        self.path = path or os.environ.get("INSPECTION_DB") or DEFAULT_DB_PATH
        self._write_lock = threading.RLock()
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        if self.path != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    def init_schema(self) -> None:
        with self._write_lock:
            conn = self._connect()
            try:
                conn.executescript(SCHEMA_SQL)
                conn.commit()
            finally:
                conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """写事务上下文：持锁、提交/回滚、关闭连接。"""
        with self._write_lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def snapshot_read(self) -> Iterator[sqlite3.Connection]:
        """只读快照事务：事务内所有 SELECT 看到同一个已提交时点。

        SQLite（含 WAL）的 deferred 事务在第一条读语句时取得读快照，
        事务期间其它连接的提交不会改变本连接看到的数据；读不阻塞写、
        写也不阻塞读。诊断查询必须整体运行在该事务内，避免把不同时点
        的部件、上限与记录拼成一份自相矛盾的结果。
        """
        conn = self._connect()
        try:
            conn.execute("BEGIN DEFERRED")
            yield conn
            conn.rollback()  # 纯读事务，rollback 仅用于结束事务、释放快照
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 行映射
# ---------------------------------------------------------------------------

def row_to_record(row: sqlite3.Row) -> TestRecord:
    return TestRecord(
        id=row["id"],
        light_id=row["light_id"],
        socket_id=row["socket_id"],
        result=row["result"],
        status=row["status"],
    )


def record_to_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "light_id": row["light_id"],
        "socket_id": row["socket_id"],
        "light_label": row["light_label"] if "light_label" in row.keys() else None,
        "socket_label": row["socket_label"] if "socket_label" in row.keys() else None,
        "result": row["result"],
        "status": row["status"],
        "note": row["note"],
        "created_at": row["created_at"],
        "withdrawn_at": row["withdrawn_at"],
        "withdrawal_reason": row["withdrawal_reason"],
    }


RECORD_SELECT_WITH_LABELS = """
SELECT r.*, l.label AS light_label, s.label AS socket_label
FROM records r
LEFT JOIN lights l ON l.id = r.light_id
LEFT JOIN sockets s ON s.id = r.socket_id
"""


# ---------------------------------------------------------------------------
# 状态版本
# ---------------------------------------------------------------------------

def get_state_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT state_version FROM state_meta WHERE id = 1").fetchone()
    return int(row["state_version"])


def bump_state_version(conn: sqlite3.Connection) -> int:
    """在写事务内把状态版本 +1，返回新版本号（仅在事务提交后对外可见）。"""
    conn.execute(
        "UPDATE state_meta SET state_version = state_version + 1 WHERE id = 1"
    )
    return get_state_version(conn)


# ---------------------------------------------------------------------------
# 高层数据操作
# ---------------------------------------------------------------------------

def get_registry(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM registry WHERE id = 1").fetchone()


def list_components(conn: sqlite3.Connection, table: str) -> list[sqlite3.Row]:
    if table not in ("lights", "sockets"):
        raise ValueError(table)
    return conn.execute(
        f"SELECT id, label, sort_order FROM {table} ORDER BY sort_order, id"
    ).fetchall()


def get_component(conn: sqlite3.Connection, table: str, cid: str) -> sqlite3.Row | None:
    if table not in ("lights", "sockets"):
        raise ValueError(table)
    return conn.execute(f"SELECT * FROM {table} WHERE id = ?", (cid,)).fetchone()


def list_records(
    conn: sqlite3.Connection,
    status: str | None = None,
    light_id: str | None = None,
    socket_id: str | None = None,
    limit: int = 500,
) -> list[sqlite3.Row]:
    sql = RECORD_SELECT_WITH_LABELS + " WHERE 1 = 1"
    params: list = []
    if status:
        sql += " AND r.status = ?"
        params.append(status)
    if light_id:
        sql += " AND r.light_id = ?"
        params.append(light_id)
    if socket_id:
        sql += " AND r.socket_id = ?"
        params.append(socket_id)
    sql += " ORDER BY r.id DESC LIMIT ?"
    params.append(limit)
    return conn.execute(sql, params).fetchall()


def get_record(conn: sqlite3.Connection, record_id: int) -> sqlite3.Row | None:
    return conn.execute(
        RECORD_SELECT_WITH_LABELS + " WHERE r.id = ?", (record_id,)
    ).fetchone()


def list_active_records_with_labels(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """有效记录（带部件名），按 id 升序；用于诊断快照的有效记录清单。"""
    return conn.execute(
        RECORD_SELECT_WITH_LABELS
        + " WHERE r.status = ? ORDER BY r.id",
        (STATUS_ACTIVE,),
    ).fetchall()


def list_engine_records(conn: sqlite3.Connection) -> list[TestRecord]:
    rows = conn.execute(
        "SELECT id, light_id, socket_id, result, status FROM records ORDER BY id"
    ).fetchall()
    return [row_to_record(r) for r in rows]


def find_active_pair(conn: sqlite3.Connection, light_id: str,
                     socket_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM records WHERE light_id = ? AND socket_id = ? "
        "AND status = ?",
        (light_id, socket_id, STATUS_ACTIVE),
    ).fetchone()


def insert_record(
    conn: sqlite3.Connection,
    *,
    light_id: str,
    socket_id: str,
    result: str,
    status: str,
    note: str | None,
) -> int:
    cur = conn.execute(
        "INSERT INTO records (light_id, socket_id, result, status, note, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (light_id, socket_id, result, status, note, utc_now_iso()),
    )
    return int(cur.lastrowid)


def mark_withdrawn(conn: sqlite3.Connection, record_id: int,
                   reason: str | None) -> None:
    conn.execute(
        "UPDATE records SET status = ?, withdrawn_at = ?, withdrawal_reason = ? "
        "WHERE id = ?",
        (STATUS_WITHDRAWN, utc_now_iso(), reason, record_id),
    )


def replace_registry(
    conn: sqlite3.Connection,
    *,
    max_faulty_lights: int,
    max_faulty_sockets: int,
    lights: list[tuple[str, str]],
    sockets: list[tuple[str, str]],
) -> None:
    """清空并重建登记（重置/演示种子使用）。"""
    conn.execute("DELETE FROM records")
    conn.execute("DELETE FROM lights")
    conn.execute("DELETE FROM sockets")
    conn.execute("DELETE FROM registry")
    conn.execute(
        "INSERT INTO registry (id, max_faulty_lights, max_faulty_sockets, created_at) "
        "VALUES (1, ?, ?, ?)",
        (max_faulty_lights, max_faulty_sockets, utc_now_iso()),
    )
    for order, (cid, label) in enumerate(lights):
        conn.execute(
            "INSERT INTO lights (id, label, sort_order) VALUES (?, ?, ?)",
            (cid, label, order),
        )
    for order, (cid, label) in enumerate(sockets):
        conn.execute(
            "INSERT INTO sockets (id, label, sort_order) VALUES (?, ?, ?)",
            (cid, label, order),
        )


def insert_registry(
    conn: sqlite3.Connection,
    *,
    max_faulty_lights: int,
    max_faulty_sockets: int,
    lights: list[tuple[str, str]],
    sockets: list[tuple[str, str]],
) -> None:
    conn.execute(
        "INSERT INTO registry (id, max_faulty_lights, max_faulty_sockets, created_at) "
        "VALUES (1, ?, ?, ?)",
        (max_faulty_lights, max_faulty_sockets, utc_now_iso()),
    )
    for order, (cid, label) in enumerate(lights):
        conn.execute(
            "INSERT INTO lights (id, label, sort_order) VALUES (?, ?, ?)",
            (cid, label, order),
        )
    for order, (cid, label) in enumerate(sockets):
        conn.execute(
            "INSERT INTO sockets (id, label, sort_order) VALUES (?, ?, ?)",
            (cid, label, order),
        )
