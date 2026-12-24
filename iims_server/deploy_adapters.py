"""部署模板定义、实参与受控执行上下文。"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import paths
from .deploy_ledger import validate_artifact_reference, validate_deploy_text

_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,31}")
_STATIC_ARG_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_PLACEHOLDER_RE = re.compile(r"\{\{([a-z][a-z0-9_.]*)\}\}")
_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
_RESOURCE_RE = re.compile(rf"{_DNS_LABEL}(?:\.{_DNS_LABEL})*")
_CONTEXT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@:/-]{0,127}")
_IDENTIFIER_FORMATS = {
    "service_slug": re.compile(r"[a-z][a-z0-9-]{0,31}"),
    "version": re.compile(r"[0-9]{1,6}(?:[.][0-9]{1,6}){2}"),
}
_SENSITIVE_NAMES = (
    "password", "passwd", "secret", "token", "apikey", "privatekey", "accesskey", "kubeconfig",
)
_SCHEMA_FIELDS = {"name", "label", "type", "required", "help", "default"}
_TYPE_FIELDS = {
    "number": {"min", "max"},
    "boolean": set(),
    "select": {"options"},
    "identifier": {"format"},
}
_CONTEXT_FIELDS = {
    "app": ("name", "kind"),
    "environment": ("name", "kind"),
    "artifact": ("version", "kind", "reference", "digest"),
}


def read_deploy_json(raw: str, field: str) -> Any:
    """解析表单或持久化 JSON，拒绝重复键和非标准数值，不回显原文。"""
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError
            result[key] = value
        return result

    def invalid_constant(_value):
        raise ValueError

    try:
        return json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid_constant)
    except (ValueError, TypeError, RecursionError):
        raise ValueError(f"{field}必须为合法 JSON，且键不能重复") from None


def _number(value: Any) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _parameter_value(item: dict, value: Any, field: str) -> Any:
    kind = item["type"]
    if isinstance(value, str):
        validate_deploy_text(value, field)
    if kind == "number":
        valid = (
            _number(value)
            and ("min" not in item or item["min"] <= value)
            and ("max" not in item or value <= item["max"])
        )
    elif kind == "boolean":
        valid = type(value) is bool
    elif kind == "select":
        valid = isinstance(value, str) and value in item["options"]
    else:
        valid = isinstance(value, str) and _IDENTIFIER_FORMATS[item["format"]].fullmatch(value)
    if not valid:
        raise ValueError(f"{field}的值与声明类型或取值范围不符")
    return value


def validate_param_schema(schema: Any) -> list[dict]:
    if not isinstance(schema, list):
        raise ValueError("参数定义须为 JSON 数组")
    names = set()
    for index, item in enumerate(schema, 1):
        field = f"第 {index} 项参数定义"
        if not isinstance(item, dict) or not {"name", "label", "type", "required"} <= item.keys():
            raise ValueError(f"{field}缺少必需字段")
        name = validate_deploy_text(item["name"], field)
        kind = validate_deploy_text(item["type"], field)
        if not _NAME_RE.fullmatch(name) or name in names:
            raise ValueError(f"{field}的名称无效或重复")
        if any(word in name.replace("_", "") for word in _SENSITIVE_NAMES):
            raise ValueError(f"{field}的名称不能用于传递凭据")
        names.add(name)
        if kind not in _TYPE_FIELDS or item.keys() - _SCHEMA_FIELDS - _TYPE_FIELDS[kind]:
            raise ValueError(f"{field}含未知字段或类型")
        if not validate_deploy_text(item["label"], field).strip():
            raise ValueError(f"{field}须填写显示名称")
        if "help" in item:
            validate_deploy_text(item["help"], field)
        if type(item["required"]) is not bool:
            raise ValueError(f"{field}的必填标志须为布尔值")
        if kind == "number":
            if any(key in item and not _number(item[key]) for key in ("min", "max")):
                raise ValueError(f"{field}的上下限须为有限数字")
            if "min" in item and "max" in item and item["min"] > item["max"]:
                raise ValueError(f"{field}的下限不能大于上限")
        elif kind == "select":
            options = item.get("options")
            if not isinstance(options, list) or not options:
                raise ValueError(f"{field}须提供非空选项")
            for value in options:
                if not _STATIC_ARG_RE.fullmatch(validate_deploy_text(value, field)):
                    raise ValueError(f"{field}含无效选项")
            if len(options) != len(set(options)):
                raise ValueError(f"{field}含重复选项")
        elif kind == "identifier":
            if validate_deploy_text(item.get("format"), field) not in _IDENTIFIER_FORMATS:
                raise ValueError(f"{field}须使用已登记的标识符格式")
        if "default" in item:
            if item["required"]:
                raise ValueError(f"{field}为必填，不能提供默认值")
            _parameter_value(item, item["default"], f"{field}的默认值")
    return schema


def _validate_params(schema: list[dict], params: Any, *, apply_defaults: bool) -> dict:
    if not isinstance(params, dict) or params.keys() - {item["name"] for item in schema}:
        raise ValueError("部署参数不是对象或含未声明的参数")
    result = {}
    for index, item in enumerate(schema, 1):
        name = item["name"]
        field = f"第 {index} 项部署参数"
        if name in params:
            result[name] = _parameter_value(item, params[name], field)
        elif item["required"]:
            raise ValueError(f"{field}须填写")
        elif "default" in item:
            if not apply_defaults:
                raise ValueError(f"{field}缺少已冻结的默认值")
            result[name] = item["default"]
    return result


@dataclass(frozen=True)
class AdapterSpec:
    kind: str
    label: str
    path_field: str
    directory: str
    path_kind: str = "file"
    required_fields: tuple[str, ...] = ()
    optional_fields: tuple[str, ...] = ()

    def validate_definition(
        self, definition: Any, schema: Any, *, root: Path | None = None,
    ) -> tuple[dict, list[dict], Path]:
        schema = validate_param_schema(schema)
        required = {self.path_field, *self.required_fields}
        allowed = required | set(self.optional_fields)
        if not isinstance(definition, dict) or not required <= definition.keys() <= allowed:
            raise ValueError("执行器定义缺少必填字段或包含未知字段")
        if self.kind == "kubectl" and schema:
            raise ValueError("kubectl 模板的参数定义须为空")
        result = dict(definition)
        path_text = validate_deploy_text(definition[self.path_field], "执行器定义路径")
        result[self.path_field], target = paths.deploy_input_path(
            self.directory, path_text, kind=self.path_kind, executable=self.kind == "script", root=root,
        )
        for name in ("release", "namespace"):
            if name in result:
                value = validate_deploy_text(result[name], "发布名称或命名空间")
                if self.kind == "kubectl" and not value:
                    result.pop(name)
                elif len(value) > (53 if name == "release" else 63) or not _RESOURCE_RE.fullmatch(value):
                    raise ValueError("请填写合法的发布名称或命名空间")
        if "kube_context" in result:
            value = validate_deploy_text(result["kube_context"], "集群上下文")
            if not value:
                result.pop("kube_context")
            elif not _CONTEXT_RE.fullmatch(value):
                raise ValueError("请填写合法的集群上下文名称")
        if self.kind == "script":
            _validate_script_args(result["args"], schema)
        return result, schema, target

    def validate_params(self, schema: Any, params: Any, *, apply_defaults: bool = True) -> dict:
        return _validate_params(validate_param_schema(schema), params, apply_defaults=apply_defaults)

    def build_invocation(
        self, spec: dict, targets: list[dict], workdir: Path | str, root: Path | None = None,
    ) -> tuple[list[str], dict[str, str], str, list[str]]:
        return _build_invocation(self.kind, spec, targets, workdir, root)


ADAPTERS = {
    item.kind: item for item in (
        AdapterSpec("script", "脚本", "script", "scripts", required_fields=("args",)),
        AdapterSpec("ansible", "Ansible", "playbook", "playbooks"),
        AdapterSpec("helm", "Helm", "chart", "charts", "directory",
                    ("release", "namespace"), ("kube_context",)),
        AdapterSpec("kubectl", "kubectl", "manifest", "manifests", "either",
                    optional_fields=("namespace", "kube_context")),
    )
}


def adapter_for(kind: str) -> AdapterSpec:
    if not isinstance(kind, str) or kind not in ADAPTERS:
        raise ValueError("请选择已有执行器")
    return ADAPTERS[kind]


def _validate_script_args(args: Any, schema: list[dict]) -> None:
    if not isinstance(args, list):
        raise ValueError("脚本参数须为数组")
    fields = {f"{group}.{name}" for group, names in _CONTEXT_FIELDS.items() for name in names}
    fields.update(f"params.{item['name']}" for item in schema)
    for index, arg in enumerate(args, 1):
        field = f"第 {index} 项脚本参数"
        value = validate_deploy_text(arg, field)
        match = _PLACEHOLDER_RE.fullmatch(value)
        if not _STATIC_ARG_RE.fullmatch(value) and (match is None or match[1] not in fields):
            raise ValueError(f"{field}须为静态标识符或已声明的完整占位符")


def _build_context(spec: dict, params: dict, root: Path | None) -> tuple[dict, str]:
    """投影允许输入执行器的字段，复核产物位置。"""
    try:
        context = {
            group: {name: spec[group][name] for name in fields if name != "digest"}
            for group, fields in _CONTEXT_FIELDS.items()
        }
        context["artifact"]["digest"] = spec["artifact"].get("digest")
    except (KeyError, TypeError, AttributeError):
        raise ValueError("部署快照缺少必要字段") from None
    for group in context.values():
        for key, value in group.items():
            if key != "digest" or value is not None:
                validate_deploy_text(value, "部署上下文字段")
    artifact = context["artifact"]
    reference = validate_artifact_reference(
        artifact["kind"], artifact["reference"], root=root,
    )
    artifact["reference"] = reference.execution_value
    return {**context, "params": params}, reference.value


def expand_script_args(args: list[str], context: dict) -> list[str]:
    expanded = []
    for index, arg in enumerate(args, 1):
        match = _PLACEHOLDER_RE.fullmatch(arg)
        if match is None:
            expanded.append(arg)
            continue
        group, name = match[1].split(".", 1)
        value = context[group].get(name)
        field = f"第 {index} 项脚本参数"
        if value is None or value == "":
            raise ValueError(f"{field}的占位符缺少值")
        text = value if isinstance(value, str) else json.dumps(value, allow_nan=False)
        validate_deploy_text(text, field)
        if text.startswith("-"):
            raise ValueError(f"{field}的值不能以减号开头")
        expanded.append(text)
    return expanded


def validate_spec(
    spec: dict, *, apply_defaults: bool, root: Path | None = None,
) -> tuple[dict, dict, Path]:
    """订单冻结及运行前复核使用同一路径；运行时只读取既有实参。"""
    try:
        template = spec["template"]
        adapter = adapter_for(template["executor_kind"])
        raw_definition, raw_schema, raw_params = template["definition"], template["param_schema"], spec["params"]
    except (KeyError, TypeError):
        raise ValueError("部署快照缺少执行器定义或参数") from None
    definition, schema, executable_input = adapter.validate_definition(raw_definition, raw_schema, root=root)
    params = _validate_params(schema, raw_params, apply_defaults=apply_defaults)
    context, reference = _build_context(spec, params, root)
    if adapter.kind == "script":
        expand_script_args(definition["args"], context)
    normalized = {
        **spec,
        "template": {**template, "definition": definition, "param_schema": schema},
        "artifact": {**spec["artifact"], "reference": reference},
        "params": params,
    }
    return normalized, context, executable_input


_BINARY_ENV = {
    "ansible": ("IIMS_DEPLOY_ANSIBLE_BIN", "Ansible"),
    "helm": ("IIMS_DEPLOY_HELM_BIN", "Helm"),
    "kubectl": ("IIMS_DEPLOY_KUBECTL_BIN", "kubectl"),
}
_BASE_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "TZ")
_ENV_EXTRA_KEYS = ("HOME", "KUBECONFIG", "ANSIBLE_CONFIG")


def sanitized_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """执行子进程的最小环境：PATH 取服务进程现值，其余为固定值。"""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
    }
    if extra:
        if set(extra) - set(_ENV_EXTRA_KEYS):
            raise ValueError("执行环境包含未允许的配置键")
        for key, value in extra.items():
            if value:
                env[key] = value
    return env


def _resolve_binary(kind: str) -> str:
    env_name, label = _BINARY_ENV[kind]
    value = os.environ.get(env_name, "").strip()
    if not value:
        raise ValueError(f"未配置 {label} 可执行文件，请运维设置 {env_name} 为可执行文件的绝对路径")
    binary = Path(value)
    if not binary.is_absolute():
        raise ValueError(f"{label} 可执行文件配置无效，请运维将 {env_name} 设为绝对路径")
    try:
        resolved = binary.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ValueError(f"{label} 可执行文件不存在或无法读取，请运维检查 {env_name}") from None
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise ValueError(f"{label} 可执行文件不可执行，请运维检查 {env_name}")
    return str(resolved)


def _resolve_config(root: Path, name: str, label: str) -> str:
    try:
        base = (root / "config").resolve(strict=True)
        path = (base / name).resolve(strict=True)
        if base not in path.parents:
            raise ValueError("配置路径超出允许目录")
        if not path.is_file() or not os.access(path, os.R_OK):
            raise ValueError("配置不可读取")
    except (OSError, RuntimeError):
        raise ValueError(f"缺少或无法读取 {label} 配置，请运维在部署配置目录准备 config/{name}") from None
    return str(path)


def _write_temp(workdir: Path, prefix: str, content: str) -> str:
    if not workdir.is_dir():
        raise ValueError("执行临时目录不可用，请联系运维检查")
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=".json", dir=str(workdir))
    opened = False
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            opened = True
            handle.write(content)
    except BaseException:
        if not opened:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(name)
        except OSError:
            pass
        raise
    return name


def cleanup_files(paths: list[str]) -> None:
    """删除调用构造产生的临时文件，忽略已不存在或不可删除的条目。"""
    for value in paths:
        try:
            os.unlink(value)
        except OSError:
            pass


def create_workdir() -> Path:
    """创建本次运行独立的 0700 临时目录。"""
    base = paths.deploy_tmp_dir()
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        base.chmod(0o700)
    except OSError:
        pass
    return Path(tempfile.mkdtemp(prefix="deploy-", dir=str(base)))


def cleanup_workdir(workdir: Path | str) -> None:
    shutil.rmtree(str(workdir), ignore_errors=True)


def _inventory_content(targets: list[dict]) -> str:
    hosts: dict[str, dict[str, str]] = {}
    for target in targets:
        if not isinstance(target, dict):
            raise ValueError("部署目标快照无效")
        if target.get("asset_type") != "host":
            continue
        key = validate_deploy_text(target.get("asset_key", ""), "目标资产键").strip()
        role = validate_deploy_text(target.get("role", ""), "目标角色")
        note = validate_deploy_text(target.get("note", ""), "目标备注")
        if not key or key.startswith("-"):
            raise ValueError("Ansible 目标资产键无效")
        if key in hosts:
            raise ValueError("Ansible 目标资产键不能重复")
        hosts[key] = {
            "ansible_host": key,
            "ansible_connection": "ssh",
            "deploy_role": role,
            "deploy_note": note,
        }
    if not hosts:
        raise ValueError("Ansible 需求单至少需要一个主机目标")
    return json.dumps({"all": {"hosts": hosts}}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _dumps(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _build_invocation(
    kind: str, spec: dict, targets: list[dict], workdir: Path | str, root: Path | None,
) -> tuple[list[str], dict[str, str], str, list[str]]:
    base_root = paths.deploy_root() if root is None else Path(root)
    normalized, context, execution_path = validate_spec(spec, apply_defaults=False, root=base_root)
    template = normalized["template"]
    definition = template["definition"]
    workdir_path = Path(workdir)
    if kind == "script":
        args = expand_script_args(definition["args"], context)
        return [str(execution_path), *args], sanitized_env(), str(workdir_path), []
    if kind == "kubectl":
        binary = _resolve_binary(kind)
        kubeconfig = _resolve_config(base_root, "kubeconfig", "kubectl")
        argv = [binary, "apply", "-f", str(execution_path)]
        if definition.get("namespace"):
            argv.extend(["--namespace", definition["namespace"]])
        if definition.get("kube_context"):
            argv.extend(["--context", definition["kube_context"]])
        return argv, sanitized_env({"KUBECONFIG": kubeconfig}), str(workdir_path), []
    if kind == "helm":
        binary = _resolve_binary(kind)
        kubeconfig = _resolve_config(base_root, "kubeconfig", "Helm")
        values = _write_temp(workdir_path, "values-", _dumps(context))
        argv = [
            binary, "upgrade", "--install", definition["release"], str(execution_path),
            "--namespace", definition["namespace"], "-f", values,
        ]
        if definition.get("kube_context"):
            argv.extend(["--kube-context", definition["kube_context"]])
        return argv, sanitized_env({"KUBECONFIG": kubeconfig}), str(workdir_path), [values]
    if kind == "ansible":
        binary = _resolve_binary(kind)
        ansible_config = _resolve_config(base_root, "ansible.cfg", "Ansible")
        inventory_text = _inventory_content(targets)
        created: list[str] = []
        try:
            inventory = _write_temp(workdir_path, "inventory-", inventory_text)
            created.append(inventory)
            vars_file = _write_temp(workdir_path, "vars-", _dumps(context))
            created.append(vars_file)
        except BaseException:
            cleanup_files(created)
            raise
        argv = [binary, str(execution_path), "-i", inventory, "-e", f"@{vars_file}"]
        return argv, sanitized_env({"ANSIBLE_CONFIG": ansible_config}), str(workdir_path), created
    raise ValueError("请选择已有执行器")


#: 部署运行日志的统一上限（§4.4：行数或字节数任一到达即截断并追加提示）
LOG_MAX_LINES = 2000
LOG_MAX_BYTES = 256 * 1024
LOG_LINE_MAX_CHARS = 4096
LOG_TRUNCATED_NOTICE = "日志超出上限，后续已省略"
LOG_LINE_TRUNCATED_SUFFIX = "…（单行过长已截断）"
