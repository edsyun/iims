"""部署执行器调用的离线验收：argv、最小环境、临时文件与配置边界。"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys

import pytest

from iims_server import deploy_adapters, paths
from iims_server.core import config
from iims_server.deploy_adapters import ADAPTERS, cleanup_files, sanitized_env, validate_spec


def _mkdir(path):
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "store")
    root = paths.deploy_root()
    for name in ("scripts", "playbooks", "charts", "manifests", "artifacts", "config", "tmp"):
        _mkdir(root / name)
    script = root / "scripts" / "deploy"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o700)
    (root / "playbooks" / "site.yml").write_text("- hosts: all\n  tasks: []\n", encoding="utf-8")
    _mkdir(root / "charts" / "web")
    (root / "charts" / "web" / "Chart.yaml").write_text("apiVersion: v2\nname: web\n", encoding="utf-8")
    (root / "manifests" / "web.yml").write_text("apiVersion: v1\nkind: ConfigMap\n", encoding="utf-8")
    _mkdir(root / "artifacts" / "app")
    (root / "artifacts" / "app" / "1.2.3.jar").write_text("fixture", encoding="utf-8")
    (root / "config" / "ansible.cfg").write_text("[defaults]\n", encoding="utf-8")
    (root / "config" / "kubeconfig").write_text("apiVersion: v1\n", encoding="utf-8")
    for name in ("ansible.cfg", "kubeconfig"):
        (root / "config" / name).chmod(0o600)

    bin_dir = _mkdir(tmp_path / "bin")
    capture = tmp_path / "captured.json"
    for name in ("ansible", "helm", "kubectl"):
        binary = bin_dir / name
        body = (
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            f"with open({str(capture)!r}, 'w', encoding='utf-8') as f:\n"
            "    json.dump({'argv': sys.argv, 'env': dict(os.environ), 'cwd': os.getcwd()}, f)\n"
        )
        binary.write_text(body, encoding="utf-8")
        binary.chmod(0o700)
        monkeypatch.setenv(f"IIMS_DEPLOY_{name.upper()}_BIN", str(binary))
    return {"root": root, "bin_dir": bin_dir, "capture": capture}


def _workdir(env):
    workdir = paths.deploy_tmp_dir() / "run-case"
    _mkdir(workdir)
    return workdir


def _image_spec(executor_kind, definition, *, schema=None, params=None):
    spec = {
        "app": {"name": "巡检服务", "kind": "service", "id": "app-id"},
        "environment": {"name": "测试环境", "kind": "test"},
        "artifact": {
            "version": "1.2.3", "kind": "image",
            "reference": "registry.example.test/team/web:1.2.3", "digest": "",
        },
        "template": {
            "executor_kind": executor_kind,
            "definition": definition,
            "param_schema": schema or [],
        },
        "params": params or {},
    }
    return validate_spec(spec, apply_defaults=True)[0]


def _schedule():
    return [
        {"name": "count", "label": "数量", "type": "number", "required": False,
         "default": 2, "min": 0, "max": 10},
        {"name": "ready", "label": "就绪", "type": "boolean", "required": False, "default": False},
    ]


def _run_fake(argv, env, cwd, capture):
    assert isinstance(argv, list) and all(isinstance(item, str) for item in argv)
    subprocess.run(argv, shell=False, env=env, cwd=cwd, check=True)
    return json.loads(capture.read_text(encoding="utf-8"))


def test_script_adapter_expands_argv_without_shell(env):
    workdir = _workdir(env)
    spec = {
        "app": {"name": "巡检服务", "kind": "service"},
        "environment": {"name": "测试环境", "kind": "test"},
        "artifact": {"version": "1.2.3", "kind": "jar", "reference": "./app//1.2.3.jar"},
        "template": {
            "executor_kind": "script",
            "definition": {"script": "./deploy", "args": [
                "run", "{{artifact.reference}}", "{{params.count}}", "{{params.ready}}",
            ]},
            "param_schema": _schedule(),
        },
        "params": {},
    }
    frozen = validate_spec(spec, apply_defaults=True)[0]
    argv, child_env, cwd, cleanup = ADAPTERS["script"].build_invocation(
        frozen, [], workdir, env["root"],
    )
    assert argv == [
        str(env["root"] / "scripts" / "deploy"),
        "run", str((env["root"] / "artifacts" / "app" / "1.2.3.jar").resolve()), "2", "false",
    ]
    assert cleanup == [] and cwd == str(workdir)
    assert set(child_env) == {"PATH", "LANG", "LC_ALL", "TZ"}
    assert child_env["PATH"] == os.environ["PATH"]
    assert "IIMS_DEPLOY_ANSIBLE_BIN" not in child_env


def test_ansible_adapter_builds_inventory_and_vars(env):
    workdir = _workdir(env)
    spec = _image_spec("ansible", {"playbook": "site.yml"})
    targets = [
        {"seq": 0, "target_id": "t1", "asset_id": "a1", "asset_type": "host",
         "asset_key": "192.0.2.10", "asset_name": "应用主机", "role": "web", "note": "主节点"},
        {"seq": 1, "target_id": "t2", "asset_id": "a2", "asset_type": "mysql",
         "asset_key": "db.internal", "asset_name": "数据库", "role": "db", "note": ""},
    ]
    argv, child_env, cwd, cleanup = ADAPTERS["ansible"].build_invocation(
        spec, targets, workdir, env["root"],
    )
    assert argv[0] == str(env["bin_dir"] / "ansible")
    assert argv[1] == str((env["root"] / "playbooks" / "site.yml").resolve())
    assert argv[2] == "-i" and argv[4] == "-e" and argv[5].startswith("@")
    assert set(child_env) == {"PATH", "LANG", "LC_ALL", "TZ", "ANSIBLE_CONFIG"}
    assert child_env["ANSIBLE_CONFIG"] == str((env["root"] / "config" / "ansible.cfg").resolve())
    assert cwd == str(workdir) and len(cleanup) == 2
    inventory_path, vars_path = argv[3], argv[5][1:]
    assert cleanup == [inventory_path, vars_path]
    for path in cleanup:
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    inventory = json.loads(open(inventory_path, encoding="utf-8").read())
    assert list(inventory["all"]["hosts"]) == ["192.0.2.10"]
    host = inventory["all"]["hosts"]["192.0.2.10"]
    assert host["deploy_role"] == "web" and host["ansible_connection"] == "ssh"
    vars_data = json.loads(open(vars_path, encoding="utf-8").read())
    assert vars_data["app"]["name"] == "巡检服务"
    assert vars_data["params"] == {}
    captured = _run_fake(argv, child_env, cwd, env["capture"])
    assert captured["argv"][1:] == argv[1:]
    assert "IIMS_DEPLOY_ANSIBLE_BIN" not in captured["env"]
    cleanup_files(cleanup)
    assert not os.path.exists(inventory_path) and not os.path.exists(vars_path)


def test_helm_adapter_builds_values_and_argv(env):
    workdir = _workdir(env)
    spec = _image_spec(
        "helm",
        {"chart": "web", "release": "web-api.v1", "namespace": "web", "kube_context": "prod"},
        schema=_schedule(), params={"count": 3},
    )
    argv, child_env, cwd, cleanup = ADAPTERS["helm"].build_invocation(
        spec, [], workdir, env["root"],
    )
    assert argv[0] == str(env["bin_dir"] / "helm")
    assert argv[1:6] == [
        "upgrade", "--install", "web-api.v1",
        str(env["root"] / "charts" / "web"), "--namespace",
    ]
    assert argv[6] == "web" and argv[7] == "-f" and argv[9:] == ["--kube-context", "prod"]
    values_path = argv[8]
    assert cleanup == [values_path]
    assert stat.S_IMODE(os.stat(values_path).st_mode) == 0o600
    values = json.loads(open(values_path, encoding="utf-8").read())
    assert values["artifact"]["version"] == "1.2.3" and values["params"]["count"] == 3
    assert set(child_env) == {"PATH", "LANG", "LC_ALL", "TZ", "KUBECONFIG"}
    assert child_env["KUBECONFIG"] == str((env["root"] / "config" / "kubeconfig").resolve())
    captured = _run_fake(argv, child_env, cwd, env["capture"])
    assert captured["argv"][1:] == argv[1:]
    cleanup_files(cleanup)
    assert not os.path.exists(values_path)


def test_kubectl_adapter_only_builds_apply_argv(env):
    workdir = _workdir(env)
    spec = _image_spec("kubectl", {
        "manifest": "web.yml", "namespace": "web", "kube_context": "prod",
    })
    argv, child_env, cwd, cleanup = ADAPTERS["kubectl"].build_invocation(
        spec, [], workdir, env["root"],
    )
    assert argv == [
        str(env["bin_dir"] / "kubectl"), "apply", "-f",
        str((env["root"] / "manifests" / "web.yml").resolve()),
        "--namespace", "web", "--context", "prod",
    ]
    assert cleanup == [] and cwd == str(workdir)
    assert set(child_env) == {"PATH", "LANG", "LC_ALL", "TZ", "KUBECONFIG"}
    captured = _run_fake(argv, child_env, cwd, env["capture"])
    assert captured["argv"][1:] == argv[1:]


def test_sanitized_env_is_closed_and_rejects_extensions(env, monkeypatch):
    monkeypatch.setenv("IIMS_LEAK_PROBE", "fake-probe")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "fake-probe")
    child = sanitized_env()
    assert set(child) == {"PATH", "LANG", "LC_ALL", "TZ"}
    assert "fake-probe" not in json.dumps(child)
    assert sanitized_env({"KUBECONFIG": "/tmp/kubeconfig"})["KUBECONFIG"] == "/tmp/kubeconfig"
    with pytest.raises(ValueError, match="未允许"):
        sanitized_env({"SSH_AUTH_SOCK": "/tmp/sock"})


@pytest.mark.parametrize("kind,definition,env_name", [
    ("ansible", {"playbook": "site.yml"}, "IIMS_DEPLOY_ANSIBLE_BIN"),
    ("helm", {"chart": "web", "release": "web-api.v1", "namespace": "web"}, "IIMS_DEPLOY_HELM_BIN"),
    ("kubectl", {"manifest": "web.yml"}, "IIMS_DEPLOY_KUBECTL_BIN"),
])
def test_invalid_binary_configuration_is_rejected(env, monkeypatch, kind, definition, env_name):
    workdir = _workdir(env)
    spec = _image_spec(kind, definition)
    targets = [{"asset_type": "host", "asset_key": "192.0.2.10", "role": "web", "note": ""}]
    monkeypatch.delenv(env_name, raising=False)
    with pytest.raises(ValueError, match=env_name):
        ADAPTERS[kind].build_invocation(spec, targets, workdir, env["root"])
    monkeypatch.setenv(env_name, "relative/runner")
    with pytest.raises(ValueError, match="绝对路径"):
        ADAPTERS[kind].build_invocation(spec, targets, workdir, env["root"])
    missing = env["bin_dir"] / f"missing-{kind}"
    monkeypatch.setenv(env_name, str(missing))
    with pytest.raises(ValueError, match=env_name):
        ADAPTERS[kind].build_invocation(spec, targets, workdir, env["root"])


@pytest.mark.parametrize("kind,definition", [
    ("helm", {"chart": "web", "release": "web-api.v1", "namespace": "web"}),
    ("kubectl", {"manifest": "web.yml"}),
])
def test_helm_and_kubectl_require_explicit_kubeconfig(env, kind, definition):
    workdir = _workdir(env)
    spec = _image_spec(kind, definition)
    (env["root"] / "config" / "kubeconfig").unlink()
    with pytest.raises(ValueError, match="kubeconfig"):
        ADAPTERS[kind].build_invocation(spec, [], workdir, env["root"])


def test_ansible_requires_explicit_config_and_host_target(env):
    workdir = _workdir(env)
    spec = _image_spec("ansible", {"playbook": "site.yml"})
    targets = [{"asset_type": "host", "asset_key": "192.0.2.10", "role": "web", "note": ""}]
    (env["root"] / "config" / "ansible.cfg").unlink()
    with pytest.raises(ValueError, match="ansible.cfg"):
        ADAPTERS["ansible"].build_invocation(spec, targets, workdir, env["root"])
    (env["root"] / "config" / "ansible.cfg").write_text("[defaults]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="主机目标"):
        ADAPTERS["ansible"].build_invocation(
            spec, [{"asset_type": "mysql", "asset_key": "db", "role": "", "note": ""}], workdir, env["root"],
        )


def test_config_symlink_must_stay_in_config_dir(env, tmp_path):
    outside = tmp_path / "outside.cfg"
    outside.write_text("[defaults]\n", encoding="utf-8")
    config_path = env["root"] / "config" / "ansible.cfg"
    config_path.unlink()
    config_path.symlink_to(outside)
    spec = _image_spec("ansible", {"playbook": "site.yml"})
    targets = [{"asset_type": "host", "asset_key": "192.0.2.10", "role": "web", "note": ""}]
    with pytest.raises(ValueError, match="超出允许目录"):
        ADAPTERS["ansible"].build_invocation(spec, targets, _workdir(env), env["root"])


def test_build_invocation_revalidates_frozen_inputs(env):
    workdir = _workdir(env)
    source = _image_spec("script", {"script": "deploy", "args": ["run"]})
    # 模板正常但冻结规格缺参数：不得补默认值。
    schema_spec = _image_spec(
        "script", {"script": "deploy", "args": ["run"]},
        schema=_schedule(), params={"count": 1},
    )
    del schema_spec["params"]["ready"]
    with pytest.raises(ValueError, match="缺少已冻结"):
        ADAPTERS["script"].build_invocation(schema_spec, [], workdir, env["root"])
    script = env["root"] / "scripts" / "deploy"
    script.chmod(0o600)
    with pytest.raises(ValueError, match="不可执行"):
        ADAPTERS["script"].build_invocation(source, [], workdir, env["root"])
    script.chmod(0o700)
    ansible_spec = _image_spec("ansible", {"playbook": "site.yml"})
    targets = [{"asset_type": "host", "asset_key": "192.0.2.10", "role": "web", "note": ""}]
    (env["root"] / "playbooks" / "site.yml").unlink()
    with pytest.raises(ValueError, match="不存在"):
        ADAPTERS["ansible"].build_invocation(ansible_spec, targets, workdir, env["root"])
    assert list(workdir.iterdir()) == []


def test_partial_temp_file_failure_cleans_created_files(env, monkeypatch):
    workdir = _workdir(env)
    spec = _image_spec("ansible", {"playbook": "site.yml"})
    targets = [{"asset_type": "host", "asset_key": "192.0.2.10", "role": "web", "note": ""}]
    original = deploy_adapters._write_temp
    calls = []

    def fail_second(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise OSError("disk full")
        return original(*args, **kwargs)

    monkeypatch.setattr(deploy_adapters, "_write_temp", fail_second)
    with pytest.raises(OSError, match="disk full"):
        ADAPTERS["ansible"].build_invocation(spec, targets, workdir, env["root"])
    assert calls == [1, 1]
    assert list(workdir.iterdir()) == []


def test_kubectl_rejects_parameter_schema_before_build(env):
    spec = {
        "app": {"name": "巡检服务", "kind": "service"},
        "environment": {"name": "测试环境", "kind": "test"},
        "artifact": {
            "version": "1.2.3", "kind": "image",
            "reference": "registry.example.test/team/web:1.2.3", "digest": "",
        },
        "template": {
            "executor_kind": "kubectl",
            "definition": {"manifest": "web.yml"},
            "param_schema": _schedule(),
        },
        "params": {},
    }
    with pytest.raises(ValueError, match="kubectl"):
        validate_spec(spec, apply_defaults=True)
