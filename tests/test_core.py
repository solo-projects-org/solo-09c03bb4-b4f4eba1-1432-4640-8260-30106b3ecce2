"""核心领域逻辑测试：CSV 解析、插值、密度换算、换表批处理与交接。"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import core  # noqa: E402
from app.db import connect, init_db  # noqa: E402

SAMPLES = ROOT / "samples"


def read_sample(name: str) -> bytes:
    return (SAMPLES / name).read_bytes()


class CoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "test.db"
        init_db(str(self.db))
        self.conn = connect(str(self.db))

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    # ---------- CSV 解析 ----------
    def test_parse_sample_tables(self):
        v1 = core.parse_table_csv(read_sample("table_v1_base.csv"), "v1.csv")
        self.assertEqual(len(v1), 21)
        self.assertEqual((v1[0][0], v1[-1][0]), (2.0, 12.0))
        self.assertEqual(v1[0], (2.0, 3800.0))
        self.assertEqual(v1[-1], (12.0, 29860.0))

        v2 = core.parse_table_csv(read_sample("table_v2_revised.csv"))
        self.assertEqual(len(v2), 21)
        self.assertAlmostEqual(v2[8][1], 12960.0)  # d=6.0

        bad = core.parse_table_csv(read_sample("table_v3_narrow_bad.csv"))
        self.assertEqual((bad[0][0], bad[-1][0]), (4.0, 11.0))
        self.assertEqual(len(bad), 8)

    def test_parse_english_and_gbk_header(self):
        text = "Draft (m),Displacement (t)\n1.0,1000\n2.0,2000\n"
        rows = core.parse_table_csv(text)
        self.assertEqual(rows, [(1.0, 1000.0), (2.0, 2000.0)])

        gbk_csv = "吃水(米),排水量(吨)\n1.0,1000\n2.0,2000\n".encode("gbk")
        rows2 = core.parse_table_csv(gbk_csv, "gbk.csv")
        self.assertEqual(rows2, [(1.0, 1000.0), (2.0, 2000.0)])

        with self.assertRaises(core.CsvParseError):
            core.parse_table_csv("foo,bar\n1,2\n", "no-header.csv")
        with self.assertRaises(core.CsvParseError):
            core.parse_table_csv("吃水,排水量\n1,abc\n2,2000\n", "bad.csv")
        with self.assertRaises(core.CsvParseError):
            core.parse_table_csv("吃水,排水量\n1,1000\n", "one-row.csv")

    # ---------- 插值与边界 ----------
    def test_interpolation_exact_midpoint_and_bounds(self):
        rows = core.parse_table_csv(read_sample("table_v1_base.csv"))
        self.assertAlmostEqual(core.interpolate_displacement(rows, 11.5), 28280.0)
        # 10.0=23700, 10.5=25200 → 10.25 中点 24450
        self.assertAlmostEqual(core.interpolate_displacement(rows, 10.25), 24450.0)
        # 端点包含
        self.assertAlmostEqual(core.interpolate_displacement(rows, 2.0), 3800.0)
        self.assertAlmostEqual(core.interpolate_displacement(rows, 12.0), 29860.0)
        # 越界拒算（不 extrapolate）
        with self.assertRaises(core.DraftOutOfRange):
            core.interpolate_displacement(rows, 12.001)
        with self.assertRaises(core.DraftOutOfRange):
            core.interpolate_displacement(rows, 1.999)

    def test_density_ratio_and_non_cargo(self):
        rows = [(0.0, 1000.0), (10.0, 2000.0)]  # d=5 → D0=1500
        calc = core.compute_reading(rows, 1.025, 5.0, 1.025, 100.0)
        self.assertAlmostEqual(calc["disp_table"], 1500.0)
        self.assertAlmostEqual(calc["disp_corrected"], 1500.0)
        self.assertAlmostEqual(calc["cargo_weight"], 1400.0)

        calc2 = core.compute_reading(rows, 1.025, 5.0, 1.020, 0.0)
        self.assertAlmostEqual(calc2["ratio"], 1.020 / 1.025, places=9)
        self.assertAlmostEqual(calc2["disp_corrected"], 1500 * 1.020 / 1.025, places=6)

        with self.assertRaises(core.CalcError):
            core.compute_reading(rows, 1.025, 5.0, 0.0, 0.0)
        with self.assertRaises(core.DraftOutOfRange):
            core.compute_reading(rows, 1.025, 11.0, 1.025, 0.0)

    # ---------- 完整工作流 ----------
    def test_full_workflow_handover_switch_rollback(self):
        # 首表生效
        r1 = core.create_table_version(
            self.conn, version_no="V1", filename="v1.csv", density_cal=1.025,
            note="", rows=core.parse_table_csv(read_sample("table_v1_base.csv")),
            raw=read_sample("table_v1_base.csv"),
        )
        self.assertTrue(r1["activated"])
        self.assertEqual(core.active_table(self.conn)["version_no"], "V1")
        v1_id = r1["table"]["id"]

        # 航次 A：V1 下交接（DEMO-001 口径）
        a = core.create_voyage(
            self.conn, voyage_code="A-001", ship_name="测试轮", operator="甲", remark="",
            pre={"draft": 11.5, "density_meas": 1.025, "non_cargo": 9200.0},
            post={"draft": 6.5, "density_meas": 1.020, "non_cargo": 9200.0},
        )
        self.assertTrue(a["result"]["ok"], a["result"]["errors"])
        h = core.handover_voyage(self.conn, a["voyage"]["id"], "乙", "交接A")
        self.assertEqual(h["version_no"], "V1")
        self.assertAlmostEqual(h["discharge"], 14268.6829268, places=2)
        with self.assertRaises(core.WorkflowError):  # 不能重复交接
            core.handover_voyage(self.conn, a["voyage"]["id"], "乙", "")

        # 准备 V2：不生效
        r2 = core.create_table_version(
            self.conn, version_no="V2", filename="v2.csv", density_cal=1.025,
            note="", rows=core.parse_table_csv(read_sample("table_v2_revised.csv")),
            raw=read_sample("table_v2_revised.csv"),
        )
        self.assertFalse(r2["activated"])
        ev2 = r2["event"]["id"]
        self.assertEqual(core.active_table(self.conn)["version_no"], "V1")
        self.assertIsNotNone(core.pending_event(self.conn))

        # 准备期间登记 B：按 V1 出 12240
        b = core.create_voyage(
            self.conn, voyage_code="B-002", ship_name="测试轮", operator="甲", remark="",
            pre={"draft": 10.25, "density_meas": 1.025, "non_cargo": 9350.0},
            post={"draft": 5.75, "density_meas": 1.025, "non_cargo": 9350.0},
        )
        self.assertAlmostEqual(b["result"]["discharge"], 12240.0, places=6)

        # V2 生效：B 重算为 12420；A 已交接不变
        eff = core.effect_switch(self.conn, ev2)
        self.assertTrue(eff["ok"], eff)
        self.assertEqual(eff["affected"], 1)  # 只有 B 未交接
        cb = next(c for c in eff["changes"] if c["voyage_code"] == "B-002")
        self.assertAlmostEqual(cb["old_discharge"], 12240.0, places=6)
        self.assertAlmostEqual(cb["new_discharge"], 12420.0, places=6)
        self.assertEqual(core.active_table(self.conn)["version_no"], "V2")
        h2 = core.get_handover(self.conn, h["id"])
        self.assertEqual(h2["version_no"], "V1")
        self.assertAlmostEqual(h2["discharge"], h["discharge"], places=9)

        # 准备窄表 V3 + 航次 C（V2 下可算 16704；V3 下卸前 11.2 越界）
        r3 = core.create_table_version(
            self.conn, version_no="V3-NARROW", filename="v3.csv", density_cal=1.025,
            note="", rows=core.parse_table_csv(read_sample("table_v3_narrow_bad.csv")),
        )
        ev3 = r3["event"]["id"]
        c = core.create_voyage(
            self.conn, voyage_code="C-003", ship_name="测试轮", operator="甲", remark="",
            pre={"draft": 11.2, "density_meas": 1.025, "non_cargo": 9400.0},
            post={"draft": 5.2, "density_meas": 1.025, "non_cargo": 9400.0},
        )
        self.assertAlmostEqual(c["result"]["discharge"], 16704.0, places=6)

        rb = core.effect_switch(self.conn, ev3)
        self.assertFalse(rb["ok"])
        self.assertEqual(rb["fail_voyage_code"], "C-003")
        self.assertIn("超出水尺表界", rb["fail_message"])
        # 退回后仍用 V2，V3 作废，C 的数字不动
        self.assertEqual(core.active_table(self.conn)["version_no"], "V2")
        t3 = core.get_table(self.conn, r3["table"]["id"])
        self.assertEqual(t3["status"], "rolled_back")
        c_after = core.get_voyage(self.conn, c["voyage"]["id"])
        self.assertEqual(c_after["table_id"], r2["table"]["id"])

        # 人工撤回另一个待生效准备
        r4 = core.create_table_version(
            self.conn, version_no="V4-CANCEL", filename="v2.csv", density_cal=1.025,
            note="", rows=core.parse_table_csv(read_sample("table_v2_revised.csv")),
        )
        core.cancel_switch(self.conn, r4["event"]["id"])
        self.assertEqual(core.get_table(self.conn, r4["table"]["id"])["status"], "discarded")
        self.assertEqual(core.active_table(self.conn)["version_no"], "V2")

        # 重复版号被拒
        with self.assertRaises(core.WorkflowError):
            core.create_table_version(
                self.conn, version_no="V2", filename="x.csv", density_cal=1.025,
                note="", rows=[(1.0, 1.0), (2.0, 2.0)])

    def test_out_of_range_voyage_blocks_handover_and_switch(self):
        core.create_table_version(
            self.conn, version_no="V1", filename="v1.csv", density_cal=1.025, note="",
            rows=core.parse_table_csv(read_sample("table_v1_base.csv")),
        )
        bad = core.create_voyage(
            self.conn, voyage_code="D-BAD", ship_name="测试轮", operator="甲", remark="",
            pre={"draft": 13.2, "density_meas": 1.025, "non_cargo": 9500.0},
            post={"draft": 6.0, "density_meas": 1.025, "non_cargo": 9500.0},
        )
        self.assertFalse(bad["result"]["ok"])
        self.assertIn("超出水尺表界", bad["result"]["errors"][0])
        readings = core.get_readings(self.conn, bad["voyage"]["id"])
        self.assertEqual(readings["pre"]["calc_status"], "out_of_range")
        with self.assertRaises(core.WorkflowError):
            core.handover_voyage(self.conn, bad["voyage"]["id"], "乙", "")

        # 换一张范围同样不覆盖 13.2 的表，生效时被 D-BAD 阻断并退回
        r = core.create_table_version(
            self.conn, version_no="V5", filename="v1.csv", density_cal=1.025, note="",
            rows=core.parse_table_csv(read_sample("table_v1_base.csv")),
        )
        res = core.effect_switch(self.conn, r["event"]["id"])
        self.assertFalse(res["ok"])
        self.assertEqual(res["fail_voyage_code"], "D-BAD")
        self.assertEqual(core.active_table(self.conn)["version_no"], "V1")

    def test_handover_during_pending_uses_old_table(self):
        """准备换表期间办理交接，必须按当时生效的原表出数并固化原表版号。"""
        r1 = core.create_table_version(
            self.conn, version_no="V1", filename="v1.csv", density_cal=1.025, note="",
            rows=core.parse_table_csv(read_sample("table_v1_base.csv")),
        )
        x = core.create_voyage(
            self.conn, voyage_code="X-HAND", ship_name="交接期间船", operator="甲", remark="",
            pre={"draft": 9.0, "density_meas": 1.025, "non_cargo": 7000.0},
            post={"draft": 4.0, "density_meas": 1.025, "non_cargo": 7000.0},
        )
        # 上传 V2 进入待生效
        core.create_table_version(
            self.conn, version_no="V2", filename="v2.csv", density_cal=1.025, note="",
            rows=core.parse_table_csv(read_sample("table_v2_revised.csv")),
        )
        self.assertEqual(core.active_table(self.conn)["version_no"], "V1")
        h = core.handover_voyage(self.conn, x["voyage"]["id"], "乙", "准备期间交接")
        self.assertEqual(h["version_no"], "V1")
        # V1：d9=20800、d4=8100；卸货=(20800-7000)-(8100-7000)=12700
        self.assertAlmostEqual(h["discharge"], 12700.0, places=6)
        self.assertEqual(core.active_table(self.conn)["version_no"], "V1")

    def test_lookup_and_state(self):
        core.create_table_version(
            self.conn, version_no="V1", filename="v1.csv", density_cal=1.025, note="",
            rows=core.parse_table_csv(read_sample("table_v1_base.csv")),
        )
        out = core.lookup_reading(self.conn, None, 10.25, 1.025, 0.0)
        self.assertTrue(out["ok"])
        self.assertAlmostEqual(out["disp_table"], 24450.0)
        bad = core.lookup_reading(self.conn, None, 99.0, 1.025, 0.0)
        self.assertFalse(bad["ok"])
        self.assertIn("超出水尺表界", bad["error"])
        state = core.api_state(self.conn)
        self.assertEqual(state["active_table"]["version_no"], "V1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
