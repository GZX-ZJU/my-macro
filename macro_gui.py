"""按键宏工具 - 图形界面 (PyQt6)。

热键（需 keyboard 库 + Windows 管理员权限）：
    F6  开始录制
    F7  停止录制（pynput 内部处理，不需要 keyboard 库）
    F9  开始 / 继续回放
    F10 暂停 / 恢复回放
    F11 停止回放
    F12 拾取鼠标坐标（填入当前编辑框）
"""

import sys
import json
import copy
import threading

from PyQt6.QtWidgets import (
    QApplication,
    QMainWindow,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QFormLayout,
    QLabel,
    QPushButton,
    QLineEdit,
    QSpinBox,
    QComboBox,
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
    QFileDialog,
    QMessageBox,
    QGroupBox,
    QDialog,
    QDialogButtonBox,
    QTextEdit,
    QAbstractItemView,
    QCheckBox,
)
from PyQt6.QtCore import Qt, QEvent, pyqtSignal, QObject
from PyQt6.QtGui import QFont

from macro_core import MacroEngine
from macro_recorder import MacroRecorder


# ---------- 配置常量 ----------
KEY_ACTIONS = [("press", "单键按下"), ("combo", "组合键"), ("hold", "长按")]
MOUSE_ACTIONS = [
    ("click", "点击"),
    ("move", "移动"),
    ("drag", "拖拽"),
    ("scroll", "滚动"),
]
MOUSE_BUTTONS = ["left", "right", "middle"]

STATUS_TEXT = {
    "running": "运行中",
    "paused": "已暂停",
    "stopped": "已停止",
    "recording": "录制中",
}
STATUS_COLOR = {
    "running": "#27ae60",
    "paused": "#e67e22",
    "stopped": "#7f8c8d",
    "recording": "#e74c3c",
}

# 自定义事件类型
HOTKEY_EVENT_TYPE = QEvent.Type.User
COORD_EVENT_TYPE = QEvent.Type.User + 1


# ---------- 自定义事件 ----------
class HotkeyEvent(QEvent):
    """热键线程 -> 主线程 的事件。"""

    def __init__(self, action):
        super().__init__(HOTKEY_EVENT_TYPE)
        self.action = action


class CoordEvent(QEvent):
    """坐标拾取线程 -> 主线程 的事件。"""

    def __init__(self, dialog, x, y):
        super().__init__(COORD_EVENT_TYPE)
        self.dialog = dialog
        self.x = x
        self.y = y


# ---------- 信号桥：把引擎工作线程回调发到 Qt 主线程 ----------
class EngineBridge(QObject):
    status_changed = pyqtSignal(str)
    step_changed = pyqtSignal(int)
    log_message = pyqtSignal(str)


class RecorderBridge(QObject):
    """录制器线程回调 -> Qt 主线程。"""

    status_changed = pyqtSignal(str)
    log_message = pyqtSignal(str)
    finished = pyqtSignal(list)  # 录制结束，传回 steps 列表


# ---------- 步骤描述 ----------
def describe_step(step):
    t = step.get("type")
    if t == "key":
        action = step.get("action")
        if action == "press":
            return f"按键: {step.get('key', '')}"
        if action == "combo":
            return f"组合键: {'+'.join(step.get('keys', []))}"
        if action == "hold":
            return f"长按: {step.get('key', '')} ({step.get('duration', 0)}ms)"
    if t == "mouse":
        action = step.get("action")
        x, y = step.get("x"), step.get("y")
        pos = f"({x},{y})" if x is not None else "当前位置"
        if action == "click":
            return (
                f"点击: {pos} [{step.get('button', 'left')}] x{step.get('clicks', 1)}"
            )
        if action == "move":
            return f"移动: ({x},{y})"
        if action == "drag":
            return f"拖拽: ({x},{y}) [{step.get('button', 'left')}]"
        if action == "scroll":
            return f"滚动: {step.get('amount', 0)}"
    if t == "wait":
        return f"等待: {step.get('duration', 0)}ms"
    return f"<未知: {t}>"


def jitter_suffix(step):
    """返回步骤的抖动描述后缀（用于表格显示）。无抖动返回空字符串。"""
    jit = step.get("jitter")
    if not jit:
        return ""
    parts = []
    if jit.get("delay_ms", 0) > 0:
        parts.append(f"延时±{jit['delay_ms']}ms")
    if jit.get("coord_px", 0) > 0:
        parts.append(f"坐标±{jit['coord_px']}px")
    if jit.get("duration_ms", 0) > 0:
        parts.append(f"时长±{jit['duration_ms']}ms")
    if not parts:
        return ""
    return f"  [抖动: {', '.join(parts)}]"


# ---------- 步骤编辑对话框 ----------
class StepEditDialog(QDialog):
    """根据类型动态显示字段的步骤编辑对话框。"""

    def __init__(self, parent=None, step=None, on_pick_coord=None):
        super().__init__(parent)
        self.setWindowTitle("编辑步骤")
        self.on_pick_coord = on_pick_coord
        self.result = None
        self.step = step or {"type": "key", "action": "press", "key": "a", "delay": 100}

        self._dyn_inputs = {}
        self._build()
        self._refresh_dynamic_fields()
        self.resize(380, 480)

    def _build(self):
        layout = QVBoxLayout(self)

        # 顶部：类型 + 延时
        top = QFormLayout()
        self.type_combo = QComboBox()
        self.type_combo.addItems(["key", "mouse", "wait"])
        self.type_combo.setCurrentText(self.step.get("type", "key"))
        self.type_combo.currentTextChanged.connect(self._refresh_dynamic_fields)
        top.addRow("类型:", self.type_combo)

        self.delay_spin = QSpinBox()
        self.delay_spin.setRange(0, 999999)
        self.delay_spin.setValue(self.step.get("delay", 0))
        top.addRow("延时(ms):", self.delay_spin)
        layout.addLayout(top)

        # 动态字段容器
        self.dyn_widget = QWidget()
        self.dyn_layout = QFormLayout(self.dyn_widget)
        self.dyn_layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.dyn_widget)
        layout.addStretch()

        # 单步抖动配置区
        jit_box = QGroupBox("此步骤抖动（覆盖顶部批量设置）")
        jit_layout = QFormLayout(jit_box)
        self.jitter_chk = QCheckBox("启用此步骤抖动")
        existing_jit = self.step.get("jitter")
        self.jitter_chk.setChecked(bool(existing_jit))
        self.jitter_chk.toggled.connect(self._on_step_jitter_toggle)
        jit_layout.addRow(self.jitter_chk)

        self.step_delay_jitter = QSpinBox()
        self.step_delay_jitter.setRange(0, 99999)
        self.step_delay_jitter.setValue(
            existing_jit.get("delay_ms", 50) if existing_jit else 50
        )
        jit_layout.addRow("延时±(ms):", self.step_delay_jitter)

        self.step_coord_jitter = QSpinBox()
        self.step_coord_jitter.setRange(0, 9999)
        self.step_coord_jitter.setValue(
            existing_jit.get("coord_px", 3) if existing_jit else 3
        )
        jit_layout.addRow("坐标±(px):", self.step_coord_jitter)

        self.step_duration_jitter = QSpinBox()
        self.step_duration_jitter.setRange(0, 99999)
        self.step_duration_jitter.setValue(
            existing_jit.get("duration_ms", 30) if existing_jit else 30
        )
        jit_layout.addRow("时长±(ms):", self.step_duration_jitter)
        layout.addWidget(jit_box)
        self._on_step_jitter_toggle(self.jitter_chk.isChecked())

        # 按钮
        btn_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        btn_box.accepted.connect(self._on_ok)
        btn_box.rejected.connect(self.reject)
        layout.addWidget(btn_box)

    def _clear_dynamic(self):
        while self.dyn_layout.rowCount():
            self.dyn_layout.removeRow(0)
        self._dyn_inputs.clear()

    def _refresh_dynamic_fields(self):
        self._clear_dynamic()
        t = self.type_combo.currentText()

        if t == "key":
            self._dyn_inputs["action"] = QComboBox()
            self._dyn_inputs["action"].addItems([a for a, _ in KEY_ACTIONS])
            self._dyn_inputs["action"].setCurrentText(self.step.get("action", "press"))
            self._dyn_inputs["action"].currentTextChanged.connect(
                self._refresh_key_fields
            )
            self.dyn_layout.addRow("动作:", self._dyn_inputs["action"])
            self._refresh_key_fields()

        elif t == "mouse":
            self._dyn_inputs["action"] = QComboBox()
            self._dyn_inputs["action"].addItems([a for a, _ in MOUSE_ACTIONS])
            self._dyn_inputs["action"].setCurrentText(self.step.get("action", "click"))
            self.dyn_layout.addRow("动作:", self._dyn_inputs["action"])

            self._dyn_inputs["x"] = QLineEdit(str(self.step.get("x", "")))
            self.dyn_layout.addRow("X 坐标:", self._dyn_inputs["x"])

            self._dyn_inputs["y"] = QLineEdit(str(self.step.get("y", "")))
            self.dyn_layout.addRow("Y 坐标:", self._dyn_inputs["y"])

            self._dyn_inputs["button"] = QComboBox()
            self._dyn_inputs["button"].addItems(MOUSE_BUTTONS)
            self._dyn_inputs["button"].setCurrentText(self.step.get("button", "left"))
            self.dyn_layout.addRow("按键:", self._dyn_inputs["button"])

            self._dyn_inputs["clicks"] = QSpinBox()
            self._dyn_inputs["clicks"].setRange(1, 999)
            self._dyn_inputs["clicks"].setValue(self.step.get("clicks", 1))
            self.dyn_layout.addRow("点击次数:", self._dyn_inputs["clicks"])

            self._dyn_inputs["amount"] = QSpinBox()
            self._dyn_inputs["amount"].setRange(-9999, 9999)
            self._dyn_inputs["amount"].setValue(self.step.get("amount", 0))
            self.dyn_layout.addRow("滚动量:", self._dyn_inputs["amount"])

            if self.on_pick_coord:
                pick_btn = QPushButton("拾取当前坐标 (F12)")
                pick_btn.clicked.connect(self.on_pick_coord)
                self.dyn_layout.addRow("", pick_btn)

        elif t == "wait":
            self._dyn_inputs["duration"] = QSpinBox()
            self._dyn_inputs["duration"].setRange(1, 999999)
            self._dyn_inputs["duration"].setValue(self.step.get("duration", 1000))
            self.dyn_layout.addRow("等待(ms):", self._dyn_inputs["duration"])

    def _refresh_key_fields(self):
        """重建 key 动作下的字段（保留 action 行）。"""
        while self.dyn_layout.rowCount() > 1:
            self.dyn_layout.removeRow(self.dyn_layout.rowCount() - 1)
        for k in ("key", "keys", "duration"):
            if k in self._dyn_inputs:
                del self._dyn_inputs[k]

        action = self._dyn_inputs["action"].currentText()
        if action == "press":
            self._dyn_inputs["key"] = QLineEdit(self.step.get("key", "a"))
            self.dyn_layout.addRow("按键:", self._dyn_inputs["key"])
        elif action == "combo":
            keys = self.step.get("keys", ["ctrl", "c"])
            self._dyn_inputs["keys"] = QLineEdit(",".join(keys))
            self.dyn_layout.addRow("组合键(逗号分隔):", self._dyn_inputs["keys"])
        elif action == "hold":
            self._dyn_inputs["key"] = QLineEdit(self.step.get("key", "shift"))
            self.dyn_layout.addRow("按键:", self._dyn_inputs["key"])
            self._dyn_inputs["duration"] = QSpinBox()
            self._dyn_inputs["duration"].setRange(1, 999999)
            self._dyn_inputs["duration"].setValue(self.step.get("duration", 500))
            self.dyn_layout.addRow("持续时间(ms):", self._dyn_inputs["duration"])

    def _on_ok(self):
        t = self.type_combo.currentText()
        result = {"type": t, "delay": self.delay_spin.value()}

        if t == "key":
            action = self._dyn_inputs["action"].currentText()
            result["action"] = action
            if action == "press":
                result["key"] = self._dyn_inputs["key"].text()
            elif action == "combo":
                keys = [
                    k.strip()
                    for k in self._dyn_inputs["keys"].text().split(",")
                    if k.strip()
                ]
                result["keys"] = keys
            elif action == "hold":
                result["key"] = self._dyn_inputs["key"].text()
                result["duration"] = self._dyn_inputs["duration"].value()

        elif t == "mouse":
            result["action"] = self._dyn_inputs["action"].currentText()
            x_text = self._dyn_inputs["x"].text().strip()
            y_text = self._dyn_inputs["y"].text().strip()
            if x_text:
                result["x"] = int(x_text)
            if y_text:
                result["y"] = int(y_text)
            result["button"] = self._dyn_inputs["button"].currentText()
            result["clicks"] = self._dyn_inputs["clicks"].value()
            result["amount"] = self._dyn_inputs["amount"].value()

        elif t == "wait":
            result["duration"] = self._dyn_inputs["duration"].value()

        # 写入单步抖动配置（仅在勾选启用时）
        if self.jitter_chk.isChecked():
            result["jitter"] = {
                "delay_ms": self.step_delay_jitter.value(),
                "coord_px": self.step_coord_jitter.value(),
                "duration_ms": self.step_duration_jitter.value(),
            }

        self.result = result
        self.accept()

    def _on_step_jitter_toggle(self, checked):
        """启用/禁用单步抖动输入框。"""
        for w in (
            self.step_delay_jitter,
            self.step_coord_jitter,
            self.step_duration_jitter,
        ):
            w.setEnabled(checked)

    def update_coords(self, x, y):
        """供拾取坐标回调更新输入框。"""
        if "x" in self._dyn_inputs:
            self._dyn_inputs["x"].setText(str(x))
        if "y" in self._dyn_inputs:
            self._dyn_inputs["y"].setText(str(y))


# ---------- 主窗口 ----------
class MacroWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("按键宏工具")
        self.resize(960, 680)
        self.setMinimumSize(820, 560)

        self.engine = MacroEngine()
        self.bridge = EngineBridge()
        self.bridge.status_changed.connect(self._on_status)
        self.bridge.step_changed.connect(self._on_step)
        self.bridge.log_message.connect(self._on_log)
        # 引擎在工作线程执行，回调通过 Qt 信号转发到主线程
        self.engine.on_status_change = lambda s: self.bridge.status_changed.emit(s)
        self.engine.on_step_change = lambda i, _: self.bridge.step_changed.emit(i)
        self.engine.on_log = lambda m: self.bridge.log_message.emit(m)

        # 录制器
        self.recorder = MacroRecorder()
        self.recorder_bridge = RecorderBridge()
        self.recorder_bridge.status_changed.connect(self._on_recorder_status)
        self.recorder_bridge.log_message.connect(self._on_log)
        self.recorder_bridge.finished.connect(self._on_recorder_finished)
        self.recorder.on_status_change = lambda s: (
            self.recorder_bridge.status_changed.emit(s)
        )
        self.recorder.on_log = lambda m: self.recorder_bridge.log_message.emit(m)
        self.recorder.on_finished = lambda steps: self.recorder_bridge.finished.emit(
            steps
        )

        self.config = {"name": "未命名", "loops": 1, "steps": []}
        self.current_editor_dialog = None
        self.hotkeys_registered = []

        self._build_ui()
        self._register_hotkeys()
        self._refresh_table()

    # ---------- UI 构建 ----------
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)

        # 顶部工具栏
        top = QHBoxLayout()
        top.addWidget(QPushButton("新建", clicked=self._new))
        top.addWidget(QPushButton("加载", clicked=self._load))
        top.addWidget(QPushButton("保存", clicked=self._save))
        top.addSpacing(16)
        self.start_btn = QPushButton("开始 (F9)", clicked=self._start)
        self.pause_btn = QPushButton("暂停 (F10)", clicked=self._pause)
        self.stop_btn = QPushButton("停止 (F11)", clicked=self._stop)
        top.addWidget(self.start_btn)
        top.addWidget(self.pause_btn)
        top.addWidget(self.stop_btn)
        top.addSpacing(16)
        self.record_btn = QPushButton("录制 (F6)", clicked=self._toggle_record)
        self.record_btn.setStyleSheet("font-weight: bold;")
        top.addWidget(self.record_btn)
        top.addStretch()
        self.status_lbl = QLabel("已停止")
        font = QFont()
        font.setBold(True)
        font.setPointSize(11)
        self.status_lbl.setFont(font)
        self.status_lbl.setStyleSheet("color: #7f8c8d;")
        top.addWidget(self.status_lbl)
        main_layout.addLayout(top)

        # 参数栏
        param = QHBoxLayout()
        param.addWidget(QLabel("循环次数 (0=无限):"))
        self.loops_spin = QSpinBox()
        self.loops_spin.setRange(0, 999999)
        self.loops_spin.setValue(1)
        param.addWidget(self.loops_spin)
        param.addSpacing(16)
        param.addWidget(QLabel("宏名称:"))
        self.name_edit = QLineEdit("未命名")
        param.addWidget(self.name_edit)
        param.addStretch()
        main_layout.addLayout(param)

        # 抖动批量填充栏（单步抖动在步骤编辑对话框里设置）
        jitter_box = QGroupBox(
            "抖动批量填充（设置默认值后点击应用到所有步骤；单个步骤可在编辑里单独调整）"
        )
        jitter_layout = QHBoxLayout(jitter_box)

        jitter_layout.addWidget(QLabel("延时±(ms):"))
        self.delay_jitter_spin = QSpinBox()
        self.delay_jitter_spin.setRange(0, 99999)
        self.delay_jitter_spin.setValue(50)
        jitter_layout.addWidget(self.delay_jitter_spin)

        jitter_layout.addSpacing(8)
        jitter_layout.addWidget(QLabel("坐标±(px):"))
        self.coord_jitter_spin = QSpinBox()
        self.coord_jitter_spin.setRange(0, 9999)
        self.coord_jitter_spin.setValue(3)
        jitter_layout.addWidget(self.coord_jitter_spin)

        jitter_layout.addSpacing(8)
        jitter_layout.addWidget(QLabel("时长±(ms):"))
        self.duration_jitter_spin = QSpinBox()
        self.duration_jitter_spin.setRange(0, 99999)
        self.duration_jitter_spin.setValue(30)
        jitter_layout.addWidget(self.duration_jitter_spin)

        jitter_layout.addSpacing(12)
        jitter_layout.addWidget(
            QPushButton("应用到所有步骤", clicked=self._apply_jitter_all)
        )
        jitter_layout.addWidget(
            QPushButton("清除所有抖动", clicked=self._clear_jitter_all)
        )

        jitter_layout.addStretch()
        main_layout.addWidget(jitter_box)

        # 主体：表格 + 右侧按钮
        body = QHBoxLayout()

        # 步骤表格
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["#", "步骤描述", "延时(ms)"])
        self.table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.ResizeToContents
        )
        self.table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeMode.Stretch
        )
        self.table.horizontalHeader().setSectionResizeMode(
            2, QHeaderView.ResizeMode.ResizeToContents
        )
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.doubleClicked.connect(lambda: self._edit_step())
        body.addWidget(self.table, 1)

        # 右侧按钮列
        side = QVBoxLayout()
        side.addWidget(QPushButton("添加", clicked=self._add_step))
        side.addWidget(QPushButton("编辑", clicked=self._edit_step))
        side.addWidget(QPushButton("删除", clicked=self._del_step))
        side.addSpacing(8)
        side.addWidget(QPushButton("上移", clicked=lambda: self._move_step(-1)))
        side.addWidget(QPushButton("下移", clicked=lambda: self._move_step(1)))
        side.addSpacing(8)
        side.addWidget(QPushButton("复制", clicked=self._dup_step))
        side.addWidget(QPushButton("清空", clicked=self._clear_steps))
        side.addStretch()
        side_w = QWidget()
        side_w.setLayout(side)
        side_w.setFixedWidth(100)
        body.addWidget(side_w)
        main_layout.addLayout(body, 1)

        # 日志区
        log_group = QGroupBox("日志")
        log_layout = QVBoxLayout(log_group)
        self.log_text = QTextEdit()
        self.log_text.setReadOnly(True)
        log_layout.addWidget(self.log_text)
        log_group.setFixedHeight(160)
        main_layout.addWidget(log_group)

        # 底部提示
        hint = QLabel(
            "热键: F6 录制  F7 停止录制  |  F9 开始回放  F10 暂停  F11 停止  F12 拾取坐标"
        )
        hint.setStyleSheet("color: #555;")
        main_layout.addWidget(hint)

    # ---------- 热键 ----------
    def _register_hotkeys(self):
        # keyboard 库在 macOS 上注册全局热键会触发 CFData 断言崩溃
        # (assert 直接 abort，无法被 try/except 捕获)，故仅 Windows 启用
        if sys.platform != "win32":
            print("非 Windows 平台，跳过全局热键注册（请用界面按钮控制）")
            return
        try:
            import keyboard
        except Exception:
            return
        try:
            keyboard.add_hotkey(
                "f6", lambda: QApplication.postEvent(self, HotkeyEvent("record"))
            )
            keyboard.add_hotkey(
                "f9", lambda: QApplication.postEvent(self, HotkeyEvent("start"))
            )
            keyboard.add_hotkey(
                "f10", lambda: QApplication.postEvent(self, HotkeyEvent("pause"))
            )
            keyboard.add_hotkey(
                "f11", lambda: QApplication.postEvent(self, HotkeyEvent("stop"))
            )
            keyboard.add_hotkey(
                "f12", lambda: QApplication.postEvent(self, HotkeyEvent("pick"))
            )
            self.hotkeys_registered = ["f6", "f9", "f10", "f11", "f12"]
        except Exception as e:
            print(f"热键注册失败: {e}")

    def _unregister_hotkeys(self):
        # 与 _register_hotkeys 一致：非 Windows 平台不触碰 keyboard 库
        # （import keyboard 在 macOS 上会触发 CFData 断言崩溃）
        if sys.platform != "win32" or not self.hotkeys_registered:
            return
        try:
            import keyboard

            for k in self.hotkeys_registered:
                try:
                    keyboard.remove_hotkey(k)
                except Exception:
                    pass
        except Exception:
            pass

    def customEvent(self, event):
        """接收来自热键线程和拾取线程的事件，在 Qt 主线程处理。"""
        if isinstance(event, HotkeyEvent):
            {
                "record": self._toggle_record,
                "start": self._start,
                "pause": self._pause,
                "stop": self._stop,
                "pick": self._pick_coord,
            }.get(event.action, lambda: None)()
        elif isinstance(event, CoordEvent):
            if event.dialog is not None:
                event.dialog.update_coords(event.x, event.y)

    # ---------- 表格刷新 ----------
    def _refresh_table(self):
        self.name_edit.setText(self.config.get("name", "未命名"))
        self.loops_spin.setValue(self.config.get("loops", 1))
        # 刷新抖动批量默认值（从 config 的 jitter_default 字段读取）
        jit_def = self.config.get("jitter_default", {})
        self.delay_jitter_spin.setValue(jit_def.get("delay_ms", 50))
        self.coord_jitter_spin.setValue(jit_def.get("coord_px", 3))
        self.duration_jitter_spin.setValue(jit_def.get("duration_ms", 30))
        self.table.setRowCount(0)
        for i, step in enumerate(self.config["steps"]):
            row = self.table.rowCount()
            self.table.insertRow(row)
            self.table.setItem(row, 0, QTableWidgetItem(str(i + 1)))
            self.table.setItem(
                row, 1, QTableWidgetItem(describe_step(step) + jitter_suffix(step))
            )
            self.table.setItem(row, 2, QTableWidgetItem(str(step.get("delay", 0))))

    def _selected_row(self):
        rows = self.table.selectionModel().selectedRows()
        return rows[0].row() if rows else None

    # ---------- 步骤操作 ----------
    def _add_step(self):
        dlg = StepEditDialog(self, on_pick_coord=self._pick_coord)
        self.current_editor_dialog = dlg
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.result:
            self.config["steps"].append(dlg.result)
            self._refresh_table()
            self.table.selectRow(len(self.config["steps"]) - 1)
        self.current_editor_dialog = None

    def _edit_step(self):
        row = self._selected_row()
        if row is None:
            QMessageBox.information(self, "提示", "请先选择一个步骤")
            return
        dlg = StepEditDialog(
            self, step=self.config["steps"][row], on_pick_coord=self._pick_coord
        )
        self.current_editor_dialog = dlg
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.result:
            self.config["steps"][row] = dlg.result
            self._refresh_table()
            self.table.selectRow(row)
        self.current_editor_dialog = None

    def _del_step(self):
        row = self._selected_row()
        if row is None:
            return
        del self.config["steps"][row]
        self._refresh_table()

    def _dup_step(self):
        row = self._selected_row()
        if row is None:
            return
        self.config["steps"].insert(row + 1, copy.deepcopy(self.config["steps"][row]))
        self._refresh_table()
        self.table.selectRow(row + 1)

    def _move_step(self, delta):
        row = self._selected_row()
        if row is None:
            return
        new = row + delta
        if 0 <= new < len(self.config["steps"]):
            steps = self.config["steps"]
            steps[row], steps[new] = steps[new], steps[row]
            self._refresh_table()
            self.table.selectRow(new)

    def _clear_steps(self):
        if (
            QMessageBox.question(self, "确认", "清空所有步骤？")
            == QMessageBox.StandardButton.Yes
        ):
            self.config["steps"] = []
            self._refresh_table()

    # ---------- 坐标拾取 ----------
    def _pick_coord(self):
        """后台线程读取鼠标坐标，通过事件回传给主线程，由主线程更新对话框。"""

        def worker():
            try:
                import pyautogui
            except Exception:
                return
            import time

            time.sleep(0.05)
            x, y = pyautogui.position()
            dlg = self.current_editor_dialog
            QApplication.postEvent(self, CoordEvent(dlg, x, y))

        threading.Thread(target=worker, daemon=True).start()

    # ---------- 文件 ----------
    def _new(self):
        if (
            self.config["steps"]
            and QMessageBox.question(self, "确认", "丢弃当前配置？")
            != QMessageBox.StandardButton.Yes
        ):
            return
        self.config = {"name": "未命名", "loops": 1, "steps": []}
        self._refresh_table()
        self._log("已新建")

    def _load(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "加载宏配置", "", "JSON 配置 (*.json);;所有文件 (*.*)"
        )
        if not path:
            return
        try:
            cfg = MacroEngine.load_config(path)
            self.config = cfg
            self._refresh_table()
            self._log(f"已加载: {path}")
        except Exception as e:
            QMessageBox.critical(self, "加载失败", str(e))

    def _save(self):
        self._sync_config_from_ui()
        path, _ = QFileDialog.getSaveFileName(
            self, "保存宏配置", "", "JSON 配置 (*.json)"
        )
        if not path:
            return
        try:
            MacroEngine.save_config(self.config, path)
            self._log(f"已保存: {path}")
        except Exception as e:
            QMessageBox.critical(self, "保存失败", str(e))

    def _sync_config_from_ui(self):
        self.config["name"] = self.name_edit.text()
        self.config["loops"] = self.loops_spin.value()
        # 保存抖动批量默认值（供下次打开时回显）
        self.config["jitter_default"] = {
            "delay_ms": self.delay_jitter_spin.value(),
            "coord_px": self.coord_jitter_spin.value(),
            "duration_ms": self.duration_jitter_spin.value(),
        }

    def _apply_jitter_all(self):
        """把当前抖动默认值应用到所有步骤（覆盖每个步骤已有的 jitter）。"""
        if not self.config["steps"]:
            QMessageBox.information(self, "提示", "没有步骤可应用")
            return
        jit = {
            "delay_ms": self.delay_jitter_spin.value(),
            "coord_px": self.coord_jitter_spin.value(),
            "duration_ms": self.duration_jitter_spin.value(),
        }
        for step in self.config["steps"]:
            step["jitter"] = copy.deepcopy(jit)
        self._refresh_table()
        self._log(f"已将抖动应用到全部 {len(self.config['steps'])} 个步骤")

    def _clear_jitter_all(self):
        """清除所有步骤的抖动配置。"""
        if not self.config["steps"]:
            return
        if (
            QMessageBox.question(self, "确认", "清除所有步骤的抖动配置？")
            != QMessageBox.StandardButton.Yes
        ):
            return
        for step in self.config["steps"]:
            step.pop("jitter", None)
        self._refresh_table()
        self._log("已清除所有步骤的抖动")

    # ---------- 控制 ----------
    def _start(self):
        self._sync_config_from_ui()
        if not self.config["steps"]:
            QMessageBox.information(self, "提示", "请先添加至少一个步骤")
            return
        if self.engine.paused:
            self.engine.toggle_pause()
            return
        self.engine.start(self.config)

    def _pause(self):
        if self.engine.running:
            self.engine.toggle_pause()

    def _stop(self):
        self.engine.stop()

    # ---------- 录制控制 ----------
    def _toggle_record(self):
        if self.recorder.recording:
            self.recorder.stop()
        else:
            if self.engine.running:
                QMessageBox.information(self, "提示", "请先停止回放再录制")
                return
            self.recorder.start(stop_key="f7")

    def _on_recorder_status(self, status):
        if status == "recording":
            self.status_lbl.setText("录制中")
            self.status_lbl.setStyleSheet("color: #e74c3c;")
            self.record_btn.setText("停止录制 (F7)")
            # 录制时禁用回放按钮
            self.start_btn.setEnabled(False)
            self.pause_btn.setEnabled(False)
            self.stop_btn.setEnabled(False)
        else:
            # 录制停止
            self.status_lbl.setText(STATUS_TEXT.get("stopped", "已停止"))
            self.status_lbl.setStyleSheet("color: #7f8c8d;")
            self.record_btn.setText("录制 (F6)")
            self.start_btn.setEnabled(True)
            self.pause_btn.setEnabled(True)
            self.stop_btn.setEnabled(True)

    def _on_recorder_finished(self, steps):
        """录制结束，把步骤追加到当前配置。"""
        if not steps:
            return
        self.config["steps"].extend(steps)
        self._refresh_table()
        # 选中新增的第一行
        first_new = len(self.config["steps"]) - len(steps)
        if 0 <= first_new < self.table.rowCount():
            self.table.selectRow(first_new)
        self._log(f"已追加 {len(steps)} 个录制步骤")

    # ---------- 引擎回调（Qt 主线程） ----------
    def _on_status(self, status):
        self.status_lbl.setText(STATUS_TEXT.get(status, status))
        self.status_lbl.setStyleSheet(f"color: {STATUS_COLOR.get(status, '#000')};")
        self.start_btn.setEnabled(status != "running")

    def _on_step(self, index):
        self.table.clearSelection()
        if 0 <= index < self.table.rowCount():
            self.table.selectRow(index)
            self.table.scrollToItem(self.table.item(index, 0))

    def _log(self, msg):
        """便捷日志方法（主线程直接调用）。"""
        self.log_text.append(msg)

    def _on_log(self, msg):
        self.log_text.append(msg)

    # ---------- 关闭 ----------
    def closeEvent(self, event):
        self.recorder.stop()
        self.engine.stop()
        self._unregister_hotkeys()
        super().closeEvent(event)


def main():
    app = QApplication(sys.argv)
    win = MacroWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
