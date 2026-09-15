# iims_server/migrations.py
"""数据库迁移清单。

规则（不要破坏）：
- **只在末尾追加**，绝不改写已发布的迁移——线上的库已经跑过旧脚本了；
- 每个迁移的脚本自带 ``BEGIN`` / ``COMMIT`` 与版本登记，因此是原子的
  （``executescript`` 会先提交挂起事务，所以事务必须写在脚本里，不能靠外层包）；
  **但 executescript 出错时不会替你回滚**——失败时由 ``db.migrate`` 显式
  ``ROLLBACK``，两者缺一不可（见 db.py 里的说明）；
- ``applied_at`` 交给 SQLite 的 ``strftime('now')`` 生成，**它是 UTC 且不带时区**
  （SQLite 的定义），而全仓库其它时间戳走 ``models.now_text()`` 的**本地时间 + 时区偏移**。
  即"两套口径"是客观存在的：``applied_at`` 目前**只写不读**（没有任何展示或比较），
  将来要显示它必须显式转成本地时间，别直接和其它时间戳混着比。
"""

from __future__ import annotations

from typing import NamedTuple

__all__ = ["Migration", "MIGRATIONS", "SCHEMA_VERSION"]


class Migration(NamedTuple):
    version: int
    name: str
    script: str


#: 每个迁移都带上它：第一个迁移要建它，之后的迁移重复执行是无害的。
_PRELUDE = """\
CREATE TABLE IF NOT EXISTS schema_version (
  version    INTEGER PRIMARY KEY,
  name       TEXT NOT NULL,
  applied_at TEXT NOT NULL
);
"""


def _wrap(version: int, name: str, body: str) -> str:
    """包上事务与版本登记。``name`` 只允许是代码里的字面量（会被拼进 SQL）。"""
    if "'" in name:
        raise ValueError(f"迁移名不允许包含单引号：{name}")
    return (
        "BEGIN;\n"
        + _PRELUDE
        + body.strip()
        + "\n"
        + "INSERT INTO schema_version(version, name, applied_at) "
        + f"VALUES ({int(version)}, '{name}', strftime('%Y-%m-%dT%H:%M:%S','now'));\n"
        + "COMMIT;\n"
    )


# 0001：身份与授权（S1）
#
# 说明：
# - membership.role_code 用 CHECK 挡住 'superadmin'——超管是 user.is_superadmin
#   这个用户级标志，不是项目角色（否则会推出"只在这个项目里是超管"这种无意义状态）；
# - membership.project_id 故意不加外键：project 表在 S2 才建，而 SQLite 事后无法
#   给已有表补外键（要重建表）；有效性由 DAO + S2 的启动对账保证；
# - session 里多一列 csrf_token：CSRF token 必须与登录态绑定才有意义；
# - user.password_json 整份存 core.auth 的密码记录（salt/hash/iterations），
#   这样桌面端与服务端共用同一份哈希实现，也能随时提升迭代次数。
_M0001_IDENTITY = """
CREATE TABLE IF NOT EXISTS user (
  id                   TEXT PRIMARY KEY,
  username             TEXT NOT NULL UNIQUE,
  display_name         TEXT NOT NULL DEFAULT '',
  password_json        TEXT NOT NULL,
  must_change_password INTEGER NOT NULL DEFAULT 0,
  is_superadmin        INTEGER NOT NULL DEFAULT 0,
  enabled              INTEGER NOT NULL DEFAULT 1,
  failed_attempts      INTEGER NOT NULL DEFAULT 0,
  locked_until         TEXT,
  last_login_at        TEXT,
  created_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS role (
  code        TEXT PRIMARY KEY,
  name        TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  is_builtin  INTEGER NOT NULL DEFAULT 1,
  rank        INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS membership (
  user_id    TEXT NOT NULL REFERENCES user(id) ON DELETE CASCADE,
  project_id TEXT NOT NULL,
  role_code  TEXT NOT NULL REFERENCES role(code),
  created_at TEXT NOT NULL,
  PRIMARY KEY (user_id, project_id),
  CHECK (role_code <> 'superadmin')
);

CREATE TABLE IF NOT EXISTS session (
  id          TEXT PRIMARY KEY,
  user_id     TEXT NOT NULL REFERENCES user(id) ON DELETE CASCADE,
  csrf_token  TEXT NOT NULL,
  expires_at  TEXT NOT NULL,
  ip          TEXT NOT NULL DEFAULT '',
  user_agent  TEXT NOT NULL DEFAULT '',
  revoked     INTEGER NOT NULL DEFAULT 0,
  created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_session_user ON session(user_id);

CREATE TABLE IF NOT EXISTS audit_log (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  at          TEXT NOT NULL,
  user_id     TEXT,
  action      TEXT NOT NULL,
  object_type TEXT NOT NULL DEFAULT '',
  object_id   TEXT NOT NULL DEFAULT '',
  project_id  TEXT NOT NULL DEFAULT '',
  detail_json TEXT NOT NULL DEFAULT '{}',
  ip          TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_at ON audit_log(at DESC);

CREATE TABLE IF NOT EXISTS app_setting (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

INSERT OR IGNORE INTO role(code, name, description, is_builtin, rank) VALUES
  ('superadmin',    '超级管理员', '全部权限：用户、项目授权与全局设置仅此角色可操作', 1, 30),
  ('project_admin', '项目管理员', '被授权项目内的检查项、调度与飞书通知配置，可触发与停止巡检', 1, 20),
  ('operator',      '巡检执行者', '被授权项目内可触发/停止巡检、查看与下载报告', 1, 10),
  ('viewer',        '只读访客',   '被授权项目内只能查看与下载报告', 1, 0);
"""


# 0002：项目与检查项（S2）
#
# 说明：
# - project.slug 是项目对外的稳定标识（报告目录 / membership.project_id / 审计都用它），
#   所以直接当主键；name 可改、slug 不可改（改名不换目录，规格 §10.1 的历史报告对齐依赖这点）；
# - project.project_id 是 core 的项目身份（uuid4 hex，projects.py:93-104）：配置包导入靠它
#   识别「同一个项目」（bundle_key = project_id or name，classify() 先按 id 再按 name 匹配），
#   不存它会让同一个包导两次变成两个项目。设计文档 §4.1 漏了这一列；
# - 两张检查项表都加 REFERENCES project(slug) ON DELETE CASCADE：新表能加外键就加，
#   删项目时自动清掉检查项。membership 是 S1 的历史表，SQLite 事后补外键要重建表，
#   S2 不重建（有效性由 DAO + 启动对账保证，见 S1 计划 §0.2），
#   tests/test_server_db.py::test_membership_project_id_has_no_foreign_key 会继续钉住这一点；
# - UNIQUE (project_id, name)：桌面端按名字识别检查项（报告分组用「系统名-实例名」），
#   重名会让报告与对账对不上，所以在库层挡住；
# - 默认值一律对齐 core 的磁盘模型：Target.skip_verify 默认 True（core/models.py:58）、
#   Target.expected_status 默认 None（NULL = 期望任意 2xx，checkers.py:288-290）、
#   两边 timeout_seconds 都是 float 5.0。写成 DEFAULT 0 / DEFAULT 200 / DEFAULT 10 会让
#   同一目标在桌面端与服务端行为不同；
# - db_instance.port NOT NULL：DbInstance 构造期必填（db_models.py:38），插入时按
#   config.DB_DEFAULT_PORTS[kind] 取默认；database 必须是 TEXT——Redis 把它当 db index
#   字符串解析（db_checkers.py:120-121），列类型写成 INTEGER 会改变存进去的文本；
# - system 只由 core.models.system_of(name) 推导写入，没有用户输入入口（规格 §4.2）；
#   「未分组」是合法值；
# - password_enc / feishu_webhook_enc 只存密文（AES-256-GCM，AAD 绑定记录与项目，见 Task 4），
#   明文永不落库、永不进日志；空串表示「没有密码 / 没有 webhook」；
# - 末尾两条索引是 S1 遗留（0001 已发布，只能靠新迁移补上）。
_M0002_PROJECTS = """
CREATE TABLE IF NOT EXISTS project (
  slug               TEXT PRIMARY KEY,
  project_id         TEXT NOT NULL UNIQUE,
  name               TEXT NOT NULL,
  customer           TEXT NOT NULL DEFAULT '',
  note               TEXT NOT NULL DEFAULT '',
  enabled            INTEGER NOT NULL DEFAULT 1,
  feishu_webhook_enc TEXT NOT NULL DEFAULT '',
  created_at         TEXT NOT NULL,
  updated_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS http_target (
  id              TEXT PRIMARY KEY,
  project_id      TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
  name            TEXT NOT NULL,
  system          TEXT NOT NULL DEFAULT '',
  url             TEXT NOT NULL,
  expected_status INTEGER,
  timeout_seconds REAL NOT NULL DEFAULT 5.0,
  skip_verify     INTEGER NOT NULL DEFAULT 1,
  enabled         INTEGER NOT NULL DEFAULT 1,
  note            TEXT NOT NULL DEFAULT '',
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL,
  UNIQUE (project_id, name)
);
CREATE INDEX IF NOT EXISTS idx_http_target_project ON http_target(project_id);

CREATE TABLE IF NOT EXISTS db_instance (
  id              TEXT PRIMARY KEY,
  project_id      TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
  name            TEXT NOT NULL,
  system          TEXT NOT NULL DEFAULT '',
  kind            TEXT NOT NULL,
  host            TEXT NOT NULL,
  port            INTEGER NOT NULL,
  username        TEXT NOT NULL DEFAULT '',
  password_enc    TEXT NOT NULL DEFAULT '',
  database        TEXT NOT NULL DEFAULT '',
  timeout_seconds REAL NOT NULL DEFAULT 5.0,
  enabled         INTEGER NOT NULL DEFAULT 1,
  note            TEXT NOT NULL DEFAULT '',
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL,
  UNIQUE (project_id, name)
);
CREATE INDEX IF NOT EXISTS idx_db_instance_project ON db_instance(project_id);

CREATE INDEX IF NOT EXISTS idx_session_expires ON session(expires_at);
CREATE INDEX IF NOT EXISTS idx_membership_project ON membership(project_id);
"""


MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "identity", _wrap(1, "identity", _M0001_IDENTITY)),
    Migration(2, "projects", _wrap(2, "projects", _M0002_PROJECTS)),
)

#: 本程序支持的最高 schema 版本（降级保护用它比对）
SCHEMA_VERSION = MIGRATIONS[-1].version
