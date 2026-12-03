#!/usr/bin/env python3
"""演示“换表”与“航次操作（登记/修正/交接）”同时提交。

仅用标准库，对运行中的网页并发发请求（线程 + barrier 尽量同时发出），随后用
/api/state 核对网页的真实办理结果与数据一致性：

1. 换表 + 同时登记：无论谁先提交——
   - 换表先办成：换表只覆盖提交时已保存的未交接航次，随后登记的航次按新表出数；
   - 登记先办成：该航次被纳入换表批量校验，换表成功时一起切到新表；
   - 此后所有未交接航次的“表版引用”必须与生效表一致，不允许有人按旧表出数。
2. 换表（窄表，必然有航次拒算）+ 同时登记/修正：
   - 换表整次退回，沿用原表；先提交的登记/修正原样保留，出数仍按原表。
3. 交接 + 同时换表：
   - 交接先办成：快照锁定交接时表版，换表不再改动该航次；
   - 换表先办成：交接快照即新表版；
   - 两种顺序下，航次当前表版、读数表版与交接快照表版必须一致。

用法（服务与样例库就绪后；demo.sh 会自动执行）：
    python scripts/concurrency_demo.py
    METRO_BASE_URL=http://127.0.0.1:8000 python scripts/concurrency_demo.py
"""
from __future__ import annotations

import http.cookiejar
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

BASE = os.environ.get("METRO_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
ROUNDS = int(os.environ.get("METRO_CONC_ROUNDS", "3"))

_passed = 0
_failed = 0
_failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global _passed, _failed
    if cond:
        _passed += 1
        print(f"  PASS  {name}")
    else:
        _failed += 1
        _failures.append(f"{name} :: {detail}")
        print(f"  FAIL  {name}  {detail}")


def make_client():
    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def request(opener, method, path, data=None, headers=None):
    req = urllib.request.Request(BASE + path, data=data, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        resp = opener.open(req, timeout=30)
        return resp.status, resp.read().decode("utf-8", errors="replace"), resp.geturl()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace"), exc.url or (
            BASE + path
        )


def post_form(opener, path, fields):
    data = urllib.parse.urlencode(fields).encode()
    return request(
        opener, "POST", path, data,
        {"Content-Type": "application/x-www-form-urlencoded"},
    )


def post_multipart(opener, path, fields, files):
    boundary = "----metroconc" + uuid.uuid4().hex
    buf = bytearray()
    for name, value in fields.items():
        buf += f"--{boundary}\r\n".encode()
        buf += f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        buf += f"{value}\r\n".encode()
    for name, (filename, content) in files.items():
        buf += f"--{boundary}\r\n".encode()
        buf += (f'Content-Disposition: form-data; name="{name}"; '
                f'filename="{filename}"\r\n').encode()
        buf += b"Content-Type: text/csv\r\n\r\n"
        buf += content
        buf += b"\r\n"
    buf += f"--{boundary}--\r\n".encode()
    return request(opener, "POST", path, bytes(buf),
                    {"Content-Type": f"multipart/form-data; boundary={boundary}"})


def state(opener) -> dict:
    st, body, _ = request(opener, "GET", "/api/state")
    if st != 200:
        raise SystemExit(f"/api/state 返回 {st}")
    return json.loads(body)


def csv_table(min_d: int, max_d: int, step: float, slope: float, base: float) -> bytes:
    lines = ["吃水(米),排水量(吨)"]
    d = float(min_d)
    while d <= max_d + 1e-9:
        lines.append(f"{d:g},{slope * d + base:g}")
        d += step
    return ("\n".join(lines) + "\n").encode()


def upload_table(opener, version: str, content: bytes) -> dict | None:
    st, html, _ = post_multipart(
        opener, "/tables/upload",
        {"version_no": version, "density_cal": "1.025", "note": "并发演示"},
        {"csv_file": (f"{version}.csv", content)},
    )
    if st != 200:
        return None
    return state(opener).get("pending_event")


def register(opener, code: str, pre_draft: float, post_draft: float,
             non_cargo: float = 8000.0):
    return post_form(opener, "/voyages/new", {
        "voyage_code": code, "ship_name": "并发演示船", "operator": "并发计量员",
        "remark": "与换表同时提交",
        "pre_draft": str(pre_draft), "pre_density": "1.025",
        "pre_noncargo": str(non_cargo),
        "post_draft": str(post_draft), "post_density": "1.025",
        "post_noncargo": str(non_cargo),
    })


def update(opener, voyage_id: int, pre_draft: float, post_draft: float,
           non_cargo: float = 8000.0):
    return post_form(opener, f"/voyages/{voyage_id}/update", {
        "pre_draft": str(pre_draft), "pre_density": "1.025",
        "pre_noncargo": str(non_cargo),
        "post_draft": str(post_draft), "post_density": "1.025",
        "post_noncargo": str(non_cargo),
    })


def handover(opener, voyage_id: int):
    return post_form(opener, f"/voyages/{voyage_id}/handover", {
        "operator": "并发交接员", "note": "与换表同时提交",
    })


def fire_together(jobs):
    """jobs: [(name, callable)]，用 barrier 尽量同一时刻发出，返回 [(name, status, body)]。"""
    barrier = threading.Barrier(len(jobs))
    out: dict[str, tuple[int, str]] = {}

    def run(name, fn):
        barrier.wait()
        out[name] = fn()

    threads = [threading.Thread(target=run, args=j, daemon=True) for j in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=40)
    return [(name, *out.get(name, (0, "超时未返回"))) for name, _ in jobs]


def fire_staggered(first, second, gap: float = 0.35):
    """先发 first，略等 gap 秒再发 second，用于稳定复现“某一方先提交”。

    这只是把网络/排队时序做出可重复的错峰，业务层仍按真实并发处理：
    先发的一方若尚未提交完，后发的一方会在写锁上等待。
    """
    out: dict[str, tuple[int, str]] = {}
    name1, fn1 = first
    name2, fn2 = second

    def run1():
        out[name1] = fn1()

    def run2():
        time.sleep(gap)
        out[name2] = fn2()

    t1 = threading.Thread(target=run1, daemon=True)
    t2 = threading.Thread(target=run2, daemon=True)
    t1.start()
    t2.start()
    t1.join(timeout=40)
    t2.join(timeout=40)
    return [(name1, *out.get(name1, (0, "超时未返回"))),
            (name2, *out.get(name2, (0, "超时未返回")))]


def find(state_d: dict, code: str) -> dict | None:
    return next((v for v in state_d["voyages"] if v["voyage_code"] == code), None)


def verify_open_consistency(s: dict, label: str) -> None:
    """所有未交接航次的表版引用必须等于当前生效表。"""
    active = s["active_table"]
    check(f"{label}：存在生效表", active is not None, "active=None")
    if not active:
        return
    open_v = [v for v in s["voyages"] if v["status"] == "open"]
    bad = [(v["voyage_code"], v["table_version_no"]) for v in open_v
           if v["table_id"] != active["id"]]
    check(
        f"{label}：{len(open_v)} 个未交接航次全部指向生效表 {active['version_no']}",
        not bad, f"仍按旧表的航次：{bad}",
    )
    check(f"{label}：无残留待生效换表", s["pending_event"] is None,
          str(s["pending_event"]))


def scenario_switch_and_register(base_ts: str, switch_first: bool) -> None:
    opener = make_client()
    s = state(opener)
    if not s["active_table"]:
        raise SystemExit("请先播种样例（scripts/seed_demo.py --reset）")
    old_version = s["active_table"]["version_no"]

    # 新表覆盖演示吃水（1~16 m），能成功换表
    version = f"CONC-WIDE-{base_ts}"
    pend = upload_table(opener, version,
                        csv_table(1, 16, 0.5, 3300.0, 2200.0))
    check(f"（{version}）已建立待生效换表", pend is not None, "未取得 pending_event")
    if pend is None:
        return
    event_id = pend["id"]

    code = f"CONC-REG-{base_ts}"
    do_switch = ("换表生效", lambda: post_form(opener, f"/switches/{event_id}/effect", {})[:2])
    do_register = ("登记航次", lambda: register(opener, code, 10.25, 5.75)[:2])
    results = fire_staggered(do_switch if switch_first else do_register,
                             do_register if switch_first else do_switch)
    for name, st, body in results:
        check(f"“{name}”请求得到页面反馈（{st}）", st == 200 and ("alert" in body or "换表" in body),
              f"status={st}")

    s = state(opener)
    ev = next(e for e in s["switch_events"] if e["id"] == event_id)
    new_v = find(s, code)
    check(f"并发登记航次 {code} 已保存", new_v is not None, f"status={ev['status']}")
    if new_v is None:
        return

    if ev["status"] == "effective":
        order = "换表先提交"
        check("换表成功：页面记录“全部未交接航次校验通过”",
              "全部未交接航次校验通过" in (ev["reason"] or ""), str(ev["reason"]))
        check(f"随后/同时登记的 {code} 已按新表出数（宽表应为 14,850.00）",
              new_v["table_version_no"] == version and new_v["calc_ok"]
              and abs(float(new_v["discharge"]) - 14850.0) < 1e-6,
              f"{new_v['table_version_no']} {new_v.get('discharge')}")
        changed = {c["voyage_code"] for c in
                   (json.loads(ev["detail_json"] or "{}").get("changes") or [])}
        if code in changed:
            order = "登记先提交（被纳入本次换表重算）"
        check(f"换表重算明细与影响趟数一致（{ev['affected_count']} 趟）",
              ev["affected_count"] == len(changed),
              f"affected={ev['affected_count']} changes={len(changed)}")
    else:
        order = "换表被退回"
        check(f"换表未办成时状态为 rolled_back（实际 {ev['status']}）",
              ev["status"] == "rolled_back", ev["status"])
        check("退回时生效表仍是原表", s["active_table"]["version_no"] == old_version,
              s["active_table"]["version_no"])

    check(f"{order}：并发登记的原读数与出数已保存（两舷表版一致）",
          new_v["pre_status"] == "ok" and new_v["post_status"] == "ok"
          and new_v["pre_table_id"] == new_v["post_table_id"] == new_v["table_id"],
          f"{new_v['pre_status']}/{new_v['post_status']} "
          f"pre={new_v.get('pre_table_id')} post={new_v.get('post_table_id')} "
          f"voyage={new_v.get('table_id')}")
    verify_open_consistency(s, f"换表+登记（{order}）")
    print(f"    ↳ 观察到的提交顺序：{order}；生效表 {s['active_table']['version_no']}")


def scenario_rollback_preserves_update(base_ts: str) -> None:
    opener = make_client()
    s = state(opener)
    active = s["active_table"]
    if active is None:
        raise SystemExit("缺少生效表")
    old_version = active["version_no"]

    # 先登记一趟未交接航次，用于“同时修正”；吃水 11.2 m 会被窄表拒算
    code = f"CONC-OOR-{base_ts}"
    register(opener, code, 11.2, 5.2)
    v = find(state(opener), code)
    check(f"换表前 {code} 按原表可算", v is not None and v["calc_ok"],
          f"{v and v.get('discharge')}")
    if v is None:
        return
    before_table_id = v["table_id"]

    version = f"CONC-NARROW-{base_ts}"
    pend = upload_table(opener, version, csv_table(4, 11, 1, 3000.0, 3000.0))
    check("（窄表）已建立待生效换表", pend is not None, "未取得 pending_event")
    if pend is None:
        return
    event_id = pend["id"]

    def change_draft():
        # 同时把吃水改成 11.5 m：若换表先提交，校验读到的就是这条已保存的新读数；
        # 若修正先提交，换表随后读到的同一条新读数同样会拒算。
        return update(opener, v["id"], 11.5, 5.2)[:2]

    b_code = f"CONC-OOR-B-{base_ts}"
    register(opener, b_code, 11.2, 5.2)

    results = fire_together([
        ("换表生效", lambda: post_form(opener, f"/switches/{event_id}/effect", {})[:2]),
        ("修正读数", change_draft),
    ])
    for name, st, body in results:
        check(f"“{name}”请求得到页面反馈（{st}）", st == 200,
              f"status={st}")

    s = state(opener)
    ev = next(e for e in s["switch_events"] if e["id"] == event_id)
    check("窄表因未交接航次拒算而整次退回", ev["status"] == "rolled_back", ev["status"])
    check(f"退回后沿用原表 {old_version}", s["active_table"]["version_no"] == old_version,
          s["active_table"]["version_no"])
    check("换表事件写明阻断航次与原因",
          bool(ev["fail_voyage_code"]) and "超出水尺表界" in (ev["fail_message"] or ""),
          f"{ev['fail_voyage_code']} / {ev['fail_message']}")
    after = find(s, code)
    b_after = find(s, b_code)
    check("同时提交的修正已保存（读数未丢、已按原表重出数）",
          after is not None and after["pre_draft"] == 11.5
          and after["table_id"] == before_table_id
          and after["pre_table_id"] == after["post_table_id"] == before_table_id,
          f"{after and (after.get('pre_draft'), after.get('table_version_no'))}")
    check("修正后的航次按原表出数（吃水 11.5 仍在原表界内）",
          after is not None and after["calc_ok"] and after["discharge"] is not None,
          f"{after and after.get('discharge')}")
    check(f"未修正的航次 {b_code} 同样按原表保留",
          b_after is not None and b_after["table_id"] == before_table_id,
          f"{b_after and b_after.get('table_version_no')}")
    # 只有当被修正的航次本身成为阻断原因时，才能断言换表看到的是“已保存的修正读数”。
    if ev["fail_voyage_code"] == code:
        check("换表校验看到的是已保存的修正读数（阻断原因为 11.5 m 越界）",
              "11.50" in (ev["fail_message"] or ""), ev["fail_message"])
    verify_open_consistency(s, "换表退回+修正")


def scenario_handover_and_switch(base_ts: str, handover_first: bool) -> None:
    opener = make_client()
    s = state(opener)
    if s["active_table"] is None:
        raise SystemExit("缺少生效表")
    code = f"CONC-HAND-{base_ts}"
    register(opener, code, 9.0, 4.0)
    v = find(state(opener), code)
    check(f"交接前 {code} 可算", v is not None and v["calc_ok"], f"{v and v.get('discharge')}")
    if v is None:
        return

    version = f"CONC-HANDSW-{base_ts}"
    pend = upload_table(opener, version, csv_table(1, 16, 0.5, 3500.0, 1800.0))
    check("（交接场景）已建立待生效换表", pend is not None, "未取得 pending_event")
    if pend is None:
        return
    event_id = pend["id"]

    do_switch = ("换表生效", lambda: post_form(opener, f"/switches/{event_id}/effect", {})[:2])
    do_handover = ("办理交接", lambda: handover(opener, v["id"])[:2])
    results = fire_staggered(do_handover if handover_first else do_switch,
                             do_switch if handover_first else do_handover)
    for name, st, body in results:
        check(f"“{name}”请求得到页面反馈（{st}）", st == 200, f"status={st}")

    s = state(opener)
    ev = next(e for e in s["switch_events"] if e["id"] == event_id)
    voyage = find(s, code)
    h = next((h for h in s["handovers"] if h["voyage_code"] == code), None)
    check("交接已办成并生成快照", h is not None and voyage is not None,
          f"handover={h and h['id']}")
    if h is None or voyage is None:
        return
    check("航次状态为已交接", voyage["status"] == "handed_over", voyage["status"])
    check("航次当前表版与交接快照表版一致",
          voyage["table_version_no"] == h["version_no"],
          f"voyage={voyage['table_version_no']} snapshot={h['version_no']}")
    snap_table_id = next(t["id"] for t in s["tables"] if t["version_no"] == h["version_no"])
    check("航次详情两舷读数表版与交接快照表版一致",
          voyage["pre_table_id"] == voyage["post_table_id"] == h["table_id"] == snap_table_id,
          f"pre={voyage.get('pre_table_id')} post={voyage.get('post_table_id')} "
          f"snapshot={h['table_id']}")
    check("交接卸货量与航次当前出数一致",
          voyage["calc_ok"] and abs(float(voyage["discharge"]) - float(h["discharge"])) < 1e-6,
          f"{voyage['discharge']} vs {h['discharge']}")
    changed = {c["voyage_code"] for c in
               (json.loads(ev["detail_json"] or "{}").get("changes") or [])}
    check("换表提交时该航次在重算明细中 ⇔ 交接快照为新表版",
          (code in changed) == (h["version_no"] == version),
          f"in_changes={code in changed} snapshot={h['version_no']} event={ev['status']}")
    if code in changed:
        order = "换表先提交（该航次按新表重算后再交接）"
        check("换表先提交：交接快照即为新表版", h["version_no"] == version, h["version_no"])
    else:
        order = "交接先提交（换表提交时该航次已锁定，不再纳入重算）"
        check("交接先提交：快照锁定交接时表版，换表未改动该航次",
              h["version_no"] != version, h["version_no"])
    print(f"    ↳ 观察到的提交顺序：{order}；换表事件状态 {ev['status']}")
    verify_open_consistency(s, "交接+换表")


def main() -> int:
    base_ts = time.strftime("%m%d%H%M%S")
    print(f"== 目标 {BASE}，时间戳 {base_ts}，每个场景 {ROUNDS} 轮")
    st, _, _ = request(make_client(), "GET", "/healthz")
    if st != 200:
        print(f"[中止] /healthz 返回 {st}，请先启动服务")
        return 2
    s = state(make_client())
    if s["active_table"] is None:
        print("[中止] 暂无生效表，请先运行 scripts/seed_demo.py --reset")
        return 2
    if s["pending_event"] is not None:
        print("[提示] 当前已有待生效换表，演示会先撤回它")
        post_form(make_client(), f"/switches/{s['pending_event']['id']}/cancel", {})

    for i in range(1, ROUNDS + 1):
        kind = i % 2
        if kind == 1:
            print(f"\n--- 场景 A·换表先发、登记紧随其后（第 {i} 轮，错峰）")
            scenario_switch_and_register(f"{base_ts}{i}A", switch_first=True)
        else:
            print(f"\n--- 场景 A·登记先发、换表紧随其后（第 {i} 轮，错峰）")
            scenario_switch_and_register(f"{base_ts}{i}A", switch_first=False)
        print(f"\n--- 场景 B·换表退回与修正同时提交（第 {i} 轮，同时发出）")
        scenario_rollback_preserves_update(f"{base_ts}{i}B")
        if kind == 1:
            print(f"\n--- 场景 C·交接先发、换表紧随其后（第 {i} 轮，错峰）")
            scenario_handover_and_switch(f"{base_ts}{i}C", handover_first=True)
        else:
            print(f"\n--- 场景 C·换表先发、交接紧随其后（第 {i} 轮，错峰）")
            scenario_handover_and_switch(f"{base_ts}{i}C", handover_first=False)

    print(f"\n== 结果：{_passed} 通过，{_failed} 失败")
    if _failures:
        print("失败项：")
        for f in _failures:
            print("  -", f)
        return 1
    print("并发提交演示全部通过 ✅（每次观察到的先后顺序均为合法结果，数据一致性断言均成立）")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except urllib.error.URLError as exc:
        print(f"[连接失败] 无法连接 {BASE}：{exc}\n请先启动服务。")
        raise SystemExit(2)
