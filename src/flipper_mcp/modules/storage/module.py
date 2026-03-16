"""Flipper Zero storage module — file system operations."""

from __future__ import annotations

import json
import os
from typing import Any, List, Sequence

from mcp.types import Tool, TextContent

from ..base_module import FlipperModule


class StorageModule(FlipperModule):
    """
    File system operations on Flipper Zero SD card.

    Provides tools to upload local files to Flipper, list directories,
    and create directories via protobuf RPC storage commands.
    """

    @property
    def name(self) -> str:
        return "storage"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def description(self) -> str:
        return "Upload files and manage directories on Flipper Zero SD card"

    def requires_sd_card(self) -> bool:
        return True

    def get_tools(self) -> List[Tool]:
        return [
            Tool(
                name="flipper_storage_upload",
                description=(
                    "Upload a local file to the Flipper Zero SD card. "
                    "Reads the file from the host machine and writes it to the specified "
                    "remote path (e.g. /ext/apps/Tools/co2_app.fap). "
                    "Supports binary files (.fap, .bin) and text files."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "local_path": {
                            "type": "string",
                            "description": "Absolute path to the local file on this machine.",
                        },
                        "remote_path": {
                            "type": "string",
                            "description": "Destination path on Flipper (e.g. /ext/apps/Tools/co2_app.fap).",
                        },
                    },
                    "required": ["local_path", "remote_path"],
                },
            ),
            Tool(
                name="flipper_storage_list",
                description="List files and directories at a path on the Flipper Zero SD card.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Directory path on Flipper (e.g. /ext/apps/Tools).",
                            "default": "/ext",
                        },
                    },
                    "required": [],
                },
            ),
            Tool(
                name="flipper_storage_mkdir",
                description="Create a directory on the Flipper Zero SD card.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Directory path to create (e.g. /ext/apps/Tools).",
                        },
                    },
                    "required": ["path"],
                },
            ),
            Tool(
                name="flipper_storage_delete",
                description="Delete a file or directory on the Flipper Zero SD card.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Path to file or directory to delete (e.g. /ext/apps/co2_app.fap).",
                        },
                        "recursive": {
                            "type": "boolean",
                            "description": "Delete directory recursively.",
                            "default": False,
                        },
                    },
                    "required": ["path"],
                },
            ),
        ]

    async def handle_tool_call(self, tool_name: str, arguments: Any) -> Sequence[TextContent]:
        args = arguments or {}

        if tool_name == "flipper_storage_upload":
            return await self._upload(args)
        if tool_name == "flipper_storage_list":
            return await self._list(args)
        if tool_name == "flipper_storage_mkdir":
            return await self._mkdir(args)
        if tool_name == "flipper_storage_delete":
            return await self._delete(args)

        return [TextContent(type="text", text=f"Unknown storage tool: {tool_name}")]

    # ------------------------------------------------------------------

    async def _upload(self, args: dict) -> Sequence[TextContent]:
        local_path = (args.get("local_path") or "").strip()
        remote_path = (args.get("remote_path") or "").strip()

        if not local_path or not remote_path:
            return [TextContent(type="text", text='Error: "local_path" and "remote_path" are required')]

        if not os.path.isfile(local_path):
            return [TextContent(type="text", text=f"Error: local file not found: {local_path}")]

        try:
            with open(local_path, "rb") as f:
                data = f.read()
        except OSError as e:
            return [TextContent(type="text", text=f"Error reading local file: {e}")]

        # Use protobuf_rpc directly to support binary content.
        rpc = getattr(self.flipper, "rpc", None)
        protobuf_rpc = getattr(rpc, "protobuf_rpc", None) if rpc else None

        if protobuf_rpc:
            ok = await protobuf_rpc.storage_write(remote_path, data)
        else:
            # Fallback: text-only via high-level client (non-binary files only).
            ok = await self.flipper.storage.write(remote_path, data.decode("utf-8", errors="replace"))

        if ok:
            return [TextContent(type="text", text=json.dumps({
                "status": "uploaded",
                "local_path": local_path,
                "remote_path": remote_path,
                "size": len(data),
            }))]
        return [TextContent(type="text", text=json.dumps({
            "status": "failed",
            "remote_path": remote_path,
        }))]

    async def _list(self, args: dict) -> Sequence[TextContent]:
        path = (args.get("path") or "/ext").strip()

        entries = await self.flipper.storage.list(path)

        return [TextContent(type="text", text=json.dumps({
            "path": path,
            "entries": entries,
        }))]

    async def _delete(self, args: dict) -> Sequence[TextContent]:
        path = (args.get("path") or "").strip()
        recursive = bool(args.get("recursive", False))

        if not path:
            return [TextContent(type="text", text='Error: "path" is required')]

        ok = await self.flipper.storage.delete(path)

        if ok:
            return [TextContent(type="text", text=json.dumps({"status": "deleted", "path": path}))]
        return [TextContent(type="text", text=json.dumps({"status": "failed", "path": path}))]

    async def _mkdir(self, args: dict) -> Sequence[TextContent]:
        path = (args.get("path") or "").strip()

        if not path:
            return [TextContent(type="text", text='Error: "path" is required')]

        ok = await self.flipper.storage.mkdir(path)

        if ok:
            return [TextContent(type="text", text=json.dumps({"status": "created", "path": path}))]
        return [TextContent(type="text", text=json.dumps({"status": "failed", "path": path}))]
