# tests/test_server_cli_smtp.py
"""CLI：smtp-set / smtp-test（全部离线，用临时目录 + 假 SMTP）。"""

from __future__ import annotations

import pytest

# smtp-set / smtp-test 走 iims_server 的 DAO 与 email_notify，依赖 itsdangerous：
# 桌面端的 .venv 没装，所以在没有 server extra 的环境里整模块跳过（被 skip 而不是失败）。
pytest.importorskip("itsdangerous")

from iims_server import cli, db, paths  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402


@pytest.fixture
def initialized_db(monkeypatch):
    """初始化数据库并创建一个测试项目。"""
    monkeypatch.setenv("IIMS_ADMIN_PASSWORD", "RootSecret123")
    assert cli.main(["init", "--username", "admin"]) == 0
    # 创建一个测试项目
    conn = db.connect(paths.db_file())
    try:
        projects_dao.create(
            all_scope(), conn, name="测试项目", slug="test-project", customer="测试"
        )
    finally:
        conn.close()
    return "test-project"


class TestSmtpSetPasswordSource:
    """smtp-set 的密码来源测试。"""

    def test_smtp_set_rejects_password_argument(self, initialized_db, capsys):
        """--password 参数必须被 argparse 拒绝（退出码 2），防止口令进 argv。"""
        exit_code = cli.main([
            "smtp-set",
            "--project", initialized_db,
            "--host", "smtp.example.com",
            "--password", "secret123",  # 这个参数不应该存在
        ])
        assert exit_code == 2
        captured = capsys.readouterr()
        # argparse 会把错误打到 stderr
        assert "password" in captured.err.lower() or "unrecognized" in captured.err.lower()

    def test_smtp_set_reads_password_from_env(self, initialized_db, monkeypatch, capsys):
        """从 IIMS_SMTP_PASSWORD 环境变量读取密码。"""
        monkeypatch.setenv("IIMS_SMTP_PASSWORD", "EnvPassword123")
        exit_code = cli.main([
            "smtp-set",
            "--project", initialized_db,
            "--host", "smtp.example.com",
            "--user", "testuser",
            "--recipients", "admin@example.com",
        ])
        assert exit_code == 0
        output = capsys.readouterr().out
        assert "已配置" in output
        # 验证密码确实被加密存储（不打印明文）
        assert "EnvPassword123" not in output

    def test_smtp_set_reads_password_from_tty(
        self, initialized_db, monkeypatch, capsys
    ):
        """非 TTY 环境且没有环境变量 → 明确失败。"""
        monkeypatch.delenv("IIMS_SMTP_PASSWORD", raising=False)
        monkeypatch.setattr("sys.stdin.isatty", lambda: False)
        exit_code = cli.main([
            "smtp-set",
            "--project", initialized_db,
            "--host", "smtp.example.com",
        ])
        assert exit_code != 0
        captured = capsys.readouterr()
        assert "IIMS_SMTP_PASSWORD" in captured.err

    def test_smtp_set_clear_password_flag(self, initialized_db, capsys):
        """--clear-password 清空密码，不需要提供新密码。"""
        # 先设置一个密码
        import os
        os.environ["IIMS_SMTP_PASSWORD"] = "InitialPassword"
        try:
            cli.main([
                "smtp-set",
                "--project", initialized_db,
                "--host", "smtp.example.com",
                "--user", "testuser",
            ])
        finally:
            del os.environ["IIMS_SMTP_PASSWORD"]

        # 用 --clear-password 清空
        exit_code = cli.main([
            "smtp-set",
            "--project", initialized_db,
            "--host", "smtp.example.com",
            "--user", "testuser",
            "--clear-password",
        ])
        assert exit_code == 0
        output = capsys.readouterr().out
        assert "密码已清空" in output


class TestSmtpSetFunctionality:
    """smtp-set 功能测试。"""

    def test_smtp_set_creates_configuration(self, initialized_db, monkeypatch, capsys):
        """smtp-set 正确写入 SMTP 配置。"""
        monkeypatch.setenv("IIMS_SMTP_PASSWORD", "TestPassword123")
        exit_code = cli.main([
            "smtp-set",
            "--project", initialized_db,
            "--host", "smtp.example.com",
            "--port", "587",
            "--user", "testuser@example.com",
            "--from", "noreply@example.com",
            "--recipients", "admin@example.com,user@example.com",
            "--no-tls",
        ])
        assert exit_code == 0

        # 验证配置已写入数据库
        conn = db.connect(paths.db_file())
        try:
            config = projects_dao.smtp_config(
                all_scope(), conn, initialized_db
            )
            assert config["host"] == "smtp.example.com"
            assert config["port"] == 587
            assert config["user"] == "testuser@example.com"
            assert config["from_addr"] == "noreply@example.com"
            assert config["recipients"] == "admin@example.com,user@example.com"
            assert config["use_tls"] is False  # --no-tls
            assert config["password_enc"] != ""  # 密码已加密存储
        finally:
            conn.close()

    def test_smtp_set_fails_for_nonexistent_project(self, monkeypatch, capsys):
        """项目不存在时返回退出码 1。"""
        monkeypatch.setenv("IIMS_SMTP_PASSWORD", "TestPassword123")
        # 先初始化数据库（但不创建项目）
        monkeypatch.setenv("IIMS_ADMIN_PASSWORD", "RootSecret123")
        cli.main(["init", "--username", "admin"])

        exit_code = cli.main([
            "smtp-set",
            "--project", "nonexistent-project",
            "--host", "smtp.example.com",
        ])
        assert exit_code == 1
        captured = capsys.readouterr()
        assert "不存在" in captured.err


class TestSmtpTest:
    """smtp-test 命令测试。"""

    def test_smtp_test_success(self, initialized_db, monkeypatch, capsys):
        """发送测试邮件成功。"""
        # 先配置 SMTP
        monkeypatch.setenv("IIMS_SMTP_PASSWORD", "TestPassword123")
        cli.main([
            "smtp-set",
            "--project", initialized_db,
            "--host", "smtp.example.com",
            "--user", "testuser",
            "--recipients", "admin@example.com",
        ])
        capsys.readouterr()  # 清空输出

        # Mock smtplib 避免真实发送
        class MockSMTP:
            def __init__(self, *args, **kwargs):
                pass

            def login(self, *args):
                pass

            def sendmail(self, *args):
                pass

            def quit(self):
                pass

        import smtplib
        monkeypatch.setattr(smtplib, "SMTP", MockSMTP)
        monkeypatch.setattr(smtplib, "SMTP_SSL", MockSMTP)

        exit_code = cli.main([
            "smtp-test",
            "--project", initialized_db,
        ])
        assert exit_code == 0
        output = capsys.readouterr().out
        assert "已发送" in output

    def test_smtp_test_with_custom_recipients(
        self, initialized_db, monkeypatch, capsys
    ):
        """--to 参数指定测试收件人。"""
        # 先配置 SMTP
        monkeypatch.setenv("IIMS_SMTP_PASSWORD", "TestPassword123")
        cli.main([
            "smtp-set",
            "--project", initialized_db,
            "--host", "smtp.example.com",
            "--user", "testuser",
            "--recipients", "admin@example.com",
        ])
        capsys.readouterr()

        # Mock smtplib
        sent_to = []

        class MockSMTP:
            def __init__(self, *args, **kwargs):
                pass

            def login(self, *args):
                pass

            def sendmail(self, from_addr, to_addrs, msg):
                sent_to.extend(to_addrs)

            def quit(self):
                pass

        import smtplib
        monkeypatch.setattr(smtplib, "SMTP", MockSMTP)
        monkeypatch.setattr(smtplib, "SMTP_SSL", MockSMTP)

        exit_code = cli.main([
            "smtp-test",
            "--project", initialized_db,
            "--to", "custom1@example.com,custom2@example.com",
        ])
        assert exit_code == 0
        assert "custom1@example.com" in sent_to
        assert "custom2@example.com" in sent_to

    def test_smtp_test_fails_without_config(self, initialized_db, capsys):
        """未配置 SMTP 时发送失败。"""
        exit_code = cli.main([
            "smtp-test",
            "--project", initialized_db,
        ])
        assert exit_code == 1
        captured = capsys.readouterr()
        assert "失败" in captured.err or "未配置" in captured.err

    def test_smtp_test_output_never_contains_password(
        self, initialized_db, monkeypatch, capsys
    ):
        """输出中绝不包含密码或密文。"""
        secret_password = "SuperSecretPassword123!"
        monkeypatch.setenv("IIMS_SMTP_PASSWORD", secret_password)
        cli.main([
            "smtp-set",
            "--project", initialized_db,
            "--host", "smtp.example.com",
            "--user", "testuser",
            "--recipients", "admin@example.com",
        ])
        capsys.readouterr()

        # Mock smtplib 让发送失败
        import smtplib

        class FailingSMTP:
            def __init__(self, *args, **kwargs):
                pass

            def login(self, *args):
                pass

            def sendmail(self, *args):
                raise Exception("Connection refused")

            def quit(self):
                pass

        monkeypatch.setattr(smtplib, "SMTP", FailingSMTP)
        monkeypatch.setattr(smtplib, "SMTP_SSL", FailingSMTP)

        cli.main([
            "smtp-test",
            "--project", initialized_db,
        ])
        captured = capsys.readouterr()
        # 密码和密文都不应该出现在输出中
        assert secret_password not in captured.out
        assert secret_password not in captured.err
        assert "v1." not in captured.out  # 密文格式
        assert "v1." not in captured.err


class TestSmtpSetOutputSanitization:
    """smtp-set 输出净化测试。"""

    def test_smtp_set_never_prints_password(self, initialized_db, monkeypatch, capsys):
        """smtp-set 输出中绝不打印密码。"""
        secret_password = "MySecretSMTPPassword456"
        monkeypatch.setenv("IIMS_SMTP_PASSWORD", secret_password)
        exit_code = cli.main([
            "smtp-set",
            "--project", initialized_db,
            "--host", "smtp.example.com",
            "--user", "testuser",
            "--recipients", "admin@example.com",
        ])
        assert exit_code == 0
        captured = capsys.readouterr()
        assert secret_password not in captured.out
        assert secret_password not in captured.err

    def test_smtp_set_never_prints_ciphertext(
        self, initialized_db, monkeypatch, capsys
    ):
        """smtp-set 输出中绝不打印密文。"""
        monkeypatch.setenv("IIMS_SMTP_PASSWORD", "SomePassword")
        exit_code = cli.main([
            "smtp-set",
            "--project", initialized_db,
            "--host", "smtp.example.com",
            "--user", "testuser",
            "--recipients", "admin@example.com",
        ])
        assert exit_code == 0
        captured = capsys.readouterr()
        # 密文格式 v1.<base64> 不应该出现
        assert "v1." not in captured.out
        assert "v1." not in captured.err
