"""SSH 连接测试面板"""
from __future__ import annotations

from typing import Optional

try:
    import paramiko
    PARAMIKO_AVAILABLE = True
except ImportError:
    paramiko = None
    PARAMIKO_AVAILABLE = False

from PyQt6.QtCore import Qt, QThread, pyqtSignal, pyqtSlot
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QGroupBox,
    QLabel, QLineEdit, QPushButton, QFrame, QSpinBox, QScrollArea,
    QRadioButton, QButtonGroup
)
from ui.widgets import LogArea


class SSHConnectWorker(QThread):
    """后台建立 SSH 连接，避免阻塞 UI

    tunnel 为 None 时走普通 TCP；否则通过 BLE-Eth 隧道（0x10 CONNECT）拿到
    一个 socket-like 对象交给 paramiko，密码/密钥逻辑与直连完全一致。
    """
    done = pyqtSignal(object, object, str)  # (SSHClient | None, socket | None, error)

    def __init__(self, host: str, port: int, username: str, password: str,
                 timeout: int = 8, tunnel=None):
        super().__init__()
        self._host = host
        self._port = port
        self._username = username
        self._password = password
        self._timeout = timeout
        self._tunnel = tunnel

    def run(self):
        if not PARAMIKO_AVAILABLE:
            self.done.emit(None, None, "未安装 paramiko，请执行: pip install paramiko")
            return
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        sock = None
        try:
            kwargs = dict(
                username=self._username,
                password=self._password,
                timeout=self._timeout,
                auth_timeout=self._timeout,
                banner_timeout=self._timeout,
                look_for_keys=False,
                allow_agent=False,
            )
            if self._tunnel is not None:
                from ble.eth_tunnel import BLEthSocket
                # ARP + SYN 走的是固件的 1 秒节拍，隧道打开要比 TCP 直连宽松
                sock = BLEthSocket.open(self._tunnel, self._host, self._port,
                                        connect_timeout=self._timeout + 20)
                client.connect(hostname=self._host, sock=sock, **kwargs)
            else:
                client.connect(self._host, port=self._port, **kwargs)
            self.done.emit(client, sock, "")
        except Exception as e:
            # sock 只在隧道分支里存在；写成 sock.close 会在 except 里再抛
            # AttributeError，异常逃出 QThread.run() 时 PyQt6 直接终止整个进程。
            closers = [client.close] + ([sock.close] if sock is not None else [])
            for closer in closers:
                try:
                    closer()
                except Exception:
                    pass
            self.done.emit(None, None, f"{type(e).__name__}: {e}")


class SSHExecWorker(QThread):
    """后台执行远程命令"""
    done = pyqtSignal(int, str, str)  # (exit_code, stdout, stderr)；exit_code=-1 表示异常

    def __init__(self, client: paramiko.SSHClient, command: str, timeout: int = 30):
        super().__init__()
        self._client = client
        self._command = command
        self._timeout = timeout

    def run(self):
        if not PARAMIKO_AVAILABLE:
            self.done.emit(-1, "", "未安装 paramiko，请执行: pip install paramiko")
            return
        try:
            _stdin, stdout, stderr = self._client.exec_command(
                self._command, timeout=self._timeout
            )
            out = stdout.read().decode("utf-8", errors="replace")
            err = stderr.read().decode("utf-8", errors="replace")
            code = stdout.channel.recv_exit_status()
            self.done.emit(code, out, err)
        except Exception as e:
            self.done.emit(-1, "", f"{type(e).__name__}: {e}")


class SSHTestPanel(QWidget):
    """SSH 连接与命令测试面板"""

    def __init__(self):
        super().__init__()
        self._client: Optional[paramiko.SSHClient] = None
        self._sock = None
        self._tunnel = None
        self._connect_worker: Optional[SSHConnectWorker] = None
        self._exec_worker: Optional[SSHExecWorker] = None
        self._target_ip_auto = True
        self._ble_ready = False
        self._transport_chosen = False
        self._setup_ui()
        self._update_transport_availability()
        if not PARAMIKO_AVAILABLE:
            self._connect_btn.setEnabled(False)
            self._status_label.setText("● 缺少 paramiko")
            self._log.append_err("未安装 paramiko，SSH 功能不可用。请执行: pip install paramiko")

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

        # 标题
        title = QLabel("SSH 连接测试")
        title.setStyleSheet("font-size: 16px; font-weight: bold; color: #CCCCCC;")
        outer.addWidget(title)

        # 说明
        info = QFrame()
        info.setFrameShape(QFrame.Shape.StyledPanel)
        info.setStyleSheet("""
            QFrame {
                background-color: #1E2D3E;
                border: 1px solid #3E6E8E;
                border-radius: 4px;
                padding: 8px;
            }
        """)
        info_layout = QVBoxLayout(info)
        info_layout.setContentsMargins(10, 8, 10, 8)
        info_label = QLabel(
            "通过 ECM 网段连接目标主机，默认使用 ECM 配置中的 Target PC IP。\n"
            "首次连接自动接受主机密钥，密码不会保存。"
        )
        info_label.setWordWrap(True)
        info_label.setStyleSheet("color: #8AB4F8; font-size: 12px;")
        info_layout.addWidget(info_label)
        outer.addWidget(info)

        # 传输方式
        tp_group = QGroupBox("传输方式")
        tp_group.setStyleSheet(self._group_style())
        tp_layout = QVBoxLayout(tp_group)
        tp_layout.setContentsMargins(16, 16, 16, 12)
        tp_layout.setSpacing(6)

        self._tcp_radio = QRadioButton("直连 TCP — 本机需有到目标网段的路由（插着 ECM 网卡）")
        self._ble_radio = QRadioButton("BLE 隧道 (0x10) — 流量经蓝牙交给固件，再由 ECM 链路转发到目标机")
        self._tcp_radio.setStyleSheet("QRadioButton { color: #CCCCCC; font-size: 13px; }")
        self._ble_radio.setStyleSheet("QRadioButton { color: #CCCCCC; font-size: 13px; }")
        self._tcp_radio.setChecked(True)
        tp_layout.addWidget(self._tcp_radio)
        tp_layout.addWidget(self._ble_radio)

        self._transport_hint = QLabel()
        self._transport_hint.setWordWrap(True)
        self._transport_hint.setStyleSheet("color: #8AB4F8; font-size: 12px;")
        tp_layout.addWidget(self._transport_hint)

        self._transport_group = QButtonGroup(self)
        self._transport_group.addButton(self._tcp_radio, 0)
        self._transport_group.addButton(self._ble_radio, 1)
        # 用 clicked 而不是 toggled：切换时旧按钮也会发 toggled(False)，
        # 会把选择又切回去
        # 用 clicked 而不是 toggled：切换时旧按钮也会发 toggled(False)，
        # 会把选择又切回去；clicked 只在真人点击时发，程序 setChecked 不发，
        # 所以「用户是否自己选过传输方式」只能记在这个信号上
        self._tcp_radio.clicked.connect(lambda: self._on_transport_picked(0))
        self._ble_radio.clicked.connect(lambda: self._on_transport_picked(1))
        outer.addWidget(tp_group)

        # 连接配置
        conn_group = QGroupBox("连接配置")
        conn_group.setStyleSheet("""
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
        """)
        conn_layout = QGridLayout(conn_group)
        conn_layout.setSpacing(8)
        conn_layout.setContentsMargins(16, 16, 16, 12)
        conn_layout.setColumnStretch(1, 1)
        conn_layout.setColumnStretch(3, 1)

        # 台面上的板子各烧过不同 IP 方案，填死一个默认值只会让「连不上」变成谜；
        # 空着，由 ECM 面板「获取」回填，或让用户自己写。
        self._host_edit = QLineEdit()
        self._host_edit.setPlaceholderText("目标 IP（ECM 面板「获取」后自动填入）")
        self._host_edit.setFixedHeight(30)
        self._host_edit.textEdited.connect(self._on_host_edited)

        self._port_spin = QSpinBox()
        self._port_spin.setRange(1, 65535)
        self._port_spin.setValue(22)
        self._port_spin.setFixedHeight(30)

        self._user_edit = QLineEdit("root")
        self._user_edit.setPlaceholderText("用户名")
        self._user_edit.setFixedHeight(30)

        self._pass_edit = QLineEdit()
        self._pass_edit.setPlaceholderText("密码（可留空）")
        self._pass_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._pass_edit.setFixedHeight(30)
        self._pass_edit.returnPressed.connect(self._on_connect_clicked)

        for edit in (self._host_edit, self._user_edit, self._pass_edit):
            edit.setStyleSheet("""
                QLineEdit {
                    background-color: #252526;
                    color: #D4D4D4;
                    border: 1px solid #3E3E3E;
                    padding: 2px 8px;
                    border-radius: 3px;
                    font-family: Monaco, Consolas, monospace;
                    font-size: 13px;
                }
                QLineEdit:focus { border-color: #007ACC; }
            """)
        self._port_spin.setStyleSheet("""
            QSpinBox {
                background-color: #252526;
                color: #D4D4D4;
                border: 1px solid #3E3E3E;
                padding: 2px 6px;
                border-radius: 3px;
                font-size: 13px;
            }
        """)

        conn_layout.addWidget(self._make_label("目标 IP:"), 0, 0)
        conn_layout.addWidget(self._host_edit, 0, 1)
        conn_layout.addWidget(self._make_label("端口:"), 0, 2)
        conn_layout.addWidget(self._port_spin, 0, 3)
        conn_layout.addWidget(self._make_label("用户名:"), 1, 0)
        conn_layout.addWidget(self._user_edit, 1, 1)
        conn_layout.addWidget(self._make_label("密码:"), 1, 2)
        conn_layout.addWidget(self._pass_edit, 1, 3)

        self._connect_btn = QPushButton("连接")
        self._connect_btn.setFixedHeight(32)
        self._connect_btn.setStyleSheet(self._btn_style("#007ACC"))
        self._connect_btn.clicked.connect(self._on_connect_clicked)

        self._disconnect_btn = QPushButton("断开")
        self._disconnect_btn.setFixedHeight(32)
        self._disconnect_btn.setStyleSheet(self._btn_style("#B84A4A"))
        self._disconnect_btn.clicked.connect(self._on_disconnect_clicked)

        self._status_label = QLabel("● 未连接")
        self._status_label.setStyleSheet("color: #F44747; font-size: 12px; font-weight: 500;")

        conn_layout.addWidget(self._connect_btn, 2, 0)
        conn_layout.addWidget(self._disconnect_btn, 2, 1)
        conn_layout.addWidget(self._status_label, 2, 2, 1, 2)

        outer.addWidget(conn_group)

        # 命令执行
        cmd_group = QGroupBox("命令测试")
        cmd_group.setStyleSheet(conn_group.styleSheet())
        cmd_layout = QHBoxLayout(cmd_group)
        cmd_layout.setSpacing(8)
        cmd_layout.setContentsMargins(16, 16, 16, 12)

        self._command_edit = QLineEdit()
        self._command_edit.setPlaceholderText("例如: uname -a、ip addr、hostname")
        self._command_edit.setFixedHeight(30)
        self._command_edit.setStyleSheet(self._host_edit.styleSheet())
        self._command_edit.returnPressed.connect(self._on_run_clicked)

        self._run_btn = QPushButton("执行")
        self._run_btn.setFixedHeight(32)
        self._run_btn.setMinimumWidth(90)
        self._run_btn.setStyleSheet(self._btn_style("#4CAF50"))
        self._run_btn.clicked.connect(self._on_run_clicked)

        cmd_layout.addWidget(self._make_label("命令:"))
        cmd_layout.addWidget(self._command_edit, stretch=1)
        cmd_layout.addWidget(self._run_btn)

        outer.addWidget(cmd_group)

        # 日志
        self._log = LogArea()
        self._log.setMinimumHeight(140)
        outer.addWidget(self._log, stretch=1)

        self._set_connected(False)

    def _make_label(self, text: str) -> QLabel:
        label = QLabel(text)
        label.setStyleSheet("color: #CCCCCC; font-size: 13px;")
        return label

    def _group_style(self) -> str:
        return """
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

    def _btn_style(self, color: str) -> str:
        return f"""
            QPushButton {{
                background-color: {color};
                color: white;
                border: none;
                border-radius: 4px;
                font-weight: 600;
                font-size: 13px;
            }}
            QPushButton:hover {{ background-color: {self._darken(color)}; }}
            QPushButton:pressed {{ background-color: {self._darken(color, 0.3)}; }}
            QPushButton:disabled {{ background-color: #3E3E42; color: #888; }}
        """

    def _darken(self, color: str, factor: float = 0.15) -> str:
        color = color.lstrip("#")
        r, g, b = int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16)
        r = max(0, int(r * (1 - factor)))
        g = max(0, int(g * (1 - factor)))
        b = max(0, int(b * (1 - factor)))
        return f"#{r:02X}{g:02X}{b:02X}"

    def _set_connected(self, connected: bool):
        self._host_edit.setEnabled(not connected)
        self._port_spin.setEnabled(not connected)
        self._user_edit.setEnabled(not connected)
        self._pass_edit.setEnabled(not connected)
        self._connect_btn.setEnabled(not connected)
        self._disconnect_btn.setEnabled(connected)
        self._command_edit.setEnabled(connected)
        self._run_btn.setEnabled(connected)
        if connected:
            self._status_label.setText("● 已连接")
            self._status_label.setStyleSheet("color: #4EC9B0; font-size: 12px; font-weight: 500;")
        else:
            self._status_label.setText("● 未连接")
            self._status_label.setStyleSheet("color: #F44747; font-size: 12px; font-weight: 500;")

    def _on_host_edited(self, _text: str):
        self._target_ip_auto = False

    # ── BLE 隧道接入 ────────────────────────────────
    def set_tunnel(self, tunnel):
        """主窗口注入 BleEthTunnel（未注入时 BLE 选项不可用）"""
        self._tunnel = tunnel
        self._update_transport_availability()

    def set_ble_connected(self, connected: bool):
        self._ble_ready = bool(connected and self._tunnel is not None)
        if self._ble_ready and not self._transport_chosen:
            # 只插了蓝牙时 TCP 直连必然超时，连上就把默认放在隧道这一边；
            # 用户自己点过任一单选钮之后就不再干预
            self._ble_radio.setChecked(True)
            self._on_transport_changed(1)
        elif not self._ble_ready and self._ble_radio.isChecked():
            self._tcp_radio.setChecked(True)
            self._on_transport_changed(0)
        self._update_transport_availability()

    def _on_transport_picked(self, index: int):
        self._transport_chosen = True
        self._on_transport_changed(index)

    def _on_transport_changed(self, index: int):
        self._update_transport_availability()
        if index == 1:
            self._log.append_sys(
                "BLE 隧道模式：固件只有 2 个连接槽，NET_PING 也会占用一个；"
                "连接超时按 ARP/SYN 的 1 秒节拍放宽到 28s。")

    def _update_transport_availability(self):
        using_ble = self._ble_radio.isChecked()
        self._ble_radio.setEnabled(self._ble_ready)
        self._ble_radio.setToolTip("" if self._ble_ready else "需先通过蓝牙连接设备")
        if using_ble:
            self._transport_hint.setText(
                "路径：本机 → BLE(0x10 CONNECT) → 固件 → ECM 链路 → 目标机。\n"
                "目标机需可被固件 ARP 解析（即 ECM 面板「获取」到的 Target PC IP），"
                "固件侧无需本机插 USB 网卡。")
        else:
            self._transport_hint.setText(
                "路径：本机 TCP 直连目标 IP，需要本机有到该网段的路由（例如已枚举的 en13 ECM 网卡）。")

    def set_target_ip(self, ip: str):
        """ECM 配置更新时同步目标 IP（用户手动改过则不覆盖）"""
        if not ip:
            return
        if self._target_ip_auto or not self._host_edit.text().strip():
            self._host_edit.setText(ip)
            self._target_ip_auto = True

    def _on_connect_clicked(self):
        if self._connect_worker and self._connect_worker.isRunning():
            return

        host = self._host_edit.text().strip()
        username = self._user_edit.text().strip()
        if not host:
            self._log.append_err("目标 IP 不能为空")
            return
        if not username:
            self._log.append_err("用户名不能为空")
            return

        port = self._port_spin.value()
        use_ble = self._ble_radio.isChecked()
        tunnel = None
        if use_ble:
            if not self._ble_ready:
                self._log.append_err("BLE 隧道不可用：请先在上方连接蓝牙设备")
                self._connect_failed()
                return
            tunnel = self._tunnel
            self._log.append_sys(
                f"正在经 BLE 隧道连接 {username}@{host}:{port} "
                f"(0x10 CONNECT → 固件 → ECM)...")
        else:
            self._log.append_sys(f"正在连接 {username}@{host}:{port} ...")
        self._connect_btn.setEnabled(False)
        self._disconnect_btn.setEnabled(False)
        for widget in (self._host_edit, self._port_spin, self._user_edit, self._pass_edit):
            widget.setEnabled(False)

        self._connect_worker = SSHConnectWorker(
            host, port, username, self._pass_edit.text(), tunnel=tunnel
        )
        self._connect_worker.done.connect(self._on_connect_done)
        self._connect_worker.finished.connect(self._on_connect_worker_finished)
        self._connect_worker.start()

    def _connect_failed(self):
        self._set_connected(False)
        self._update_transport_availability()

    @pyqtSlot(object, object, str)
    def _on_connect_done(self, client, sock, error: str):
        if client is None:
            self._log.append_err(f"连接失败: {error}")
            if self._ble_radio.isChecked():
                self._log.append_err(
                    "BLE 隧道失败常见原因：0xE8 无路由（目标 ECM 链路未就绪）、"
                    "0xE7 连接槽已满（NET_PING 或未关闭的隧道占用）、"
                    "0xE1 超时（目标 IP 无法 ARP 解析）")
            elif "timed out" in error or "timeout" in error:
                self._log.append_err(
                    "TCP 直连要本机真的有到该网段的路由（本机的 ECM 网卡已枚举且拿到 IP）。"
                    "只插了蓝牙的话请改用上面的「BLE 隧道」。")
            self._connect_failed()
            self._status_label.setText("● 连接失败")
            return
        self._client = client
        self._sock = sock
        self._log.append_sys(
            f"✓ SSH 已连接{'（BLE 隧道' if sock is not None else ''} "
            f"{self._user_edit.text().strip()}@"
            f"{self._host_edit.text().strip()}:{self._port_spin.value()}"
        )
        self._set_connected(True)

    @pyqtSlot()
    def _on_connect_worker_finished(self):
        self._connect_worker = None

    def _on_disconnect_clicked(self):
        self._close_ssh()
        self._log.append_sys("SSH 已断开")
        self._set_connected(False)

    def _close_ssh(self):
        for closer in (getattr(self._client, "close", None), getattr(self._sock, "close", None)):
            if closer is None:
                continue
            try:
                closer()
            except Exception:
                pass
        self._client = None
        self._sock = None

    def _on_run_clicked(self):
        if self._client is None:
            self._log.append_err("SSH 未连接")
            return

        command = self._command_edit.text().strip()
        if not command:
            self._log.append_err("命令不能为空")
            return
        if self._exec_worker and self._exec_worker.isRunning():
            self._log.append_err("上一条命令仍在执行")
            return

        self._log.append_sys(f"$ {command}")
        self._command_edit.setEnabled(False)
        self._run_btn.setEnabled(False)

        self._exec_worker = SSHExecWorker(self._client, command)
        self._exec_worker.done.connect(self._on_exec_done)
        self._exec_worker.finished.connect(self._on_exec_worker_finished)
        self._exec_worker.start()

    @pyqtSlot(int, str, str)
    def _on_exec_done(self, code: int, stdout: str, stderr: str):
        if stdout.strip():
            self._log.append_log(stdout.rstrip("\n"), "rx")
        if stderr.strip():
            self._log.append_log(stderr.rstrip("\n"), "err")
        if code == 0:
            self._log.append_sys("✓ 命令执行成功")
        elif code < 0:
            self._log.append_err("命令执行异常")
        else:
            self._log.append_err(f"命令退出码: {code}")

        self._command_edit.setEnabled(self._client is not None)
        self._run_btn.setEnabled(self._client is not None)

    @pyqtSlot()
    def _on_exec_worker_finished(self):
        self._exec_worker = None

    def shutdown(self):
        """窗口关闭时释放 SSH 连接和线程"""
        if self._client is not None or self._sock is not None:
            self._close_ssh()
        for worker in (self._connect_worker, self._exec_worker):
            if worker and worker.isRunning():
                worker.wait(1000)
