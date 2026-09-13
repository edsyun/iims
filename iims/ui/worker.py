"""后台线程：巡检 (InspectionWorker / DbInspectionWorker) 与分享 (FeishuShareWorker)。

均为 QThread 子类，在后台执行 core 层耗时操作；所有结果经 Qt 信号
跨线程（队列连接）转发，主线程绝不阻塞。
"""

from __future__ import annotations

from PySide6.QtCore import QThread, Signal

from iims.core import db_engine, engine, share
from iims.core.db_models import DbInstance
from iims.core.models import Target

__all__ = ["InspectionWorker", "DbInspectionWorker", "FeishuShareWorker"]


class InspectionWorker(QThread):
    """在后台线程中运行整轮巡检的工作线程。

    信号：
    - progress: 进度更新 (已完成数, 总数, 刚完成项名称)
    - item_done: 单个目标巡检完成（携带 TargetCheck）
    - finished: 整轮巡检结束（携带 InspectionReport，含 stopped 标记）
    - failed: 顶层未预期异常（携带消息文本）
    """

    progress = Signal(int, int, str)  # done, total, 名称
    item_done = Signal(object)        # TargetCheck
    finished = Signal(object)         # InspectionReport
    failed = Signal(str)              # 异常消息

    def __init__(self, targets: list[Target], parent=None) -> None:
        super().__init__(parent)
        # 传入列表快照，避免运行期间外部修改目标列表造成干扰
        self.targets = list(targets)
        # 协作式停止标志：主线程置 True，run() 所在线程读取（跨线程仅读写 bool，原子安全）
        self.stop_requested = False

    def request_stop(self) -> None:
        """请求提前停止（协作式：由 engine 在提交前/完成后检查）。"""
        self.stop_requested = True

    def run(self) -> None:  # noqa: D102 - QThread 线程入口
        def on_progress(done: int, total: int, check) -> None:
            # 跨线程经队列连接转发到主线程
            self.progress.emit(done, total, check.target.name)
            self.item_done.emit(check)

        try:
            report = engine.run_inspection(
                self.targets,
                should_stop=lambda: self.stop_requested,
                on_progress=on_progress,
            )
        except Exception as exc:  # 顶层兜底：engine 内部已逐项防护，此处仅防御
            self.failed.emit(str(exc))
            return
        self.finished.emit(report)


class DbInspectionWorker(QThread):
    """在后台线程中运行数据库巡检的工作线程（与 InspectionWorker 对称）。

    信号：
    - progress: 进度更新 (已完成数, 总数, 刚完成实例名称)
    - item_done: 单个实例巡检完成（携带 DbCheck）
    - finished: 整轮巡检结束（携带 DbInspectionReport，含 stopped 标记）
    - failed: 顶层未预期异常（携带消息文本）
    """

    progress = Signal(int, int, str)  # done, total, 实例名称
    item_done = Signal(object)        # DbCheck
    finished = Signal(object)         # DbInspectionReport
    failed = Signal(str)              # 异常消息

    def __init__(self, instances: list[DbInstance], parent=None) -> None:
        super().__init__(parent)
        # 传入列表快照，避免运行期间外部修改实例列表造成干扰
        self.instances = list(instances)
        # 协作式停止标志：主线程置 True，run() 所在线程读取（跨线程仅读写 bool，原子安全）
        self.stop_requested = False
        # 结束哨兵：线程真正结束后置 None，便于调用方（与测试）判断本轮已完成
        self._worker = self
        self.finished.connect(self._on_thread_finished)

    def _on_thread_finished(self) -> None:
        """QThread 结束回调：清理结束哨兵。"""
        self._worker = None

    def request_stop(self) -> None:
        """请求提前停止（协作式：由 db_engine 在提交前/完成后检查）。"""
        self.stop_requested = True

    def run(self) -> None:  # noqa: D102 - QThread 线程入口
        def on_progress(done: int, total: int, check) -> None:
            # 跨线程经队列连接转发到主线程
            self.progress.emit(done, total, check.instance.name)
            self.item_done.emit(check)

        try:
            report = db_engine.run_db_inspection(
                self.instances,
                should_stop=lambda: self.stop_requested,
                on_progress=on_progress,
            )
        except Exception as exc:  # 顶层兜底：db_engine 内部已逐项防护，此处仅防御
            self.failed.emit(str(exc))
            return
        self.finished.emit(report)


class FeishuShareWorker(QThread):
    """在后台线程中把分享文案发送到飞书群自定义机器人 Webhook。

    信号：
    - succeeded: 发送成功
    - failed: 发送失败（携带可读的错误消息）
    """

    succeeded = Signal()
    failed = Signal(str)

    def __init__(self, webhook_url: str, text: str, parent=None) -> None:
        super().__init__(parent)
        self._webhook_url = webhook_url
        self._text = text

    def run(self) -> None:  # noqa: D102 - QThread 线程入口
        try:
            share.send_feishu_webhook(self._webhook_url, self._text)
        except share.ShareError as exc:
            self.failed.emit(str(exc))
            return
        except Exception as exc:  # 顶层兜底：避免线程内异常直接终止进程
            self.failed.emit(str(exc))
            return
        self.succeeded.emit()
