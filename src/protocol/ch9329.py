"""CH9329 兼容协议编解码"""
from dataclasses import dataclass
from typing import Optional, Sequence
from .models import CommandMeta


@dataclass
class CH9329Frame:
    """CH9329 协议帧"""
    addr: int
    cmd: int
    payload: bytes = b""

    HEADER = b'\x57\xAB'

    @property
    def checksum(self) -> int:
        """8-bit 加和校验"""
        total = 0x57 + 0xAB + self.addr + self.cmd + len(self.payload)
        return (total + sum(self.payload)) & 0xFF

    def to_bytes(self) -> bytes:
        """序列化为字节流"""
        frame = self.HEADER + bytes([self.addr, self.cmd, len(self.payload)]) + self.payload
        return frame + bytes([self.checksum])

    @classmethod
    def from_bytes(cls, data: bytes) -> "CH9329Frame":
        """从字节流反序列化"""
        if len(data) < 6:
            raise ValueError(f"Frame too short: {len(data)} bytes")
        if data[:2] != cls.HEADER:
            raise ValueError(f"Invalid header: {data[:2].hex()}")
        addr = data[2]
        cmd = data[3]
        plen = data[4]
        if len(data) != 5 + plen + 1:
            raise ValueError(f"Length mismatch: expected {5 + plen + 1}, got {len(data)}")
        payload = data[5:5 + plen]
        expected_cs = sum(data[:-1]) & 0xFF
        if data[-1] != expected_cs:
            raise ValueError(f"Checksum mismatch: expected {expected_cs:02X}, got {data[-1]:02X}")
        return cls(addr, cmd, payload)

    def is_response(self) -> bool:
        """判断是否为响应帧"""
        return bool(self.cmd & 0x80)

    def is_error(self) -> bool:
        """判断是否为错误响应"""
        return bool(self.cmd & 0xC0) and not (self.cmd & 0x80)

    def status_code(self) -> Optional[int]:
        """提取状态码（响应帧的第一个 payload 字节）"""
        if self.is_response() and len(self.payload) > 0:
            return self.payload[0]
        return None


# ──────────────────────────────────────────────
# 0x03 Media / ACPI / Apple 功能行
#
# payload = [report_id] + HID 数据字节。位序取自固件 HID 描述符
# （Openterface_KM/APP/usbd_desc.c 的 MediaKeyRepDesc），不是 CH9329
# 原版的 usage code 语义。
# ──────────────────────────────────────────────

REPORT_ACPI = 0x01        # 1 数据字节，Generic Desktop System Control
REPORT_CONSUMER = 0x02    # 3 数据字节，Consumer page
REPORT_APPLE_FN = 0x03    # 1 数据字节，Apple 功能行（新增）


@dataclass(frozen=True)
class KeyBit:
    """0x03 子格式中的单个 HID 位"""
    byte: int     # HID 数据字节下标（0 对应 payload[1]）
    mask: int     # 该字节内的位值
    label: str    # 面板显示名
    usage: str    # HID usage 说明

    @property
    def bit_index(self) -> int:
        return self.mask.bit_length() - 1


@dataclass(frozen=True)
class MediaFormat:
    """0x03 的一个子格式"""
    report_id: int
    name: str
    data_len: int
    bits: tuple[KeyBit, ...]


ACPI_BITS = (
    KeyBit(0, 0x01, "Power", "System Power Down (0x0081)"),
    KeyBit(0, 0x02, "Sleep", "System Sleep (0x0082)"),
    KeyBit(0, 0x04, "Wake", "System Wake Up (0x0083)"),
)

CONSUMER_BITS = (
    # 数据字节 0（label 保持短，完整 usage 见 tooltip）
    KeyBit(0, 0x01, "Vol +", "Volume Increment (0x00E9)"),
    KeyBit(0, 0x02, "Vol -", "Volume Decrement (0x00EA)"),
    KeyBit(0, 0x04, "Mute", "Mute (0x00E2)"),
    KeyBit(0, 0x08, "Play", "Play/Pause (0x00CD)"),
    KeyBit(0, 0x10, "Next", "Scan Next Track (0x00B5)"),
    KeyBit(0, 0x20, "Prev", "Scan Prev Track (0x00B6)"),
    KeyBit(0, 0x40, "Stop", "Stop (0x00B7)"),
    KeyBit(0, 0x80, "Eject", "Eject (0x00B8)"),
    # 数据字节 1
    KeyBit(1, 0x01, "Mail", "AL Email Reader (0x018A)"),
    KeyBit(1, 0x02, "Search", "AC Search (0x0221)"),
    KeyBit(1, 0x04, "Fav", "AC Bookmarks (0x022C)"),
    KeyBit(1, 0x08, "Home", "AC Home (0x0223)"),
    KeyBit(1, 0x10, "Back", "AC Back (0x0224)"),
    KeyBit(1, 0x20, "Fwd", "AC Forward (0x0225)"),
    KeyBit(1, 0x40, "WWW Stop", "AC Stop (0x0226)"),
    KeyBit(1, 0x80, "Refresh", "AC Refresh (0x0227)"),
    # 数据字节 2
    KeyBit(2, 0x01, "Media", "AL Consumer Control (0x0183)"),
    KeyBit(2, 0x02, "Explorer", "AL Local Browser (0x0194)"),
    KeyBit(2, 0x04, "Calc", "AL Calculator (0x0192)"),
    KeyBit(2, 0x08, "Saver", "AL Screen Saver (0x0184)"),
    KeyBit(2, 0x10, "My PC", "AL My Computer (0x01C4)"),
    KeyBit(2, 0x20, "Min", "AC Minimize (0x0206)"),
    KeyBit(2, 0x40, "Record", "Record (0x00B2)"),
    KeyBit(2, 0x80, "Rewind", "Rewind (0x00B4)"),
)

APPLE_FN_BITS = (
    KeyBit(0, 0x01, "F1 亮度 -", "Display Brightness Decrement (0x0070)"),
    KeyBit(0, 0x02, "F2 亮度 +", "Display Brightness Increment (0x006F)"),
    KeyBit(0, 0x04, "F3 调度中心", "AC Desktop Show All Windows (0x029F)"),
    KeyBit(0, 0x08, "F4 启动台", "AC Desktop Show All Applications (0x02A2)"),
)

MEDIA_FORMATS: dict[int, MediaFormat] = {
    f.report_id: f for f in (
        MediaFormat(REPORT_ACPI, "ACPI 电源键", 1, ACPI_BITS),
        MediaFormat(REPORT_CONSUMER, "Media 24-bit", 3, CONSUMER_BITS),
        MediaFormat(REPORT_APPLE_FN, "Apple 功能行", 1, APPLE_FN_BITS),
    )
}


def bits_to_bytes(bits: Sequence[KeyBit], selected: Sequence[KeyBit]) -> bytes:
    """把勾选的位还原成 HID 数据字节"""
    length = max((b.byte for b in bits), default=0) + 1
    out = bytearray(length)
    for s in selected:
        out[s.byte] |= s.mask
    return bytes(out)


def media_payload(report_id: int, data: bytes) -> bytes:
    """组装 0x03 的 payload：[report_id] + 该子格式的数据字节"""
    fmt = MEDIA_FORMATS.get(report_id)
    if fmt is None:
        raise ValueError(f"未知的 report_id: 0x{report_id:02X}")
    if len(data) != fmt.data_len:
        raise ValueError(
            f"{fmt.name} 需要 {fmt.data_len} 个数据字节，收到 {len(data)}"
        )
    return bytes([report_id]) + data


# ──────────────────────────────────────────────
# 命令元数据（供 UI 自动生成面板）
# ──────────────────────────────────────────────

COMMAND_META: dict[int, CommandMeta] = {
    0x01: CommandMeta(
        cmd=0x01,
        name="Get Info",
        payload_desc="无",
        resp_len=8,
        tooltip_rich="""
        <b>0x01 Get Info</b><br>
        读取设备信息（8 字节响应）<br>
        <table>
        <tr><td>Byte 0</td><td>硬件类型：0x01=KVM-GO, 0x02=MiniKVM, 0x03=KeyMod</td></tr>
        <tr><td>Byte 1</td><td>USB 枚举状态：0x01=已连接, 0x00=未连接</td></tr>
        <tr><td>Byte 2</td><td>键盘 LED 位图（CapsLock/NumLock/ScrollLock）</td></tr>
        <tr><td>Byte 3</td><td>固件版本号</td></tr>
        <tr><td>Byte 4-7</td><td>保留</td></tr>
        </table>
        """,
        example_request=bytes.fromhex("57AB00010003"),
        example_response=bytes.fromhex("57AB008108030100050000000094"),
    ),
    0x02: CommandMeta(
        cmd=0x02,
        name="Keyboard",
        payload_desc="8 字节：[modifier][reserved][key1][key2][key3][key4][key5][key6]",
        resp_len=1,
        tooltip_rich="""
        <b>0x02 Keyboard Report</b><br>
        标准键盘 HID 报文（8 字节）<br>
        <table>
        <tr><td>data[0]</td><td>修饰键位图（Ctrl/Shift/Alt/GUI）</td></tr>
        <tr><td>data[1]</td><td>保留（通常 0x00）</td></tr>
        <tr><td>data[2-7]</td><td>最多 6 个键码（0xE0-0xE7 自动折叠到修饰键）</td></tr>
        </table>
        <b>注意</b>：需发送全零报文释放按键
        """,
        example_request=bytes.fromhex("57AB00020800000000000000000C"),
        example_response=bytes.fromhex("57AB0082010085"),
    ),
    0x03: CommandMeta(
        cmd=0x03,
        name="Media/ACPI",
        payload_desc="2 或 4 字节：[report_id][data] — 0x01=ACPI(2B), 0x02=Media(4B), 0x03=Apple 功能行(2B)",
        resp_len=1,
        tooltip_rich="""
        <b>0x03 Media / ACPI Report</b><br>
        payload 首字节是 HID report ID，其后是该子格式的数据字节<br>
        <table>
        <tr><td>ACPI</td><td>[0x01][bitmap]：bit0=Power, bit1=Sleep, bit2=Wake</td></tr>
        <tr><td>Media</td><td>[0x02][b0][b1][b2]：24-bit Consumer 位图</td></tr>
        <tr><td>Apple 功能行</td><td>[0x03][bitmap]：bit0=F1 亮度-, bit1=F2 亮度+, bit2=F3 调度中心, bit3=F4 启动台, bit4-7=0</td></tr>
        </table>
        <b>释放</b>：同一 report_id 配全零数据字节<br>
        <b>坑 1</b>：与上一帧完全相同的帧会被固件静默去重丢弃<br>
        <b>坑 2</b>：即使帧被丢弃（去重或 report_id 非法），固件仍回 status=0x00，
        所以 0x83 成功不代表 HID 报文真的发出去了<br>
        <b>注</b>：ACPI 数据字节按位图转发，CH9329 原版的 0x03（Wake Up）
        在本固件里会点亮 Power+Sleep
        """,
        example_request=bytes.fromhex("57AB00030203010B"),
        example_response=bytes.fromhex("57AB0083010086"),
    ),
    0x04: CommandMeta(
        cmd=0x04,
        name="Abs Mouse",
        payload_desc="≥7 字节：[reserved][buttons][x_lo][x_hi][y_lo][y_hi][wheel]",
        resp_len=1,
        tooltip_rich="""
        <b>0x04 Absolute Mouse</b><br>
        绝对坐标鼠标 / 手写笔<br>
        <table>
        <tr><td>buttons</td><td>位图：bit0=左, bit1=右, bit2=中</td></tr>
        <tr><td>x/y</td><td>16-bit LE 坐标（自动映射到 HID 范围）</td></tr>
        <tr><td>wheel</td><td>滚轮值（有符号）</td></tr>
        </table>
        """,
    ),
    0x05: CommandMeta(
        cmd=0x05,
        name="Rel Mouse",
        payload_desc="≥5 字节：[reserved][buttons][dx][dy][wheel]",
        resp_len=1,
        tooltip_rich="""
        <b>0x05 Relative Mouse</b><br>
        相对坐标鼠标<br>
        <table>
        <tr><td>buttons</td><td>位图：bit0=左, bit1=右, bit2=中</td></tr>
        <tr><td>dx/dy</td><td>相对位移（有符号）</td></tr>
        <tr><td>wheel</td><td>滚轮值（有符号）</td></tr>
        </table>
        """,
    ),
    0x08: CommandMeta(
        cmd=0x08,
        name="Get Param",
        payload_desc="无",
        resp_len=44,
        tooltip_rich="""
        <b>0x08 Get Parameter Configuration</b><br>
        CH9329 兼容配置块（44 字节）<br>
        仅用于兼容旧版软件，固件不动态解析
        """,
    ),
    0x17: CommandMeta(
        cmd=0x17,
        name="SD Switch",
        payload_desc="板级特定",
        resp_len=None,
        tooltip_rich="""
        <b>0x17 SD Switch</b><br>
        Openterface 扩展：SD 卡切换逻辑
        """,
    ),
    0x18: CommandMeta(
        cmd=0x18,
        name="Temperature",
        payload_desc="板级特定",
        resp_len=None,
        tooltip_rich="""
        <b>0x18 Temperature</b><br>
        Openterface 扩展：DS18B20 温度传感器
        """,
    ),
    0x22: CommandMeta(
        cmd=0x22,
        name="BLE Security",
        payload_desc="1 字节子命令：0x01=开配对窗口, 0x02=擦除绑定, 0x03=查询绑定数",
        resp_len=None,
        tooltip_rich="""
        <b>0x22 BLE Security</b><br>
        Openterface 扩展：BLE 配对/绑定管理<br>
        <table>
        <tr><td>0x01</td><td>开启配对窗口（返回剩余秒数 + passkey）</td></tr>
        <tr><td>0x02</td><td>擦除所有绑定（仅 USB 侧允许）</td></tr>
        <tr><td>0x03</td><td>查询绑定数量</td></tr>
        </table>
        """,
    ),
    0x23: CommandMeta(
        cmd=0x23,
        name="BLE Set Name",
        payload_desc="1-20 字节 ASCII 名称",
        resp_len=1,
        tooltip_rich="""
        <b>0x23 BLE Set Name</b><br>
        Openterface 扩展：设置 BLE 设备名<br>
        <b>注意</b>：成功后设备自动重启！<br>
        <table>
        <tr><td>长度</td><td>1-20 字符（超长截断）</td></tr>
        <tr><td>持久化</td><td>写入 Flash，断电不丢失</td></tr>
        </table>
        """,
    ),
    0x26: CommandMeta(
        cmd=0x26,
        name="Set ECM IP",
        payload_desc="子命令+数据：0x00=全部, 0x01=Host侧, 0x02=Target侧, 0x03=重置默认",
        resp_len=1,
        tooltip_rich="""
        <b>0x26 Set ECM IP Configuration</b><br>
        Openterface 扩展：配置 ECM 网络 IP<br>
        立即生效，无需重启<br>
        <table>
        <tr><td>默认 Host IP</td><td>192.168.20.1</td></tr>
        <tr><td>默认 Dev IP</td><td>192.168.20.3</td></tr>
        <tr><td>默认 Subnet</td><td>255.255.255.0</td></tr>
        </table>
        """,
    ),
    0x27: CommandMeta(
        cmd=0x27,
        name="Get ECM IP",
        payload_desc="无",
        resp_len=21,
        tooltip_rich="""
        <b>0x27 Get ECM IP Configuration</b><br>
        Openterface 扩展：读取 ECM 网络 IP 配置（21 字节）<br>
        从 RAM 缓存读取，不访问 Flash<br>
        <table>
        <tr><td>Byte 0</td><td>状态码（0x00=成功）</td></tr>
        <tr><td>Byte 1-4</td><td>Host IP（主机侧）</td></tr>
        <tr><td>Byte 5-8</td><td>Dev IP（设备在主机侧地址）</td></tr>
        <tr><td>Byte 9-12</td><td>子网掩码</td></tr>
        <tr><td>Byte 13-16</td><td>Target Host IP（目标 PC）</td></tr>
        <tr><td>Byte 17-20</td><td>Target Dev IP（设备在目标侧地址）</td></tr>
        </table>
        """,
    ),
    0x30: CommandMeta(
        cmd=0x30,
        name="USB Work Mode",
        payload_desc="子命令：无=读状态, 0x01=写模式, 0x02=清除, 0x03=重启",
        resp_len=12,
        tooltip_rich="""
        <b>0x30 USB Work Mode</b><br>
        Openterface 扩展：USB 工作模式选择<br>
        <table>
        <tr><td>Mode 1</td><td>HID + Host CDC ACM</td></tr>
        <tr><td>Mode 2</td><td>HID + UAC Bridge + Host CDC ACM</td></tr>
        <tr><td>Mode 3</td><td>HID + Target CDC ACM + Host CDC ACM</td></tr>
        <tr><td>Mode 4</td><td>HID + Target CDC ECM + Host CDC ECM</td></tr>
        </table>
        """,
    ),
    0x31: CommandMeta(
        cmd=0x31,
        name="System Reset",
        payload_desc="无=正常复位, 0x00=重置 BLE 名后复位",
        resp_len=1,
        tooltip_rich="""
        <b>0x31 System Reset</b><br>
        Openterface 扩展：系统复位<br>
        <b>注意</b>：设备立即重启，BLE 连接将断开！<br>
        <table>
        <tr><td>无 payload</td><td>正常复位</td></tr>
        <tr><td>0x00</td><td>重置 BLE 名为出厂默认后复位</td></tr>
        </table>
        """,
    ),
}
