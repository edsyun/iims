"""部署台账与冻结快照共用的产物校验。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from urllib.parse import unquote, urlsplit

from . import paths
from .core.log_view import has_deployment_secret

ARTIFACT_KINDS = {
    "image": "容器镜像",
    "jar": "JAR",
    "war": "WAR",
    "package": "安装包",
    "chart": "Helm Chart",
    "binary": "二进制",
    "other": "其他",
}

APP_KINDS = {"application": "应用", "service": "服务"}
ENVIRONMENT_KINDS = {
    "dev": "开发", "test": "测试", "staging": "预发", "prod": "生产", "dr": "容灾", "other": "其他",
}

#: 统一部署资源的两大类别(0052):IDC 机房资源 / 云服务——同一张统一表,仅以类别区分。
RESOURCE_CLASSES = {"onprem_vm": "IDC", "cloud": "云服务"}

#: 资源类型的展示名;未知 kind 原样展示,枚举只为台账下拉与表格显示收口。
RESOURCE_KINDS = {
    "vm": "VM 虚拟机", "cvm": "云服务器 CVM", "clb": "负载均衡 CLB",
    "resource_pack": "资源包", "config_center": "配置注册中心", "mq": "消息队列",
    "db": "云数据库", "other": "其他",
}

#: 云资源的采购口径(线下 VM 恒为既有资产,不带这些属性)。
RESOURCE_OPTIONALITY = {"must": "必选", "optional": "可选"}

#: 每个类别的 ext_json 键集合——**唯一权威**。新增类别专属属性改这里,别在页面各处散落。
_RESOURCE_EXT_KEYS = {
    "onprem_vm": {"os", "system_disk", "data_disk", "vsphere_cluster", "esxi_host", "datastore"},
    "cloud": {"provider", "purchase_type", "spec_detail", "billing_note",
              "quantity", "optionality", "region"},
}


def validate_resource_ext(class_name: str, ext: dict) -> dict:
    """统一部署资源 ext_json 的唯一校验入口。

    只允许本类别的键;quantity 收口为 1-999 整数,optionality 只收 必选/可选,
    其余值按部署文本校验(拒绝凭据与控制字符)并去掉空串。返回清洗后的字典。
    """
    if class_name not in _RESOURCE_EXT_KEYS:
        raise ValueError("请选择有效的资源类别")
    if not isinstance(ext, dict):
        raise ValueError("扩展属性必须是 JSON 对象")
    unknown = sorted(set(ext) - _RESOURCE_EXT_KEYS[class_name])
    if unknown:
        raise ValueError(f"扩展属性含未知键:{'/'.join(unknown)}")
    cleaned: dict = {}
    for key in sorted(_RESOURCE_EXT_KEYS[class_name] & set(ext)):
        value = ext[key]
        if key == "quantity":
            if value in (None, ""):
                continue
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 999:
                raise ValueError("数量必须为 1-999 的整数")
            cleaned[key] = value
        elif key == "optionality":
            if value in (None, ""):
                continue
            if value not in RESOURCE_OPTIONALITY:
                raise ValueError("可选性只支持必选或可选")
            cleaned[key] = value
        else:
            text = validate_deploy_text(str(value), "扩展属性")
            if len(text) > 500:
                raise ValueError("扩展属性单个值不能超过 500 字符")
            if text:
                cleaned[key] = text
    return cleaned


@dataclass(frozen=True)
class LedgerField:
    name: str
    label: str
    required: bool = False
    limit: int = 200


@dataclass(frozen=True)
class LedgerModel:
    table: str
    path: str
    label: str
    id_param: str
    fields: tuple[LedgerField, ...]


_NAME = LedgerField("name", "名称", True)
_KIND = LedgerField("kind", "类型", True)
_APP = LedgerField("app_id", "应用或服务", True)
_NOTE = LedgerField("note", "备注", limit=1000)
BUILTIN_MODELS = MappingProxyType({
    model.path: model for model in (
        LedgerModel("deploy_app", "apps", "应用服务", "app_id", (
            _NAME, _KIND, LedgerField("parent_id", "所属应用"), LedgerField("owner", "负责人"),
            LedgerField("department", "部门"), _NOTE,
        )),
        LedgerModel("deploy_environment", "environments", "环境", "env_id", (_NAME, _KIND, _NOTE)),
        LedgerModel("deploy_artifact", "artifacts", "产物版本", "artifact_id", (
            _APP, LedgerField("version", "版本", True), _KIND,
            LedgerField("reference", "引用", True, 2048), LedgerField("digest", "摘要"), _NOTE,
        )),
        LedgerModel("deploy_target", "targets", "部署目标", "target_id", (
            _APP, LedgerField("environment_id", "环境", True), LedgerField("asset_id", "资产", True),
            LedgerField("role", "角色"), _NOTE,
        )),
        LedgerModel("deploy_template", "templates", "部署模板", "template_id", (
            _APP, _NAME, LedgerField("executor_kind", "执行器", True),
            LedgerField("definition_json", "执行器定义", True),
            LedgerField("param_schema_json", "参数定义", True), _NOTE,
        )),
        LedgerModel("deploy_resource", "resources", "部署资源", "resource_id", (
            LedgerField("class", "资源类别", True),
            LedgerField("kind", "资源类型", True),
            _NAME, LedgerField("environment_id", "环境", True),
            LedgerField("ip", "IP"), LedgerField("spec_text", "配置规格", limit=500),
            LedgerField("apps", "部署应用", limit=500), _NOTE,
            LedgerField("ext_json", "扩展属性(JSON)", limit=4000),
        )),
    )
})

_IMAGE_PART = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
_IMAGE_REFERENCE = re.compile(
    rf"(?:(?:[a-z0-9]+(?:[.-][a-z0-9]+)*)(?::[0-9]{{1,5}})?/)?"
    rf"(?:{_IMAGE_PART}/)*{_IMAGE_PART}(?::[A-Za-z0-9_][A-Za-z0-9_.-]{{0,127}})?"
    rf"(?:@sha256:[a-fA-F0-9]{{64}})?"
)


@dataclass(frozen=True)
class ArtifactReference:
    value: str
    local_path: Path | None = None

    @property
    def execution_value(self) -> str:
        return str(self.local_path) if self.local_path is not None else self.value


def validate_deploy_text(value: str, field: str) -> str:
    """field 只由调用方提供固定字段名，避免回显拒绝输入。"""
    if not isinstance(value, str) or paths.has_control_chars(value):
        raise ValueError(f"{field}必须为不含控制字符的文本")
    if has_deployment_secret(value):
        raise ValueError(f"{field}不能包含凭据信息")
    return value


def validate_artifact_reference(
    kind: str, reference: str, *, root: Path | None = None,
) -> ArtifactReference:
    if kind not in ARTIFACT_KINDS:
        raise ValueError("请选择有效的产物类型")
    reference = validate_deploy_text(reference, "产物引用")
    if not reference or reference.strip() != reference:
        raise ValueError("请填写有效的产物引用")
    if "://" in reference:
        validate_deploy_text(unquote(reference), "产物引用")
        try:
            parsed = urlsplit(reference)
            valid = (
                parsed.scheme in {"https", "repo"} and parsed.hostname
                and parsed.username is None and parsed.password is None
                and "?" not in reference and "#" not in reference
                and "\\" not in reference and not any(char.isspace() for char in reference)
            )
            # 访问 port 才会检查值的范围和格式。
            if valid:
                _ = parsed.port
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("产物地址须使用无凭据、查询串和片段的 HTTPS 或仓库地址")
        return ArtifactReference(reference)
    if kind == "image":
        if not _IMAGE_REFERENCE.fullmatch(reference):
            raise ValueError("请填写有效的镜像坐标，可使用 SHA-256 摘要")
        return ArtifactReference(reference)
    relative, target = paths.deploy_input_path("artifacts", reference, root=root)
    return ArtifactReference(relative, target)


def validate_ledger_fields(model: LedgerModel, values: dict) -> dict:
    cleaned = {}
    for field in model.fields:
        value = validate_deploy_text(values.get(field.name, ""), field.label).strip()
        if field.required and not value:
            raise ValueError(f"请填写{field.label}")
        if len(value) > field.limit:
            raise ValueError(f"{field.label}过长")
        cleaned[field.name] = value
    if model.path == "apps":
        if cleaned["kind"] not in APP_KINDS:
            raise ValueError("请选择有效的应用类型")
        cleaned["parent_id"] = cleaned["parent_id"] or None
        if cleaned["kind"] == "application" and cleaned["parent_id"] is not None:
            raise ValueError("应用不能设置所属应用")
    elif model.path == "environments" and cleaned["kind"] not in ENVIRONMENT_KINDS:
        raise ValueError("请选择有效的环境类型")
    elif model.path == "artifacts":
        cleaned["reference"] = validate_artifact_reference(
            cleaned["kind"], cleaned["reference"],
        ).value
        cleaned["digest"] = cleaned["digest"] or None
    return cleaned
