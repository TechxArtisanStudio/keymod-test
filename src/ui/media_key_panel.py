"""0x03 媒体键 / ACPI / Apple 功能行测试面板"""
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QPushButton,
    QLabel, QFrame, QGroupBox, QRadioButton, QButtonGroup,
    QCheckBox, QSpinBox, QScrollArea
)
from PyQt6.QtCore import Qt, pyqtSignal, QTimer
from protocol.ch9329 import (
    CH9329Frame, MEDIA_FORMATS, REPORT_APPLE_FN, KeyBit,
    bits_to_bytes, media_payload,
)
from ui.widgets import LogArea


CHECKBOX_STYLE = """
    QCheckBox {
        color: #CCCCCC;
        font-size: 11px;
        spacing: 4px;
    }
    QCheckBox::indicator {
        width: 13px;
        height: 13px;
    }
    QCheckBox:disabled {
        color: #666666;
    }
"""

BTN_STYLE = """
    QPushButton {
        background-color: #007ACC;
        color: white;
        border: none;
        border-radius: 4px;
        font-weight: 600;
        font-size: 13px;
    }
    QPushButton:hover { background-color: #1A8BDD; }
    QPushButton:pressed { background-color: #005A9E; }
    QPushButton:disabled { background-color: #3E3E42; color: #888; }
"""

SECONDARY_BTN_STYLE = """
    QPushButton {
        background-color: #3E3E42;
        color: #CCCCCC;
        border: 1px solid #555;
        border-radius: 4px;
        font-size: 13px;
    }
    QPushButton:hover { background-color: #505054; }
    QPushButton:disabled { background-color: #2D2D30; color: #666; }
"""


class MediaKeyPanel(QWidget):
    """0x03 子格式测试面板：位勾选 → 按下 / 释放 / 短按"""

    send_requested = pyqtSignal(bytes)

    def __init__(self):
        super().__init__()
        self._connected = False
        self._report_id = REPORT_APPLE_FN
        self._checks: list[tuple[QCheckBox, KeyBit]] = []
        # 预测固件的去重状态（media_last_data），仅作提示
        self._fw_last_id = 0
        self._fw_last_data = b"\x00\x00\x00"
        self._setup_ui()
        self._rebuild_bits()

    def _setup_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)

        # 标签页高度较小时用滚动容器，避免控件被裁掉
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.viewport().setAutoFillBackground(False)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        root.addWidget(scroll)

        content = QWidget()
        outer = QVBoxLayout(content)
        outer.setContentsMargins(16, 12, 16, 12)
        outer.setSpacing(8)
        scroll.setWidget(content)

        title = QLabel("0x03 媒体键 / Apple 功能行")
        title.setStyleSheet("font-size: 16px; font-weight: bold; color: #CCCCCC;")
        outer.addWidget(title)

        info = QFrame()
        info.setFrameShape(QFrame.Shape.StyledPanel)
        info.setStyleSheet("""
            QFrame {
                background-color: #3E2E1E;
                border: 1px solid #CE9178;
                border-radius: 4px;
            }
            QLabel { border: none; }
        """)
        info_layout = QVBoxLayout(info)
        info_layout.setContentsMargins(10, 8, 10, 8)
        info_label = QLabel(
            "⚠ payload 首字节是 HID report ID，其后是该子格式的数据字节；"
            "释放 = 同一 report_id + 全零数据字节。\n"
            "⚠ 固件会静默丢弃与上一帧完全相同的帧，且这种情况下仍回 status=0x00 —— "
            "0x83 成功不代表 HID 报文真的发出去了。"
        )
        info_label.setWordWrap(True)
        info_label.setStyleSheet("color: #CE9178; font-size: 12px;")
        info_layout.addWidget(info_label)
        outer.addWidget(info)

        self._conn_label = QLabel("● 未连接")
        self._conn_label.setStyleSheet("color: #F44747; font-size: 12px; font-weight: 500;")
        outer.addWidget(self._conn_label)

        # 子格式选择
        fmt_row = QHBoxLayout()
        fmt_row.setSpacing(16)
        fmt_row.addWidget(QLabel("子格式:"))
        self._fmt_group = QButtonGroup()
        for report_id, fmt in MEDIA_FORMATS.items():
            rb = QRadioButton(f"{fmt.name}（0x{report_id:02X}，{fmt.data_len + 1} 字节）")
            rb.setStyleSheet("color: #CCCCCC; font-size: 12px;")
            rb.setChecked(report_id == self._report_id)
            # 用 clicked 而不是 toggled：切换时旧按钮会发 toggled(False)，
            # 会把子格式错误地切回它自己的 report_id
            rb.clicked.connect(lambda _checked, rid=report_id: self._on_format_changed(rid))
            self._fmt_group.addButton(rb)
            fmt_row.addWidget(rb)
        fmt_row.addStretch()
        outer.addLayout(fmt_row)

        # 位勾选区
        self._bits_group = QGroupBox()
        self._bits_group.setStyleSheet("""
            QGroupBox {
                border: 1px solid #3E3E3E;
                border-radius: 4px;
                margin-top: 4px;
            }
        """)
        self._bits_layout = QGridLayout(self._bits_group)
        self._bits_layout.setContentsMargins(10, 10, 10, 10)
        self._bits_layout.setHorizontalSpacing(8)
        self._bits_layout.setVerticalSpacing(6)
        outer.addWidget(self._bits_group)

        select_row = QHBoxLayout()
        self._all_btn = QPushButton("全选")
        self._none_btn = QPushButton("全不选")
        for btn, handler, text in (
            (self._all_btn, True, "全选"),
            (self._none_btn, False, "全不选"),
        ):
            btn.setFixedSize(70, 26)
            btn.setText(text)
            btn.setStyleSheet(SECONDARY_BTN_STYLE)
            btn.clicked.connect(lambda checked, select=handler: self._select_all(select))
            select_row.addWidget(btn)
        select_row.addStretch()
        outer.addLayout(select_row)

        # 帧预览
        self._preview = QLabel("—")
        self._preview.setStyleSheet("""
            QLabel {
                color: #9CDCFE;
                font-family: 'Monaco', 'Consolas', monospace;
                font-size: 12px;
                background-color: #252526;
                border: 1px solid #3E3E3E;
                border-radius: 4px;
                padding: 6px 8px;
            }
        """)
        self._preview.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        outer.addWidget(self._preview)

        # 动作行
        action_row = QHBoxLayout()
        action_row.setSpacing(10)

        self._press_btn = QPushButton("按下")
        self._press_btn.setFixedSize(90, 34)
        self._press_btn.setStyleSheet(BTN_STYLE)
        self._press_btn.clicked.connect(self._on_press)
        action_row.addWidget(self._press_btn)

        self._release_btn = QPushButton("释放")
        self._release_btn.setFixedSize(90, 34)
        self._release_btn.setStyleSheet(SECONDARY_BTN_STYLE)
        self._release_btn.clicked.connect(self._on_release)
        action_row.addWidget(self._release_btn)

        self._tap_btn = QPushButton("短按")
        self._tap_btn.setFixedSize(90, 34)
        self._tap_btn.setStyleSheet(BTN_STYLE)
        self._tap_btn.clicked.connect(self._on_tap)
        action_row.addWidget(self._tap_btn)

        action_row.addSpacing(12)
        delay_label = QLabel("按住时长:")
        delay_label.setStyleSheet("color: #CCCCCC; font-size: 12px;")
        action_row.addWidget(delay_label)

        self._delay_spin = QSpinBox()
        self._delay_spin.setRange(5, 2000)
        self._delay_spin.setValue(50)
        self._delay_spin.setSingleStep(10)
        self._delay_spin.setSuffix(" ms")
        self._delay_spin.setFixedWidth(90)
        self._delay_spin.setStyleSheet("""
            QSpinBox {
                background-color: #252526;
                color: #D4D4D4;
                border: 1px solid #3E3E3E;
                border-radius: 4px;
                padding: 4px 6px;
                font-size: 12px;
            }
        """)
        action_row.addWidget(self._delay_spin)

        action_row.addStretch()
        outer.addLayout(action_row)

        self._log = LogArea()
        outer.addWidget(self._log, stretch=1)

        self._update_buttons()

    # ──────────────────────────────────────────────
    # 子格式与位区
    # ──────────────────────────────────────────────

    def _on_format_changed(self, report_id: int):
        if report_id == self._report_id:
            return  # 重复点击当前子格式，不要清空已勾选的位
        self._report_id = report_id
        self._rebuild_bits()

    def _rebuild_bits(self):
        fmt = MEDIA_FORMATS[self._report_id]
        self._bits_group.setTitle(f"{fmt.name} — payload [{fmt.report_id:02X}] + {fmt.data_len} 字节")

        while self._bits_layout.count():
            item = self._bits_layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()
        self._checks = []

        # 表头：bit7..bit0
        self._bits_layout.addWidget(QLabel("数据字节"), 0, 0)
        for col, bit in enumerate(range(7, -1, -1)):
            head = QLabel(f"bit{bit}")
            head.setStyleSheet("color: #569CD6; font-size: 11px; font-weight: bold;")
            self._bits_layout.addWidget(head, 0, col + 1)

        for key_bit in fmt.bits:
            col = 7 - key_bit.bit_index
            cb = QCheckBox(key_bit.label)
            cb.setStyleSheet(CHECKBOX_STYLE)
            cb.setToolTip(f"{key_bit.usage}\n[{key_bit.byte}] bit{key_bit.bit_index}")
            cb.stateChanged.connect(lambda _state: self._update_preview())
            self._bits_layout.addWidget(cb, key_bit.byte + 1, col)
            self._checks.append((cb, key_bit))

        self._update_preview()

    def _select_all(self, selected: bool):
        for cb, _bit in self._checks:
            cb.blockSignals(True)
            cb.setChecked(selected)
            cb.blockSignals(False)
        self._update_preview()

    # ──────────────────────────────────────────────
    # 帧构造
    # ──────────────────────────────────────────────

    def _selected_bits(self) -> list[KeyBit]:
        return [bit for cb, bit in self._checks if cb.isChecked()]

    def _current_data(self) -> bytes:
        fmt = MEDIA_FORMATS[self._report_id]
        return bits_to_bytes(fmt.bits, self._selected_bits())

    def _build_frame(self, data: bytes) -> bytes:
        fmt = MEDIA_FORMATS[self._report_id]
        payload = media_payload(fmt.report_id, data)
        return CH9329Frame(addr=0x00, cmd=0x03, payload=payload).to_bytes()

    def _hex(self, data: bytes) -> str:
        return ' '.join(f"{b:02X}" for b in data)

    def _update_preview(self):
        data = self._current_data()
        press = self._build_frame(data)
        release = self._build_frame(b"\x00" * MEDIA_FORMATS[self._report_id].data_len)
        press_line = (
            f"按下: {self._hex(press)}" if any(data)
            else "按下: 未勾选任何键（与释放帧等价）"
        )
        self._preview.setText(f"{press_line}\n释放: {self._hex(release)}")

    # ──────────────────────────────────────────────
    # 发送
    # ──────────────────────────────────────────────

    def _on_press(self):
        data = self._current_data()
        if all(b == 0 for b in data):
            self._log.append_err("未勾选任何键，按下帧等价于释放")
            return
        self._send(data, note="按下")

    def _on_release(self):
        self._send(b"\x00" * MEDIA_FORMATS[self._report_id].data_len, note="释放")

    def _on_tap(self):
        data = self._current_data()
        if all(b == 0 for b in data):
            self._log.append_err("未勾选任何键，短按无意义")
            return
        # 按下与释放分两次 emit，由主窗口排队写入；GATT 写按连接顺序发送
        self._send(data, note="短按·按下")
        QTimer.singleShot(self._delay_spin.value(), self._on_release)

    def _send(self, data: bytes, note: str):
        frame = self._build_frame(data)
        if self._predict_dropped(self._report_id, data):
            self._log.append_err(
                f"⚠ {note} 帧与上一帧相同（[0x{self._report_id:02X}]"
                f"{self._hex(data).replace(' ', '')}），固件会去重丢弃，HID 不会发出"
            )
        self._note_sent(self._report_id, data)

        self._log.append_tx(frame)
        self._log.append_sys(f"  {note} report_id=0x{self._report_id:02X} data={self._hex(data)}")
        self.send_requested.emit(frame)

    def _predict_dropped(self, report_id: int, data: bytes) -> bool:
        """镜像固件 Keyboard_HandleMediaData 的去重条件（其他页面也发 0x03 时不准）"""
        return report_id == self._fw_last_id and data == self._fw_last_data

    def _note_sent(self, report_id: int, data: bytes):
        if self._predict_dropped(report_id, data):
            return
        self._fw_last_id = report_id
        self._fw_last_data = data
        # 固件在全零报文后把 media_last_data[0] 清零，下一帧不会再被去重
        if all(b == 0 for b in data):
            self._fw_last_id = 0

    # ──────────────────────────────────────────────
    # 响应
    # ──────────────────────────────────────────────

    def handle_response(self, frame: CH9329Frame):
        if (frame.cmd & 0x7F) != 0x03:
            return

        reasons = {
            0x00: "已接受（不代表 HID 报文真的发出：去重丢弃和非法 report_id 也回这个）",
            0xE5: "参数错误（data_len < 2）",
            0xE6: "帧/执行错误",
        }
        if not frame.payload:
            self._log.append_err("0x03 响应为空")
            return

        status = frame.payload[0]
        reason = reasons.get(status, f"未知状态 0x{status:02X}")
        if status == 0x00:
            self._log.append_sys(f"  ✓ 0x03 {reason}")
        else:
            self._log.append_err(f"  ✗ 0x{frame.cmd:02X}: 0x{status:02X} {reason}")

    def append_rx(self, data: bytes):
        self._log.append_rx(data)
        try:
            frame = CH9329Frame.from_bytes(data)
            self.handle_response(frame)
        except Exception:
            pass

    def append_err(self, msg: str):
        self._log.append_err(msg)

    def append_sys(self, msg: str):
        self._log.append_sys(msg)

    def set_connection_state(self, connected: bool):
        self._connected = connected
        if connected:
            self._conn_label.setText("● 已连接")
            self._conn_label.setStyleSheet("color: #4EC9B0; font-size: 12px; font-weight: 500;")
        else:
            self._conn_label.setText("● 未连接")
            self._conn_label.setStyleSheet("color: #F44747; font-size: 12px; font-weight: 500;")
        self._update_buttons()

    def _update_buttons(self):
        for btn in (self._press_btn, self._release_btn, self._tap_btn):
            btn.setEnabled(self._connected)
