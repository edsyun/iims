# iims_server/notify_policy.py
"""项目级**消息推送开关**的判定层（迁移 0048，2026-12-08）。

**为什么单独一层**：三条通知链路（`notify.run_completed` / `ops_todo_notify` /
`sync_check`）都要回答同一个问题——"这个项目的这类消息要不要发"。判定逻辑只有
几行，但**失败方向**必须三处一致：查不到项目、JSON 坏、列缺失，一律**放行**
（fail-open），否则一个坏字段就能让运维再也收不到告警。

**口径（与 `models._parse_notify_scenes` 对齐）**：
- 开关只控制"是否推送"，**不控制"是否生成"**——报告、待办行、告警记录照常落库，
  关掉推送后仍可在页面上看到全部事实。
- 三个场景：`run_failure` / `ops_todo` / `sync_check`（`models.NOTIFY_SCENES`）。
- 全关是**合法**配置（项目静默）。

**不做的事**：不读环境变量（部署级开关仍由 `IIMS_FEISHU_RUN_FORMAT` /
SMTP 配置决定，见 `notify.py`）、不发消息、不记审计。
"""

from __future__ import annotations

import logging
import sqlite3

__all__ = ["SCENE_LABELS", "scene_enabled"]

_logger = logging.getLogger(__name__)

#: 场景 → 中文名。日志里用中文，便于运维在 `grep 未推送` 时直接看懂是哪一类。
SCENE_LABELS = {
    "run_failure": "巡检异常",
    "ops_todo": "运维待办",
    "sync_check": "数据对账",
}


def scene_enabled(slug: str, scene: str, *, conn: sqlite3.Connection) -> bool:
    """该项目是否允许推送 ``scene`` 这一类消息。

    Args:
        slug: 项目 slug（`project.slug`）。
        scene: 场景 key，取值见 `models.NOTIFY_SCENES`。
        conn: 调用方的数据库连接（与三条链路各自的连接同一条，不新开）。

    Returns:
        ``True`` = 允许推送。**任何异常 / 查不到项目都返回 True**（fail-open）：
        漏发一条告警的代价远大于多发一条，且"读配置失败"不该变成"永久静默"。
    """
    from .models import NOTIFY_SCENES, _parse_notify_scenes

    if scene not in NOTIFY_SCENES:
        # 编程错误（拼错 key）不该静默吞掉消息：记一条 warning 后放行。
        _logger.warning("未知的推送场景 %r，按放行处理", scene)
        return True
    try:
        row = conn.execute(
            "SELECT notify_scenes_json FROM project WHERE slug = ?", (slug,)
        ).fetchone()
    except sqlite3.Error as exc:
        _logger.warning("读取项目推送配置失败（项目=%s，按放行处理）：%s", slug, exc)
        return True
    if row is None:
        # 项目还没落库（如配置包导入的中间态）：放行，与"没有配置 = 全开"一致。
        return True
    try:
        scenes = _parse_notify_scenes(row["notify_scenes_json"])
    except (IndexError, KeyError):
        # 列不存在（迁移未跑到的极老库）：放行。
        return True
    return scene in scenes
