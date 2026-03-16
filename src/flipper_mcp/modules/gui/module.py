"""Flipper Zero GUI module — screen capture and input injection."""

from __future__ import annotations

import base64
import io
import json
from typing import Any, List, Optional, Sequence

from mcp.types import Tool, TextContent, ImageContent

from ..base_module import FlipperModule

# InputKey values (from gui.proto)
_INPUT_KEYS = {
    "up": 0,
    "down": 1,
    "right": 2,
    "left": 3,
    "ok": 4,
    "back": 5,
}

# InputType values (from gui.proto)
_INPUT_TYPES = {
    "press": 0,
    "release": 1,
    "short": 2,
    "long": 3,
    "repeat": 4,
}

# Flipper screen: 128×64, SSD1306 format
_SCREEN_WIDTH = 128
_SCREEN_HEIGHT = 64
_FRAME_BYTES = _SCREEN_WIDTH * _SCREEN_HEIGHT // 8  # 1024
_PAGES = _SCREEN_HEIGHT // 8  # 8

# Precompute: byte value → 8 pixel luminances (0 or 255), LSB first (= top of page first)
_BYTE_TO_PIXELS = [
    bytes(255 if (b >> bit) & 1 else 0 for bit in range(8))
    for b in range(256)
]


def _unpack_frame(data: bytes) -> bytearray:
    """Unpack SSD1306 frame bytes to row-major flat pixel buffer (0 or 255)."""
    buf = bytearray(_SCREEN_WIDTH * _SCREEN_HEIGHT)
    for page in range(_PAGES):
        for col in range(_SCREEN_WIDTH):
            bits = _BYTE_TO_PIXELS[data[page * _SCREEN_WIDTH + col]]
            for bit in range(8):
                buf[(page * 8 + bit) * _SCREEN_WIDTH + col] = bits[bit]
    return buf


def _decode_screen_ascii(data: bytes) -> str:
    """
    Decode SSD1306 1bpp frame to ASCII art.

    SSD1306 layout:
    - 8 pages, each page = 8 rows × 128 columns
    - data[page * 128 + col] = 8 vertical pixels in column `col` of page
    - Bit 0 (LSB) = top pixel of the 8-row band, Bit 7 (MSB) = bottom
    """
    if len(data) < _FRAME_BYTES:
        return f"<invalid frame: {len(data)} bytes, expected {_FRAME_BYTES}>"

    pixels = _unpack_frame(data)
    lines = []
    for row in range(_SCREEN_HEIGHT):
        start = row * _SCREEN_WIDTH
        lines.append("".join("█" if pixels[start + col] else " " for col in range(_SCREEN_WIDTH)))
    return "\n".join(lines)


def _decode_screen_png_b64(data: bytes) -> Optional[str]:
    """
    Decode SSD1306 frame to PNG and return as base64 string.
    Returns None if Pillow is not available.
    """
    if len(data) < _FRAME_BYTES:
        return None
    try:
        from PIL import Image  # type: ignore

        pixels = _unpack_frame(data)
        img = Image.frombytes("L", (_SCREEN_WIDTH, _SCREEN_HEIGHT), bytes(pixels))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return None


class GUIModule(FlipperModule):
    """
    GUI module: screen capture and input injection.

    Provides tools to capture the Flipper Zero display and send
    key events via the protobuf gui_* RPC commands.
    """

    @property
    def name(self) -> str:
        return "gui"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def description(self) -> str:
        return "Screen capture and input injection for Flipper Zero display"

    def get_tools(self) -> List[Tool]:
        return [
            Tool(
                name="flipper_gui_screenshot",
                description=(
                    "Capture a screenshot of the Flipper Zero display (128×64 monochrome). "
                    "Returns ASCII art representation and, if Pillow is installed, a base64 PNG. "
                    "Use this to verify what is shown on screen after launching an app."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "format": {
                            "type": "string",
                            "description": "Output format: 'ascii' (default) or 'png' (base64, requires Pillow).",
                            "enum": ["ascii", "png"],
                            "default": "ascii",
                        }
                    },
                    "required": [],
                },
            ),
            Tool(
                name="flipper_gui_input",
                description=(
                    "Send a key event to the Flipper Zero GUI. "
                    "Key: up/down/left/right/ok/back. "
                    "Type: short (default), long, press, release."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "key": {
                            "type": "string",
                            "description": "Key to press: up, down, left, right, ok, back",
                            "enum": ["up", "down", "left", "right", "ok", "back"],
                        },
                        "type": {
                            "type": "string",
                            "description": "Event type: short (default), long, press, release, repeat",
                            "enum": ["short", "long", "press", "release", "repeat"],
                            "default": "short",
                        },
                    },
                    "required": ["key"],
                },
            ),
        ]

    async def handle_tool_call(self, tool_name: str, arguments: Any) -> Sequence[TextContent | ImageContent]:
        args = arguments or {}

        if tool_name == "flipper_gui_screenshot":
            return await self._screenshot(args)
        if tool_name == "flipper_gui_input":
            return await self._send_input(args)

        return [TextContent(type="text", text=f"Unknown gui tool: {tool_name}")]

    # ------------------------------------------------------------------

    async def _screenshot(self, args: dict) -> Sequence[TextContent | ImageContent]:
        fmt = (args.get("format") or "ascii").lower()

        raw = await self.flipper.gui.capture_screen()
        if raw is None:
            return [TextContent(type="text", text=json.dumps({
                "error": "Failed to capture screen. Ensure Flipper is connected and not in an incompatible state."
            }))]

        if fmt == "png":
            b64 = _decode_screen_png_b64(raw)
            if b64:
                return [ImageContent(
                    type="image",
                    data=b64,
                    mimeType="image/png",
                )]
            return [
                TextContent(type="text", text=json.dumps({"error": "Pillow not available; falling back to ascii"})),
                TextContent(type="text", text=f"Flipper screen (128×64):\n```\n{_decode_screen_ascii(raw)}\n```"),
            ]

        return [TextContent(
            type="text",
            text=f"Flipper screen (128×64):\n```\n{_decode_screen_ascii(raw)}\n```",
        )]

    async def _send_input(self, args: dict) -> Sequence[TextContent]:
        key_name = (args.get("key") or "").lower().strip()
        type_name = (args.get("type") or "short").lower().strip()

        key_val = _INPUT_KEYS.get(key_name)
        type_val = _INPUT_TYPES.get(type_name)

        if key_val is None:
            return [TextContent(type="text", text=json.dumps({
                "error": f"Unknown key '{key_name}'. Use: {list(_INPUT_KEYS)}"
            }))]
        if type_val is None:
            return [TextContent(type="text", text=json.dumps({
                "error": f"Unknown type '{type_name}'. Use: {list(_INPUT_TYPES)}"
            }))]

        # ViewDispatcher requires PRESS before SHORT/LONG/REPEAT ("input complementarity").
        # Without a preceding PRESS, non-PRESS/RELEASE events are silently discarded.
        # Automatically inject PRESS → <type> → RELEASE for short/long/repeat.
        if type_name in ("short", "long", "repeat"):
            await self.flipper.gui.send_input(key_val, _INPUT_TYPES["press"])
            ok = await self.flipper.gui.send_input(key_val, type_val)
            await self.flipper.gui.send_input(key_val, _INPUT_TYPES["release"])
        else:
            ok = await self.flipper.gui.send_input(key_val, type_val)

        if ok:
            return [TextContent(type="text", text=json.dumps({"status": "sent", "key": key_name, "type": type_name}))]
        return [TextContent(type="text", text=json.dumps({"status": "failed", "key": key_name, "type": type_name}))]
