# pairwise-danmaku-lane-clock

## 领域

应用开发

## 主题

弹幕轨道与播放时钟

## 说明

动画按播放时钟、轨道按占宽释放、消息按标识去重。

## 目录

- `mobile/__init__.py`
- `mobile/danmaku.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_danmaku.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
