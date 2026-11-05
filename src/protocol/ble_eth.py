"""BLE-Eth 协议编解码（固件 APP/include/ble_eth_protocol.h 的 Python 对等实现）

BLE-Eth 与 CH9329 共用 ``57 AB | addr | cmd | len | payload | checksum`` 帧式，
但命令字节、状态码表和分片规则完全不同，因此本模块单独维护一套常量，
不复用 ch9329.py 的 COMMAND_META / 状态码表。
"""
from __future__ import annotations

import struct
from collections import deque
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

FRAME_HEAD1 = 0x57
FRAME_HEAD2 = 0xAB
FRAME_HEAD_LEN = 5
MAX_PAYLOAD_LEN = 249

# ── 命令字节 ──────────────────────────────────────────────
CMD_CONNECT = 0x10
CMD_DATA = 0x11
CMD_DISCONNECT = 0x12
CMD_INFO = 0x1F
CMD_PING = 0x1E          # BLE 链路回环，不经过网络
CMD_SET_DEFAULT = 0x20
CMD_GET_DEFAULT = 0x21
# 0x22/0x23 只是固件 BLE-Eth 分发器的编号，0x23 与 CH9329 的 SET_NAME 同码：
# 短 payload 会被当成设备名写进 flash、改广播名并重启。app 读写 ECM IP
# 一律走 0x26/0x27（CMD_SET/GET_ECM_IP_CONFIG），不要用这两个码探测。
CMD_SET_ECM_IP = 0x22
CMD_GET_ECM_IP = 0x23
CMD_NET_PING = 0x24      # 经 ECM 链路向目标机发真实 ICMP echo

CMD_CONNECT_RESP = 0x90
CMD_DATA_RESP = 0x91     # 与 DATA_PUSH 同码，按 payload 形状区分
CMD_DATA_PUSH = 0x91
CMD_DISCONN_RESP = 0x92
CMD_CONN_CLOSED = 0xD2
CMD_INFO_RESP = 0x9F
CMD_PONG = 0x9E
CMD_SET_DEFAULT_RESP = 0xA0
CMD_GET_DEFAULT_RESP = 0xA1
CMD_SET_ECM_IP_RESP = 0xA2
CMD_GET_ECM_IP_RESP = 0xA3
CMD_NET_PING_RESP = 0xA4
CMD_ERROR = 0xD0

CMD_NAMES: Dict[int, str] = {
    CMD_CONNECT: "CONNECT",
    CMD_DATA: "DATA",
    CMD_DISCONNECT: "DISCONNECT",
    CMD_INFO: "INFO",
    CMD_PING: "PING",
    CMD_SET_DEFAULT: "SET_DEFAULT",
    CMD_GET_DEFAULT: "GET_DEFAULT",
    CMD_SET_ECM_IP: "SET_ECM_IP",
    CMD_GET_ECM_IP: "GET_ECM_IP",
    CMD_NET_PING: "NET_PING",
    CMD_CONNECT_RESP: "CONNECT_RESP",
    CMD_DATA_RESP: "DATA_RESP/DATA_PUSH",
    CMD_DISCONN_RESP: "DISCONN_RESP",
    CMD_CONN_CLOSED: "CONN_CLOSED",
    CMD_INFO_RESP: "INFO_RESP",
    CMD_PONG: "PONG",
    CMD_SET_DEFAULT_RESP: "SET_DEFAULT_RESP",
    CMD_GET_DEFAULT_RESP: "GET_DEFAULT_RESP",
    CMD_SET_ECM_IP_RESP: "SET_ECM_IP_RESP",
    CMD_GET_ECM_IP_RESP: "GET_ECM_IP_RESP",
    CMD_NET_PING_RESP: "NET_PING_RESP",
    CMD_ERROR: "ERROR",
}

# ── BLE-Eth 状态码（与 CH9329 文档不同，0xE9 在 CH9329 侧是 Flash 擦除失败）──
STATUS_SUCCESS = 0x00
STATUS_TIMEOUT = 0xE1
STATUS_REFUSED = 0xE2
STATUS_RESET = 0xE3
STATUS_ABORTED = 0xE4
STATUS_PARAM_ERR = 0xE5
STATUS_FRAME_ERR = 0xE6
STATUS_CONN_FULL = 0xE7
STATUS_NO_ROUTE = 0xE8
STATUS_INTERNAL_ERR = 0xE9
STATUS_LINK_DOWN = 0xEA

BLE_ETH_STATUS_NAMES: Dict[int, str] = {
    STATUS_SUCCESS: "成功",
    STATUS_TIMEOUT: "超时（ARP/SYN/ICMP 未在期限内完成）",
    STATUS_REFUSED: "目标拒绝连接（TCP RST）",
    STATUS_RESET: "连接被复位",
    STATUS_ABORTED: "连接被中止",
    STATUS_PARAM_ERR: "参数错误",
    STATUS_FRAME_ERR: "帧错误（分片序号异常，需重传）",
    STATUS_CONN_FULL: "连接槽已满（固件只有 2 个槽，ping 也占一个）",
    STATUS_NO_ROUTE: "无路由（ECM 链路未就绪或发送被队列拒绝）",
    STATUS_INTERNAL_ERR: "内部错误",
    STATUS_LINK_DOWN: "链路断开",
}


def status_text(status: int) -> str:
    return BLE_ETH_STATUS_NAMES.get(status, f"未知状态 0x{status:02X}")


# ── INFO 能力位 ───────────────────────────────────────────
FEAT_TCP_TUNNEL = 0x01
FEAT_SSH_OPT = 0x02
FEAT_DATA_ACK_META = 0x04
FEAT_DATA_ACK_WINDOW = 0x08
FEAT_ICMP_PING = 0x10

FEATURE_NAMES: Dict[int, str] = {
    FEAT_TCP_TUNNEL: "TCP 隧道",
    FEAT_SSH_OPT: "SSH 优化",
    FEAT_DATA_ACK_META: "分片元数据 ACK",
    FEAT_DATA_ACK_WINDOW: "ACK 接收窗口",
    FEAT_ICMP_PING: "ICMP ping (0x24)",
}

# ── 分片 ─────────────────────────────────────────────────
FRAG_MORE = 0x80
FRAG_FIRST = 0x40
FRAG_COUNT_MASK = 0x0F
FRAG_HEADER_LEN = 3

MAX_FRAG_DATA = MAX_PAYLOAD_LEN - FRAG_HEADER_LEN        # 246
# 固件重装配缓冲区约容纳 6 个满片；超过会被 PARAM_ERR 丢弃
MAX_FRAGS_PER_MESSAGE = 6
MAX_MESSAGE_LEN = MAX_FRAG_DATA * MAX_FRAGS_PER_MESSAGE  # 1476
# 单条消息必须小于 TCP MSS(1460)，否则固件发出的段超过 MTU 会被丢弃
SAFE_MESSAGE_LEN = 1440

MAX_NET_PING_COUNT = 50
DEFAULT_NET_PING_COUNT = 4

# 单个 BLE 写入的分块大小：MTU 协商结果可能小于 250，
# 固件的解析器是流式的，允许一帧被拆成多次写入。
SAFE_BLE_STREAM_CHUNK = 180


def checksum(data: bytes) -> int:
    return sum(data) & 0xFF


def ipv4_to_bytes(ip: str) -> bytes:
    parts = ip.split(".")
    if len(parts) != 4:
        raise ValueError(f"无效的 IPv4 地址: {ip!r}")
    octets = []
    for p in parts:
        if not p.isdigit():
            raise ValueError(f"无效的 IPv4 地址: {ip!r}")
        v = int(p)
        if not 0 <= v <= 255:
            raise ValueError(f"无效的 IPv4 地址: {ip!r}")
        octets.append(v)
    return bytes(octets)


def bytes_to_ipv4(data: bytes) -> str:
    return ".".join(str(b) for b in data[:4])


# ── 帧构造 ───────────────────────────────────────────────
def build_frame(addr: int, cmd: int, payload: bytes = b"") -> bytes:
    if len(payload) > MAX_PAYLOAD_LEN:
        raise ValueError(f"payload 过长: {len(payload)} > {MAX_PAYLOAD_LEN}")
    frame = bytes([FRAME_HEAD1, FRAME_HEAD2, addr & 0xFF, cmd & 0xFF, len(payload)])
    frame += payload
    return frame + bytes([checksum(frame)])


def build_connect(remote_ip: str, remote_port: int) -> bytes:
    if not 1 <= remote_port <= 0xFFFF:
        raise ValueError(f"无效端口: {remote_port}")
    return build_frame(0x00, CMD_CONNECT, ipv4_to_bytes(remote_ip) + struct.pack("!H", remote_port))


def build_disconnect(conn_id: int) -> bytes:
    return build_frame(0x00, CMD_DISCONNECT, bytes([conn_id & 0xFF]))


def build_info() -> bytes:
    return build_frame(0x00, CMD_INFO, b"")


def build_link_ping(data: bytes = b"hello") -> bytes:
    """0x1E — BLE 链路回环（PONG 原样回显 payload），不需要网络"""
    return build_frame(0x00, CMD_PING, data)


def build_net_ping(remote_ip: str, count: int = DEFAULT_NET_PING_COUNT) -> bytes:
    """0x24 — 让固件经 ECM 链路向目标机发真实 ICMP echo

    固件每 1 秒才发一个 echo，且开始前要先解析目标 ARP，
    所以 host 侧超时必须按 count + ARP 重试预算来给，见 net_ping_timeout()。
    """
    if not 0 <= count <= MAX_NET_PING_COUNT:
        raise ValueError(f"ping 次数需在 0..{MAX_NET_PING_COUNT}（0 表示固件默认 4）")
    return build_frame(0x00, CMD_NET_PING, ipv4_to_bytes(remote_ip) + bytes([count & 0xFF]))


# ARP 阶段：4 次重试 × 2 秒；echo 阶段：每片 1 秒；再加 1 秒收尾
NET_PING_ARP_BUDGET_S = 4 * 2 + 2
NET_PING_TRAILER_S = 3


def net_ping_timeout(count: int) -> float:
    """0x24 响应只在全部 echo 结束后发出一次，超时需覆盖整个节奏"""
    if count <= 0:
        count = DEFAULT_NET_PING_COUNT
    return float(count + NET_PING_ARP_BUDGET_S + NET_PING_TRAILER_S)


def build_data_single(conn_id: int, data: bytes) -> Optional[bytes]:
    """不分片：FIRST 置位、MORE 清零、总数 1、seq 0"""
    if len(data) > MAX_FRAG_DATA:
        return None
    payload = bytes([FRAG_FIRST, 0x00, conn_id & 0xFF]) + data
    return build_frame(0x00, CMD_DATA, payload)


def build_data_fragmented(conn_id: int, data: bytes,
                          max_frag: int = MAX_FRAG_DATA) -> List[bytes]:
    if not data:
        return []
    total = (len(data) + max_frag - 1) // max_frag
    if total > FRAG_COUNT_MASK:
        raise ValueError(f"单次消息过多分片: {total} > {FRAG_COUNT_MASK}")
    frames: List[bytes] = []
    for seq in range(total):
        chunk = data[seq * max_frag:(seq + 1) * max_frag]
        flags = total & FRAG_COUNT_MASK
        if seq == 0:
            flags |= FRAG_FIRST
        if seq < total - 1:
            flags |= FRAG_MORE
        frames.append(build_frame(0x00, CMD_DATA, bytes([flags, seq, conn_id & 0xFF]) + chunk))
    return frames


def split_messages(data: bytes, max_len: int = SAFE_MESSAGE_LEN) -> List[bytes]:
    """把字节流切成若干条 BLE-Eth 消息（每条独立分片）

    固件把一个重装配好的消息当作一个 TCP 段转发，所以消息不能超过 MTU 余量。
    """
    if not data:
        return []
    return [data[i:i + max_len] for i in range(0, len(data), max_len)]


# ── 帧解析 ───────────────────────────────────────────────
@dataclass
class ParsedFrame:
    addr: int
    cmd: int
    payload: bytes

    @property
    def name(self) -> str:
        return CMD_NAMES.get(self.cmd, f"0x{self.cmd:02X}")

    def to_bytes(self) -> bytes:
        return build_frame(self.addr, self.cmd, self.payload)


class FrameParser:
    """流式帧解析器

    BLE notify 会按 MTU 切分，一帧可能跨多次回调，因此必须持续 feed，
    不能像 CH9329 那样对单个 notify 直接整体反序列化。
    """

    def __init__(self) -> None:
        self._state = 0
        self._buf = bytearray()
        self._payload_len = 0
        self._checksum = 0
        self.frames: "deque[ParsedFrame]" = deque()
        self.checksum_errors = 0

    def feed(self, data: bytes) -> List[ParsedFrame]:
        for b in data:
            self._process(b)
        out: List[ParsedFrame] = []
        while self.frames:
            out.append(self.frames.popleft())
        return out

    def _process(self, b: int) -> None:
        if self._state == 0:
            if b == FRAME_HEAD1:
                self._buf = bytearray([b])
                self._checksum = b
                self._state = 1
        elif self._state == 1:
            if b == FRAME_HEAD2:
                self._buf.append(b)
                self._checksum += b
                self._state = 2
            elif b == FRAME_HEAD1:
                self._buf = bytearray([b])
                self._checksum = b
            else:
                self._state = 0
        elif self._state in (2, 3):
            self._buf.append(b)
            self._checksum += b
            self._state += 1
        elif self._state == 4:
            self._buf.append(b)
            self._checksum += b
            self._payload_len = b
            if b > MAX_PAYLOAD_LEN:
                self._state = 0
            else:
                self._state = 6 if b == 0 else 5
        elif self._state == 5:
            self._buf.append(b)
            self._checksum += b
            if len(self._buf) >= FRAME_HEAD_LEN + self._payload_len:
                self._state = 6
        else:  # 6: checksum
            expected = self._checksum & 0xFF
            if b == expected:
                self.frames.append(ParsedFrame(
                    addr=self._buf[2],
                    cmd=self._buf[3],
                    payload=bytes(self._buf[5:5 + self._payload_len]),
                ))
            else:
                self.checksum_errors += 1
            self._state = 0


class DataReassembler:
    """把 DATA 分片重装配成完整消息（固件 g_reassembly 的对等实现）

    只支持单条消息在装配中——固件也只有一个缓冲区。
    乱序（seq 大于期望值）会丢弃当前消息，因为固件同样会 abort。
    """

    def __init__(self) -> None:
        self._active = False
        self._conn_id = 0
        self._total = 0
        self._next_seq = 0
        self._buf = bytearray()
        self.dropped = 0

    def reset(self) -> None:
        self._active = False
        self._buf = bytearray()
        self._next_seq = 0

    @property
    def next_seq(self) -> int:
        """下一条期望的分片序号，也是固件元数据 ACK 里的 expected_seq"""
        return self._next_seq

    def feed(self, payload: bytes) -> Optional[Tuple[int, bytes]]:
        if len(payload) < FRAG_HEADER_LEN:
            return None
        flags, seq, conn_id = payload[0], payload[1], payload[2]
        chunk = payload[FRAG_HEADER_LEN:]
        total = flags & FRAG_COUNT_MASK or 1

        if flags & FRAG_FIRST:
            self._active = True
            self._conn_id = conn_id
            self._total = total
            self._next_seq = 0
            self._buf = bytearray()

        if not self._active:
            self.dropped += 1
            return None

        if seq < self._next_seq:
            # ACK 丢失导致的重复片：丢弃数据但保留装配状态，让调用方补 ACK
            self.dropped += 1
            return None
        if seq != self._next_seq:
            # 超前片：固件会整条作废重装配，这里保持一致
            self.dropped += 1
            self._active = False
            return None

        self._buf.extend(chunk)
        self._next_seq += 1

        if flags & FRAG_MORE:
            return None

        self._active = False
        return self._conn_id, bytes(self._buf)


# ── 响应解码 ─────────────────────────────────────────────
@dataclass
class DeviceInfo:
    version: int
    max_connections: int
    max_frag_payload: int
    features: int

    @property
    def feature_list(self) -> List[str]:
        return [name for bit, name in FEATURE_NAMES.items() if self.features & bit]

    def __str__(self) -> str:
        return (f"proto v{self.version} | max_conn={self.max_connections} "
                f"| max_frag_payload={self.max_frag_payload} "
                f"| features=0x{self.features:02X} [{', '.join(self.feature_list) or '无'}]")


def parse_info(payload: bytes) -> Optional[DeviceInfo]:
    if len(payload) < 8:
        return None
    return DeviceInfo(
        version=payload[0],
        max_connections=payload[1],
        max_frag_payload=(payload[2] << 8) | payload[3],
        features=payload[4],
    )


@dataclass
class NetPingResult:
    status: int
    sent: int
    recv: int
    avg_rtt_ms: int

    @property
    def ok(self) -> bool:
        return self.status == STATUS_SUCCESS and self.recv > 0

    @property
    def loss_percent(self) -> float:
        if self.sent == 0:
            return 100.0
        return (self.sent - self.recv) * 100.0 / self.sent

    @property
    def hint(self) -> str:
        """失败时把 sent/recv 翻译成方向：ARP 没通 ≠ 目标机不理 ICMP"""
        if self.ok:
            return ""
        if self.sent == 0:
            return ("固件 ARP 没解析到目标机（一个 echo 都没发出去）——"
                    "目标机多半在休眠/唤醒中、网卡 down 或还没拿到 IP")
        if self.recv == 0:
            return (f"ARP 已解析但 {self.sent} 个 echo 全无应答——"
                    "目标机防火墙拦了 ICMP 或已掉线")
        return f"丢包 {self.loss_percent:.0f}%"

    def __str__(self) -> str:
        if self.status != STATUS_SUCCESS:
            return f"✗ {status_text(self.status)}（已发 {self.sent}，应答 {self.recv}）"
        return (f"✓ {self.recv}/{self.sent} 应答 | 丢包 {self.loss_percent:.0f}%"
                f" | 平均 RTT {self.avg_rtt_ms} ms")


def parse_net_ping(payload: bytes) -> Optional[NetPingResult]:
    """0xA4 payload = [status][sent][recv][rtt_hi][rtt_lo]"""
    if len(payload) < 5:
        return None
    return NetPingResult(
        status=payload[0],
        sent=payload[1],
        recv=payload[2],
        avg_rtt_ms=(payload[3] << 8) | payload[4],
    )


def parse_connect_resp(payload: bytes) -> Optional[Tuple[int, int]]:
    """0x90 payload = [conn_id][status]"""
    if len(payload) < 2:
        return None
    return payload[0], payload[1]


@dataclass
class DataAck:
    status: int
    conn_id: int
    seq: int
    expected_seq: int
    rx_window: Optional[int]


def parse_data_ack(payload: bytes) -> Optional[DataAck]:
    """DATA ACK 三种长度：[status] / [status,conn,seq,expected] / +[rx_window]

    0x91 同时用于 DATA_RESP(ACK) 和 DATA_PUSH(远端数据)，靠 payload 形状区分：
    ACK 首字节是 0x00 或 0xE*，数据分片首字节是分片标志（C0/80/40/0x 等）。
    """
    if not payload or not looks_like_data_ack(payload):
        return None
    status = payload[0]
    if len(payload) < 4:
        return DataAck(status, 0, 0, 0, None)
    rx_window = max(1, min(payload[4], 15)) if len(payload) >= 5 else None
    return DataAck(status, payload[1], payload[2], payload[3], rx_window)


def looks_like_data_ack(payload: bytes) -> bool:
    if not payload:
        return False
    status = payload[0]
    return status == STATUS_SUCCESS or (status & 0xF0) == 0xE0


def describe_frame(frame: ParsedFrame) -> str:
    """把一帧渲染成一行可读文本，用于面板日志"""
    cmd = frame.cmd
    p = frame.payload
    if cmd in (CMD_DATA, CMD_DATA_RESP, CMD_DATA_PUSH) and len(p) >= FRAG_HEADER_LEN:
        flags = p[0]
        total = flags & FRAG_COUNT_MASK or 1
        return (f"{frame.name} conn={p[2]} seq={p[1]}/{total} "
                f"first={1 if flags & FRAG_FIRST else 0} more={1 if flags & FRAG_MORE else 0} "
                f"data={len(p) - FRAG_HEADER_LEN}B")
    if cmd == CMD_CONNECT_RESP:
        parsed = parse_connect_resp(p)
        if parsed:
            return f"CONNECT_RESP conn={parsed[0]} {status_text(parsed[1])}"
    if cmd == CMD_NET_PING_RESP:
        res = parse_net_ping(p)
        if res:
            return f"NET_PING_RESP {res}"
    if cmd == CMD_INFO_RESP:
        info = parse_info(p)
        if info:
            return f"INFO_RESP {info}"
    if cmd in (CMD_DISCONN_RESP, CMD_CONN_CLOSED) and p:
        return f"{frame.name} conn={p[0]}"
    if cmd == CMD_DATA_RESP:
        ack = parse_data_ack(p)
        if ack:
            extra = f" window={ack.rx_window}" if ack.rx_window else ""
            return (f"DATA_ACK conn={ack.conn_id} seq={ack.seq} "
                    f"expected={ack.expected_seq}{extra} {status_text(ack.status)}")
    if cmd == CMD_ERROR:
        return "ERROR 0xD0 — 设备拒绝了该命令（多为固件不支持或 payload 形状不匹配）"
    head = p[:8].hex(" ").upper()
    return f"{frame.name} len={len(p)}{(' ' + head) if head else ''}"
