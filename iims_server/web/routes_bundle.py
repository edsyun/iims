# iims_server/web/routes_bundle.py
"""配置包导入页面：上传 → 预览 → 按项目选模式 → 落库（S2 Task 13）。

**四步式流程（HTTP 无状态，而预览要先解密、口令又不许落盘）**

| 步 | 路由 | 做什么 |
| --- | --- | --- |
| 1 | ``GET /projects/import`` | 上传表单（文件 + 口令），``enctype=multipart/form-data`` |
| 2 | ``POST /projects/import`` | **读取过程中**卡大小 → 写上传件（0600）→ 当场 ``preview()`` → 落一份**不含秘密**的展示件（0600）→ 303 |
| 3 | ``GET /projects/import/{token}`` | 只渲染展示件（**不再解密**）+ 每项目一个 ``<select>`` |
| 4 | ``POST /projects/import/{token}`` | **重新输入口令** → 重算 ``preview()``（以它为准）→ 二次确认闸门 → ``apply()`` → 审计 → 删上传件 → 303 |

**为什么口令不存 session、不落盘，而是第 4 步重输**（计划留的设计空白，见偏差记录）：

- 口令一旦落盘/进 session，就多出一份"可被数据库备份、进程快照、session 存储带走的密钥材料"；
  它只是内存里的一个**派生**秘密（scrypt → AES-GCM），没有任何非它不可的持久化需求。
- 第 3 步是 GET，不能提交口令；所以第 2 步（口令恰在内存里）就把 ``preview()`` 算出来，
  把**纯计划字段**落成展示件。第 4 步用新输入的口令**重新解密并重算 preview**，二次确认与
  ``apply()`` 都以重算结果为准——**不信任**第 3 步的展示件。展示件被篡改的最坏后果仅限"页面
  显示了错误的预览"，改不动落库结果（``apply`` 自己重新 ``read_bundle``）。

**口令"三不"**：不入库、不入日志/审计、不进任何响应体/URL/重定向/异常消息。展示件里逐字段
只有计划字段（见 ``_plan_payload``），没有密码、密文、webhook、口令。

**权限**：整条链路挂**全局** ``MANAGE_PROJECTS``（导入会新建/覆盖项目，属全局动作）；
无能力/未登录 → 404 / 303，与"不存在"同形。

**token 与上传者绑定**：两个超管能力相同，所以第 3/4 步靠展示件里的 ``uploaded_by`` 比对
当前 ``user.id``；不匹配 → **404**（与"不存在"同形，不给出存在性 oracle）。

**上传件布局**：``<IIMS_DATA_DIR>/imports/<uuid4 hex>.iims.json`` + ``<token>.preview.json``，
权限都是 ``0600``，路径**只由 token 决定**（上传的 ``filename`` 只用于展示与审计，绝不参与
路径——否则就是路径穿越面）。每次新上传顺手清掉超过 :data:`UPLOAD_TTL_SECONDS` 的残留。

**同一 token 的 apply 串行化（评审 F1 修复）**：``apply_import`` 是 ``async def``，
``await request.form()`` / ``run_in_threadpool`` 都会让出事件循环，所以**同一 token 的两个
并发 POST 可以先后越过 ``_load_upload``**。落库前用 ``O_CREAT|O_EXCL`` 建
``<token>.lock``（0600 空文件）原子占用：抢不到的那个立刻 200 中文、零副作用；成功/失败
都在 ``finally`` 里放锁（失败放锁 ⇒ 同一 token 可改口令/改模式重试）。**不许**再用
"单 worker 所以请求串行"当论据——实测不成立（双击「开始导入」能复制出两个项目）。

**异步处理的两个不得已**（见偏差记录）：multipart 上传要 ``await file.read()``、动态模式字段
要 ``await request.form()``，所以两个 POST 是 ``async def``；而 ``deps.get_conn`` 是**同步**
依赖（由线程池创建连接，``sqlite3`` 连接有线程亲和），在 ``async def`` 里用它就是
``ProgrammingError``（实测）。因此这两条路由**不声明 conn 依赖**，把"预览/落库"整体放进
``run_in_threadpool`` 的同步助手，在**那个线程里**自己开连接、自己关。
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse

from iims_server.core import project_bundle as core_bundle

from .. import db, paths, rbac
from ..bundle_import import apply as apply_bundle
from ..bundle_import import preview
from ..dao import audit as audit_dao
from ..dao.scope import Scope
from ..models import User
from . import deps
from .rendering import render

__all__ = ["router", "UPLOAD_TTL_SECONDS", "imported_summary"]

router = APIRouter()

_logger = logging.getLogger(__name__)

#: 整条链路的门槛：全局能力（导入会新建/覆盖项目）。
_REQUIRE_MANAGE_PROJECTS = [Depends(deps.require(rbac.Capability.MANAGE_PROJECTS))]

#: 导入模式的三种取值（与 ``core.project_bundle.IMPORT_MODES`` 同源，但页面要中文标签）。
MODE_LABELS = {"new": "新建", "overwrite": "覆盖", "merge": "合并"}

#: 上传件保留时长：超过就顺手清掉（异常中断会留下临时文件，见偏差记录）。
UPLOAD_TTL_SECONDS = 60 * 60

#: 同一 token 的 apply 已被另一个请求占用时的提示（200，零副作用）。
APPLY_BUSY_ERROR = "该导入正在处理中或已完成，请稍后刷新项目列表确认结果，或重新上传配置包"

#: token = ``uuid4().hex``：**32 个小写十六进制**。它同时是"文件名安全"的第一道闸——
#: 不合规的 token 直接 404，绝不拿去做路径拼接。
_TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")

#: 读上传件的块大小：边读边计数，**在读取过程中**卡上限（不能只信 Content-Length）。
_CHUNK_BYTES = 1024 * 1024

#: 展示件的字段白名单（显式列出，将来 ``PlannedProject`` 加字段也不会"顺手"带出敏感值）。
_PLAN_FIELDS = (
    "key", "name", "mode", "matched_slug", "added", "updated", "kept", "removed",
    "targets", "instances", "hosts", "slug_to_use", "slug_reused", "passwords_cleared", "match_kind",
    "agent_tokens",
)

_UPLOAD_SUFFIX = ".iims.json"
_SIDECAR_SUFFIX = ".preview.json"
#: apply 占用锁的后缀（空文件，只在一次 apply 进行中存在）。
_LOCK_SUFFIX = ".lock"

#: 写上传件/展示件的统一 flags。**加 `O_NOFOLLOW`**：路径末段是符号链接时直接失败
#: （ELOOP），否则预置一个指向外部文件的符号链接就能让我们写穿它。**刻意不加 `O_EXCL`**：
#: 两个写点都写**本次新 uuid4 的路径**（正常不碰撞），但写入语义本就允许重写，`O_EXCL`
#: 只会平白多一种"路径已存在"的失败模式，而符号链接这个真实攻击面已由 `O_NOFOLLOW` 关掉。
_WRITE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)


# ---------- 上传件的路径 / 读写 / 清理 ----------


def uploads_dir() -> Path:
    """残留上传件的目录（按调用时读 ``IIMS_DATA_DIR``，绝不模块级固化）。"""
    return Path(paths.data_dir()) / "imports"


def _upload_path(token: str) -> Path:
    return uploads_dir() / f"{token}{_UPLOAD_SUFFIX}"


def _sidecar_path(token: str) -> Path:
    return uploads_dir() / f"{token}{_SIDECAR_SUFFIX}"


def _lock_path(token: str) -> Path:
    return uploads_dir() / f"{token}{_LOCK_SUFFIX}"


def _unlink_quietly(path: Path) -> None:
    """删文件，删不掉也不抛（清理是尽力而为，不该把请求打挂）。"""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _claim_apply(token: str) -> bool:
    """原子占用同一 token 的 apply：``O_CREAT|O_EXCL`` 建 ``<token>.lock``。

    两个并发请求只有一个能建成功；另一个拿到 ``FileExistsError`` 立刻退回（200 中文、
    零副作用）。锁是 **0600 空文件**——不写入口令、路径或任何内容。持有者必须在
    ``finally`` 里 :func:`_release_apply`（失败可重试）。
    """
    try:
        handle = os.open(_lock_path(token), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError:
        return False
    os.close(handle)
    return True


def _release_apply(token: str) -> None:
    """放锁（成功与失败都要放）：失败放锁后同一 token 才能改口令/改模式重试。"""
    _unlink_quietly(_lock_path(token))


def _write_private(path: Path, data: bytes) -> None:
    """以 ``0600`` 写文件（``os.open`` 的 mode 与世界可读窗口无关，再 chmod 兜底）。"""
    handle = os.fdopen(os.open(path, _WRITE_FLAGS, 0o600), "wb")
    with handle:
        handle.write(data)
    os.chmod(path, 0o600)


def cleanup_stale_uploads(*, now: float | None = None) -> None:
    """清掉 ``UPLOAD_TTL_SECONDS`` 之前的残留上传件（**廉价清扫**，尽力而为）。

    **调用点在"新上传的最开始"**：那时新 token 的文件还没写，所以不可能误删本次上传。
    异常中断（进程被杀 / 连接断开）留下的文件就靠这里兜底；进程在 apply 中途被杀留下的
    ``<token>.lock``（以及上传件/展示件）也会在这里被**按 mtime 一并清掉**——即"卡死的锁"
    最多存在 :data:`UPLOAD_TTL_SECONDS`。单文件删除失败只跳过，不让清扫本身把上传打挂。
    """
    directory = uploads_dir()
    cutoff = (time.time() if now is None else now) - UPLOAD_TTL_SECONDS
    try:
        entries = list(directory.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_file() and entry.stat().st_mtime < cutoff:
                entry.unlink()
        except OSError:
            continue


def _remove_upload(token: str) -> None:
    for path in (_upload_path(token), _sidecar_path(token), _lock_path(token)):
        _unlink_quietly(path)      # 删不掉不影响"已落库"这个事实，只留一条残留


class _TooLarge(Exception):
    """读取过程中超过 ``MAX_FILE_BYTES``。"""


async def _save_upload(upload: UploadFile, path: Path, limit: int) -> int:
    """把上传件写进 ``path``（0600），**边读边计数**，超限即中止并删掉半截文件。

    上限必须在这里强制，而不是只看 ``Content-Length``：分块传输（``Transfer-Encoding:
    chunked``）**没有** Content-Length，只看头就等于不设防。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = os.fdopen(os.open(path, _WRITE_FLAGS, 0o600), "wb")
    total = 0
    try:
        with handle:
            while True:
                chunk = await upload.read(_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise _TooLarge
                handle.write(chunk)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    os.chmod(path, 0o600)
    return total


# ---------- 展示件：写（白名单）/ 读（防御性） ----------


def _plan_payload(plan) -> dict:
    """计划 → 展示件的一行（**字段白名单**，逐个来源字段、不做 ``asdict`` 之类全量导出）。"""
    return {name: getattr(plan, name) for name in _PLAN_FIELDS}


@dataclass(frozen=True)
class PlannedRow:
    """从展示件里读回来的一行（**防御性解析**：坏值一律回落成安全默认，绝不 500）。"""

    key: str = ""
    name: str = ""
    mode: str = ""
    matched_slug: str = ""
    added: int = 0
    updated: int = 0
    kept: int = 0
    removed: int = 0
    targets: int = 0
    instances: int = 0
    hosts: int = 0
    slug_to_use: str = ""
    slug_reused: bool = False
    passwords_cleared: int = 0
    match_kind: str = ""
    agent_tokens: int = 0


def _as_text(value) -> str:
    return value if isinstance(value, str) else ""


def _as_count(value) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _row_from(raw) -> PlannedRow:
    if not isinstance(raw, dict):
        return PlannedRow()
    return PlannedRow(
        key=_as_text(raw.get("key")),
        name=_as_text(raw.get("name")),
        mode=_as_text(raw.get("mode")),
        matched_slug=_as_text(raw.get("matched_slug")),
        added=_as_count(raw.get("added")),
        updated=_as_count(raw.get("updated")),
        kept=_as_count(raw.get("kept")),
        removed=_as_count(raw.get("removed")),
        targets=_as_count(raw.get("targets")),
        instances=_as_count(raw.get("instances")),
        hosts=_as_count(raw.get("hosts")),
        slug_to_use=_as_text(raw.get("slug_to_use")),
        slug_reused=bool(raw.get("slug_reused")),
        passwords_cleared=_as_count(raw.get("passwords_cleared")),
        match_kind=_as_text(raw.get("match_kind")),
        agent_tokens=_as_count(raw.get("agent_tokens")),
    )


class UploadGone(Exception):
    """上传件缺失 / 过期 / 不属于当前用户——与"不存在"同形（404）。"""


class UploadBroken(Exception):
    """展示件损坏——给中文提示让用户重传，而不是 500。"""


def _load_upload(token: str, user_id: str) -> tuple[dict, tuple[PlannedRow, ...]]:
    """读展示件并校验 token 形状与上传者绑定；失败抛 :class:`UploadGone` / :class:`UploadBroken`。"""
    if not isinstance(token, str) or not _TOKEN_RE.match(token):
        raise UploadGone
    if not _upload_path(token).is_file() or not _sidecar_path(token).is_file():
        raise UploadGone
    try:
        raw = json.loads(_sidecar_path(token).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise UploadBroken("导入上传件已损坏或格式不对，请重新上传") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("plans"), list):
        raise UploadBroken("导入上传件已损坏或格式不对，请重新上传")
    if raw.get("uploaded_by") != user_id:
        # 别人的 token（两个超管能力相同）：与不存在同形，不给存在性 oracle
        raise UploadGone
    return raw, tuple(_row_from(item) for item in raw["plans"])


# ---------- 线程池里的同步助手（连接在**同一线程**里开与关） ----------


def _preview_sync(path: Path, passphrase: str, scope: Scope, modes: Mapping[str, str] | None = None):
    conn = db.connect(paths.db_file())
    try:
        return preview(path, passphrase=passphrase, scope=scope, conn=conn, modes=modes)
    finally:
        conn.close()


def _apply_sync(
    path: Path, passphrase: str, modes: Mapping[str, str], scope: Scope,
    master_key: bytes, user_id: str, ip: str, detail: dict,
):
    """落库 + 插审计（**同一个连接、同一个线程**）：审计由路由层负责，适配器不写。"""
    conn = db.connect(paths.db_file())
    try:
        report = apply_bundle(
            path, passphrase=passphrase, modes=modes, scope=scope, conn=conn,
            master_key=master_key,
        )
        audit_dao.record(
            conn,
            action="import_bundle",
            user_id=user_id,
            object_type="project",
            # 多项目动作没有单一对象：明细在 detail（与 batch_* 同款口径）
            object_id="",
            project_id="",
            detail=detail,
            ip=ip,
        )
        return report
    finally:
        conn.close()


# ---------- 页面渲染 ----------


def _redirect(request: Request, path: str) -> RedirectResponse:
    """写操作成功后的 303（POST → GET，避免刷新重复提交）。"""
    return RedirectResponse(deps.context_url(request, path), status_code=303)


def _checked(raw) -> bool:
    return isinstance(raw, str) and raw.strip() == "1"


def _form_text(form, name: str) -> str:
    value = form.get(name)
    return value if isinstance(value, str) else ""


def _not_found(request: Request):
    response = render(request, "404.html")
    response.status_code = 404
    return response


def _upload_page(request: Request, *, error: str = ""):
    return render(
        request, "project_import.html", active="projects", plans=None, error=error,
    )


def _warnings(plans, contains_secrets: bool) -> list[str]:
    """预览提示。

    **主提示按 ``passwords_cleared`` 逐项目给具体损失**（评审 F1）；``match_kind == "name"``
    给"同名但身份不同"的安全阀提示；``contains_secrets=False`` 降级为辅助信息——它只说明
    "包里没有密码"，说明不了"本地口令会不会被清"。
    """
    items: list[str] = []
    for plan in plans:
        if plan.passwords_cleared > 0:
            items.append(
                f"项目「{plan.name}」有 {plan.passwords_cleared} 条同名实例的现有口令将被清空"
            )
        if plan.match_kind == "name":
            items.append(f"项目「{plan.name}」本地存在同名但身份不同的项目，将按合并处理")
        if plan.agent_tokens > 0:
            items.append(
                f"项目「{plan.name}」包含 {plan.agent_tokens} 个主机上报令牌，"
                "导入后已装 agent 无需重装"
            )
    if not contains_secrets:
        items.append("该包不含密码，导入后需要手工补")
    return items


def _destructive(plans) -> list:
    """需要二次确认（与"覆盖"同款）的计划：覆盖，或 merge 会清空现有口令。"""
    return [
        plan
        for plan in plans
        if plan.mode == "overwrite" or (plan.mode == "merge" and plan.passwords_cleared > 0)
    ]


def _preview_page(request: Request, token: str, meta: dict, plans, *, selected=None, error: str = ""):
    return render(
        request,
        "project_import.html",
        active="projects",
        token=token,
        meta=meta,
        plans=plans,
        warnings=_warnings(plans, bool(meta.get("contains_secrets"))),
        needs_confirm=bool(_destructive(plans)),
        contains_secrets=bool(meta.get("contains_secrets")),
        selected=selected or {},
        mode_labels=MODE_LABELS,
        modes=core_bundle.IMPORT_MODES,
        error=error,
    )


def _filename_of(raw: str) -> str:
    """上传的 ``filename`` 只用来**展示与审计**：剥掉路径段（含 Windows 反斜杠）、
    去掉不可打印字符并截断。**绝不**参与存储路径。"""
    text = "".join(ch for ch in str(raw or "") if ch.isprintable()).replace("\\", "/")
    return text.rsplit("/", 1)[-1].strip()[:120]


def _limit_text() -> str:
    limit = core_bundle.MAX_FILE_BYTES
    if limit >= 1024 * 1024:
        return f"{limit // 1024 // 1024} MB"
    return f"{limit} 字节"


def _too_large_error() -> str:
    return f"上传的配置文件太大（超过 {_limit_text()}），已拒绝"


# ---------- 路由：表单 / 上传 ----------


@router.get("/projects/import", dependencies=_REQUIRE_MANAGE_PROJECTS)
def import_form(request: Request):
    """上传表单（**只有超管**）。刻意不接受 ``?error=`` 之类的查询参数：查询串文本绝不进页面。"""
    return _upload_page(request)


@router.post("/projects/import", dependencies=_REQUIRE_MANAGE_PROJECTS)
async def upload_bundle(
    request: Request,
    file: UploadFile | None = File(None),
    passphrase: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
):
    """上传 + 当场预览：校验口令（在内存里）→ 写上传件与展示件 → 303 到预览页。

    失败（太大 / 空文件 / 口令错 / 格式非法）一律 **200 中文错误**，且**不留下任何临时文件**。
    """
    deps.check_csrf(request, csrf_token)
    cleanup_stale_uploads()

    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > core_bundle.MAX_FILE_BYTES:
        # 廉价的早退；真正的强制在 _save_upload 的读取过程里（分块上传没有这个头）
        return _upload_page(request, error=_too_large_error())
    if file is None or not (file.filename or "").strip():
        return _upload_page(request, error="请选择要导入的配置文件")

    token = uuid.uuid4().hex
    path = _upload_path(token)
    try:
        total = await _save_upload(file, path, core_bundle.MAX_FILE_BYTES)
    except _TooLarge:
        return _upload_page(request, error=_too_large_error())
    except OSError as exc:
        _unlink_quietly(path)
        # 评审 F4：OSError 原文常含服务端绝对路径，绝不回显；只记类型名到日志
        _logger.warning("保存上传件失败：%s", type(exc).__name__)
        return _upload_page(request, error="无法保存上传件，请重试或联系管理员")
    if total == 0:
        _unlink_quietly(path)
        return _upload_page(request, error="上传的配置文件是空文件，已拒绝")

    try:
        result = await run_in_threadpool(_preview_sync, path, passphrase, scope)
    except core_bundle.BundleError as exc:
        _unlink_quietly(path)
        return _upload_page(request, error=f"导入失败：{exc}")

    denied = _import_denied_reason(request, result.planned)
    if denied:
        _unlink_quietly(path)
        return _upload_page(request, error=denied)

    meta = {
        "token": token,
        "uploaded_by": user.id,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "filename": _filename_of(file.filename or ""),
        "contains_secrets": bool(result.contains_secrets),
        "skipped": int(result.skipped),
    }
    try:
        _write_private(
            _sidecar_path(token),
            json.dumps(
                {**meta, "plans": [_plan_payload(plan) for plan in result.planned]},
                ensure_ascii=False,
            ).encode("utf-8"),
        )
    except OSError as exc:
        _remove_upload(token)
        _logger.warning("保存导入预览失败：%s", type(exc).__name__)   # 同 F4：不回显原文
        return _upload_page(request, error="无法保存导入预览，请重试或联系管理员")
    return _redirect(request, f"/projects/import/{token}")


# ---------- 路由：预览 / 落库 ----------


@router.get("/projects/import/{token}", dependencies=_REQUIRE_MANAGE_PROJECTS)
def import_preview(
    request: Request,
    token: str,
    user: User = Depends(deps.get_current_user),
):
    """预览页：**只渲染展示件**（不解密、不碰库）。"""
    try:
        meta, plans = _load_upload(token, user.id)
    except UploadGone:
        return _not_found(request)
    except UploadBroken as exc:
        return _upload_page(request, error=str(exc))
    denied = _import_denied_reason(request, plans)
    if denied:
        return _preview_page(request, token, meta, plans, error=denied)
    return _preview_page(request, token, meta, plans)


def _import_denied_reason(request: Request, plans) -> str:
    """M2 导入边界（PRD v4 §5.1.2）：覆盖/合并已有项目要求**当前 Scope + EDIT_PROJECT**。

    ``MANAGE_PROJECTS`` 只代表"可以进入导入流程"，不代表"可以覆盖任何项目"。
    任一目标无权 → 整批拒绝（零写入），不提供"跳过无权项目"的部分导入。
    """
    roles = getattr(request.state, "roles", None) or {}
    global_role = getattr(request.state, "global_role", None)
    strict = bool(getattr(request.state, "strict", False))
    user = getattr(request.state, "user", None)
    for plan in plans:
        if not plan.matched_slug or plan.mode not in ("merge", "overwrite"):
            continue
        if not rbac.can(
            user,
            rbac.Capability.EDIT_PROJECT,
            project_id=plan.matched_slug,
            roles=roles,
            global_role=global_role,
            strict=strict,
        ):
            return (
                f"没有项目「{plan.name}」的编辑权限，已拒绝整批导入；"
                "如需覆盖或合并该项目，请先由安全管理员授予项目角色"
            )
    return ""


def _parse_modes(form) -> dict[str, str]:
    """从表单收 ``mode:<bundle_key>`` → ``{key: mode}``。

    - 值不在闭集合里 → **丢掉**（交给 ``_build_plan`` 回落默认模式，绝不猜成 ``new``）；
    - 表单里多出来的、不在本包里的 key → 由 ``_build_plan`` 的 ``modes.get`` 自然忽略。
    """
    modes: dict[str, str] = {}
    for name, value in form.multi_items():
        if not name.startswith("mode:") or not isinstance(value, str):
            continue
        key = name[len("mode:"):]
        if key and value in core_bundle.IMPORT_MODES:
            modes[key] = value
    return modes


@router.post("/projects/import/{token}", dependencies=_REQUIRE_MANAGE_PROJECTS)
async def apply_import(
    request: Request,
    token: str,
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    master_key: bytes = Depends(deps.get_master_key),
):
    """落库：**重新输入的口令** + 每项目模式 + 二次确认。

    预览与确认闸门都以**本次重算**的 ``preview()`` 为准（第 3 步的展示件只是展示）。

    **同一 token 只有一个请求能真正落库**：``_load_upload`` 之后立刻
    :func:`_claim_apply` 原子占锁（``O_CREAT|O_EXCL``）。抢不到的那个 200 中文、零副作用。
    锁在 ``finally`` 里释放：成功路径随后删掉上传件/展示件，失败路径保留它们供重试。
    """
    form = await request.form()
    deps.check_csrf(request, _form_text(form, "csrf_token"))
    # PRD v4 §5.2：配置包应用属于高风险操作，要求 5 分钟内的密码 + 第二因子再鉴别。
    deps.require_recent_reauth(request)
    try:
        meta, _stored = _load_upload(token, user.id)
    except UploadGone:
        return _not_found(request)
    except UploadBroken as exc:
        return _upload_page(request, error=str(exc))

    # 占用必须在 `_load_upload`（含 uploaded_by 绑定）**之后**：否则别人的 token 会被
    # 先占后 404，等于把上传件从合法所有者手里抢走。
    if not _claim_apply(token):
        return _upload_page(request, error=APPLY_BUSY_ERROR)

    path = _upload_path(token)
    passphrase = _form_text(form, "passphrase")
    modes = _parse_modes(form)

    try:
        try:
            # 用**提交上来的模式**重算（与 apply 共用 `_build_plan`）：确认闸门看的就是将要落库的
            # 那份计划。缺省/非法/多余的 key 都由 `_build_plan` 的 `modes.get(key, default)` 收口。
            result = await run_in_threadpool(_preview_sync, path, passphrase, scope, modes)
        except core_bundle.BundleError as exc:
            return _preview_page(request, token, meta, _stored, selected=modes, error=f"导入失败：{exc}")

        plans = result.planned
        denied = _import_denied_reason(request, plans)
        if denied:
            return _preview_page(
                request, token, meta, plans, selected=modes, error=denied
            )
        if _destructive(plans) and not _checked(_form_text(form, "confirm")):
            return _preview_page(
                request, token, meta, plans, selected=modes,
                error="该导入会覆盖项目或清空现有口令，请勾选二次确认后再提交",
            )

        detail = {
            "filename": str(meta.get("filename") or ""),
            "contains_secrets": bool(result.contains_secrets),
            # 条目数 = 应用巡检 + 数据库巡检 + 主机资产，与 `BundleProject.item_count()`
            # 同口径。不带主机清单的包 `plan.hosts` 天然是 0（host_assets 为空元组），
            # 所以这里不用再判"包有没有主机信息"。
            "items": sum(plan.targets + plan.instances + plan.hosts for plan in plans),
            # 随包迁移的上报令牌哈希个数（包内容口径；只计数，哈希本身绝不进审计）。
            "agent_tokens": sum(plan.agent_tokens for plan in plans),
            "skipped": int(result.skipped),
            "projects": [
                {
                    "name": plan.name,
                    "slug": plan.slug_to_use if plan.mode == "new" else plan.matched_slug,
                    "mode": plan.mode,
                    "added": plan.added,
                    "updated": plan.updated,
                    "kept": plan.kept,
                    "removed": plan.removed,
                }
                for plan in plans
            ],
        }
        try:
            report = await run_in_threadpool(
                _apply_sync, path, passphrase, modes, scope, master_key, user.id,
                deps.client_ip(request), detail,
            )
        except core_bundle.BundleError as exc:
            # 失败时**保留**上传件与展示件：用户可以改口令/改模式后重试
            return _preview_page(request, token, meta, plans, selected=modes, error=f"导入失败：{exc}")
    finally:
        # 成功/失败都放锁：失败放锁 ⇒ 同一 token 可重试；成功随后 _remove_upload 再删件。
        _release_apply(token)

    _remove_upload(token)
    params = [
        "imported=1",
        f"created={len(report.created)}",
        f"overwritten={len(report.overwritten)}",
        f"merged={len(report.merged)}",
        f"items={report.items}",
        f"tokens={report.agent_tokens_restored}",
        f"token_conflicts={report.agent_tokens_conflicts}",
        f"skipped={report.skipped}",
        f"backup={1 if report.backup_dir is not None else 0}",
    ]
    return _redirect(request, "/projects?" + "&".join(params))


def imported_summary(params: Mapping[str, str], *, can_manage_projects: bool = False) -> str:
    """``/projects?imported=1&…`` → 中文摘要（口径照 ``core.ImportReport.summary()``）。

    **查询串里的文本绝不进页面**：这里只把若干计数参数按**严格整数**解析，非数字一律当 0；
    连备份目录也只用 ``backup=1`` 这个布尔开关（路径由服务端自己拼）。

    **备份目录绝对路径只对具备 ``MANAGE_PROJECTS`` 的用户渲染**（评审 F2）：这台服务器的
    数据目录路径不该让任意已登录用户读到。默认 ``False``（安全侧），非超管只看到「已备份」。
    """
    if params.get("imported") != "1":
        return ""

    def count(name: str) -> int:
        try:
            return max(0, int(params.get(name, "0")))
        except (TypeError, ValueError):
            return 0

    parts: list[str] = []
    if count("created"):
        parts.append(f"新建 {count('created')} 个项目")
    if count("overwritten"):
        parts.append(f"覆盖 {count('overwritten')} 个项目")
    if count("merged"):
        parts.append(f"合并 {count('merged')} 个项目")
    if count("items"):
        # 条目含主机资产，所以不再写"检查项"（那个词只覆盖 应用巡检）；与
        # `core.ImportReport.summary()` 的措辞保持一致。
        parts.append(f"共写入 {count('items')} 条配置项")
    if count("tokens"):
        parts.append(f"迁移上报令牌 {count('tokens')} 个（已装 agent 无需重装）")
    if count("token_conflicts"):
        parts.append(f"{count('token_conflicts')} 个上报令牌因已被其他主机占用而跳过")
    if count("skipped"):
        parts.append(f"跳过 {count('skipped')} 条非法项")
    if params.get("backup") == "1":
        if can_manage_projects:
            parts.append(f"受影响项目的原数据已备份到 {paths.data_dir() / 'backups'} 下，可手工恢复")
        else:
            parts.append("受影响项目的原数据已备份，可联系管理员恢复")
    return "；".join(parts) if parts else "没有可导入的内容"
