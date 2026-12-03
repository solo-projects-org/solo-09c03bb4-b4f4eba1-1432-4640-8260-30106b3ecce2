"""SQLite 底数存储：连接管理与建表脚本。

所有业务数据（水尺表版、表行、航次、逐航次读数、交接快照、换表事件）
都保存在一个 SQLite 文件中，便于码头现场备份与回查。
"""
from __future__ import annotations

import os
import sqlite3

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS table_versions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    version_no      TEXT    NOT NULL UNIQUE,              -- 表版号（回查用）
    source_filename TEXT,                                 -- 上传的原始 CSV 文件名
    density_cal     REAL    NOT NULL DEFAULT 1.025,       -- 标定水密度 t/m3
    draft_min       REAL    NOT NULL,                     -- 表界（最小吃水 m）
    draft_max       REAL    NOT NULL,                     -- 表界（最大吃水 m）
    row_count       INTEGER NOT NULL,
    sha256          TEXT,
    note            TEXT,
    status          TEXT    NOT NULL DEFAULT 'pending',   -- active/pending/superseded/rolled_back
    created_at      TEXT    NOT NULL,
    activated_at    TEXT,
    closed_at       TEXT
);

CREATE TABLE IF NOT EXISTS table_rows (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    table_id     INTEGER NOT NULL REFERENCES table_versions(id) ON DELETE CASCADE,
    seq          INTEGER NOT NULL,
    draft        REAL    NOT NULL,                       -- 吃水 m
    displacement REAL    NOT NULL,                       -- 排水量 t（标定密度下）
    UNIQUE(table_id, draft)
);
CREATE INDEX IF NOT EXISTS idx_table_rows_draft ON table_rows(table_id, draft);

CREATE TABLE IF NOT EXISTS voyages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    voyage_code TEXT    NOT NULL UNIQUE,                 -- 航次号
    ship_name   TEXT    NOT NULL,                        -- 船名（同一艘船的各航次）
    operator    TEXT,                                    -- 登记/计量员
    remark      TEXT,
    status      TEXT    NOT NULL DEFAULT 'open',         -- open=未交接 handed_over=已交接
    table_id    INTEGER REFERENCES table_versions(id),   -- 当前出数所用表版
    created_at  TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL,
    handed_at   TEXT,
    handover_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_voyages_status ON voyages(status);

CREATE TABLE IF NOT EXISTS readings (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    voyage_id          INTEGER NOT NULL REFERENCES voyages(id) ON DELETE CASCADE,
    phase              TEXT    NOT NULL CHECK (phase IN ('pre', 'post')), -- 卸前/卸后
    draft              REAL    NOT NULL,                 -- 已校正吃水 m
    density_meas       REAL    NOT NULL,                 -- 实测水密度 t/m3
    non_cargo          REAL    NOT NULL,                 -- 非货物总重 t
    table_id           INTEGER REFERENCES table_versions(id),
    disp_table         REAL,                             -- 表内线性插值排水量（标定密度）
    disp_corrected     REAL,                             -- 按实测/标定密度比换算后排水量
    cargo_weight       REAL,                             -- 换算排水量 - 非货物总重
    calc_status        TEXT    NOT NULL DEFAULT 'pending', -- ok/out_of_range/invalid
    calc_error         TEXT,
    computed_at        TEXT,
    UNIQUE(voyage_id, phase)
);
CREATE INDEX IF NOT EXISTS idx_readings_voyage ON readings(voyage_id);

CREATE TABLE IF NOT EXISTS handovers (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    voyage_id          INTEGER NOT NULL REFERENCES voyages(id),
    table_id           INTEGER NOT NULL REFERENCES table_versions(id),
    version_no         TEXT    NOT NULL,                 -- 交接当时生效表版号（冗余快照）
    operator           TEXT,
    note               TEXT,
    handed_at          TEXT    NOT NULL,
    pre_draft          REAL,
    pre_density        REAL,
    pre_non_cargo      REAL,
    pre_disp_table     REAL,
    pre_disp_corrected REAL,
    pre_cargo          REAL,
    post_draft         REAL,
    post_density       REAL,
    post_non_cargo     REAL,
    post_disp_table    REAL,
    post_disp_corrected REAL,
    post_cargo         REAL,
    discharge          REAL    NOT NULL,                 -- 卸前货物净重 - 卸后货物净重
    detail_json        TEXT
);
CREATE INDEX IF NOT EXISTS idx_handovers_voyage ON handovers(voyage_id);
CREATE INDEX IF NOT EXISTS idx_handovers_table ON handovers(table_id);

CREATE TABLE IF NOT EXISTS switch_events (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    new_table_id      INTEGER NOT NULL REFERENCES table_versions(id),
    old_table_id      INTEGER REFERENCES table_versions(id),
    status            TEXT    NOT NULL,                  -- prepared/effective/rolled_back/cancelled
    reason            TEXT,
    fail_voyage_id    INTEGER,
    fail_voyage_code  TEXT,
    fail_message      TEXT,
    open_voyage_count INTEGER NOT NULL DEFAULT 0,
    affected_count    INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT    NOT NULL,
    effected_at       TEXT,
    closed_at         TEXT,
    detail_json       TEXT
);
-- 全局至多一个“待生效”的换表准备，防止并发/重复上传造成歧义
CREATE UNIQUE INDEX IF NOT EXISTS ux_switch_one_prepared
    ON switch_events(status) WHERE status = 'prepared';
"""


def connect(db_path: str) -> sqlite3.Connection:
    """建立一个开启外键与忙等的连接（供脚本/测试直接使用）。

    连接默认 `isolation_level=""`，但所有业务写操作都通过 `core.exclusive_work`
    显式 `BEGIN IMMEDIATE` 开启事务，读操作只读不隐式开事务，避免长事务占锁。
    """
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 8000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db(db_path: str) -> None:
    """创建表结构（幂等）。"""
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def get_db() -> sqlite3.Connection:
    """Flask 请求级连接。"""
    if "db" not in g:
        g.db = connect(current_app.config["DB_PATH"])
    return g.db


def close_db(exc: BaseException | None = None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()
