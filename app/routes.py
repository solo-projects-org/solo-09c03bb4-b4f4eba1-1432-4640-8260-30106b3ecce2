"""Flask 路由：操作网页 + 只读 JSON 状态接口（供自检脚本使用）。"""
from __future__ import annotations

import json

from flask import (
    Blueprint, flash, jsonify, redirect, render_template, request, url_for,
)

from . import core
from .db import get_db

bp = Blueprint("main", __name__)


# 一个 GET 页面内的多次查询共用同一个只读快照（WAL 读事务），
# 防止换表事务恰好提交在两次查询之间，导致页面显示“半新半旧”的表版/读数。
@bp.before_request
def _consistent_read_snapshot():
    if request.method in ("GET", "HEAD"):
        conn = get_db()
        if not conn.in_transaction:
            conn.execute("BEGIN")


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------
def _reading_from_form(form, phase: str) -> dict[str, float]:
    label = "卸前" if phase == "pre" else "卸后"
    return {
        "draft": core.parse_float(form.get(f"{phase}_draft"), f"{label}已校正吃水(米)"),
        "density_meas": core.parse_float(
            form.get(f"{phase}_density") or core.CAL_DENSITY_DEFAULT,
            f"{label}实测水密度(t/m³)",
        ),
        "non_cargo": core.parse_float(form.get(f"{phase}_noncargo"), f"{label}非货物总重(吨)"),
    }


def _parse_event_detail(event: dict) -> dict | None:
    raw = event.get("detail_json")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------
# 健康检查 / JSON 状态
# ---------------------------------------------------------------------------
@bp.get("/healthz")
def healthz():
    return jsonify(status="ok")


@bp.get("/api/state")
def api_state():
    return jsonify(core.api_state(get_db()))


# ---------------------------------------------------------------------------
# 仪表盘
# ---------------------------------------------------------------------------
@bp.get("/")
def index():
    ctx = core.dashboard(get_db())
    # 最近换表事件附带解析后的明细
    events = []
    for e in ctx["recent_events"]:
        e["detail"] = _parse_event_detail(e)
        events.append(e)
    ctx["recent_events"] = events
    return render_template("index.html", **ctx)


# ---------------------------------------------------------------------------
# 水尺表版
# ---------------------------------------------------------------------------
@bp.get("/tables")
def tables():
    conn = get_db()
    rows = [dict(r) for r in core.list_tables(conn)]
    pending = core.pending_event(conn)
    return render_template("tables.html", tables=rows, pending=pending)


@bp.post("/tables/upload")
def table_upload():
    conn = get_db()
    upload = request.files.get("csv_file")
    if upload is None or not upload.filename:
        flash("请选择要上传的吃水-排水量 CSV 文件", "error")
        return redirect(url_for("main.tables"))
    raw = upload.read()
    if not raw:
        flash("上传的 CSV 为空文件", "error")
        return redirect(url_for("main.tables"))

    try:
        rows = core.parse_table_csv(raw, upload.filename)
        density_cal = core.parse_float(
            request.form.get("density_cal") or core.CAL_DENSITY_DEFAULT, "标定水密度"
        )
        version_no = (request.form.get("version_no") or "").strip()
        note = (request.form.get("note") or "").strip()
        result = core.create_table_version(
            conn,
            version_no=version_no,
            filename=upload.filename,
            density_cal=density_cal,
            note=note,
            rows=rows,
            raw=raw,
        )
    except core.ConcurrentOperationError as exc:
        flash(f"水尺表未登记：{exc}。请稍后重新上传。", "error")
        return redirect(url_for("main.tables"))
    except core.MetroError as exc:
        flash(str(exc), "error")
        return redirect(url_for("main.tables"))

    t = result["table"]
    if result["activated"]:
        flash(
            f"首版水尺表 {t['version_no']} 已生效：表界 {t['draft_min']:.2f}–"
            f"{t['draft_max']:.2f} m，共 {t['row_count']} 个数据点，作为系统底数。",
            "success",
        )
        return redirect(url_for("main.table_detail", table_id=t["id"]))

    old = conn.execute(
        "SELECT version_no FROM table_versions WHERE id=?", (result["event"]["old_table_id"],)
    ).fetchone()
    flash(
        f"新表 {t['version_no']}（表界 {t['draft_min']:.2f}–{t['draft_max']:.2f} m，"
        f"{t['row_count']} 点）已登记为“待生效换表”；生效前登记航次、查数、交接仍使用原表 "
        f"{old['version_no']}。请到“换表流程”执行生效校验。",
        "success",
    )
    return redirect(url_for("main.switches"))


@bp.get("/tables/<int:table_id>")
def table_detail(table_id: int):
    conn = get_db()
    table = core.get_table(conn, table_id)
    if table is None:
        flash("水尺表版本不存在", "error")
        return redirect(url_for("main.tables"))
    table = dict(table)
    row_list = [dict(r) for r in conn.execute(
        "SELECT seq, draft, displacement FROM table_rows WHERE table_id=? ORDER BY seq",
        (table_id,),
    ).fetchall()]
    use_counts = {
        "voyages": conn.execute(
            "SELECT COUNT(*) c FROM voyages WHERE table_id=?", (table_id,)).fetchone()["c"],
        "handovers": conn.execute(
            "SELECT COUNT(*) c FROM handovers WHERE table_id=?", (table_id,)).fetchone()["c"],
    }
    events = [dict(r) for r in conn.execute(
        "SELECT * FROM switch_events WHERE new_table_id=? OR old_table_id=? ORDER BY id DESC",
        (table_id, table_id),
    ).fetchall()]
    return render_template(
        "table_detail.html", table=table, rows=row_list,
        use_counts=use_counts, events=events,
    )


# ---------------------------------------------------------------------------
# 换表流程
# ---------------------------------------------------------------------------
@bp.get("/switches")
def switches():
    conn = get_db()
    pending = core.pending_event(conn)
    active = core.active_table(conn)
    pending_ctx = None
    if pending is not None:
        p = dict(pending)
        p["new_table"] = dict(core.get_table(conn, p["new_table_id"]))
        old = core.get_table(conn, p["old_table_id"]) if p["old_table_id"] else None
        p["old_table"] = dict(old) if old else None
        p["live_open_count"] = conn.execute(
            "SELECT COUNT(*) c FROM voyages WHERE status='open'").fetchone()["c"]
        pending_ctx = p
    events = []
    for r in core.list_events(conn, limit=100):
        e = dict(r)
        e["detail"] = _parse_event_detail(e)
        events.append(e)
    return render_template(
        "switches.html", pending=pending_ctx, events=events,
        active_table=dict(active) if active else None,
    )


@bp.post("/switches/<int:event_id>/effect")
def switch_effect(event_id: int):
    conn = get_db()
    try:
        result = core.effect_switch(conn, event_id)
    except core.ConcurrentOperationError as exc:
        flash(f"换表未办理：{exc}。当前生效表与航次数据均未改变，请稍后重新提交。", "error")
        return redirect(url_for("main.switches"))
    except core.MetroError as exc:
        flash(f"换表生效中止：{exc}", "error")
        return redirect(url_for("main.switches"))

    if result["ok"]:
        n = result["affected"]
        if n == 0:
            flash(
                f"新表 {result['new_version']} 已生效（当前没有未交接航次需要重算）；"
                f"原表 {result['old_version']} 转为历史版本。",
                "success",
            )
        else:
            detail = "；".join(
                f"{c['voyage_code']}：{_num(c['old_discharge'])}→{_num(c['new_discharge'])} t"
                for c in result["changes"]
            )
            flash(
                f"换表成功：{result['new_version']} 已生效，{n} 个未交接航次已全部按新表重新出数"
                f"（{detail}）。已交接航次仍保留原表版号与快照。",
                "success",
            )
    else:
        flash(
            f"换表已退回：航次 {result['fail_voyage_code']} 无法按新表换算——"
            f"{result['fail_message']}。本次换表作废，系统继续使用原生效表 "
            f"{result['active_version']}，所有未交接航次数据不变。",
            "error",
        )
    return redirect(url_for("main.switches"))


@bp.post("/switches/<int:event_id>/cancel")
def switch_cancel(event_id: int):
    try:
        core.cancel_switch(get_db(), event_id)
        flash("已撤回本次换表准备，新表作废，继续使用原生效表。", "info")
    except core.ConcurrentOperationError as exc:
        flash(f"撤回来办理：{exc}。换表准备仍待生效，请稍后重试。", "error")
    except core.MetroError as exc:
        flash(str(exc), "error")
    return redirect(url_for("main.switches"))


def _num(v):
    return "—" if v is None else f"{v:,.2f}"


# ---------------------------------------------------------------------------
# 航次
# ---------------------------------------------------------------------------
@bp.get("/voyages")
def voyages():
    status = request.args.get("status", "all")
    if status not in ("all", "open", "handed_over"):
        status = "all"
    items = core.list_voyages(get_db(), status=status)
    return render_template("voyages.html", voyages=items, status=status)


@bp.get("/voyages/new")
def voyage_new():
    return render_template("voyage_form.html", form={}, error=None)


@bp.post("/voyages/new")
def voyage_create():
    form = request.form
    try:
        pre = _reading_from_form(form, "pre")
        post = _reading_from_form(form, "post")
        result = core.create_voyage(
            get_db(),
            voyage_code=form.get("voyage_code", ""),
            ship_name=form.get("ship_name", ""),
            operator=form.get("operator", ""),
            remark=form.get("remark", ""),
            pre=pre,
            post=post,
        )
    except core.ConcurrentOperationError as exc:
        flash(f"航次未登记：{exc}。请稍后重新提交，已保存的数据不受影响。", "error")
        return render_template("voyage_form.html", form=form, error=str(exc)), 409
    except core.MetroError as exc:
        flash(str(exc), "error")
        return render_template("voyage_form.html", form=form, error=str(exc)), 400

    v = result["voyage"]
    r = result["result"]
    if r["ok"]:
        flash(
            f"航次 {v['voyage_code']} 已登记并查数完成：卸货量 {r['discharge']:,.2f} 吨"
            f"（使用表版 {r['version_no']}）。核对无误后可办理交接。",
            "success",
        )
    else:
        flash(
            f"航次 {v['voyage_code']} 已登记，但查数被拒：{'；'.join(r['errors'])}。"
            "请修正吃水等录入后重新查数；在恢复可算前不能交接，换表生效时也会阻断换表。",
            "error",
        )
    return redirect(url_for("main.voyage_detail", voyage_id=v["id"]))


@bp.get("/voyages/<int:voyage_id>")
def voyage_detail(voyage_id: int):
    conn = get_db()
    voyage = core.get_voyage(conn, voyage_id)
    if voyage is None:
        flash("航次不存在", "error")
        return redirect(url_for("main.voyages"))
    voyage = dict(voyage)
    readings = {k: dict(r) for k, r in core.get_readings(conn, voyage_id).items()}
    result = None
    if voyage["table_id"]:
        table = core.get_table(conn, voyage["table_id"])
        if table is not None:
            result = core.build_voyage_result(conn, core.get_voyage(conn, voyage_id), table)
    handover = None
    if voyage.get("handover_id"):
        handover = core.get_handover(conn, voyage["handover_id"])
        if handover and handover.get("detail_json"):
            handover["detail"] = _parse_event_detail(handover)
    return render_template(
        "voyage_detail.html",
        v=voyage, readings=readings, result=result, handover=handover,
    )


@bp.post("/voyages/<int:voyage_id>/update")
def voyage_update(voyage_id: int):
    try:
        pre = _reading_from_form(request.form, "pre")
        post = _reading_from_form(request.form, "post")
        result = core.update_readings(get_db(), voyage_id, pre, post)
    except core.ConcurrentOperationError as exc:
        flash(f"修正未保存：{exc}。原读数与出数未改变，请稍后重新提交。", "error")
        return redirect(url_for("main.voyage_detail", voyage_id=voyage_id))
    except core.MetroError as exc:
        flash(str(exc), "error")
        return redirect(url_for("main.voyage_detail", voyage_id=voyage_id))

    if result["ok"]:
        flash(
            f"已按表版 {result['version_no']} 重新查数：卸货量 {result['discharge']:,.2f} 吨。",
            "success",
        )
    else:
        flash(f"重新查数被拒：{'；'.join(result['errors'])}", "error")
    return redirect(url_for("main.voyage_detail", voyage_id=voyage_id))


@bp.post("/voyages/<int:voyage_id>/handover")
def voyage_handover(voyage_id: int):
    try:
        h = core.handover_voyage(
            get_db(),
            voyage_id,
            operator=request.form.get("operator", "").strip(),
            note=request.form.get("note", "").strip(),
        )
    except core.ConcurrentOperationError as exc:
        flash(f"交接未办理：{exc}。本航次仍为未交接，原数据与快照均未改变，请稍后重新提交。", "error")
        return redirect(url_for("main.voyage_detail", voyage_id=voyage_id))
    except core.MetroError as exc:
        flash(str(exc), "error")
        return redirect(url_for("main.voyage_detail", voyage_id=voyage_id))
    flash(
        f"交接完成：航次 {h['voyage_code']} 按当时生效表版 {h['version_no']} 办理，"
        f"卸货量 {h['discharge']:,.2f} 吨，快照已固化，可在交接记录中回查。",
        "success",
    )
    return redirect(url_for("main.handover_detail", handover_id=h["id"]))


# ---------------------------------------------------------------------------
# 交接回查
# ---------------------------------------------------------------------------
@bp.get("/handovers")
def handovers():
    table_id = request.args.get("table_id", type=int)
    items = core.list_handovers(get_db(), table_id=table_id)
    tables = [dict(r) for r in core.list_tables(get_db())]
    return render_template("handovers.html", handovers=items, tables=tables,
                           selected_table=table_id)


@bp.get("/handovers/<int:handover_id>")
def handover_detail(handover_id: int):
    h = core.get_handover(get_db(), handover_id)
    if h is None:
        flash("交接记录不存在", "error")
        return redirect(url_for("main.handovers"))
    h["detail"] = _parse_event_detail(h)
    return render_template("handover_detail.html", h=h)


# ---------------------------------------------------------------------------
# 单舷查数工具
# ---------------------------------------------------------------------------
@bp.get("/lookup")
def lookup():
    conn = get_db()
    tables = [dict(r) for r in core.list_tables(conn)]
    selected = request.args.get("table_id", type=int)
    return render_template(
        "lookup.html", tables=tables, selected_table=selected,
        form={"draft": "", "density_meas": core.CAL_DENSITY_DEFAULT, "non_cargo": ""},
        result=None, error=None,
    )


@bp.post("/lookup")
def lookup_post():
    conn = get_db()
    tables = [dict(r) for r in core.list_tables(conn)]
    form = request.form
    selected = form.get("table_id", type=int) if hasattr(form, "get") else None
    try:
        draft = core.parse_float(form.get("draft"), "吃水(米)")
        density = core.parse_float(
            form.get("density_meas") or core.CAL_DENSITY_DEFAULT, "实测水密度"
        )
        non_cargo = core.parse_float(form.get("non_cargo") or "0", "非货物总重")
        result = core.lookup_reading(conn, selected, draft, density, non_cargo)
    except core.MetroError as exc:
        return render_template(
            "lookup.html", tables=tables, selected_table=selected,
            form=form, result=None, error=str(exc),
        ), 400
    if result.get("ok"):
        return render_template(
            "lookup.html", tables=tables, selected_table=selected,
            form=form, result=result, error=None,
        )
    return render_template(
        "lookup.html", tables=tables, selected_table=selected,
        form=form, result=result, error=None,
    ), 400
