"""One native directory decision for direct imports and human approval."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QComboBox, QLineEdit, QVBoxLayout, QWidget


class NativeWorkspacePicker(QWidget):
    changed = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.revision: str | None = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.directory = QLineEdit()
        self.directory.setPlaceholderText("核验后自动识别主工作目录")
        self.directory.setReadOnly(True)
        self.directory.textChanged.connect(lambda _: self.changed.emit())
        self.choices = QComboBox()
        self.choices.hide()
        self.choices.currentIndexChanged.connect(self._select)
        layout.addWidget(self.directory)
        layout.addWidget(self.choices)

    def _select(self) -> None:
        self.directory.setText(self.choices.currentData() or "")

    def reset(self) -> None:
        self.revision = None
        self.choices.clear()
        self.choices.hide()
        self.directory.clear()
        self.directory.setReadOnly(True)
        self.directory.setPlaceholderText("核验后自动识别主工作目录")

    def present(self, item: dict[str, Any]) -> None:
        previous = self.path if self.revision == item["workspace_revision"] else ""
        self.reset()
        self.revision = item["workspace_revision"]
        status = item["workspace_root_source"]
        if status == "verified":
            self.directory.setText(item["workspace_root"])
        elif status == "conflict":
            self.directory.setPlaceholderText("存在多个原生工作目录，请从下方选择")
            self.choices.addItem("选择主工作目录…", None)
            for path in item["workspace_candidates"]:
                self.choices.addItem(path, path)
            self.choices.show()
            if previous:
                self.choices.setCurrentIndex(max(0, self.choices.findData(previous)))
        elif status == "unknown":
            self.directory.setReadOnly(False)
            self.directory.setPlaceholderText("未能识别，请填写目标主机上的绝对路径")
            self.directory.setText(previous)
        else:
            raise ValueError("Unknown native workspace status")

    @property
    def path(self) -> str:
        return self.directory.text().strip()
