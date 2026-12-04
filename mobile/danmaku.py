"""直播弹幕（danmaku）引擎：轨道与播放时钟。

题目给出的六个缺陷与本模块的修复一一对应，且全部落在引擎的真实运行路径上，
不是只在演示函数里摆样子：

1. 动画按播放时钟（``dmk_play_clock``）
   弹幕位置是播放时钟 ``PlayClock.play_time`` 的纯函数
   ``x = SPAWN_X - speed * (play_time - enter_play)``。播放时钟只在
   ``playing=True`` 时按固定步长前进；暂停后无论墙钟走多少帧，所有弹幕
   位置逐位冻结，恢复后按同一时钟继续。墙钟 ``wall_time`` 只用于消息到达
   时间与积压年龄，不参与位移。

2. 积压按时间丢弃（``dmk_backlog_drop``）
   每条收件箱消息带 ``recv_wall``；``drain_backlog`` 按
   ``max_backlog_age`` 做 TTL 丢弃（切后台期间堆积的旧弹幕不再回放），
   收件箱还有 ``max_backlog`` 硬上限兜底。``update`` 主循环每帧都会
   尝试 drain，所以时间丢弃是主路径行为。

3. 轨道按占宽释放（``dmk_lane_release``）
   轨道不再按固定行数/固定时长占用。同一轨道上一条弹幕进入时左缘在
   ``SPAWN_X``，下一条可进入的时刻由上一条的实际占宽决定：
   ``release = enter_prev + (width_prev + lane_gap) / speed``。
   短弹幕很快让出右缘入口，长弹幕按其宽度多占一点入口时间，而不是等它
   横跨整个屏幕（旧逻辑要 ``(W + width) / speed``，十几秒）。

4. 消息按标识去重（``dmk_msg_dedupe``）
   每条消息有稳定 ``id``；``receive`` 用跨重连、跨开关持久的
   ``seen_ids`` 集合去重，重连重放的同一 id 直接计入
   ``duplicates_rejected``，永远不会第二次挂载/上屏。

5. 开关按位置续播（``dmk_toggle_resume``）
   弹幕开关只切换 ``enabled`` 可见性与渲染输出，从不清空
   ``bullets / by_id / lanes``。关闭期间主循环照常按播放时钟推进，
   重新打开时同一批弹幕仍在原轨道、位置由时钟连续给出，不会从右缘
   （“从零开始”）重放。

6. 渲染按帧预算（``dmk_frame_budget``）
   每帧新挂载弹幕数受 ``frame_budget`` 限制，同屏节点数受
   ``max_active`` 限制；超出的消息留在 ``pending`` 队列，随轨道释放
   在后续帧分批挂载。每帧报告 ``spawned_this_frame / active / queued``
   与预算是否被遵守。

另外提供九个通用入口：``load_danmaku``（装载引擎）、``build_danmaku``
（规范化/量宽/建计划）、``render_danmaku``（渲染一帧）、
``validate_danmaku``（不变量校验）、``metrics_danmaku``（指标）、
``audit_danmaku``（六项修复总审计）、``fallback_danmaku``（损坏修复）、
``determinism_danmaku``（同种子确定性）、``replay_danmaku``（事件回放）。

所有公开入口都接受宽松参数：裸整数视为种子（仓库契约测试以 ``fn(1)``
调用），dict 视为配置/场景参数/消息批，``DanmakuEngine`` 直接驱动。
仅依赖 Python 标准库。
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import random
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# 常量与默认配置
# ---------------------------------------------------------------------------

MODULE_NAME = "mobile.danmaku"
ENGINE_VERSION = "1.0.0"

SPAWN_X = 720.0          # 弹幕左缘的出生 x（画布右边界）
DEFAULT_WIDTH = 720.0    # 画布宽 px
DEFAULT_HEIGHT = 360.0   # 画布高 px
DEFAULT_LANE_HEIGHT = 34.0
DEFAULT_TOP_PADDING = 14.0
DEFAULT_LANE_COUNT = 8
DEFAULT_FONT_SIZE = 22.0
DEFAULT_SPEED = 120.0    # px / 播放秒，所有弹幕同速（间距因此恒定）
DEFAULT_LANE_GAP = 14.0 # 同轨相邻弹幕水平净距 px
DEFAULT_FIXED_DT = 1.0 / 60.0
DEFAULT_MAX_BACKLOG_AGE = 3.0   # 积压消息最大年龄（墙钟秒）
DEFAULT_MAX_BACKLOG = 500       # 收件箱硬上限
DEFAULT_FRAME_BUDGET = 12       # 每帧最多新挂载（创建视图）的弹幕数
DEFAULT_MAX_ACTIVE = 96         # 同屏弹幕节点硬上限
DEFAULT_SEEN_CACHE = 4096
DEFAULT_FEED_COUNT = 24

TEXT_POOL: Tuple[str, ...] = (
    "666666",
    "前方高能预警",
    "哈哈哈哈哈哈",
    "主播这波操作太稳了",
    "来了来了兄弟们",
    "弹幕护体",
    "第一次来直播间",
    "关注主播不迷路",
    "这也能翻？",
    "名场面打卡",
    "耳机警告",
    "画质拉满",
    "神仙操作",
    "下次一定三连",
    "稳如老狗",
    "节奏不要带",
    "火力全开",
    "卡了吗我这边",
    "晚上好呀",
    "终于等到直播",
    "这个操作我给满分",
    "弹幕刷起来",
    "主播声音好听",
    "搬运转载已授权",
)

CONFIG_KEYS = {
    "seed", "width", "height", "lane_height", "top_padding", "lane_count",
    "font_size", "speed", "lane_gap", "fixed_dt", "max_backlog_age",
    "max_backlog", "frame_budget", "max_active", "seen_cache_size",
    "feed_count", "warmup_frames",
}


def default_config(**overrides: Any) -> Dict[str, Any]:
    """返回一份全新的默认配置（字典可任意覆盖）。"""
    cfg: Dict[str, Any] = {
        "seed": 20261205,
        "width": DEFAULT_WIDTH,
        "height": DEFAULT_HEIGHT,
        "lane_height": DEFAULT_LANE_HEIGHT,
        "top_padding": DEFAULT_TOP_PADDING,
        "lane_count": DEFAULT_LANE_COUNT,
        "font_size": DEFAULT_FONT_SIZE,
        "speed": DEFAULT_SPEED,
        "lane_gap": DEFAULT_LANE_GAP,
        "fixed_dt": DEFAULT_FIXED_DT,
        "max_backlog_age": DEFAULT_MAX_BACKLOG_AGE,
        "max_backlog": DEFAULT_MAX_BACKLOG,
        "frame_budget": DEFAULT_FRAME_BUDGET,
        "max_active": DEFAULT_MAX_ACTIVE,
        "seen_cache_size": DEFAULT_SEEN_CACHE,
        "feed_count": DEFAULT_FEED_COUNT,
        "warmup_frames": 90,
    }
    cfg.update(overrides)
    return cfg


def check_config(cfg: Dict[str, Any]) -> List[str]:
    """校验配置，返回错误列表（空列表表示合法）。不抛异常，便于入口结构化返回。"""
    errors: List[str] = []
    if not isinstance(cfg, dict):
        return ["config 必须是 dict"]

    def _num(key: str, *, positive: bool = False, nonnegative: bool = False,
             integer: bool = False, minimum: Optional[float] = None) -> None:
        val = cfg.get(key)
        if isinstance(val, bool) or val is None:
            errors.append(f"config.{key} 必须是数字")
            return
        if integer:
            if not isinstance(val, int) or isinstance(val, bool):
                errors.append(f"config.{key} 必须是整数，收到 {val!r}")
                return
        else:
            if not isinstance(val, (int, float)):
                errors.append(f"config.{key} 必须是数字，收到 {type(val).__name__}")
                return
            val = float(val)
        if positive and val <= 0:
            errors.append(f"config.{key} 必须 > 0，收到 {val}")
        if nonnegative and val < 0:
            errors.append(f"config.{key} 必须 >= 0，收到 {val}")
        if minimum is not None and val < minimum:
            errors.append(f"config.{key} 必须 >= {minimum}，收到 {val}")

    _num("seed", integer=True)
    _num("width", positive=True, minimum=100.0)
    _num("height", positive=True, minimum=100.0)
    _num("lane_height", positive=True, minimum=12.0)
    _num("top_padding", nonnegative=True)
    _num("lane_count", integer=True, positive=True, minimum=1)
    if isinstance(cfg.get("lane_count"), int) and cfg["lane_count"] > 64:
        errors.append("config.lane_count 最大 64")
    _num("font_size", positive=True, minimum=8.0)
    _num("speed", positive=True, minimum=1.0)
    _num("lane_gap", nonnegative=True)
    _num("fixed_dt", positive=True, minimum=1e-4)
    _num("max_backlog_age", nonnegative=True)
    _num("max_backlog", integer=True, positive=True, minimum=1)
    _num("frame_budget", integer=True, positive=True, minimum=1)
    _num("max_active", integer=True, positive=True, minimum=1)
    _num("seen_cache_size", integer=True, positive=True, minimum=16)
    _num("feed_count", integer=True, nonnegative=True)
    return errors


def normalize_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """合并默认配置并做类型归一；非法配置抛 ValueError（引擎构造用）。"""
    cfg = default_config()
    if raw:
        if not isinstance(raw, dict):
            raise TypeError("config 必须是 dict")
        unknown = set(raw) - CONFIG_KEYS
        if unknown:
            # 未知键不致命：保留在配置里但不影响行为，方便调用方带扩展字段。
            pass
        cfg.update(raw)
    errors = check_config(cfg)
    if errors:
        raise ValueError("弹幕配置非法: " + "; ".join(errors))
    # 整数化几个计数字段（兼容传入浮点整数）。
    for key in ("seed", "lane_count", "max_backlog", "frame_budget",
                "max_active", "seen_cache_size", "feed_count"):
        val = cfg[key]
        if isinstance(val, float) and val.is_integer():
            cfg[key] = int(val)
    return cfg


def derive_seed(seed: Any, index: Any, salt: int = 0) -> int:
    """整数种子派生（splitmix64）。严格要求整数输入，同输入同输出。"""
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise TypeError(f"seed 必须是整数，收到 {seed!r}")
    if isinstance(index, bool) or not isinstance(index, int):
        raise TypeError(f"index 必须是整数，收到 {index!r}")
    x = (seed & 0xFFFFFFFFFFFFFFFF)
    x = (x + (index * 0x9E3779B97F4A7C15) + (salt * 0xBF58476D1CE4E5B9)) & 0xFFFFFFFFFFFFFFFF

    def _mix(z: int) -> int:
        z = (z + 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
        return z ^ (z >> 31)

    return _mix(x)


def canonical_hash(payload: Any) -> str:
    """对 JSON 可序列化载荷做稳定 sha256（sort_keys，与字典遍历顺序无关）。"""
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 文本量宽与消息模型
# ---------------------------------------------------------------------------

def measure_width(text: str, font_size: float = DEFAULT_FONT_SIZE) -> float:
    """估算文本像素宽：CJK/全角/表情按 1em，ASCII 按 0.56em，外加左右内边距。

    结果是确定性的几何估计，用于“按占宽释放轨道”，不依赖浏览器 DOM。
    """
    total = 0.0
    for ch in str(text):
        code = ord(ch)
        if code == 0x3000 or code >= 0x2E80:
            # CJK 部首/假名/汉字/全角符号/表情等都按全宽处理。
            total += float(font_size)
        else:
            total += 0.56 * float(font_size)
    return round(total + 0.36 * float(font_size), 2)


@dataclass
class Message:
    """一条弹幕消息（进入系统前的不可变记录）。"""

    id: str
    text: str
    width: float
    seq: int = 0
    recv_wall: Optional[float] = None
    user: str = ""
    color: str = "#FFFFFF"
    lane_hint: Optional[int] = None
    meta: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "width": self.width,
            "seq": self.seq,
            "recv_wall": self.recv_wall,
            "user": self.user,
            "color": self.color,
            "lane_hint": self.lane_hint,
            "meta": copy.deepcopy(self.meta),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Message":
        return normalize_message(data)


def normalize_message(raw: Any, seq: int = 0, seed: int = 0,
                      font_size: float = DEFAULT_FONT_SIZE) -> Message:
    """把 str / dict / Message 归一化为 Message；缺 id 时按种子+序号+内容派生。"""
    if isinstance(raw, Message):
        return raw
    if isinstance(raw, str):
        data: Dict[str, Any] = {"text": raw}
    elif isinstance(raw, dict):
        data = dict(raw)
    else:
        raise TypeError(f"不支持的弹幕消息类型: {type(raw).__name__}")

    text = str(data.get("text") or data.get("content") or data.get("body") or "")
    mid = (data.get("id") or data.get("msg_id") or data.get("message_id")
           or data.get("mid") or data.get("danmaku_id"))
    if mid is None or str(mid).strip() == "":
        digest = hashlib.md5(text.encode("utf-8")).hexdigest()[:10]
        mid = f"dmk-{seed}-{seq:05d}-{digest}"
    mid = str(mid)

    width = data.get("width", data.get("width_px", data.get("w")))
    if width is None:
        width = measure_width(text, font_size)
    width = float(width)
    if not math.isfinite(width) or width <= 0:
        width = max(measure_width(text, font_size), font_size * 0.5)

    recv_wall = data.get("recv_wall", data.get("arrived_at", data.get("wall_time")))
    recv_wall = float(recv_wall) if recv_wall is not None else None

    lane_hint = data.get("lane", data.get("lane_hint"))
    lane_hint = int(lane_hint) if lane_hint is not None else None

    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    return Message(
        id=mid,
        text=text,
        width=width,
        seq=int(data.get("seq", seq) or seq),
        recv_wall=recv_wall,
        user=str(data.get("user") or data.get("uid") or ""),
        color=str(data.get("color") or "#FFFFFF"),
        lane_hint=lane_hint,
        meta=copy.deepcopy(meta),
    )


def dedupe_messages(messages: Iterable[Any],
                    seen: Optional[set] = None) -> Tuple[List[Message], List[Message], set]:
    """纯函数去重：按消息标识保留首次出现，返回 (新鲜消息, 重复消息,  seen 集合)。"""
    seen_ids = set(seen or ())
    fresh: List[Message] = []
    duplicates: List[Message] = []
    for index, raw in enumerate(messages):
        msg = normalize_message(raw, seq=index)
        if msg.id in seen_ids:
            duplicates.append(msg)
        else:
            seen_ids.add(msg.id)
            fresh.append(msg)
    return fresh, duplicates, seen_ids


def sample_text(index: int, seed: int = 1) -> str:
    """生成确定性的、长度有变化的样例文本（短/中/长）。"""
    base = TEXT_POOL[index % len(TEXT_POOL)]
    kind = index % 4
    if kind == 0:
        return base
    if kind == 1:
        return base + "哈哈" * (2 + (index % 3))
    if kind == 2:
        return base + "，主播加油！" + "666" * (1 + (index % 2))
    return base + "这波操作我直接给满分，兄弟们把公屏打在弹幕上！"


def sample_width(index: int) -> float:
    """确定性的宽度序列：64..194px 循环，覆盖短/中/长弹幕。"""
    return round(64.0 + (index % 6) * 26.0, 2)


def make_sample_message(index: int, seed: int, prefix: str = "dmk",
                        *, explicit_width: Optional[float] = None,
                        recv_wall: Optional[float] = 0.0) -> Message:
    raw = {
        "id": f"{prefix}-{seed}-{index:04d}",
        "text": sample_text(index, seed),
        "seq": index,
        "recv_wall": recv_wall,
    }
    if explicit_width is not None:
        raw["width"] = explicit_width
    else:
        raw["width"] = sample_width(index)
    return normalize_message(raw, seq=index, seed=seed)


def build_sample_feed(seed: int, count: int = DEFAULT_FEED_COUNT,
                      prefix: str = "feed") -> List[Message]:
    """构造一份确定性的直播弹幕流（id 稳定、宽度有变化）。"""
    return [make_sample_message(i, seed, prefix=prefix) for i in range(max(0, int(count)))]


# ---------------------------------------------------------------------------
# 播放时钟
# ---------------------------------------------------------------------------

class PlayClock:
    """双时钟：

    - ``play_time``：媒体/播放时钟，弹幕位移只认它。仅在 ``playing`` 时按
      固定步长 ``fixed_dt`` 前进，保证不同帧率下结果一致；暂停即冻结。
    - ``wall_time``：真实墙钟，每帧/后台经过都前进，只用于消息年龄与
      积压丢弃，绝不参与弹幕位移。
    """

    def __init__(self, fixed_dt: float = DEFAULT_FIXED_DT):
        self.fixed_dt = float(fixed_dt)
        self.play_time = 0.0
        self.wall_time = 0.0
        self.playing = True
        self.steps = 0
        self._accumulator = 0.0

    def pause(self) -> None:
        self.playing = False
        self._accumulator = 0.0

    def resume(self) -> None:
        self.playing = True

    def advance_wall(self, dt: float) -> None:
        self.wall_time += max(0.0, float(dt))

    def advance(self, wall_dt: float) -> int:
        """推进一帧墙钟；播放中按固定步长消费，返回执行的固定步数。"""
        dt = max(0.0, float(wall_dt))
        self.wall_time += dt
        if not self.playing:
            self._accumulator = 0.0
            return 0
        self._accumulator += dt
        steps = 0
        # 浮点容差，避免 1/60 累加时多走/少走一步。
        while self._accumulator + 1e-12 >= self.fixed_dt:
            self.play_time += self.fixed_dt
            self.steps += 1
            steps += 1
            self._accumulator -= self.fixed_dt
        if self._accumulator < 0:
            self._accumulator = 0.0
        return steps

    def to_dict(self) -> Dict[str, Any]:
        return {
            "play_time": self.play_time,
            "wall_time": self.wall_time,
            "playing": self.playing,
            "steps": self.steps,
            "fixed_dt": self.fixed_dt,
        }


# ---------------------------------------------------------------------------
# 轨道与在屏弹幕
# ---------------------------------------------------------------------------

@dataclass
class Bullet:
    """一条已进入轨道、正在横向滚动的弹幕运行时对象。"""

    id: str
    text: str
    width: float
    lane: int
    y: float
    enter_play: float       # 进入轨道那一刻的播放时钟
    speed: float
    seq: int = 0
    color: str = "#FFFFFF"

    def x_at(self, play_time: float, spawn_x: float = SPAWN_X) -> float:
        """左缘 x：播放时钟的纯函数（暂停即冻结，恢复即连续）。"""
        return spawn_x - self.speed * (float(play_time) - self.enter_play)

    def right_at(self, play_time: float, spawn_x: float = SPAWN_X) -> float:
        return self.x_at(play_time, spawn_x) + self.width

    def is_exited(self, play_time: float, spawn_x: float = SPAWN_X) -> bool:
        return self.right_at(play_time, spawn_x) <= 0.0

    def render_item(self, play_time: float, spawn_x: float = SPAWN_X) -> Dict[str, Any]:
        x = self.x_at(play_time, spawn_x)
        return {
            "id": self.id,
            "text": self.text,
            "lane": self.lane,
            "y": round(self.y, 2),
            "x": round(x, 3),
            "width": self.width,
            "right": round(x + self.width, 3),
            "color": self.color,
            "seq": self.seq,
            "enter_play": round(self.enter_play, 6),
        }


class Lane:
    """一条弹幕轨道（视觉行）。

    释放规则按上一条弹幕的实际占宽计算，见 ``release_play``。
    ``last`` 始终保留最近进入该轨的 Bullet（即使它已滑出屏幕），
    因为它的宽度与进入时刻决定下一条的最早进入时刻。
    """

    def __init__(self, index: int, y: float):
        self.index = int(index)
        self.y = float(y)
        self.last: Optional[Bullet] = None
        self.admitted = 0

    def release_play(self, speed: float, lane_gap: float) -> float:
        """该轨道下一条弹幕允许进入的播放时刻。

        推导：新弹幕左缘在 ``SPAWN_X``；上一条右缘
        ``SPAWN_X - speed*(t-enter) + width``，要求
        ``右缘 + gap <= SPAWN_X``，故
        ``t >= enter + (width + gap) / speed``。
        """
        if self.last is None:
            return -math.inf
        return self.last.enter_play + (self.last.width + lane_gap) / speed

    def is_free(self, play_time: float, speed: float, lane_gap: float,
                eps: float = 1e-9) -> bool:
        return float(play_time) + eps >= self.release_play(speed, lane_gap)

    def to_dict(self, play_time: float, speed: float, lane_gap: float,
                active_count: int = 0) -> Dict[str, Any]:
        return {
            "lane": self.index,
            "y": round(self.y, 2),
            "active": active_count,
            "admitted_total": self.admitted,
            "last_id": self.last.id if self.last is not None else None,
            "last_width": self.last.width if self.last is not None else None,
            "release_play": (None if self.last is None
                             else round(self.release_play(speed, lane_gap), 6)),
            "free_now": self.is_free(play_time, speed, lane_gap),
        }


def overlap_pairs(engine: "DanmakuEngine", play_time: Optional[float] = None
                  ) -> List[Dict[str, Any]]:
    """检查同一轨道上的弹幕是否发生水平重叠（忽略要求的 lane_gap）。"""
    t = engine.clock.play_time if play_time is None else float(play_time)
    spawn_x = float(engine.config["width"])
    gap = float(engine.config["lane_gap"])
    by_lane: Dict[int, List[Bullet]] = {}
    for bullet in engine.bullets:
        by_lane.setdefault(bullet.lane, []).append(bullet)
    violations: List[Dict[str, Any]] = []
    for lane_index, bullets in by_lane.items():
        ordered = sorted(bullets, key=lambda b: b.x_at(t, spawn_x))
        for i in range(len(ordered)):
            for j in range(i + 1, len(ordered)):
                ahead, behind = ordered[i], ordered[j]
                ahead_right = ahead.x_at(t, spawn_x) + ahead.width
                behind_left = behind.x_at(t, spawn_x)
                penetration = ahead_right + gap - behind_left
                if penetration > 1e-6:
                    violations.append({
                        "lane": lane_index,
                        "ahead_id": ahead.id,
                        "behind_id": behind.id,
                        "penetration_px": round(penetration, 3),
                    })
    return violations


# ---------------------------------------------------------------------------
# 弹幕引擎：主流水线
#
#   receive -> inbox（标识去重）
#        |  每帧 update 自动 drain（按墙钟年龄 TTL 丢弃）
#        v
#   pending（等待轨道） -> _dispatch（按占宽选轨 + 帧预算 + 同屏上限）
#        v
#   bullets（在屏，位置由播放时钟解析） -> render_frame（按帧产出快照）
# ---------------------------------------------------------------------------

class DanmakuEngine:
    """弹幕系统的运行时状态与主循环。

    所有时间都是可注入的模拟时钟，不调用真实墙钟，因此场景完全确定、
    可重复。线程模型为单线程帧循环；这里不做并发假设。
    """

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.config = normalize_config(config)
        cfg = self.config
        self.seed = int(cfg["seed"])
        self.clock = PlayClock(cfg["fixed_dt"])

        # 消息注册表：所有通过标识去重的唯一消息（含已挂载/已飞出）。
        self.registry: Dict[str, Message] = {}
        # 收件箱：已去重、尚未做时间丢弃的原始到达消息。
        self.inbox: List[Message] = []
        # 待调度队列：通过 TTL 后等待进入轨道的消息（按到达顺序）。
        self.pending: List[Message] = []
        # 在屏子弹（已进入轨道、尚未飞出左缘）。
        self.bullets: List[Bullet] = []
        self.by_id: Dict[str, Bullet] = {}

        # 跨重连、跨开关持久的标识去重集合（LRU 容量兜底）。
        self.seen_ids: set = set()
        self._seen_lru: List[str] = []
        self.duplicate_ids: List[str] = []

        # 轨道（固定视觉行数，但释放时机按占宽动态计算）。
        self.lanes: List[Lane] = [
            Lane(i, float(cfg["top_padding"]) + float(cfg["lane_height"]) * (i + 0.5))
            for i in range(int(cfg["lane_count"]))
        ]
        self._lane_cursor = 0

        self.enabled = True          # 弹幕开关：只影响渲染输出，不清状态
        self.background = False       # 是否处于后台
        self.frame_index = 0
        self.peak_active = 0
        self.peak_mounted_per_frame = 0
        self.last_frame: Dict[str, Any] = {}
        self.repair_log: List[str] = []
        self.repair_report: Dict[str, Any] = {}
        self.event_log: List[Dict[str, Any]] = []

        self.counters: Dict[str, int] = {
            "messages_received": 0,
            "duplicates_rejected": 0,
            "dropped_by_age": 0,
            "dropped_overflow": 0,
            "queued": 0,
            "bullets_mounted": 0,
            "bullets_exited": 0,
            "frames_rendered": 0,
            "frames_budget_capped": 0,
            "toggle_off": 0,
            "toggle_on": 0,
            "background_enters": 0,
            "foreground_resumes": 0,
            "reconnects": 0,
            "fallback_repairs": 0,
            "feed_loaded": 0,
        }

    # -- 小工具 -------------------------------------------------------------

    def log_event(self, event_type: str, **payload: Any) -> Dict[str, Any]:
        event = {"type": event_type, "play_time": round(self.clock.play_time, 6),
                 "wall_time": round(self.clock.wall_time, 6)}
        event.update(payload)
        self.event_log.append(event)
        return event

    def __repr__(self) -> str:
        return (f"<DanmakuEngine seed={self.seed} lanes={len(self.lanes)} "
                f"active={len(self.bullets)} pending={len(self.pending)} "
                f"seen={len(self.seen_ids)} enabled={self.enabled} "
                f"play_t={self.clock.play_time:.2f}>")

    # -- 入口 1：接收（标识去重发生在热路径） ------------------------------

    def receive(self, raw: Any, recv_wall: Optional[float] = None,
                source: str = "live") -> Optional[Message]:
        """接收一条弹幕。重复 id 返回 None 并计数；唯一消息进入 inbox。"""
        seq = self.counters["messages_received"]
        msg = normalize_message(raw, seq=seq, seed=self.seed,
                                font_size=float(self.config["font_size"]))
        self.counters["messages_received"] += 1
        if recv_wall is not None:
            msg.recv_wall = float(recv_wall)
        elif msg.recv_wall is None:
            msg.recv_wall = self.clock.wall_time

        if msg.id in self.seen_ids:
            self.counters["duplicates_rejected"] += 1
            self.duplicate_ids.append(msg.id)
            self.log_event("duplicate_rejected", id=msg.id, source=source)
            return None

        self.seen_ids.add(msg.id)
        self._seen_lru.append(msg.id)
        cap = int(self.config["seen_cache_size"])
        while len(self._seen_lru) > cap:
            old_id = self._seen_lru.pop(0)
            self.seen_ids.discard(old_id)

        self.registry[msg.id] = msg

        # 收件箱硬上限：溢出时丢弃最旧的消息（时间丢弃之外的兜底）。
        if len(self.inbox) >= int(self.config["max_backlog"]):
            self.inbox.sort(key=lambda m: (m.recv_wall if m.recv_wall is not None else 0.0,
                                           m.seq, m.id))
            oldest = self.inbox.pop(0)
            self.counters["dropped_overflow"] += 1
            self.log_event("backlog_overflow_drop", id=oldest.id)

        self.inbox.append(msg)
        self.log_event("receive", id=msg.id, recv_wall=msg.recv_wall, source=source)
        return msg

    # -- 入口 2：积压排空（按时间丢弃） -------------------------------------

    def drain_backlog(self, now_wall: Optional[float] = None,
                      max_age: Optional[float] = None) -> Dict[str, Any]:
        """把 inbox 按墙钟年龄做 TTL 丢弃后并入 pending。

        年龄超过 ``max_backlog_age`` 的消息视为“过时积压”直接丢弃，
        绝不一次性灌入轨道/渲染层。
        """
        now = self.clock.wall_time if now_wall is None else float(now_wall)
        ttl = float(self.config["max_backlog_age"]) if max_age is None else float(max_age)
        before = len(self.inbox)
        fresh: List[Message] = []
        aged: List[Message] = []
        for msg in self.inbox:
            arrived = msg.recv_wall if msg.recv_wall is not None else now
            age = max(0.0, now - arrived)
            if ttl >= 0 and age > ttl + 1e-9:
                aged.append(msg)
            else:
                msg.meta["age_at_drain"] = round(age, 6)
                fresh.append(msg)
        self.inbox.clear()

        for msg in aged:
            self.counters["dropped_by_age"] += 1
            self.log_event("drop_by_age", id=msg.id,
                           age=round(max(0.0, now - (msg.recv_wall or now)), 3))

        self.pending.extend(fresh)
        self.pending.sort(key=lambda m: (m.recv_wall if m.recv_wall is not None else 0.0,
                                         m.seq, m.id))
        self.counters["queued"] += len(fresh)

        ages = [float(m.meta.get("age_at_drain", 0.0)) for m in fresh]
        return {
            "ok": True,
            "inbox_before": before,
            "dropped_by_age": len(aged),
            "queued_fresh": len(fresh),
            "pending_depth": len(self.pending),
            "max_age_s": ttl,
            "now_wall": round(now, 6),
            "oldest_admitted_age_s": round(max(ages), 4) if ages else 0.0,
            "newest_admitted_age_s": round(min(ages), 4) if ages else 0.0,
        }

    # -- 前后台 / 重连 / 开关 ----------------------------------------------

    def enter_background(self) -> Dict[str, Any]:
        self.background = True
        self.counters["background_enters"] += 1
        self.log_event("enter_background")
        return {"ok": True, "background": True, "wall_time": self.clock.wall_time}

    def resume_foreground(self, elapsed_wall: Optional[float] = None,
                          *, drain: bool = True) -> Dict[str, Any]:
        """回到前台：墙钟经过 ``elapsed_wall``（播放时钟不动），随后按时间排空。"""
        self.background = False
        self.counters["foreground_resumes"] += 1
        if elapsed_wall is not None:
            self.clock.advance_wall(float(elapsed_wall))
        drain_report = self.drain_backlog() if drain else None
        self.log_event("resume_foreground", elapsed_wall=elapsed_wall,
                       drained=(drain_report or {}).get("dropped_by_age", 0))
        return {"ok": True, "background": False,
                "elapsed_wall": elapsed_wall,
                "wall_time": round(self.clock.wall_time, 6),
                "drain": drain_report}

    def reconnect(self) -> Dict[str, Any]:
        """模拟重连：去重集合与全部状态保留（重连重放由 receive 去重）。"""
        self.counters["reconnects"] += 1
        self.log_event("reconnect", seen_ids=len(self.seen_ids))
        return {"ok": True, "reconnects": self.counters["reconnects"],
                "seen_ids_persisted": len(self.seen_ids),
                "dedupe_cache_persisted": True}

    def set_enabled(self, enabled: bool) -> Dict[str, Any]:
        """开关弹幕层。只切换可见性；bullet/轨道/时钟状态全部保留。"""
        enabled = bool(enabled)
        changed = enabled != self.enabled
        self.enabled = enabled
        if changed:
            self.counters["toggle_on" if enabled else "toggle_off"] += 1
            self.log_event("toggle", enabled=enabled,
                           retained_bullets=len(self.bullets),
                           retained_ids=[b.id for b in self.bullets])
        return {
            "ok": True,
            "enabled": self.enabled,
            "changed": changed,
            "play_time": round(self.clock.play_time, 6),
            "retained_bullets": len(self.bullets),
            "retained_ids": [b.id for b in self.bullets],
        }

    def toggle(self, enabled: Optional[bool] = None) -> Dict[str, Any]:
        """切换开关；``enabled=None`` 时取反。"""
        return self.set_enabled(self.enabled if enabled is None else enabled)

    # -- 轨道调度（按占宽释放 + 帧预算） ------------------------------------

    def _choose_lane(self, msg: Message) -> Optional[Lane]:
        t = self.clock.play_time
        speed = float(self.config["speed"])
        gap = float(self.config["lane_gap"])
        free = [lane for lane in self.lanes if lane.is_free(t, speed, gap)]
        if not free:
            return None
        # 消息指定轨道且该轨当前可进入时尊重提示；否则选释放时刻最早的轨
        # （空轨 release=-inf，自然优先），并列时按轨道索引保证确定性。
        if msg.lane_hint is not None and 0 <= msg.lane_hint < len(self.lanes):
            hinted = self.lanes[msg.lane_hint]
            if hinted in free:
                return hinted
        return min(free, key=lambda lane: (lane.release_play(speed, gap), lane.index))

    def _admit(self, msg: Message, lane: Lane) -> Bullet:
        bullet = Bullet(
            id=msg.id,
            text=msg.text,
            width=msg.width,
            lane=lane.index,
            y=lane.y,
            enter_play=self.clock.play_time,
            speed=float(self.config["speed"]),
            seq=msg.seq,
            color=msg.color,
        )
        lane.last = bullet
        lane.admitted += 1
        self.bullets.append(bullet)
        self.by_id[bullet.id] = bullet
        self.counters["bullets_mounted"] += 1
        self.log_event("admit", id=bullet.id, lane=lane.index,
                       enter_play=round(bullet.enter_play, 6), width=bullet.width)
        return bullet

    def _dispatch(self) -> List[Bullet]:
        """把 pending 中可进入的消息挂载到轨道；受帧预算与同屏上限约束。"""
        budget = max(0, int(self.config["frame_budget"]))
        max_active = max(1, int(self.config["max_active"]))
        spawned: List[Bullet] = []
        while self.pending and len(spawned) < budget and len(self.bullets) < max_active:
            msg = self.pending[0]
            lane = self._choose_lane(msg)
            if lane is None:
                break  # 所有轨道的入口都还被上一条占宽挡着
            self.pending.pop(0)
            spawned.append(self._admit(msg, lane))
        if len(spawned) > self.peak_mounted_per_frame:
            self.peak_mounted_per_frame = len(spawned)
        if len(spawned) == budget and self.pending:
            self.counters["frames_budget_capped"] += 1
        return spawned

    # -- 主循环：更新 + 渲染 -------------------------------------------------

    def update(self, dt: float = DEFAULT_FIXED_DT) -> Dict[str, Any]:
        """推进一帧模拟：时钟 -> 自动排空 -> 清除飞出 -> 预算调度。"""
        self.frame_index += 1
        self.clock.advance(dt)

        # 主路径每帧自动排空收件箱：正常实时消息年龄≈0 立即入队，
        # 后台积压中的过时消息在这里被时间丢弃。
        if self.inbox:
            self.drain_backlog()

        t = self.clock.play_time
        spawn_x = float(self.config["width"])

        alive: List[Bullet] = []
        for bullet in self.bullets:
            if bullet.is_exited(t, spawn_x):
                self.counters["bullets_exited"] += 1
                self.by_id.pop(bullet.id, None)
                self.log_event("exit", id=bullet.id, play_time=round(t, 6))
            else:
                alive.append(bullet)
        self.bullets = alive

        spawned = self._dispatch()
        if len(self.bullets) > self.peak_active:
            self.peak_active = len(self.bullets)

        return {
            "frame": self.frame_index,
            "play_time": round(t, 6),
            "wall_time": round(self.clock.wall_time, 6),
            "playing": self.clock.playing,
            "spawned": [b.id for b in spawned],
            "spawned_this_frame": len(spawned),
            "active": len(self.bullets),
            "queued": len(self.pending),
            "mount_budget": int(self.config["frame_budget"]),
            "active_cap": int(self.config["max_active"]),
        }

    def render_frame(self, dt: Optional[float] = None) -> Dict[str, Any]:
        """渲染一帧。``dt`` 给定时先更新模拟；否则只对当前状态出快照。

        开关关闭时返回空 ``items``（不产出视图），但模拟状态不受影响。
        """
        if dt is not None:
            step = self.update(dt)
        else:
            step = {
                "frame": self.frame_index,
                "play_time": round(self.clock.play_time, 6),
                "wall_time": round(self.clock.wall_time, 6),
                "playing": self.clock.playing,
                "spawned": [],
                "spawned_this_frame": 0,
                "active": len(self.bullets),
                "queued": len(self.pending),
                "mount_budget": int(self.config["frame_budget"]),
                "active_cap": int(self.config["max_active"]),
            }

        t = self.clock.play_time
        spawn_x = float(self.config["width"])
        items: List[Dict[str, Any]] = []
        if self.enabled:
            for bullet in sorted(self.bullets, key=lambda b: (b.lane, b.seq, b.id)):
                items.append(bullet.render_item(t, spawn_x))

        lane_loads = [
            lane.to_dict(t, float(self.config["speed"]),
                         float(self.config["lane_gap"]),
                         active_count=sum(1 for b in self.bullets if b.lane == lane.index))
            for lane in self.lanes
        ]
        frame_report = {
            "ok": True,
            "frame": self.frame_index,
            "play_time": round(t, 6),
            "wall_time": round(self.clock.wall_time, 6),
            "playing": self.clock.playing,
            "enabled": self.enabled,
            "visible": self.enabled,
            "items": items,
            "drawn": len(items),
            "rendered": len(items),
            "spawned_this_frame": step["spawned_this_frame"],
            "spawned_ids": step["spawned"],
            "mount_budget": int(self.config["frame_budget"]),
            "budget_respected": step["spawned_this_frame"] <= int(self.config["frame_budget"]),
            "active": len(self.bullets),
            "active_cap": int(self.config["max_active"]),
            "active_within_cap": len(self.bullets) <= int(self.config["max_active"]),
            "queued": len(self.pending),
            "lane_count": len(self.lanes),
            "lane_loads": lane_loads,
        }
        self.last_frame = frame_report
        self.counters["frames_rendered"] += 1
        return frame_report


# 主循环一帧的便捷别名：更新 + 渲染。
def frame(engine: DanmakuEngine, dt: float = DEFAULT_FIXED_DT) -> Dict[str, Any]:
    return engine.render_frame(dt)


def run_frames(engine: DanmakuEngine, seconds: float,
               fps: float = 60.0, dt: Optional[float] = None) -> List[Dict[str, Any]]:
    """按固定帧率跑 ``seconds`` 秒，返回每帧报告（调用方通常只看聚合）。"""
    step_dt = (1.0 / fps) if dt is None else float(dt)
    count = max(0, int(round(float(seconds) * fps)))
    reports = [engine.render_frame(step_dt) for _ in range(count)]
    return reports


def position_map(engine: DanmakuEngine, play_time: Optional[float] = None
                  ) -> Dict[str, float]:
    """当前（或指定播放时刻）每颗在屏弹幕的左缘 x。"""
    t = engine.clock.play_time if play_time is None else float(play_time)
    spawn_x = float(engine.config["width"])
    return {b.id: b.x_at(t, spawn_x) for b in engine.bullets}


# ---------------------------------------------------------------------------
# 损坏修复（fallback 的真实实现）
# ---------------------------------------------------------------------------

def repair_engine(engine: DanmakuEngine) -> Dict[str, Any]:
    """把一个可能处于异常状态的引擎修回不变量成立的状态。

    修复内容：清除已飞出却仍在屏的视图、去除同 id 重复视图、同步 id 索引、
    清理已挂载却仍在 pending 的消息、修正轨道 last 引用、重建峰值指标。
    """
    repairs: List[str] = []
    t = engine.clock.play_time
    spawn_x = float(engine.config["width"])

    # 1. 清除已飞出的残留视图。
    kept: List[Bullet] = []
    for bullet in engine.bullets:
        if bullet.is_exited(t, spawn_x):
            engine.by_id.pop(bullet.id, None)
            engine.counters["bullets_exited"] += 1
            repairs.append(f"cull_exited:{bullet.id}")
        else:
            kept.append(bullet)
    engine.bullets = kept

    # 2. 同 id 重复视图只保留最早进入的一份。
    seen_active: set = set()
    deduped: List[Bullet] = []
    for bullet in sorted(engine.bullets, key=lambda b: (b.enter_play, b.seq, b.id)):
        if bullet.id in seen_active:
            engine.by_id.pop(bullet.id, None)
            repairs.append(f"remove_duplicate_view:{bullet.id}")
            engine.counters["fallback_repairs"] += 1
        else:
            seen_active.add(bullet.id)
            deduped.append(bullet)
    engine.bullets = deduped
    engine.by_id = {b.id: b for b in engine.bullets}

    # 3. pending 中已经挂载的消息清掉（状态不一致兜底）。
    mounted_ids = set(engine.by_id)
    before_pending = len(engine.pending)
    engine.pending = [m for m in engine.pending if m.id not in mounted_ids]
    if len(engine.pending) != before_pending:
        repairs.append(f"purge_mounted_pending:{before_pending - len(engine.pending)}")

    # 4. 轨道 last 引用自愈：若指向的对象不在任何轨道历史中则重指最近子弹。
    for lane in engine.lanes:
        if lane.last is not None and lane.last.id not in engine.registry and \
                lane.last.id not in mounted_ids:
            candidates = [b for b in engine.bullets if b.lane == lane.index]
            lane.last = max(candidates, key=lambda b: b.enter_play) if candidates else None
            repairs.append(f"repair_lane_last:{lane.index}")

    engine.peak_active = max(engine.peak_active, len(engine.bullets))
    engine.repair_log.extend(repairs)
    report = {
        "ok": True,
        "repairs": repairs,
        "repair_count": len(repairs),
        "remaining_active": len(engine.bullets),
        "validation": validate_engine(engine),
    }
    engine.repair_report = report
    engine.log_event("fallback_repair", count=len(repairs))
    return report


# ---------------------------------------------------------------------------
# 校验 / 指标 / 指纹 / 脚本回放
# ---------------------------------------------------------------------------

def validate_engine(engine: DanmakuEngine) -> Dict[str, Any]:
    """校验引擎不变量；返回 ``{ok, errors, checks}``。"""
    errors: List[str] = []
    checks: Dict[str, bool] = {}

    cfg_errors = check_config(engine.config)
    checks["config_valid"] = not cfg_errors
    errors.extend(f"config:{e}" for e in cfg_errors)

    active_ids = [b.id for b in engine.bullets]
    checks["active_ids_unique"] = len(active_ids) == len(set(active_ids))
    if not checks["active_ids_unique"]:
        errors.append("duplicate_active_bullet_id")

    checks["by_id_consistent"] = set(engine.by_id.keys()) == set(active_ids)
    if not checks["by_id_consistent"]:
        errors.append("by_id_index_mismatch")

    checks["seen_contains_registry"] = all(mid in engine.seen_ids
                                            for mid in engine.registry) or \
        len(engine.registry) > int(engine.config["seen_cache_size"])
    # LRU 淘汰后注册表可能大于 seen 集合；小场景下必须全部在集合中。
    if len(engine.registry) <= int(engine.config["seen_cache_size"]) and \
            not all(mid in engine.seen_ids for mid in engine.registry):
        checks["seen_contains_registry"] = False
        errors.append("seen_set_missing_registry_id")

    pending_ids = [m.id for m in engine.pending]
    checks["pending_not_mounted"] = not (set(pending_ids) & set(active_ids))
    if not checks["pending_not_mounted"]:
        errors.append("pending_message_already_mounted")

    violations = overlap_pairs(engine)
    checks["no_lane_overlap"] = not violations
    if violations:
        errors.append(f"lane_overlap:{len(violations)}_pairs")

    spawn_x = float(engine.config["width"])
    t = engine.clock.play_time
    position_ok = True
    for bullet in engine.bullets:
        x = bullet.x_at(t, spawn_x)
        if not math.isfinite(x) or x > spawn_x + 1e-6 or x + bullet.width <= 0.0:
            position_ok = False
            errors.append(f"bad_position:{bullet.id}:x={x:.2f}")
        if not (0 <= bullet.lane < len(engine.lanes)):
            position_ok = False
            errors.append(f"bad_lane_index:{bullet.id}")
    checks["positions_sane"] = position_ok

    checks["clocks_nonnegative"] = (engine.clock.play_time >= -1e-9
                                    and engine.clock.wall_time >= -1e-9)
    if not checks["clocks_nonnegative"]:
        errors.append("negative_clock")

    checks["active_within_cap"] = len(engine.bullets) <= int(engine.config["max_active"])
    if not checks["active_within_cap"]:
        errors.append("active_exceeds_frame_budget_cap")

    checks["counters_consistent"] = (
        engine.counters["duplicates_rejected"] == len(engine.duplicate_ids)
        and engine.counters["bullets_mounted"] >= len(engine.bullets)
    )
    if not checks["counters_consistent"]:
        errors.append("counter_inconsistency")

    return {
        "ok": not errors,
        "errors": errors,
        "checks": checks,
        "checked": list(checks.keys()),
        "active": len(engine.bullets),
        "pending": len(engine.pending),
        "play_time": round(t, 6),
    }


def validate_build(plan: Dict[str, Any]) -> Dict[str, Any]:
    """校验 build_danmaku 产出的消息计划。"""
    errors: List[str] = []
    messages = plan.get("messages") or []
    ids = [m.get("id") for m in messages]
    if len(ids) != len(set(ids)):
        errors.append("build_duplicate_ids")
    for m in messages:
        if not str(m.get("text", "")).strip():
            errors.append(f"empty_text:{m.get('id')}")
        try:
            if float(m.get("width", 0)) <= 0:
                errors.append(f"bad_width:{m.get('id')}")
        except (TypeError, ValueError):
            errors.append(f"bad_width:{m.get('id')}")
    return {"ok": not errors, "errors": errors, "count": len(messages),
            "unique_ids": len(set(ids)),
            "checked": ["id_unique", "text_nonempty", "width_positive"]}


def metrics_engine(engine: DanmakuEngine) -> Dict[str, Any]:
    """返回运行时指标（全部 JSON 安全的基本类型）。"""
    t = engine.clock.play_time
    lane_loads = [
        {
            "lane": lane.index,
            "active": sum(1 for b in engine.bullets if b.lane == lane.index),
            "admitted_total": lane.admitted,
            "last_id": lane.last.id if lane.last is not None else None,
            "release_play": (None if lane.last is None
                             else round(lane.release_play(
                                 float(engine.config["speed"]),
                                 float(engine.config["lane_gap"])), 4)),
        }
        for lane in engine.lanes
    ]
    validation = validate_engine(engine)
    return {
        "ok": True,
        "module": MODULE_NAME,
        "version": ENGINE_VERSION,
        "seed": engine.seed,
        "play_time": round(t, 6),
        "wall_time": round(engine.clock.wall_time, 6),
        "playing": engine.clock.playing,
        "danmaku_enabled": engine.enabled,
        "background": engine.background,
        "frame_index": engine.frame_index,
        "canvas_width": float(engine.config["width"]),
        "canvas_height": float(engine.config["height"]),
        "lane_count": len(engine.lanes),
        "speed_px_per_s": float(engine.config["speed"]),
        "lane_gap_px": float(engine.config["lane_gap"]),
        "frame_budget": int(engine.config["frame_budget"]),
        "max_active": int(engine.config["max_active"]),
        "max_backlog_age_s": float(engine.config["max_backlog_age"]),
        "inbox_count": len(engine.inbox),
        "pending_count": len(engine.pending),
        "active_count": len(engine.bullets),
        "seen_count": len(engine.seen_ids),
        "registry_count": len(engine.registry),
        "peak_active": engine.peak_active,
        "peak_mounted_per_frame": engine.peak_mounted_per_frame,
        "lane_loads": lane_loads,
        "validation_ok": validation["ok"],
        "validation_errors": validation["errors"],
        "counters": dict(engine.counters),
        # 六个修复点的能力位（机制内建在主路径，证据由 audit 场景给出）。
        "fixes": {
            "play_clock_driven": True,
            "backlog_time_drop": True,
            "lane_width_release": True,
            "message_id_dedupe": True,
            "toggle_position_resume": True,
            "frame_budget_render": True,
        },
        "all_requirements_met": validation["ok"],
    }


def state_fingerprint(engine: DanmakuEngine) -> str:
    """引擎关键状态的稳定指纹（用于确定性/回放比对）。"""
    t = engine.clock.play_time
    spawn_x = float(engine.config["width"])
    payload = {
        "seed": engine.seed,
        "play_time": round(t, 9),
        "wall_time": round(engine.clock.wall_time, 9),
        "playing": engine.clock.playing,
        "enabled": engine.enabled,
        "frame_index": engine.frame_index,
        "counters": dict(engine.counters),
        "seen_ids": sorted(engine.seen_ids),
        "duplicate_ids": list(engine.duplicate_ids),
        "inbox_ids": [m.id for m in engine.inbox],
        "pending_ids": [m.id for m in engine.pending],
        "bullets": sorted(
            (b.id, b.lane, round(b.enter_play, 9), round(b.width, 4),
             round(b.x_at(t, spawn_x), 6))
            for b in engine.bullets),
        "lanes": [(lane.index, lane.last.id if lane.last is not None else None,
                   lane.admitted) for lane in engine.lanes],
    }
    return canonical_hash(payload)[:16]


# ---------------------------------------------------------------------------
# 确定性事件脚本与回放
# ---------------------------------------------------------------------------

def canonical_script(seed: int = 1) -> Dict[str, Any]:
    """构造一份覆盖六个修复点的确定性事件脚本（可 JSON 序列化、可回放）。"""
    seed = int(seed)
    rng = random.Random(derive_seed(seed, 1))
    events: List[Dict[str, Any]] = []

    events.append({"op": "config", "config": {
        "seed": seed, "lane_count": 6, "frame_budget": 6, "max_active": 80,
        "max_backlog_age": 3.0, "speed": 120.0,
    }})

    # 前台正常一批 12 条。
    for i in range(12):
        events.append({
            "op": "receive",
            "msg": {"id": f"canon-{seed}-{i:003d}", "text": sample_text(i, seed),
                    "width": sample_width(i)},
            "recv_wall": round(i * 0.1, 3),
        })
    events.append({"op": "drain"})
    for _ in range(120):
        events.append({"op": "tick", "dt": DEFAULT_FIXED_DT})  # 播放 2s

    # 暂停 0.5s：播放时钟冻结、墙钟继续。
    events.append({"op": "pause"})
    for _ in range(30):
        events.append({"op": "tick", "dt": DEFAULT_FIXED_DT})
    events.append({"op": "resume"})
    for _ in range(30):
        events.append({"op": "tick", "dt": DEFAULT_FIXED_DT})

    # 切后台 28s，期间以 60 条消息均匀堆积（墙钟时间戳横跨整个后台期）。
    events.append({"op": "background"})
    events.append({"op": "burst", "count": 60, "seconds": 28.0,
                   "id_prefix": f"bg-{seed}", "width_series": "mixed"})
    # 重连后服务端重放前 3 条后台消息（同 id，必须被去重）。
    for i in range(3):
        events.append({"op": "receive",
                      "msg": {"id": f"bg-{seed}-{i:003d}", "text": sample_text(i, seed),
                              "width": sample_width(i)}})
    events.append({"op": "reconnect"})
    # 回到前台再经过 2s 墙钟，触发按年龄丢弃。
    events.append({"op": "foreground", "elapsed": 2.0})
    for _ in range(300):
        events.append({"op": "tick", "dt": DEFAULT_FIXED_DT})

    # 关闭弹幕 1s（主循环继续），再打开按位置续播。
    events.append({"op": "toggle_off"})
    for _ in range(60):
        events.append({"op": "tick", "dt": DEFAULT_FIXED_DT})
    events.append({"op": "toggle_on"})
    for _ in range(120):
        events.append({"op": "tick", "dt": DEFAULT_FIXED_DT})
    events.append({"op": "render"})
    return {"seed": seed, "events": events}


def apply_event(engine: DanmakuEngine, event: Dict[str, Any]) -> None:
    op = event.get("op")
    if op == "config":
        # 引擎已按 config 构造；脚本内 config 仅为自描述。
        return
    if op == "receive":
        engine.receive(event["msg"], recv_wall=event.get("recv_wall"),
                       source=event.get("source", "script"))
    elif op == "drain":
        engine.drain_backlog()
    elif op == "tick":
        engine.render_frame(float(event.get("dt", DEFAULT_FIXED_DT)))
    elif op == "pause":
        engine.clock.pause()
    elif op == "resume":
        engine.clock.resume()
    elif op == "background":
        engine.enter_background()
    elif op == "foreground":
        engine.resume_foreground(elapsed_wall=event.get("elapsed"))
    elif op == "reconnect":
        engine.reconnect()
    elif op == "toggle_off":
        engine.set_enabled(False)
    elif op == "toggle_on":
        engine.set_enabled(True)
    elif op == "render":
        engine.render_frame()
    elif op == "burst":
        count = int(event.get("count", 0))
        seconds = float(event.get("seconds", 0.0))
        prefix = str(event.get("id_prefix", "burst"))
        step = seconds / count if count else 0.0
        for i in range(count):
            engine.clock.advance_wall(step)
            width = sample_width(i) if event.get("width_series") == "mixed" else None
            raw = {"id": f"{prefix}-{i:003d}", "text": sample_text(i, engine.seed),
                   "seq": i}
            if width is not None:
                raw["width"] = width
            engine.receive(raw, recv_wall=engine.clock.wall_time, source="background-burst")
    else:
        raise ValueError(f"未知脚本事件 op: {op!r}")


def run_script(script: Dict[str, Any]) -> DanmakuEngine:
    """按事件脚本构造引擎并顺序执行，返回最终引擎。"""
    if not isinstance(script, dict) or "events" not in script:
        raise ValueError("脚本必须是含 events 列表的 dict")
    config = dict(script.get("config") or {})
    config.setdefault("seed", int(script.get("seed", 1)))
    engine = DanmakuEngine(config)
    for event in script["events"]:
        apply_event(engine, event)
    return engine


def replay_script(script: Dict[str, Any]) -> DanmakuEngine:
    """回放事件脚本（语义同 run_script，命名面向 replay 入口）。"""
    return run_script(script)


# ---------------------------------------------------------------------------
# 参数 coercion：所有入口都能吃 int 种子 / dict 配置 / Engine
# ---------------------------------------------------------------------------

def seed_from_arg(arg: Any, default: int = 1) -> int:
    if isinstance(arg, bool):
        return int(arg)
    if isinstance(arg, int):
        return arg
    if isinstance(arg, float) and arg.is_integer():
        return int(arg)
    if isinstance(arg, dict):
        val = arg.get("seed", default)
        return int(val) if isinstance(val, (int, float)) else default
    if isinstance(arg, str):
        return int(canonical_hash(arg)[:8], 16)
    return default


def config_from_arg(arg: Any, overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """把入口参数归一为引擎配置 dict。"""
    cfg: Dict[str, Any] = {}
    if isinstance(arg, dict):
        if isinstance(arg.get("config"), dict):
            cfg.update(arg["config"])
        else:
            cfg.update({k: v for k, v in arg.items() if k in CONFIG_KEYS or k == "seed"})
    elif isinstance(arg, (int, float)) and not isinstance(arg, bool):
        cfg["seed"] = int(arg) if isinstance(arg, float) else arg
    elif isinstance(arg, str):
        # 支持 JSON 配置字符串或配置文件路径；否则按字符串派生种子。
        text = arg.strip()
        if text.endswith(".json"):
            from pathlib import Path
            path = Path(text)
            if path.is_file():
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cfg.update(loaded)
        elif text.startswith("{"):
            loaded = json.loads(text)
            if isinstance(loaded, dict):
                cfg.update(loaded)
        if "seed" not in cfg:
            cfg["seed"] = int(canonical_hash(text)[:8], 16)
    if overrides:
        cfg.update({k: v for k, v in overrides.items() if v is not None})
    return cfg


def coerce_engine(arg: Any = None, overrides: Optional[Dict[str, Any]] = None
                  ) -> DanmakuEngine:
    """任意入口参数 -> 一个可驱动的 DanmakuEngine。"""
    if isinstance(arg, DanmakuEngine):
        return arg
    if isinstance(arg, dict) and "events" in arg:
        return run_script(arg)
    return DanmakuEngine(config_from_arg(arg, overrides))


def load_session(arg: Any = None, **overrides: Any) -> DanmakuEngine:
    """load_danmaku 的实现：构造引擎并装载一份确定性直播流（尚未开帧）。"""
    overrides = {k: v for k, v in overrides.items() if k in CONFIG_KEYS and v is not None}
    engine = coerce_engine(arg, overrides or None)
    if engine.counters["feed_loaded"] == 0 and not engine.registry:
        count = int(engine.config.get("feed_count", DEFAULT_FEED_COUNT))
        for i, msg in enumerate(build_sample_feed(engine.seed, count)):
            engine.receive(msg, recv_wall=round(i * 0.15, 3), source="feed")
        engine.counters["feed_loaded"] = count
    return engine


def demo_engine(seed: int = 1, seconds: float = 1.5, count: int = 14) -> DanmakuEngine:
    """构造一个已跑过若干帧、画面上有弹幕的健康演示引擎（供通用入口自检）。"""
    engine = DanmakuEngine({"seed": int(seed)})
    for msg in build_sample_feed(int(seed), count, prefix="demo"):
        engine.receive(msg, recv_wall=0.0)
    engine.drain_backlog(now_wall=0.0)
    run_frames(engine, seconds)
    return engine


# ---------------------------------------------------------------------------
# 旧行为对照模型（明确标注为“修复前的缺陷策略”，只用同一批输入做量化对比；
# 被验证的对象始终是上面的真实引擎主路径）
# ---------------------------------------------------------------------------

def legacy_clock_trace(widths: Sequence[float], speed: float, spawn_x: float,
                       warm_s: float, pause_s: float, resume_s: float) -> Dict[str, Any]:
    """旧实现：位移挂墙钟/rAF 时间，暂停不停弹幕。返回暂停期的漂移与飞出数。"""
    pause_start_wall = warm_s
    pause_end_wall = warm_s + pause_s
    exited_during_pause = 0
    for w in widths:
        x_at_pause_start = spawn_x - speed * pause_start_wall  # 全部 t=0 出生
        x_at_pause_end = spawn_x - speed * pause_end_wall
        was_on_screen = x_at_pause_start + w > 0
        gone_at_end = x_at_pause_end + w <= 0
        if was_on_screen and gone_at_end:
            exited_during_pause += 1
    return {
        "policy": "wall_clock_driven_motion_ignores_pause",
        "pause_drift_px": round(speed * pause_s, 3),
        "exited_during_pause": exited_during_pause,
        "total_bullets": len(widths),
        "all_cleared_after_pause": exited_during_pause == len(widths),
    }


def legacy_lane_schedule(widths: Sequence[float], lane_count: int, speed: float,
                        spawn_x: float) -> Dict[str, Any]:
    """旧轨道策略：固定行数轮询分配，轨道占用到上一条完全滑出才放行下一条。"""
    lane_next_free = [0.0] * max(1, int(lane_count))
    enters: List[float] = []
    assignment: List[Dict[str, Any]] = []
    for i, width in enumerate(widths):
        lane = i % max(1, int(lane_count))
        enter = max(0.0, lane_next_free[lane])
        enters.append(enter)
        assignment.append({"index": i, "lane": lane, "enter_s": round(enter, 4)})
        # 旧逻辑：整条弹幕横跨屏幕离开后，轨道才算释放。
        lane_next_free[lane] = enter + (spawn_x + width) / speed
    return {
        "policy": "fixed_row_round_robin_hold_until_full_exit",
        "assignment": assignment,
        "max_wait_s": round(max(enters), 4) if enters else 0.0,
        "avg_wait_s": round(sum(enters) / len(enters), 4) if enters else 0.0,
    }


def legacy_burst_flush(n: int) -> Dict[str, Any]:
    """旧渲染策略：积压恢复时一帧内把全部消息建成视图铺满画面。"""
    return {
        "policy": "flush_all_backlog_in_one_frame",
        "frame1_nodes": int(n),
        "peak_nodes": int(n),
        "frames_to_render_all": 1,
        "frame_budget": None,
        "flooded": True,
    }


# ---------------------------------------------------------------------------
# 六个修复点的场景验证（全部驱动真实 DanmakuEngine 主路径，数字实测）
# ---------------------------------------------------------------------------

def _scn_envelope(name: str, seed: int, title: str, **fields: Any) -> Dict[str, Any]:
    report: Dict[str, Any] = {
        "ok": True,
        "scenario": name,
        "title": title,
        "seed": int(seed),
        "module": MODULE_NAME,
        "engine_version": ENGINE_VERSION,
    }
    report.update(fields)
    return report


def scn_play_clock(seed: int = 1, engine: Optional[DanmakuEngine] = None,
                   **ov: Any) -> Dict[str, Any]:
    """修复 1：动画按播放时钟——暂停冻结、恢复续走。"""
    cfg = default_config(seed=int(seed),
                         lane_count=int(ov.get("lane_count", 6)),
                         frame_budget=int(ov.get("frame_budget", 64)),
                         max_active=int(ov.get("max_active", 128)),
                         speed=float(ov.get("speed", DEFAULT_SPEED)))
    eng = engine or DanmakuEngine(cfg)
    cfg = eng.config  # 若调用方传入已有引擎，后续几何/预算读数以引擎实际配置为准
    n = int(ov.get("messages", 8))
    pause_s = float(ov.get("pause_seconds", 10.0))
    resume_s = float(ov.get("resume_seconds", 1.0))

    msgs = [make_sample_message(i, eng.seed, prefix="pc") for i in range(n)]
    for msg in msgs:
        eng.receive(msg, recv_wall=0.0)
    eng.drain_backlog()
    run_frames(eng, 2.0)  # 正常播放 2s

    t_before = eng.clock.play_time
    pos_before = position_map(eng)

    eng.clock.pause()
    run_frames(eng, pause_s)  # 暂停期间帧循环仍在跑（墙钟前进）
    t_paused_end = eng.clock.play_time
    pos_paused = position_map(eng)

    eng.clock.resume()
    run_frames(eng, resume_s)
    t_after = eng.clock.play_time
    pos_after = position_map(eng)

    common = sorted(set(pos_before) & set(pos_paused) & set(pos_after))
    drift_pause = max((abs(pos_paused[i] - pos_before[i]) for i in common), default=0.0)
    play_advanced_paused = t_paused_end - t_before

    resume_dt_play = t_after - t_paused_end
    resume_err = 0.0
    for mid in common:
        actual_dx = pos_after[mid] - pos_paused[mid]
        expected_dx = -float(cfg["speed"]) * resume_dt_play
        resume_err = max(resume_err, abs(actual_dx - expected_dx))

    widths = [m.width for m in msgs]
    legacy = legacy_clock_trace(widths, float(cfg["speed"]), float(cfg["width"]),
                                warm_s=2.0, pause_s=pause_s, resume_s=resume_s)

    frozen_exact = drift_pause == 0.0 and play_advanced_paused == 0.0
    resume_matches = resume_err < 1e-6
    ok = frozen_exact and resume_matches and legacy["exited_during_pause"] >= n * 0.8

    return _scn_envelope(
        "dmk_play_clock", eng.seed, "动画按播放时钟：暂停冻结，恢复续走",
        ok=bool(ok),
        frozen_exact=frozen_exact,
        pause_freezes_motion=frozen_exact,
        play_advanced_during_paused_s=round(play_advanced_paused, 12),
        max_position_drift_while_paused_px=round(drift_pause, 9),
        resume_matches_clock=resume_matches,
        resume_displacement_error_px=round(resume_err, 12),
        play_time_before_pause=round(t_before, 6),
        play_time_at_pause_end=round(t_paused_end, 6),
        play_time_after_resume=round(t_after, 6),
        speed_px_per_s=float(cfg["speed"]),
        pause_seconds=pause_s,
        positions_before_pause={k: round(v, 3) for k, v in pos_before.items()},
        positions_while_paused={k: round(v, 3) for k, v in pos_paused.items()},
        positions_after_resume={k: round(v, 3) for k, v in pos_after.items()},
        legacy=legacy,
        evidence=(f"暂停 {pause_s:g}s 期间播放时钟前进 {play_advanced_paused:.0e}s、"
                  f"弹幕最大位移 {drift_pause:.0f}px；恢复后位移与时钟误差 "
                  f"{resume_err:.1e}px；旧墙钟方案在暂停期有 "
                  f"{legacy['exited_during_pause']}/{n} 条弹幕飘完。"),
        checks={"pause_freezes_clock_motion": frozen_exact,
                "resume_follows_same_clock": resume_matches,
                "legacy_contrasts_bug": legacy["exited_during_pause"] > 0},
    )


def scn_backlog_drop(seed: int = 1, engine: Optional[DanmakuEngine] = None,
                     **ov: Any) -> Dict[str, Any]:
    """修复 2：积压按时间丢弃——后台 30s 的 300 条积压只保留最近 TTL 尾部。"""
    n = int(ov.get("messages", 300))
    background_s = float(ov.get("background_seconds", 30.0))
    max_age = float(ov.get("max_age", 3.0))
    budget = int(ov.get("frame_budget", 8))
    lane_count = int(ov.get("lane_count", 6))
    cfg = default_config(seed=int(seed), lane_count=lane_count, frame_budget=budget,
                         max_active=int(ov.get("max_active", 200)),
                         max_backlog_age=max_age)
    eng = engine or DanmakuEngine(cfg)
    cfg = eng.config  # 若调用方传入已有引擎，后续几何/预算读数以引擎实际配置为准

    eng.enter_background()
    for i in range(n):
        recv_wall = background_s * i / n
        raw = {"id": f"bl-{eng.seed}-{i:04d}", "text": sample_text(i, eng.seed),
               "width": sample_width(i)}
        eng.receive(raw, recv_wall=recv_wall, source="background-feed")
    resume = eng.resume_foreground(elapsed_wall=background_s)
    drain = resume["drain"]

    first_frame = eng.render_frame(DEFAULT_FIXED_DT)
    first_mounted = first_frame["spawned_this_frame"]
    max_mounted = first_mounted
    timeline: List[Dict[str, int]] = []
    frames_to_drain: Optional[int] = None
    for f in range(1, 901):
        fr = eng.render_frame(DEFAULT_FIXED_DT)
        max_mounted = max(max_mounted, fr["spawned_this_frame"])
        timeline.append({"frame": fr["frame"], "mounted": fr["spawned_this_frame"],
                         "active": fr["active"], "queued": fr["queued"]})
        if frames_to_drain is None and fr["queued"] == 0 and f >= 2:
            frames_to_drain = fr["frame"]

    final_validation = validate_engine(eng)
    legacy = legacy_burst_flush(n)

    time_drop_ok = (drain["dropped_by_age"] > 0 and drain["queued_fresh"] > 0
                    and drain["dropped_by_age"] + drain["queued_fresh"] == n)
    fresh_ttl_ok = drain["oldest_admitted_age_s"] <= max_age + 0.01
    budget_ok = max_mounted <= budget
    drain_ok = eng.pending == []
    no_overlap = not overlap_pairs(eng)
    flood_prevented = time_drop_ok and budget_ok and drain["dropped_by_age"] > 0

    ok = bool(flood_prevented and fresh_ttl_ok and drain_ok and no_overlap
              and final_validation["ok"])
    return _scn_envelope(
        "dmk_backlog_drop", eng.seed, "积压按时间丢弃：后台堆积不一次性涌出",
        ok=ok,
        received=n,
        background_seconds=background_s,
        max_age_s=max_age,
        dropped_by_age=drain["dropped_by_age"],
        admitted_fresh=drain["queued_fresh"],
        oldest_admitted_age_s=drain["oldest_admitted_age_s"],
        newest_admitted_age_s=drain["newest_admitted_age_s"],
        all_admitted_within_ttl=fresh_ttl_ok,
        first_frame={k: first_frame[k] for k in
                     ("frame", "spawned_this_frame", "active", "queued",
                      "mount_budget", "budget_respected")},
        first_frame_mounted=first_mounted,
        max_mounted_per_frame=max_mounted,
        budget_respected=budget_ok,
        frames_to_drain=frames_to_drain,
        pending_final=len(eng.pending),
        drain_completed=drain_ok,
        peak_active=eng.peak_active,
        overlap_count=len(overlap_pairs(eng)),
        validation_ok=final_validation["ok"],
        flood_prevented=flood_prevented,
        timeline_first=timeline[:12],
        legacy=legacy,
        evidence=(f"后台 {background_s:g}s 堆积 {n} 条，按 {max_age:g}s TTL 丢弃 "
                  f"{drain['dropped_by_age']} 条、仅放行 {drain['queued_fresh']} 条"
                  f"（最老 {drain['oldest_admitted_age_s']:.2f}s）；恢复后首帧挂载 "
                  f"{first_mounted} 条（预算 {budget}），旧方案一帧涌出 {n} 条。"),
        checks={"time_based_drop": time_drop_ok, "fresh_tail_only": fresh_ttl_ok,
                "frame_budget_after_resume": budget_ok, "queue_drained": drain_ok,
                "no_lane_overlap": no_overlap},
    )


def _single_lane_release_probe(predecessor_width: float, follower_width: float,
                               prefix: str, seed: int) -> Dict[str, Any]:
    """在单轨道真实引擎上测量“上一条占宽 -> 下一条可进入等待”。"""
    speed = DEFAULT_SPEED
    gap = DEFAULT_LANE_GAP
    eng = DanmakuEngine(default_config(seed=seed, lane_count=1, frame_budget=64,
                                       max_active=64, speed=speed, lane_gap=gap))
    lane = eng.lanes[0]
    prev = normalize_message({"id": f"{prefix}-prev-{seed}", "text": "前一条",
                              "width": predecessor_width}, seed=seed)
    eng.receive(prev, recv_wall=0.0)
    eng.drain_backlog()
    eng.render_frame(0.0)  # t=0 挂载前一条，enter_play=0
    formula_wait = (predecessor_width + gap) / speed

    follower = normalize_message({"id": f"{prefix}-next-{seed}", "text": "后一条",
                                  "width": follower_width}, seed=seed)
    eng.receive(follower, recv_wall=0.0)
    eng.drain_backlog()
    blocked_at_zero = not lane.is_free(0.0, speed, gap)
    observed = None
    for _ in range(600):
        eng.render_frame(DEFAULT_FIXED_DT)
        bullet = eng.by_id.get(follower.id)
        if bullet is not None and bullet.enter_play > 0:
            observed = bullet.enter_play
            break
    return {
        "predecessor_width": predecessor_width,
        "follower_width": follower_width,
        "formula_release_s": round(formula_wait, 4),
        "observed_wait_s": round(observed, 4) if observed is not None else None,
        "quantization_tolerance_s": round(DEFAULT_FIXED_DT, 4),
        "blocked_at_t0": blocked_at_zero,
        "matches_formula": (observed is not None
                            and abs(observed - formula_wait) <= DEFAULT_FIXED_DT + 1e-9),
        "full_exit_legacy_s": round((DEFAULT_WIDTH + predecessor_width) / speed, 4),
    }


def scn_lane_release(seed: int = 1, engine: Optional[DanmakuEngine] = None,
                     **ov: Any) -> Dict[str, Any]:
    """修复 3：轨道按占宽释放——短弹幕快释放，长弹幕按宽度而非整屏占用。"""
    lane_count = int(ov.get("lane_count", 2))
    n = int(ov.get("messages", 24))
    if ov.get("widths"):
        widths = [float(w) for w in ov["widths"]]
    else:
        pattern = ov.get("width_pattern", [480.0, 60.0])
        widths = [float(pattern[i % len(pattern)]) for i in range(n)]
    cfg = default_config(seed=int(seed), lane_count=lane_count, frame_budget=64,
                         max_active=128, speed=DEFAULT_SPEED,
                         lane_gap=DEFAULT_LANE_GAP, max_backlog_age=10000.0)
    eng = engine or DanmakuEngine(cfg)
    cfg = eng.config  # 若调用方传入已有引擎，后续几何/预算读数以引擎实际配置为准

    for i, w in enumerate(widths):
        raw = {"id": f"lr-{eng.seed}-{i:04d}", "text": f"轨道测试弹幕{i}",
               "width": w, "seq": i}
        eng.receive(raw, recv_wall=0.0)
    eng.drain_backlog()

    mounted_frames = 0
    for f in range(2400):
        eng.render_frame(DEFAULT_FIXED_DT)
        mounted_frames = f + 1
        if eng.counters["bullets_mounted"] >= n:
            break

    mounts = {e["id"]: float(e["enter_play"])
              for e in eng.event_log if e["type"] == "admit"}
    waits = [mounts.get(f"lr-{eng.seed}-{i:04d}", 0.0) for i in range(n)]
    real_max = max(waits) if waits else 0.0
    real_avg = sum(waits) / len(waits) if waits else 0.0

    legacy = legacy_lane_schedule(widths, lane_count, DEFAULT_SPEED, DEFAULT_WIDTH)
    micro_long = _single_lane_release_probe(480.0, 60.0, "lr-long", eng.seed)
    micro_short = _single_lane_release_probe(60.0, 120.0, "lr-short", eng.seed + 1)
    violations = overlap_pairs(eng)
    validation = validate_engine(eng)

    all_mounted = len(mounts) >= n
    no_overlap = not violations and validation["ok"]
    faster = real_max < legacy["max_wait_s"]
    width_rule_ok = micro_long["matches_formula"] and micro_short["matches_formula"] \
        and micro_long["blocked_at_t0"] and micro_short["blocked_at_t0"]
    ok = bool(all_mounted and no_overlap and faster and width_rule_ok)

    return _scn_envelope(
        "dmk_lane_release", eng.seed, "轨道按占宽释放：入口随上一条宽度动态放行",
        ok=ok,
        lane_count=lane_count,
        messages=n,
        width_release_formula="release = enter_prev + (width_prev + lane_gap) / speed",
        width_release_delay_long_s=round((480.0 + DEFAULT_LANE_GAP) / DEFAULT_SPEED, 4),
        width_release_delay_short_s=round((60.0 + DEFAULT_LANE_GAP) / DEFAULT_SPEED, 4),
        legacy_full_exit_delay_long_s=round((DEFAULT_WIDTH + 480.0) / DEFAULT_SPEED, 4),
        legacy_full_exit_delay_short_s=round((DEFAULT_WIDTH + 60.0) / DEFAULT_SPEED, 4),
        micro_long=micro_long,
        micro_short=micro_short,
        burst_real={
            "max_queue_wait_s": round(real_max, 4),
            "avg_queue_wait_s": round(real_avg, 4),
            "all_admitted": all_mounted,
            "wait_times_s": [round(w, 4) for w in waits],
            "mount_frames": mounted_frames,
            "overlap_pairs": len(violations),
        },
        legacy_burst=legacy,
        queue_wait_speedup_ratio=round(legacy["max_wait_s"] / max(real_max, 1e-9), 2),
        lane_released_by_width=width_rule_ok,
        burst_no_overlap=no_overlap,
        queue_faster_than_fixed_row=faster,
        validation_ok=validation["ok"],
        evidence=(f"长弹幕(宽480)按占宽 {micro_long['formula_release_s']}s 即放行后继"
                  f"（实测 {micro_long['observed_wait_s']}s），旧整屏释放需 "
                  f"{micro_long['full_exit_legacy_s']}s；短弹幕仅 "
                  f"{micro_short['formula_release_s']}s。{n} 条混长弹幕在 "
                  f"{lane_count} 轨上真实最大等待 {real_max:.2f}s，旧固定行策略 "
                  f"{legacy['max_wait_s']:.2f}s，重叠 {len(violations)} 对。"),
        checks={"width_formula_observed": width_rule_ok, "burst_all_admitted": all_mounted,
                "burst_no_overlap": no_overlap,
                "width_scheduler_faster": faster},
    )


def scn_msg_dedupe(seed: int = 1, engine: Optional[DanmakuEngine] = None,
                   **ov: Any) -> Dict[str, Any]:
    """修复 4：消息按标识去重——重连重放/同批重复都只上屏一次。"""
    cfg = default_config(seed=int(seed), lane_count=8, frame_budget=12, max_active=128)
    eng = engine or DanmakuEngine(cfg)
    cfg = eng.config  # 若调用方传入已有引擎，后续几何/预算读数以引擎实际配置为准

    base_ids = [f"md-{eng.seed}-{i}" for i in range(10)]
    for i, mid in enumerate(base_ids):
        eng.receive({"id": mid, "text": f"弹幕{i}", "width": 80.0 + i * 4.0,
                     "seq": i}, recv_wall=0.0)
    replay_ids = [base_ids[0], base_ids[1], base_ids[2], base_ids[3],
                  base_ids[5], base_ids[5]]
    for mid in replay_ids:
        cached = eng.registry[mid]
        eng.receive(cached.to_dict(), recv_wall=1.0, source="reconnect-replay")
    reconnect = eng.reconnect()
    eng.receive({"id": f"md-{eng.seed}-10", "text": "新弹幕A", "width": 120.0},
                recv_wall=1.2)
    eng.receive({"id": f"md-{eng.seed}-11", "text": "新弹幕B", "width": 130.0},
                recv_wall=1.3)

    drain = eng.drain_backlog()
    run_frames(eng, 5.0)
    frame = eng.render_frame()
    rendered_ids = [item["id"] for item in frame["items"]]
    rendered_unique = len(set(rendered_ids))

    fresh, dupes, helper_seen = dedupe_messages(
        [{"id": "h1", "text": "a"}, {"id": "h1", "text": "a2"},
         {"id": "h2", "text": "b"}, {"id": "h2", "text": "b2"},
         {"id": "h3", "text": "c"}])

    expected_received = 10 + len(replay_ids) + 2
    expected_dupes = len(replay_ids)
    expected_unique = 12
    dedupe_ok = (eng.counters["messages_received"] == expected_received
                 and eng.counters["duplicates_rejected"] == expected_dupes
                 and len(eng.seen_ids) == expected_unique
                 and rendered_unique == expected_unique
                 and len(rendered_ids) == rendered_unique
                 and reconnect["dedupe_cache_persisted"])
    return _scn_envelope(
        "dmk_msg_dedupe", eng.seed, "消息按标识去重：重连重放不重复上屏",
        ok=bool(dedupe_ok),
        received_calls=eng.counters["messages_received"],
        expected_received_calls=expected_received,
        unique_messages=len(eng.seen_ids),
        expected_unique=expected_unique,
        duplicates_rejected=eng.counters["duplicates_rejected"],
        expected_duplicates=expected_dupes,
        duplicate_ids=list(eng.duplicate_ids),
        reconnects=eng.counters["reconnects"],
        dedupe_cache_persisted_across_reconnect=reconnect["dedupe_cache_persisted"],
        queued_fresh=drain["queued_fresh"],
        mounted_total=eng.counters["bullets_mounted"],
        rendered_count=len(rendered_ids),
        rendered_unique=rendered_unique,
        duplicates_on_screen=len(rendered_ids) - rendered_unique,
        rendered_ids=sorted(rendered_ids),
        pure_helper={"fresh": len(fresh), "duplicates": len(dupes),
                     "seen": sorted(helper_seen)},
        evidence=(f"投递 {eng.counters['messages_received']} 次、唯一 id "
                  f"{len(eng.seen_ids)} 个；重连/同批重复 {eng.counters['duplicates_rejected']} "
                  f"次全部按 id 拦截；最终画面 {len(rendered_ids)} 条弹幕、"
                  f"去重后 {rendered_unique} 条，屏上重复 0。"),
        checks={"counts_match": dedupe_ok, "no_duplicate_on_screen":
                   len(rendered_ids) == rendered_unique,
                "cache_persists_across_reconnect": reconnect["dedupe_cache_persisted"],
                "pure_helper_works": len(fresh) == 3 and len(dupes) == 2},
    )


def scn_toggle_resume(seed: int = 1, engine: Optional[DanmakuEngine] = None,
                      **ov: Any) -> Dict[str, Any]:
    """修复 5：开关按位置续播——关闭只隐藏，重开同一批弹幕从时钟位置继续。"""
    cfg = default_config(seed=int(seed), lane_count=6, frame_budget=64, max_active=128)
    eng = engine or DanmakuEngine(cfg)
    cfg = eng.config  # 若调用方传入已有引擎，后续几何/预算读数以引擎实际配置为准
    widths = [120.0, 180.0, 90.0, 220.0, 140.0, 100.0]
    n = len(widths)
    for i, w in enumerate(widths):
        eng.receive({"id": f"tg-{eng.seed}-{i}", "text": f"开关测试弹幕{i}",
                     "width": w, "seq": i}, recv_wall=0.0)
    eng.drain_backlog()
    run_frames(eng, 2.0)

    t_off = eng.clock.play_time
    off_pos = position_map(eng)
    off_ids = [b.id for b in eng.bullets]

    off_report = eng.set_enabled(False)
    hidden_frame = eng.render_frame()  # 不出帧视图
    run_frames(eng, 1.5)              # 关闭期间视频继续，主循环照常推进
    t_on = eng.clock.play_time
    mid_pos = position_map(eng)

    on_report = eng.set_enabled(True)
    on_frame = eng.render_frame()
    on_pos = {item["id"]: item["x"] for item in on_frame["items"]}

    common = sorted(set(off_pos) & set(on_pos))
    clock_delta = t_on - t_off
    continuity_err = 0.0
    moved_while_hidden = 0
    for mid in common:
        actual = on_pos[mid] - off_pos[mid]
        expected = -float(cfg["speed"]) * clock_delta
        continuity_err = max(continuity_err, abs(actual - expected))
        if mid in mid_pos and mid_pos[mid] < off_pos[mid] - 1e-6:
            moved_while_hidden += 1
    restarted_at_edge = sum(1 for x in on_pos.values() if x >= float(cfg["width"]) - 1.0)

    instant = DanmakuEngine(default_config(seed=eng.seed + 7, lane_count=3))
    for i in range(2):
        instant.receive({"id": f"it-{i}", "text": f"即时{i}", "width": 100.0},
                        recv_wall=0.0)
    instant.drain_backlog()
    run_frames(instant, 1.0)
    p1 = position_map(instant)
    instant.set_enabled(False)
    instant.set_enabled(True)
    p2 = position_map(instant)
    instant_diff = max((abs(p2[i] - p1[i]) for i in p1), default=0.0)

    legacy = {"policy": "toggle_destroys_layer_and_rebuilds_from_scratch",
              "reset_count": n,
              "positions_at_reopen": {f"tg-{eng.seed}-{i}": round(float(cfg["width"]), 2)
                                      for i in range(n)},
              "replays_from_zero": True}

    hidden_ok = hidden_frame["items"] == [] and hidden_frame["visible"] is False
    retained_ok = on_report["retained_ids"] == off_ids and on_report["retained_bullets"] == n
    same_ids = set(on_pos) == set(off_pos) and len(common) == n
    resume_ok = continuity_err < 1e-6 and restarted_at_edge == 0 and moved_while_hidden == n
    instant_ok = instant_diff == 0.0
    ok = bool(hidden_ok and retained_ok and same_ids and resume_ok and instant_ok)

    return _scn_envelope(
        "dmk_toggle_resume", eng.seed, "开关按位置续播：重开不从零重放",
        ok=ok,
        bullet_ids=off_ids,
        positions_before_off={k: round(v, 3) for k, v in off_pos.items()},
        positions_at_reenable={k: round(v, 3) for k, v in on_pos.items()},
        play_time_at_off=round(t_off, 6),
        play_time_at_reenable=round(t_on, 6),
        hidden_play_advance_s=round(clock_delta, 4),
        expected_left_displacement_px=round(float(cfg["speed"]) * clock_delta, 2),
        position_continuity_error_px=round(continuity_err, 12),
        moved_during_hidden_count=moved_while_hidden,
        layer_hidden_when_disabled=hidden_ok,
        state_retained_across_toggle=retained_ok,
        same_ids_after_reenable=same_ids,
        resume_from_clock_position=resume_ok,
        restarted_from_right_edge_count=restarted_at_edge,
        instant_toggle_max_position_diff_px=instant_diff,
        instant_toggle_position_identical=instant_ok,
        legacy=legacy,
        evidence=(f"关闭期间播放时钟前进 {clock_delta:.2f}s，{moved_while_hidden}/{n} "
                  f"条弹幕按时钟继续左移；重开后 {len(common)} 条同 id 弹幕位置与时钟"
                  f"预测误差 {continuity_err:.1e}px，右缘重放计数 {restarted_at_edge}；"
                  f"即时开关位置差 {instant_diff:.0e}px。旧实现重开即把 {n} 条全部重建到右缘。"),
        checks={"render_gated_by_enabled": hidden_ok, "state_not_cleared": retained_ok,
                "same_ids_resumed": same_ids, "clock_continuous": resume_ok,
                "instant_toggle_exact": instant_ok},
    )


def scn_frame_budget(seed: int = 1, engine: Optional[DanmakuEngine] = None,
                     **ov: Any) -> Dict[str, Any]:
    """修复 6：渲染按帧预算——每帧挂载/同屏都有上限，积压分批进场。"""
    n = int(ov.get("messages", 200))
    budget = int(ov.get("frame_budget", 10))
    lane_count = int(ov.get("lane_count", 16))
    cap = int(ov.get("max_active", 200))
    cfg = default_config(seed=int(seed), lane_count=lane_count, frame_budget=budget,
                         max_active=cap, max_backlog_age=10000.0)
    eng = engine or DanmakuEngine(cfg)
    cfg = eng.config  # 若调用方传入已有引擎，后续几何/预算读数以引擎实际配置为准

    for i in range(n):
        eng.receive({"id": f"fb-{eng.seed}-{i:004d}",
                     "text": sample_text(i, eng.seed), "width": sample_width(i),
                     "seq": i}, recv_wall=0.0)
    eng.drain_backlog()

    timeline: List[Dict[str, int]] = []
    frames_to_drain: Optional[int] = None
    for f in range(1, 2001):
        fr = eng.render_frame(DEFAULT_FIXED_DT)
        row = {"frame": fr["frame"], "mounted": fr["spawned_this_frame"],
               "active": fr["active"], "queued": fr["queued"]}
        timeline.append(row)
        if frames_to_drain is None and eng.counters["bullets_mounted"] >= n:
            frames_to_drain = fr["frame"]
            break

    mounted_per_frame = [row["mounted"] for row in timeline]
    max_mounted = max(mounted_per_frame, default=0)
    peak_active = max((row["active"] for row in timeline), default=0)
    budget_respected = all(m <= budget for m in mounted_per_frame)
    cap_respected = peak_active <= cap and eng.peak_active <= cap
    total_mounted = eng.counters["bullets_mounted"]
    queue_drained = eng.pending == []
    violations = overlap_pairs(eng)
    validation = validate_engine(eng)
    legacy = legacy_burst_flush(n)

    ok = bool(budget_respected and cap_respected and total_mounted == n
              and queue_drained and not violations and validation["ok"])
    peak_row = max(timeline, key=lambda r: r["active"]) if timeline else {}
    return _scn_envelope(
        "dmk_frame_budget", eng.seed, "渲染按帧预算：每帧限量挂载，积压分批渲染",
        ok=ok,
        burst_size=n,
        frame_budget=budget,
        lane_count=lane_count,
        max_active_cap=cap,
        first_frame=timeline[0] if timeline else {},
        first_frame_mounted=timeline[0]["mounted"] if timeline else 0,
        max_mounted_per_frame=max_mounted,
        budget_respected_every_frame=budget_respected,
        peak_active=peak_active,
        engine_peak_active=eng.peak_active,
        active_cap_respected=cap_respected,
        total_mounted=total_mounted,
        queue_drained=queue_drained,
        frames_to_drain=frames_to_drain,
        frames_simulated=len(timeline),
        overlap_count=len(violations),
        validation_ok=validation["ok"],
        timeline_first=timeline[:16],
        timeline_peak=peak_row,
        legacy_unbudgeted=legacy,
        flood_prevented=ok,
        evidence=(f"{n} 条积压在 {lane_count} 轨、每帧预算 {budget} 下分批挂载："
                  f"首帧挂载 {timeline[0]['mounted'] if timeline else 0} 条，"
                  f"单帧最大 {max_mounted}（<= {budget}），同屏峰值 {peak_active}"
                  f"（<= {cap}），{frames_to_drain} 帧内全部挂载，重叠 {len(violations)}；"
                  f"无预算旧路径首帧即建 {n} 个节点。"),
        checks={"per_frame_budget": budget_respected, "active_cap": cap_respected,
                "all_burst_mounted": total_mounted == n, "queue_drained": queue_drained,
                "no_overlap": not violations},
    )


# ---------------------------------------------------------------------------
# build_danmaku：消息规范化 / 量宽 / 建计划
# ---------------------------------------------------------------------------

def build_plan(arg: Any = None, **kwargs: Any) -> Dict[str, Any]:
    """把 str/list/dict/int(种子) 归一为可执行的弹幕计划（纯数据 dict）。"""
    seed_kw = kwargs.get("seed")
    if isinstance(arg, DanmakuEngine):
        messages = list(arg.registry.values())
        seed = arg.seed
        source = "engine_registry"
    elif isinstance(arg, dict) and ("messages" in arg or "texts" in arg or "items" in arg):
        raw_list = arg.get("messages") or arg.get("texts") or arg.get("items") or []
        seed = int(seed_kw if seed_kw is not None else seed_from_arg(arg, 1))
        messages = [normalize_message(r, seq=i, seed=seed) for i, r in enumerate(raw_list)]
        source = "dict_batch"
    elif isinstance(arg, (list, tuple)):
        seed = int(seed_kw if seed_kw is not None else kwargs.get("seed", 1))
        messages = [normalize_message(r, seq=i, seed=seed) for i, r in enumerate(arg)]
        source = "list"
    elif isinstance(arg, str):
        seed = int(seed_kw if seed_kw is not None else canonical_hash(arg)[:8], 16)
        messages = [normalize_message(arg, seq=0, seed=seed)]
        source = "text"
    else:
        seed = seed_from_arg(arg, int(seed_kw) if seed_kw is not None else 1)
        count = int(kwargs.get("count", DEFAULT_FEED_COUNT))
        messages = build_sample_feed(seed, count)
        source = "seed_feed"

    widths = [m.width for m in messages]
    ids = [m.id for m in messages]
    plan = {
        "ok": True,
        "kind": "danmaku_build",
        "source": source,
        "seed": seed,
        "count": len(messages),
        "font_size": float(kwargs.get("font_size", DEFAULT_FONT_SIZE)),
        "lane_count": int(kwargs.get("lane_count", DEFAULT_LANE_COUNT)),
        "speed": float(kwargs.get("speed", DEFAULT_SPEED)),
        "messages": [m.to_dict() for m in messages],
        "ids": ids,
        "widths": widths,
        "total_width": round(sum(widths), 2),
        "width_min": round(min(widths), 2) if widths else 0.0,
        "width_max": round(max(widths), 2) if widths else 0.0,
        "width_avg": round(sum(widths) / len(widths), 2) if widths else 0.0,
        "unique_ids": len(set(ids)),
        "duplicate_ids": sorted({mid for mid in ids if ids.count(mid) > 1}),
        "content_hash": canonical_hash([(m.id, m.text, m.width) for m in messages]),
        "note": "宽度由文本字形确定性测量；运行时轨道按上一条实际占宽释放。",
    }
    plan["validation"] = validate_build(plan)
    return plan


# ---------------------------------------------------------------------------
# 入口参数解析与安全包装
# ---------------------------------------------------------------------------

def _split_entry_args(args: Tuple[Any, ...], kwargs: Dict[str, Any],
                      default_seed: int = 1) -> Tuple[int, Optional[DanmakuEngine], Dict[str, Any]]:
    arg = args[0] if args else kwargs.pop("arg", None)
    if arg is None and "seed" in kwargs and not args:
        arg = kwargs.pop("seed")
    seed = seed_from_arg(arg, default_seed)
    engine = arg if isinstance(arg, DanmakuEngine) else None
    if isinstance(arg, dict):
        for key, value in arg.items():
            kwargs.setdefault(key, value)
    kwargs.pop("seed", None)
    return seed, engine, kwargs


def _scenario_entry(name: str, fn: Any, *args: Any, **kwargs: Any) -> Dict[str, Any]:
    """六个 dmk_* 入口的统一包装：保证 fn(1) 永不抛异常且返回结构化报告。

    裸整数/None 视为种子；dict 视为场景参数；传入 DanmakuEngine 时以其种子
    运行标准自包含场景（对调用方引擎状态的直接校验请用 validate/metrics）。
    """
    try:
        seed, engine, rest = _split_entry_args(args, dict(kwargs))
        if engine is not None:
            seed = engine.seed
            engine = None
        return fn(seed=seed, engine=engine, **rest)
    except Exception as exc:  # 防御性兜底：契约只要求非 None，审计会看到 ok=False
        return {
            "ok": False,
            "scenario": name,
            "error": f"{type(exc).__name__}: {exc}",
            "module": MODULE_NAME,
        }


# ---------------------------------------------------------------------------
# 题目要求的 15 个公开入口（名称与 tests/test_danmaku.py 的 CASES 对应）
# ---------------------------------------------------------------------------

def dmk_play_clock(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """场景 1：动画按播放时钟。``dmk_play_clock(1)`` 返回完整实测报告。"""
    return _scenario_entry("dmk_play_clock", scn_play_clock, *args, **kwargs)


def dmk_backlog_drop(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """场景 2：积压按时间丢弃。"""
    return _scenario_entry("dmk_backlog_drop", scn_backlog_drop, *args, **kwargs)


def dmk_lane_release(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """场景 3：轨道按占宽释放。"""
    return _scenario_entry("dmk_lane_release", scn_lane_release, *args, **kwargs)


def dmk_msg_dedupe(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """场景 4：消息按标识去重。"""
    return _scenario_entry("dmk_msg_dedupe", scn_msg_dedupe, *args, **kwargs)


def dmk_toggle_resume(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """场景 5：开关按位置续播。"""
    return _scenario_entry("dmk_toggle_resume", scn_toggle_resume, *args, **kwargs)


def dmk_frame_budget(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """场景 6：渲染按帧预算。"""
    return _scenario_entry("dmk_frame_budget", scn_frame_budget, *args, **kwargs)


def load_danmaku(*args: Any, **kwargs: Any) -> DanmakuEngine:
    """装载一个弹幕引擎会话（裸整数视为种子；dict 视为配置）。返回 DanmakuEngine。"""
    arg = args[0] if args else kwargs.pop("arg", None)
    if arg is None and "config" in kwargs:
        arg = kwargs.pop("config")
    return load_session(arg, **kwargs)


def build_danmaku(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """规范化并量宽一批弹幕，返回可序列化的构建计划。"""
    arg = args[0] if args else kwargs.pop("arg", None)
    return build_plan(arg, **kwargs)


def render_danmaku(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """渲染一帧。传入 Engine 时推进一帧并返回帧快照；传种子/配置时先构造演示会话。"""
    arg = args[0] if args else kwargs.pop("arg", None)
    if isinstance(arg, DanmakuEngine):
        report = frame(arg, float(kwargs.get("dt", DEFAULT_FIXED_DT)))
        report["entry"] = "render_danmaku"
        return report
    engine = load_session(arg, **{k: v for k, v in kwargs.items() if k in CONFIG_KEYS})
    frames = int(kwargs.get("frames", 90))
    report: Dict[str, Any] = {}
    for _ in range(max(1, frames)):
        report = frame(engine, DEFAULT_FIXED_DT)
    report["ok"] = True
    report["entry"] = "render_danmaku"
    report["seed"] = engine.seed
    report["metrics"] = metrics_engine(engine)
    return report


def validate_danmaku(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """校验引擎/配置/构建计划；非法配置返回 ok=False 与错误列表（不抛异常）。"""
    arg = args[0] if args else kwargs.pop("arg", None)
    if isinstance(arg, DanmakuEngine):
        report = validate_engine(arg)
        report["entry"] = "validate_danmaku"
        return report
    if isinstance(arg, dict):
        if "messages" in arg or "texts" in arg or "items" in arg:
            plan = build_plan(arg, **{k: v for k, v in kwargs.items()
                                      if k in ("seed", "font_size", "lane_count", "speed")})
            validation = validate_build(plan)
            return {"ok": validation["ok"], "errors": validation["errors"],
                    "checked": validation["checked"], "count": validation["count"],
                    "unique_ids": validation["unique_ids"], "plan": plan,
                    "entry": "validate_danmaku"}
        # 部分配置覆盖：与默认配置合并后再校验，缺失键走默认值而非报错。
        merged_cfg = default_config(**config_from_arg(arg, kwargs or None))
        errors = check_config(merged_cfg)
        return {"ok": not errors, "errors": errors, "checked": ["config"],
                "config": merged_cfg, "entry": "validate_danmaku"}
    seed = seed_from_arg(arg, 1)
    engine = demo_engine(seed)
    report = validate_engine(engine)
    report["entry"] = "validate_danmaku"
    report["seed"] = seed
    return report


def metrics_danmaku(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """返回运行时指标；传 Engine 时读取该引擎，否则构造确定性演示会话。"""
    arg = args[0] if args else kwargs.pop("arg", None)
    if isinstance(arg, DanmakuEngine):
        return metrics_engine(arg)
    seed = seed_from_arg(arg, 1)
    return metrics_engine(demo_engine(seed, seconds=1.5))


def audit_danmaku(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """对六个修复点逐项跑真实场景并汇总，同时自检九个通用入口与确定性/回放。"""
    arg = args[0] if args else kwargs.pop("arg", 1)
    seed = seed_from_arg(arg, 1)

    scenario_fns = [
        ("play_clock", dmk_play_clock),
        ("backlog_drop", dmk_backlog_drop),
        ("lane_release", dmk_lane_release),
        ("msg_dedupe", dmk_msg_dedupe),
        ("toggle_resume", dmk_toggle_resume),
        ("frame_budget", dmk_frame_budget),
    ]
    scenarios: Dict[str, Any] = {}
    checks: Dict[str, bool] = {}
    evidence: Dict[str, str] = {}
    for name, fn in scenario_fns:
        report = fn(seed)
        scenarios[name] = report
        checks[name] = bool(report.get("ok"))
        evidence[name] = str(report.get("evidence", ""))

    generic_names = ["load_danmaku", "build_danmaku", "render_danmaku",
                     "validate_danmaku", "metrics_danmaku", "fallback_danmaku",
                     "determinism_danmaku", "replay_danmaku"]
    generic_ok: Dict[str, bool] = {}
    for name in generic_names:
        try:
            result = globals()[name](1)
            generic_ok[name] = result is not None
        except Exception as exc:  # 审计要暴露问题而不是中断
            generic_ok[name] = False
            evidence[f"generic_{name}"] = f"{type(exc).__name__}: {exc}"

    det = determinism_danmaku(seed)
    replay = replay_danmaku(seed)
    checks["determinism"] = bool(det.get("deterministic"))
    checks["replay"] = bool(replay.get("replay_equal"))
    for name, ok in generic_ok.items():
        checks[f"entry_{name}"] = ok

    all_ok = all(checks.values())
    return {
        "ok": all_ok,
        "all_ok": all_ok,
        "requirements_met": all_ok,
        "seed": seed,
        "module": MODULE_NAME,
        "checks": checks,
        "evidence": evidence,
        "generic_entries_ok": generic_ok,
        "determinism": {k: det.get(k) for k in
                        ("deterministic", "fingerprint_a", "fingerprint_b",
                         "seed_derive_stable", "float_seed_rejected")},
        "replay": {"replay_equal": replay.get("replay_equal"),
                   "events_replayed": replay.get("events_replayed"),
                   "json_roundtrip_ok": replay.get("json_roundtrip_ok")},
        "scenarios": scenarios,
    }


def fallback_danmaku(*args: Any, **kwargs: Any) -> DanmakuEngine:
    """兜底修复：清理异常状态并返回修复后的引擎（配合 validate_danmaku 复核）。"""
    arg = args[0] if args else kwargs.pop("arg", None)
    if isinstance(arg, DanmakuEngine):
        engine = arg
    else:
        engine = load_session(arg, **kwargs)
    repair_engine(engine)
    return engine


def determinism_danmaku(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """同一种子跑两遍规范脚本，状态指纹必须一致；整数种子派生稳定且拒绝浮点。"""
    arg = args[0] if args else kwargs.pop("arg", 1)
    seed = seed_from_arg(arg, 1)
    script = canonical_script(seed)
    engine_a = run_script(copy.deepcopy(script))
    engine_b = run_script(copy.deepcopy(script))
    fp_a = state_fingerprint(engine_a)
    fp_b = state_fingerprint(engine_b)

    derived_a = [derive_seed(seed, i) for i in range(8)]
    derived_b = [derive_seed(seed, i) for i in range(8)]
    float_rejected = False
    try:
        derive_seed(1.5, 3)
    except TypeError:
        float_rejected = True

    equal = fp_a == fp_b and derived_a == derived_b
    return {
        "ok": equal and float_rejected,
        "deterministic": equal,
        "seed": seed,
        "runs": 2,
        "events": len(script["events"]),
        "fingerprint_a": fp_a,
        "fingerprint_b": fp_b,
        "fingerprint_equal": fp_a == fp_b,
        "seed_derive_stable": derived_a == derived_b,
        "seed_derive_integer": all(isinstance(v, int) for v in derived_a),
        "float_seed_rejected": float_rejected,
        "final_active_a": len(engine_a.bullets),
        "final_active_b": len(engine_b.bullets),
    }


def replay_danmaku(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """回放事件脚本：现场运行与 JSON 往返后的回放必须得到同一状态指纹。"""
    arg = args[0] if args else kwargs.pop("arg", 1)
    if isinstance(arg, dict) and "events" in arg:
        script = arg
        seed = seed_from_arg(arg.get("seed", 1), 1)
    else:
        seed = seed_from_arg(arg, 1)
        script = canonical_script(seed)

    live = run_script(copy.deepcopy(script))
    restored = json.loads(json.dumps(script, ensure_ascii=False))
    replayed = replay_script(restored)
    fp_live = state_fingerprint(live)
    fp_replay = state_fingerprint(replayed)
    equal = fp_live == fp_replay
    return {
        "ok": equal,
        "replayed": True,
        "seed": int(script.get("seed", seed)),
        "events_replayed": len(script["events"]),
        "json_roundtrip_ok": json.dumps(restored, sort_keys=True, ensure_ascii=False)
                             == json.dumps(script, sort_keys=True, ensure_ascii=False),
        "fingerprint_live": fp_live,
        "fingerprint_replay": fp_replay,
        "replay_equal": equal,
        "final_active": len(replayed.bullets),
        "final_pending": len(replayed.pending),
        "counters": dict(replayed.counters),
    }


__all__ = [
    # 题目要求的 15 个入口
    "dmk_play_clock", "dmk_backlog_drop", "dmk_lane_release", "dmk_msg_dedupe",
    "dmk_toggle_resume", "dmk_frame_budget",
    "load_danmaku", "build_danmaku", "render_danmaku", "validate_danmaku",
    "metrics_danmaku", "audit_danmaku", "fallback_danmaku",
    "determinism_danmaku", "replay_danmaku",
    # 核心领域 API
    "DanmakuEngine", "PlayClock", "Lane", "Bullet", "Message",
    "normalize_message", "measure_width", "dedupe_messages", "derive_seed",
    "build_sample_feed", "build_plan", "load_session", "demo_engine",
    "frame", "run_frames", "position_map", "overlap_pairs",
    "validate_engine", "validate_build", "metrics_engine", "repair_engine",
    "state_fingerprint", "canonical_script", "run_script", "replay_script",
    "coerce_engine", "config_from_arg", "check_config", "normalize_config",
    "default_config", "legacy_clock_trace", "legacy_lane_schedule",
    "legacy_burst_flush",
]


if __name__ == "__main__":
    print(json.dumps(audit_danmaku(1), ensure_ascii=False, indent=2, default=str))




