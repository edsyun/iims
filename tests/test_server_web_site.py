# tests/test_server_web_site.py
"""产品站点页（/site，免登录）的契约。

钉三件事（2026-11-12 上线口径）：
1. **免登录可见**：不带任何会话匿名 GET 也必须 200——产品页是纯静态文案，
   没有敏感数据，它是登录页「了解产品」与全站 footer「产品介绍」的落点；
2. **内容渲染**：品牌标语与真实版本号（Jinja 全局 {{ version }}）出现；
3. **context_path 拼接**：默认测试环境带 `/iims` 前缀，登录 CTA 必须指到
   `/iims/login`——漏拼前缀在带前缀部署下会把用户甩出站点。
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
    from iims import __version__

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


def test_site_cmdb_card_links_to_console(server_client):
    """CMDB 资产管理卡片是四张能力卡里**唯一接真实路由**的入口（台账已上线）。

    2026-11-12 用户反馈「CMDB 资产管理没有入口」：卡片此前挂着 `#metrics` 纯锚点，
    产品页看得见进不去。入口指向 ``/projects``（项目列表）而非某个项目的台账页——
    CMDB 是项目作用域路由，而 /site 免登录且**零 DB 查询**（密文扫描豁免的立论基础，
    不能为取"第一个项目"破坏它）：匿名 → /projects 撞登录墙；已登录 → 项目列表
    二级导航「资产台账」。其余三卡仍是 `#metrics` 页内锚点（营销类目无落地页）。
    """
    resp = server_client.get("/site")
    assert resp.status_code == 200
    assert 'href="/projects"' in resp.text
    # 位置约束：链接挂在「CMDB 资产管理」卡片上，且整页恰好一条（其余三卡仍是锚点）。
    assert resp.text.index("CMDB 资产管理") < resp.text.index('href="/projects"')
    assert resp.text.count('class="more" href="/projects"') == 1
