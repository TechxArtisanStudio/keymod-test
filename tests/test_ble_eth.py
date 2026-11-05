"""BLE-Eth 协议层与隧道状态机测试

隧道测试用一个固件侧模拟器驱动（按 APP/ble_eth_protocol.c 的语义回 ACK），
这样分片窗口、ACK 丢失重传、乱序处理这些路径无需硬件也能验证。
"""
import asyncio
import pathlib
import socket
import sys
import threading

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

import pytest

from protocol.ble_eth import (
    CMD_CONNECT, CMD_DATA, CMD_DISCONNECT, CMD_INFO, CMD_PING, CMD_NET_PING,
    CMD_CONNECT_RESP, CMD_DATA_RESP, CMD_DATA_PUSH, CMD_DISCONN_RESP, CMD_INFO_RESP,
    CMD_NET_PING_RESP, CMD_PONG,
    FRAG_FIRST, FRAG_MORE, MAX_FRAG_DATA, SAFE_MESSAGE_LEN,
    STATUS_SUCCESS, STATUS_FRAME_ERR, STATUS_CONN_FULL, STATUS_TIMEOUT,
    DataReassembler, FrameParser, ParsedFrame,
    build_connect, build_data_fragmented, build_data_single, build_frame,
    build_net_ping, describe_frame, net_ping_timeout,
    parse_data_ack, parse_info, parse_net_ping, looks_like_data_ack,
    split_messages, status_text,
)
from ble.eth_tunnel import BLEthSocket, BleEthTunnel, TunnelError


class TestFrames:
    def test_connect_frame_matches_firmware_layout(self):
        assert build_connect("192.168.30.2", 22) == bytes.fromhex("57AB001006C0A81E020016B6")

    def test_net_ping_frame(self):
        frame = build_net_ping("192.168.30.2", 4)
        assert frame == bytes.fromhex("57AB002405C0A81E0204B7")

    def test_net_ping_count_limit(self):
        with pytest.raises(ValueError):
            build_net_ping("10.0.0.1", 51)

    def test_net_ping_timeout_covers_pacing(self):
        # 固件每秒 1 个 echo，还要先解析 ARP，超时不能只给 count+1
        assert net_ping_timeout(4) >= 4 + 1 + 8
        assert net_ping_timeout(50) > net_ping_timeout(1)

    def test_ipv4_validation(self):
        with pytest.raises(ValueError):
            build_connect("192.168.30.999", 22)
        with pytest.raises(ValueError):
            build_connect("192.168.30", 22)


class TestFragmentation:
    def test_single_fragment_flags(self):
        frame = build_data_single(1, b"abc")
        assert frame[5:8] == bytes([FRAG_FIRST, 0x00, 0x01])

    def test_fragment_boundaries(self):
        frames = build_data_fragmented(0, b"A" * (MAX_FRAG_DATA * 3))
        assert len(frames) == 3
        assert frames[0][5] == (FRAG_FIRST | FRAG_MORE | 3)
        assert frames[1][5] == (FRAG_MORE | 3)
        assert frames[1][6] == 1
        assert frames[2][5] == 3
        assert frames[2][6] == 2

    def test_too_many_fragments_rejected(self):
        with pytest.raises(ValueError):
            build_data_fragmented(0, b"x" * (MAX_FRAG_DATA * 16))

    def test_messages_capped_below_tcp_mss(self):
        # 固件把一个消息当一个 TCP 段转发，超过 MTU 会被丢弃
        assert SAFE_MESSAGE_LEN < 1460
        chunks = split_messages(b"z" * 3000)
        assert [len(c) for c in chunks] == [1440, 1440, 120]


class TestParser:
    def test_reassembles_frames_split_across_notifications(self):
        raw = b"".join(build_data_fragmented(0, b"Q" * 700))
        parser = FrameParser()
        frames = []
        for i in range(0, len(raw), 37):     # 任意小块，模拟 MTU 切分
            frames.extend(parser.feed(raw[i:i + 37]))
        assert len(frames) == 3
        assert parser.checksum_errors == 0

    def test_resyncs_after_garbage_and_bad_checksum(self):
        parser = FrameParser()
        good = build_connect("10.0.0.1", 22)
        broken = bytearray(good)
        broken[-1] ^= 0xFF
        frames = list(parser.feed(b"\x00\x11" + bytes(broken)))
        frames += parser.feed(good)
        assert parser.checksum_errors == 1
        assert len(frames) == 1 and frames[0].cmd == CMD_CONNECT

    def test_ack_demux_by_payload_shape(self):
        assert looks_like_data_ack(bytes([STATUS_SUCCESS, 0, 1, 2, 3]))
        assert looks_like_data_ack(bytes([STATUS_FRAME_ERR]))
        assert not looks_like_data_ack(bytes([FRAG_FIRST, 0, 0, 0x41]))
        ack = parse_data_ack(bytes([STATUS_SUCCESS, 1, 2, 3, 6]))
        assert (ack.conn_id, ack.seq, ack.expected_seq, ack.rx_window) == (1, 2, 3, 6)
        assert parse_data_ack(bytes([STATUS_SUCCESS])) .seq == 0


class TestReassembler:
    def test_in_order_message(self):
        dr = DataReassembler()
        out = None
        for frame in build_data_fragmented(2, b"hello world"):
            payload = frame[5:-1]
            out = out or dr.feed(payload)
        assert out == (2, b"hello world")

    def test_future_fragment_aborts(self):
        dr = DataReassembler()
        frames = build_data_fragmented(0, b"x" * 600)
        dr.feed(frames[0][5:-1])
        assert dr.feed(frames[2][5:-1]) is None      # 超前一片
        assert dr.dropped == 1

    def test_info_and_net_ping_decoding(self):
        info = parse_info(bytes([1, 2, 0, MAX_FRAG_DATA, 0x1F, 0, 0, 0]))
        assert info.max_frag_payload == MAX_FRAG_DATA
        assert "ICMP ping (0x24)" in info.feature_list
        res = parse_net_ping(bytes([STATUS_TIMEOUT, 4, 0, 0, 0]))
        assert not res.ok and "超时" in status_text(res.status)
        res = parse_net_ping(bytes([STATUS_SUCCESS, 4, 3, 0, 250]))
        assert res.loss_percent == 25 and res.avg_rtt_ms == 250

    def test_describe_frame(self):
        f = ParsedFrame(0, CMD_NET_PING_RESP, bytes([STATUS_SUCCESS, 4, 4, 0, 12]))
        assert "NET_PING_RESP" in describe_frame(f)


# ── 固件侧模拟器 ─────────────────────────────────────────
class FakeClient:
    """只实现隧道用到的 BLEClient 接口"""

    def __init__(self, device):
        self.is_connected = True
        self.device = device
        self.device.host_push = self.push
        self.chunks = []
        self._tunnel = None

    def attach(self, tunnel):
        self._tunnel = tunnel

    async def send_raw(self, data: bytes) -> bool:
        self.chunks.append(bytes(data))
        self.device.on_bytes(bytes(data))
        return True

    def push(self, raw: bytes):
        """设备 → host：按 20 字节分块投递，模拟 notify 切分"""
        for i in range(0, len(raw), 20):
            self._tunnel.feed(raw[i:i + 20])


class FakeFirmware:
    """按 ble_eth_protocol.c 的语义处理 BLE-Eth 命令"""

    def __init__(self, window=3, drop_ack_every=0, features=0x1F):
        self.parser = FrameParser()
        self.reasm = DataReassembler()
        self.window = window
        self.drop_ack_every = drop_ack_every
        self.features = features
        self.rx_stream = bytearray()
        self.ack_count = 0
        self.host_push = None
        self.conn_counter = 0
        self.open_conns = set()
        self.icmp_requests = []

    def send(self, cmd: int, payload: bytes):
        self.host_push(build_frame(0, cmd, payload))

    def on_bytes(self, raw: bytes):
        for frame in self.parser.feed(raw):
            self.handle(frame)

    def handle(self, frame: ParsedFrame):
        cmd, p = frame.cmd, frame.payload
        if cmd == CMD_INFO:
            self.send(CMD_INFO_RESP, bytes([1, 2, 0, MAX_FRAG_DATA, self.features, 0, 0, 0]))
        elif cmd == CMD_PING:
            self.send(CMD_PONG, p)
        elif cmd == CMD_CONNECT:
            conn_id = self.conn_counter
            self.conn_counter += 1
            self.open_conns.add(conn_id)
            self.send(CMD_CONNECT_RESP, bytes([conn_id, STATUS_SUCCESS]))
        elif cmd == CMD_DISCONNECT:
            self.open_conns.discard(p[0])
            self.send(CMD_DISCONN_RESP, bytes([p[0]]))
        elif cmd == CMD_NET_PING:
            self.icmp_requests.append((bytes(p[:4]), p[4]))
            n = p[4] or 4
            self.send(CMD_NET_PING_RESP, bytes([STATUS_SUCCESS, n, n, 0, 15]))
        elif cmd == CMD_DATA:
            self.on_data(p)

    def on_data(self, payload: bytes):
        flags, seq, conn_id = payload[0], payload[1], payload[2]
        result = self.reasm.feed(payload)
        if result:
            self.rx_stream.extend(result[1])
            # 回显（模拟 echo 服务）。注意固件下行用的是 0x91，不是上行的 0x11
            echo = result[1]
            frames = ([build_data_single(conn_id, echo)] if len(echo) <= MAX_FRAG_DATA
                      else build_data_fragmented(conn_id, echo))
            for f in frames:
                self.host_push(build_frame(0, CMD_DATA_PUSH, f[5:-1]))
        # ACK 的 expected_seq 用重装配进度，重复片回 SUCCESS、超前片回 FRAME_ERR
        del flags
        self._ack(conn_id, seq, self.reasm.next_seq)

    def _ack(self, conn_id: int, seq: int, expected: int):
        status = STATUS_FRAME_ERR if seq >= expected else STATUS_SUCCESS
        self.ack_count += 1
        if self.drop_ack_every and self.ack_count % self.drop_ack_every == 0:
            return                      # 模拟 ACK 在空口丢失
        self.send(CMD_DATA_RESP, bytes([status, conn_id, seq, expected, self.window]))


@pytest.fixture
def pair(request):
    kwargs = getattr(request, "param", {}) or {}
    fw = FakeFirmware(**kwargs)
    client = FakeClient(fw)
    tunnel = BleEthTunnel(client, log=lambda m: None)
    client.attach(tunnel)
    return fw, client, tunnel


def run(coro):
    import asyncio
    return asyncio.run(coro)


class TestTunnel:
    def test_get_info(self, pair):
        _, _, tunnel = pair
        info = run(tunnel.get_info())
        assert info.max_connections == 2 and info.features == 0x1F
        assert tunnel.device_info is info

    def test_link_ping_echo(self, pair):
        _, _, tunnel = pair
        assert run(tunnel.link_ping(b"abc")) == b"abc"

    def test_net_ping_result(self, pair):
        fw, _, tunnel = pair
        res = run(tunnel.net_ping("192.168.30.2", 4))
        assert res.ok and res.recv == 4 and res.avg_rtt_ms == 15
        assert fw.icmp_requests[0][1] == 4

    def test_net_ping_busy_guard(self, pair):
        fw, client, tunnel = pair
        # 设备不主动回 0xA4 时，第二次请求必须被拒绝而不是静默排队
        fw.send = lambda cmd, payload: None
        import asyncio

        async def scenario():
            task = asyncio.ensure_future(tunnel.net_ping("10.0.0.1", 1))
            await asyncio.sleep(0.05)
            with pytest.raises(TunnelError):
                await tunnel.net_ping("10.0.0.2", 1)
            task.cancel()
        run(scenario())

    def test_open_send_recv_roundtrip(self, pair):
        fw, _, tunnel = pair
        conn_id = run(tunnel.open_tunnel("192.168.30.2", 22))
        assert conn_id == 0
        payload = bytes(range(256)) * 8          # 2048 字节 → 2 条消息
        run(tunnel.send(conn_id, payload))
        assert bytes(fw.rx_stream) == payload
        got = bytearray()
        while len(got) < len(payload):
            got.extend(run(tunnel.recv(conn_id, timeout=2.0)))
        assert bytes(got) == payload
        run(tunnel.close_tunnel(conn_id))
        assert tunnel.open_connections == []

    @pytest.mark.parametrize("pair", [{"window": 3}, {"drop_ack_every": 3}], indirect=True)
    def test_windowed_send_survives_lost_ack(self, pair):
        fw, _, tunnel = pair
        conn_id = run(tunnel.open_tunnel("10.0.0.9", 22))
        data = b"S" * 700                        # 3 片
        run(tunnel.send(conn_id, data))
        assert bytes(fw.rx_stream) == data
        if fw.drop_ack_every:
            assert tunnel.stats["retransmit"] > 0
            assert fw.window == tunnel.rx_window

    def test_send_fails_loudly_when_device_never_acks(self, pair):
        fw, _, tunnel = pair
        conn_id = run(tunnel.open_tunnel("10.0.0.9", 22))
        fw.send = lambda cmd, payload: None      # 吞掉所有 ACK
        tunnel._ack_timeout = 0.02
        tunnel._ack_retries = 1
        with pytest.raises(TunnelError):
            run(tunnel.send(conn_id, b"T" * 300))

    def test_connect_failure_status_propagates(self, pair):
        fw, _, tunnel = pair
        fw.handle = lambda frame: (
            tunnel.feed(build_frame(0, CMD_CONNECT_RESP, bytes([0, STATUS_CONN_FULL])))
            if frame.cmd == CMD_CONNECT else None
        )
        with pytest.raises(TunnelError) as exc:
            run(tunnel.open_tunnel("10.0.0.9", 22))
        assert "连接槽已满" in str(exc.value)

    def test_abort_wakes_pending_send(self, pair):
        fw, _, tunnel = pair
        conn_id = run(tunnel.open_tunnel("10.0.0.9", 22))
        fw.send = lambda cmd, payload: None
        import asyncio

        async def scenario():
            task = asyncio.ensure_future(tunnel.send(conn_id, b"x" * 300))
            await asyncio.sleep(0.02)
            tunnel.abort("BLE 链路断开")
            with pytest.raises(TunnelError):
                await task
        run(scenario())


class LoopThread(threading.Thread):
    """把事件循环放到后台线程跑，模拟 qasync 里“循环线程 ≠ worker 线程”的分工"""

    def __init__(self):
        super().__init__(daemon=True)
        self.loop = asyncio.new_event_loop()

    def run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def stop(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.join(2)


@pytest.fixture
def loop_pair(pair):
    fw, client, tunnel = pair
    lt = LoopThread()
    lt.start()
    tunnel.bind_loop(lt.loop, lt)
    try:
        yield fw, client, tunnel
    finally:
        tunnel.abort("测试结束")
        lt.stop()


class TestSocketFacade:
    def test_blocking_send_recv_between_threads(self, loop_pair):
        fw, _, tunnel = loop_pair
        sock = BLEthSocket.open(tunnel, "192.168.30.2", 22)
        received = bytearray()

        def reader():
            # 与 paramiko Transport 一致：超时不是错误，只有 EOF/异常才退出
            while True:
                try:
                    chunk = sock.recv(64)
                except socket.timeout:
                    continue
                except Exception:
                    return
                if not chunk:
                    return
                received.extend(chunk)
                if bytes(received) == b"SSH-2.0-test\r\n":
                    return

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        # sendall 从 worker 线程走 submit()，由循环线程真正写出
        sock.sendall(b"SSH-2.0-test\r\n")
        t.join(5)
        assert bytes(received) == b"SSH-2.0-test\r\n"

        sock.settimeout(0.05)
        with pytest.raises(socket.timeout):
            sock.recv(16)
        sock.close()
        assert sock._closed
        assert fw.open_conns == set()

    def test_getpeername_and_close_idempotent(self, loop_pair):
        _, _, tunnel = loop_pair
        sock = BLEthSocket.open(tunnel, "192.168.1.50", 2222)
        assert sock.getpeername() == ("192.168.1.50", 2222)
        sock.close()
        sock.close()

    def test_send_after_close_raises(self, loop_pair):
        _, _, tunnel = loop_pair
        sock = BLEthSocket.open(tunnel, "192.168.1.50", 22)
        sock.close()
        with pytest.raises(OSError):
            sock.send(b"x")

    def test_tunnel_open_failure_surfaces_status(self, loop_pair):
        fw, _, tunnel = loop_pair
        fw.handle = lambda frame: (
            tunnel.feed(build_frame(0, CMD_CONNECT_RESP, bytes([0, STATUS_TIMEOUT])))
            if frame.cmd == CMD_CONNECT else None
        )
        with pytest.raises(TunnelError) as exc:
            BLEthSocket.open(tunnel, "192.168.30.2", 22)
        assert "超时" in str(exc.value)

    def test_data_pushed_before_socket_attaches_is_not_lost(self, loop_pair):
        """固件常在 CONNECT_RESP 之后立刻推送首包（SSH banner 尤其早），
        此时 socket 门面还没注册监听器，不捞出缓冲就会卡在 banner 阶段"""
        fw, _, tunnel = loop_pair
        banner = b"SSH-2.0-OpenSSH_9.9\r\n"
        origin = fw.handle

        def handle(frame):
            origin(frame)
            if frame.cmd == CMD_CONNECT:
                tunnel.feed(build_frame(0, CMD_DATA_PUSH,
                                        build_data_single(0, banner)[5:-1]))

        fw.handle = handle
        sock = BLEthSocket.open(tunnel, "192.168.30.2", 22)
        try:
            assert sock.recv(64) == banner
        finally:
            sock.close()
