"""BLE-Eth 网络测试面板：设备能力、链路回环、ICMP ping、隧道状态

这里的 ping 与 SSH 都不经过本机网络栈：命令走 BLE 交给固件，
由固件用它这一侧的 ECM 链路去 ARP/ICMP/TCP，因此可以回答
"蓝牙能不能 ping 通 / ssh 得上目标机" 这个问题。
"""
from __future__ import annotations

import asyncio

from PyQt6.QtCore import Qt, QTimer, pyqtSignal, pyqtSlot
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QGroupBox,
    QLabel, QLineEdit, QPushButton, QFrame, QSpinBox, QScrollArea
)
from ui.widgets import LogArea


class _HintFrame(QFrame):
    def __init__(self, text: str):
        super().__init__()
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setStyleSheet("""
            QFrame {
                background-color: #1E2D3E;
                border: 1px solid #3E6E8E;
                border-radius: 4px;
            }
        """)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        label = QLabel(text)
        label.setWordWrap(True)
        label.setStyleSheet("color: #8AB4F8; font-size: 12px; border: none;")
        lay.addWidget(label)


GROUP_STYLE = """
    QGroupBox {
        color: #CCCCCC;
        font-weight: bold;
        font-size: 13px;
        border: 1px solid #3E3E3E;
        border-radius: 6px;
        margin-top: 14px;
        padding-top: 14px;
    }
    QGroupBox::title {
        subcontrol-origin: margin;
        left: 12px;
        padding: 0 8px;
    }
"""

EDIT_STYLE = """
    QLineEdit, QSpinBox {
        background-color: #252526;
        color: #D4D4D4;
        border: 1px solid #3E3E3E;
        padding: 2px 8px;
        border-radius: 3px;
        font-family: Monaco, Consolas, monospace;
        font-size: 13px;
    }
    QLineEdit:focus, QSpinBox:focus { border-color: #007ACC; }
"""

INFO_OK_STYLE = "color: #4EC9B0; font-size: 12px;"
INFO_BAD_STYLE = "color: #F44747; font-size: 12px;"


class BLENetPanel(QWidget):
    """BLE-Eth 能力查询 + ICMP ping + 隧道状态"""

    tunnel_message = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self._tunnel = None
        self._busy = False
        self._info_pending = False
        self._busy_note = ""
        self._elapsed = 0
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)
        self._setup_ui()
        self.tunnel_message.connect(self._on_tunnel_message)
        self._set_ble_state(False)

    # ── UI ──────────────────────────────────────────────
    def _setup_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)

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

        title = QLabel("BLE 网络 (BLE-Eth)")
        title.setStyleSheet("font-size: 16px; font-weight: bold; color: #CCCCCC;")
        outer.addWidget(title)

        outer.addWidget(_HintFrame(
            "0x1F 能力查询 / 0x1E 链路回环 / 0x24 ICMP ping / 0x10 TCP 隧道。\n"
            "0x24 由固件每秒发一个 echo，全部跑完才回一次响应，所以超时按次数自动放宽；"
            "它和 SSH 隧道共用固件的 2 个连接槽。"))

        # 设备能力
        info_group = QGroupBox("设备能力 (0x1F INFO)")
        info_group.setStyleSheet(GROUP_STYLE)
        info_layout = QHBoxLayout(info_group)
        info_layout.setContentsMargins(16, 16, 16, 12)
        self._info_btn = QPushButton("查询")
        self._info_btn.setFixedHeight(32)
        self._info_btn.setMinimumWidth(90)
        self._info_btn.clicked.connect(self._on_info_clicked)
        self._info_label = QLabel("未查询")
        self._info_label.setWordWrap(True)
        self._info_label.setStyleSheet(INFO_OK_STYLE)
        info_layout.addWidget(self._info_btn)
        info_layout.addWidget(self._info_label, stretch=1)
        outer.addWidget(info_group)

        # 链路回环
        ping_group = QGroupBox("BLE 链路回环 (0x1E PING，不经过网络)")
        ping_group.setStyleSheet(GROUP_STYLE)
        ping_layout = QHBoxLayout(ping_group)
        ping_layout.setContentsMargins(16, 16, 16, 12)
        self._link_edit = QLineEdit("hello")
        self._link_edit.setPlaceholderText("回显内容")
        self._link_edit.setFixedHeight(30)
        self._link_edit.setStyleSheet(EDIT_STYLE)
        self._link_btn = QPushButton("回环")
        self._link_btn.setFixedHeight(32)
        self._link_btn.setMinimumWidth(90)
        self._link_btn.clicked.connect(self._on_link_ping_clicked)
        self._link_result = QLabel("—")
        self._link_result.setStyleSheet("color: #CCCCCC; font-size: 12px;")
        ping_layout.addWidget(self._link_btn)
        ping_layout.addWidget(self._link_edit, stretch=1)
        ping_layout.addWidget(self._link_result)
        outer.addWidget(ping_group)

        # ICMP ping
        net_group = QGroupBox("ICMP Ping 目标机 (0x24 NET_PING)")
        net_group.setStyleSheet(GROUP_STYLE)
        grid = QGridLayout(net_group)
        grid.setSpacing(8)
        grid.setContentsMargins(16, 16, 16, 12)
        grid.setColumnStretch(1, 1)

        self._ip_edit = QLineEdit("192.168.30.2")
        self._ip_edit.setFixedHeight(30)
        self._ip_edit.setStyleSheet(EDIT_STYLE)

        self._count_spin = QSpinBox()
        self._count_spin.setRange(1, 50)
        self._count_spin.setValue(4)
        self._count_spin.setFixedHeight(30)
        self._count_spin.valueChanged.connect(self._update_deadline)
        self._count_spin.setStyleSheet(EDIT_STYLE)

        self._ping_btn = QPushButton("开始 Ping")
        self._ping_btn.setFixedHeight(32)
        self._ping_btn.setStyleSheet("""
            QPushButton {
                background-color: #007ACC; color: white; border: none;
                border-radius: 4px; font-weight: 600; font-size: 13px;
            }
            QPushButton:hover { background-color: #005A9E; }
            QPushButton:disabled { background-color: #3E3E42; color: #888; }
        """)
        self._ping_btn.clicked.connect(self._on_net_ping_clicked)

        self._deadline_label = QLabel()
        self._deadline_label.setStyleSheet("color: #888; font-size: 12px;")

        grid.addWidget(self._label("目标 IP:"), 0, 0)
        grid.addWidget(self._ip_edit, 0, 1)
        grid.addWidget(self._label("次数:"), 0, 2)
        grid.addWidget(self._count_spin, 0, 3)
        grid.addWidget(self._ping_btn, 1, 0)
        grid.addWidget(self._deadline_label, 1, 1, 1, 3)
        outer.addWidget(net_group)

        # 隧道状态
        tun_group = QGroupBox("隧道与统计")
        tun_group.setStyleSheet(GROUP_STYLE)
        tun_layout = QVBoxLayout(tun_group)
        tun_layout.setContentsMargins(16, 16, 16, 12)
        self._tun_label = QLabel("—")
        self._tun_label.setWordWrap(True)
        self._tun_label.setStyleSheet("color: #CCCCCC; font-size: 12px;")
        tun_layout.addWidget(self._tun_label)

        row = QHBoxLayout()
        self._refresh_btn = QPushButton("刷新状态")
        self._refresh_btn.setFixedHeight(30)
        self._refresh_btn.clicked.connect(self._update_tunnel_state)
        self._close_all_btn = QPushButton("关闭全部隧道")
        self._close_all_btn.setFixedHeight(30)
        self._close_all_btn.clicked.connect(self._on_close_all_clicked)
        row.addWidget(self._refresh_btn)
        row.addWidget(self._close_all_btn)
        row.addStretch(1)
        tun_layout.addLayout(row)
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(2000)
        self._refresh_timer.timeout.connect(self._update_tunnel_state)
        outer.addWidget(tun_group)

        self._log = LogArea()
        self._log.setMinimumHeight(140)
        outer.addWidget(self._log, stretch=1)

        self._update_deadline()

    def _label(self, text: str) -> QLabel:
        label = QLabel(text)
        label.setStyleSheet("color: #CCCCCC; font-size: 13px;")
        return label

    # ── 外部接口 ────────────────────────────────────────
    def attach(self, tunnel) -> None:
        self._tunnel = tunnel

    def log_message(self, msg: str) -> None:
        """供 BleEthTunnel 回调；可能来自 worker 线程，只发信号不碰控件"""
        self.tunnel_message.emit(msg)

    @pyqtSlot(str)
    def _on_tunnel_message(self, msg: str) -> None:
        self._log.append_sys(msg)

    def append_sys(self, msg: str) -> None:
        self._log.append_sys(msg)

    def append_err(self, msg: str) -> None:
        self._log.append_err(msg)

    def set_connection_state(self, connected: bool) -> None:
        self._set_ble_state(connected)
        if not connected:
            self._busy = False
            self._timer.stop()
            self._info_label.setText("未查询")
            self._info_label.setStyleSheet(INFO_OK_STYLE)
            self._link_result.setText("—")
            self._tun_label.setText("—")
            self._refresh_timer.stop()
        elif self._tunnel is not None:
            self._refresh_timer.start()
            # 台面上几块板子广播同名，连上就自动报能力，
            # 不用手点也能看出这块烧的是不是带 0x24 的固件
            self._probe_info(self._tunnel)

    def _set_ble_state(self, connected: bool) -> None:
        enabled = connected and self._tunnel is not None and not self._busy
        for w in (self._info_btn, self._link_btn, self._ping_btn,
                  self._ip_edit, self._count_spin, self._link_edit):
            w.setEnabled(enabled)
        self._refresh_btn.setEnabled(connected and self._tunnel is not None)
        self._close_all_btn.setEnabled(connected and self._tunnel is not None)

    # ── 动作 ────────────────────────────────────────────
    def _require_tunnel(self):
        if self._tunnel is None:
            self._log.append_err("BLE-Eth 隧道未初始化")
            return None
        if not self._tunnel.is_link_up:
            self._log.append_err("蓝牙未连接")
            return None
        return self._tunnel

    def _begin(self, note: str) -> bool:
        if self._busy:
            self._log.append_err("上一条 BLE-Eth 命令仍在进行")
            return False
        self._busy = True
        self._elapsed = 0
        self._busy_note = note
        self._timer.start()
        self._set_ble_state(True)
        self._deadline_label.setText(note)
        return True

    def _finish(self) -> None:
        self._busy = False
        self._busy_note = ""
        self._timer.stop()
        self._set_ble_state(True)
        self._update_deadline()

    def _tick(self) -> None:
        self._elapsed += 1
        if self._busy_note:
            self._deadline_label.setText(f"{self._busy_note} | 已用 {self._elapsed}s")

    def _update_deadline(self) -> None:
        if self._busy:
            return
        from protocol.ble_eth import net_ping_timeout
        n = self._count_spin.value()
        self._deadline_label.setText(
            f"{n} 次预计耗时 ≥{n + 1}s，响应超时 {net_ping_timeout(n):.0f}s"
            "（含固件 ARP 解析重试预算）")

    def _on_info_clicked(self) -> None:
        tunnel = self._require_tunnel()
        if tunnel is None:
            return
        self._probe_info(tunnel)

    def _probe_info(self, tunnel) -> None:
        if self._info_pending:
            return                      # 上一次查询还在飞行中
        self._info_pending = True
        self._info_btn.setEnabled(False)
        asyncio.create_task(self._run_info(tunnel))

    async def _run_info(self, tunnel) -> None:
        from protocol.ble_eth import FEAT_ICMP_PING
        try:
            info = await tunnel.get_info()
            self._info_label.setText(str(info))
            self._info_label.setStyleSheet(INFO_OK_STYLE)
            self._log.append_sys(f"✓ 能力: {info.feature_list}")
            if not info.features & FEAT_ICMP_PING:
                self._info_label.setText(
                    f"{info} → 无 ICMP 能力位，0x24 ping 不可用")
                self._info_label.setStyleSheet(INFO_BAD_STYLE)
                self._log.append_err(
                    "固件未上报 ICMP ping 能力，0x24 可能不可用")
        except Exception as e:
            self._info_label.setText(f"0x1F 无响应: {e}")
            self._info_label.setStyleSheet(INFO_BAD_STYLE)
            self._log.append_err(f"INFO: {e}")
        finally:
            self._info_pending = False
            self._set_ble_state(self._tunnel is not None and self._tunnel.is_link_up)

    def _on_link_ping_clicked(self) -> None:
        tunnel = self._require_tunnel()
        if tunnel is None:
            return
        payload = self._link_edit.text().encode("utf-8", "replace") or b"hello"
        self._link_btn.setEnabled(False)
        asyncio.create_task(self._run_link_ping(tunnel, payload))

    async def _run_link_ping(self, tunnel, payload: bytes) -> None:
        try:
            echo = await tunnel.link_ping(payload, timeout=5.0)
            ok = echo == payload
            self._link_result.setText(("✓ 回显一致 " if ok else "✗ 回显不符 ") + repr(echo[:24]))
            self._log.append_sys(f"0x1E PONG {len(echo)} 字节: {echo.hex(' ').upper()}")
        except Exception as e:
            self._link_result.setText("✗ 无响应")
            self._log.append_err(f"链路回环: {e}（未编译 BLE-Eth 的固件会无任何响应）")
        finally:
            self._link_btn.setEnabled(True)

    def _on_net_ping_clicked(self) -> None:
        tunnel = self._require_tunnel()
        if tunnel is None:
            return
        ip = self._ip_edit.text().strip()
        count = self._count_spin.value()
        if not self._begin(f"Ping {ip} × {count} | 已用 0s"):
            return
        self._log.append_sys(
            f"0x24 NET_PING {ip} count={count} — 固件每秒 1 个 echo，请等待")
        asyncio.create_task(self._run_net_ping(tunnel, ip, count))

    async def _run_net_ping(self, tunnel, ip: str, count: int) -> None:
        try:
            res = await tunnel.net_ping(ip, count)
            line = f"{ip}: {res}"
            (self._log.append_sys if res.ok else self._log.append_err)(line)
        except Exception as e:
            self._log.append_err(f"Ping {ip} 失败: {e}")
        finally:
            self._finish()
            self._update_tunnel_state()

    def _on_close_all_clicked(self) -> None:
        tunnel = self._require_tunnel()
        if tunnel is None:
            return
        conns = tunnel.open_connections
        if not conns:
            self._log.append_sys("没有已打开的隧道")
            return
        for conn_id in conns:
            tunnel.fire(tunnel.close_tunnel(conn_id))
        self._log.append_sys(f"已请求关闭隧道 {conns}")
        QTimer.singleShot(800, self._update_tunnel_state)

    def _update_tunnel_state(self) -> None:
        tunnel = self._tunnel
        if tunnel is None:
            return
        s = tunnel.stats
        self._tun_label.setText(
            f"打开的隧道: {tunnel.open_connections or '无'} | "
            f"ACK 窗口: {tunnel.rx_window} | "
            f"TX {s['tx_frames']} 帧 / RX {s['rx_frames']} 帧 / "
            f"重传 {s['retransmit']} / ACK 错误 {s['ack_errors']} / "
            f"校验错误 {s['checksum_errors']} / 丢弃分片 {s['rx_dropped']}")
