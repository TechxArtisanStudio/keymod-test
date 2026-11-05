"""BLE 客户端"""
import asyncio
import queue
import logging
from typing import Optional
from PyQt6.QtCore import QObject, pyqtSignal, QTimer
from bleak import BleakClient
from bleak.backends.characteristic import BleakGATTCharacteristic
from protocol.ch9329 import CH9329Frame
from protocol.ble_eth import SAFE_BLE_STREAM_CHUNK
from config import UART_SERVICE_UUIDS, UART_TX_CHAR_UUIDS, UART_RX_CHAR_UUIDS
from applog import log as _applog

logger = logging.getLogger(__name__)


class _SignalBridge(QObject):
    """线程安全的信号桥

    Bleak 的 notify 回调可能在 CoreBluetooth 的后台线程触发，
    直接 emit pyqtSignal 在 macOS 上会导致 segfault。
    这个桥通过一个线程安全队列 + 主线程 QTimer 轮询来保证安全。
    """
    _emit_response = pyqtSignal(object)
    _emit_raw = pyqtSignal(object)
    _emit_error = pyqtSignal(str)
    _emit_debug = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self._queue: queue.Queue = queue.Queue()
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._drain)
        self._timer.start()

    def enqueue(self, signal, *args):
        try:
            self._queue.put_nowait((signal, args))
        except queue.Full:
            pass

    def _drain(self):
        count = 0
        while count < 64:
            try:
                signal, args = self._queue.get_nowait()
                signal.emit(*args)
                count += 1
            except queue.Empty:
                break
            except Exception as e:
                logger.debug(f"Signal bridge drain error: {e}")
                break

    def stop(self):
        self._timer.stop()


class BLEClient(QObject):
    """BLE 客户端（连接/断开/收发）

    不使用 Bleak 的 disconnected_callback（在 macOS 上会导致崩溃），
    改用 QTimer 轮询连接状态来检测断开。
    """

    connected = pyqtSignal()
    disconnected = pyqtSignal()
    response_received = pyqtSignal(object)  # CH9329Frame
    raw_received = pyqtSignal(object)       # bytes — 未经帧解析的原始 notify 流
    error_occurred = pyqtSignal(str)
    debug_info = pyqtSignal(str)  # 调试信息

    def __init__(self):
        super().__init__()
        self._client: Optional[BleakClient] = None
        self._tx_char: Optional[BleakGATTCharacteristic] = None
        self._rx_char: Optional[BleakGATTCharacteristic] = None
        self._connected = False
        self._was_connected = False  # connected 信号已发射，等待 disconnected 配对
        self._disconnecting = False  # 断开流程进行中（防止重入）
        self._notify_active = False  # 标记 notify 是否激活
        self._sending = False  # 标记是否正在发送数据（防止轮询冲突）
        self._poll_disabled_until = 0.0  # 临时禁用轮询的时间戳
        self._device_address = ""  # 缓存设备地址，避免访问 BleakClient
        # 信号桥：从后台线程安全地发射信号到主线程
        self._bridge = _SignalBridge()
        self._bridge._emit_response.connect(self.response_received)
        self._bridge._emit_raw.connect(self.raw_received)
        self._bridge._emit_error.connect(self.error_occurred)
        self._bridge._emit_debug.connect(self.debug_info)
        # 连接状态轮询定时器
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(200)  # 200ms 检查一次
        self._poll_timer.timeout.connect(self._poll_connection)
        self._poll_timer.start()

    @property
    def is_connected(self) -> bool:
        return self._connected and self._client and self._client.is_connected

    def _poll_connection(self):
        """在主线程中轮询连接状态，检测断开

        发送数据期间跳过轮询，避免在 CoreBluetooth 忙时访问连接状态
        导致线程冲突。
        """
        import time

        if not self._connected:
            return

        # 发送数据期间不检查，避免与 write_gatt_char 冲突
        if self._sending:
            return

        # 临时禁用轮询（例如发送名称修改命令后）
        if time.time() < self._poll_disabled_until:
            return

        # 检查 BleakClient 是否还连接着
        # 所有访问 self._client 的地方都用 try/except 包裹
        try:
            client = self._client
            if client is None:
                return

            # 缓存到局部变量，避免多次访问
            try:
                is_connected = client.is_connected
            except Exception:
                # is_connected 可能抛出异常（设备突然断开）
                is_connected = False

            if not is_connected:
                # 设备已断开 — 先清理状态，再发射信号
                _applog("poll: BLE link lost")
                rx_char = self._rx_char
                should_emit = self._mark_disconnected()
                self._schedule_teardown(client, rx_char)
                if should_emit:
                    try:
                        self.disconnected.emit()
                    except Exception:
                        pass
        except Exception:
            # 彻底忽略，防止轮询本身导致闪退
            pass

    def _mark_disconnected(self) -> bool:
        """清空本地连接状态，返回是否需要向 UI 发射 disconnected"""
        should_emit = self._was_connected
        self._was_connected = False
        self._connected = False
        self._notify_active = False
        self._client = None
        self._tx_char = None
        self._rx_char = None
        self._device_address = ""
        return should_emit

    def _schedule_teardown(self, client, rx_char):
        """在主线程事件循环中异步释放底层连接（同步回调里不能 await）"""
        if client is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        try:
            loop.create_task(self._teardown(client, rx_char))
        except Exception:
            pass

    @staticmethod
    async def _teardown(client, rx_char):
        """停止 notify 并断开底层连接；全部带超时，避免卡住事件循环"""
        if client is None:
            return
        if rx_char is not None:
            try:
                await asyncio.wait_for(client.stop_notify(rx_char), timeout=2.0)
            except Exception as e:
                _applog(f"BLE stop_notify skipped: {type(e).__name__}: {e}")
        try:
            await asyncio.wait_for(client.disconnect(), timeout=3.0)
        except Exception as e:
            _applog(f"BLE client.disconnect failed: {type(e).__name__}: {e}")

    def disable_polling_for(self, seconds: float):
        """临时禁用连接轮询（用于名称修改等会导致设备重启的命令）"""
        import time
        self._poll_disabled_until = time.time() + seconds

    async def connect(self, address: str) -> bool:
        """连接到 BLE 设备

        注意：不在这里发射 debug_info 信号，因为在 macOS 上 CoreBluetooth
        的操作可能使用后台线程，在此期间发射 Qt 信号会导致线程冲突。
        调试信息由调用方在安全的上下文中发射。
        """
        if self._disconnecting:
            self.error_occurred.emit("正在断开连接，请稍后再试")
            return False
        try:
            # 缓存设备地址
            self._device_address = address

            # 不使用 disconnected_callback，避免 macOS 崩溃
            self._client = BleakClient(address)

            await self._client.connect()

            # 发现服务和特征
            if not await self._discover_characteristics():
                await self.disconnect()
                self.error_occurred.emit("未找到兼容的 UART 服务/特征")
                return False

            # 启用 notify（RX 特征）
            if self._rx_char:
                try:
                    await self._client.start_notify(self._rx_char, self._on_notify)
                    self._notify_active = True
                    # debug_info 由调用方发射
                except Exception as e:
                    # debug_info 由调用方发射
                    raise

            self._connected = True
            self._was_connected = True
            _applog(f"BLE connect OK: {address}")
            # debug_info 由调用方发射
            self.connected.emit()
            return True

        except Exception as e:
            _applog(f"BLE connect FAIL: {type(e).__name__}: {e}")
            client = self._client
            rx_char = self._rx_char
            should_emit = self._mark_disconnected()
            await self._teardown(client, rx_char)
            if should_emit:
                try:
                    self.disconnected.emit()
                except Exception:
                    pass
            self.error_occurred.emit(f"连接失败: {str(e)}")
            return False

    async def _discover_characteristics(self) -> bool:
        """发现 UART 服务和特征

        注意：不在这里发射 debug_info 信号，由调用方发射。
        """
        if not self._client:
            return False

        services = self._client.services

        for svc_uuid in UART_SERVICE_UUIDS:
            service = services.get_service(svc_uuid)
            if not service:
                continue

            for tx_uuid, rx_uuid in zip(UART_TX_CHAR_UUIDS, UART_RX_CHAR_UUIDS):
                tx_char = service.get_characteristic(tx_uuid)
                rx_char = service.get_characteristic(rx_uuid)
                if tx_char and rx_char:
                    self._tx_char = tx_char
                    self._rx_char = rx_char
                    # debug_info 由调用方发射
                    return True

        for service in services:
            for char in service.characteristics:
                props = char.properties
                if "write" in props or "write-without-response" in props:
                    if self._tx_char is None:
                        self._tx_char = char
                        # debug_info 由调用方发射
                if "notify" in props or "indicate" in props:
                    if self._rx_char is None:
                        self._rx_char = char
                        # debug_info 由调用方发射

        return self._tx_char is not None and self._rx_char is not None

    def _on_notify(self, sender: BleakGATTCharacteristic, data: bytearray):
        """Notify 回调 — 从 CoreBluetooth 后台线程调用，绝不直接操作 Qt

        所有访问 self 的地方都用 try/except 包裹，因为在 macOS 上
        CoreBluetooth 后台线程和主线程之间可能存在竞态条件。
        """
        try:
            # 缓存到局部变量，避免多次访问 self 属性
            notify_active = self._notify_active
            if not notify_active:
                return

            raw = bytes(data)

            bridge = self._bridge
            if self._notify_active:
                # 原始字节流必须先入队：BLE-Eth 的 DATA 帧会被 MTU 切开，
                # 下面的严格整帧解析对半个帧会抛异常并丢弃。
                bridge.enqueue(bridge._emit_raw, raw)

            frame = CH9329Frame.from_bytes(raw)

            # 再次检查标志，因为可能在处理过程中被停止
            # 使用缓存的 bridge 引用，避免访问 self._bridge
            if self._notify_active:
                bridge.enqueue(bridge._emit_response, frame)
        except Exception:
            # 吞掉所有异常 — 后台线程中的异常无法安全传播
            # 也不能安全地访问 self 来发射错误信号
            pass

    async def send(self, frame: CH9329Frame) -> bool:
        """发送命令帧

        注意：不在这里发射 debug_info 信号，因为在 macOS 上 CoreBluetooth
        的 write_gatt_char 内部使用后台线程，在此期间发射 Qt 信号会导致
        线程冲突和 segfault。调试信息由调用方在安全的上下文中发射。
        """
        if not self.is_connected or not self._tx_char:
            self.error_occurred.emit("设备未连接")
            return False

        self._sending = True
        try:
            data = frame.to_bytes()
            # 不在此处发射 debug_info — 由调用方发射
            await self._client.write_gatt_char(self._tx_char, data, response=False)
            return True
        except Exception as e:
            error_msg = str(e)
            _applog(f"BLE send error: {type(e).__name__}: {error_msg}")
            link_lost = ("not connected" in error_msg.lower()
                         or "disconnected" in error_msg.lower())
            self.error_occurred.emit(f"发送失败: {error_msg}")
            if link_lost:
                client = self._client
                rx_char = self._rx_char
                should_emit = self._mark_disconnected()
                self._schedule_teardown(client, rx_char)
                if should_emit:
                    try:
                        self.disconnected.emit()
                    except Exception:
                        pass
            return False
        finally:
            self._sending = False

    async def send_raw(self, data: bytes) -> bool:
        """发送原始字节（BLE-Eth 隧道用）

        一帧可达 254 字节，超过协商 MTU 的 ATT 单次写入上限，
        因此按 SAFE_BLE_STREAM_CHUNK 分块；固件侧是流式解析器，
        能跨写入重新拼帧。
        """
        if not self.is_connected or not self._tx_char:
            return False

        self._sending = True
        try:
            for i in range(0, len(data), SAFE_BLE_STREAM_CHUNK):
                chunk = data[i:i + SAFE_BLE_STREAM_CHUNK]
                await self._client.write_gatt_char(self._tx_char, chunk, response=False)
                if len(data) > SAFE_BLE_STREAM_CHUNK:
                    await asyncio.sleep(0.005)
            return True
        except Exception as e:
            error_msg = str(e)
            _applog(f"BLE send_raw error: {type(e).__name__}: {error_msg}")
            link_lost = ("not connected" in error_msg.lower()
                         or "disconnected" in error_msg.lower())
            if link_lost:
                client = self._client
                rx_char = self._rx_char
                should_emit = self._mark_disconnected()
                self._schedule_teardown(client, rx_char)
                if should_emit:
                    try:
                        self.disconnected.emit()
                    except Exception:
                        pass
            return False
        finally:
            self._sending = False

    async def disconnect(self):
        """断开连接

        顺序很重要：先停止 notify（防止后台线程回调），
        再清理状态，最后断开底层连接。无论当前是否真正连通，
        结束后都要发射 disconnected，让 UI 状态与真实链路同步。
        """
        if self._disconnecting:
            _applog("BLE disconnect() already in progress")
            return
        self._disconnecting = True
        _applog("BLE disconnect() begin")

        try:
            # 1. 缓存引用，随后清空本地状态
            client = self._client
            rx_char = self._rx_char
            should_emit = self._mark_disconnected()

            # 2. 停止 notify 并断开底层连接（带超时）
            await self._teardown(client, rx_char)

            # 3. 通知 UI
            if should_emit:
                _applog("BLE disconnect() emit disconnected")
                try:
                    self.disconnected.emit()
                except Exception:
                    pass
        finally:
            self._disconnecting = False

    @property
    def device_address(self) -> str:
        """获取缓存的设备地址（避免访问 BleakClient）"""
        return self._device_address

    def cleanup(self):
        """清理资源"""
        self._bridge.stop()
        self._poll_timer.stop()
