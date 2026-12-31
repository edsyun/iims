"""部署输入的离线路径、凭据、参数与快照契约。"""

import copy

import pytest

from iims_server import paths
from iims_server.core import config
from iims_server.deploy_adapters import ADAPTERS, read_deploy_json, validate_spec
from iims_server.deploy_ledger import validate_artifact_reference


@pytest.fixture
def deploy_root(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "store")
    root = paths.deploy_root()
    for directory in ("scripts", "playbooks", "charts", "manifests", "artifacts"):
        (root / directory).mkdir(parents=True)
    script = root / "scripts" / "deploy"
    script.touch(mode=0o700)
    (root / "playbooks" / "play.yml").touch()
    (root / "charts" / "web").mkdir()
    (root / "manifests" / "web.yml").touch()
    (root / "artifacts" / "app").mkdir()
    (root / "artifacts" / "app" / "1.2.3.jar").touch()
    return root


@pytest.mark.parametrize("value", [
    "", "../app.jar", "app/../app.jar", "/etc/hosts", r"C:\tmp\app.jar", "./C:escape",
    "app/\x00.jar", "app/\n.jar", "app/\u202e.jar", "app/", "app/missing.jar",
])
def test_local_artifact_rejects_invalid_paths(deploy_root, value):
    with pytest.raises(ValueError):
        validate_artifact_reference("jar", value)


def test_local_artifact_is_normalized_and_rechecked(deploy_root, monkeypatch, tmp_path):
    artifact = validate_artifact_reference("jar", "./app//./1.2.3.jar")
    assert artifact.value == "app/1.2.3.jar"
    assert artifact.local_path == deploy_root / "artifacts" / artifact.value
    artifact.local_path.chmod(0)
    with pytest.raises(ValueError, match="不可读取"):
        validate_artifact_reference("jar", artifact.value)
    artifact.local_path.unlink()
    outside = tmp_path / "outside.jar"
    outside.touch()
    artifact.local_path.symlink_to(outside)
    with pytest.raises(ValueError, match="超出允许目录"):
        validate_artifact_reference("jar", artifact.value)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "moved")
    assert paths.deploy_tmp_dir() == tmp_path / "moved" / "deploy" / "tmp"
    with pytest.raises(ValueError, match="不存在"):
        validate_artifact_reference("jar", artifact.value)


@pytest.mark.parametrize(("kind", "value"), [
    ("image", "registry.example.test:5000/team/web:release"),
    ("image", "web@sha256:" + "ac4e" * 16),
    ("chart", "https://repo.example.test/charts/web.tgz"),
    ("package", "repo://project/app/1.2.3.tar.gz"),
])
def test_nonlocal_artifact_keeps_reference(kind, value):
    result = validate_artifact_reference(kind, value)
    assert result.value == result.execution_value == value
    assert result.local_path is None


@pytest.mark.parametrize(("kind", "value"), [
    ("package", "http://repo.example.test/a"),
    ("package", "https:///a"),
    ("package", "https://repo.example.test/a?"),
    ("package", "https://repo.example.test/a#"),
    ("package", "https://fake-user:fake-value@repo.example.test/a"),
    ("package", "https://repo.example.test/password%3Dfake-value/a"),
    ("image", "web@sha512:abcdef"),
    ("image", "web@sha256:abcdef"),
])
def test_nonlocal_artifact_rejects_unsupported_or_sensitive_reference(kind, value):
    with pytest.raises(ValueError) as error:
        validate_artifact_reference(kind, value)
    assert "fake-value" not in str(error.value)


def _schema():
    return [
        {"name": "count", "label": "数量", "type": "number", "required": False,
         "default": 0, "min": 0, "max": 10},
        {"name": "ready", "label": "就绪", "type": "boolean", "required": False, "default": False},
        {"name": "mode", "label": "模式", "type": "select", "required": True, "options": ["blue", "green"]},
        {"name": "version", "label": "版本", "type": "identifier", "required": False, "format": "version"},
    ]


def _spec():
    return {
        "app": {"name": "巡检服务", "kind": "service", "id": "hidden-from-environment"},
        "environment": {"name": "测试环境", "kind": "test"},
        "artifact": {"version": "1.2.3", "kind": "jar", "reference": "./app//1.2.3.jar"},
        "template": {
            "executor_kind": "script", "param_schema": _schema(),
            "definition": {"script": "./deploy", "args": ["run", "{{artifact.reference}}", "{{params.ready}}"]},
        },
        "params": {"mode": "green"},
    }


def test_order_defaults_and_execution_context_are_independent(deploy_root):
    source = _spec()
    unchanged = copy.deepcopy(source)
    snapshot, context, script = validate_spec(source, apply_defaults=True)
    assert source == unchanged
    assert snapshot["params"] == {"count": 0, "ready": False, "mode": "green"}
    assert snapshot["artifact"]["reference"] == "app/1.2.3.jar"
    assert snapshot["template"]["definition"]["script"] == "deploy"
    assert context["artifact"]["reference"] == str(deploy_root / "artifacts" / "app" / "1.2.3.jar")
    assert "id" not in context["app"]
    assert script == deploy_root / "scripts" / "deploy"
    assert validate_spec(snapshot, apply_defaults=False)[0] == snapshot
    del snapshot["params"]["ready"]
    with pytest.raises(ValueError, match="缺少已冻结"):
        validate_spec(snapshot, apply_defaults=False)
    script.chmod(0o600)
    with pytest.raises(ValueError, match="不可执行"):
        validate_spec(source, apply_defaults=True)


@pytest.mark.parametrize("params", [
    {}, {"mode": "wrong"}, {"mode": "green", "count": True}, {"mode": "green", "count": 11},
    {"mode": "green", "count": float("inf")}, {"mode": "green", "count": float("nan")},
    {"mode": "green", "ready": 0}, {"mode": "green", "ready": None},
    {"mode": "green", "version": "1.2"}, {"mode": "green", "unknown": "fake-probe"},
    {"mode": "green", "version": "api_key=fake-probe"},
])
def test_invalid_params_are_rejected_without_echo(params):
    with pytest.raises(ValueError) as error:
        ADAPTERS["script"].validate_params(_schema(), params)
    assert "fake-probe" not in str(error.value)


@pytest.mark.parametrize(("index", "extra"), [
    (0, {"min": True}), (0, {"max": -1}), (0, {"options": ["yes"]}), (0, {"default": 11}),
    (1, {"required": "false"}), (2, {"default": "blue"}), (2, {"options": ["blue", "blue"]}),
    (3, {"format": ".*"}), (3, {"name": "access_key"}), (3, {"name": "count"}),
    (3, {"help": "https://fake:fake-probe@repo.test/a"}),
])
def test_invalid_schema_is_rejected_without_echo(index, extra):
    schema = _schema()
    schema[index].update(extra)
    with pytest.raises(ValueError) as error:
        ADAPTERS["script"].validate_params(schema, {"mode": "blue"})
    assert "fake-probe" not in str(error.value)


@pytest.mark.parametrize("arg", [
    "{{params.unknown}}", "build-{{artifact.version}}", "{{artifact.version",
    "{{{{artifact.version}}}}", "{{params.version}}", "{{artifact.digest}}",
    "token=fake-probe",
])
def test_invalid_placeholder_fails_before_any_execution(deploy_root, arg):
    spec = _spec()
    spec["template"]["definition"]["args"] = [arg]
    with pytest.raises(ValueError) as error:
        validate_spec(spec, apply_defaults=True)
    assert "fake-probe" not in str(error.value)


def test_script_placeholder_rejects_option_like_value(deploy_root):
    spec = _spec()
    spec["app"]["name"] = "--verbose"
    spec["template"]["definition"]["args"] = ["{{app.name}}"]
    with pytest.raises(ValueError, match="减号"):
        validate_spec(spec, apply_defaults=True)


@pytest.mark.parametrize(("kind", "definition"), [
    ("ansible", {"playbook": "play.yml"}),
    ("helm", {"chart": "web", "release": "web-api.v1", "namespace": "web"}),
    ("kubectl", {"manifest": "web.yml", "namespace": "web", "kube_context": "cluster-1"}),
])
def test_adapter_definitions_use_only_their_approved_subtree(deploy_root, kind, definition):
    adapter = ADAPTERS[kind]
    assert adapter.validate_definition(definition, [])[0] == definition
    with pytest.raises(ValueError):
        adapter.validate_definition({**definition, "extra": "--debug"}, [])
    with pytest.raises(ValueError):
        adapter.validate_definition({**definition, adapter.path_field: "../scripts/deploy"}, [])


@pytest.mark.parametrize("raw", [
    '{"mode":"green","mode":"fake-probe"}', '{"mode":{"value":1,"value":2}}',
    '{"count":NaN}', '{"broken":"fake-probe"',
])
def test_parser_rejects_bad_json_without_echo(raw):
    with pytest.raises(ValueError) as error:
        read_deploy_json(raw, "部署参数")
    assert "fake-probe" not in str(error.value)
