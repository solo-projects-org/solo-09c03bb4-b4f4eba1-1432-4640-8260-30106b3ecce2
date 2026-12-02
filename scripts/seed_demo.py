#!/usr/bin/env python3
"""样例数据播种：在 SQLite 中跑通“首表底数 → 交接锁定 → 准备换表 → 新表生效批量重算
→ 窄表校验失败自动退回 → 越界拒算”的完整链路，供 `scripts/demo.sh` 与人工试跑使用。

用法：
    python scripts/seed_demo.py --reset              # 重置演示库后灌入
    python scripts/seed_demo.py --db /tmp/demo.db    # 指定数据库
环境变量 METRO_DB 也可指定数据库路径（Docker Compose 中为 /app/data/metrology.db）。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import core  # noqa: E402
from app.db import connect, init_db  # noqa: E402

SAMPLES_DIR = ROOT / "samples"


def load_rows(name: str):
    raw = (SAMPLES_DIR / name).read_bytes()
    return core.parse_table_csv(raw, name), raw


def main() -> int:
    ap = argparse.ArgumentParser(description="灌入码头水尺复核样例数据")
    ap.add_argument("--db", default=os.environ.get("METRO_DB", str(ROOT / "data" / "metrology.db")))
    ap.add_argument("--reset", action="store_true", help="先删除现有数据库文件")
    args = ap.parse_args()

    db_path = Path(args.db)
    if args.reset and db_path.exists():
        for suffix in ("", "-wal", "-shm", "-journal"):
            p = Path(str(db_path) + suffix)
            try:
                if p.exists():
                    p.unlink()
            except OSError as exc:
                print(f"[warn] 删除 {p} 失败：{exc}")

    init_db(str(db_path))
    conn = connect(str(db_path))

    existing = conn.execute("SELECT COUNT(*) c FROM table_versions").fetchone()["c"]
    if existing and not args.reset:
        print(f"数据库 {db_path} 已有 {existing} 个表版，跳过播种。如需重建请加 --reset。")
        print_state(conn)
        conn.close()
        return 0

    print(f"== 数据库：{db_path}")

    # 1) 首版水尺表：直接成为生效底数 -------------------------------------
    rows1, raw1 = load_rows("table_v1_base.csv")
    t1 = core.create_table_version(
        conn, version_no="V1-2026-BASE", filename="table_v1_base.csv",
        density_cal=1.025, note="样例：船方首版吃水-排水量对照表",
        rows=rows1, raw=raw1,
    )["table"]
    print(f"[1] 首表生效：{t1['version_no']}，表界 {t1['draft_min']:.2f}~{t1['draft_max']:.2f} m，{t1['row_count']} 点")

    # 2) 航次 001：在 V1 下查数并交接（快照永久锁定 V1） -------------------
    v1 = core.create_voyage(
        conn, voyage_code="DEMO-2026-001", ship_name="海澜轮（样例船）",
        operator="李计量", remark="样例航次一：首表下交接",
        pre={"draft": 11.50, "density_meas": 1.025, "non_cargo": 9200.0},
        post={"draft": 6.50, "density_meas": 1.020, "non_cargo": 9200.0},
    )
    assert v1["result"]["ok"], v1["result"]["errors"]
    h1 = core.handover_voyage(conn, v1["voyage"]["id"], "王交接", "样例交接：按 V1 办理")
    print(f"[2] 航次 DEMO-2026-001 已交接：卸货量 {h1['discharge']:,.2f} t，锁定表版 {h1['version_no']}")

    # 3) 准备换表 V2（修订表）：新表暂不生效，期间业务仍用 V1 --------------
    rows2, raw2 = load_rows("table_v2_revised.csv")
    prep2 = core.create_table_version(
        conn, version_no="V2-2026-REV", filename="table_v2_revised.csv",
        density_cal=1.025, note="样例：船方修订版水尺表（排水量整体上调约 0.5%~1.3%）",
        rows=rows2, raw=raw2,
    )
    ev2 = prep2["event"]
    print(f"[3] 已准备换表：{prep2['table']['version_no']}（事件 #{ev2['id']}，待生效；原表仍为 V1）")

    # 4) 换表准备期间登记航次 002：按 V1 出数（12,240.00 t） ---------------
    v2 = core.create_voyage(
        conn, voyage_code="DEMO-2026-002", ship_name="海澜轮（样例船）",
        operator="李计量", remark="样例航次二：换表准备期间登记",
        pre={"draft": 10.25, "density_meas": 1.025, "non_cargo": 9350.0},
        post={"draft": 5.75, "density_meas": 1.025, "non_cargo": 9350.0},
    )
    assert v2["result"]["ok"], v2["result"]["errors"]
    d_v1 = v2["result"]["discharge"]
    print(f"[4] 航次 DEMO-2026-002 登记并按 V1 查数：卸货量 {d_v1:,.2f} t（预期 12,240.00）")
    assert abs(d_v1 - 12240.0) < 1e-6, d_v1

    # 5) V2 生效：所有未交接航次（含 002）一起按新表重算（002 → 12,420） ----
    eff2 = core.effect_switch(conn, ev2["id"])
    assert eff2["ok"], eff2
    change002 = next(c for c in eff2["changes"] if c["voyage_code"] == "DEMO-2026-002")
    print(f"[5] V2 生效：影响 {eff2['affected']} 个未交接航次；DEMO-2026-002 "
          f"{change002['old_discharge']:,.2f} → {change002['new_discharge']:,.2f} t（预期 12,420.00）")
    assert abs(change002["new_discharge"] - 12420.0) < 1e-6
    # 已交接的 001 快照必须仍是 V1 数字
    h1_recheck = core.get_handover(conn, h1["id"])
    assert h1_recheck["version_no"] == "V1-2026-BASE"
    assert abs(h1_recheck["discharge"] - h1["discharge"]) < 1e-9
    print(f"    已交接 DEMO-2026-001 保持 {h1_recheck['version_no']} 快照 {h1_recheck['discharge']:,.2f} t 不变")

    # 6) 准备窄表 V3（表界 4~11 m），并登记航次 003（卸前 11.2 m 越界） -----
    rows3, raw3 = load_rows("table_v3_narrow_bad.csv")
    prep3 = core.create_table_version(
        conn, version_no="V3-2026-NARROW", filename="table_v3_narrow_bad.csv",
        density_cal=1.025, note="样例：表界较窄的问题表，用于演示换表校验失败自动退回",
        rows=rows3, raw=raw3,
    )
    ev3 = prep3["event"]
    print(f"[6] 已准备窄表 {prep3['table']['version_no']}（表界 4.00~11.00 m，事件 #{ev3['id']}）")

    v3 = core.create_voyage(
        conn, voyage_code="DEMO-2026-003", ship_name="海澜轮（样例船）",
        operator="李计量", remark="样例航次三：卸前吃水 11.20 m，超出 V3 表界",
        pre={"draft": 11.20, "density_meas": 1.025, "non_cargo": 9400.0},
        post={"draft": 5.20, "density_meas": 1.025, "non_cargo": 9400.0},
    )
    assert v3["result"]["ok"], v3["result"]["errors"]  # 登记时按生效的 V2 可算
    print(f"[7] 航次 DEMO-2026-003 按当前 V2 查数：卸货量 {v3['result']['discharge']:,.2f} t（预期 16,704.00）")
    assert abs(v3["result"]["discharge"] - 16704.0) < 1e-6

    # 7) 生效 V3：批量校验发现 003 无法换算 → 自动退回，继续用 V2 -----------
    rollback = core.effect_switch(conn, ev3["id"])
    assert not rollback["ok"], rollback
    print(f"[8] V3 生效校验失败并自动退回：阻断航次 {rollback['fail_voyage_code']}")
    print(f"    原因：{rollback['fail_message']}")
    assert rollback["fail_voyage_code"] == "DEMO-2026-003"
    active = core.active_table(conn)
    assert active["version_no"] == "V2-2026-REV", active["version_no"]
    v3_after = core.get_voyage(conn, v3["voyage"]["id"])
    assert v3_after["table_id"] == t1["id"] + 1  # V2 的表 ID
    print(f"[9] 退回后当前生效表仍为 {active['version_no']}；航次数据未被新表改动")

    # 8) 再登记一趟吃水超出当前 V2 表界（2~12）的航次，演示“拒算” ----------
    v4 = core.create_voyage(
        conn, voyage_code="DEMO-2026-004-OOR", ship_name="海澜轮（样例船）",
        operator="李计量", remark="样例航次四：卸前 13.20 m 超出 V2 表界，页面应显示拒算",
        pre={"draft": 13.20, "density_meas": 1.025, "non_cargo": 9500.0},
        post={"draft": 6.00, "density_meas": 1.025, "non_cargo": 9500.0},
    )
    assert not v4["result"]["ok"]
    print(f"[10] 航次 DEMO-2026-004-OOR 登记后被拒算：{v4['result']['errors'][0]}")

    print("\n== 播种完成，当前状态：")
    print_state(conn)
    conn.close()

    print("\n下一步：")
    print("  - 浏览器打开 http://localhost:8000 （Docker Compose 映射端口）")
    print("  - 或运行：python scripts/selftest_http.py 做 HTTP 端到端自测")
    return 0


def print_state(conn) -> None:
    active = core.active_table(conn)
    print(f"  生效表：{active['version_no'] if active else None}")
    for v in core.list_voyages(conn):
        d = f"{v['discharge']:,.2f}" if v["discharge"] is not None else "拒算/无数"
        print(f"  航次 {v['voyage_code']:<22} {v['status']:<12} 表版 {v['table_version_no']:<16} 卸货量 {d}")
    for h in core.list_handovers(conn):
        print(f"  交接 #{h['id']} {h['voyage_code']:<22} 表版 {h['version_no']:<16} 卸货量 {h['discharge']:,.2f}")
    for e in core.list_events(conn, limit=10):
        print(f"  换表事件 #{e['id']} {e['status']:<12} 新表 {e['new_version_no']}")


if __name__ == "__main__":
    raise SystemExit(main())
