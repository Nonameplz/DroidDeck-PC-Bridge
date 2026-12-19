import asyncio
import struct

import pytest

from ddbg.remote import (
    FRAME_H264_CONFIG,
    FRAME_H264_DELTA,
    FRAME_H264_KEY,
    StreamMeta,
    parse_scrcpy_stream,
)


def _make_reader(data: bytes) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    reader.feed_eof()
    return reader


def test_parse_scrcpy_v5_stream_with_rotation() -> None:
    sps = b"\x00\x00\x00\x01\x67\x64\x00\x20"
    idr = b"\x00\x00\x00\x01\x65\x88\x84"
    delta = b"\x00\x00\x00\x01\x41\x9a"

    raw = bytearray()
    raw += b"h264"
    # Initial session packet: MSB=1, width=1280, height=576
    raw += struct.pack(">III", 0x8000_0000, 1280, 576)
    # Config packet: bit 62
    raw += struct.pack(">QI", 1 << 62, len(sps)) + sps
    # Keyframe packet: bit 61 + pts
    raw += struct.pack(">QI", (1 << 61) | 12345, len(idr)) + idr
    # Delta packet: pts only
    raw += struct.pack(">QI", 23456, len(delta)) + delta
    # Dynamic rotation session packet: width=576, height=1280
    raw += struct.pack(">III", 0x8000_0000, 576, 1280)
    raw += struct.pack(">QI", 1 << 62, len(sps)) + sps

    async def _collect():
        out = []
        try:
            async for item in parse_scrcpy_stream(_make_reader(bytes(raw)), "5.0.1"):
                out.append(item)
        except asyncio.IncompleteReadError:
            pass
        return out

    items = asyncio.run(_collect())
    assert len(items) == 6
    assert isinstance(items[0], StreamMeta)
    assert (items[0].width, items[0].height, items[0].scrcpy_version) == (1280, 576, "5.0.1")
    assert items[1] == bytes((FRAME_H264_CONFIG,)) + sps
    assert items[2] == bytes((FRAME_H264_KEY,)) + idr
    assert items[3] == bytes((FRAME_H264_DELTA,)) + delta
    assert isinstance(items[4], StreamMeta)
    assert (items[4].width, items[4].height) == (576, 1280)
    assert items[5] == bytes((FRAME_H264_CONFIG,)) + sps


def test_parse_scrcpy_legacy_v3_stream() -> None:
    sps = b"\x00\x00\x00\x01\x67\x42\xe0\x1e"
    idr = b"\x00\x00\x00\x01\x65\x01\x02"
    delta = b"\x00\x00\x00\x01\x41\x03"

    raw = bytearray()
    raw += struct.pack(">III", int.from_bytes(b"h264", "big"), 720, 1280)
    raw += struct.pack(">QI", 1 << 63, len(sps)) + sps
    raw += struct.pack(">QI", (1 << 62) | 100, len(idr)) + idr
    raw += struct.pack(">QI", 200, len(delta)) + delta

    async def _collect():
        out = []
        try:
            async for item in parse_scrcpy_stream(_make_reader(bytes(raw)), "3.1"):
                out.append(item)
        except asyncio.IncompleteReadError:
            pass
        return out

    items = asyncio.run(_collect())
    assert len(items) == 4
    assert isinstance(items[0], StreamMeta)
    assert (items[0].width, items[0].height, items[0].scrcpy_version) == (720, 1280, "3.1")
    assert items[1] == bytes((FRAME_H264_CONFIG,)) + sps
    assert items[2] == bytes((FRAME_H264_KEY,)) + idr
    assert items[3] == bytes((FRAME_H264_DELTA,)) + delta


def test_parse_scrcpy_rejects_bad_codec_and_desync() -> None:
    async def _bad_codec():
        async for _ in parse_scrcpy_stream(_make_reader(b"h265"), "5.0.1"):
            pass

    with pytest.raises(RuntimeError, match="Unexpected scrcpy codec"):
        asyncio.run(_bad_codec())

    bad_pkt = b"h264" + struct.pack(">III", 0x8000_0000, 1280, 720) + struct.pack(">QI", 0, 99_999_999)

    async def _bad_size():
        async for _ in parse_scrcpy_stream(_make_reader(bad_pkt), "5.0.1"):
            pass

    with pytest.raises(RuntimeError, match="desync"):
        asyncio.run(_bad_size())


class _DummyWriter:
    def __init__(self) -> None:
        self.buf = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        self.buf.extend(data)

    async def drain(self) -> None:
        return

    def is_closing(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return


def test_uhid_controller_lifecycle_and_reports() -> None:
    from ddbg.uhid import (
        CONSUMER_AC_BACK,
        CONSUMER_AC_HOME,
        TYPE_UHID_CREATE,
        TYPE_UHID_DESTROY,
        TYPE_UHID_INPUT,
        UHID_ID_KEYBOARD,
        UHID_ID_MOUSE,
        UHID_ID_NAV,
        UHID_ID_PEN,
        ScrcpyUhidController,
        build_uhid_input,
    )

    async def _run() -> bytes:
        reader = asyncio.StreamReader()
        reader.feed_eof()
        writer = _DummyWriter()
        ctrl = ScrcpyUhidController(reader, writer)  # type: ignore[arg-type]
        await ctrl.setup()
        assert ctrl.is_open
        # Pointer down/move/up + right-click context menu + wheel
        await ctrl.pointer_down(0.5, 0.25, button=0)
        await ctrl.pointer_move(0.75, 0.5, pressed=True)
        await ctrl.pointer_up(0.75, 0.5)
        await ctrl.pointer_down(0.5, 0.25, button=2)
        await ctrl.pointer_up(0.5, 0.25)
        await ctrl.scroll(3)
        # Multi-key hold (ShiftLeft + KeyA) and release
        assert await ctrl.key_down("ShiftLeft") is True
        assert await ctrl.key_down("KeyA") is True
        assert await ctrl.key_up("KeyA") is True
        assert await ctrl.key_up("ShiftLeft") is True
        # Nav keys + ASCII typing
        assert await ctrl.nav_key("back") is True
        assert await ctrl.nav_key("home") is True
        await ctrl.type_text("A!")
        await ctrl.close()
        assert not ctrl.is_open
        return bytes(writer.buf)

    sent = asyncio.run(_run())
    # Verify UHID_CREATE for all 4 virtual devices
    assert struct.pack(">BH", TYPE_UHID_CREATE, UHID_ID_KEYBOARD) in sent
    assert struct.pack(">BH", TYPE_UHID_CREATE, UHID_ID_PEN) in sent
    assert struct.pack(">BH", TYPE_UHID_CREATE, UHID_ID_MOUSE) in sent
    assert struct.pack(">BH", TYPE_UHID_CREATE, UHID_ID_NAV) in sent
    # Verify pointer down (InRange|Tip = 0x05, x=16384, y=8192) and pure right-click (InRange|Barrel = 0x06, no Tip 0x07)
    assert build_uhid_input(UHID_ID_PEN, struct.pack("<BHH", 0x05, 16384, 8192)) in sent
    assert build_uhid_input(UHID_ID_PEN, struct.pack("<BHH", 0x06, 16384, 8192)) in sent
    assert build_uhid_input(UHID_ID_PEN, struct.pack("<BHH", 0x07, 16384, 8192)) not in sent
    # Verify mouse wheel scroll +3
    assert build_uhid_input(UHID_ID_MOUSE, struct.pack("<Bbbb", 0, 0, 0, 3)) in sent
    # Verify ShiftLeft (0x02) + KeyA (0x04) report
    assert build_uhid_input(UHID_ID_KEYBOARD, bytes([0x02, 0, 0x04, 0, 0, 0, 0, 0])) in sent
    # Verify Consumer AC Back / Home reports
    assert build_uhid_input(UHID_ID_NAV, struct.pack("<H", CONSUMER_AC_BACK)) in sent
    assert build_uhid_input(UHID_ID_NAV, struct.pack("<H", CONSUMER_AC_HOME)) in sent
    # Verify clean UHID_DESTROY for all 4 devices
    for dev_id in (UHID_ID_KEYBOARD, UHID_ID_PEN, UHID_ID_MOUSE, UHID_ID_NAV):
        assert struct.pack(">BH", TYPE_UHID_DESTROY, dev_id) in sent


def test_check_input_permission_detects_hyperos_block(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess
    from ddbg import adb as adb_mod

    monkeypatch.setattr(
        adb_mod,
        "_run_adb",
        lambda *a, **kw: subprocess.CompletedProcess(
            ["adb"], 255, stdout="", stderr="java.lang.SecurityException: ... INJECT_EVENTS permission"
        ),
    )
    ok, msg = adb_mod.check_input_permission("adb", "dev1")
    assert ok is False
    assert msg is not None and "USB 调试（安全设置）" in msg

    monkeypatch.setattr(
        adb_mod,
        "_run_adb",
        lambda *a, **kw: subprocess.CompletedProcess(["adb"], 0, stdout="", stderr=""),
    )
    ok2, msg2 = adb_mod.check_input_permission("adb", "dev1")
    assert ok2 is True
    assert msg2 is None


def test_pointer_rotation_transform_and_display_rotation_parser() -> None:
    from ddbg.adb import parse_display_rotation
    from ddbg.uhid import transform_pointer_coords

    sample = "Viewport INTERNAL: displayId=0, port=131, orientation=1, logicalFrame=[0, 0, 2400, 1080]"
    assert parse_display_rotation(sample) == 1
    assert parse_display_rotation("mCurrentOrientation=3") == 3
    assert parse_display_rotation("unknown") == 0

    # Rotation 0: identity
    assert transform_pointer_coords(0.2, 0.8, 0) == pytest.approx((0.2, 0.8))
    # Rotation 1 (90 CCW): inv is (1 - ny, nx)
    assert transform_pointer_coords(0.1, 0.8, 1) == pytest.approx((0.2, 0.1))
    # Rotation 2 (180): inv is (1 - nx, 1 - ny)
    assert transform_pointer_coords(0.2, 0.7, 2) == pytest.approx((0.8, 0.3))
    # Rotation 3 (270 CCW): inv is (ny, 1 - nx)
    assert transform_pointer_coords(0.1, 0.8, 3) == pytest.approx((0.8, 0.9))


def test_virtual_display_args_and_start_app_message() -> None:
    from ddbg.remote import build_scrcpy_server_args, normalize_virtual_display_spec
    from ddbg.uhid import TYPE_START_APP, ScrcpyUhidController, build_start_app

    assert normalize_virtual_display_spec("1280x720") == "1280x720/160"
    assert normalize_virtual_display_spec("1600x900") == "1600x900/200"
    assert normalize_virtual_display_spec("1920x1080") == "1920x1080/240"
    assert normalize_virtual_display_spec("1281x721/180") == "1280x720/180"
    assert normalize_virtual_display_spec("invalid") == "1280x720/160"

    v_args = build_scrcpy_server_args(
        "5.0.1",
        0x1234,
        display_mode="virtual",
        virtual_display="1920x1080",
        max_fps=60,
        bit_rate=8_000_000,
    )
    assert "new_display=1920x1080/240" in v_args
    assert "vd_destroy_content=false" in v_args
    assert "max_size=" not in v_args
    assert "send_stream_meta=true" in v_args
    assert "cleanup=false" in v_args

    m_args = build_scrcpy_server_args("3.1", 0x1234, display_mode="mirror", max_size=1280)
    assert "new_display=" not in m_args
    assert "max_size=1280" in m_args
    assert "send_codec_meta=true" in m_args

    msg = build_start_app("com.droiddeck.launcher")
    assert msg[:2] == bytes([TYPE_START_APP, len("com.droiddeck.launcher")])
    assert msg[2:] == b"com.droiddeck.launcher"

    async def _run_start_app() -> bytes:
        reader = asyncio.StreamReader()
        reader.feed_eof()
        writer = _DummyWriter()
        ctrl = ScrcpyUhidController(reader, writer)  # type: ignore[arg-type]
        await ctrl.setup()
        await ctrl.start_app("com.droiddeck.launcher")
        await ctrl.close()
        return bytes(writer.buf)

    sent = asyncio.run(_run_start_app())
    assert msg in sent
