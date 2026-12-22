"""线协议编解码（`text/plain` + TAB + 字段 base64）。

为什么这份协议值得单独一堆用例：主机侧是 POSIX sh，**没有 JSON 库**，
所以格式必须"任何字节都不破坏结构"——多行输出、引号、反斜杠、空值都得能原样往返。
"""

from __future__ import annotations

import pytest

from iims_server import agent_protocol as proto


def test_plan_round_trips_multiline_commands():
    plan = proto.encode_plan(
        request_id="r1",
        expires_at="2026-09-25T16:00:00+08:00",
        metrics=[("system_type", "cat /etc/os-release | grep PRETTY_NAME"),
                 ("deployed_apps", "systemctl list-units | awk '{print $1}'")],
    )
    lines = [line.split("\t") for line in plan.strip().splitlines()]
    assert lines[0] == ["COLLECT", "yes"]
    assert lines[1] == ["REQUEST_ID", "r1"]
    assert lines[3][0] == "INTERVAL"
    metrics = [line for line in lines if line[0] == "METRIC"]
    assert [m[1] for m in metrics] == ["system_type", "deployed_apps"]
    assert proto.b64_decode(metrics[1][2]).decode() == "systemctl list-units | awk '{print $1}'"


def test_no_collect_carries_the_reason():
    body = proto.encode_no_collect(reason="disabled")
    assert body.splitlines() == ["COLLECT\tno", "REASON\tdisabled", "INTERVAL\t60"]


def test_heartbeat_request_decodes_base64_hostname():
    raw = (
        "agent_version\t1\n"
        f"hostname\t{proto.b64_encode('web-01'.encode())}\n"
        "host_time\t2026-09-25T10:00:03+08:00\n"
    ).encode()
    parsed = proto.decode_heartbeat_request(raw)
    assert (parsed.agent_version, parsed.hostname) == ("1", "web-01")


def test_report_round_trips_multiline_output_and_empty_stderr():
    stdout_b64 = proto.b64_encode("CentOS 7.9\n".encode())
    stderr_b64 = proto.b64_encode("权限不足".encode())
    raw = (
        "REQUEST_ID\tr1\n"
        "AGENT_VERSION\t1\n"
        f"RESULT\tsystem_type\t0\t{stdout_b64}\t\n"
        f"RESULT\tcpu_cores\t1\t{proto.b64_encode(b'8')}\t{stderr_b64}\n"
    ).encode()
    parsed = proto.decode_report(raw)
    assert parsed.request_id == "r1"
    assert [m.name for m in parsed.results] == ["system_type", "cpu_cores"]
    assert parsed.results[0].stdout == "CentOS 7.9\n"
    assert parsed.results[0].stderr == ""
    assert parsed.results[1].exit_code == 1
    assert parsed.results[1].stderr == "权限不足"


@pytest.mark.parametrize(
    "raw,reason",
    [
        (b"AGENT_VERSION\t1\n", "REQUEST_ID"),
        (b"REQUEST_ID\tr1\n", "RESULT"),
        (b"REQUEST_ID\tr1\nRESULT\tcpu_cores\t8\n", "5 个字段"),
        (b"REQUEST_ID\tr1\nRESULT\tcpu_cores\tnot-a-number\t\t\n", "十进制整数"),
        (b"REQUEST_ID\tr1\nRESULT\tcpu_cores\t0\t" + "！！！".encode("utf-8") + b"\t\n", "base64"),
    ],
)
def test_report_rejects_malformed_bodies_with_chinese_reasons(raw, reason):
    with pytest.raises(proto.ProtocolError) as exc:
        proto.decode_report(raw)
    assert reason in str(exc.value)


def test_ack_encodes_the_error_field():
    body = proto.encode_report_ack(saved=13, failed=1, error="1 个指标未采集：采集失败: 无输出")
    lines = dict(line.split("\t", 1) for line in body.strip().splitlines())
    assert lines["SAVED"] == "13"
    assert proto.b64_decode(lines["ERROR"]).decode() == "1 个指标未采集：采集失败: 无输出"
