import pytest
import mobile.danmaku as mod

CASES = [
    ("dmk_play_clock", (1,)),
    ("dmk_backlog_drop", (1,)),
    ("dmk_lane_release", (1,)),
    ("dmk_msg_dedupe", (1,)),
    ("dmk_toggle_resume", (1,)),
    ("dmk_frame_budget", (1,)),
    ("load_danmaku", (1,)),
    ("build_danmaku", (1,)),
    ("render_danmaku", (1,)),
    ("validate_danmaku", (1,)),
    ("metrics_danmaku", (1,)),
    ("audit_danmaku", (1,)),
    ("fallback_danmaku", (1,)),
    ("determinism_danmaku", (1,)),
    ("replay_danmaku", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
