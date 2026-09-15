# tests/test_server_cli.py
"""CLI：init / init-admin / migrate / doctor（全部离线，用临时目录）。"""

from __future__ import annotations

import sqlite3

import pytest

# init / init-admin 会走 iims_server.auth，它依赖 itsdangerous（server extra）：
# 桌面端的 .venv 没装，所以在没有 server extra 的环境里整模块跳过（被 skip 而不是失败）。
# 与 test_server_auth.py / test_server_web_*.py 是同一条约定（AGENTS.md §2）。
pytest.importorskip("itsdangerous")

from iims_server import cli, db, paths  # noqa: E402


def test_init_creates_key_database_and_first_admin(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("IIMS_ADMIN_PASSWORD", "RootSecret123")
    assert cli.main(["init", "--username", "root"]) == 0
    output = capsys.readouterr().out
    assert "已初始化" in output

    assert paths.secret_key_file().exists()
    conn = db.connect(paths.db_file())
    assert db.schema_version(conn) == db.SCHEMA_VERSION
    from iims_server.dao import users as users_dao

    users = users_dao.list_all(conn)
    conn.close()
    assert [u.username for u in users] == ["root"]
    assert users[0].is_superadmin is True


def test_init_is_idempotent(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("IIMS_ADMIN_PASSWORD", "RootSecret123")
    assert cli.main(["init", "--username", "root"]) == 0
    assert cli.main(["init", "--username", "root"]) == 0  # 再跑一次不报错
    conn = db.connect(paths.db_file())
    from iims_server.dao import users as users_dao

    assert users_dao.count(conn) == 1  # 没有种出第二个超管
    conn.close()


def test_init_can_skip_admin(monkeypatch, tmp_path):
    assert cli.main(["init", "--no-admin"]) == 0
    conn = db.connect(paths.db_file())
    from iims_server.dao import users as users_dao

    assert users_dao.count(conn) == 0
    conn.close()


def test_init_admin_requires_password_from_env_or_tty(monkeypatch, tmp_path, capsys):
    """非交互环境且没有环境变量 → 明确失败，不能静默建一个空密码账号。"""
    monkeypatch.delenv("IIMS_ADMIN_PASSWORD", raising=False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    cli.main(["init", "--no-admin"])
    assert cli.main(["init-admin", "--username", "root"]) != 0
    assert "IIMS_ADMIN_PASSWORD" in capsys.readouterr().err
    conn = db.connect(paths.db_file())
    from iims_server.dao import users as users_dao

    assert users_dao.count(conn) == 0
    conn.close()


def test_init_admin_refuses_when_users_exist(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("IIMS_ADMIN_PASSWORD", "RootSecret123")
    cli.main(["init", "--username", "root"])
    code = cli.main(["init-admin", "--username", "other"])
    assert code != 0
    assert "已有用户" in capsys.readouterr().err
    conn = db.connect(paths.db_file())
    from iims_server.dao import users as users_dao

    assert users_dao.count(conn) == 1
    conn.close()


def test_init_rejects_weak_admin_password(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("IIMS_ADMIN_PASSWORD", "weak")
    assert cli.main(["init", "--username", "root"]) != 0
    assert "至少" in capsys.readouterr().err


def test_init_rejects_bad_username(monkeypatch, tmp_path, capsys):
    # 用户名大小写不敏感：validate_username 会把 "Root" 规范化成 "root"（这不是错误），
    # 所以这里用一个**真正非法**的名字（含空格）。规格见 auth.USERNAME_PATTERN。
    monkeypatch.setenv("IIMS_ADMIN_PASSWORD", "RootSecret123")
    assert cli.main(["init", "--username", "has space"]) != 0
    assert "用户名" in capsys.readouterr().err


def test_init_fails_readably_on_invalid_key_file(tmp_path, capsys):
    """密钥路径被占用但内容非法（非十六进制）→ 中文报错 + 非零退出，而不是 traceback。

    ``_ensure_key`` 里 ``load_key`` 抛的 ``KeyInvalidError`` 必须被翻成人话：
    否则运维只会看到一段 Python 栈，不知道"是哪把密钥坏了、该怎么办"。
    """
    paths.secret_key_file().parent.mkdir(parents=True, exist_ok=True)
    paths.secret_key_file().write_text("这不是十六进制\n", encoding="utf-8")
    assert cli.main(["init", "--no-admin"]) != 0
    captured = capsys.readouterr()
    assert "密钥" in captured.err
    assert "Traceback" not in captured.err


def test_migrate_reports_version(tmp_path, capsys):
    assert cli.main(["migrate"]) == 0
    assert "schema 版本" in capsys.readouterr().out


def test_migrate_detects_downgrade(tmp_path, capsys):
    cli.main(["migrate"])
    conn = db.connect(paths.db_file())
    conn.execute(
        "INSERT INTO schema_version(version, name, applied_at) VALUES (?,?,?)",
        (db.SCHEMA_VERSION + 1, "future", "2030-01-01T00:00:00"),
    )
    conn.close()
    assert cli.main(["migrate"]) != 0
    captured = capsys.readouterr()  # 只能读一次：readouterr() 会清空缓冲区
    assert "降级" in captured.err or "高于" in captured.err


def test_doctor_all_green(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("IIMS_ADMIN_PASSWORD", "RootSecret123")
    cli.main(["init", "--username", "root"])
    capsys.readouterr()
    assert cli.main(["doctor"]) == 0
    output = capsys.readouterr().out
    assert "全部通过" in output
    assert "密钥" in output


def test_doctor_fails_without_key(tmp_path, capsys):
    """只迁移了库、还没建密钥 → doctor 必须在密钥项报 ✗。

    注意 ``migrate`` **不**负责建密钥（那是 init 的事），所以这里本来就处于
    "库已迁移、密钥缺失"的状态，不需要再 unlink 一个并不存在的文件。
    """
    assert cli.main(["migrate"]) == 0
    assert not paths.secret_key_file().exists()
    assert cli.main(["doctor"]) != 0
    assert "密钥" in capsys.readouterr().out


def test_doctor_fails_on_unmigrated_database(tmp_path, capsys):
    assert cli.main(["doctor"]) != 0
    assert "schema" in capsys.readouterr().out


def test_doctor_reports_key_fingerprint(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("IIMS_ADMIN_PASSWORD", "RootSecret123")
    cli.main(["init", "--username", "root"])
    capsys.readouterr()
    cli.main(["doctor"])
    output = capsys.readouterr().out
    assert "指纹" in output


def test_password_is_never_read_from_argv(monkeypatch, tmp_path):
    """口令只走环境变量/TTY：传 --password 必须被拒绝（否则会出现在 ps 里）。"""
    monkeypatch.setenv("IIMS_ADMIN_PASSWORD", "RootSecret123")
    assert cli.main(["init", "--username", "root", "--password", "RootSecret123"]) == 2
    # 参数被拒 → 什么都没建
    assert not paths.db_file().exists()
