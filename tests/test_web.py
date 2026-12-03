"""Web 路由测试：Flask test_client + 临时 SQLite，覆盖页面、上传、登记、交接、换表。"""
import io
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import core, create_app  # noqa: E402

SAMPLES = ROOT / "samples"


def sample_bytes(name: str) -> bytes:
    return (SAMPLES / name).read_bytes()


class WebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "web.db")
        self.app = create_app({"DB_PATH": self.db_path, "TESTING": True})
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def upload_table(self, version: str, sample: str = "table_v1_base.csv",
                     density: str = "1.025"):
        data = {
            "version_no": version,
            "density_cal": density,
            "note": "web 测试",
            "csv_file": (io.BytesIO(sample_bytes(sample)), sample),
        }
        return self.client.post(
            "/tables/upload", data=data, content_type="multipart/form-data",
            follow_redirects=True,
        )

    def api(self):
        resp = self.client.get("/api/state")
        self.assertEqual(resp.status_code, 200)
        return resp.get_json()

    def test_health_and_empty_pages(self):
        self.assertEqual(self.client.get("/healthz").get_json()["status"], "ok")
        for path in ["/", "/tables", "/switches", "/voyages", "/voyages/new",
                     "/handovers", "/lookup"]:
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, path)
            self.assertIn("码头水尺", resp.get_data(as_text=True))

    def test_upload_first_table_becomes_active(self):
        resp = self.upload_table("W1")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("W1", html)
        self.assertIn("23,700.00", html)  # 表内 d=10 行
        state = self.api()
        self.assertEqual(state["active_table"]["version_no"], "W1")
        self.assertIsNone(state["pending_event"])

    def test_voyage_calc_handover_and_locked_edit(self):
        self.upload_table("W1")
        # 登记 B-002 口径航次：V1 下卸货 12,240.00
        resp = self.client.post("/voyages/new", data={
            "voyage_code": "WEB-GOOD", "ship_name": "网页测试船", "operator": "测试员",
            "remark": "",
            "pre_draft": "10.25", "pre_density": "1.025", "pre_noncargo": "9350",
            "post_draft": "5.75", "post_density": "1.025", "post_noncargo": "9350",
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("WEB-GOOD", html)
        self.assertIn("12,240.00", html)

        state = self.api()
        vid = next(v["id"] for v in state["voyages"] if v["voyage_code"] == "WEB-GOOD")

        # 交接
        resp = self.client.post(f"/voyages/{vid}/handover", data={
            "operator": "交接员", "note": "web 交接",
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("交接快照", html)
        self.assertIn("W1", html)
        self.assertIn("12,240.00", html)

        state = self.api()
        h = state["handovers"][0]
        self.assertEqual(h["version_no"], "W1")
        self.assertAlmostEqual(h["discharge"], 12240.0, places=6)
        self.assertEqual(next(v for v in state["voyages"] if v["id"] == vid)["status"],
                         "handed_over")

        # 已交接航次禁止修改
        resp = self.client.post(f"/voyages/{vid}/update", data={
            "pre_draft": "10.0", "pre_density": "1.025", "pre_noncargo": "9350",
            "post_draft": "5.0", "post_density": "1.025", "post_noncargo": "9350",
        }, follow_redirects=True)
        self.assertIn("已交接，记录已锁定", resp.get_data(as_text=True))

        # 交接列表与筛选
        resp = self.client.get("/handovers?table_id=1")
        self.assertIn("WEB-GOOD", resp.get_data(as_text=True))

    def test_out_of_range_rejected_and_handover_blocked(self):
        self.upload_table("W1")
        resp = self.client.post("/voyages/new", data={
            "voyage_code": "WEB-OOR", "ship_name": "越界船", "operator": "测试员",
            "pre_draft": "13.2", "pre_density": "1.025", "pre_noncargo": "9500",
            "post_draft": "6.0", "post_density": "1.025", "post_noncargo": "9500",
        }, follow_redirects=True)
        html = resp.get_data(as_text=True)
        self.assertIn("拒算", html)
        self.assertIn("超出水尺表界", html)

        state = self.api()
        vid = next(v["id"] for v in state["voyages"] if v["voyage_code"] == "WEB-OOR")
        # 交接被拒（flash 错误，仍停留在详情页）
        resp = self.client.post(f"/voyages/{vid}/handover", data={"operator": "x"},
                                 follow_redirects=True)
        self.assertIn("不能交接", resp.get_data(as_text=True))
        self.assertEqual(self.api()["handovers"], [])

        # 单舷查数越界返回 400 与拒算文案
        resp = self.client.post("/lookup", data={
            "table_id": "1", "draft": "99", "density_meas": "1.025", "non_cargo": "0",
        })
        self.assertEqual(resp.status_code, 400)
        self.assertIn("超出水尺表界", resp.get_data(as_text=True))

        # 正常查数：d=10.25 → 24450
        resp = self.client.post("/lookup", data={
            "table_id": "1", "draft": "10.25", "density_meas": "1.025", "non_cargo": "0",
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIn("24,450.00", resp.get_data(as_text=True))

    def test_switch_success_batch_and_rollback(self):
        self.upload_table("W1", "table_v1_base.csv")

        # 先登记一趟未交接航次 O（W1 下 12240）
        self.client.post("/voyages/new", data={
            "voyage_code": "WEB-OPEN", "ship_name": "换表船", "operator": "甲",
            "pre_draft": "10.25", "pre_density": "1.025", "pre_noncargo": "9350",
            "post_draft": "5.75", "post_density": "1.025", "post_noncargo": "9350",
        })

        # 上传 V2 修订表 → 待生效
        resp = self.upload_table("W2", "table_v2_revised.csv")
        self.assertIn("待生效", resp.get_data(as_text=True))
        state = self.api()
        ev = state["pending_event"]["id"]

        # 生效：O 按 W2 重算为 12420
        resp = self.client.post(f"/switches/{ev}/effect", data={}, follow_redirects=True)
        html = resp.get_data(as_text=True)
        self.assertIn("换表成功", html)
        state = self.api()
        self.assertEqual(state["active_table"]["version_no"], "W2")
        o = next(v for v in state["voyages"] if v["voyage_code"] == "WEB-OPEN")
        self.assertAlmostEqual(o["discharge"], 12420.0, places=6)
        ev_row = next(e for e in state["switch_events"] if e["id"] == ev)
        self.assertEqual(ev_row["status"], "effective")
        self.assertEqual(ev_row["affected_count"], 1)

        # 再切回 V1 口径表（W3）成功
        self.upload_table("W3", "table_v1_base.csv")
        state = self.api()
        ev3 = state["pending_event"]["id"]
        self.client.post(f"/switches/{ev3}/effect", data={}, follow_redirects=True)
        state = self.api()
        self.assertEqual(state["active_table"]["version_no"], "W3")
        o = next(v for v in state["voyages"] if v["voyage_code"] == "WEB-OPEN")
        self.assertAlmostEqual(o["discharge"], 12240.0, places=6)

        # 登记 C（11.2/5.2，W3 下 16704）
        self.client.post("/voyages/new", data={
            "voyage_code": "WEB-C", "ship_name": "换表船", "operator": "甲",
            "pre_draft": "11.2", "pre_density": "1.025", "pre_noncargo": "9400",
            "post_draft": "5.2", "post_density": "1.025", "post_noncargo": "9400",
        })

        # 上传窄表 W4（界 4~11）并生效 → WEB-C 卸前 11.2 越界 → 自动退回
        self.upload_table("W4-BAD", "table_v3_narrow_bad.csv")
        state = self.api()
        ev4 = state["pending_event"]["id"]
        resp = self.client.post(f"/switches/{ev4}/effect", data={}, follow_redirects=True)
        html = resp.get_data(as_text=True)
        self.assertIn("换表已退回", html)
        self.assertIn("WEB-C", html)

        state = self.api()
        self.assertEqual(state["active_table"]["version_no"], "W3")  # 原表继续
        self.assertIsNone(state["pending_event"])
        ev4_row = next(e for e in state["switch_events"] if e["id"] == ev4)
        self.assertEqual(ev4_row["status"], "rolled_back")
        self.assertEqual(ev4_row["fail_voyage_code"], "WEB-C")
        w4 = next(t for t in state["tables"] if t["version_no"] == "W4-BAD")
        self.assertEqual(w4["status"], "rolled_back")
        # 航次数字保持 W3（= V1 表）口径：pre 11.2→27344、post 5.2→10880
        c = next(v for v in state["voyages"] if v["voyage_code"] == "WEB-C")
        self.assertAlmostEqual(c["discharge"], 16464.0, places=6)

    def test_cancel_pending_switch(self):
        self.upload_table("W1")
        self.upload_table("W2", "table_v2_revised.csv")
        state = self.api()
        ev = state["pending_event"]["id"]
        resp = self.client.post(f"/switches/{ev}/cancel", data={}, follow_redirects=True)
        self.assertIn("已撤回", resp.get_data(as_text=True))
        state = self.api()
        self.assertEqual(state["active_table"]["version_no"], "W1")
        self.assertIsNone(state["pending_event"])

    def test_duplicate_version_rejected(self):
        self.upload_table("W1")
        resp = self.upload_table("W1")
        # 重复版号：flash 错误后重定向回 /tables（follow 后页面含错误提示）
        self.assertIn("已存在", resp.get_data(as_text=True))

    # ------------------------------------------------------------------
    # 并发冲突：网页须如实反馈“未办理、可重试”，且数据零改动
    # ------------------------------------------------------------------
    def _hold_write_lock(self):
        """占住业务写锁，模拟另一位计量员正在提交换表/航次操作。"""
        entered = threading.Event()
        release = threading.Event()
        orig_timeout = core._WRITE_LOCK_TIMEOUT

        def holder():
            with core._WRITE_LOCK:
                entered.set()
                release.wait(timeout=10)

        t = threading.Thread(target=holder, daemon=True)
        t.start()
        self.assertTrue(entered.wait(timeout=5), "未能占住写锁")
        core._WRITE_LOCK_TIMEOUT = 0.2  # 测试里缩短等候，避免 5 秒空等
        self.addCleanup(setattr, core, "_WRITE_LOCK_TIMEOUT", orig_timeout)
        self.addCleanup(release.set)
        return release, t

    def test_conflict_on_register_reports_retry_and_saves_nothing(self):
        self.upload_table("W1")
        release, t = self._hold_write_lock()
        try:
            resp = self.client.post("/voyages/new", data={
                "voyage_code": "WEB-LOCKED", "ship_name": "并发船", "operator": "甲",
                "pre_draft": "10.25", "pre_density": "1.025", "pre_noncargo": "9350",
                "post_draft": "5.75", "post_density": "1.025", "post_noncargo": "9350",
            }, follow_redirects=True)
        finally:
            release.set()
            t.join(timeout=5)
        self.assertEqual(resp.status_code, 409)
        html = resp.get_data(as_text=True)
        self.assertIn("航次未登记", html)
        self.assertIn("稍后重新提交", html)
        self.assertEqual(self.api()["voyages"], [])

        # 冲突解除后可正常登记，提示的“稍后重试”真的可行
        resp = self.client.post("/voyages/new", data={
            "voyage_code": "WEB-LOCKED", "ship_name": "并发船", "operator": "甲",
            "pre_draft": "10.25", "pre_density": "1.025", "pre_noncargo": "9350",
            "post_draft": "5.75", "post_density": "1.025", "post_noncargo": "9350",
        }, follow_redirects=True)
        self.assertIn("WEB-LOCKED", resp.get_data(as_text=True))
        self.assertIn("12,240.00", resp.get_data(as_text=True))

    def test_conflict_on_update_and_handover_keep_saved_state(self):
        self.upload_table("W1")
        self.client.post("/voyages/new", data={
            "voyage_code": "WEB-GOOD", "ship_name": "并发船", "operator": "甲",
            "pre_draft": "10.25", "pre_density": "1.025", "pre_noncargo": "9350",
            "post_draft": "5.75", "post_density": "1.025", "post_noncargo": "9350",
        })
        state = self.api()
        vid = next(v["id"] for v in state["voyages"] if v["voyage_code"] == "WEB-GOOD")
        before = next(v for v in state["voyages"] if v["id"] == vid)

        release, t = self._hold_write_lock()
        try:
            resp = self.client.post(f"/voyages/{vid}/update", data={
                "pre_draft": "12.0", "pre_density": "1.025", "pre_noncargo": "9350",
                "post_draft": "5.0", "post_density": "1.025", "post_noncargo": "9350",
            }, follow_redirects=True)
        finally:
            release.set()
            t.join(timeout=5)
        html = resp.get_data(as_text=True)
        self.assertIn("修正未保存", html)
        self.assertIn("稍后重新提交", html)
        after = next(v for v in self.api()["voyages"] if v["id"] == vid)
        self.assertEqual(after["pre_draft"], before["pre_draft"])
        self.assertAlmostEqual(after["discharge"], before["discharge"], places=6)

        release, t = self._hold_write_lock()
        try:
            resp = self.client.post(f"/voyages/{vid}/handover",
                                    data={"operator": "乙"}, follow_redirects=True)
        finally:
            release.set()
            t.join(timeout=5)
        html = resp.get_data(as_text=True)
        self.assertIn("交接未办理", html)
        self.assertEqual(self.api()["handovers"], [])
        self.assertEqual(
            next(v for v in self.api()["voyages"] if v["id"] == vid)["status"], "open"
        )

    def test_conflict_on_switch_effect_keeps_pending_event(self):
        self.upload_table("W1")
        self.upload_table("W2", "table_v2_revised.csv")
        state = self.api()
        ev = state["pending_event"]["id"]

        release, t = self._hold_write_lock()
        try:
            resp = self.client.post(f"/switches/{ev}/effect", data={}, follow_redirects=True)
        finally:
            release.set()
            t.join(timeout=5)
        html = resp.get_data(as_text=True)
        self.assertIn("换表未办理", html)
        self.assertIn("稍后重新提交", html)
        state = self.api()
        self.assertEqual(state["active_table"]["version_no"], "W1")
        self.assertIsNotNone(state["pending_event"])
        self.assertEqual(
            next(e for e in state["switch_events"] if e["id"] == ev)["status"], "prepared"
        )

    def test_switch_effect_twice_is_reported_truthfully(self):
        self.upload_table("W1")
        self.upload_table("W2", "table_v2_revised.csv")
        ev = self.api()["pending_event"]["id"]
        resp = self.client.post(f"/switches/{ev}/effect", data={}, follow_redirects=True)
        self.assertIn("W2 已生效", resp.get_data(as_text=True))

        # 另一位计量员看到旧页面再次点击“生效”：不得重复生效，页面如实报“不能执行生效”
        resp = self.client.post(f"/switches/{ev}/effect", data={}, follow_redirects=True)
        html = resp.get_data(as_text=True)
        self.assertIn("换表生效中止", html)
        self.assertIn("不能执行生效", html)
        state = self.api()
        self.assertEqual(state["active_table"]["version_no"], "W2")
        self.assertEqual(
            next(e for e in state["switch_events"] if e["id"] == ev)["status"], "effective"
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
