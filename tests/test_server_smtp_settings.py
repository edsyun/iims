# tests/test_server_smtp_settings.py
"""SMTP 配置纯函数的单元测试（设计稿 §11.1）。

覆盖三个函数：``normalize_recipients``、``validate_smtp_form``、``classify_smtp_error``。
全部离线、不连真实 SMTP、不碰 DB。
"""

from __future__ import annotations

import smtplib
import socket
import ssl

import pytest

from iims_server.smtp_settings import (
    classify_smtp_error,
    normalize_recipients,
    validate_recipients,
    validate_smtp_form,
)


# ---------- normalize_recipients ----------


class TestNormalizeRecipients:
    def test_english_comma(self):
        assert normalize_recipients("a@x.com,b@y.com") == ["a@x.com", "b@y.com"]

    def test_chinese_comma(self):
        assert normalize_recipients("a@x.com，b@y.com") == ["a@x.com", "b@y.com"]

    def test_english_semicolon(self):
        assert normalize_recipients("a@x.com;b@y.com") == ["a@x.com", "b@y.com"]

    def test_chinese_semicolon(self):
        assert normalize_recipients("a@x.com；b@y.com") == ["a@x.com", "b@y.com"]

    def test_newline(self):
        assert normalize_recipients("a@x.com\nb@y.com") == ["a@x.com", "b@y.com"]

    def test_mixed_separators(self):
        result = normalize_recipients("a@x.com，b@y.com; c@z.com；d@w.com\ne@v.com")
        assert result == ["a@x.com", "b@y.com", "c@z.com", "d@w.com", "e@v.com"]

    def test_whitespace_stripped(self):
        assert normalize_recipients("  a@x.com  ,  b@y.com  ") == ["a@x.com", "b@y.com"]

    def test_dedup_preserve_order(self):
        assert normalize_recipients("a@x.com, a@x.com, b@y.com") == ["a@x.com", "b@y.com"]

    def test_dedup_multiple(self):
        assert normalize_recipients("a@x.com, b@y.com, a@x.com, b@y.com, c@z.com") == [
            "a@x.com",
            "b@y.com",
            "c@z.com",
        ]

    def test_empty_string(self):
        assert normalize_recipients("") == []

    def test_only_separators(self):
        assert normalize_recipients(",,，；;\n\n") == []

    def test_empty_entries_skipped(self):
        assert normalize_recipients("a@x.com,,b@y.com,,,c@z.com") == [
            "a@x.com",
            "b@y.com",
            "c@z.com",
        ]

    def test_single_address(self):
        assert normalize_recipients("solo@x.com") == ["solo@x.com"]


# ---------- validate_smtp_form ----------


class TestValidateSmtpForm:
    # --- host ---

    def test_host_empty(self):
        errs = validate_smtp_form({"host": "", "port": "465", "user": "u"})
        assert errs["host"] == "SMTP 服务器不能为空"

    def test_host_whitespace_only(self):
        errs = validate_smtp_form({"host": "   ", "port": "465", "user": "u"})
        assert "host" in errs

    def test_host_too_long(self):
        errs = validate_smtp_form({"host": "a" * 256, "port": "465", "user": "u"})
        assert errs["host"] == "SMTP 服务器地址过长（最多 255 字符）"

    def test_host_max_length_ok(self):
        errs = validate_smtp_form({"host": "a" * 255, "port": "465", "user": "u"})
        assert "host" not in errs

    def test_host_single_char_ok(self):
        errs = validate_smtp_form({"host": "a", "port": "465", "user": "u"})
        assert "host" not in errs

    def test_host_with_protocol(self):
        errs = validate_smtp_form({"host": "smtp://mail.example.com", "port": "465", "user": "u"})
        assert "协议前缀" in errs["host"]

    def test_host_with_slash(self):
        errs = validate_smtp_form({"host": "mail.example.com/path", "port": "465", "user": "u"})
        assert "host" in errs

    def test_host_with_at(self):
        errs = validate_smtp_form({"host": "user@mail.example.com", "port": "465", "user": "u"})
        assert "host" in errs

    def test_host_with_space(self):
        errs = validate_smtp_form({"host": "mail example.com", "port": "465", "user": "u"})
        assert "host" in errs

    def test_host_valid_ip(self):
        errs = validate_smtp_form({"host": "192.168.1.1", "port": "465", "user": "u"})
        assert "host" not in errs

    def test_host_valid_hostname(self):
        errs = validate_smtp_form({"host": "mail.example.com", "port": "465", "user": "u"})
        assert "host" not in errs

    # --- port ---

    def test_port_empty(self):
        errs = validate_smtp_form({"host": "h", "port": "", "user": "u"})
        assert errs["port"] == "端口不能为空"

    def test_port_zero(self):
        errs = validate_smtp_form({"host": "h", "port": "0", "user": "u"})
        assert "port" in errs

    def test_port_65536(self):
        errs = validate_smtp_form({"host": "h", "port": "65536", "user": "u"})
        assert "port" in errs

    def test_port_non_numeric(self):
        errs = validate_smtp_form({"host": "h", "port": "abc", "user": "u"})
        assert errs["port"] == "端口必须是 1–65535 的整数"

    def test_port_1_ok(self):
        errs = validate_smtp_form({"host": "h", "port": "1", "user": "u"})
        assert "port" not in errs

    def test_port_65535_ok(self):
        errs = validate_smtp_form({"host": "h", "port": "65535", "user": "u"})
        assert "port" not in errs

    def test_port_465_ok(self):
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "u"})
        assert "port" not in errs

    def test_port_int_type_ok(self):
        errs = validate_smtp_form({"host": "h", "port": 465, "user": "u"})
        assert "port" not in errs

    # --- user ---

    def test_user_empty(self):
        errs = validate_smtp_form({"host": "h", "port": "465", "user": ""})
        assert errs["user"] == "用户名不能为空"

    def test_user_too_long(self):
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "a" * 256})
        assert "过长" in errs["user"]

    def test_user_with_newline(self):
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "user\nname"})
        assert "换行" in errs["user"]

    def test_user_with_cr(self):
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "user\rname"})
        assert "换行" in errs["user"]

    def test_user_valid(self):
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "alerts@example.com"})
        assert "user" not in errs

    # --- password ---

    def test_password_empty_ok(self):
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "u", "password": ""})
        assert "password" not in errs

    def test_password_too_long(self):
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "u", "password": "a" * 257})
        assert errs["password"] == "密码过长（最多 256 字符）"

    def test_password_max_length_ok(self):
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "u", "password": "a" * 256})
        assert "password" not in errs

    def test_password_not_stripped(self):
        """密码不 strip：前后空白视为合法字符，长度按原串计算。"""
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "u", "password": "  pw  "})
        assert "password" not in errs

    def test_password_spaces_only_ok(self):
        """纯空格密码：不 strip，长度 3，合法。"""
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "u", "password": "   "})
        assert "password" not in errs

    # --- from_addr ---

    def test_from_empty_ok(self):
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "u", "from_addr": ""})
        assert "from_addr" not in errs

    def test_from_valid(self):
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "u", "from_addr": "a@b.com"})
        assert "from_addr" not in errs

    def test_from_no_at(self):
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "u", "from_addr": "not-email"})
        assert "邮箱" in errs["from_addr"]

    def test_from_too_long(self):
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "u", "from_addr": "a" * 250 + "@b.com"})
        assert "过长" in errs["from_addr"]

    def test_from_with_newline(self):
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "u", "from_addr": "a@b.com\n"})
        assert "换行" in errs["from_addr"]

    # --- recipients ---

    def test_recipients_empty_ok(self):
        """收件人留空允许保存（语义 = 暂停通知）。"""
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "u", "recipients": ""})
        assert "recipients" not in errs

    def test_recipients_valid(self):
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "u", "recipients": "a@x.com, b@y.com"})
        assert "recipients" not in errs

    def test_recipients_chinese_comma_normalized(self):
        """中文逗号分隔的收件人通过 normalize_recipients 规范化，校验应通过。"""
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "u", "recipients": "a@x.com，b@y.com"})
        assert "recipients" not in errs

    def test_recipients_invalid_email(self):
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "u", "recipients": "not-email"})
        assert "不是合法邮箱" in errs["recipients"]

    def test_recipients_over_50(self):
        addrs = ", ".join(f"u{i}@x.com" for i in range(51))
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "u", "recipients": addrs})
        assert "最多 50 个" in errs["recipients"]

    def test_recipients_exactly_50_ok(self):
        addrs = ", ".join(f"u{i}@x.com" for i in range(50))
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "u", "recipients": addrs})
        assert "recipients" not in errs

    def test_recipients_address_too_long(self):
        long_addr = "a" * 250 + "@x.com"
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "u", "recipients": long_addr})
        assert "过长" in errs["recipients"]

    def test_recipients_address_254_ok(self):
        """254 字符的地址刚好在上限。"""
        addr = "a" * 248 + "@x.com"  # 248 + 6 = 254
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "u", "recipients": addr})
        assert "recipients" not in errs

    def test_recipients_address_255_rejected(self):
        addr = "a" * 249 + "@x.com"  # 249 + 6 = 255
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "u", "recipients": addr})
        assert "过长" in errs["recipients"]

    def test_recipients_crlf_injection(self):
        errs = validate_smtp_form({"host": "h", "port": "465", "user": "u", "recipients": "a@x.com\r\nBcc: evil@y.com"})
        assert "非法字符" in errs["recipients"] or "不是合法邮箱" in errs["recipients"]

    # --- 综合：全部合法 ---

    def test_all_valid(self):
        errs = validate_smtp_form({
            "host": "mail.example.com",
            "port": "465",
            "user": "alerts@example.com",
            "password": "secret",
            "from_addr": "alerts@example.com",
            "recipients": "a@x.com, b@y.com",
        })
        assert errs == {}

    def test_missing_keys_treated_as_empty(self):
        """缺失的键视为空串；必填字段（host/port/user）会报错。"""
        errs = validate_smtp_form({})
        assert "host" in errs
        assert "port" in errs
        assert "user" in errs


# ---------- validate_recipients ----------


class TestValidateRecipients:
    """validate_recipients 是保存路径与测试路径的单一实现源。"""

    def test_empty_string_passes(self):
        assert validate_recipients("") == ""

    def test_valid_recipients_pass(self):
        assert validate_recipients("a@x.com, b@y.com") == ""

    def test_invalid_email_rejected(self):
        err = validate_recipients("not-an-email")
        assert "不是合法邮箱" in err

    def test_over_50_rejected(self):
        addrs = ", ".join(f"u{i}@x.com" for i in range(51))
        err = validate_recipients(addrs)
        assert "最多 50 个" in err

    def test_crlf_rejected(self):
        err = validate_recipients("a@x.com\rb@y.com")
        assert "非法字符" in err

    def test_same_result_as_form_validation(self):
        """同一非法输入，保存路径（validate_smtp_form）与独立调用（validate_recipients）结论一致。"""
        bad_input = "not-an-email"
        # 保存路径
        form_errs = validate_smtp_form({"host": "h", "port": "465", "user": "u", "recipients": bad_input})
        form_err = form_errs.get("recipients", "")
        # 测试路径
        direct_err = validate_recipients(bad_input)
        # 结论一致（文案可能略有差异，但核心判定相同）
        assert ("不是合法邮箱" in form_err) == ("不是合法邮箱" in direct_err)
        assert ("非法字符" in form_err) == ("非法字符" in direct_err)
        assert ("最多" in form_err) == ("最多" in direct_err)
        assert ("过长" in form_err) == ("过长" in direct_err)


# ---------- classify_smtp_error ----------


class TestClassifySmtpError:
    def test_authentication_error(self):
        exc = smtplib.SMTPAuthenticationError(535, b"bad credentials")
        assert "认证失败" in classify_smtp_error(exc)

    def test_ssl_cert_verification_error(self):
        exc = ssl.SSLCertVerificationError("certificate verify failed")
        assert "TLS 证书" in classify_smtp_error(exc)

    def test_ssl_error(self):
        exc = ssl.SSLError("SSL routine error")
        assert "TLS" in classify_smtp_error(exc)

    def test_connection_refused(self):
        exc = ConnectionRefusedError("Connection refused")
        assert "连接失败" in classify_smtp_error(exc)

    def test_gaierror(self):
        exc = socket.gaierror("Name resolution failed")
        assert "连接失败" in classify_smtp_error(exc)

    def test_timeout_error(self):
        exc = TimeoutError("timed out")
        assert "连接失败" in classify_smtp_error(exc)

    def test_socket_timeout(self):
        exc = socket.timeout("timed out")
        assert "连接失败" in classify_smtp_error(exc)

    def test_recipients_refused(self):
        exc = smtplib.SMTPRecipientsRefused({"bad@x.com": (550, b"no such user")})
        assert "收件人拒绝" in classify_smtp_error(exc)

    def test_sender_refused(self):
        exc = smtplib.SMTPSenderRefused(550, b"sender rejected", "from@x.com")
        assert "发件人拒绝" in classify_smtp_error(exc)

    def test_fallback_includes_type_name(self):
        exc = RuntimeError("something unexpected")
        result = classify_smtp_error(exc)
        assert result.startswith("发送失败：")
        assert "RuntimeError" in result

    def test_fallback_does_not_include_message(self):
        """兜底分支只含异常类型名，不含异常消息（避免泄露敏感信息）。"""
        exc = Exception("secret-server.internal.com auth token=abc123")
        result = classify_smtp_error(exc)
        assert "secret-server" not in result
        assert "abc123" not in result
        assert "Exception" in result

    def test_os_error_classified_as_connection(self):
        exc = OSError(101, "Network is unreachable")
        assert "连接失败" in classify_smtp_error(exc)
