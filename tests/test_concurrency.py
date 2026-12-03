"""换表与航次操作并发提交的回归测试。

用真实线程 + 各自独立的 SQLite 连接，并在关键计算点挂起事务，确定性地构造
“另一位计量员同时提交”的时序，验证：

- 换表先提交：随后登记/修正/交接按新表处理，且换表只覆盖提交时已保存的未交接航次；
- 登记先提交：换表把这条已保存的航次纳入批量校验；成功时一起切到新表；
- 任一未交接航次用新表拒算：整次换表退回原表，已保存的航次操作原样保留；
- 交接先提交：快照锁定原表，换表不再改动该航次；
- 交叉进程/连接拿不到写锁时明确失败、可重试，绝不互相穿插。
"""
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import core  # noqa: E402
from app.db import connect, init_db  # noqa: E402

SAMPLES = ROOT / "samples"


def sample(name: str) -> bytes:
    return (SAMPLES / name).read_bytes()


def reading(pre_draft, post_draft, non_cargo=9350.0):
    return (
        {"draft": pre_draft, "density_meas": 1.025, "non_cargo": non_cargo},
        {"draft": post_draft, "density_meas": 1.025, "non_cargo": non_cargo},
    )


class ConcurrencyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "concurrent.db")
        init_db(self.db_path)
        self.conn = connect(self.db_path)
        self._restore = []

    def tearDown(self):
        for fn in self._restore:
            fn()
        self.conn.close()
        self.tmp.cleanup()

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------
    def install_table(self, version: str, sample_name: str) -> dict:
        return core.create_table_version(
            self.conn,
            version_no=version,
            filename=sample_name,
            density_cal=1.025,
            note="",
            rows=core.parse_table_csv(sample(sample_name), sample_name),
            raw=sample(sample_name),
        )

    def add_voyage(self, code: str, pre: float, post: float, non_cargo=9350.0) -> dict:
        pre_r, post_r = reading(pre, post, non_cargo)
        return core.create_voyage(
            self.conn,
            voyage_code=code,
            ship_name="并发测试船",
            operator="甲",
            remark="",
            pre=pre_r,
            post=post_r,
        )

    def pause_build_in_thread(self, thread_name: str):
        """在指定线程的 build_voyage_result 返回前挂起，模拟“事务进行中”。"""
        orig = core.build_voyage_result
        paused = threading.Event()
        resume = threading.Event()
        state = {"hit": False}

        def wrapper(conn, voyage, table, rows=None):
            result = orig(conn, voyage, table, rows)
            if threading.current_thread().name == thread_name and not state["hit"]:
                state["hit"] = True
                paused.set()
                if not resume.wait(timeout=5):
                    raise AssertionError("测试挂起点等待超时")
            return result

        core.build_voyage_result = wrapper
        self._restore.append(lambda: setattr(core, "build_voyage_result", orig))
        return paused, resume

    def run_thread(self, name: str, fn):
        out: dict = {}

        def target():
            conn = connect(self.db_path)
            try:
                out["result"] = fn(conn)
            except BaseException as exc:  # 交给主线程断言
                out["error"] = exc
            finally:
                conn.close()

        t = threading.Thread(target=target, name=name, daemon=True)
        t.start()
        return t, out

    def voyage_row(self, code: str):
        r = self.conn.execute(
            """
            SELECT v.*, t.version_no FROM voyages v
            LEFT JOIN table_versions t ON t.id = v.table_id
            WHERE v.voyage_code=?
            """,
            (code,),
        ).fetchone()
        return dict(r) if r else None

    def stored_discharge(self, voyage_id: int):
        return core._stored_discharge(self.conn, voyage_id)

    # ------------------------------------------------------------------
    # 换表先提交：之后登记按新表处理；换表只覆盖提交时已保存的未交接航次
    # ------------------------------------------------------------------
    def test_switch_commits_first_then_registration_uses_new_table(self):
        self.install_table("V1", "table_v1_base.csv")
        b = self.add_voyage("B-OPEN", 10.25, 5.75)  # V1: 12240
        r2 = self.install_table("V2", "table_v2_revised.csv")
        event_id = r2["event"]["id"]

        paused, resume = self.pause_build_in_thread("switcher")
        t_sw, out_sw = self.run_thread(
            "switcher", lambda conn: core.effect_switch(conn, event_id)
        )
        self.assertTrue(paused.wait(timeout=5), "换表试算未进入挂起点")

        # 另一位计量员此刻提交登记：必须等换表事务提交后才能写入
        t_reg, out_reg = self.run_thread(
            "registrar", lambda conn: self._create_with(conn, "C-AFTER", 10.25, 5.75)
        )
        time.sleep(0.25)
        self.assertIsNone(self.voyage_row("C-AFTER"), "并发登记不应在换表事务中途落库")

        resume.set()
        t_sw.join(timeout=10)
        t_reg.join(timeout=10)
        self.assertFalse(t_sw.is_alive() or t_reg.is_alive())
        self.assertNotIn("error", out_sw)
        self.assertTrue(out_sw["result"]["ok"])
        self.assertNotIn("error", out_reg)
        self.assertTrue(out_reg["result"]["result"]["ok"])

        # 换表提交时的未交接航次只有 B；C 在换表之后登记，按新表出数
        self.assertEqual(out_sw["result"]["affected"], 1)
        self.assertEqual(core.active_table(self.conn)["version_no"], "V2")
        c = self.voyage_row("C-AFTER")
        self.assertEqual(c["version_no"], "V2")
        self.assertAlmostEqual(self.stored_discharge(c["id"]), 12420.0, places=6)
        b_row = self.voyage_row("B-OPEN")
        self.assertEqual(b_row["version_no"], "V2")
        self.assertAlmostEqual(self.stored_discharge(b_row["id"]), 12420.0, places=6)

    # ------------------------------------------------------------------
    # 登记先提交：换表把它纳入批量校验，成功时一起切到新表
    # ------------------------------------------------------------------
    def test_registration_commits_first_then_switch_recalculates_it(self):
        self.install_table("V1", "table_v1_base.csv")
        self.add_voyage("B-OPEN", 10.25, 5.75)
        r2 = self.install_table("V2", "table_v2_revised.csv")
        event_id = r2["event"]["id"]

        paused, resume = self.pause_build_in_thread("registrar")
        t_reg, out_reg = self.run_thread(
            "registrar", lambda conn: self._create_with(conn, "D-FIRST", 10.25, 5.75)
        )
        self.assertTrue(paused.wait(timeout=5), "登记未进入挂起点")

        t_sw, out_sw = self.run_thread(
            "switcher", lambda conn: core.effect_switch(conn, event_id)
        )
        time.sleep(0.25)
        self.assertNotIn("result", out_sw, "换表不应在登记事务中途完成")

        resume.set()
        t_reg.join(timeout=10)
        t_sw.join(timeout=10)
        self.assertNotIn("error", out_reg)
        self.assertNotIn("error", out_sw)
        self.assertTrue(out_sw["result"]["ok"])
        self.assertEqual(out_sw["result"]["affected"], 2)

        d = self.voyage_row("D-FIRST")
        self.assertEqual(d["version_no"], "V2")
        self.assertAlmostEqual(self.stored_discharge(d["id"]), 12420.0, places=6)
        changes = {c["voyage_code"]: c for c in out_sw["result"]["changes"]}
        self.assertIn("D-FIRST", changes)
        self.assertAlmostEqual(changes["D-FIRST"]["old_discharge"], 12240.0, places=6)
        self.assertAlmostEqual(changes["D-FIRST"]["new_discharge"], 12420.0, places=6)

    # ------------------------------------------------------------------
    # 新表拒算：整次换表退回，保留先提交的航次操作与原表出数
    # ------------------------------------------------------------------
    def test_switch_rolls_back_and_preserves_concurrent_registration(self):
        self.install_table("V1", "table_v1_base.csv")
        r3 = self.install_table("V3-NARROW", "table_v3_narrow_bad.csv")  # 界 4~11
        event_id = r3["event"]["id"]

        paused, resume = self.pause_build_in_thread("registrar")
        t_reg, out_reg = self.run_thread(
            "registrar", lambda conn: self._create_with(conn, "E-OOR", 11.2, 5.2, 9400.0)
        )
        self.assertTrue(paused.wait(timeout=5), "登记未进入挂起点")

        t_sw, out_sw = self.run_thread(
            "switcher", lambda conn: core.effect_switch(conn, event_id)
        )
        time.sleep(0.25)
        self.assertNotIn("result", out_sw, "换表不应在登记事务中途完成")

        resume.set()
        t_reg.join(timeout=10)
        t_sw.join(timeout=10)
        self.assertNotIn("error", out_reg)
        self.assertNotIn("error", out_sw)
        self.assertFalse(out_sw["result"]["ok"])
        self.assertEqual(out_sw["result"]["fail_voyage_code"], "E-OOR")
        self.assertIn("超出水尺表界", out_sw["result"]["fail_message"])

        # 退回后仍是原表；先提交的航次及其 V1 出数完整保留
        self.assertEqual(core.active_table(self.conn)["version_no"], "V1")
        e = self.voyage_row("E-OOR")
        self.assertEqual(e["version_no"], "V1")
        self.assertEqual(e["status"], "open")
        self.assertAlmostEqual(self.stored_discharge(e["id"]), 16464.0, places=6)
        self.assertEqual(core.get_table(self.conn, r3["table"]["id"])["status"], "rolled_back")
        ev = self.conn.execute(
            "SELECT status FROM switch_events WHERE id=?", (event_id,)
        ).fetchone()
        self.assertEqual(ev["status"], "rolled_back")

    # ------------------------------------------------------------------
    # 交接先提交：快照锁定原表，换表不再改动该航次
    # ------------------------------------------------------------------
    def test_handover_commits_first_switch_keeps_snapshot(self):
        self.install_table("V1", "table_v1_base.csv")
        x = self.add_voyage("X-HAND", 9.0, 4.0, 7000.0)  # V1: 12700
        r2 = self.install_table("V2", "table_v2_revised.csv")
        event_id = r2["event"]["id"]

        paused, resume = self.pause_build_in_thread("handover")
        t_h, out_h = self.run_thread(
            "handover", lambda conn: core.handover_voyage(conn, x["voyage"]["id"], "乙", "")
        )
        self.assertTrue(paused.wait(timeout=5), "交接未进入挂起点")

        t_sw, out_sw = self.run_thread(
            "switcher", lambda conn: core.effect_switch(conn, event_id)
        )
        time.sleep(0.25)
        self.assertNotIn("result", out_sw, "换表不应在交接事务中途完成")

        resume.set()
        t_h.join(timeout=10)
        t_sw.join(timeout=10)
        self.assertNotIn("error", out_h)
        self.assertNotIn("error", out_sw)
        self.assertTrue(out_sw["result"]["ok"])
        self.assertEqual(out_sw["result"]["affected"], 0)  # 已交接，不再批量重算

        h = out_h["result"]
        self.assertEqual(h["version_no"], "V1")
        self.assertAlmostEqual(h["discharge"], 12700.0, places=6)
        row = self.voyage_row("X-HAND")
        self.assertEqual(row["status"], "handed_over")
        self.assertEqual(row["version_no"], "V1")
        # 航次详情读数与快照表版一致，没有被换表改写
        readings = core.get_readings(self.conn, x["voyage"]["id"])
        self.assertEqual(readings["pre"]["table_id"], core.get_table(self.conn, 1)["id"])
        self.assertEqual(core.active_table(self.conn)["version_no"], "V2")

    # ------------------------------------------------------------------
    # 换表先提交：随后交接按新表办理，快照与航次详情一致
    # ------------------------------------------------------------------
    def test_switch_commits_first_then_handover_uses_new_table(self):
        self.install_table("V1", "table_v1_base.csv")
        x = self.add_voyage("X-HAND", 9.0, 4.0, 7000.0)
        r2 = self.install_table("V2", "table_v2_revised.csv")
        event_id = r2["event"]["id"]

        paused, resume = self.pause_build_in_thread("switcher")
        t_sw, out_sw = self.run_thread(
            "switcher", lambda conn: core.effect_switch(conn, event_id)
        )
        self.assertTrue(paused.wait(timeout=5), "换表未进入挂起点")

        t_h, out_h = self.run_thread(
            "handover", lambda conn: core.handover_voyage(conn, x["voyage"]["id"], "乙", "")
        )
        time.sleep(0.2)
        self.assertNotIn("result", out_h, "交接不应在换表事务中途完成")

        resume.set()
        t_sw.join(timeout=10)
        t_h.join(timeout=10)
        self.assertNotIn("error", out_sw)
        self.assertNotIn("error", out_h)
        self.assertTrue(out_sw["result"]["ok"])
        self.assertEqual(out_sw["result"]["affected"], 1)

        h = out_h["result"]
        self.assertEqual(h["version_no"], "V2")
        self.assertAlmostEqual(h["discharge"], 12890.0, places=6)  # V2: 21060-7000 / 8170-7000
        row = self.voyage_row("X-HAND")
        self.assertEqual(row["status"], "handed_over")
        self.assertEqual(row["version_no"], "V2")
        readings = core.get_readings(self.conn, x["voyage"]["id"])
        self.assertEqual(readings["pre"]["table_id"], r2["table"]["id"])
        self.assertAlmostEqual(readings["pre"]["cargo_weight"], 21060.0 - 7000.0, places=6)

    # ------------------------------------------------------------------
    # 跨连接/跨进程式争用：拿不到写锁时明确失败、可重试，不穿插提交
    # ------------------------------------------------------------------
    def test_locked_database_fails_cleanly_with_retry_hint(self):
        self.install_table("V1", "table_v1_base.csv")
        blocker = connect(self.db_path)
        blocker.execute("PRAGMA busy_timeout = 300")
        blocker.execute("BEGIN IMMEDIATE")
        blocker.execute(
            "INSERT INTO table_versions (version_no, density_cal, draft_min, draft_max,"
            " row_count, status, created_at) VALUES ('LOCK-HOLD', 1.025, 0, 1, 2,"
            " 'pending', '2026-01-01 00:00:00')"
        )
        try:
            with self.assertRaises(core.ConcurrentOperationError) as ctx:
                pre, post = reading(10.25, 5.75)
                core.create_voyage(
                    self.conn,
                    voyage_code="F-LOCKED",
                    ship_name="并发测试船",
                    operator="甲",
                    remark="",
                    pre=pre,
                    post=post,
                )
            self.assertIn("稍候", str(ctx.exception))
            self.assertIsNone(self.voyage_row("F-LOCKED"))
        finally:
            blocker.rollback()
            blocker.close()

        # 释放锁后同一操作可正常完成（提示重试是可行的）
        pre, post = reading(10.25, 5.75)
        res = core.create_voyage(
            self.conn,
            voyage_code="F-LOCKED",
            ship_name="并发测试船",
            operator="甲",
            remark="",
            pre=pre,
            post=post,
        )
        self.assertTrue(res["result"]["ok"])
        self.assertAlmostEqual(res["result"]["discharge"], 12240.0, places=6)

    # ------------------------------------------------------------------
    def _create_with(self, conn, code, pre, post, non_cargo=9350.0):
        pre_r, post_r = reading(pre, post, non_cargo)
        return core.create_voyage(
            conn,
            voyage_code=code,
            ship_name="并发测试船",
            operator="乙",
            remark="",
            pre=pre_r,
            post=post_r,
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
