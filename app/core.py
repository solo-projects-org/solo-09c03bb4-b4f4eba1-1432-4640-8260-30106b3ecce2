"""码头水尺复核的核心业务逻辑（不依赖 Flask，可被 Web、脚本与测试共用）。

计算口径（与需求一致）：
1. 船方 CSV 给出“吃水 d —— 排水量 D0”对照，D0 为标定水密度 ρ0=1.025 t/m³ 下的排水量；
2. 对录入的已校正吃水在表内做线性插值得到 D0；
3. 按实测水密度 ρm 与标定密度之比换算：D = D0 × ρm / ρ0；
4. 每舷（卸前/卸后）货物净重 = D − 该舷非货物总重 W；
5. 卸货量 = (D前 − W前) − (D后 − W后)；
6. 吃水落在表界 [dmin, dmax] 之外一律拒算。
"""
from __future__ import annotations

import csv
import functools
import hashlib
import io
import json
import math
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Callable

CAL_DENSITY_DEFAULT = 1.025
BOUND_EPS = 1e-9  # 米，仅用于消除十进制浮点的边界误差


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------
class MetroError(Exception):
    """业务错误基类。"""


class CsvParseError(MetroError):
    pass


class CalcError(MetroError):
    pass


class DraftOutOfRange(CalcError):
    def __init__(self, draft: float, d_min: float, d_max: float):
        self.draft = draft
        self.d_min = d_min
        self.d_max = d_max
        super().__init__(
            f"吃水 {draft:.2f} m 超出水尺表界 [{d_min:.2f}, {d_max:.2f}] m，按规定拒算"
        )


class WorkflowError(MetroError):
    pass


class ConcurrentOperationError(WorkflowError):
    """同一时刻另有计量员正在换表或办理航次，操作未执行，可等候后重试。"""


# ---------------------------------------------------------------------------
# 串行化：换表与航次操作共用一把底层写锁
# ---------------------------------------------------------------------------
# SQLite 只是个存储层；真正的互斥靠“同一时刻只有一个业务事务在跑”。
# 这里用进程内可重入锁（Flask 单 worker + 线程由 gunicorn 运行；脚本/测试可跨线程/跨连接共用），
# 再用 BEGIN IMMEDIATE 让多进程部署时也由数据库层面串行化写事务，避免两个事务各读各写。
_WRITE_LOCK = threading.RLock()
_WRITE_LOCK_TIMEOUT = 5.0  # 秒；先短暂等候对方事务，超时则明确提示“稍后重试”


def _is_lock_error(exc: BaseException) -> bool:
    """SQLite 在拿不到 IMMEDIATE 写锁时抛出的错误（busy/locked）。"""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


@contextmanager
def exclusive_work(conn: sqlite3.Connection):
    """换表、登记、修正、交接等写操作的唯一入口。

    在锁内以 `BEGIN IMMEDIATE` 开启写事务，读写都发生在同一快照里：
    其他连接要么等锁，要么在拿不到锁时明确失败，绝不会出现“换表读到半套航次状态”
    或“航次读到半套换表状态”。业务函数自身不再 commit/rollback，由本上下文统一收口。
    短暂争用会等候（最多 _WRITE_LOCK_TIMEOUT 秒），仍拿不到则抛出可提示重试的并发错误。
    """
    if not _WRITE_LOCK.acquire(timeout=_WRITE_LOCK_TIMEOUT):
        raise ConcurrentOperationError(
            "另一项换表/航次操作仍在提交，本次操作未执行，请稍候重试"
        )
    try:
        owns_tx = not conn.in_transaction
        if owns_tx:
            try:
                conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if _is_lock_error(exc):
                    raise ConcurrentOperationError(
                        "另一项换表/航次操作仍在提交，本次操作未执行，请稍候重试"
                    ) from exc
                raise
        try:
            yield conn
        except BaseException:
            if owns_tx:
                conn.rollback()
            raise
        else:
            if owns_tx:
                conn.commit()
    finally:
        _WRITE_LOCK.release()


def serialize_work(func: Callable[..., Any]) -> Callable[..., Any]:
    """给已带事务的写操作套上同一个串行化上下文（不重复开启事务时可嵌套使用）。"""
    @functools.wraps(func)
    def wrapper(conn: sqlite3.Connection, *args, **kwargs):
        with exclusive_work(conn):
            return func(conn, *args, **kwargs)
    return wrapper


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def parse_float(value: Any, label: str) -> float:
    """把表单/文本输入解析为有限浮点数，失败给出中文提示。"""
    if value is None:
        raise WorkflowError(f"请填写{label}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        num = float(value)
    else:
        text = str(value).strip().replace(",", "")
        if text == "":
            raise WorkflowError(f"请填写{label}")
        try:
            num = float(text)
        except ValueError:
            raise WorkflowError(f"{label}不是有效数字：{value!r}")
    if not math.isfinite(num):
        raise WorkflowError(f"{label}必须是有限数字")
    return num


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2, default=str)


# ---------------------------------------------------------------------------
# CSV 解析
# ---------------------------------------------------------------------------
_DRAFT_KEYWORDS = ("吃水", "draft", "draught")
_DISP_KEYWORDS = ("排水量", "排水", "displacement", "disp")


def _norm_header(cell: Any) -> str:
    text = str(cell if cell is not None else "").lower()
    text = re.sub(r"\s+", "", text)
    return text.strip("()（）[]【】")


def _find_column(row: list[str], keywords: tuple[str, ...]) -> int | None:
    for idx, cell in enumerate(row):
        norm = _norm_header(cell)
        if not norm:
            continue
        for kw in keywords:
            if kw in norm:
                return idx
    return None


def parse_table_csv(raw: bytes | str, filename: str = "") -> list[tuple[float, float]]:
    """解析吃水-排水量对照 CSV，返回按吃水升序、去重后的 (draft, displacement) 列表。

    支持：中文/英文表头、UTF-8（含 BOM）与 GBK/GB18030 编码、表头前有若干说明行。
    """
    if isinstance(raw, str):
        text = raw
    else:
        text = None
        for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
            try:
                text = bytes(raw).decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            raise CsvParseError("CSV 编码无法识别，请另存为 UTF-8 或 GBK 编码后重试")

    reader = list(csv.reader(io.StringIO(text)))
    if not reader:
        raise CsvParseError("CSV 文件为空")

    header_idx = None
    draft_col = disp_col = None
    for i, row in enumerate(reader[:15]):
        dc = _find_column(row, _DRAFT_KEYWORDS)
        vc = _find_column(row, _DISP_KEYWORDS)
        if dc is not None and vc is not None and dc != vc:
            header_idx, draft_col, disp_col = i, dc, vc
            break

    if header_idx is None:
        raise CsvParseError(
            "未能识别表头：需要同时包含“吃水(米)/draft”和“排水量(吨)/displacement”两列"
            + (f"（文件：{filename}）" if filename else "")
        )

    rows: list[tuple[float, float]] = []
    by_draft: dict[float, float] = {}
    problems: list[str] = []

    for lineno, row in enumerate(reader[header_idx + 1 :], start=header_idx + 2):
        if not row or all(not str(c).strip() for c in row):
            continue
        if max(draft_col, disp_col) >= len(row):
            problems.append(f"第 {lineno} 行列数不足")
            continue
        d_text = str(row[draft_col]).strip()
        v_text = str(row[disp_col]).strip()
        if not d_text and not v_text:
            continue
        try:
            draft = float(d_text.replace(",", ""))
            displacement = float(v_text.replace(",", ""))
        except ValueError:
            problems.append(f"第 {lineno} 行数值无法解析（吃水={d_text!r}，排水量={v_text!r}）")
            continue
        if not (math.isfinite(draft) and math.isfinite(displacement)):
            problems.append(f"第 {lineno} 行数值不是有限数")
            continue
        if draft < 0:
            problems.append(f"第 {lineno} 行吃水为负：{draft}")
            continue
        if displacement <= 0:
            problems.append(f"第 {lineno} 行排水量必须为正：{displacement}")
            continue
        if draft in by_draft:
            if abs(by_draft[draft] - displacement) > 1e-6:
                raise CsvParseError(f"吃水 {draft} m 在表中重复出现且排水量不一致")
            continue
        by_draft[draft] = displacement
        rows.append((draft, displacement))

    if problems:
        shown = "；".join(problems[:5])
        if len(problems) > 5:
            shown += f"；……共 {len(problems)} 处问题"
        raise CsvParseError(f"CSV 数据存在问题，已拒绝导入：{shown}")
    if len(rows) < 2:
        raise CsvParseError("有效数据行不足 2 行，至少需要两个吃水点才能线性插值")

    rows.sort(key=lambda x: x[0])
    return rows


# ---------------------------------------------------------------------------
# 计算
# ---------------------------------------------------------------------------
def interpolate_displacement(
    rows: list[tuple[float, float]], draft: float
) -> float:
    """在 (吃水, 排水量) 表内做线性插值；超出表界抛 DraftOutOfRange。"""
    if not rows:
        raise CalcError("水尺表没有数据行")
    d_min, d_max = rows[0][0], rows[-1][0]
    if draft < d_min - BOUND_EPS or draft > d_max + BOUND_EPS:
        raise DraftOutOfRange(draft, d_min, d_max)
    if draft <= d_min:
        return rows[0][1]
    if draft >= d_max:
        return rows[-1][1]
    for (d0, v0), (d1, v1) in zip(rows, rows[1:]):
        if d0 - BOUND_EPS <= draft <= d1 + BOUND_EPS:
            if abs(d1 - d0) < 1e-12:
                return v0
            return v0 + (draft - d0) * (v1 - v0) / (d1 - d0)
    # 理论上不会走到
    raise DraftOutOfRange(draft, d_min, d_max)


def compute_reading(
    rows: list[tuple[float, float]],
    density_cal: float,
    draft: float,
    density_meas: float,
    non_cargo: float,
) -> dict[str, float]:
    """计算单个舷侧（卸前或卸后）的全部中间量。"""
    if density_cal <= 0:
        raise CalcError("标定水密度必须为正数")
    if density_meas <= 0:
        raise CalcError(f"实测水密度必须为正数（当前 {density_meas}）")
    if non_cargo < 0:
        raise CalcError(f"非货物总重不能为负（当前 {non_cargo}）")
    if draft < 0:
        raise CalcError(f"吃水不能为负（当前 {draft}）")

    disp_table = interpolate_displacement(rows, draft)
    ratio = density_meas / density_cal
    disp_corrected = disp_table * ratio
    cargo_weight = disp_corrected - non_cargo
    return {
        "draft": draft,
        "density_meas": density_meas,
        "non_cargo": non_cargo,
        "disp_table": disp_table,
        "ratio": ratio,
        "disp_corrected": disp_corrected,
        "cargo_weight": cargo_weight,
    }


def evaluate_reading(
    rows: list[tuple[float, float]],
    density_cal: float,
    draft: float | None,
    density_meas: float | None,
    non_cargo: float | None,
    phase: str,
) -> dict[str, Any]:
    """带错误收集的单侧计算，供批处理逐趟判断“能否换算”。"""
    base: dict[str, Any] = {
        "phase": phase,
        "draft": draft,
        "density_meas": density_meas,
        "non_cargo": non_cargo,
        "ok": False,
        "disp_table": None,
        "ratio": None,
        "disp_corrected": None,
        "cargo_weight": None,
        "error": None,
    }
    if draft is None or density_meas is None or non_cargo is None:
        base["error"] = f"{'卸前' if phase == 'pre' else '卸后'}读数录入不完整"
        return base
    try:
        calc = compute_reading(rows, density_cal, draft, density_meas, non_cargo)
    except CalcError as exc:
        base["error"] = str(exc)
        return base
    base.update(calc)
    base["ok"] = True
    return base


# ---------------------------------------------------------------------------
# 表版与换表工作流
# ---------------------------------------------------------------------------
def active_table(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM table_versions WHERE status='active' ORDER BY id DESC LIMIT 1"
    ).fetchone()


def _assert_active_matches(conn: sqlite3.Connection, event: sqlite3.Row) -> sqlite3.Row:
    """校验当前生效表仍是该换表事件准备时的原表，防止事件与现状错配。"""
    active = active_table(conn)
    if active is None or active["id"] != event["old_table_id"]:
        raise WorkflowError("原生效表与换表记录不一致，为安全起见已中止，请人工核查")
    return active


def get_table(conn: sqlite3.Connection, table_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM table_versions WHERE id=?", (table_id,)).fetchone()


def list_tables(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT t.*,
               (SELECT COUNT(*) FROM voyages v WHERE v.table_id = t.id) AS voyage_use_count,
               (SELECT COUNT(*) FROM handovers h WHERE h.table_id = t.id) AS handover_use_count
        FROM table_versions t
        ORDER BY t.id DESC
        """
    ).fetchall()


def table_rows(conn: sqlite3.Connection, table_id: int) -> list[tuple[float, float]]:
    rs = conn.execute(
        "SELECT draft, displacement FROM table_rows WHERE table_id=? ORDER BY seq, draft",
        (table_id,),
    ).fetchall()
    return [(r["draft"], r["displacement"]) for r in rs]


def pending_event(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM switch_events WHERE status='prepared' ORDER BY id DESC LIMIT 1"
    ).fetchone()


def list_events(conn: sqlite3.Connection, limit: int = 50) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT e.*, nt.version_no AS new_version_no, ot.version_no AS old_version_no,
               f.voyage_code AS fail_code_col
        FROM switch_events e
        LEFT JOIN table_versions nt ON nt.id = e.new_table_id
        LEFT JOIN table_versions ot ON ot.id = e.old_table_id
        LEFT JOIN voyages f ON f.id = e.fail_voyage_id
        ORDER BY e.id DESC LIMIT ?
        """,
        (limit,),
    ).fetchall()


def next_version_no(conn: sqlite3.Connection) -> str:
    n = conn.execute("SELECT COUNT(*) AS c FROM table_versions").fetchone()["c"] + 1
    return f"T-{n:03d}"


@serialize_work
def create_table_version(
    conn: sqlite3.Connection,
    *,
    version_no: str,
    filename: str,
    density_cal: float,
    note: str,
    rows: list[tuple[float, float]],
    raw: bytes | None = None,
) -> dict[str, Any]:
    """登记一个表版。

    系统中尚无生效表时，该表直接成为生效底数；否则建立一条 prepared 换表事件，
    新表暂不生效，期间业务仍用原表。

    整个“检查当前生效表 → 检查有无待生效事件 → 建表/建事件”在同一写事务中完成，
    与换表生效、航次登记、交接互斥，不会出现两次并发准备各建一个待生效事件。
    """
    version_no = (version_no or "").strip() or next_version_no(conn)
    if density_cal <= 0:
        raise WorkflowError("标定水密度必须为正数")
    if conn.execute("SELECT 1 FROM table_versions WHERE version_no=?", (version_no,)).fetchone():
        raise WorkflowError(f"表版号 {version_no!r} 已存在，请换一个版号")

    current = active_table(conn)
    if current is not None and pending_event(conn) is not None:
        raise WorkflowError("已有一个“待生效”的换表准备，请先办理生效或退回后再上传新表")

    ts = now_str()
    status = "active" if current is None else "pending"
    cur = conn.execute(
        """
        INSERT INTO table_versions
            (version_no, source_filename, density_cal, draft_min, draft_max,
             row_count, sha256, note, status, created_at, activated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            version_no,
            filename or None,
            density_cal,
            rows[0][0],
            rows[-1][0],
            len(rows),
            sha256_bytes(raw) if raw else None,
            note or None,
            status,
            ts,
            ts if status == "active" else None,
        ),
    )
    table_id = cur.lastrowid
    conn.executemany(
        "INSERT INTO table_rows (table_id, seq, draft, displacement) VALUES (?, ?, ?, ?)",
        [(table_id, i + 1, d, v) for i, (d, v) in enumerate(rows)],
    )

    event = None
    if status == "pending":
        try:
            ev = conn.execute(
                """
                INSERT INTO switch_events
                    (new_table_id, old_table_id, status, open_voyage_count,
                     affected_count, created_at)
                VALUES (?, ?, 'prepared', 0, 0, ?)
                """,
                (table_id, current["id"], ts),
            )
            event_id = ev.lastrowid
        except sqlite3.IntegrityError as exc:
            raise WorkflowError("已存在待生效换表，不能重复准备") from exc
        event = conn.execute("SELECT * FROM switch_events WHERE id=?", (event_id,)).fetchone()

    table = get_table(conn, table_id)
    return {"table": table, "event": event, "activated": status == "active"}


# ---------------------------------------------------------------------------
# 航次与读数
# ---------------------------------------------------------------------------
def get_voyage(conn: sqlite3.Connection, voyage_id: int) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT v.*, t.version_no AS table_version_no
        FROM voyages v LEFT JOIN table_versions t ON t.id = v.table_id
        WHERE v.id=?
        """,
        (voyage_id,),
    ).fetchone()


def list_voyages(conn: sqlite3.Connection, status: str = "all") -> list[dict[str, Any]]:
    sql = """
        SELECT v.*, t.version_no AS table_version_no,
               rp.draft AS pre_draft, rp.density_meas AS pre_density,
               rp.non_cargo AS pre_non_cargo, rp.disp_table AS pre_disp_table,
               rp.disp_corrected AS pre_disp_corrected, rp.cargo_weight AS pre_cargo,
               rp.calc_status AS pre_status, rp.calc_error AS pre_error,
               rp.table_id AS pre_table_id,
               ro.draft AS post_draft, ro.density_meas AS post_density,
               ro.non_cargo AS post_non_cargo, ro.disp_table AS post_disp_table,
               ro.disp_corrected AS post_disp_corrected, ro.cargo_weight AS post_cargo,
               ro.calc_status AS post_status, ro.calc_error AS post_error,
               ro.table_id AS post_table_id
        FROM voyages v
        LEFT JOIN table_versions t ON t.id = v.table_id
        LEFT JOIN readings rp ON rp.voyage_id = v.id AND rp.phase = 'pre'
        LEFT JOIN readings ro ON ro.voyage_id = v.id AND ro.phase = 'post'
    """
    params: list[Any] = []
    if status in ("open", "handed_over"):
        sql += " WHERE v.status = ?"
        params.append(status)
    sql += " ORDER BY v.id DESC"
    out = []
    for r in conn.execute(sql, params).fetchall():
        d = dict(r)
        if d.get("pre_status") == "ok" and d.get("post_status") == "ok":
            d["discharge"] = d["pre_cargo"] - d["post_cargo"]
        else:
            d["discharge"] = None
        d["calc_ok"] = d.get("pre_status") == "ok" and d.get("post_status") == "ok"
        out.append(d)
    return out


def get_readings(conn: sqlite3.Connection, voyage_id: int) -> dict[str, sqlite3.Row]:
    rs = conn.execute("SELECT * FROM readings WHERE voyage_id=?", (voyage_id,)).fetchall()
    return {r["phase"]: r for r in rs}


def build_voyage_result(
    conn: sqlite3.Connection,
    voyage: sqlite3.Row,
    table: sqlite3.Row,
    rows: list[tuple[float, float]] | None = None,
) -> dict[str, Any]:
    """用指定表对航次的两舷读数做纯计算（不落库）。"""
    if rows is None:
        rows = table_rows(conn, table["id"])
    readings = get_readings(conn, voyage["id"])
    phases: dict[str, Any] = {}
    errors: list[str] = []
    for phase in ("pre", "post"):
        r = readings.get(phase)
        if r is None:
            phases[phase] = evaluate_reading(rows, table["density_cal"], None, None, None, phase)
            errors.append(phases[phase]["error"])
            continue
        item = evaluate_reading(
            rows, table["density_cal"],
            r["draft"], r["density_meas"], r["non_cargo"], phase,
        )
        phases[phase] = item
        if not item["ok"]:
            errors.append(item["error"])
    ok = not errors
    discharge = None
    if ok:
        discharge = phases["pre"]["cargo_weight"] - phases["post"]["cargo_weight"]
    return {
        "voyage_id": voyage["id"],
        "table_id": table["id"],
        "version_no": table["version_no"],
        "phases": phases,
        "ok": ok,
        "discharge": discharge,
        "errors": errors,
    }


def calc_voyage(
    conn: sqlite3.Connection,
    voyage_id: int,
    table_id: int | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    """按表计算航次两舷结果；persist=True 时把中间量与状态写回 readings。"""
    voyage = get_voyage(conn, voyage_id)
    if voyage is None:
        raise WorkflowError("航次不存在")
    if table_id is None:
        table_id = voyage["table_id"] or (active_table(conn) or {}).get("id")
    if table_id is None:
        raise WorkflowError("系统中还没有水尺表，无法查数")
    table = get_table(conn, table_id)
    if table is None:
        raise WorkflowError(f"水尺表版本 {table_id} 不存在")

    result = build_voyage_result(conn, voyage, table)

    if persist:
        ts = now_str()
        for phase in ("pre", "post"):
            p = result["phases"][phase]
            if p["ok"]:
                conn.execute(
                    """
                    UPDATE readings SET table_id=?, draft=?, density_meas=?, non_cargo=?,
                        disp_table=?, disp_corrected=?, cargo_weight=?,
                        calc_status='ok', calc_error=NULL, computed_at=?
                    WHERE voyage_id=? AND phase=?
                    """,
                    (table["id"], p["draft"], p["density_meas"], p["non_cargo"],
                     p["disp_table"], p["disp_corrected"], p["cargo_weight"], ts,
                     voyage_id, phase),
                )
            else:
                status = "out_of_range" if _error_is_range(p["error"]) else "invalid"
                conn.execute(
                    """
                    UPDATE readings SET table_id=?, calc_status=?, calc_error=?,
                        disp_table=NULL, disp_corrected=NULL, cargo_weight=NULL,
                        computed_at=?
                    WHERE voyage_id=? AND phase=?
                    """,
                    (table["id"], status, p["error"], ts, voyage_id, phase),
                )
        conn.execute(
            "UPDATE voyages SET table_id=?, updated_at=? WHERE id=?",
            (table["id"], ts, voyage_id),
        )
    return result


def _error_is_range(msg: str | None) -> bool:
    return bool(msg and "超出水尺表界" in msg)


@serialize_work
def create_voyage(
    conn: sqlite3.Connection,
    *,
    voyage_code: str,
    ship_name: str,
    operator: str,
    remark: str,
    pre: dict[str, float],
    post: dict[str, float],
) -> dict[str, Any]:
    """登记一个航次并立即按当前生效表查数。

    登记与“取当前生效表 + 查数 + 写回”在同一写事务内完成：
    若换表先提交，这里读到新表并按新表出数；若登记先提交，换表会把这趟未交接航次一起纳入批量校验。
    """
    voyage_code = (voyage_code or "").strip()
    ship_name = (ship_name or "").strip()
    if not voyage_code:
        raise WorkflowError("请填写航次号")
    if not ship_name:
        raise WorkflowError("请填写船名")
    current = active_table(conn)
    if current is None:
        raise WorkflowError("系统中还没有生效水尺表，请先上传首版水尺表作为底数")
    if conn.execute("SELECT 1 FROM voyages WHERE voyage_code=?", (voyage_code,)).fetchone():
        raise WorkflowError(f"航次号 {voyage_code!r} 已存在")

    ts = now_str()
    try:
        cur = conn.execute(
            """
            INSERT INTO voyages
                (voyage_code, ship_name, operator, remark, status, table_id,
                 created_at, updated_at)
            VALUES (?, ?, ?, ?, 'open', ?, ?, ?)
            """,
            (voyage_code, ship_name, operator or None, remark or None,
             current["id"], ts, ts),
        )
        vid = cur.lastrowid
        for phase, data in (("pre", pre), ("post", post)):
            conn.execute(
                """
                INSERT INTO readings
                    (voyage_id, phase, draft, density_meas, non_cargo, calc_status)
                VALUES (?, ?, ?, ?, ?, 'pending')
                """,
                (vid, phase, data["draft"], data["density_meas"], data["non_cargo"]),
            )
        result = calc_voyage(conn, vid, table_id=current["id"], persist=True)
    except sqlite3.IntegrityError as exc:
        raise WorkflowError(f"航次登记失败（可能航次号重复）：{exc}") from exc
    return {"voyage": get_voyage(conn, vid), "result": result}


@serialize_work
def update_readings(
    conn: sqlite3.Connection,
    voyage_id: int,
    pre: dict[str, float],
    post: dict[str, float],
) -> dict[str, Any]:
    """修正已录入的校正吃水/密度/非货物重并重新查数（仅未交接航次）。

    修正后按“该航次当前表版”重出数（若该航次已被换表切到新表，就继续用新表）。
    """
    voyage = get_voyage(conn, voyage_id)
    if voyage is None:
        raise WorkflowError("航次不存在")
    if voyage["status"] == "handed_over":
        raise WorkflowError("该航次已交接，记录已锁定，不能修改")
    ts = now_str()
    for phase, data in (("pre", pre), ("post", post)):
        conn.execute(
            """
            UPDATE readings SET draft=?, density_meas=?, non_cargo=?
            WHERE voyage_id=? AND phase=?
            """,
            (data["draft"], data["density_meas"], data["non_cargo"], voyage_id, phase),
        )
    conn.execute("UPDATE voyages SET updated_at=? WHERE id=?", (ts, voyage_id))
    result = calc_voyage(conn, voyage_id, table_id=voyage["table_id"], persist=True)
    return result


# ---------------------------------------------------------------------------
# 交接
# ---------------------------------------------------------------------------
def list_handovers(conn: sqlite3.Connection, table_id: int | None = None) -> list[dict[str, Any]]:
    sql = """
        SELECT h.*, v.voyage_code, v.ship_name
        FROM handovers h JOIN voyages v ON v.id = h.voyage_id
    """
    params: list[Any] = []
    if table_id:
        sql += " WHERE h.table_id=?"
        params.append(table_id)
    sql += " ORDER BY h.id DESC"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def get_handover(conn: sqlite3.Connection, handover_id: int) -> dict[str, Any] | None:
    r = conn.execute(
        """
        SELECT h.*, v.voyage_code, v.ship_name, v.status AS voyage_status
        FROM handovers h JOIN voyages v ON v.id = h.voyage_id
        WHERE h.id=?
        """,
        (handover_id,),
    ).fetchone()
    return dict(r) if r else None


@serialize_work
def handover_voyage(
    conn: sqlite3.Connection,
    voyage_id: int,
    operator: str,
    note: str,
) -> dict[str, Any]:
    """办理交接：按“当时生效表”重新出数并固化快照，此后可回查表版号与两次排水量。

    交接与换表共用一把写锁：交接先提交，本次快照锁定交接时的原表、读数与出数，
    换表生效随后只看未交接航次，不会改动它；换表先提交，本航次已按新表出数，
    交接快照即为新表版。
    """
    voyage = get_voyage(conn, voyage_id)
    if voyage is None:
        raise WorkflowError("航次不存在")
    if voyage["status"] == "handed_over":
        raise WorkflowError("该航次已办理交接，不能重复交接")

    current = active_table(conn)
    if current is None:
        raise WorkflowError("没有生效水尺表，无法交接")

    # 以交接当时的生效表为准重新计算，确保快照与现行口径一致
    result = calc_voyage(conn, voyage_id, table_id=current["id"], persist=True)
    if not result["ok"]:
        raise WorkflowError(
            "该航次存在拒算或录入不完整，不能交接：" + "；".join(result["errors"])
        )

    pre, post = result["phases"]["pre"], result["phases"]["post"]
    ts = now_str()
    detail = {
        "formula": "卸货量 = (D_前插表 × ρ_前/ρ0 − W_前) − (D_后插表 × ρ_后/ρ0 − W_后)",
        "density_cal": current["density_cal"],
        "table_version_no": current["version_no"],
        "pre": {k: pre[k] for k in (
            "draft", "density_meas", "non_cargo", "disp_table", "ratio",
            "disp_corrected", "cargo_weight")},
        "post": {k: post[k] for k in (
            "draft", "density_meas", "non_cargo", "disp_table", "ratio",
            "disp_corrected", "cargo_weight")},
        "discharge": result["discharge"],
        "handed_at": ts,
        "operator": operator or None,
        "note": note or None,
    }
    cur = conn.execute(
        """
        INSERT INTO handovers (
            voyage_id, table_id, version_no, operator, note, handed_at,
            pre_draft, pre_density, pre_non_cargo, pre_disp_table,
            pre_disp_corrected, pre_cargo,
            post_draft, post_density, post_non_cargo, post_disp_table,
            post_disp_corrected, post_cargo,
            discharge, detail_json
        ) VALUES (
            ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?,
            ?, ?
        )
        """,
        (
            voyage_id, current["id"], current["version_no"], operator or None, note or None, ts,
            pre["draft"], pre["density_meas"], pre["non_cargo"],
            pre["disp_table"], pre["disp_corrected"], pre["cargo_weight"],
            post["draft"], post["density_meas"], post["non_cargo"],
            post["disp_table"], post["disp_corrected"], post["cargo_weight"],
            result["discharge"], json_dumps(detail),
        ),
    )
    hid = cur.lastrowid
    conn.execute(
        "UPDATE voyages SET status='handed_over', handed_at=?, handover_id=?, updated_at=? WHERE id=?",
        (ts, hid, ts, voyage_id),
    )
    return get_handover(conn, hid)


# ---------------------------------------------------------------------------
# 换表生效 / 退回
# ---------------------------------------------------------------------------
def _stored_discharge(conn: sqlite3.Connection, voyage_id: int) -> float | None:
    r = conn.execute(
        """
        SELECT
          (SELECT cargo_weight FROM readings WHERE voyage_id=? AND phase='pre' AND calc_status='ok')
          -
          (SELECT cargo_weight FROM readings WHERE voyage_id=? AND phase='post' AND calc_status='ok')
          AS d
        """,
        (voyage_id, voyage_id),
    ).fetchone()
    return r["d"] if r and r["d"] is not None else None


def _claim_switch_event(
    conn: sqlite3.Connection, event_id: int, action: str = "执行生效"
) -> sqlite3.Row:
    """在已进入写事务的前提下读取换表事件，校验它仍是可办理的待生效状态。

    任何并发的登记/修正/交接都排在同一个写锁后面，本函数读到的航次集合与读数就是本事务的最终依据。
    """
    event = conn.execute("SELECT * FROM switch_events WHERE id=?", (event_id,)).fetchone()
    if event is None:
        raise WorkflowError("换表事件不存在")
    if event["status"] != "prepared":
        raise WorkflowError(
            f"该换表准备当前状态为“{event['status']}”，不能{action}（可能已被其他计量员办理）"
        )
    return event


@serialize_work
def effect_switch(conn: sqlite3.Connection, event_id: int) -> dict[str, Any]:
    """换表生效：先对全部未交接航次用新表试算；任一趟无法换算则整次退回原表。

    试算与落库在同一写事务、同一时刻快照内完成：本函数看到的“未交接航次及其已保存读数”
    就是要生效的全部依据，不会因为另一位计量员在中间登记/修正/交接而漏算或多算。
    成功时这些未交接航次与新表状态一次提交；失败时整次换表退回，事务回滚，原表与航次操作原样保留。
    """
    event = _claim_switch_event(conn, event_id)

    new_table = get_table(conn, event["new_table_id"])
    old_table = _assert_active_matches(conn, event)
    if new_table is None:
        raise WorkflowError("待生效的新表不存在")

    new_rows = table_rows(conn, new_table["id"])
    open_voyages = conn.execute(
        "SELECT * FROM voyages WHERE status='open' ORDER BY id"
    ).fetchall()

    checks: list[dict[str, Any]] = []
    failure: tuple[sqlite3.Row, dict[str, Any]] | None = None
    for v in open_voyages:
        item = build_voyage_result(conn, v, new_table, new_rows)
        check = {
            "voyage_id": v["id"],
            "voyage_code": v["voyage_code"],
            "ship_name": v["ship_name"],
            "ok": item["ok"],
            "discharge": item["discharge"],
            "error": "；".join(item["errors"]) if item["errors"] else None,
        }
        checks.append(check)
        if not item["ok"] and failure is None:
            failure = (v, check)

    ts = now_str()

    # —— 有一趟无法换算：退回换表，继续用原表 ——
    if failure is not None:
        v, check = failure
        conn.execute(
            """
            UPDATE switch_events SET
                status='rolled_back', reason='生效批量校验存在无法换算的航次，整次换表退回',
                fail_voyage_id=?, fail_voyage_code=?, fail_message=?,
                open_voyage_count=?, closed_at=?, detail_json=?
            WHERE id=?
            """,
            (v["id"], v["voyage_code"], check["error"], len(open_voyages), ts,
             json_dumps({"checks": checks}), event_id),
        )
        conn.execute(
            "UPDATE table_versions SET status='rolled_back', closed_at=? WHERE id=?",
            (ts, new_table["id"]),
        )
        return {
            "ok": False,
            "event_id": event_id,
            "fail_voyage_code": v["voyage_code"],
            "fail_message": check["error"],
            "open_count": len(open_voyages),
            "checks": checks,
            "active_version": old_table["version_no"],
        }

    # —— 全部可换算：新表生效，所有未交接航次一起按新表出数 ——
    changes: list[dict[str, Any]] = []
    for v in open_voyages:
        old_discharge = _stored_discharge(conn, v["id"])
        res = calc_voyage(conn, v["id"], table_id=new_table["id"], persist=True)
        changes.append({
            "voyage_code": v["voyage_code"],
            "ship_name": v["ship_name"],
            "old_discharge": old_discharge,
            "new_discharge": res["discharge"],
        })
    conn.execute(
        "UPDATE table_versions SET status='active', activated_at=? WHERE id=?",
        (ts, new_table["id"]),
    )
    conn.execute(
        "UPDATE table_versions SET status='superseded', closed_at=? WHERE id=?",
        (ts, old_table["id"]),
    )
    conn.execute(
        """
        UPDATE switch_events SET
            status='effective', reason='全部未交接航次校验通过，新表已生效',
            effected_at=?, closed_at=?, open_voyage_count=?, affected_count=?,
            detail_json=?
        WHERE id=?
        """,
        (ts, ts, len(open_voyages), len(open_voyages),
         json_dumps({"changes": changes, "checks": checks}), event_id),
    )

    return {
        "ok": True,
        "event_id": event_id,
        "new_version": new_table["version_no"],
        "old_version": old_table["version_no"],
        "affected": len(open_voyages),
        "changes": changes,
    }


@serialize_work
def cancel_switch(conn: sqlite3.Connection, event_id: int, reason: str = "人工撤回换表准备") -> dict[str, Any]:
    """人工取消待生效准备：新表作废，原表继续生效。"""
    event = _claim_switch_event(conn, event_id, action="撤回")
    ts = now_str()
    conn.execute(
        "UPDATE switch_events SET status='cancelled', reason=?, closed_at=? WHERE id=?",
        (reason, ts, event_id),
    )
    conn.execute(
        "UPDATE table_versions SET status='discarded', closed_at=? WHERE id=?",
        (ts, event["new_table_id"]),
    )
    return {"ok": True, "event_id": event_id}


# ---------------------------------------------------------------------------
# 单舷查数（不登记航次）与仪表盘
# ---------------------------------------------------------------------------
def lookup_reading(
    conn: sqlite3.Connection,
    table_id: int | None,
    draft: float,
    density_meas: float,
    non_cargo: float,
) -> dict[str, Any]:
    if table_id is None:
        t = active_table(conn)
        if t is None:
            raise WorkflowError("系统中还没有生效水尺表")
        table_id = t["id"]
    table = get_table(conn, table_id)
    if table is None:
        raise WorkflowError("所选水尺表不存在")
    rows = table_rows(conn, table_id)
    try:
        calc = compute_reading(rows, table["density_cal"], draft, density_meas, non_cargo)
    except CalcError as exc:
        return {"ok": False, "error": str(exc), "table": dict(table)}
    return {"ok": True, "table": dict(table), **calc}


def dashboard(conn: sqlite3.Connection) -> dict[str, Any]:
    active = active_table(conn)
    pending_row = pending_event(conn)
    pending_d = None
    if pending_row is not None:
        pending_d = dict(pending_row)
        nt = get_table(conn, pending_d["new_table_id"])
        ot = get_table(conn, pending_d["old_table_id"]) if pending_d.get("old_table_id") else None
        pending_d["new_version_no"] = nt["version_no"] if nt else None
        pending_d["old_version_no"] = ot["version_no"] if ot else None
    stats = {
        "table_total": conn.execute("SELECT COUNT(*) c FROM table_versions").fetchone()["c"],
        "voyage_total": conn.execute("SELECT COUNT(*) c FROM voyages").fetchone()["c"],
        "voyage_open": conn.execute("SELECT COUNT(*) c FROM voyages WHERE status='open'").fetchone()["c"],
        "voyage_handed": conn.execute("SELECT COUNT(*) c FROM voyages WHERE status='handed_over'").fetchone()["c"],
        "handover_total": conn.execute("SELECT COUNT(*) c FROM handovers").fetchone()["c"],
        "switch_prepared": conn.execute(
            "SELECT COUNT(*) c FROM switch_events WHERE status='prepared'").fetchone()["c"],
        "switch_effective": conn.execute(
            "SELECT COUNT(*) c FROM switch_events WHERE status='effective'").fetchone()["c"],
        "switch_rolled_back": conn.execute(
            "SELECT COUNT(*) c FROM switch_events WHERE status IN ('rolled_back','cancelled')").fetchone()["c"],
    }
    return {
        "active": dict(active) if active else None,
        "pending": pending_d,
        "stats": stats,
        "recent_voyages": list_voyages(conn)[:8],
        "recent_handovers": list_handovers(conn)[:6],
        "recent_events": [dict(r) for r in list_events(conn, limit=6)],
    }


def api_state(conn: sqlite3.Connection) -> dict[str, Any]:
    """供自检脚本/集成方使用的只读状态快照。"""
    return {
        "cal_density_default": CAL_DENSITY_DEFAULT,
        "active_table": dict(active_table(conn)) if active_table(conn) else None,
        "pending_event": dict(pending_event(conn)) if pending_event(conn) else None,
        "tables": [dict(r) for r in list_tables(conn)],
        "voyages": list_voyages(conn),
        "handovers": list_handovers(conn),
        "switch_events": [dict(r) for r in list_events(conn, limit=100)],
    }
