"""projects 模块离线测试：项目注册表、slug、增删改、当前项目解析与旧布局迁移。

沿用 test_config.py 的做法：monkeypatch DATA_DIR / REPORTS_DIR 到临时目录，
不触碰真实用户配置与 ~/Documents/巡检报告。
"""

import json
from pathlib import Path

import pytest

import iims.core.config as config
import iims.core.projects as projects
from iims.core.models import Target


@pytest.fixture
def data_dirs(monkeypatch, tmp_path):
    """把数据目录与报告目录都重定向到临时目录，并复位活动项目与注册表缓存。"""
    data_dir = tmp_path / "data"
    reports_dir = tmp_path / "reports"
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "REPORTS_DIR", reports_dir)
    monkeypatch.setattr(config, "ACTIVE_PROJECT", None)
    return data_dir, reports_dir


# ============ slug ============

def test_make_slug_is_sequential_with_ascii_suffix():
    assert projects.make_slug("中免海南", []) == "p-0001"
    assert projects.make_slug("hainan prod", []) == "p-0001-hainan"


def test_make_slug_skips_taken_prefix_including_suffixed():
    """唯一性按 p-%04d 前缀判定，已带尾缀的 slug 也不会被重复分配。"""
    assert projects.make_slug("x", ["p-0001-hainan"]) == "p-0002"
    assert projects.make_slug("x", ["p-0001", "p-0002"]) == "p-0003"


def test_slug_suffix_ignores_short_ascii_words():
    """单个字母不构成尾缀（避免 p-0001-a 这类无意义目录名）。"""
    assert projects.make_slug("客户 a", []) == "p-0001"


@pytest.mark.parametrize(
    "slug",
    ["", ".", "..", "a/b", "a\\b", "a b", "-lead", "trail.", "x" * 65, "中文"],
)
def test_is_safe_slug_rejects_unsafe(slug):
    assert projects.is_safe_slug(slug) is False


@pytest.mark.parametrize("slug", ["p-0001", "p-0001-hainan", "Proj_1.2"])
def test_is_safe_slug_accepts_safe(slug):
    assert projects.is_safe_slug(slug) is True


# ============ 注册表读写 ============

def test_registry_missing_returns_empty(data_dirs):
    assert projects.load_projects() == []
    items, recovered = projects.load_projects_with_status()
    assert items == [] and recovered is False


def test_registry_roundtrip(data_dirs):
    projects.save_projects(
        [projects.Project(slug="p-0001", name="中免海南", customer="中免", note="备注")]
    )
    loaded = projects.load_projects()

    assert len(loaded) == 1
    assert (loaded[0].slug, loaded[0].name, loaded[0].customer, loaded[0].note) == (
        "p-0001", "中免海南", "中免", "备注"
    )


def test_load_backfills_missing_project_id_and_persists(data_dirs):
    """老注册表（没有 project_id）读一次就被补齐并落盘，且此后保持不变。"""
    data_dir, _ = data_dirs
    data_dir.mkdir(parents=True, exist_ok=True)
    config.write_json_atomic(
        data_dir / projects.PROJECTS_FILENAME,
        [{"slug": "p-0001", "name": "老项目", "customer": "", "note": "",
          "created_at": "2026-09-01T10:00:00+08:00"}],
    )

    first = projects.load_projects()
    assert first[0].project_id, "缺 project_id 的老项目应被补上"

    # 已落盘：直接读文件也能看到 id，且再次 load 得到同一个 id（稳定）
    raw = json.loads((data_dir / projects.PROJECTS_FILENAME).read_text(encoding="utf-8"))
    assert raw[0]["project_id"] == first[0].project_id
    assert projects.load_projects()[0].project_id == first[0].project_id


def test_create_project_assigns_unique_project_id(data_dirs):
    first = projects.create_project("甲项目")
    second = projects.create_project("乙项目")

    assert first.project_id and second.project_id
    assert first.project_id != second.project_id


def test_create_project_keeps_imported_project_id(data_dirs):
    """导入场景：沿用包里的 id 便于识别；但已被占用时改为新生成（不让两项目共享）。"""
    existing = projects.create_project("甲项目")

    same = projects.create_project("甲项目副本", project_id=existing.project_id)

    assert same.project_id != existing.project_id


def test_create_project_honours_free_project_id(data_dirs):
    project = projects.create_project("甲项目", project_id="fixed-id-123")
    assert project.project_id == "fixed-id-123"


def test_registry_corrupt_backs_up_and_falls_back(data_dirs):
    data_dir, _ = data_dirs
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / projects.PROJECTS_FILENAME).write_text("{ not json", encoding="utf-8")
    items, recovered = projects.load_projects_with_status()
    assert items == [] and recovered is True
    assert list(data_dir.glob(f"{projects.PROJECTS_FILENAME}.corrupt-*.json"))


def test_registry_skips_invalid_entries(data_dirs):
    data_dir, _ = data_dirs
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / projects.PROJECTS_FILENAME).write_text(
        json.dumps(
            [
                {"slug": "../evil", "name": "越权"},
                {"slug": "p-0001", "name": ""},
                {"slug": "p-0002", "name": "正常"},
            ]
        ),
        encoding="utf-8",
    )
    assert [p.slug for p in projects.load_projects()] == ["p-0002"]


# ============ 增删改 ============

def test_create_project_registers_and_creates_dir(data_dirs):
    project = projects.create_project("中免海南", customer="中免")
    assert project.slug == "p-0001"
    assert project.created_at  # 自动写入时间戳
    assert projects.project_dir("p-0001").is_dir()
    assert projects.get_project("p-0001").name == "中免海南"


def test_create_project_rejects_empty_name(data_dirs):
    with pytest.raises(projects.ProjectError):
        projects.create_project("   ")


def test_create_project_rejects_duplicate_slug(data_dirs):
    projects.create_project("A", slug="p-0001")
    with pytest.raises(projects.ProjectError):
        projects.create_project("B", slug="p-0001")


def test_create_project_seed_defaults_writes_46_targets(data_dirs):
    projects.create_project("默认清单", seed_defaults=True)
    path = projects.project_dir("p-0001") / "targets.json"
    assert len(json.loads(path.read_text(encoding="utf-8"))) == 46


def test_create_project_copy_from_copies_configs(data_dirs):
    source = projects.create_project("来源")
    source_dir = projects.project_dir(source.slug)
    config.write_json_atomic(
        source_dir / "targets.json",
        [Target(name="站点", url="https://example.com").to_dict()],
    )
    config.write_json_atomic(source_dir / "share.json", {"feishu_webhook": "hook"})

    copy = projects.create_project("副本", copy_from=source.slug)
    copy_dir = projects.project_dir(copy.slug)
    assert (copy_dir / "targets.json").exists()
    assert (copy_dir / "share.json").read_text(encoding="utf-8") == (
        source_dir / "share.json"
    ).read_text(encoding="utf-8")
    # 来源项目不受影响
    assert (source_dir / "targets.json").exists()


def test_rename_project_keeps_slug_and_dir(data_dirs):
    projects.create_project("旧名", slug="p-0001-hainan")
    renamed = projects.rename_project("p-0001-hainan", "新名")
    assert renamed.name == "新名"
    assert renamed.slug == "p-0001-hainan"
    assert projects.project_dir("p-0001-hainan").is_dir()


def test_rename_project_keeps_project_id(data_dirs):
    """改名不能换掉项目身份：重建 ``Project`` 时必须带上 ``project_id``。

    只断言返回值是不够的——``rename_project`` 一旦丢 id 并落盘，下一次
    ``load_projects()`` 的懒补齐会**换一个 uuid**（身份丢失），而配置包导入
    正是按 ``project_id`` 识别"同一个项目"（``bundle_key = project_id or name``）：
    同一个包导两次就会变成两个项目。所以这里再读一次，钉住"不会触发懒补齐换 id"。
    """
    created = projects.create_project("旧名", slug="p-0001")
    assert created.project_id

    renamed = projects.rename_project("p-0001", "新名")

    assert renamed.name == "新名"
    assert renamed.project_id == created.project_id
    # 关键断言：重新 load/get 一次身份也不变（懒补齐没有换 id 的机会）
    assert projects.get_project("p-0001").project_id == created.project_id
    assert projects.load_projects()[0].project_id == created.project_id


def test_rename_unknown_project_raises(data_dirs):
    with pytest.raises(projects.UnknownProjectError):
        projects.rename_project("p-9999", "新名")


def test_delete_project_removes_config_but_keeps_reports(data_dirs):
    projects.create_project("待删", slug="p-0001")
    reports = projects.project_reports_dir("p-0001")
    reports.mkdir(parents=True, exist_ok=True)
    (reports / "2026-09-14.html").write_text("x", encoding="utf-8")

    projects.delete_project("p-0001")
    assert projects.get_project("p-0001") is None
    assert not projects.project_dir("p-0001").exists()
    assert (reports / "2026-09-14.html").exists()


def test_delete_project_with_reports_removes_reports(data_dirs):
    projects.create_project("待删", slug="p-0001")
    reports = projects.project_reports_dir("p-0001")
    reports.mkdir(parents=True, exist_ok=True)
    (reports / "2026-09-14.html").write_text("x", encoding="utf-8")

    projects.delete_project("p-0001", delete_reports=True)
    assert not reports.exists()


def test_delete_unknown_project_raises(data_dirs):
    with pytest.raises(projects.UnknownProjectError):
        projects.delete_project("p-9999")


def test_remove_tree_within_refuses_path_outside_root(data_dirs, tmp_path):
    """防越权：root 之外的目录绝不被删除。"""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")

    projects._remove_tree_within(outside, projects.projects_root())
    assert (outside / "keep.txt").exists()


def test_count_project_items(data_dirs):
    project = projects.create_project("计数", seed_defaults=True)
    data_dir, _ = data_dirs
    config.write_json_atomic(
        projects.project_dir(project.slug) / "db_instances.json",
        [{"name": "实例", "kind": "mysql", "host": "10.0.0.1", "port": 3306}],
    )
    assert projects.count_project_items(project.slug) == (46, 1)
    assert projects.count_project_items("p-9999") == (0, 0)


# ============ 当前项目解析 ============

def test_resolve_active_slug_prefers_explicit(data_dirs):
    projects.create_project("A", slug="p-0001")
    projects.create_project("B", slug="p-0002")
    projects.set_last_slug("p-0001")
    assert projects.resolve_active_slug("p-0002") == "p-0002"


def test_resolve_active_slug_unknown_explicit_raises(data_dirs):
    projects.create_project("A", slug="p-0001")
    with pytest.raises(projects.UnknownProjectError):
        projects.resolve_active_slug("p-9999")


def test_resolve_active_slug_falls_back_to_last_then_none(data_dirs):
    projects.create_project("A", slug="p-0001")
    projects.set_last_slug("p-0001")
    assert projects.resolve_active_slug() == "p-0001"

    # 上次记录指向已删除的项目：退回 None（旧布局）
    projects.set_last_slug("p-9999")
    assert projects.resolve_active_slug() is None
    assert projects.resolve_active_slug(None) is None


def test_last_slug_missing_or_corrupt_returns_none(data_dirs):
    assert projects.load_last_slug() is None
    data_dir, _ = data_dirs
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / projects.LAST_FILENAME).write_text("  \n", encoding="utf-8")
    assert projects.load_last_slug() is None


# ============ 初始化：按系统拆分初始数据 ============

def _write_legacy_layout(data_dir: Path, *, targets=None) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    config.write_json_atomic(
        data_dir / "targets.json",
        [
            t.to_dict()
            for t in (targets if targets is not None else [Target(name="站点", url="https://example.com")])
        ],
    )
    config.write_json_atomic(data_dir / "db_instances.json", [])
    config.write_json_atomic(data_dir / "share.json", {"feishu_webhook": "hook"})


def test_group_by_system_keeps_first_seen_order():
    items = [
        Target(name="甲系统-一", url="https://a.example.com"),
        Target(name="乙系统-二", url="https://b.example.com"),
        Target(name="甲系统-三", url="https://c.example.com"),
        Target(name="无分隔符", url="https://d.example.com"),
    ]
    groups = projects.group_by_system(items)
    assert [system for system, _ in groups] == ["甲系统", "乙系统", "未分组"]
    assert [len(members) for _, members in groups] == [2, 1, 1]


def test_default_target_groups_splits_builtin_list_into_three():
    """内置默认清单 → 3 个系统（8 / 19 / 19，共 46 项），顺序稳定。"""
    groups = projects.default_target_groups()
    assert [system for system, _ in groups] == [
        "海南日销品26版系统",
        "新零售平台26版系统",
        "新零售平台26版系统市内店",
    ]
    assert [len(members) for _, members in groups] == [8, 19, 19]
    assert sum(len(members) for _, members in groups) == 46


def test_initialize_projects_splits_builtin_defaults(data_dirs):
    """首次运行（无旧配置）：按系统创建 3 个项目，各自带自己的巡检项目。"""
    result = projects.initialize_projects()

    assert result.performed() is True
    assert [p.name for p in result.created] == [
        "海南日销品26版系统",
        "新零售平台26版系统",
        "新零售平台26版系统市内店",
    ]
    counts = [projects.count_project_items(p.slug) for p in result.created]
    assert [targets for targets, _ in counts] == [8, 19, 19]
    assert projects.load_last_slug() == result.created[0].slug


def test_initialize_projects_targets_land_in_matching_project(data_dirs):
    """每个项目的 targets.json 只含本系统的项（按名称前缀归属）。"""
    result = projects.initialize_projects()
    first = result.created[0]

    data = json.loads(
        (projects.project_dir(first.slug) / "targets.json").read_text(encoding="utf-8")
    )
    assert len(data) == 8
    assert all(entry["name"].startswith("海南日销品26版系统-") for entry in data)


def test_initialize_projects_distributes_legacy_targets_and_instances(data_dirs):
    """有旧配置时：旧数据按系统分发到对应项目，share.json 复制到每个项目。"""
    data_dir, _ = data_dirs
    _write_legacy_layout(
        data_dir,
        targets=[
            Target(name="甲系统-一", url="https://a.example.com"),
            Target(name="甲系统-二", url="https://b.example.com"),
            Target(name="乙系统-三", url="https://c.example.com"),
        ],
    )
    config.write_json_atomic(
        data_dir / "db_instances.json",
        [{"name": "甲系统-库", "kind": "mysql", "host": "10.0.0.1", "port": 3306}],
    )

    result = projects.initialize_projects()

    assert [p.name for p in result.created] == ["甲系统", "乙系统"]
    counts = {p.name: projects.count_project_items(p.slug) for p in result.created}
    assert counts["甲系统"] == (2, 1)
    assert counts["乙系统"] == (1, 0)
    for project in result.created:
        assert (projects.project_dir(project.slug) / "share.json").exists()
    # 旧文件保留在原处（不删除用户数据）
    assert (data_dir / "targets.json").exists()
    assert (data_dir / "db_instances.json").exists()


def test_initialize_projects_instance_only_system_gets_project(data_dirs):
    """只有实例、没有目标的系统同样会建项目。"""
    data_dir, _ = data_dirs
    data_dir.mkdir(parents=True, exist_ok=True)
    config.write_json_atomic(
        data_dir / "targets.json",
        [Target(name="甲系统-一", url="https://a.example.com").to_dict()],
    )
    config.write_json_atomic(
        data_dir / "db_instances.json",
        [{"name": "丙系统-库", "kind": "mysql", "host": "10.0.0.1", "port": 3306}],
    )

    result = projects.initialize_projects()

    assert [p.name for p in result.created] == ["甲系统", "丙系统"]
    assert projects.count_project_items(result.created[1].slug) == (0, 1)


def test_initialize_projects_ungrouped_legacy_becomes_project(data_dirs):
    """名称不含「系统名-」分隔符的旧数据归入「未分组」项目，不丢项。"""
    data_dir, _ = data_dirs
    _write_legacy_layout(
        data_dir, targets=[Target(name="孤立站点", url="https://solo.example.com")]
    )

    result = projects.initialize_projects()

    assert [p.name for p in result.created] == ["未分组"]
    assert projects.count_project_items(result.created[0].slug) == (1, 0)


def test_initialize_projects_is_idempotent(data_dirs):
    first = projects.initialize_projects()
    second = projects.initialize_projects()

    assert first.performed() is True
    assert second.performed() is False
    assert second.created == []
    assert len(projects.load_projects()) == 3


def test_initialize_projects_noop_for_explicitly_empty_config(data_dirs):
    """旧配置显式为空（targets.json 为 []）时不凭空造项目。"""
    data_dir, _ = data_dirs
    _write_legacy_layout(data_dir, targets=[])
    config.write_json_atomic(data_dir / "db_instances.json", [])

    assert projects.initialize_projects().performed() is False
    assert projects.load_projects() == []


def test_initialize_projects_recovers_from_corrupt_legacy_targets(data_dirs):
    """旧 targets.json 损坏：改名备份并回退为内置清单（首次启动不失败）。"""
    data_dir, _ = data_dirs
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "targets.json").write_text("{ 不是 json", encoding="utf-8")

    result = projects.initialize_projects()

    assert len(result.created) == 3
    assert list(data_dir.glob("targets.json.corrupt-*.json"))


def test_initialize_projects_reports_legacy_reports(data_dirs):
    _, reports_dir = data_dirs
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "2026-09-13.html").write_text("x", encoding="utf-8")

    result = projects.initialize_projects()

    assert [p.name for p in result.legacy_reports] == ["2026-09-13.html"]


def test_initialize_preserves_existing_projects_registry(data_dirs):
    """已有注册表时不再初始化（即使旧文件仍在，也不覆盖现有项目体系）。"""
    data_dir, _ = data_dirs
    projects.create_project("已有项目", slug="p-0001")
    _write_legacy_layout(data_dir)

    assert projects.initialize_projects().performed() is False
    assert (data_dir / "targets.json").exists()
    assert len(projects.load_projects()) == 1


def test_legacy_report_files_only_matches_date_html(data_dirs):
    _, reports_dir = data_dirs
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "2026-09-13.html").write_text("x", encoding="utf-8")
    (reports_dir / "2026-09-14.html").write_text("x", encoding="utf-8")
    (reports_dir / "notes.md").write_text("x", encoding="utf-8")
    (reports_dir / "random.html").write_text("x", encoding="utf-8")

    names = [p.name for p in projects.legacy_report_files()]
    assert names == ["2026-09-13.html", "2026-09-14.html"]


def test_archive_legacy_reports_moves_into_project_dir(data_dirs):
    _, reports_dir = data_dirs
    project = projects.create_project("归档", slug="p-0001")
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "2026-09-13.html").write_text("x", encoding="utf-8")

    moved = projects.archive_legacy_reports(project.slug)

    assert [p.name for p in moved] == ["2026-09-13.html"]
    assert (projects.project_reports_dir("p-0001") / "2026-09-13.html").exists()
    assert not (reports_dir / "2026-09-13.html").exists()


def test_archive_legacy_reports_does_not_overwrite_existing(data_dirs):
    _, reports_dir = data_dirs
    project = projects.create_project("归档", slug="p-0001")
    project_reports = projects.project_reports_dir(project.slug)
    project_reports.mkdir(parents=True, exist_ok=True)
    (project_reports / "2026-09-13.html").write_text("项目内", encoding="utf-8")
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "2026-09-13.html").write_text("旧报告", encoding="utf-8")

    moved = projects.archive_legacy_reports(project.slug)

    assert moved == []
    assert (project_reports / "2026-09-13.html").read_text(encoding="utf-8") == "项目内"
    assert (reports_dir / "2026-09-13.html").exists()


# ============ slug 判重必须覆盖"磁盘上还留有数据"（回归）============

def test_create_project_avoids_slug_with_leftover_reports(data_dirs):
    """删项目时保留报告 → 新建项目不得复用该 slug（否则凭空继承旧项目的报告）。"""
    projects.create_project("甲项目", slug="p-0001")
    reports = projects.project_reports_dir("p-0001")
    reports.mkdir(parents=True, exist_ok=True)
    (reports / "甲项目_2026-09-14.html").write_text("旧报告", encoding="utf-8")
    projects.delete_project("p-0001")            # 默认保留报告

    new = projects.create_project("乙项目")

    assert new.slug != "p-0001"
    assert list(projects.project_reports_dir(new.slug).glob("*")) == []


def test_create_project_rejects_explicit_slug_occupied_on_disk(data_dirs):
    """显式指定 slug 时也要挡住"目录里还有数据"的情况。"""
    projects.create_project("甲项目", slug="p-0001")
    projects.delete_project("p-0001")
    projects.project_reports_dir("p-0001").mkdir(parents=True, exist_ok=True)

    with pytest.raises(projects.ProjectError):
        projects.create_project("乙项目", slug="p-0001")


def test_make_slug_avoids_user_dir_in_reports_root(data_dirs):
    """报告根目录下用户自建的同名目录同样要避开，免得把报告写进别人的目录。"""
    _, reports_dir = data_dirs
    (reports_dir / "p-0001").mkdir(parents=True, exist_ok=True)

    project = projects.create_project("甲项目")

    assert project.slug != "p-0001"


# ============ 让位：导入配置包后移除本轮自动初始化的默认项目（v0.4）============

def test_retire_default_projects_removes_config_and_registry(data_dirs):
    initialized = projects.initialize_projects()
    slugs = [p.slug for p in initialized.created]

    retired = projects.retire_default_projects(slugs)

    assert retired == slugs
    assert projects.load_projects() == []
    for slug in slugs:
        assert not projects.project_dir(slug).exists()


def test_retire_default_projects_keeps_report_dir_with_content(data_dirs):
    """用户可能已把历史报告归档进默认项目的报告目录：删项目时不能连带删掉报告。"""
    initialized = projects.initialize_projects()
    slug = initialized.created[0].slug
    reports = projects.project_reports_dir(slug)
    reports.mkdir(parents=True, exist_ok=True)
    (reports / "2026-09-13.html").write_text("旧报告", encoding="utf-8")

    projects.retire_default_projects([slug])

    assert (reports / "2026-09-13.html").exists()


def test_retire_default_projects_cleans_empty_report_dir(data_dirs):
    """空的报告目录顺手删掉，免得它继续占用 slug。"""
    initialized = projects.initialize_projects()
    slug = initialized.created[0].slug
    reports = projects.project_reports_dir(slug)
    reports.mkdir(parents=True, exist_ok=True)

    projects.retire_default_projects([slug])

    assert not reports.exists()


def test_retire_default_projects_is_idempotent_and_scoped(data_dirs):
    initialized = projects.initialize_projects()
    keep = projects.create_project("用户自己的项目")

    assert projects.retire_default_projects(["p-9999"]) == []          # 不存在 → 跳过
    projects.retire_default_projects([p.slug for p in initialized.created])
    assert projects.retire_default_projects(["p-0001"]) == []          # 再删一次无操作
    # 只动传进去的那批，用户自己的项目不受影响
    assert [p.slug for p in projects.load_projects()] == [keep.slug]
