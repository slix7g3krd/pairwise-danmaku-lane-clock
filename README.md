# pairwise-danmaku-lane-clock

## 领域

应用开发

## 主题

弹幕轨道与播放时钟

## 说明

动画按播放时钟、轨道按占宽释放、消息按标识去重；并补齐积压按时间丢弃、
开关按位置续播、渲染按帧预算三项机制。六项修复全部落在
`mobile/danmaku.py` 的真实主流水线（接收 → 去重 → 积压排空 → 宽度选轨 →
帧预算挂载 → 时钟驱动渲染）上，`dmk_*` 六个场景入口驱动同一个
`DanmakuEngine`，报告数字均为仿真实测，另附旧缺陷策略的对照计算。

## 目录

- `mobile/__init__.py`
- `mobile/danmaku.py`：弹幕引擎与 15 个入口（6 个修复场景 + 9 个通用入口）
- `tests/test_danmaku.py`：15 个参数化契约用例（`fn(1)` 返回非 None）
- `tests/test_six_fixes.py`：六个修复点的端到端行为回归（39 个用例）
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

当前状态：契约用例 15 个 + 行为回归 39 个，共 54 个全部通过
（仅依赖 Python 标准库，Python 3.14 / pytest 9 验证）。

总审计（六项修复 + 通用入口 + 确定性 + 回放，16 项检查）：

```bash
python -c "from mobile.danmaku import audit_danmaku; print(audit_danmaku(1)['all_ok'])"
python mobile/danmaku.py   # 打印完整审计 JSON
```

## 六项修复与代码位置

1. 动画按播放时钟：`PlayClock`（`mobile/danmaku.py`）只在 `playing` 时按固定
   步长推进 `play_time`；`Bullet.x_at` 是播放时钟的纯函数
   `x = spawn_x - speed*(play_time - enter_play)`（`spawn_x` 为画布右缘）。
   暂停后位移逐位冻结。
   场景：`dmk_play_clock` / `scn_play_clock`。
2. 积压按时间丢弃：`DanmakuEngine.drain_backlog` 按 `max_backlog_age`
   对带 `recv_wall` 的收件箱做 TTL 丢弃；`update` 主循环每帧自动排空，
   `resume_foreground` 回前台时立即排空。场景：`dmk_backlog_drop`。
3. 轨道按占宽释放：`Lane.release_play = last.enter_play +
   (last.width + lane_gap) / speed`；`_choose_lane` 选释放时刻最早的可进入
   轨道，短弹幕快速放行、长弹幕按实际占宽占用入口，不再等整条横跨屏幕。
   场景：`dmk_lane_release`。
4. 消息按标识去重：`DanmakuEngine.receive` 用跨重连/跨开关持久的
   `seen_ids` 按消息 `id` 去重，重复投递计入 `duplicates_rejected`。
   场景：`dmk_msg_dedupe`；纯函数 `dedupe_messages`。
5. 开关按位置续播：`DanmakuEngine.set_enabled` 只切换可见性与渲染输出，
   从不清空 `bullets/by_id/lanes`；关闭期间主循环照常推进播放时钟，重开后
   同一批弹幕位置由时钟连续给出。场景：`dmk_toggle_resume`。
6. 渲染按帧预算：`_dispatch` 每帧挂载数受 `frame_budget` 限制、同屏数受
   `max_active` 限制，溢出消息留在 `pending` 分批进场；帧报告含
   `spawned_this_frame / active / queued / budget_respected`。
   场景：`dmk_frame_budget`。

## 通用入口约定

所有入口接受宽松参数：裸整数视为确定性种子（契约测试以 `fn(1)` 调用），
dict 视为配置 / 消息批 / 事件脚本，`DanmakuEngine` 实例直接驱动。

- `load_danmaku` -> `DanmakuEngine`（装载确定性直播流）
- `build_danmaku` -> 可序列化构建计划（规范化、量宽、内容哈希）
- `render_danmaku` -> 帧快照 dict（含 `items` 与预算字段）
- `validate_danmaku` -> 不变量/配置/计划校验，非法输入返回 `ok=False`
- `metrics_danmaku` -> 运行时指标
- `audit_danmaku` -> 六项修复总审计（`all_ok`）
- `fallback_danmaku` -> 修复异常状态并返回引擎（配合 `validate_danmaku`）
- `determinism_danmaku` -> 同种子双跑指纹一致、整数种子派生稳定
- `replay_danmaku` -> 事件脚本回放与 JSON 往返指纹一致
