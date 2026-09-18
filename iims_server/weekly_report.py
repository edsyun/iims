# iims_server/weekly_report.py
"""周巡检报告的**装配**：窗口、取数口径、四张表的数据。

为什么装配不放进 `reporter/`：那个包的既有边界是**纯渲染**
（`html_report.generate_monitoring_report` 只吃一个 plain list，自己不碰 DB）。装配要读 DAO、
要用阈值结论，属于应用层。

窗口口径：**上一个完整自然周**（周一 00:00 → 下周一 00:00，**左闭右开**）。所有时间文本都走
``models.now_text()``（本地时区、秒精度、带偏移），窗口比较沿用既有的**字符串比较**口径。

只统计**已启用**主机（停用 = 不纳入巡检范围）；窗口内没采到指标的主机**仍然出行**，
值显示「未采集」——"这台机器这周没数据"本身就是要看见的信息。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from .models import now_text

__all__ = ["WeeklyWindow", "resolve_week"]


@dataclass(frozen=True)
class WeeklyWindow:
    """一个**完整自然周**；``start`` 左闭、``end`` 右开（都是 ``now_text`` 口径）。"""

    monday: date
    start: str
    end: str
    label: str


def _window_for(monday: date) -> WeeklyWindow:
    start = datetime.combine(monday, time.min).astimezone()
    end = start + timedelta(days=7)
    return WeeklyWindow(
        monday=monday,
        start=now_text(start),
        end=now_text(end),
        label=f"{monday.isoformat()} ~ {(monday + timedelta(days=6)).isoformat()}",
    )


def resolve_week(raw: str | None, *, now: datetime | None = None) -> WeeklyWindow:
    """把 ``?week=`` 解析成窗口；**缺省/非法一律回落"上一个完整自然周"**。

    ``?week=YYYY-MM-DD`` 取**该日期所在的那一周**（归一化到周一），包括本周与未来周——
    这是刻意的：报告头永远写出解析后的**具体区间**，所以"导出了半周/空周"是看得见的，
    不会让人误以为拿到了完整周。参数写坏时**不 422**：这是给浏览器看的下载口，
    给"最近一个完整周"远比给一个框架 JSON 报错有用（与 ``?sort=`` / ``?days=`` 同一条收口原则）。
    """
    current = (now or datetime.now()).astimezone()
    this_monday = current.date() - timedelta(days=current.weekday())

    if raw:
        try:
            picked = date.fromisoformat(raw.strip())
        except ValueError:
            picked = None
        if picked is not None:
            return _window_for(picked - timedelta(days=picked.weekday()))

    return _window_for(this_monday - timedelta(days=7))
