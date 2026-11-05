"""BLE-Eth 隧道客户端：在已建立的 BLE 链路上跑 ICMP ping 与 TCP 隧道

用法与约束（都来自固件 APP/ble_eth_protocol.c 的实现）：

* 帧走 ``BLEClient.send_raw()``，入站字节由 Qt 主线程的 ``raw_received``
  信号喂进 :meth:`BleEthTunnel.feed`；本项目用 qasync，asyncio 循环与 Qt
  同线程，所以 Future 可以安全地在槽函数里 resolve。
* 固件只有 ``BLE_ETH_MAX_CONNECTIONS = 2`` 个连接槽，且 0x24 NET_PING 也要
  占用一个槽——ping 与 SSH 隧道同时跑时会争抢。
* 每个入站 DATA 分片都会得到一个 5 字节元数据 ACK
  ``[status][conn][seq][expected_seq][rx_window]``；``expected_seq`` 是累积
  确认，可一次性放行之前的所有等待者。
* 重装配缓冲区只有约 6 个满片，所以单条消息必须 ≤1476 字节、且实际取
  1440 字节以留在 TCP MSS 之内。
"""
from __future__ import annotations

import asyncio
import queue
import socket
import threading
from typing import Callable, Dict, List, Optional, Tuple

from protocol.ble_eth import (
    CMD_CONN_CLOSED,
    CMD_CONNECT_RESP,
    CMD_DATA_PUSH,
    CMD_DISCONN_RESP,
    CMD_ERROR,
    CMD_INFO_RESP,
    CMD_NET_PING_RESP,
    CMD_PONG,
    DEFAULT_NET_PING_COUNT,
    MAX_FRAGS_PER_MESSAGE,
    DataAck,
    DataReassembler,
    DeviceInfo,
    FrameParser,
    NetPingResult,
    ParsedFrame,
    SAFE_MESSAGE_LEN,
    STATUS_SUCCESS,
    build_connect,
    build_data_fragmented,
    build_data_single,
    build_disconnect,
    build_info,
    build_link_ping,
    build_net_ping,
    parse_connect_resp,
    parse_data_ack,
    parse_info,
    parse_net_ping,
    net_ping_timeout,
    split_messages,
    status_text,
)

from applog import log as _applog


class TunnelError(RuntimeError):
    """隧道层失败（链路断开、ACK 重试用尽、设备拒绝等）"""


# 数据监听器：conn_id, payload
DataListener = Callable[[int, bytes], None]


class BleEthTunnel:
    def __init__(self, client, log: Optional[Callable[[str], None]] = None):
        self._client = client
        self._log = log or (lambda msg: _applog(f"[BLE-Eth] {msg}"))
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._loop_thread: Optional[threading.Thread] = None

        self._parser = FrameParser()
        self._reassembler = DataReassembler()

        self._info: Optional[DeviceInfo] = None
        self._info_future: Optional[asyncio.Future] = None
        self._pong_future: Optional[asyncio.Future] = None
        self._net_ping_future: Optional[asyncio.Future] = None
        self._connect_future: Optional[asyncio.Future] = None
        self._disconnect_futures: Dict[int, asyncio.Future] = {}

        self._open_conns: set = set()
        self._rx: Dict[int, bytearray] = {}
        self._listeners: List[DataListener] = []

        self._ack_waiters: Dict[Tuple[int, int], asyncio.Future] = {}
        self._rx_window = 1
        self._ack_timeout = 2.0
        self._ack_retries = 3
        self._frame_gap_s = 0.001
        self.stats = {"tx_frames": 0, "rx_frames": 0, "retransmit": 0,
                      "ack_errors": 0, "checksum_errors": 0, "rx_dropped": 0}
        # 在主线程构造时就把循环和它所属的线程记下来：SSH worker 是第一个
        # 调用 submit() 的地方，届时后台线程里 get_event_loop() 会直接报错。
        try:
            self._ensure_loop()
        except RuntimeError:
            pass

    # ── 事件循环 ────────────────────────────────────────
    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        """优先取当前正在跑的循环，避免 Future 与循环错配

        qasync 下这就是 GUI 线程；单独跑 asyncio.run 时也能工作。
        后台线程（SSH worker）没有 running loop，退回构造时记下的循环。
        """
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None and running is not self._loop:
            self._loop = running
            self._loop_thread = threading.current_thread()
        if self._loop is None:
            self._loop = asyncio.get_event_loop()
            self._loop_thread = threading.current_thread()
        return self._loop

    def _new_future(self) -> asyncio.Future:
        return self._ensure_loop().create_future()

    def bind_loop(self, loop: Optional[asyncio.AbstractEventLoop] = None,
                  thread: Optional[threading.Thread] = None) -> None:
        """显式指定事件循环及拥有它的线程

        qasync 下不需要调用（GUI 线程构造时自动绑定）；把循环放到别的线程
        跑时（测试或非 qasync 的宿主）用这个方法告知。
        """
        self._loop = loop or asyncio.get_event_loop()
        self._loop_thread = thread if thread is not None else threading.current_thread()

    def submit(self, coro, timeout: float):
        """从非 Qt 主线程（QThread worker）驱动一个隧道协程并阻塞等待结果

        在事件循环线程里调用会永久自锁（qasync 的循环就跑在 GUI 线程），
        所以这里显式报错，让调用方改用 :meth:`fire`。
        """
        loop = self._ensure_loop()
        if threading.current_thread() is self._loop_thread:
            coro.close()
            raise TunnelError("submit() 不能在事件循环线程调用，请改用 fire()")
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return future.result(timeout)
        except asyncio.TimeoutError:
            future.cancel()
            raise TunnelError("BLE-Eth 操作超时")
        except TunnelError:
            raise
        except Exception as e:
            raise TunnelError(f"{type(e).__name__}: {e}")

    def fire(self, coro) -> None:
        """启动一个不等待结果的任务（UI 线程做清理时用，避免自锁）"""
        loop = self._ensure_loop()
        try:
            if threading.current_thread() is self._loop_thread:
                loop.create_task(coro)
            else:
                asyncio.run_coroutine_threadsafe(coro, loop)
        except RuntimeError:
            coro.close()

    # ── 入站 ────────────────────────────────────────────
    def feed(self, raw: bytes) -> None:
        """由 BLEClient.raw_received 调用（主线程）"""
        for frame in self._parser.feed(raw):
            self.stats["rx_frames"] += 1
            try:
                self._handle(frame)
            except Exception as e:  # 绝不能让一帧异常打断 UI
                self._log(f"帧处理异常 {frame.name}: {type(e).__name__}: {e}")
        self.stats["checksum_errors"] = self._parser.checksum_errors

    def _handle(self, frame: ParsedFrame) -> None:
        cmd, p = frame.cmd, frame.payload
        _applog(f"[BLE-Eth] RX cmd=0x{cmd:02X} len={len(p)}")

        if cmd == CMD_CONNECT_RESP:
            parsed = parse_connect_resp(p)
            if parsed is None:
                self._resolve(self._connect_future, TunnelError("CONNECT_RESP 长度异常"))
                return
            conn_id, status = parsed
            f, self._connect_future = self._connect_future, None
            if f is not None and not f.done():
                if status == STATUS_SUCCESS:
                    self._ensure_conn(conn_id)
                    f.set_result(conn_id)
                else:
                    f.set_exception(TunnelError(f"CONNECT 失败: {status_text(status)}"))
            return

        if cmd == CMD_DATA_PUSH:
            ack = parse_data_ack(p)
            if ack is not None:
                self._handle_ack(ack)
            else:
                result = self._reassembler.feed(p)
                self.stats["rx_dropped"] = self._reassembler.dropped
                if result:
                    conn_id, data = result
                    self._ensure_conn(conn_id)
                    # 没有消费者时先停在缓冲区，等 socket 门面 attach 时取走；
                    # 有监听器时只投递给监听器，避免重复投递
                    if not self._listeners:
                        self._rx[conn_id].extend(data)
                    for cb in list(self._listeners):
                        try:
                            cb(conn_id, data)
                        except Exception as e:
                            self._log(f"数据监听器异常: {e}")
            return

        if cmd == CMD_DISCONN_RESP:
            if p:
                self._forget_conn(p[0])
                f = self._disconnect_futures.pop(p[0], None)
                if f is not None and not f.done():
                    f.set_result(True)
            return

        if cmd == CMD_CONN_CLOSED:
            # 对端关闭：0x92 的字段只有 conn_id，固件用它通知 TCP 侧 FIN/RST
            if p:
                conn_id = p[0]
                self._forget_conn(conn_id)
                f = self._disconnect_futures.pop(conn_id, None)
                if f is not None and not f.done():
                    f.set_result(True)
                self._log(f"隧道 conn={conn_id} 已被远端关闭")
            return

        if cmd == CMD_INFO_RESP:
            info = parse_info(p)
            f, self._info_future = self._info_future, None
            if f is not None and not f.done():
                if info is None:
                    f.set_exception(TunnelError(f"INFO_RESP 长度异常 ({len(p)}B)"))
                else:
                    self._info = info
                    f.set_result(info)
            return

        if cmd == CMD_NET_PING_RESP:
            res = parse_net_ping(p)
            f, self._net_ping_future = self._net_ping_future, None
            if f is not None and not f.done():
                if res is None:
                    f.set_exception(TunnelError(f"NET_PING_RESP 长度异常 ({len(p)}B)"))
                else:
                    f.set_result(res)
            return

        if cmd == CMD_PONG:
            f, self._pong_future = self._pong_future, None
            if f is not None and not f.done():
                f.set_result(bytes(p))
            return

        if cmd == CMD_ERROR:
            self._log("设备返回 0xD0 ERROR — 该命令未被固件识别")
            self._fail_pending(TunnelError("设备拒绝命令 (0xD0 ERROR)"))
            return

    def _handle_ack(self, ack: DataAck) -> None:
        if ack.rx_window:
            self._rx_window = ack.rx_window
        resolved = 0
        if ack.status == STATUS_SUCCESS:
            for key in [k for k in list(self._ack_waiters)
                        if k[0] == ack.conn_id and k[1] < ack.expected_seq]:
                f = self._ack_waiters.pop(key, None)
                if f is not None and not f.done():
                    f.set_result(ack)
                    resolved += 1
        if resolved == 0:
            f = self._ack_waiters.pop((ack.conn_id, ack.seq), None)
            if f is not None and not f.done():
                if ack.status == STATUS_SUCCESS:
                    f.set_result(ack)
                else:
                    f.set_exception(TunnelError(
                        f"DATA ACK conn={ack.conn_id} seq={ack.seq}: {status_text(ack.status)}"))
                    self.stats["ack_errors"] += 1

    # ── 出站 ────────────────────────────────────────────
    async def _send_frame(self, data: bytes) -> None:
        if not self._client.is_connected:
            raise TunnelError("BLE 链路未连接")
        _applog(f"[BLE-Eth] TX cmd=0x{data[3]:02X} len={len(data)}")
        ok = await self._client.send_raw(data)
        if not ok:
            raise TunnelError("BLE 写入失败")
        self.stats["tx_frames"] += 1

    async def get_info(self, timeout: float = 5.0) -> DeviceInfo:
        if self._info_future is not None:
            raise TunnelError("已有 INFO 查询在进行中")
        f = self._info_future = self._new_future()
        await self._send_frame(build_info())
        try:
            return await asyncio.wait_for(f, timeout=timeout)
        except asyncio.TimeoutError:
            raise TunnelError("INFO 无响应（固件可能未编译 BLE-Eth 支持）")
        finally:
            self._info_future = None

    async def link_ping(self, data: bytes = b"hello", timeout: float = 5.0) -> bytes:
        """0x1E 只测 BLE 数据通路，不经过 ECM，可用来快速判断固件是否支持 BLE-Eth"""
        if self._pong_future is not None:
            raise TunnelError("已有链路回环在进行中")
        f = self._pong_future = self._new_future()
        await self._send_frame(build_link_ping(data))
        try:
            return await asyncio.wait_for(f, timeout=timeout)
        except asyncio.TimeoutError:
            raise TunnelError("无 PONG 响应")
        finally:
            self._pong_future = None

    async def net_ping(self, ip: str, count: int = DEFAULT_NET_PING_COUNT,
                       timeout: Optional[float] = None) -> NetPingResult:
        if self._net_ping_future is not None:
            raise TunnelError("已有 NET_PING 在进行中（且它要占用一个连接槽）")
        # 响应只在全部 echo 跑完后发出一次，超时必须覆盖 ARP 重试 + 每秒一个的节奏
        wait_for = timeout if timeout is not None else net_ping_timeout(count)
        f = self._net_ping_future = self._new_future()
        try:
            await self._send_frame(build_net_ping(ip, count))
            return await asyncio.wait_for(f, timeout=wait_for)
        except asyncio.TimeoutError:
            raise TunnelError(
                f"NET_PING 在 {wait_for:.0f}s 内无响应（固件每秒 1 个 echo，"
                f"{count} 次约需 {count + 1}s，外加 ARP 解析）")
        finally:
            self._net_ping_future = None

    async def open_tunnel(self, ip: str, port: int, timeout: float = 15.0) -> int:
        if self._connect_future is not None:
            raise TunnelError("已有 CONNECT 在进行中")
        f = self._connect_future = self._new_future()
        await self._send_frame(build_connect(ip, port))
        try:
            conn_id = await asyncio.wait_for(f, timeout=timeout)
        except asyncio.TimeoutError:
            raise TunnelError(f"CONNECT {ip}:{port} 超时（ARP/SYN 未在期限内完成）")
        finally:
            self._connect_future = None
        self._log(f"隧道已建立 conn={conn_id} -> {ip}:{port}")
        return conn_id

    async def close_tunnel(self, conn_id: int, timeout: float = 5.0) -> None:
        if conn_id not in self._open_conns:
            self._forget_conn(conn_id)
            return
        f = self._disconnect_futures.setdefault(conn_id, self._new_future())
        await self._send_frame(build_disconnect(conn_id))
        try:
            await asyncio.wait_for(f, timeout=timeout)
        except asyncio.TimeoutError:
            self._log(f"DISCONNECT conn={conn_id} 无响应，按本地关闭处理")
        finally:
            self._disconnect_futures.pop(conn_id, None)
            self._forget_conn(conn_id)

    async def send(self, conn_id: int, data: bytes) -> None:
        for msg in split_messages(data, SAFE_MESSAGE_LEN):
            single = build_data_single(conn_id, msg)
            frames = [single] if single is not None else build_data_fragmented(conn_id, msg)
            await self._send_with_acks(frames)

    async def _send_with_acks(self, frames: List[bytes]) -> None:
        """按固件的累积元数据 ACK 做窗口发送；重试用尽即失败，绝不静默丢数据"""
        pending: List[List] = []
        window = max(1, min(self._rx_window, MAX_FRAGS_PER_MESSAGE))

        for frame in frames:
            while len(pending) >= window:
                await self._await_ack(pending.pop(0))
            key = self._frame_key(frame)
            if key is None:
                await self._send_frame(frame)
                continue
            fut = self._new_future()
            self._ack_waiters[key] = fut
            pending.append([key, fut, frame])
            await self._send_frame(frame)
            if self._frame_gap_s:
                await asyncio.sleep(self._frame_gap_s)

        while pending:
            await self._await_ack(pending.pop(0))

    async def _await_ack(self, item: List) -> None:
        key, fut, frame = item[0], item[1], item[2]
        for attempt in range(self._ack_retries + 1):
            try:
                # 一个 246 字节分片要 5 条 57 字节 notify（MTU 60、BLE_TX_NUM_EVENT=1），
                # 实测 ACK 往返 ~0.6s；入站大报文正在排队时更久。窗口只有 1，
                # 所以早重传只会把 ACK 推得更远——0.35s 的预算会自我拥塞崩溃。
                await asyncio.wait_for(fut, timeout=self._ack_timeout * (2 ** attempt))
                return
            except asyncio.TimeoutError:
                self._ack_waiters.pop(key, None)
                if attempt >= self._ack_retries:
                    raise TunnelError(
                        f"DATA conn={key[0]} seq={key[1]} 无 ACK（已重传 {attempt} 次）")
            except TunnelError:
                self._ack_waiters.pop(key, None)
                if attempt >= self._ack_retries:
                    raise
            # 超时或 FRAME_ERR：固件的重装配会因超前分片作废，必须原样重发本片
            self.stats["retransmit"] += 1
            fut = self._new_future()
            self._ack_waiters[key] = fut
            await self._send_frame(frame)
            if self._frame_gap_s:
                await asyncio.sleep(self._frame_gap_s)

    @staticmethod
    def _frame_key(frame: bytes) -> Optional[Tuple[int, int]]:
        """从 DATA 帧取出 (conn_id, seq) 作为 ACK 匹配键"""
        if len(frame) < 8:
            return None
        plen = frame[4]
        if frame[3] != 0x11 or plen < 3:
            return None
        return frame[7], frame[6]

    # ── 接收（异步接口，供非 socket 用法）────────────────
    def detach(self, coro, timeout: float) -> None:
        """清理类动作：worker 线程阻塞等结果，事件循环线程只启动不等待

        GUI 线程点“断开”时如果阻塞等待，qasync 循环无法推进会自锁。
        """
        if threading.current_thread() is self._loop_thread:
            self.fire(coro)
            return
        try:
            self.submit(coro, timeout)
        except Exception as e:
            _applog(f"[BLE-Eth] detach 忽略错误: {type(e).__name__}: {e}")

    def _ensure_conn(self, conn_id: int) -> None:
        self._open_conns.add(conn_id)
        self._rx.setdefault(conn_id, bytearray())

    def _forget_conn(self, conn_id: int) -> None:
        self._open_conns.discard(conn_id)
        self._rx.pop(conn_id, None)

    def add_listener(self, cb: DataListener) -> None:
        self._listeners.append(cb)

    def remove_listener(self, cb: DataListener) -> None:
        if cb in self._listeners:
            self._listeners.remove(cb)

    def take_buffered(self, conn_id: int) -> bytes:
        """取走已到达但无人接收的数据

        设备可能在 CONNECT_RESP 之后立刻推送数据（固件 tx 队列就是这么排的），
        此时 socket 门面还没建立，不捞出来就会永久留在缓冲里。
        """
        buf = self._rx.get(conn_id)
        if not buf:
            return b""
        out = bytes(buf)
        buf.clear()
        return out

    async def recv(self, conn_id: int, timeout: float = 30.0,
                   poll_s: float = 0.02) -> bytes:
        """等待并取走该连接已重装配好的全部字节（面向非 socket 的调试用法）

        用轮询而不是 asyncio.Event：Event 会绑死创建它的循环，
        而缓冲区的生命周期跨多次调用，换循环就报 “attached to a different loop”。
        """
        if conn_id not in self._open_conns:
            raise TunnelError(f"conn={conn_id} 未打开")
        deadline = self._ensure_loop().time() + timeout
        while True:
            buf = self._rx.get(conn_id)
            if buf:
                out = bytes(buf)
                buf.clear()
                return out
            if self._ensure_loop().time() >= deadline:
                raise TunnelError(f"conn={conn_id} 接收超时")
            await asyncio.sleep(poll_s)

    @property
    def device_info(self) -> Optional[DeviceInfo]:
        return self._info

    @property
    def is_link_up(self) -> bool:
        return bool(self._client.is_connected)

    @property
    def open_connections(self) -> List[int]:
        return sorted(self._open_conns)

    @property
    def rx_window(self) -> int:
        return self._rx_window

    # ── 链路异常 ────────────────────────────────────────
    def abort(self, reason: str = "BLE 链路断开") -> None:
        """链路断开时调用：唤醒所有等待者，避免 UI/worker 永久阻塞"""
        self._fail_pending(TunnelError(reason))
        for conn_id in list(self._open_conns):
            self._forget_conn(conn_id)
        self._reassembler.reset()

    def _fail_pending(self, exc: Exception) -> None:
        for name in ("_connect_future", "_info_future", "_pong_future", "_net_ping_future"):
            f = getattr(self, name)
            if f is not None and not f.done():
                f.set_exception(exc)
            setattr(self, name, None)
        for f in list(self._ack_waiters.values()):
            if not f.done():
                f.set_exception(exc)
        self._ack_waiters.clear()
        for f in list(self._disconnect_futures.values()):
            if not f.done():
                f.set_result(True)
        self._disconnect_futures.clear()


class BLEthSocket:
    """把 BLE-Eth TCP 隧道包装成 paramiko 需要的阻塞 socket

    paramiko 的 Transport 文档要求 socket-like 对象至少实现
    ``send/recv/close/settimeout``，并在 join 保护逻辑里读取 ``_closed``。
    recv 必须在超时后抛 ``socket.timeout``（paramiko 用它轮询 active 标志），
    对端关闭则返回空字节串表示 EOF。
    """

    def __init__(self, tunnel: BleEthTunnel, conn_id: int,
                 peer: Tuple[str, int], send_timeout: float = 20.0):
        self._tunnel = tunnel
        self.conn_id = conn_id
        self._peer = peer
        self._send_timeout = send_timeout
        self._timeout = 0.5
        self._closed = False
        self._q: "queue.Queue[Optional[bytes]]" = queue.Queue()
        self._pending = bytearray()
        buffered = tunnel.take_buffered(conn_id)
        if buffered:
            self._q.put(buffered)
        tunnel.add_listener(self._on_data)

    @classmethod
    def open(cls, tunnel: BleEthTunnel, ip: str, port: int,
             connect_timeout: float = 20.0) -> "BLEthSocket":
        """阻塞式建立隧道（供 QThread worker 调用）"""
        conn_id = tunnel.submit(tunnel.open_tunnel(ip, port), connect_timeout)
        return cls(tunnel, conn_id, (ip, port))

    def _on_data(self, conn_id: int, data: bytes) -> None:
        if conn_id == self.conn_id and not self._closed:
            self._q.put(data)

    def settimeout(self, value: Optional[float]) -> None:
        self._timeout = 0.5 if value is None else float(value)

    def gettimeout(self) -> Optional[float]:
        return self._timeout

    def send(self, data: bytes) -> int:
        if self._closed:
            raise OSError("socket is closed")
        if not data:
            return 0
        self._tunnel.submit(self._tunnel.send(self.conn_id, bytes(data)), self._send_timeout)
        return len(data)

    def sendall(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            n = self.send(bytes(view[:4096]))
            view = view[n:]

    def recv(self, bufsize: int) -> bytes:
        if self._closed:
            raise OSError("socket is closed")
        if not self._pending:
            try:
                chunk = self._q.get(timeout=self._timeout)
            except queue.Empty:
                raise socket.timeout("timed out")
            if chunk is None:
                self._closed = True
                return b""
            self._pending.extend(chunk)
        out = bytes(self._pending[:bufsize])
        del self._pending[:bufsize]
        return out

    def shutdown(self, how: int) -> None:
        pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._tunnel.remove_listener(self._on_data)
        self._q.put(None)
        self._tunnel.detach(self._tunnel.close_tunnel(self.conn_id), 5.0)

    def getpeername(self) -> Tuple[str, int]:
        return self._peer

    def __enter__(self) -> "BLEthSocket":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
