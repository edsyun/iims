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


MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "identity", _wrap(1, "identity", _M0001_IDENTITY)),
)

#: 本程序支持的最高 schema 版本（降级保护用它比对）
SCHEMA_VERSION = MIGRATIONS[-1].version
