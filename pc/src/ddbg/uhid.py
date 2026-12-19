"""USB HID (UHID) virtual keyboard/touch/mouse/nav controller over scrcpy control socket.

Using Linux `/dev/uhid` via scrcpy-server's `TYPE_UHID_CREATE` / `TYPE_UHID_INPUT`
injects real kernel-level virtual input devices directly into Android's InputReader.
Benefits over `adb shell input`:
  - Works on Xiaomi/Redmi HyperOS without requiring `INJECT_EVENTS` / "USB 调试（安全设置）"
  - Sub-5ms latency with real-time pointer down/move/up, mouse wheel, and multi-key hold
"""

from __future__ import annotations

import asyncio
import struct

# scrcpy ControlMessage IDs (verified for scrcpy 2.4+ through 5.0.1)
TYPE_UHID_CREATE = 12
TYPE_UHID_INPUT = 13
TYPE_UHID_DESTROY = 14
TYPE_START_APP = 16

UHID_ID_KEYBOARD = 1
UHID_ID_PEN = 2
UHID_ID_MOUSE = 3
UHID_ID_NAV = 4

# Standard 8-byte USB HID Boot Keyboard descriptor: [modifiers, reserved, key1..key6]
HID_KEYBOARD_DESC = bytes([
    0x05, 0x01,  # Usage Page (Generic Desktop)
    0x09, 0x06,  # Usage (Keyboard)
    0xA1, 0x01,  # Collection (Application)
    0x05, 0x07,  #   Usage Page (Keyboard/Keypad)
    0x19, 0xE0,  #   Usage Minimum (Left Control)
    0x29, 0xE7,  #   Usage Maximum (Right GUI)
    0x15, 0x00,  #   Logical Minimum (0)
    0x25, 0x01,  #   Logical Maximum (1)
    0x75, 0x01,  #   Report Size (1)
    0x95, 0x08,  #   Report Count (8)
    0x81, 0x02,  #   Input (Data, Var, Abs)
    0x95, 0x01,  #   Report Count (1)
    0x75, 0x08,  #   Report Size (8)
    0x81, 0x01,  #   Input (Const)
    0x95, 0x06,  #   Report Count (6)
    0x75, 0x08,  #   Report Size (8)
    0x15, 0x00,  #   Logical Minimum (0)
    0x25, 0x65,  #   Logical Maximum (101)
    0x05, 0x07,  #   Usage Page (Keyboard/Keypad)
    0x19, 0x00,  #   Usage Minimum (0)
    0x29, 0x65,  #   Usage Maximum (101)
    0x81, 0x00,  #   Input (Data, Array)
    0xC0,        # End Collection
])

# Absolute Direct Stylus/Touchscreen descriptor (5 bytes: <BHH -> [tip|barrel|inrange], x, y)
# Android maps Usage(Pen)/Usage(Stylus) to TouchInputMapper (mode=DIRECT, DeviceType=TOUCH_SCREEN)
# with X/Y 0..32767 scaled directly to the active display orientation.
HID_PEN_DESC = bytes([
    0x05, 0x0D,        # Usage Page (Digitizers)
    0x09, 0x02,        # Usage (Pen)
    0xA1, 0x01,        # Collection (Application)
    0x09, 0x20,        #   Usage (Stylus)
    0xA1, 0x00,        #   Collection (Physical)
    0x09, 0x42,        #     Usage (Tip Switch)    -> bit 0 (0x01)
    0x09, 0x44,        #     Usage (Barrel Switch) -> bit 1 (0x02)
    0x09, 0x32,        #     Usage (In Range)      -> bit 2 (0x04)
    0x15, 0x00,        #     Logical Minimum (0)
    0x25, 0x01,        #     Logical Maximum (1)
    0x75, 0x01,        #     Report Size (1)
    0x95, 0x03,        #     Report Count (3)
    0x81, 0x02,        #     Input (Data, Var, Abs)
    0x95, 0x05,        #     Report Count (5)
    0x81, 0x03,        #     Input (Const, Var, Abs)
    0x05, 0x01,        #     Usage Page (Generic Desktop)
    0x09, 0x30,        #     Usage (X)
    0x09, 0x31,        #     Usage (Y)
    0x15, 0x00,        #     Logical Minimum (0)
    0x26, 0xFF, 0x7F,  #     Logical Maximum (32767)
    0x75, 0x10,        #     Report Size (16)
    0x95, 0x02,        #     Report Count (2)
    0x81, 0x02,        #     Input (Data, Var, Abs)
    0xC0,              #   End Collection
    0xC0,              # End Collection
])

# Relative Mouse + Scroll Wheel descriptor (4 bytes: <Bbbb -> buttons, dx, dy, wheel)
HID_MOUSE_DESC = bytes([
    0x05, 0x01,  # Usage Page (Generic Desktop)
    0x09, 0x02,  # Usage (Mouse)
    0xA1, 0x01,  # Collection (Application)
    0x09, 0x01,  #   Usage (Pointer)
    0xA1, 0x00,  #   Collection (Physical)
    0x05, 0x09,  #     Usage Page (Button)
    0x19, 0x01,  #     Usage Minimum (1)
    0x29, 0x05,  #     Usage Maximum (5)
    0x15, 0x00,  #     Logical Minimum (0)
    0x25, 0x01,  #     Logical Maximum (1)
    0x95, 0x05,  #     Report Count (5)
    0x75, 0x01,  #     Report Size (1)
    0x81, 0x02,  #     Input (Data, Var, Abs)
    0x95, 0x01,  #     Report Count (1)
    0x75, 0x03,  #     Report Size (3)
    0x81, 0x01,  #     Input (Const)
    0x05, 0x01,  #     Usage Page (Generic Desktop)
    0x09, 0x30,  #     Usage (X)
    0x09, 0x31,  #     Usage (Y)
    0x09, 0x38,  #     Usage (Wheel)
    0x15, 0x81,  #     Logical Minimum (-127)
    0x25, 0x7F,  #     Logical Maximum (127)
    0x75, 0x08,  #     Report Size (8)
    0x95, 0x03,  #     Report Count (3)
    0x81, 0x06,  #     Input (Data, Var, Rel)
    0xC0,
    0xC0,
])

# Consumer Control descriptor (2 bytes: <H -> 16-bit Consumer Usage, e.g. AC Home / AC Back)
HID_CONSUMER_DESC = bytes([
    0x05, 0x0C,        # Usage Page (Consumer)
    0x09, 0x01,        # Usage (Consumer Control)
    0xA1, 0x01,        # Collection (Application)
    0x15, 0x00,        #   Logical Minimum (0)
    0x26, 0xFF, 0x03,  #   Logical Maximum (0x03FF)
    0x19, 0x00,        #   Usage Minimum (0)
    0x2A, 0xFF, 0x03,  #   Usage Maximum (0x03FF)
    0x75, 0x10,        #   Report Size (16)
    0x95, 0x01,        #   Report Count (1)
    0x81, 0x00,        #   Input (Data, Array)
    0xC0,
])

CONSUMER_AC_HOME = 0x0223
CONSUMER_AC_BACK = 0x0224

# Browser KeyboardEvent.code -> USB HID Modifier bitmask
MODIFIER_CODE_TO_BIT: dict[str, int] = {
    "ControlLeft": 0x01,
    "ShiftLeft": 0x02,
    "AltLeft": 0x04,
    "MetaLeft": 0x08,
    "ControlRight": 0x10,
    "ShiftRight": 0x20,
    "AltRight": 0x40,
    "MetaRight": 0x80,
}

# Browser KeyboardEvent.code -> USB HID Usage ID (Page 0x07)
DOM_CODE_TO_HID: dict[str, int] = {
    **{f"Key{chr(ord('A') + i)}": 0x04 + i for i in range(26)},
    "Digit1": 0x1E,
    "Digit2": 0x1F,
    "Digit3": 0x20,
    "Digit4": 0x21,
    "Digit5": 0x22,
    "Digit6": 0x23,
    "Digit7": 0x24,
    "Digit8": 0x25,
    "Digit9": 0x26,
    "Digit0": 0x27,
    "Enter": 0x28,
    "NumpadEnter": 0x28,
    "Escape": 0x29,
    "Backspace": 0x2A,
    "Tab": 0x2B,
    "Space": 0x2C,
    "Minus": 0x2D,
    "Equal": 0x2E,
    "BracketLeft": 0x2F,
    "BracketRight": 0x30,
    "Backslash": 0x31,
    "Semicolon": 0x33,
    "Quote": 0x34,
    "Backquote": 0x35,
    "Comma": 0x36,
    "Period": 0x37,
    "Slash": 0x38,
    "CapsLock": 0x39,
    **{f"F{i}": 0x39 + i for i in range(1, 13)},
    "PrintScreen": 0x46,
    "ScrollLock": 0x47,
    "Pause": 0x48,
    "Insert": 0x49,
    "Home": 0x4A,
    "PageUp": 0x4B,
    "Delete": 0x4C,
    "End": 0x4D,
    "PageDown": 0x4E,
    "ArrowRight": 0x4F,
    "ArrowLeft": 0x50,
    "ArrowDown": 0x51,
    "ArrowUp": 0x52,
    "NumpadDivide": 0x54,
    "NumpadMultiply": 0x55,
    "NumpadSubtract": 0x56,
    "NumpadAdd": 0x57,
    "Numpad1": 0x59,
    "Numpad2": 0x5A,
    "Numpad3": 0x5B,
    "Numpad4": 0x5C,
    "Numpad5": 0x5D,
    "Numpad6": 0x5E,
    "Numpad7": 0x5F,
    "Numpad8": 0x60,
    "Numpad9": 0x61,
    "Numpad0": 0x62,
    "NumpadDecimal": 0x63,
}

# ASCII character -> (modifier_mask, hid_usage_id) for US QWERTY layout
_ASCII_TO_HID: dict[str, tuple[int, int]] = {
    **{chr(ord("a") + i): (0x00, 0x04 + i) for i in range(26)},
    **{chr(ord("A") + i): (0x02, 0x04 + i) for i in range(26)},
    "1": (0x00, 0x1E), "!": (0x02, 0x1E),
    "2": (0x00, 0x1F), "@": (0x02, 0x1F),
    "3": (0x00, 0x20), "#": (0x02, 0x20),
    "4": (0x00, 0x21), "$": (0x02, 0x21),
    "5": (0x00, 0x22), "%": (0x02, 0x22),
    "6": (0x00, 0x23), "^": (0x02, 0x23),
    "7": (0x00, 0x24), "&": (0x02, 0x24),
    "8": (0x00, 0x25), "*": (0x02, 0x25),
    "9": (0x00, 0x26), "(": (0x02, 0x26),
    "0": (0x00, 0x27), ")": (0x02, 0x27),
    "\n": (0x00, 0x28),
    "\t": (0x00, 0x2B),
    " ": (0x00, 0x2C),
    "-": (0x00, 0x2D), "_": (0x02, 0x2D),
    "=": (0x00, 0x2E), "+": (0x02, 0x2E),
    "[": (0x00, 0x2F), "{": (0x02, 0x2F),
    "]": (0x00, 0x30), "}": (0x02, 0x30),
    "\\": (0x00, 0x31), "|": (0x02, 0x31),
    ";": (0x00, 0x33), ":": (0x02, 0x33),
    "'": (0x00, 0x34), '"': (0x02, 0x34),
    "`": (0x00, 0x35), "~": (0x02, 0x35),
    ",": (0x00, 0x36), "<": (0x02, 0x36),
    ".": (0x00, 0x37), ">": (0x02, 0x37),
    "/": (0x00, 0x38), "?": (0x02, 0x38),
}

# Shortcut names used by toolbar buttons / WS `key` commands
SHORTCUT_TO_HID_KEY: dict[str, int] = {
    "enter": 0x28,
    "esc": 0x29,
    "escape": 0x29,
    "backspace": 0x2A,
    "tab": 0x2B,
    "space": 0x2C,
    "right": 0x4F,
    "left": 0x50,
    "down": 0x51,
    "up": 0x52,
}


def build_uhid_create(dev_id: int, vid: int, pid: int, name: str, descriptor: bytes) -> bytes:
    """Serialize scrcpy `TYPE_UHID_CREATE` control message."""
    name_bytes = name.encode("utf-8")[:127]
    return (
        struct.pack(">BHHHB", TYPE_UHID_CREATE, dev_id, vid, pid, len(name_bytes))
        + name_bytes
        + struct.pack(">H", len(descriptor))
        + descriptor
    )


def build_uhid_input(dev_id: int, report: bytes) -> bytes:
    """Serialize scrcpy `TYPE_UHID_INPUT` control message."""
    return struct.pack(">BHH", TYPE_UHID_INPUT, dev_id, len(report)) + report


def build_uhid_destroy(dev_id: int) -> bytes:
    """Serialize scrcpy `TYPE_UHID_DESTROY` control message."""
    return struct.pack(">BH", TYPE_UHID_DESTROY, dev_id)


def build_start_app(package: str) -> bytes:
    """Serialize scrcpy `TYPE_START_APP` control message (1B type + 1B len + UTF-8 name)."""
    pkg = package.strip()
    if not pkg:
        raise ValueError("Package name must not be empty")
    raw = pkg.encode("utf-8")[:255]
    return struct.pack(">BB", TYPE_START_APP, len(raw)) + raw


def _norm_to_hid_abs(val: float) -> int:
    clamped = max(0.0, min(1.0, float(val)))
    return int(round(clamped * 32767))


def transform_pointer_coords(nx: float, ny: float, rotation: int) -> tuple[float, float]:
    """Map visible-screen normalized coords (nx, ny) to unrotated panel HID coords.

    Android maps a UHID stylus (InputDeviceOrientation=Rotation0) into unrotated
    physical panel space and then rotates by Surface rotation:
      0 (0°):       s = (u_x, u_y)         -> inv: (nx, ny)
      1 (90° CCW):  s = (u_y, 1 - u_x)     -> inv: (1 - ny, nx)
      2 (180°):     s = (1 - u_x, 1 - u_y) -> inv: (1 - nx, 1 - ny)
      3 (270° CCW): s = (1 - u_y, u_x)     -> inv: (ny, 1 - nx)
    """
    x = max(0.0, min(1.0, float(nx)))
    y = max(0.0, min(1.0, float(ny)))
    rot = int(rotation) % 4
    if rot == 1:
        return (1.0 - y, x)
    if rot == 2:
        return (1.0 - x, 1.0 - y)
    if rot == 3:
        return (y, 1.0 - x)
    return (x, y)


class ScrcpyUhidController:
    """Async controller writing UHID reports to an open scrcpy-server control socket."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._lock = asyncio.Lock()
        self._modifiers: int = 0
        self._pressed_keys: list[int] = []
        self._last_xy: tuple[int, int] = (0, 0)
        self._rotation: int = 0
        self._closed = False
        self._created = False
        self._drain_task: asyncio.Task[None] | None = None

    @property
    def is_open(self) -> bool:
        return self._created and not self._closed and not self._writer.is_closing()

    def set_rotation(self, rotation: int) -> None:
        self._rotation = int(rotation) % 4

    async def setup(self) -> None:
        """Create virtual keyboard, absolute pen/touch, relative mouse, and nav devices."""
        async with self._lock:
            if self._created or self._closed:
                return
            self._writer.write(build_uhid_create(UHID_ID_KEYBOARD, 0x18D1, 0x4EE1, "ddbg-kbd", HID_KEYBOARD_DESC))
            self._writer.write(build_uhid_create(UHID_ID_PEN, 0x18D1, 0x4EE2, "ddbg-touch", HID_PEN_DESC))
            self._writer.write(build_uhid_create(UHID_ID_MOUSE, 0x18D1, 0x4EE3, "ddbg-mouse", HID_MOUSE_DESC))
            self._writer.write(build_uhid_create(UHID_ID_NAV, 0x18D1, 0x4EE4, "ddbg-nav", HID_CONSUMER_DESC))
            await self._writer.drain()
            self._created = True
            self._drain_task = asyncio.create_task(self._drain_device_messages())

    async def _drain_device_messages(self) -> None:
        """Continuously discard server->client control messages so TCP window never stalls."""
        try:
            while not self._closed:
                chunk = await self._reader.read(4096)
                if not chunk:
                    break
        except (asyncio.CancelledError, OSError):
            pass

    async def _send_raw(self, payload: bytes, *, flush: bool = True) -> None:
        if self._closed or self._writer.is_closing():
            raise RuntimeError("UHID control channel is closed")
        self._writer.write(payload)
        if flush:
            await self._writer.drain()
        else:
            transport = getattr(self._writer, "transport", None)
            if transport is not None and transport.get_write_buffer_size() > 4096:
                await self._writer.drain()

    async def _send_kbd_state_unlocked(self) -> None:
        keys = self._pressed_keys[:6]
        keys_padded = keys + [0] * (6 - len(keys))
        report = bytes([self._modifiers, 0, *keys_padded])
        await self._send_raw(build_uhid_input(UHID_ID_KEYBOARD, report))

    def _to_hid_xy(self, nx: float, ny: float) -> tuple[int, int]:
        hx, hy = transform_pointer_coords(nx, ny, self._rotation)
        return _norm_to_hid_abs(hx), _norm_to_hid_abs(hy)

    async def pointer_down(self, nx: float, ny: float, button: int = 0) -> None:
        """Press virtual stylus/touch at normalized (0..1, 0..1).

        button=0: left click (InRange | Tip = 0x05)
        button=2: right click / context menu at exact (x, y) via pure Stylus Barrel (InRange | Barrel = 0x06, Tip=0)
        button=1: middle click via virtual mouse BTN_MIDDLE after positioning cursor
        """
        x, y = self._to_hid_xy(nx, ny)
        async with self._lock:
            self._last_xy = (x, y)
            if button == 2:
                # Pure Barrel Switch (Tip=0): emits clean ACTION_BUTTON_PRESS at (x, y) without a left tap
                await self._send_raw(build_uhid_input(UHID_ID_PEN, struct.pack("<BHH", 0x06, x, y)), flush=False)
                return
            if button == 1:
                self._writer.write(build_uhid_input(UHID_ID_PEN, struct.pack("<BHH", 0x04, x, y)))
                self._writer.write(build_uhid_input(UHID_ID_MOUSE, struct.pack("<Bbbb", 0x04, 0, 0, 0)))
                await self._writer.drain()
                await asyncio.sleep(0.025)
                await self._send_raw(build_uhid_input(UHID_ID_MOUSE, struct.pack("<Bbbb", 0x00, 0, 0, 0)), flush=False)
                return
            # InRange (0x04) | TipSwitch (0x01) = 0x05
            await self._send_raw(build_uhid_input(UHID_ID_PEN, struct.pack("<BHH", 0x05, x, y)), flush=False)

    async def pointer_move(self, nx: float, ny: float, pressed: bool = True, button: int = 0) -> None:
        """Move virtual stylus/touch to normalized (0..1, 0..1)."""
        x, y = self._to_hid_xy(nx, ny)
        if not pressed:
            flags = 0x04
        elif button == 2:
            flags = 0x06
        else:
            flags = 0x05
        async with self._lock:
            self._last_xy = (x, y)
            await self._send_raw(build_uhid_input(UHID_ID_PEN, struct.pack("<BHH", flags, x, y)), flush=False)

    async def pointer_up(self, nx: float, ny: float) -> None:
        """Release virtual stylus/touch at normalized (0..1, 0..1)."""
        x, y = self._to_hid_xy(nx, ny)
        async with self._lock:
            self._last_xy = (x, y)
            # Lift tip while staying in-range (cursor stays right where released!)
            await self._send_raw(build_uhid_input(UHID_ID_PEN, struct.pack("<BHH", 0x04, x, y)), flush=False)

    async def pointer_leave(self) -> None:
        """Leave stylus hover range cleanly when PC cursor exits the video surface."""
        async with self._lock:
            if not self.is_open:
                return
            x, y = self._last_xy
            await self._send_raw(build_uhid_input(UHID_ID_PEN, struct.pack("<BHH", 0x00, x, y)), flush=False)

    async def tap(self, nx: float, ny: float) -> None:
        await self.pointer_down(nx, ny, button=0)
        await asyncio.sleep(0.035)
        await self.pointer_up(nx, ny)

    async def swipe(
        self,
        nx1: float,
        ny1: float,
        nx2: float,
        ny2: float,
        duration_ms: int = 180,
    ) -> None:
        dur = max(40, min(int(duration_ms), 2500))
        steps = max(4, min(30, dur // 16))
        dt = (dur / 1000.0) / steps
        await self.pointer_down(nx1, ny1, button=0)
        for i in range(1, steps + 1):
            t = i / steps
            await asyncio.sleep(dt)
            await self.pointer_move(nx1 + (nx2 - nx1) * t, ny1 + (ny2 - ny1) * t, pressed=True)
        await self.pointer_up(nx2, ny2)

    async def scroll(self, dy: int) -> None:
        """Send mouse wheel scroll step (+up / -down)."""
        step = max(-127, min(127, int(dy)))
        if step == 0:
            return
        async with self._lock:
            await self._send_raw(build_uhid_input(UHID_ID_MOUSE, struct.pack("<Bbbb", 0, 0, 0, step)))

    async def key_down(self, code: str) -> bool:
        """Press a keyboard key by browser KeyboardEvent.code (supports hold & modifiers)."""
        mod = MODIFIER_CODE_TO_BIT.get(code)
        hid = DOM_CODE_TO_HID.get(code)
        if mod is None and hid is None:
            return False
        async with self._lock:
            if mod is not None:
                self._modifiers |= mod
            elif hid is not None:
                if hid not in self._pressed_keys:
                    if len(self._pressed_keys) >= 6:
                        self._pressed_keys.pop(0)
                    self._pressed_keys.append(hid)
            await self._send_kbd_state_unlocked()
        return True

    async def key_up(self, code: str) -> bool:
        """Release a keyboard key by browser KeyboardEvent.code."""
        mod = MODIFIER_CODE_TO_BIT.get(code)
        hid = DOM_CODE_TO_HID.get(code)
        if mod is None and hid is None:
            return False
        async with self._lock:
            if mod is not None:
                self._modifiers &= ~mod
            elif hid is not None and hid in self._pressed_keys:
                self._pressed_keys.remove(hid)
            await self._send_kbd_state_unlocked()
        return True

    async def release_all_keys(self) -> None:
        """Release all held keyboard keys and pointer contact (called on window blur)."""
        async with self._lock:
            self._modifiers = 0
            self._pressed_keys.clear()
            if self.is_open:
                self._writer.write(build_uhid_input(UHID_ID_KEYBOARD, bytes(8)))
                x, y = self._last_xy
                self._writer.write(build_uhid_input(UHID_ID_PEN, struct.pack("<BHH", 0x00, x, y)))
                await self._writer.drain()

    async def nav_key(self, name: str) -> bool:
        """Trigger toolbar navigation or common shortcut key via UHID."""
        key = name.strip().lower()
        async with self._lock:
            if key == "back":
                await self._send_raw(build_uhid_input(UHID_ID_NAV, struct.pack("<H", CONSUMER_AC_BACK)))
                await asyncio.sleep(0.025)
                await self._send_raw(build_uhid_input(UHID_ID_NAV, struct.pack("<H", 0)))
                return True
            if key == "home":
                await self._send_raw(build_uhid_input(UHID_ID_NAV, struct.pack("<H", CONSUMER_AC_HOME)))
                await asyncio.sleep(0.025)
                await self._send_raw(build_uhid_input(UHID_ID_NAV, struct.pack("<H", 0)))
                return True
            if key == "recents":
                # Android Overview/Recents via Meta+Tab
                await self._send_raw(build_uhid_input(UHID_ID_KEYBOARD, bytes([0x08, 0, 0x2B, 0, 0, 0, 0, 0])))
                await asyncio.sleep(0.03)
                await self._send_raw(build_uhid_input(UHID_ID_KEYBOARD, bytes(8)))
                return True
            hid = SHORTCUT_TO_HID_KEY.get(key)
            if hid is not None:
                await self._send_raw(build_uhid_input(UHID_ID_KEYBOARD, bytes([0, 0, hid, 0, 0, 0, 0, 0])))
                await asyncio.sleep(0.025)
                await self._send_raw(build_uhid_input(UHID_ID_KEYBOARD, bytes(8)))
                return True
        return False

    async def type_text(self, text: str) -> None:
        """Type an ASCII string character-by-character via the UHID keyboard."""
        async with self._lock:
            for ch in text:
                mapped = _ASCII_TO_HID.get(ch)
                if not mapped:
                    continue
                mod, hid = mapped
                await self._send_raw(build_uhid_input(UHID_ID_KEYBOARD, bytes([mod, 0, hid, 0, 0, 0, 0, 0])))
                await asyncio.sleep(0.012)
                await self._send_raw(build_uhid_input(UHID_ID_KEYBOARD, bytes(8)))
                await asyncio.sleep(0.012)

    async def start_app(self, package: str) -> None:
        """Launch or bring an Android package onto the active scrcpy display."""
        payload = build_start_app(package)
        async with self._lock:
            await self._send_raw(payload)

    async def close(self) -> None:
        """Cleanly destroy virtual UHID devices and close control socket."""
        async with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._created and not self._writer.is_closing():
                try:
                    self._writer.write(build_uhid_input(UHID_ID_KEYBOARD, bytes(8)))
                    self._writer.write(build_uhid_input(UHID_ID_PEN, struct.pack("<BHH", 0, 0, 0)))
                    for dev_id in (UHID_ID_KEYBOARD, UHID_ID_PEN, UHID_ID_MOUSE, UHID_ID_NAV):
                        self._writer.write(build_uhid_destroy(dev_id))
                    await asyncio.wait_for(self._writer.drain(), timeout=1.0)
                except Exception:
                    pass
            if self._drain_task is not None:
                self._drain_task.cancel()
            try:
                self._writer.close()
                await asyncio.wait_for(self._writer.wait_closed(), timeout=1.0)
            except Exception:
                pass
