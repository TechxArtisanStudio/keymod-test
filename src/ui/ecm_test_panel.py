"""ECM 网络测试面板"""
import asyncio
import ipaddress
import subprocess
import platform
import traceback
from typing import Optional
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QPushButton,
    QLabel, QFrame, QTextEdit, QGroupBox, QGridLayout,
    QLineEdit, QCheckBox, QProgressBar, QScrollArea
)
from PyQt6.QtCore import Qt, pyqtSignal, QThread, pyqtSlot
from PyQt6.QtGui import QFont, QColor, QTextCharFormat
from protocol.ch9329 import CH9329Frame
from ui.widgets import LogArea


class PingWorker(QThread):
    """异步 Ping 工作线程"""
    result_ready = pyqtSignal(bool, str, float)  # success, ip, latency_ms
    finished_all = pyqtSignal()

    def __init__(self, ip: str, count: int = 3, timeout: int = 2000):
        super().__init__()
        self.ip = ip
        self.count = count
        self.timeout = timeout
        self._cancelled = False

    def run(self):
        """执行 ping"""
        try:
            system = platform.system().lower()
            if system == "windows":
                cmd = ["ping", "-n", str(self.count), "-w", str(self.timeout), self.ip]
            else:
                cmd = ["ping", "-c", str(self.count), "-W", str(self.timeout // 1000), self.ip]

            result = subprocess.run(cmd, capture_output=True, text=True, timeout=(self.timeout * self.count / 1000) + 5)
            output = result.stdout + result.stderr

            # 解析延迟
            latency = 0.0
            if result.returncode == 0:
                # 尝试提取平均延迟
                import re
                if system == "windows":
                    match = re.search(r"Average = (\d+)ms", output)
                else:
                    match = re.search(r"min/avg/max/mdev = [\d.]+/([\d.]+)/", output)
                if match:
                    latency = float(match.group(1))

            success = (result.returncode == 0)
            self.result_ready.emit(success, self.ip, latency)
        except subprocess.TimeoutExpired:
            self.result_ready.emit(False, self.ip, 0.0)
        except Exception as e:
            self.result_ready.emit(False, self.ip, 0.0)
        finally:
            if not self._cancelled:
                self.finished_all.emit()

    def cancel(self):
        self._cancelled = True


class ECMTestPanel(QWidget):
    """ECM 网络测试面板"""

    send_requested = pyqtSignal(bytes)
    target_ip_updated = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self._connected = False
        self._ecm_info = {}
        self._tunnel = None
        self._ping_worker: Optional[PingWorker] = None
        self._setup_ui()

    def set_tunnel(self, tunnel) -> None:
        """注入 BLE-Eth 隧道：有了它，Ping 才真的经过设备的那侧 ECM 网络"""
        self._tunnel = tunnel

    def _setup_ui(self):
        # 标签页高度较小时用滚动容器，避免布局被压扁、控件被裁掉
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
        title = QLabel("ECM 网络连通性测试")
        title.setStyleSheet("font-size: 16px; font-weight: bold; color: #CCCCCC;")
        outer.addWidget(title)

        # 说明横幅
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
            "ECM (Ethernet Control Model) 允许设备通过 USB 虚拟网卡。\n"
            "通过蓝牙发送命令获取 IP 配置，然后测试网络连通性。"
        )
        info_label.setWordWrap(True)
        info_label.setStyleSheet("color: #8AB4F8; font-size: 12px;")
        info_layout.addWidget(info_label)

        outer.addWidget(info)

        # 连接状态
        self._conn_label = QLabel("● 未连接")
        self._conn_label.setStyleSheet("color: #F44747; font-size: 12px; font-weight: 500;")
        outer.addWidget(self._conn_label)

        # IP 信息显示区域
        ip_group = QGroupBox("ECM IP 配置")
        ip_group.setStyleSheet("""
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
        ip_layout = QGridLayout(ip_group)
        ip_layout.setSpacing(8)
        ip_layout.setContentsMargins(16, 16, 16, 12)
        ip_layout.setColumnStretch(1, 1)

        # 标签 + 可编辑输入框（获取后回填，也可手动填写后写入）
        self._ip_edits = {}
        self._ip_field_names = {}
        fields = [
            ("host_ip", "Host IP:", "192.168.20.1", "#88AAFF"),
            ("dev_ip", "Device IP:", "192.168.20.3", "#88FFAA"),
            ("subnet", "子网掩码:", "255.255.255.0", "#AAAAAA"),
            ("target_host", "Target PC IP:", "192.168.20.2", "#AAAAAA"),
            ("target_dev", "Target Dev IP:", "192.168.20.5", "#FFAA88"),
        ]
        for i, (key, label_text, default, color) in enumerate(fields):
            label = QLabel(label_text)
            label.setStyleSheet(f"color: {color}; font-size: 13px; font-weight: 500;")
            ip_layout.addWidget(label, i, 0)

            edit = QLineEdit(default)
            edit.setFixedHeight(28)
            edit.setMinimumWidth(200)
            edit.setStyleSheet(f"""
                QLineEdit {{
                    color: {color};
                    background-color: #252526;
                    border: 1px solid #3E3E3E;
                    border-radius: 3px;
                    padding: 2px 6px;
                    font-size: 14px;
                    font-family: Monaco, Consolas, monospace;
                    font-weight: 500;
                }}
                QLineEdit:focus {{ border-color: #007ACC; }}
            """)
            self._ip_edits[key] = edit
            self._ip_field_names[key] = label_text.rstrip(":").strip()
            ip_layout.addWidget(edit, i, 1)

        action_row = QHBoxLayout()
        action_row.setSpacing(8)

        seg_label = QLabel("网段:")
        seg_label.setStyleSheet("color: #CCCCCC; font-size: 12px;")
        action_row.addWidget(seg_label)

        self._segment_edit = QLineEdit("192.168.20")
        self._segment_edit.setFixedHeight(28)
        self._segment_edit.setFixedWidth(120)
        self._segment_edit.setPlaceholderText("192.168.20")
        self._segment_edit.setToolTip("输入 IP 前三段，自动填充 Host .1 / Target PC .2 / Device .3 / Target Dev .5")
        self._segment_edit.setStyleSheet("""
            QLineEdit {
                color: #CCCCCC;
                background-color: #252526;
                border: 1px solid #3E3E3E;
                border-radius: 3px;
                padding: 2px 6px;
                font-size: 13px;
                font-family: Monaco, Consolas, monospace;
            }
            QLineEdit:focus { border-color: #007ACC; }
        """)
        self._segment_edit.returnPressed.connect(self._on_fill_segment_clicked)
        action_row.addWidget(self._segment_edit)

        self._fill_segment_btn = QPushButton("填充 IP")
        self._fill_segment_btn.setFixedHeight(28)
        self._fill_segment_btn.setMinimumWidth(70)
        self._fill_segment_btn.setToolTip("按网段自动填充下方四个 IP")
        self._fill_segment_btn.setStyleSheet(self._btn_style("#5A5A5A"))
        self._fill_segment_btn.clicked.connect(self._on_fill_segment_clicked)
        action_row.addWidget(self._fill_segment_btn)

        hint = QLabel("四 IP 需同网段且互不相同")
        hint.setStyleSheet("color: #888888; font-size: 11px;")
        action_row.addWidget(hint, 1)

        self._get_ip_btn = QPushButton("🔍 获取")
        self._get_ip_btn.setFixedHeight(32)
        self._get_ip_btn.setMinimumWidth(90)
        self._get_ip_btn.setEnabled(False)
        self._get_ip_btn.setStyleSheet(self._btn_style("#007ACC"))
        self._get_ip_btn.clicked.connect(self._on_get_ip_clicked)
        action_row.addWidget(self._get_ip_btn)

        self._set_ip_btn = QPushButton("💾 写入配置")
        self._set_ip_btn.setFixedHeight(32)
        self._set_ip_btn.setMinimumWidth(110)
        self._set_ip_btn.setEnabled(False)
        self._set_ip_btn.setStyleSheet(self._btn_style("#C77B00"))
        self._set_ip_btn.clicked.connect(self._on_set_ip_clicked)
        action_row.addWidget(self._set_ip_btn)

        ip_layout.addLayout(action_row, len(fields), 0, 1, 2)

        outer.addWidget(ip_group)

        # 操作按钮区域
        btn_group = QGroupBox("测试操作")
        btn_group.setStyleSheet("""
            QGroupBox {
                color: #CCCCCC;
                font-weight: bold;
                border: 1px solid #3E3E3E;
                border-radius: 4px;
                margin-top: 10px;
                padding-top: 10px;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 5px;
            }
        """)
        btn_layout = QVBoxLayout(btn_group)
        btn_layout.setSpacing(8)
        btn_layout.setContentsMargins(12, 20, 12, 12)

        # Ping 测试按钮
        self._ping_btn = QPushButton("🏓 Ping 测试连通性")
        self._ping_btn.setFixedHeight(36)
        self._ping_btn.setEnabled(False)
        self._ping_btn.setStyleSheet(self._btn_style("#4CAF50"))
        self._ping_btn.clicked.connect(self._on_ping_clicked)
        btn_layout.addWidget(self._ping_btn)

        # 进度条
        self._progress = QProgressBar()
        self._progress.setRange(0, 0)  # 不确定模式
        self._progress.setVisible(False)
        self._progress.setStyleSheet("""
            QProgressBar {
                border: 1px solid #3E3E3E;
                border-radius: 3px;
                background-color: #252526;
                text-align: center;
                color: #CCCCCC;
            }
            QProgressBar::chunk {
                background-color: #007ACC;
                border-radius: 2px;
            }
        """)
        btn_layout.addWidget(self._progress)

        outer.addWidget(btn_group)

        # 日志区域
        self._log = LogArea()
        self._log.setMinimumHeight(150)
        outer.addWidget(self._log, stretch=1)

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
            QPushButton:hover {{ background-color: {self._darken_color(color)}; }}
            QPushButton:pressed {{ background-color: {self._darken_color(color, 0.3)}; }}
            QPushButton:disabled {{ background-color: #3E3E42; color: #888; }}
        """

    def _darken_color(self, color: str, factor: float = 0.15) -> str:
        """简单的颜色加深"""
        color = color.lstrip('#')
        r, g, b = int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16)
        r = max(0, int(r * (1 - factor)))
        g = max(0, int(g * (1 - factor)))
        b = max(0, int(b * (1 - factor)))
        return f"#{r:02X}{g:02X}{b:02X}"

    def set_connection_state(self, connected: bool):
        """更新连接状态"""
        self._connected = connected
        if connected:
            self._conn_label.setText("● 已连接")
            self._conn_label.setStyleSheet("color: #4EC9B0; font-size: 12px; font-weight: 500;")
        else:
            self._conn_label.setText("● 未连接")
            self._conn_label.setStyleSheet("color: #F44747; font-size: 12px; font-weight: 500;")

        self._get_ip_btn.setEnabled(connected)
        self._set_ip_btn.setEnabled(connected)
        self._ping_btn.setEnabled(connected and bool(self._ecm_info))

    def _on_get_ip_clicked(self):
        """获取 ECM IP 配置"""
        try:
            if not self._connected:
                self._log.append_err("设备未连接")
                return

            self._log.append_sys("正在获取 ECM IP 配置...")
            frame = CH9329Frame(addr=0x00, cmd=0x27, payload=b"")
            data = frame.to_bytes()
            self._log.append_tx(data)
            self.send_requested.emit(data)
        except Exception:
            traceback.print_exc()
            self._log.append_err("获取 ECM IP 时发生异常（详见终端输出）")

    def _on_fill_segment_clicked(self):
        """按网段自动填充四个 IP（.1 / .2 / .3 / .5）"""
        text = self._segment_edit.text().strip().rstrip(".")
        parts = text.split(".")
        if len(parts) != 3:
            self._log.append_err(f"网段格式无效: {text or '(空)'}（示例: 192.168.20）")
            return

        prefix = ".".join(parts)
        try:
            ipaddress.IPv4Address(f"{prefix}.1")
        except ValueError:
            self._log.append_err(f"网段格式无效: {text}（示例: 192.168.20）")
            return

        self._ip_edits["host_ip"].setText(f"{prefix}.1")
        self._ip_edits["target_host"].setText(f"{prefix}.2")
        self._ip_edits["dev_ip"].setText(f"{prefix}.3")
        self._ip_edits["target_dev"].setText(f"{prefix}.5")
        self._log.append_sys(f"已按网段 {prefix}.x 填充 IP，点击“写入配置”后生效")

    def _read_ip_field(self, key: str) -> bytes:
        text = self._ip_edits[key].text().strip()
        try:
            return ipaddress.IPv4Address(text).packed
        except ValueError:
            raise ValueError(f"{self._ip_field_names[key]} 格式无效: {text or '(空)'}")

    def _on_set_ip_clicked(self):
        """手动写入 ECM IP 配置 (0x26, 子命令 0x00 = 全部)"""
        try:
            self._do_set_ip()
        except Exception:
            # PyQt6 中槽函数未捕获异常会触发 qFatal 直接退出进程
            traceback.print_exc()
            self._log.append_err("写入 ECM IP 时发生异常（详见终端输出）")

    def _do_set_ip(self):
        if not self._connected:
            self._log.append_err("设备未连接")
            return

        keys = ("host_ip", "dev_ip", "subnet", "target_host", "target_dev")
        try:
            values = [self._read_ip_field(key) for key in keys]
        except ValueError as e:
            self._log.append_err(str(e))
            return

        payload = bytes([0x00]) + b"".join(values)
        frame = CH9329Frame(addr=0x00, cmd=0x26, payload=payload)
        data = frame.to_bytes()
        self._log.append_sys("正在写入 ECM IP 配置...")
        self._log.append_tx(data)
        self.send_requested.emit(data)

    def _on_ping_clicked(self):
        """Ping 测试

        优先走蓝牙：命令交给固件，由固件用它那侧的 ECM 链路发 ICMP，
        这才是「通过蓝牙 ping 通 ECM 网络」。本机 ping 只在没有隧道时兜底，
        且它要求本机真的枚举到了设备侧的 ECM 网卡。
        """
        if not self._connected:
            self._log.append_err("设备未连接")
            return

        tunnel = self._tunnel
        if tunnel is not None and tunnel.is_link_up:
            self._ping_over_ble(tunnel)
            return

        # 设备在主机侧 ECM 网段的地址
        target_ip = self._ecm_info.get("dev_ip")
        if not target_ip or target_ip == "—":
            self._log.append_err("没有可用的 IP 地址，请先获取 IP 配置")
            return

        self._log.append_sys(
            f"未经蓝牙，本机直接 Ping {target_ip}...（需要本机有到该网段的路由）")
        self._ping_btn.setEnabled(False)
        self._progress.setVisible(True)

        # 取消之前的 ping
        if self._ping_worker and self._ping_worker.isRunning():
            self._ping_worker.cancel()
            self._ping_worker.wait(1000)

        self._ping_worker = PingWorker(target_ip, count=3)
        self._ping_worker.result_ready.connect(self._on_ping_result)
        self._ping_worker.finished_all.connect(self._on_ping_finished)
        self._ping_worker.start()

    def _ping_over_ble(self, tunnel):
        target_ip = self._ip_edits["target_host"].text().strip()
        if not target_ip:
            self._log.append_err("请填写 Target PC IP，或先「获取」IP 配置")
            return

        self._log.append_sys(
            f"正在经蓝牙让固件 Ping {target_ip}（0x24，每秒 1 个 echo，请稍候）...")
        self._ping_btn.setEnabled(False)
        self._progress.setVisible(True)
        asyncio.ensure_future(self._run_net_ping(tunnel, target_ip))

    async def _run_net_ping(self, tunnel, target_ip: str):
        try:
            res = await tunnel.net_ping(target_ip, count=3)
            if res.ok:
                self._log.append_sys(f"✓ Ping {target_ip} 成功！{res}")
            else:
                self._log.append_err(f"✗ Ping {target_ip} 失败：{res}")
                if res.hint:
                    self._log.append_err(f"   → {res.hint}")
        except Exception as e:
            self._log.append_err(f"✗ Ping {target_ip} 失败: {e}")
        finally:
            self._on_ping_finished()

    @pyqtSlot(bool, str, float)
    def _on_ping_result(self, success: bool, ip: str, latency: float):
        """Ping 结果处理"""
        if success:
            self._log.append_sys(f"✓ Ping {ip} 成功！平均延迟: {latency:.1f} ms")
        else:
            self._log.append_err(f"✗ Ping {ip} 失败（超时或不可达）")

    @pyqtSlot()
    def _on_ping_finished(self):
        """Ping 完成"""
        self._ping_btn.setEnabled(True)
        self._progress.setVisible(False)

    def handle_response(self, frame: CH9329Frame):
        """处理响应帧"""
        # 0x27 Get ECM IP 响应
        if frame.cmd == 0xA7:  # 响应命令 = 0x27 | 0x80
            self._parse_ecm_ip_response(frame)
        # 0x26 Set ECM IP 响应
        elif frame.cmd == 0xA6:
            self._parse_ecm_set_response(frame)

    def _parse_ecm_ip_response(self, frame: CH9329Frame):
        """解析 Get ECM IP 响应 (21 字节)"""
        if len(frame.payload) < 21:
            self._log.append_err(f"响应数据长度不足: {len(frame.payload)} 字节 (期望 21)")
            return

        payload = frame.payload

        status = payload[0]
        if status != 0x00:
            self._log.append_err(f"获取 ECM IP 失败，状态码: 0x{status:02X}")
            return

        # 响应格式：[status(1)][host_ip(4)][dev_ip(4)][subnet(4)][target_host_ip(4)][target_dev_ip(4)]
        host_ip = ".".join(str(b) for b in payload[1:5])
        dev_ip = ".".join(str(b) for b in payload[5:9])
        subnet = ".".join(str(b) for b in payload[9:13])
        target_host = ".".join(str(b) for b in payload[13:17])
        target_dev = ".".join(str(b) for b in payload[17:21])

        self._ecm_info = {
            "host_ip": host_ip,
            "dev_ip": dev_ip,
            "subnet": subnet,
            "target_host": target_host,
            "target_dev": target_dev,
        }

        # 更新 UI
        self._ip_edits["host_ip"].setText(host_ip)
        self._ip_edits["dev_ip"].setText(dev_ip)
        self._ip_edits["subnet"].setText(subnet)
        self._ip_edits["target_host"].setText(target_host)
        self._ip_edits["target_dev"].setText(target_dev)
        self._segment_edit.setText(".".join(host_ip.split(".")[:3]))

        self._log.append_sys(f"✓ 获取到 ECM IP 配置:")
        self._log.append_sys(f"  Host IP: {host_ip}")
        self._log.append_sys(f"  Device IP: {dev_ip}")
        self._log.append_sys(f"  子网掩码: {subnet}")
        self._log.append_sys(f"  Target PC IP: {target_host}")
        self._log.append_sys(f"  Target Dev IP: {target_dev}")

        # 启用 Ping 按钮
        self._ping_btn.setEnabled(self._connected)

        # 同步给 SSH 测试页作为目标 IP
        self.target_ip_updated.emit(target_host)

    def _parse_ecm_set_response(self, frame: CH9329Frame):
        """解析 Set ECM IP 响应 (1 字节状态码)"""
        if not frame.payload:
            self._log.append_err("写入 ECM IP 响应为空")
            return

        status = frame.payload[0]
        if status == 0x00:
            self._log.append_sys("✓ 设备已接受 ECM IP 配置")
            host_ip = self._ip_edits["host_ip"].text().strip()
            subnet = self._ip_edits["subnet"].text().strip()
            self._log.append_sys(f"  请将主机 ECM 网卡配置为 {host_ip}/{subnet} 后再测试")
            # 固件在返回成功后才擦写 Flash，并会重新枚举 USB 网卡；此时立刻
            # 发送 0x27 回读会落在设备状态切换窗口内，macOS 上容易导致
            # CoreBluetooth 崩溃。等设备稳定后由用户手动点击“获取”。
            self._log.append_sys("  等待 3~5 秒设备重新枚举后，再点击“获取”确认新配置")
            return

        reasons = {
            0xE5: "参数无效（需同网段、互不相同、掩码连续）",
            0xE9: "Flash 擦除失败",
            0xEA: "Flash 编程失败",
            0xEB: "Flash 校验失败",
        }
        reason = reasons.get(status, "未知错误")
        self._log.append_err(f"✗ 写入 ECM IP 失败: 0x{status:02X} {reason}")

    def append_rx(self, data: bytes):
        """显示接收数据"""
        self._log.append_rx(data)
        # 尝试解析响应
        try:
            frame = CH9329Frame.from_bytes(data)
            self.handle_response(frame)
        except Exception:
            pass

    def append_err(self, msg: str):
        self._log.append_err(msg)

    def append_sys(self, msg: str):
        self._log.append_sys(msg)