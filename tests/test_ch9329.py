"""CH9329 协议层测试"""
import pytest
from src.protocol.ch9329 import (
    CH9329Frame, COMMAND_META, MEDIA_FORMATS, ACPI_BITS, CONSUMER_BITS,
    APPLE_FN_BITS, REPORT_ACPI, REPORT_APPLE_FN, REPORT_CONSUMER,
    bits_to_bytes, media_payload,
)


class TestCH9329Frame:
    """CH9329 帧编解码测试"""

    def test_checksum_calculation(self):
        """测试校验和计算"""
        frame = CH9329Frame(addr=0x00, cmd=0x01, payload=b"")
        # 0x57 + 0xAB + 0x00 + 0x01 + 0x00 = 0x103 → 0x03
        assert frame.checksum == 0x03

    def test_to_bytes_empty_payload(self):
        """测试序列化（无 payload）"""
        frame = CH9329Frame(addr=0x00, cmd=0x01, payload=b"")
        data = frame.to_bytes()
        assert data == bytes.fromhex("57AB00010003")

    def test_to_bytes_with_payload(self):
        """测试序列化（有 payload）"""
        frame = CH9329Frame(addr=0x00, cmd=0x02, payload=bytes(8))
        data = frame.to_bytes()
        # 0x57 + 0xAB + 0x00 + 0x02 + 0x08 + 8*0x00 = 0x112 → 0x12? 实际是 0x0C
        # Sum: 0x57+0xAB+0x00+0x02+0x08+8*0x00 = 0x112 → 0x12? No
        # Let's recalculate: 0x57 + 0xAB + 0x00 + 0x02 + 0x08 = 0x10C? No
        # 0x57=87, 0xAB=171, 0x00=0, 0x02=2, 0x08=8, 8*0=0
        # 87+171+0+2+8 = 268 = 0x10C → 0x0C
        expected = bytes.fromhex("57AB00020800000000000000000C")
        assert data == expected

    def test_from_bytes_empty_payload(self):
        """测试反序列化（无 payload）"""
        data = bytes.fromhex("57AB00010003")
        frame = CH9329Frame.from_bytes(data)
        assert frame.addr == 0x00
        assert frame.cmd == 0x01
        assert frame.payload == b""

    def test_from_bytes_with_payload(self):
        """测试反序列化（有 payload）"""
        data = bytes.fromhex("57AB00020800000000000000000C")
        frame = CH9329Frame.from_bytes(data)
        assert frame.addr == 0x00
        assert frame.cmd == 0x02
        assert len(frame.payload) == 8

    def test_round_trip(self):
        """测试序列化-反序列化往返"""
        original = CH9329Frame(addr=0x00, cmd=0x03, payload=bytes([0x01, 0x02]))
        data = original.to_bytes()
        restored = CH9329Frame.from_bytes(data)
        assert restored.addr == original.addr
        assert restored.cmd == original.cmd
        assert restored.payload == original.payload

    def test_invalid_header(self):
        """测试无效 header"""
        data = bytes.fromhex("57AC00010003")  # 第二个字节错误
        with pytest.raises(ValueError, match="Invalid header"):
            CH9329Frame.from_bytes(data)

    def test_invalid_checksum(self):
        """测试无效校验和"""
        data = bytes.fromhex("57AB00010004")  # 校验和错误
        with pytest.raises(ValueError, match="Checksum mismatch"):
            CH9329Frame.from_bytes(data)

    def test_frame_too_short(self):
        """测试帧太短"""
        data = bytes.fromhex("57AB00")
        with pytest.raises(ValueError, match="Frame too short"):
            CH9329Frame.from_bytes(data)

    def test_is_response(self):
        """测试响应帧判断"""
        req = CH9329Frame(addr=0x00, cmd=0x01)
        resp = CH9329Frame(addr=0x00, cmd=0x81)
        assert not req.is_response()
        assert resp.is_response()

    def test_status_code(self):
        """测试状态码提取"""
        frame = CH9329Frame(addr=0x00, cmd=0x81, payload=bytes([0x00]))
        assert frame.status_code() == 0x00


class TestCommandMeta:
    """命令元数据测试"""

    def test_all_commands_have_meta(self):
        """测试所有命令都有元数据"""
        expected_cmds = [0x01, 0x02, 0x03, 0x04, 0x05, 0x08, 0x17, 0x18, 0x22, 0x23, 0x26, 0x27, 0x30, 0x31]
        for cmd in expected_cmds:
            assert cmd in COMMAND_META, f"命令 0x{cmd:02X} 缺少元数据"

    def test_meta_fields(self):
        """测试元数据字段完整性"""
        for cmd, meta in COMMAND_META.items():
            assert meta.cmd == cmd
            assert meta.name, f"命令 0x{cmd:02X} 缺少名称"
            assert meta.tooltip_rich, f"命令 0x{cmd:02X} 缺少 tooltip"

    def test_example_requests_parseable(self):
        """测试示例请求可解析"""
        for cmd, meta in COMMAND_META.items():
            if meta.example_request:
                frame = CH9329Frame.from_bytes(meta.example_request)
                assert frame.cmd == cmd


class TestMediaKeys:
    """0x03 三种子格式测试（位序取自固件 MediaKeyRepDesc）"""

    def test_apple_fn_payload(self):
        """Apple 功能行：report_id 0x03 + 1 个数据字节"""
        assert media_payload(REPORT_APPLE_FN, b"\x01") == bytes.fromhex("0301")
        assert media_payload(REPORT_APPLE_FN, b"\x00") == bytes.fromhex("0300")

    def test_apple_fn_bits_match_usage_table(self):
        """F1-F4 的位序与协议文档一致"""
        expected = {
            "F1": 0x01,   # Display Brightness Decrement (0x0070)
            "F2": 0x02,   # Display Brightness Increment (0x006F)
            "F3": 0x04,   # AC Desktop Show All Windows (0x029F)
            "F4": 0x08,   # AC Desktop Show All Applications (0x02A2)
        }
        for bit in APPLE_FN_BITS:
            label = bit.label.split()[0]
            assert expected[label] == bit.mask
            assert bit.byte == 0
        assert len(APPLE_FN_BITS) == 4

    def test_apple_fn_full_frame(self):
        """F1 按下帧与手算校验和一致"""
        frame = CH9329Frame(
            addr=0x00, cmd=0x03,
            payload=media_payload(REPORT_APPLE_FN, b"\x01"),
        )
        assert frame.to_bytes() == bytes.fromhex("57AB00030203010B")

    def test_bits_to_bytes_spans_multiple_bytes(self):
        """Media 子格式的 24 位映射到 3 个数据字节"""
        def by_label(label: str) -> object:
            return next(b for b in CONSUMER_BITS if b.label == label)

        vol_up, mute = by_label("Vol +"), by_label("Mute")
        refresh, calculator = by_label("Refresh"), by_label("Calc")
        assert bits_to_bytes(CONSUMER_BITS, [vol_up, mute]) == b"\x05\x00\x00"
        assert bits_to_bytes(CONSUMER_BITS, [refresh, calculator]) == b"\x00\x80\x04"
        assert bits_to_bytes(CONSUMER_BITS, []) == b"\x00\x00\x00"

    def test_acpi_release_is_zero_byte(self):
        """释放帧 = 同一 report_id + 全零数据字节"""
        frame = CH9329Frame(
            addr=0x00, cmd=0x03,
            payload=media_payload(REPORT_ACPI, b"\x00"),
        )
        assert frame.to_bytes() == bytes.fromhex("57AB000302010008")

    def test_format_data_lengths(self):
        """ACPI/Apple 行 2 字节 payload，Media 4 字节"""
        assert MEDIA_FORMATS[REPORT_ACPI].data_len == 1
        assert MEDIA_FORMATS[REPORT_APPLE_FN].data_len == 1
        assert MEDIA_FORMATS[REPORT_CONSUMER].data_len == 3

    def test_wrong_data_length_rejected(self):
        """长度不符时拒绝构造，避免发出固件会静默丢弃的帧"""
        with pytest.raises(ValueError, match="需要 1 个数据字节"):
            media_payload(REPORT_APPLE_FN, b"\x01\x02")
        with pytest.raises(ValueError, match="需要 3 个数据字节"):
            media_payload(REPORT_CONSUMER, b"\x01")

    def test_unknown_report_id_rejected(self):
        """固件只接受 report_id 0x01/0x02/0x03"""
        with pytest.raises(ValueError, match="未知的 report_id"):
            media_payload(0x00, b"\x00")

    def test_bit_index_property(self):
        """KeyBit.bit_index 由 mask 推导，供 UI 排布列"""
        assert [b.bit_index for b in ACPI_BITS] == [0, 1, 2]
        assert CONSUMER_BITS[7].bit_index == 7
        assert CONSUMER_BITS[8].bit_index == 0
