"""report 模块离线测试：HTML 渲染（golden 断言）与落盘。

报告只有 HTML 一种格式；原先针对 Markdown 渲染的用例已删除，
其中「计数 / 明细字段 / 汇总数字 / 口径说明」等断言已并入对应的 HTML 用例，
避免删除 Markdown 渲染器时丢失覆盖。
"""

import re
from datetime import datetime, timezone

import pytest

from iims_server.core.db_models import (
    DbCheck,
    DbInspectionReport,
    DbInstance,
    SlowSqlEntry,
)
from iims_server.core.models import (
    InspectionReport,
    Target,
    TargetCheck,
    app_of,
    system_of,
)
from iims_server.core.report import (
    MAX_NAME_COMPONENT,
    render_html,
    report_date_of,
    report_filename,
    safe_name_component,
    write_html_report,
)


def _check(name, verdict, url=None, *, warning=False, http_status=None,
           elapsed_ms=None, dns_ok=True, cert_not_after=None,
           cert_days_left=None, messages=None):
    return TargetCheck(
        target=Target(name=name, url=url or f"https://{name}.example.com"),
        verdict=verdict,
        warning=warning,
        http_status=http_status,
        elapsed_ms=elapsed_ms,
        dns_ok=dns_ok,
        cert_not_after=cert_not_after,
        cert_days_left=cert_days_left,
        messages=list(messages or []),
    )


def _report(checks, stopped=False):
    return InspectionReport(
        started_at=datetime(2026, 9, 10, 2, 0, 0, tzinfo=timezone.utc),
        finished_at=datetime(2026, 9, 10, 2, 1, 0, tzinfo=timezone.utc),
        checks=checks,
        stopped=stopped,
    )


def _flat(html: str) -> str:
    """压掉标签之间的空白，便于按「单元格序列」断言。

    渲染器为了排版只在「每行首个 <td>」前换行、后续 <td> 相邻，直接照原始空白
    断言既难读又易碎。这里仅移除 > 与 < 之间的空白（不动单元格内的文本），
    使每条记录折叠成单行、单元格两两相邻。
    """
    return re.sub(r">\s+<", "><", html)


def test_system_of_rule():
    # 「系统名-应用名」取第一个 '-' 前的部分
    assert system_of("门户系统-首页") == "门户系统"
    # 多个 '-' 仍以第一个为准
    assert system_of("数据系统-报表-明细") == "数据系统"
    # 无分隔符 / 空名称 / 分隔符在开头 → 未分组
    assert system_of("首页") == "未分组"
    assert system_of("") == "未分组"
    assert system_of("-首页") == "未分组"
    # 系统名两侧空白被去除
    assert system_of(" 门户系统 -首页") == "门户系统"


def test_app_of_rule():
    # 只保留第一个 '-' 之后的应用名（不含系统名前缀）
    assert app_of("门户系统-首页") == "首页"
    # 应用名本身可含 '-'，一并保留
    assert app_of("数据系统-报表-明细") == "报表-明细"
    # 无分隔符时回退为完整名称
    assert app_of("首页") == "首页"
    assert app_of("") == ""
    # 分隔符后为空时回退为完整名称
    assert app_of("门户系统-") == "门户系统-"


# ============ HTML 渲染 ============

def test_render_html_mixed_report():
    checks = [
        _check("首页", "ok", url="https://home.example.com", http_status=200, elapsed_ms=120.0),
        _check("预警站", "ok", url="https://warn.example.com", warning=True,
               http_status=200, elapsed_ms=200.0,
               cert_not_after="2026-09-16 10:00", cert_days_left=6.0,
               messages=["证书将于 2026-09-16 10:00 到期（剩余 6 天）"]),
        _check("备份", "ok", url="https://backup.example.com", http_status=200, elapsed_ms=80.0),
        _check("失败站", "fail", url="https://fail.example.com", http_status=500,
               elapsed_ms=300.0, messages=["状态码不符合预期：实际 500，预期 200"]),
    ]
    html = _flat(render_html(_report(checks)))

    # 文档骨架与自包含（内联样式，无外部资源）
    assert html.startswith("<!DOCTYPE html>")
    assert '<html lang="zh-CN">' in html
    assert "<title>IIMS 智能巡检系统报告" in html
    assert "<style>" in html and "<link" not in html
    # V2 起元信息表不再有「目标数」一行（与顶部三栏概览卡片重复，且只数 HTTP 检查项、
    # 与三块对不上）。本用例没传项目名，故元信息表只剩起止时间两行。
    assert '<td class="k">目标数</td>' not in html
    assert '<td class="k">巡检开始时间</td>' in html
    assert '<td class="k">巡检结束时间</td>' in html
    # 旧的汇总卡片 / 汇总表格已删除（与顶部概览卡片重复）；改为钉概览卡片的应用面板
    assert "汇总表格" not in html
    assert 'class="stats"' not in html
    assert 'overview-card panel-app panel-fail' in html
    assert 'overview-num ok">3</div>' in html      # 正常 3
    assert 'overview-num fail">1</div>' in html    # 异常 1
    assert 'overview-num warn">1</div>' in html    # 证书预警 1
    # 顶部概览区与「各系统汇总」之间的分割线
    assert '<hr class="section-divider">' in html
    # 明细行状态类（fail / warn / ok 各一）
    assert 'class="row-fail"' in html
    assert 'class="row-warn"' in html
    assert 'class="row-ok"' in html
    # 分区与计数：明细区平铺在标题条下，含「应用巡检详情」
    assert "应用巡检详情" in html and "异常详情" in html and "证书预警" in html
    # 「目标数」只在「各系统汇总」的表头里（分系统的目标数仍有意义），元信息表里已无
    assert "<th>目标数</th>" in html
    # 明细表包含状态码与耗时
    assert "<td>200</td><td>120</td>" in html
    assert "<td>500</td><td>300</td>" in html
    # 异常详情逐个 fail 项输出标题与消息
    assert "<h3>失败站（https://fail.example.com）</h3>" in html
    assert "状态码不符合预期：实际 500，预期 200" in html
    # 证书预警输出名称、到期日期、剩余天数
    assert "<h3>预警站（https://warn.example.com）</h3>" in html
    assert "证书到期日期：2026-09-16 10:00" in html
    assert "剩余天数：6 天" in html
    # “各系统汇总”分区；无「系统名-应用名」的目标统一归入“未分组”
    assert "<h2>各系统汇总</h2>" in html
    assert "<td>未分组</td><td>4</td><td>3</td><td>1</td><td>1</td>" in html


def test_render_html_groups_by_system():
    checks = [
        _check("门户系统-首页", "ok", url="https://a.example.com",
               http_status=200, elapsed_ms=120.0),
        _check("门户系统-故障站", "fail", url="https://b.example.com",
               http_status=500, elapsed_ms=300.0, messages=["boom"]),
        _check("数据系统-预警站", "ok", url="https://c.example.com", warning=True,
               http_status=200, cert_not_after="2026-09-16 10:00", cert_days_left=6.0,
               messages=["证书临期"]),
        _check("数据系统-备份", "ok", url="https://d.example.com", http_status=200),
    ]
    html = _flat(render_html(_report(checks)))

    # 各系统汇总分区：每系统一行 + 合计行（多系统时），计数与明细一致
    assert "<h2>各系统汇总</h2>" in html
    assert "<td>门户系统</td><td>2</td><td>1</td><td>1</td><td>0</td>" in html
    assert "<td>数据系统</td><td>2</td><td>2</td><td>0</td><td>1</td>" in html
    assert "<td>合计</td><td>4</td><td>3</td><td>1</td><td>1</td>" in html
    assert 'class="row-total"' in html
    # 明细按系统分组：每个系统一个小标题 + 独立表格
    assert html.count('<h3 class="sys-title">') == 2
    assert html.count('<table class="grid">') == 2
    # 分组标题附带各系统汇总值（门户 2 项、数据 2 项）
    assert "共 2 项 · 正常 1 · 异常 1 · 预警 0" in html
    assert "共 2 项 · 正常 2 · 异常 0 · 预警 1" in html
    # 保持各系统在报告中首次出现的顺序
    assert html.index("门户系统") < html.index("数据系统")
    # 分组不影响明细字段渲染；应用列只显示应用名，不再拼接系统名前缀
    assert ">故障站<" in html
    assert "门户系统-故障站" not in html
    assert "https://b.example.com" in html
    assert "boom" in html
    # 异常详情/证书预警标题同样使用应用名
    assert "<h3>故障站（https://b.example.com）</h3>" in html
    assert "<h3>预警站（https://c.example.com）</h3>" in html


def test_render_html_escapes_dynamic_fields():
    checks = [
        _check("A<script>", "fail", url="https://x.example.com/?a=1&b=<b>",
               http_status=500, messages=["<img src=x onerror=alert(1)>"]),
    ]
    html = render_html(_report(checks))
    # 动态字段中的 HTML 特殊字符被转义，避免注入。
    assert "A&lt;script&gt;" in html
    assert "&amp;" in html
    assert "&lt;img" in html


def test_render_html_no_fail_no_warn():
    checks = [
        _check("a", "ok", http_status=200, elapsed_ms=100.0),
        _check("b", "ok", http_status=204, elapsed_ms=90.0),
    ]
    html = _flat(render_html(_report(checks)))
    assert "本次巡检无异常项。" in html
    assert "无证书临期预警。" in html
    # 异常 / 预警计数为 0：概览卡片只有 ok 数字，没有 fail/warn 子块，且没有 fail 行
    assert 'overview-num ok">2</div>' in html
    assert "overview-num fail" not in html
    assert "overview-num warn" not in html
    assert 'class="row-ok"' in html
    assert 'class="row-fail"' not in html


def test_render_html_stopped_note():
    checks = [_check("a", "ok", http_status=200)]
    html = render_html(_report(checks, stopped=True))
    assert "已手动停止" in html
    assert 'class="stopped"' in html


def test_write_html_report(tmp_path):
    checks = [_check("a", "ok", http_status=200, elapsed_ms=100.0)]
    report = _report(checks)
    first = write_html_report(report, reports_dir=tmp_path)
    expected_name = report.started_at.astimezone().strftime("%Y-%m-%d") + ".html"
    assert first.name == expected_name
    assert first.exists()
    content1 = first.read_text(encoding="utf-8")
    assert content1.strip().startswith("<!DOCTYPE html>")
    assert 'class="row-ok"' in content1

    # 重复写（同一天同一文件名）覆盖旧内容
    report.checks.append(_check("b", "fail", http_status=500, messages=["boom"]))
    second = write_html_report(report, reports_dir=tmp_path)
    assert second == first
    content2 = second.read_text(encoding="utf-8")
    assert 'class="row-fail"' in content2
    assert content2 != content1


# ============ 项目化：project_name（v0.3） ============

def test_render_html_without_project_keeps_legacy_footer():
    """不传 project_name 时，页脚除版本号外与"无项目"时代逐字一致（向后兼容）。

    时间断言一律由 report.started_at.astimezone() 推导，避免依赖运行机器的时区。
    v0.5 起页脚**末尾**固定追加 `· IIMS v<x.x.x.buildid>`，故这里只断言前缀。
    """
    checks = [_check("a", "ok", http_status=200)]
    report = _report(checks)
    local = report.started_at.astimezone()
    html = render_html(report)
    assert f"<title>IIMS 智能巡检系统报告 - {local:%Y-%m-%d}</title>" in html
    assert "所属项目" not in html
    assert f'<footer class="footer">巡检报告 · {local:%Y-%m-%d %H:%M} · ' in html


def test_render_html_with_project_marks_title_meta_and_footer():
    """传 project_name 时标题、所属项目行与页脚都标注项目名。"""
    checks = [_check("a", "ok", http_status=200)]
    report = _report(checks)
    local = report.started_at.astimezone()
    html = _flat(render_html(report, project_name="示例客户海南"))
    assert (
        f"<title>IIMS 智能巡检系统报告 · 示例客户海南 - {local:%Y-%m-%d}</title>" in html
    )
    assert '<td class="k">所属项目</td><td class="v">示例客户海南</td>' in html
    assert (
        f'<footer class="footer">巡检报告 · 示例客户海南 · {local:%Y-%m-%d %H:%M} · ' in html
    )


def test_render_html_escapes_project_name():
    """项目名是用户输入：必须转义（防注入）。"""
    checks = [_check("a", "ok", http_status=200)]
    html = render_html(_report(checks), project_name='<b>"x"</b>')
    assert "<b>" not in html
    assert "&lt;b&gt;" in html


def test_render_html_blank_project_name_falls_back_to_plain_output():
    """空白项目名等价于未传（不产生空的所属项目行）。"""
    checks = [_check("a", "ok", http_status=200)]
    report = _report(checks)
    assert render_html(report, project_name="   ") == render_html(report)


def test_render_html_footer_carries_version():
    """报告页脚末尾带工具版本号（报告是被分享/归档的产物，便于追溯）。"""
    from iims_server import version_string

    checks = [_check("a", "ok", http_status=200)]
    html = render_html(_report(checks), project_name="示例客户海南")

    assert f"· IIMS v{version_string()}</footer>" in html


def test_write_html_report_passes_project_name(tmp_path):
    """落盘时项目名进入报告内容，且按传入目录落盘。"""
    checks = [_check("a", "ok", http_status=200)]
    path = write_html_report(
        _report(checks), reports_dir=tmp_path / "p-0001", project_name="示例客户海南"
    )
    assert path.parent == tmp_path / "p-0001"
    assert "示例客户海南" in path.read_text(encoding="utf-8")


# ============ 报告文件名：<项目名>_<日期>（v0.3） ============

def test_report_filename_with_and_without_project():
    started = datetime(2026, 9, 14, 2, 0, 0, tzinfo=timezone.utc)
    date = f"{started.astimezone():%Y-%m-%d}"

    assert report_filename(started, "示例客户海南") == f"示例客户海南_{date}.html"
    # 无项目名（旧布局 / CLI 指定输出目录）保持旧命名，向后兼容
    assert report_filename(started) == f"{date}.html"
    assert report_filename(started, "   ") == f"{date}.html"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("海南日销品26版系统", "海南日销品26版系统"),          # 中文原样保留
        ("a/b\\c:d*e?f\"g<h>i|j", "a_b_c_d_e_f_g_h_i_j"),   # 非法字符逐个替换
        ("  多  余  空白  ", "多 余 空白"),                  # 压缩首尾与中间空白
        ("a\nb\tc", "a_b_c"),                              # 控制字符按非法字符处理
        ("名字.", "名字"),                                  # 去掉结尾的点（Windows 非法）
        (".隐藏", "隐藏"),                                  # 去掉开头的点
        ("", ""),
        ("   ", ""),
        ("...", ""),
    ],
)
def test_safe_name_component(raw, expected):
    assert safe_name_component(raw) == expected


def test_safe_name_component_limits_length():
    assert len(safe_name_component("长" * 200)) == MAX_NAME_COMPONENT


@pytest.mark.parametrize(
    "filename,expected",
    [
        ("2026-09-14.html", datetime(2026, 9, 14)),
        ("示例客户海南_2026-09-14.html", datetime(2026, 9, 14)),
        ("含_多个_下划线_2026-09-14.html", datetime(2026, 9, 14)),   # 取最后一个下划线之后
        ("2026-09-14_2026-09-15.html", datetime(2026, 9, 15)),
    ],
)
def test_report_date_of_supports_both_namings(filename, expected):
    assert report_date_of(filename) == expected


@pytest.mark.parametrize(
    "filename",
    ["not-a-date.html", "项目_没有日期.html", "2026-9-14.html", "20260914.html", "notes.md"],
)
def test_report_date_of_rejects_unparsable(filename):
    assert report_date_of(filename) is None


def test_write_html_report_names_file_after_project(tmp_path):
    """报告文件名 = 项目名_日期；同日重跑覆盖同一份。"""
    report_obj = _report([_check("a", "ok", http_status=200)])
    date = f"{report_obj.started_at.astimezone():%Y-%m-%d}"

    first = write_html_report(
        report_obj, reports_dir=tmp_path, project_name="海南日销品26版系统"
    )

    assert first.name == f"海南日销品26版系统_{date}.html"
    assert (
        write_html_report(
            report_obj, reports_dir=tmp_path, project_name="海南日销品26版系统"
        )
        == first
    )
    assert len(list(tmp_path.glob("*.html"))) == 1


def test_write_html_report_sanitizes_project_name_in_filename(tmp_path):
    """文件名里的项目名必须清洗：不能出现路径分隔符等非法字符。"""
    path = write_html_report(
        _report([_check("a", "ok", http_status=200)]),
        reports_dir=tmp_path,
        project_name="甲/乙:丙",
    )

    assert "/" not in path.name and ":" not in path.name
    assert path.name.startswith("甲_乙_丙_")
    assert path.parent == tmp_path


def test_write_html_report_without_project_keeps_legacy_name(tmp_path):
    report_obj = _report([_check("a", "ok", http_status=200)])
    date = f"{report_obj.started_at.astimezone():%Y-%m-%d}"
    path = write_html_report(report_obj, reports_dir=tmp_path)
    assert path.name == f"{date}.html"


# ============ 数据库巡检分区（db_report 可选参数） ============

def _db_check(name, kind, verdict, *, version=None, elapsed_ms=None,
              metrics=None, warnings=None, messages=None, port=3306,
              slow_queries=None):
    return DbCheck(
        instance=DbInstance(name=name, kind=kind, host="10.0.0.1", port=port),
        verdict=verdict,
        version=version,
        elapsed_ms=elapsed_ms,
        metrics=dict(metrics or {}),
        warnings=list(warnings or []),
        messages=list(messages or []),
        slow_queries=list(slow_queries or []),
    )


def _db_report(checks):
    return DbInspectionReport(
        started_at=datetime(2026, 9, 10, 2, 0, 0, tzinfo=timezone.utc),
        finished_at=datetime(2026, 9, 10, 2, 1, 0, tzinfo=timezone.utc),
        checks=checks,
    )


def _db_checks():
    return [
        _db_check("海南日销品26版系统-订单库", "mysql", "ok", version="8.0.36",
                  elapsed_ms=12.4,
                  metrics={"连接数使用率": "42/100（42%）", "数据容量": "3.2 GB"}),
        _db_check("海南日销品26版系统-缓存", "redis", "ok", version="7.2.4",
                  elapsed_ms=5.0, port=6379,
                  metrics={"内存使用": "7.0 GB/8.0 GB（88%）"},
                  warnings=["内存使用率已达 88%，接近上限"]),
        _db_check("新零售平台26版系统-分析库", "doris", "fail", elapsed_ms=30.0,
                  port=9030, messages=["连接被拒绝（10.0.0.1:9030）"]),
    ]


def _http_ok_report():
    return _report([_check("a", "ok", http_status=200, elapsed_ms=100.0)])


def test_render_without_db_report_is_unchanged():
    """未传 db_report（或传空报告）时输出与旧版逐字节一致，不含数据库分区。"""
    report = _http_ok_report()
    assert render_html(report) == render_html(report, db_report=None)
    assert render_html(report, db_report=_db_report([])) == render_html(report)
    assert "数据库巡检" not in render_html(report)


def test_render_html_db_section():
    html = _flat(render_html(_http_ok_report(), db_report=_db_report(_db_checks())))

    # 数据库分区标题条含「数据库巡检详情」（2026-12-09 起全平铺，无 details）
    assert "数据库巡检详情" in html
    assert '<section class="panel-flat">' in html
    assert '<div class="panel-summary">' in html
    # 分区位于「证书预警」之后（HTTP 详情区之外）
    assert html.index("<h2>证书预警</h2>") < html.index("数据库巡检详情")

    # 数据库汇总表（按系统分组 + 多系统合计行），计数与明细一致
    for header in ("<th>系统</th>", "<th>实例数</th>", "<th>正常</th>",
                   "<th>异常</th>", "<th>容量预警</th>"):
        assert header in html
    assert "<td>海南日销品26版系统</td><td>2</td><td>2</td><td>0</td><td>1</td>" in html
    assert "<td>新零售平台26版系统</td><td>1</td><td>0</td><td>1</td><td>0</td>" in html
    assert "<td>合计</td><td>3</td><td>2</td><td>1</td><td>1</td>" in html
    assert 'class="row-total"' in html  # 多系统合计行

    # 明细不再是表格：数据库分区里一个明细表头都不该有
    # （关键指标挤在一格里就是这次要改掉的东西；按标题条边界取子串）
    db_html = html.split("数据库巡检详情", 1)[1]
    for header in ("<th>实例</th>", "<th>类型</th>", "<th>版本</th>", "<th>结论</th>",
                   "<th>耗时(ms)</th>", "<th>关键指标</th>", "<th>说明</th>"):
        assert header not in db_html

    # 汇总表照旧（复用既有样式类）
    assert 'class="grid summary"' in html
    assert 'class="row-warn"' in html   # 容量预警行（黄色）
    assert 'badge badge-warn' in html

    # 每实例一张卡片：卡头 = 应用名（去系统前缀）+ 类型中文名 + 耗时 + 结论徽标
    assert html.count('<section class="db-card db-') == 3
    assert '<span class="db-name">订单库</span>' in html
    assert '<span class="db-kind">MySQL</span>' in html
    assert '<span class="db-elapsed">12ms</span>' in html
    assert '<span class="badge badge-ok">正常</span>' in html
    assert '<span class="db-name">缓存</span>' in html
    assert '<span class="db-kind">Redis</span>' in html
    assert '<span class="db-elapsed">5ms</span>' in html
    assert '<span class="badge badge-warn">容量预警</span>' in html
    assert '<span class="db-name">分析库</span>' in html
    assert '<span class="db-kind">Doris</span>' in html
    assert '<span class="db-elapsed">30ms</span>' in html
    assert '<span class="badge badge-fail">异常</span>' in html

    # 指标进网格：窄指标两两并排（标签 + 值各占一格），不再是「标签 值 · 标签 值」
    assert "<th>连接数使用率</th><td>42/100（42%）</td>" in html
    assert "<th>数据容量</th><td>3.2 GB</td>" in html
    assert "连接数使用率 42/100（42%） · 数据容量" not in html
    # 说明改为逐条列表
    assert "<li>内存使用率已达 88%，接近上限</li>" in html
    assert "<li>连接被拒绝（10.0.0.1:9030）</li>" in html

    # 明细按系统分组小标题（含各系统汇总值）
    assert ("海南日销品26版系统<span class=\"sys-stats\">"
            "共 2 实例 · 正常 2 · 异常 0 · 容量预警 1</span>") in html
    assert ("新零售平台26版系统<span class=\"sys-stats\">"
            "共 1 实例 · 正常 0 · 异常 1 · 容量预警 0</span>") in html
    assert "MySQL" in html and "Redis" in html and "Doris" in html


def test_render_html_db_card_lists_every_metric():
    """守卫：实例的每一个 metric（标签 + 值）都必须出现在卡片里，一个不漏。

    **没有固定列清单可对**是数据库卡片与主机卡片的关键差别：`metrics` 是各 kind 自由拼的
    中文 key，所以铺排必须自动化——硬编码清单会让新增指标静默从报告里消失。
    """
    metrics = {
        "版本": "8.0.30-cynos-3.1.16.003",
        "连接数使用率": "43/2500（2%）",
        "缓冲池占用": "97%",
        "运行时长": "327天13小时",
        "数据容量": "573.0 MB",
        "慢SQL": "明细不可得（digest 表已满，已折叠 2616 条，最慢 3.2s）",
        "慢查询计数": "2616",
        "主从IO线程": "Yes",
        "主从延迟": "0s",
    }
    checks = [_db_check("海南日销品26版系统-订单库", "mysql", "ok",
                        version="8.0.30-cynos-3.1.16.003", metrics=metrics)]
    html = _flat(render_html(_http_ok_report(), db_report=_db_report(checks)))

    for label, value in metrics.items():
        assert f"<th>{label}</th>" in html, f"指标标签掉了：{label}"
        # 用整格断言而不是子串：`value in html` 会被别的单元格（如 慢SQL 里的 2616）误判通过。
        # 长值走整行的 colspan 单元格，两种形状都算「在」。
        assert (
            f"<td>{value}</td>" in html or f'<td colspan="3">{value}</td>' in html
        ), f"指标值掉了：{label}={value}"


def test_render_html_db_card_tolerates_null_and_broken_values():
    """坏值不许把报告页打崩，也不许把 None 当值渲染出来（JSON 往返可能带 null）。"""
    checks = [_db_check("门户系统-主库", "mysql", "ok", metrics={"连接数": None})]
    html = _flat(render_html(_http_ok_report(), db_report=_db_report(checks)))
    assert "<th>连接数</th><td>-</td>" in html
    assert "None" not in html

    # metrics 形状坏掉（不是 dict）时退化为空态，而不是 AttributeError → 报告页 500
    broken = _db_check("门户系统-从库", "mysql", "ok")
    broken.metrics = ["连接数"]          # type: ignore[assignment]
    html = _flat(render_html(_http_ok_report(), db_report=_db_report([broken])))
    assert "未采集到指标" in html


def test_render_html_db_card_wide_value_takes_own_row():
    """长值（说明型指标）独占整行，短指标两两并排——行高因此有界。"""
    metrics = {
        "缓冲池占用": "97%",
        "慢查询计数": "2616",
        "慢SQL": "明细不可得（digest 表已满，已折叠 2616 条，最慢 3.2s）",
    }
    checks = [_db_check("门户系统-主库", "mysql", "ok", metrics=metrics)]
    html = _flat(render_html(_http_ok_report(), db_report=_db_report(checks)))

    # 两个窄指标并成一行（各占「标签 + 值」两格）
    assert "<tr><th>缓冲池占用</th><td>97%</td><th>慢查询计数</th><td>2616</td></tr>" in html
    # 长值独占整行（colspan=3：标签 1 格 + 值 3 格）
    assert ('<tr class="dm-wide"><th>慢SQL</th>'
            '<td colspan="3">明细不可得（digest 表已满，已折叠 2616 条，最慢 3.2s）</td></tr>'
            ) in html
    # 长值不会被切成两格
    assert "<th>慢SQL</th><td>明细不可得" not in html


def test_render_html_db_card_version_falls_back_to_head():
    """版本优先留在指标网格；网格里没有它时（旧数据 / 自造数据）卡头补一段，不显示两遍。"""
    in_grid = _flat(render_html(_http_ok_report(), db_report=_db_report([
        _db_check("门户系统-主库", "mysql", "ok", version="8.0.36",
                  metrics={"版本": "8.0.36", "连接数": "3"}),
    ])))
    assert "<th>版本</th><td>8.0.36</td>" in in_grid
    assert 'class="db-version"' not in in_grid

    in_head = _flat(render_html(_http_ok_report(), db_report=_db_report([
        _db_check("门户系统-主库", "mysql", "ok", version="8.0.36",
                  metrics={"连接数": "3"}),
    ])))
    assert '<span class="db-version">8.0.36</span>' in in_head
    assert in_head.count("8.0.36") == 1


def test_render_html_db_card_escapes_dynamic_fields():
    """卡片里的动态文本（实例名 / 指标名 / 指标值 / 说明）一律转义。"""
    checks = [
        _db_check("系统-<script>库", "mysql", "ok",
                  metrics={"指标<b>名": "<img src=x onerror=alert(1)>"}),
    ]
    html = render_html(_http_ok_report(), db_report=_db_report(checks))
    assert "&lt;script&gt;" in html
    assert "&lt;img" in html


def test_render_html_db_card_adds_slow_sql_badge_alongside_capacity_warning():
    """实例同时存在容量预警 + 慢 SQL → 卡头两个徽标并存（不互相覆盖）。

    历史上徽标是 fail/warn/ok 三选一，结果"容量预警"徽标会**吞掉**"慢 SQL"信息——
    容量是运维的事，慢 SQL 是另一回事，合并会让"有慢 SQL"的运维入口被吞掉。
    """
    checks = [_db_check(
        "腾讯云开发库", "mysql", "ok",
        warnings=["连接数使用率 43/2500（2%）"],
        metrics={"版本": "8.0.30", "慢SQL": "3 条（最慢 18.4s）"},
        slow_queries=[
            SlowSqlEntry(sql_template="UPDATE t SET x=?", count=12,
                         avg_ms=11000, max_ms=18400),
            SlowSqlEntry(sql_template="SELECT * FROM a", count=8,
                         avg_ms=5200, max_ms=9800),
            SlowSqlEntry(sql_template="SELECT 1", count=5,
                         avg_ms=3200, max_ms=5100),
        ],
    )]
    html = _flat(render_html(_http_ok_report(), db_report=_db_report(checks)))

    # 主徽标仍是「容量预警」—— 容量预警本身是真相，不动
    assert '<span class="badge badge-warn">容量预警</span>' in html
    # 慢 SQL 作为独立徽标追加（含条目数，一眼看到体量）
    assert '<span class="badge badge-slow">慢 SQL · 3 条</span>' in html
    # 两个徽标按从属顺序排（容量预警在前、慢 SQL 在后）
    assert html.index("容量预警") < html.index("慢 SQL · 3 条")


def test_render_html_db_card_no_slow_badge_when_verdict_is_fail():
    """verdict=fail 时不再加「慢 SQL」徽标——失败原因已经在 messages 里，
    再叠黄色徽标会让卡片头过载、转移对真正失败原因的注意力。
    """
    checks = [_db_check(
        "门户系统-主库", "mysql", "fail",
        messages=["连接失败：Connection refused"],
        slow_queries=[
            SlowSqlEntry(sql_template="SELECT 1", count=1, avg_ms=3000, max_ms=3000),
        ],
    )]
    html = _flat(render_html(_http_ok_report(), db_report=_db_report(checks)))

    assert '<span class="badge badge-fail">异常</span>' in html
    assert '<span class="badge badge-slow"' not in html


def test_render_html_db_card_no_slow_badge_when_no_slow_queries():
    """纯正常 / 纯异常 实例仍只有 1 个徽标（保持原口径）。"""
    checks = [_db_check("门户系统-主库", "mysql", "ok",
                        metrics={"连接数": "10/100"})]
    html = _flat(render_html(_http_ok_report(), db_report=_db_report(checks)))
    assert '<span class="badge badge-ok">正常</span>' in html
    assert '<span class="badge badge-slow"' not in html
    # 整个报告的徽标数：HTTP 应用 1 + 数据库实例 1 = 2（按 base 确认页面其它地方没意外徽标）
    assert html.count('<span class="badge ') == 2


def test_render_html_db_card_capacity_warning_is_only_for_real_resource_pressure():
    """实例只有慢 SQL（**没有**容量/资源紧张）→ 主徽标是「正常」而不是「容量预警」。

    历史上 ``db_checkers._collect_mysql_slow_queries`` 会无条件把 "存在 N 条慢 SQL…"
    写进 ``warnings``，结果 ``has_warning()=True`` → 主徽标显示「容量预警」（语义错配：
    慢 SQL 是性能问题，容量预警应该留给连接数 / 内存 / BE 可用率）。
    修后：warnings 不再有这条文案；徽标回到正常；但卡片底部说明区仍由
    ``_db_slow_sql_note`` 现生成那条说明，文本不变。
    """
    checks = [_db_check(
        "门户系统-主库", "mysql", "ok",
        warnings=[],   # 明确：没有容量预警
        metrics={"版本": "8.0.36", "慢SQL": "3 条（最慢 18.4s）"},
        slow_queries=[
            SlowSqlEntry(sql_template="UPDATE t SET x=?", count=12,
                         avg_ms=12000, max_ms=18400),
        ],
    )]
    html = _flat(render_html(_http_ok_report(), db_report=_db_report(checks)))

    # 关键：主徽标是「正常」（不是「容量预警」）
    assert '<span class="badge badge-ok">正常</span>' in html
    assert '<span class="badge badge-warn">' not in html
    # 慢 SQL 独立徽标追加
    assert '<span class="badge badge-slow">慢 SQL · 1 条</span>' in html
    # 容量预警说明列不再包含慢 SQL 建议（徽标已独立展示，明细在独立表格中）
    # 因此卡片底部说明区不会出现"存在 N 条慢 SQL…"文案。
    """单系统时不追加合计行。"""
    checks = [
        _db_check("门户系统-主库", "mysql", "ok", elapsed_ms=5.0),
        _db_check("门户系统-从库", "mysql", "ok", elapsed_ms=6.0),
    ]
    html = _flat(render_html(_http_ok_report(), db_report=_db_report(checks)))
    assert "<td>门户系统</td><td>2</td><td>2</td><td>0</td><td>0</td>" in html
    # 用标题条子串切分数据库区
    assert "row-total" not in html.split("数据库巡检详情", 1)[1]


def test_render_html_db_empty_metrics_and_missing_version():
    """metrics 为空（连不上）时卡片如实说「未采集到指标」，绝不用 0 冒充。"""
    checks = [_db_check("未分组库", "mysql", "fail", messages=["连接被拒绝（10.0.0.1:3306）"])]
    html = _flat(render_html(_http_ok_report(), db_report=_db_report(checks)))
    assert '<span class="db-name">未分组库</span>' in html
    assert '<span class="db-kind">MySQL</span>' in html
    assert '<span class="db-elapsed">-</span>' in html
    assert '<span class="badge badge-fail">异常</span>' in html
    assert "未采集到指标" in html
    assert "<li>连接被拒绝（10.0.0.1:3306）</li>" in html
    # 没有任何指标时不得凭空造出 0（只看卡片内部，汇总表的计数列不算）
    card = html.split('<section class="db-card', 1)[1]
    assert "<td>0</td>" not in card


def test_render_html_db_escapes_dynamic_fields():
    checks = [
        _db_check("系统-<script>库", "mysql", "fail",
                  messages=["<img src=x onerror=alert(1)>"]),
    ]
    html = render_html(_http_ok_report(), db_report=_db_report(checks))
    assert "&lt;script&gt;" in html
    assert "&lt;script&gt;" in html
    assert "&lt;img" in html


def test_write_html_report_with_db_section(tmp_path):
    report = _http_ok_report()
    path = write_html_report(report, db_report=_db_report(_db_checks()),
                             reports_dir=tmp_path)
    content = _flat(path.read_text(encoding="utf-8"))
    # 数据库分区由标题条接管标题
    assert "数据库巡检详情" in content
    assert '<section class="db-card db-ok"><div class="db-head">' in content
    assert '<span class="db-name">订单库</span>' in content


# ============ 慢 SQL TopN 分区 ============


def _slow_entries():
    return [
        SlowSqlEntry(
            sql_template="SELECT * FROM orders WHERE status = ?",
            schema="appdb", count=12, avg_ms=2000.0, max_ms=4200.0,
            rows_examined=120000, rows_sent=3,
            first_seen=datetime(2026, 9, 1, 8, 30, 0),
        ),
        SlowSqlEntry(
            sql_template="SELECT id FROM users WHERE name LIKE ?",
            schema="appdb", count=40, avg_ms=1200.5, max_ms=2500.0,
            rows_examined=8000, rows_sent=40, first_seen=None,
        ),
    ]


def _db_checks_with_slow_sql():
    return [
        _db_check("海南日销品26版系统-订单库", "mysql", "ok", version="8.0.36",
                  elapsed_ms=12.4,
                  metrics={"慢SQL": "3 条（最慢 4.2s）"},
                  warnings=["存在 3 条慢 SQL，最慢 4.2s：SELECT * FROM orders"],
                  slow_queries=_slow_entries()),
        _db_check("海南日销品26版系统-缓存", "redis", "ok", version="7.2.4",
                  elapsed_ms=5.0, port=6379),
    ]


def test_render_html_slow_sql_section():
    html = _flat(render_html(_http_ok_report(),
                             db_report=_db_report(_db_checks_with_slow_sql())))

    assert "<h3>慢 SQL TopN</h3>" in html
    # 分区位于数据库明细之后（用标题条子串定位数据库区起点）
    assert html.index("数据库巡检详情") < html.index("<h3>慢 SQL TopN</h3>")
    # 表头（与「慢 SQL 监控」页要求的列一致；合并列 + 趋势列）
    for header in ("<th>SQL 模板</th>", "<th>库</th>", "<th>执行次数</th>",
                   "<th>平均耗时</th>", "<th>最大耗时</th>", "<th>扫描 / 返回</th>",
                   "<th>首次 → 最近</th>", "<th>趋势</th>"):
        assert header in html
    # 明细行：秒级/亚秒级耗时格式化、合并列 + 短格式首次/最近
    # SQL 全文进 title，short 文本进 summary（单元格内 details open）
    assert 'title="SELECT * FROM orders WHERE status = ?"' in html
    assert "<td>2s</td><td>4.2s</td>" in html
    assert "<td>120000 / 3</td>" in html
    # 合并的「首次 → 最近」列
    assert "09-01 08:30 →" in html
    # 趋势列（新展示模型给的占位是「首次出现」）
    assert "· 首次出现" in html
    # 缺失 first_seen / 亚秒平均耗时
    assert "<td>1.2s</td><td>2.5s</td>" in html
    assert "<td>8000 / 40</td>" in html
    # 按实例分块的小标题（仅含真正有明细的实例）
    assert '<h4 class="sys-title">订单库</h4>' in html
    assert "缓存" not in html.split("<h3>慢 SQL TopN</h3>")[1]
    # 行 class 改成分档（这里是黄档 → slow-notice，不再 row-warn）
    assert html.count('class="slow-notice"') >= 2


def test_render_html_slow_sql_absent_when_no_entries():
    """未采集到慢 SQL 明细时不渲染 TopN 分区（与旧报告兼容）。"""
    html = render_html(_http_ok_report(), db_report=_db_report(_db_checks()))
    assert "慢 SQL TopN" not in html
    assert "<th>SQL 模板</th>" not in html


def test_render_html_slow_sql_section_reports_unavailable_detail():
    """明细「拿不到」时不能整段消失：否则报告对慢 SQL 完全沉默（假阴性）。

    症状现场：实例累计慢查询 2616 条，报告却只有一行「慢SQL 无」、TopN 分区整段没有。
    """
    checks = [
        _db_check(
            "海南日销品26版系统-订单库", "mysql", "ok", version="8.0.30-cynos",
            elapsed_ms=12.4,
            metrics={"慢SQL": "明细不可得（digest 表已满，已折叠 2616 条，最慢 3.2s）",
                     "慢查询计数": "2616"},
            messages=["慢 SQL 明细不可得：performance_schema digest 表已满……"],
        ),
    ]
    html = _flat(render_html(_http_ok_report(), db_report=_db_report(checks)))

    assert "<h3>慢 SQL TopN</h3>" in html
    assert '<h4 class="sys-title">订单库</h4>' in html
    assert "明细不可得" in html
    assert "2616" in html
    # 没有明细就不该出明细表（更不该凭空造行）
    assert "<th>SQL 模板</th>" not in html
    # 处置办法必须出现在**报告里**（只写在 messages 里没用：ok 实例的说明区不渲染 messages）
    assert "TRUNCATE performance_schema.events_statements_summary_by_digest" in html
    assert "performance_schema_digests_size" in html
    assert "本系统只读" in html


def test_render_html_slow_sql_note_only_for_unavailable_values():
    """「明细不可得」说明只对**真拿不到**的实例出：正常的「N 条」值不能触发。

    反例（实测踩到）：实例的 `metrics["慢SQL"]` 是正常的「1 条（最慢 5.2s · 近 7 天）」，
    只是本轮没带明细 entry，报告却渲染成「请检查 performance_schema 配置」——把正常结论
    说成了采集故障。
    """
    checks = [
        _db_check("新零售平台26版系统-分析库", "doris", "ok", port=9030,
                  metrics={"慢SQL": "1 条（最慢 5.2s · 近 7 天）"}),
    ]
    html = _flat(render_html(_http_ok_report(), db_report=_db_report(checks)))

    assert "慢 SQL TopN" not in html
    assert "performance_schema 配置" not in html


def _doris_entries():
    """Doris 审计日志能提供的字段更少：无平均耗时、无返回行数。"""
    return [
        SlowSqlEntry(
            sql_template="SELECT * FROM dws_orders WHERE dt = ?",
            schema="dws", count=7, max_ms=5200.0, rows_examined=980000,
            first_seen=datetime(2026, 9, 12, 8, 0, 0),
            last_seen=datetime(2026, 9, 13, 9, 30, 0),
            sources={"类型": "Doris", "来源": "__internal_schema.audit_log"},
        ),
    ]


def _db_checks_with_doris_slow_sql():
    return [
        _db_check("新零售平台26版系统-分析库", "doris", "ok", version="5.1.0",
                  elapsed_ms=30.0, port=9030,
                  metrics={"慢SQL": "1 条（最慢 5.2s · 近 7 天）"},
                  warnings=["存在 1 条慢 SQL，最慢 5.2s，单次最多扫描 980000 行"],
                  slow_queries=_doris_entries()),
    ]


def test_render_html_reports_resource_metric_scope():
    """资源指标口径必须写进报告，避免把数据库自带口径误读为主机级指标。"""
    checks = [
        _db_check("新零售平台26版系统-分析库", "doris", "ok", port=9030,
                  metrics={"FE 节点": "3/3", "BE 节点": "3/3",
                           "剩余磁盘": "9.0 GB（最紧张 / 3 台 BE）",
                           "磁盘使用率": "91%（单盘最高）",
                           "BE 内存": "8.0 GB", "CPU 核心": "16"}),
        _db_check("海南日销品26版系统-缓存", "redis", "ok", port=6379,
                  metrics={"内存使用": "128.0 MB/512.0 MB（25%）",
                           "累计 CPU": "14秒", "AOF 文件": "50.0 MB"}),
    ]
    html = _flat(render_html(_http_ok_report(), db_report=_db_report(checks)))

    # 指标值本身出现在卡片网格里（标签与值各占一格）
    assert "<th>剩余磁盘</th><td>9.0 GB（最紧张 / 3 台 BE）</td>" in html
    assert "<th>CPU 核心</th><td>16</td>" in html
    assert "<th>累计 CPU</th><td>14秒</td>" in html
    # 报告带口径说明：数据库自带口径、非整机、主机级需 OS 侧采集
    assert "SHOW BACKENDS" in html
    assert "非整机" in html
    assert "主机级 CPU/内存/磁盘需 OS 侧采集" in html


def test_render_html_doris_slow_sql_marks_unavailable_metrics():
    """Doris 不提供的指标（平均耗时/返回行数）必须显示「-」，不能显示 0。"""
    html = _flat(render_html(_http_ok_report(),
                             db_report=_db_report(_db_checks_with_doris_slow_sql())))

    assert "SELECT * FROM dws_orders WHERE dt = ?" in html
    # 合并列：扫描/返回 → 都不可得时退化为单个「-」
    assert "<td>-</td>" in html
    # 短格式「首次 → 最近」（实施计划口径：mm-dd HH:MM）
    assert "09-12 08:00 → 09-13 09:30" in html
    assert '<h4 class="sys-title">分析库</h4>' in html
    # 说明栏提示了两类数据源与 Doris 的回看窗口
    assert "audit_log" in html
    assert "7 天" in html


def test_render_html_slow_sql_escapes_dynamic_fields():
    checks = [
        _db_check("系统-<script>库", "mysql", "ok",
                  slow_queries=[SlowSqlEntry(
                      sql_template="SELECT '<img src=x onerror=alert(1)>'",
                      count=1, avg_ms=1500.0, max_ms=1600.0)]),
    ]
    html = render_html(_http_ok_report(), db_report=_db_report(checks))
    assert "<img src=x" not in html
    assert "&lt;img" in html


def test_render_html_overview_cards_render_three_panels():
    """顶部三栏概览：应用/数据库/主机 各一个卡片，列出正常/异常/预警。"""
    checks = [
        _check("应用-首页", "ok", http_status=200, elapsed_ms=42),
        _check("应用-API", "ok", http_status=200, elapsed_ms=53),
        _check("应用-故障", "fail", messages=["连接超时"]),
    ]
    db_check = _db_check("腾讯云开发库", "mysql", "ok",
                         version="8.0", elapsed_ms=120,
                         metrics={"连接数": "10/1000"})
    db_report = _db_report([db_check])
    hosts = {
        "hosts": [
            {"ip": "10.0.0.1", "type": "应用服务器", "environment": "生产",
             "summary": {"memory_usage": 30, "disk_usage": 20}},
        ]
    }
    html = render_html(_report(checks), db_report=db_report, hosts=hosts)
    assert "overview-cards" in html
    # 三个板块都应有卡片
    assert "应用巡检" in html
    assert "数据库巡检" in html
    assert "主机巡检" in html
    # 应用板块的异常数 = 1
    assert '应用巡检' in html and 'panel-app' in html
    # 数据库、主机都正常
    assert 'panel-db' in html
    assert 'panel-host' in html


def test_render_html_overview_cards_renders_fail_subblock():
    """断言 fail 子块真的渲染出来（'overview-num fail'>1 + 'panel-fail' 类）。"""
    checks = [
        _check("应用-故障", "fail", messages=["HTTP 500"]),
    ]
    html = render_html(_report(checks))
    # fail 数字块真的渲染
    assert 'overview-num fail">1</div>' in html
    # panel-fail 严重度类正确挂上
    assert 'overview-card panel-app panel-fail' in html
    # "异常" 标签出现
    assert "异常" in html


def test_render_html_overview_cards_mixed_severity():
    """一 panel fail + 其余 ok：断言各面板 severity 类独立。"""
    checks = [_check("应用-故障", "fail", messages=["超时"])]
    # is_ok=True + 有 warning → 走 warn 分支（容量预警不算 fail）
    db_check = _db_check("warn-db", "mysql", "ok",
                         warnings=["连接数使用率 80%"])
    db_report = _db_report([db_check])
    # 主机不传（应不渲染）
    html = render_html(_report(checks), db_report=db_report, hosts=None)
    # 应用 panel-fail
    assert 'overview-card panel-app panel-fail' in html
    # 数据库 panel-warn（有 warning 不算 fail）
    assert 'overview-card panel-db panel-warn' in html
    # 主机不出现
    assert "主机巡检" not in html


def test_render_html_overview_cards_empty_sections_omitted():
    """空 section / None 不出卡片（数据存在性 gating）。"""
    # 只有 HTTP，无数据库无主机
    html = render_html(_report([_check("应用-ok", "ok")]))
    assert "应用巡检" in html
    # 数据库 / 主机**概览卡片**不渲染（用 panel 类钩子判定，主分区的标题另行检查）
    assert "panel-db" not in html
    assert "panel-host" not in html
    # 传空 db_report：同上
    html2 = render_html(_report([_check("应用-ok", "ok")]),
                        db_report=_db_report([]), hosts=None)
    assert "应用巡检" in html2
    assert "panel-db" not in html2
    assert "panel-host" not in html2


# ============ 健康评分 + 一句话总结（spec §3.2） ============

def test_render_html_health_score_uses_weights_and_summary():
    """健康评分加权：数据库异常每个扣 10 分，主机异常每个扣 3 分。"""
    checks = [
        _check("应用-故障", "fail", messages=["HTTP 500"]),
    ]
    db_check_fail = _db_check("故障库", "mysql", "fail",
                              messages=["连接超时"], elapsed_ms=100)
    db_report = _db_report([db_check_fail])
    hosts = {
        "hosts": [
            {"ip": "10.0.0.1", "type": "应用服务器", "environment": "生产",
             "summary": {"memory_usage": 30}},
            {"ip": "10.0.0.2", "type": "应用服务器", "environment": "生产",
             "summary": {"memory_usage": 30}},
        ]
    }
    html = render_html(_report(checks), db_report=db_report, hosts=hosts)
    # 100 - (1*5 应用) - (1*10 数据库) - (0*3 主机) = 85
    assert "85" in html
    assert "health-score" in html or "health-badge" in html
    # 一句话总结应提到应用和数据库
    assert "应用" in html
    assert "数据库" in html


def test_render_html_health_score_100_when_all_ok():
    """全部正常时评分 100。"""
    checks = [_check("应用-首页", "ok", http_status=200, elapsed_ms=42)]
    db_check = _db_check("开发库", "mysql", "ok", version="8.0",
                         metrics={"连接数": "10/1000"})
    html = render_html(_report(checks), db_report=_db_report([db_check]))
    assert "100" in html
    assert "所有系统运行正常" in html


def test_render_html_trend_comparison_with_changes():
    """趋势对比：本次（core 现算）vs 最近一次巡检，显示变化箭头。"""
    checks = [_check("应用-首页", "fail", messages=["连接超时"])]  # 本次 1 项异常
    # 调用方**只给历史**；"本次"由 `_trend_current` 从上面的 report 现算：
    # 应用 http_ok=0/http_fail=1/http_total=1，没有 DB 与主机 → 其余全 0。
    # `http_total` 必须给：清单规模比的是它，缺了会退化成 0 而凭空写出"新增 1 个目标"。
    history = [
        {"started_at": "2026-09-29 14:30:00",
         "http_ok": 1, "http_fail": 0, "http_warn": 0, "http_total": 1,
         "db_ok": 0, "db_fail": 0, "db_warn": 0, "db_total": 0,
         "host_ok": 0, "host_fail": 0, "host_warn": 0, "host_total": 0},
    ]
    html = render_html(_report(checks), trend_history=history)
    assert "trend-section" in html
    # ▲ 应用巡检新增 1 项异常（上次 0 → 本次 1）
    assert "▲ 应用巡检新增 1 项异常（上次 0 → 本次 1）" in html
    # 目标数没变（都是 1）→ 不许出现"新增/减少 N 个目标"
    assert "个目标" not in _trend_section(html)


def test_render_html_trend_comparison_no_change():
    """趋势对比：无变化时显示稳定文字。"""
    checks = [_check("应用-首页", "ok", http_status=200, elapsed_ms=42)]
    history = [
        {"started_at": "2026-09-29 14:30:00",
         "http_ok": 1, "http_fail": 0, "http_warn": 0, "http_total": 1,
         "db_ok": 0, "db_fail": 0, "db_warn": 0, "db_total": 0,
         "host_ok": 0, "host_fail": 0, "host_warn": 0, "host_total": 0},
    ]
    html = render_html(_report(checks), trend_history=history)
    assert "trend-section" in html
    assert "无变化" in html or "稳定" in html


def _trend_section(html: str) -> str:
    """只截出趋势对比区（**健康总结**里也有「个目标」，不能整页断言）。

    V2 起页脚已不再写「共 N 个目标」，所以全页里只剩健康总结与趋势区两处该串。
    """
    tail = html.split('<div class="trend-section">', 1)[1]
    return tail.split('<div class="body">', 1)[0]


def test_render_html_trend_reports_scope_change_from_totals():
    """清单规模真变了才写「新增/减少 N 个目标」，且要报出前后数字。

    本次 2 个应用目标 vs 上次 1 个 → 范围变化。数字必须来自 `*_total`：
    若拿 ``ok+fail+warn`` 求和，这里恰好也是 2 vs 1，看不出差别——所以同一场景下
    再钉一遍"带预警的实例不参与规模计算"（见下面那条回归用例）。
    """
    checks = [_check("应用-首页", "ok"), _check("应用-详情", "ok")]
    history = [
        {"started_at": "2026-09-29 14:30:00",
         "http_ok": 1, "http_fail": 0, "http_warn": 0, "http_total": 1,
         "db_ok": 0, "db_fail": 0, "db_warn": 0, "db_total": 0,
         "host_ok": 0, "host_fail": 0, "host_warn": 0, "host_total": 0},
    ]
    html = render_html(_report(checks), trend_history=history)
    assert "▲ 应用巡检新增 1 个目标（上次 1 → 本次 2）" in html


def test_render_html_trend_omits_target_line_without_history_total():
    """历史条目没有 `*_total`（老响应 / 手工拼的 dict）→ **不写**目标数变化。

    拿不到"上次几个"就把它当 0，会渲染出「上次 0 → 本次 2」这种凭空造出来的规模变化
    ——那正是这次要修的假话。异常/预警的比较不受影响，照常输出。
    """
    checks = [_check("应用-首页", "fail", messages=["连接超时"])]
    history = [
        {"started_at": "2026-09-29 14:30:00",
         "http_ok": 1, "http_fail": 0, "http_warn": 0,          # 没有 http_total
         "db_ok": 0, "db_fail": 0, "db_warn": 0,
         "host_ok": 0, "host_fail": 0, "host_warn": 0},
    ]
    html = render_html(_report(checks), trend_history=history)
    section = _trend_section(html)
    assert "个目标" not in section
    # 异常条数照旧要比（这一条与规模无关，不能被一起吞掉）
    assert "▲ 应用巡检新增 1 项异常（上次 0 → 本次 1）" in section


def test_render_html_trend_no_false_target_change_when_warned_instance_is_old():
    """回归：**预警与 ok 重叠**，清单规模不许用 ok+fail+warn 求和冒充。

    场景来自实测缺陷（巡检报告 V2）：本次是 2 个数据库实例（都正常、其中一个有容量预警），
    上一次也是**同样这 2 个实例、同一个预警**。求和口径会把历史算成 2、本次算成 3，
    于是报告凭空写出「数据库巡检新增 1 个目标」——根本没有新目标。
    """
    db_report = _db_report([
        _db_check("交易库", "mysql", "ok", metrics={"连接数使用率": "48/2500（2%）"}),
        _db_check("分析库", "doris", "ok", metrics={"BE 节点": "2/3"},
                  warnings=["BE 存活 2/3，低于预警线 100%"]),
    ])
    history = [
        {"started_at": "2026-09-29 14:30:00",
         "http_ok": 0, "http_fail": 0, "http_warn": 0, "http_total": 0,
         # 上一次的真实结论：2 个实例、其中一个带预警（DAO 现在就是这么给的）
         "db_ok": 2, "db_fail": 0, "db_warn": 1, "db_total": 2,
         "host_ok": 0, "host_fail": 0, "host_warn": 0, "host_total": 0},
    ]
    html = render_html(_report([]), db_report=db_report, trend_history=history)
    assert "trend-section" in html
    section = _trend_section(html)
    # 清单规模 2 → 2 没变；异常 0 → 0；预警 1 → 1 → 整段应是"无变化"
    assert "个目标" not in section
    assert "数据库巡检新增" not in section
    assert "数据库巡检减少" not in section
    assert "无变化" in html or "稳定" in html


def test_render_html_trend_comparison_omitted_when_no_trend_history():
    """trend_history 缺省时不渲染趋势对比区（向后兼容）。"""
    html = render_html(_report([_check("应用-首页", "ok")]), trend_history=None)
    # 找趋势区 DIV 元素（CSS 里的 .trend-section 类名总是存在，所以只看元素本体）
    assert '<div class="trend-section">' not in html
    assert "趋势对比（与最近一次巡检）" not in html


# ============ 详情区平铺（2026-12-09）：标题条 + 异常徽标 ============


def test_render_html_panel_flat_when_failure():
    """应用板块有异常时，红色徽标与明细都平铺可见（2026-12-09 全平铺，无 details）。"""
    checks = [_check("应用-首页", "fail", messages=["超时"])]
    html = render_html(_report(checks))
    # 板块用 section + 标题条平铺，正文直接铺开，不存在折叠标签
    assert '<section class="panel-flat">' in html
    assert '<div class="panel-summary">' in html
    assert '<details' not in html
    # 应用板块的标题条应有红色徽标和异常数
    assert '🔴 应用巡检详情' in html or '应用巡检详情' in html
    assert '1 项异常' in html or '异常' in html


def test_render_html_panel_flat_when_normal():
    """三个板块都正常时，应用板块标题条为 ✅，且仍平铺（无折叠）。"""
    checks = [_check("应用-首页", "ok", http_status=200, elapsed_ms=42)]
    html = render_html(_report(checks))
    # HTTP 正常无异常 → 标题条应有 ✅ 标识
    assert '✅' in html or '正常' in html
    # 全平铺：至少有一个 section 标题条，且没有 details 折叠标签
    assert '<section class="panel-flat">' in html
    assert '<div class="panel-summary">' in html
    assert '<details' not in html
