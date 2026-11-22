# tests/test_server_web_site.py
"""产品站点页（/site，免登录）的契约。

钉五件事（2026-11-12 上线口径；同日文案重构后扩充）：
1. **免登录可见**：不带任何会话匿名 GET 也必须 200——产品页是纯静态文案，
   没有敏感数据，它是登录页「了解产品」与全站 footer「产品介绍」的落点；
2. **内容渲染**：品牌标语与真实版本号（Jinja 全局 {{ version }}）出现；
3. **context_path 拼接**：登录 CTA 必须经 ``{{ context_path }}`` 拼——漏拼前缀
   在带前缀部署下会把用户甩出站点；
4. **真实入口守卫**：五张有控制台落点的能力卡「了解更多」统一指 /projects
   （项目作用域路由登录墙先例），运维友好卡不挂 more——整页恰好 5 条；
5. **文案不虚构**：营销框架残留（自动化处置 / 秒级 / 自动重试 / 示意数字 /
   死锚列）不许回潮——页面对外描述的每一句话，都必须能在 AGENTS.md §3
   能力表或真实路由里找到出处（模板里引用被删话术的注释一律用 Jinja
   ``{# #}`` 注释，不进响应体，本文件才能这样逐条断言）。
"""

from __future__ import annotations


def test_site_is_anonymous_visible(server_client):
    """匿名（未登录会话）直达 /site 必须 200 且渲染产品页。"""
    resp = server_client.get("/site")
    assert resp.status_code == 200
    assert "让每一次故障" in resp.text
    assert "进入控制台" in resp.text


def test_site_renders_real_version(server_client):
    """版本徽标走 Jinja 全局 {{ version }}，不是设计稿里写死的 build 串。"""
    from iims_server import __version__

    resp = server_client.get("/site")
    assert resp.status_code == 200
    assert f"IIMS v{__version__}" in resp.text
    assert "build 2026.11.12" not in resp.text


def test_site_login_cta_carries_context_path(server_client):
    """登录 / 控制台 CTA 走 context_path 拼接（server_client 夹具无前缀 → 相对根）。"""
    resp = server_client.get("/site")
    assert resp.status_code == 200
    assert 'href="/login"' in resp.text
    # 带 /iims 前缀的部署形态由 tests/test_server_web_asgi.py 的整链用例覆盖，
    # 这里钉的是"模板经 {{ context_path }} 拼接"这个实现口径。


def test_site_capability_cards_link_to_console(server_client):
    """五张有控制台落点的能力卡「了解更多」统一指 /projects，整页恰好 5 条。

    2026-11-12 文案重构前只有 CMDB 卡一条真实入口（其余卡挂 ``#metrics`` 纯锚点，
    产品页看得见进不去）。入口统一指向 ``/projects``（项目列表）而非某个具体页面——
    这些能力都是项目作用域路由，而 /site 免登录且**零 DB 查询**（密文扫描豁免的
    立论基础，不能为取"第一个项目"破坏它）：匿名 → /projects 撞登录墙；已登录 →
    项目列表选项目后二级导航都有对应入口。「运维友好」卡讲的是部署与保留策略，
    控制台内没有对应页面，刻意不挂 more（守卫钉 5 条而非 6 条）。
    """
    resp = server_client.get("/site")
    assert resp.status_code == 200
    for title in (
        "六类对象一键巡检",
        "告警与趋势",
        "慢 SQL 与报告",
        "CMDB 资产台账",
        "多角色协作",
    ):
        assert title in resp.text, f"能力卡缺失：{title}"
    assert resp.text.count('class="more" href="/projects"') == 5
    # 运维友好卡不含 more 链接：从卡标题到所在 section 结束之间不允许再出现。
    tail = resp.text[resp.text.index("运维友好"):]
    assert 'class="more"' not in tail[: tail.index("</section>")]


def test_site_copy_has_no_fabricated_claims(server_client):
    """营销框架残留不许回潮：每条都是页面上真实出现过、已逐条清理的虚构话术。

    出处要求：页面对外描述的每一句话必须能在 AGENTS.md §3 能力表或真实路由里
    找到出处，写不出出处的删掉（2026-11-12 文案重构口径）。逐条对应：
    - 「自动化处置」「处置更稳」：没有自动处置能力，是巡检 + 告警 + 趋势 + 台账；
    - 「秒级」：采集是 daily / hourly 定时 + 手动一键（scheduler.py），不是秒级监控；
    - 「自动重试」：执行器忙时该轮跳过并记原因，不排队不重试（AGENTS §4.4）；
    - 「5 分钟」完成接入：无出处；
    - 「实时监控告警 / 日志分析 / 自动化运维」：母本营销分类，实际是慢 SQL 分析等
      真实模块（且 K8s / 周报 / 多角色没露出，已重组为六张真实模块卡）；
    - 99.99% / MTTR / 12,860 台 / 240 万+ 与「客户环境运行统计」：示意数据，
      与已屏蔽的客户墙同性质；
    - 「资产即代码」：营销黑话；
    - 文档中心 / 更新日志 / 开发者社区 / 招贤纳士 / 联系销售 / 服务条款 / 隐私政策 /
      价格：无真实路由的死锚或内网工具不存在的概念。
    """
    resp = server_client.get("/site")
    assert resp.status_code == 200
    for banned in (
        "自动化处置",
        "秒级",
        "自动重试",
        "5 分钟",
        "实时监控告警",
        "日志分析",
        "自动化运维",
        "99.99",
        "MTTR",
        "12,860",
        "240 万",
        "客户环境",
        "资产即代码",
        "文档中心",
        "更新日志",
        "开发者社区",
        "招贤纳士",
        "联系销售",
        "服务条款",
        "隐私政策",
        "价格",
    ):
        assert banned not in resp.text, f"虚构 / 死锚话术回潮：{banned}"
    # 死锚清零：#footer 曾被 14 条页脚死锚共用，页内只允许真实锚点与真实路由。
    assert 'href="#footer"' not in resp.text
    # 真实口径在场（防「删干净」变成「什么都不敢说」）：
    # 定时粒度 = scheduler.py 的 daily/hourly；保留天数 = retention.py 的分级清理；
    # 四角色中文名 = rbac.py ROLE_LABELS。
    assert "daily / hourly" in resp.text
    assert "90 / 180 / 365" in resp.text
    assert "只读访客" in resp.text
