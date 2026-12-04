"""六个修复点的端到端行为回归测试。

仓库自带的 tests/test_danmaku.py 只断言 15 个入口 ``fn(1)`` 返回非 None；
本文件按题目描述的故障场景逐一构造复现，验证修复后的**真实主路径**行为：
所有断言都驱动 mobile.danmaku 的 DanmakuEngine 流水线，而不是只检查报告字段。
"""

import pytest

import mobile.danmaku as mod
from mobile.danmaku import (
    DanmakuEngine,
    build_danmaku,
    build_plan,
    dmk_backlog_drop,
    dmk_frame_budget,
    dmk_lane_release,
    dmk_msg_dedupe,
    dmk_play_clock,
    dmk_toggle_resume,
    dedupe_messages,
    derive_seed,
    load_danmaku,
    metrics_danmaku,
    overlap_pairs,
    render_danmaku,
    run_frames,
    run_script,
    validate_danmaku,
    validate_engine,
    canonical_script,
    state_fingerprint,
)


# ---------------------------------------------------------------------------
# 0. 15 个入口的契约与报告形态
# ---------------------------------------------------------------------------

ENTRY_NAMES = [
    "dmk_play_clock", "dmk_backlog_drop", "dmk_lane_release", "dmk_msg_dedupe",
    "dmk_toggle_resume", "dmk_frame_budget",
    "load_danmaku", "build_danmaku", "render_danmaku", "validate_danmaku",
    "metrics_danmaku", "audit_danmaku", "fallback_danmaku",
    "determinism_danmaku", "replay_danmaku",
]


@pytest.mark.parametrize("name", ENTRY_NAMES)
def test_all_entries_callable_with_seed_one(name):
    result = getattr(mod, name)(1)
    assert result is not None


def test_six_scenario_reports_all_ok():
    reports = {
        "play_clock": dmk_play_clock(1),
        "backlog_drop": dmk_backlog_drop(1),
        "lane_release": dmk_lane_release(1),
        "msg_dedupe": dmk_msg_dedupe(1),
        "toggle_resume": dmk_toggle_resume(1),
        "frame_budget": dmk_frame_budget(1),
    }
    for name, report in reports.items():
        assert report["ok"] is True, (name, report.get("error"), report.get("checks"))
        assert report["scenario"] == f"dmk_{name}"


def test_audit_reports_all_requirements_met():
    audit = mod.audit_danmaku(1)
    assert audit["all_ok"] is True, audit["checks"]
    assert all(audit["generic_entries_ok"].values())


# ---------------------------------------------------------------------------
# 修复 1：动画按播放时钟
# ---------------------------------------------------------------------------

def _clock_engine():
    eng = DanmakuEngine({"seed": 11, "lane_count": 6, "frame_budget": 64})
    for i in range(8):
        eng.receive({"id": f"c-{i}", "text": f"时钟弹幕{i}", "width": 100.0 + i * 10},
                    recv_wall=0.0)
    eng.drain_backlog()
    run_frames(eng, 2.0)
    return eng


def test_pause_freezes_all_positions_exactly():
    eng = _clock_engine()
    before = mod.position_map(eng)
    play_before = eng.clock.play_time

    eng.clock.pause()
    run_frames(eng, 10.0)  # 暂停期间 600 帧，墙钟走 10s

    assert eng.clock.play_time == play_before          # 播放时钟一点没动
    during = mod.position_map(eng)
    for kid, x in before.items():
        assert during[kid] == x                         # 位置逐位冻结


def test_resume_moves_exactly_by_play_clock():
    eng = _clock_engine()
    eng.clock.pause()
    run_frames(eng, 2.0)
    frozen = mod.position_map(eng)
    t_frozen = eng.clock.play_time

    eng.clock.resume()
    run_frames(eng, 1.0)

    dt_play = eng.clock.play_time - t_frozen
    assert dt_play == pytest.approx(1.0, abs=1e-9)
    after = mod.position_map(eng)
    speed = eng.config["speed"]
    for kid, x in frozen.items():
        assert after[kid] == pytest.approx(x - speed * dt_play, abs=1e-9)


def test_play_clock_scenario_detects_legacy_failure():
    r = dmk_play_clock(1)
    assert r["frozen_exact"] is True
    assert r["max_position_drift_while_paused_px"] == 0.0
    assert r["resume_matches_clock"] is True
    # 对照的旧墙钟方案在 10s 暂停里 8 条全部飘完。
    assert r["legacy"]["exited_during_pause"] == 8


# ---------------------------------------------------------------------------
# 修复 2：积压按时间丢弃
# ---------------------------------------------------------------------------

def test_background_backlog_dropped_by_age():
    eng = DanmakuEngine({"seed": 21, "lane_count": 6, "frame_budget": 8,
                         "max_backlog_age": 3.0})
    eng.enter_background()
    n, span = 300, 30.0
    for i in range(n):
        eng.receive({"id": f"b-{i:04d}", "text": f"积压{i}", "width": mod.sample_width(i)},
                    recv_wall=span * i / n)
    resumed = eng.resume_foreground(elapsed_wall=span)
    drain = resumed["drain"]

    assert drain["dropped_by_age"] == 270
    assert drain["queued_fresh"] == 30
    assert drain["oldest_admitted_age_s"] <= 3.0 + 1e-9

    first = eng.render_frame(1 / 60)
    assert first["spawned_this_frame"] <= 8          # 恢复首帧不爆发
    assert first["active"] <= 8

    # 后续帧把 30 条新鲜尾部全部调度完，且无重叠。
    for _ in range(900):
        eng.render_frame(1 / 60)
        if eng.pending == []:
            break
    assert eng.pending == []
    assert eng.counters["bullets_mounted"] == 30
    assert overlap_pairs(eng) == []
    assert validate_engine(eng)["ok"]


def test_backlog_scenario_report():
    r = dmk_backlog_drop(1)
    assert r["ok"] is True
    assert r["dropped_by_age"] >= 240
    assert 0 < r["admitted_fresh"] <= 60
    assert r["flood_prevented"] is True
    assert r["first_frame_mounted"] <= r["first_frame"]["mount_budget"]
    assert r["legacy"]["frame1_nodes"] == 300


# ---------------------------------------------------------------------------
# 修复 3：轨道按占宽释放
# ---------------------------------------------------------------------------

def test_single_lane_release_follows_occupied_width():
    # 长弹幕（宽 480）占住入口：后继等待 (480+14)/120 ≈ 4.117s，
    # 而不是旧逻辑的整屏离开 (720+480)/120 = 10s。
    probe_long = mod._single_lane_release_probe(480.0, 60.0, "t-long", 31)
    assert probe_long["blocked_at_t0"] is True
    assert probe_long["matches_formula"] is True
    assert probe_long["observed_wait_s"] == pytest.approx(494 / 120, abs=1 / 60 + 1e-9)
    assert probe_long["formula_release_s"] < probe_long["full_exit_legacy_s"]

    probe_short = mod._single_lane_release_probe(60.0, 120.0, "t-short", 32)
    assert probe_short["matches_formula"] is True
    assert probe_short["formula_release_s"] == pytest.approx(74 / 120, abs=1e-4)
    assert probe_short["formula_release_s"] < probe_long["formula_release_s"]


def test_width_aware_burst_has_no_overlap_and_beats_fixed_rows():
    r = dmk_lane_release(1)
    assert r["ok"] is True
    burst = r["burst_real"]
    legacy = r["legacy_burst"]
    assert burst["all_admitted"] is True
    assert burst["overlap_pairs"] == 0
    assert burst["max_queue_wait_s"] < legacy["max_wait_s"]
    assert r["burst_no_overlap"] is True
    assert r["lane_released_by_width"] is True


def test_lane_dispatch_never_overlaps_on_custom_burst():
    eng = DanmakuEngine({"seed": 33, "lane_count": 3, "frame_budget": 64,
                         "max_backlog_age": 10000.0})
    widths = [480.0 if i % 2 == 0 else 60.0 for i in range(18)]
    for i, w in enumerate(widths):
        eng.receive({"id": f"l-{i}", "text": f"l{i}", "width": w}, recv_wall=0.0)
    eng.drain_backlog()
    for _ in range(2000):
        eng.render_frame(1 / 60)
        if eng.counters["bullets_mounted"] == len(widths):
            break
    assert eng.counters["bullets_mounted"] == len(widths)
    assert overlap_pairs(eng) == []
    assert validate_engine(eng)["ok"]


# ---------------------------------------------------------------------------
# 修复 4：消息按标识去重
# ---------------------------------------------------------------------------

def test_dedupe_by_id_across_reconnect():
    eng = DanmakuEngine({"seed": 41})
    ids = [f"d-{i}" for i in range(10)]
    for i, mid in enumerate(ids):
        eng.receive({"id": mid, "text": f"弹幕{i}", "width": 90.0}, recv_wall=0.0)

    # 重连重放前 4 条 + 同批重复 id=5 两次。
    for mid in ids[:4] + [ids[5], ids[5]]:
        eng.receive(eng.registry[mid].to_dict(), recv_wall=1.0,
                    source="reconnect")
    eng.reconnect()
    eng.receive({"id": "d-10", "text": "新", "width": 90.0}, recv_wall=1.0)

    assert eng.counters["messages_received"] == 17
    assert eng.counters["duplicates_rejected"] == 6
    assert len(eng.seen_ids) == 11  # 10 原始 + d-10

    eng.drain_backlog()
    run_frames(eng, 5.0)
    rendered = [it["id"] for it in eng.render_frame()["items"]]
    assert len(rendered) == len(set(rendered)) == 11
    assert set(rendered) == set(ids) | {"d-10"}


def test_dedupe_helper_is_pure_and_order_independent():
    fresh, dupes, seen = dedupe_messages([
        {"id": "a"}, {"id": "a"}, {"id": "b"}, {"id": "c"}, {"id": "b"}])
    assert [m.id for m in fresh] == ["a", "b", "c"]
    assert [m.id for m in dupes] == ["a", "b"]
    assert seen == {"a", "b", "c"}
    # 传入已有 seen 集合（跨批次）同样生效。
    fresh2, dupes2, _ = dedupe_messages([{"id": "a"}, {"id": "z"}], seen={"a"})
    assert [m.id for m in fresh2] == ["z"]
    assert len(dupes2) == 1


def test_dedupe_scenario_report():
    r = dmk_msg_dedupe(1)
    assert r["ok"] is True
    assert r["duplicates_rejected"] == 6
    assert r["duplicates_on_screen"] == 0
    assert r["rendered_unique"] == 12


# ---------------------------------------------------------------------------
# 修复 5：开关按位置续播
# ---------------------------------------------------------------------------

def test_toggle_off_hides_but_keeps_state_and_positions():
    eng = DanmakuEngine({"seed": 51, "lane_count": 6, "frame_budget": 64})
    for i, w in enumerate([120.0, 180.0, 90.0, 220.0, 140.0, 100.0]):
        eng.receive({"id": f"t-{i}", "text": f"开关{i}", "width": w}, recv_wall=0.0)
    eng.drain_backlog()
    run_frames(eng, 2.0)

    off_pos = mod.position_map(eng)
    off_ids = [b.id for b in eng.bullets]
    t_off = eng.clock.play_time

    assert eng.set_enabled(False)["retained_bullets"] == 6
    hidden = eng.render_frame()
    assert hidden["visible"] is False and hidden["items"] == []

    # 关闭 1.5s，主循环继续推进播放时钟与位移。
    run_frames(eng, 1.5)
    t_on = eng.clock.play_time
    assert t_on - t_off == pytest.approx(1.5, abs=1e-9)
    mid = mod.position_map(eng)
    assert all(mid[k] < off_pos[k] for k in off_pos)

    on = eng.set_enabled(True)
    assert on["retained_ids"] == off_ids
    frame_on = eng.render_frame()
    on_pos = {it["id"]: it["x"] for it in frame_on["items"]}

    assert set(on_pos) == set(off_pos)
    dt = t_on - t_off
    for kid, x_off in off_pos.items():
        assert on_pos[kid] == pytest.approx(x_off - eng.config["speed"] * dt, abs=1e-9)
        assert on_pos[kid] < eng.config["width"] - 100  # 没有从右缘重放


def test_instant_toggle_preserves_positions_bitwise():
    eng = DanmakuEngine({"seed": 52, "lane_count": 3})
    eng.receive({"id": "z-0", "text": "a", "width": 100.0}, recv_wall=0.0)
    eng.drain_backlog()
    run_frames(eng, 1.0)
    p1 = mod.position_map(eng)
    eng.set_enabled(False)
    eng.set_enabled(True)
    p2 = mod.position_map(eng)
    assert p1 == p2


def test_toggle_scenario_report():
    r = dmk_toggle_resume(1)
    assert r["ok"] is True
    assert r["same_ids_after_reenable"] is True
    assert r["restarted_from_right_edge_count"] == 0
    assert r["instant_toggle_position_identical"] is True
    assert r["position_continuity_error_px"] < 1e-6


# ---------------------------------------------------------------------------
# 修复 6：渲染按帧预算
# ---------------------------------------------------------------------------

def test_frame_budget_caps_mounts_per_frame():
    eng = DanmakuEngine({"seed": 61, "lane_count": 16, "frame_budget": 4,
                         "max_active": 200, "max_backlog_age": 10000.0})
    n = 80
    for i in range(n):
        eng.receive({"id": f"f-{i:03d}", "text": f"预算{i}", "width": mod.sample_width(i)},
                    recv_wall=0.0)
    eng.drain_backlog()

    max_mounted = 0
    for _ in range(2000):
        fr = eng.render_frame(1 / 60)
        max_mounted = max(max_mounted, fr["spawned_this_frame"])
        assert fr["spawned_this_frame"] <= 4
        if eng.counters["bullets_mounted"] >= n:
            break
    assert max_mounted == 4            # 预算在空轨充足时确实打满
    assert eng.counters["bullets_mounted"] == n
    assert eng.pending == []
    assert overlap_pairs(eng) == []


def test_max_active_cap_never_exceeded():
    eng = DanmakuEngine({"seed": 62, "lane_count": 8, "frame_budget": 32,
                         "max_active": 12, "max_backlog_age": 10000.0})
    for i in range(60):
        eng.receive({"id": f"cap-{i:03d}", "text": f"cap{i}",
                     "width": 40.0 + (i % 5) * 20}, recv_wall=0.0)
    eng.drain_backlog()
    for _ in range(3000):
        fr = eng.render_frame(1 / 60)
        assert fr["active"] <= 12
        if eng.counters["bullets_mounted"] >= 60 and eng.pending == []:
            break
    assert eng.counters["bullets_mounted"] == 60


def test_frame_budget_scenario_report():
    r = dmk_frame_budget(1)
    assert r["ok"] is True
    assert r["budget_respected_every_frame"] is True
    assert r["max_mounted_per_frame"] <= r["frame_budget"]
    assert r["first_frame_mounted"] == r["frame_budget"]   # 16 轨 > 预算 10
    assert r["active_cap_respected"] is True
    assert r["total_mounted"] == 200
    assert r["overlap_count"] == 0
    assert r["legacy_unbudgeted"]["frame1_nodes"] == 200


# ---------------------------------------------------------------------------
# 九个通用入口
# ---------------------------------------------------------------------------

def test_load_build_render_validate_metrics():
    eng = load_danmaku(7)
    assert isinstance(eng, DanmakuEngine)
    assert eng.seed == 7
    assert eng.counters["feed_loaded"] == 24

    plan = build_danmaku([{"id": "x1", "text": "你好", "width": 88},
                          {"id": "x2", "text": "world"}])
    assert plan["count"] == 2
    assert plan["unique_ids"] == 2
    assert plan["validation"]["ok"] is True

    frame_report = render_danmaku(1)
    assert frame_report["ok"] is True
    assert len(frame_report["items"]) > 0
    assert all(it["x"] >= 0 for it in frame_report["items"])

    assert validate_danmaku(1)["ok"] is True
    bad = validate_danmaku({"lane_count": 0})
    assert bad["ok"] is False and bad["errors"]
    bad_width = validate_danmaku({"messages": [{"id": "a", "text": "", "width": 0}]})
    assert bad_width["ok"] is False

    metrics = metrics_danmaku(1)
    assert metrics["ok"] is True
    assert metrics["counters"]["messages_received"] > 0
    assert metrics["counters"]["bullets_mounted"] > 0
    assert metrics["all_requirements_met"] is True


def test_fallback_repairs_corrupted_engine():
    eng = load_danmaku(9)
    # 制造三类损坏：重复同 id 视图、已飞出仍在屏的子弹、pending 已挂载消息。
    eng.render_frame(1 / 60)
    first = eng.bullets[0]
    duplicate = mod.Bullet(id=first.id, text=first.text, width=first.width,
                           lane=first.lane, y=first.y, enter_play=first.enter_play,
                           speed=first.speed)
    eng.bullets.append(duplicate)
    stale = mod.Bullet(id="stale-1", text="stale", width=100.0, lane=0, y=10.0,
                       enter_play=-100.0, speed=120.0)  # 早已飞出
    eng.bullets.append(stale)
    eng.by_id["stale-1"] = stale
    # 一条 pending 消息的 id 已在屏上（状态不一致），修复应清除。
    eng.pending.append(mod.normalize_message(
        {"id": first.id, "text": "重复挂载", "width": 50.0}, seed=9))

    repaired = mod.fallback_danmaku(eng)
    assert repaired is eng
    report = eng.repair_report
    assert report["repair_count"] >= 3
    assert validate_engine(eng)["ok"] is True
    assert len([b for b in eng.bullets if b.id == first.id]) == 1
    assert "stale-1" not in eng.by_id
    assert not any(m.id == first.id for m in eng.pending)


def test_determinism_and_replay():
    d = mod.determinism_danmaku(42)
    assert d["deterministic"] is True
    assert d["fingerprint_a"] == d["fingerprint_b"]
    assert d["seed_derive_stable"] is True
    assert d["float_seed_rejected"] is True
    with pytest.raises(TypeError):
        derive_seed(1.5, 3)

    r = mod.replay_danmaku(42)
    assert r["ok"] is True
    assert r["replay_equal"] is True
    assert r["json_roundtrip_ok"] is True
    assert r["events_replayed"] > 100

    # 自定义脚本也能回放，且指纹一致。
    script = canonical_script(7)
    e1 = run_script(script)
    e2 = run_script(script)
    assert state_fingerprint(e1) == state_fingerprint(e2)


def test_repeated_runs_are_identical():
    # 场景连续运行两次，关键时间线完全一致（确定性，无真实时钟/随机漂移）。
    r1 = dmk_frame_budget(1)
    r2 = dmk_frame_budget(1)
    assert r1["first_frame"] == r2["first_frame"]
    assert r1["timeline_first"] == r2["timeline_first"]
    assert r1["frames_to_drain"] == r2["frames_to_drain"]


def test_build_plan_hash_independent_of_dict_key_order():
    a = build_plan({"messages": [{"id": "k", "text": "弹幕", "width": 100}], "seed": 3})
    b = build_plan({"seed": 3, "messages": [{"width": 100, "text": "弹幕", "id": "k"}]})
    assert a["content_hash"] == b["content_hash"]
    assert build_danmaku([{"id": "a", "text": "甲"}, {"id": "b", "text": "乙"}])["count"] == 2

