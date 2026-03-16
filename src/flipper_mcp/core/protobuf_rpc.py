"""Flipper Zero Protobuf RPC implementation.

This module implements the Flipper Zero RPC protocol using Protocol Buffers
based on the official protobuf schemas from:
https://github.com/flipperdevices/flipperzero-protobuf

Uses generated protobuf code from proto/ directory.
"""

import os
import sys
from typing import Optional, Dict, Any, List, TYPE_CHECKING
from .transport.base import FlipperTransport

# Import generated protobuf classes
try:
    from .protobuf_gen import flipper_pb2, system_pb2, property_pb2, storage_pb2, application_pb2, gui_pb2
    PROTOBUF_AVAILABLE = True
except ImportError:
    PROTOBUF_AVAILABLE = False
    if TYPE_CHECKING:
        # For type checking only
        from .protobuf_gen import flipper_pb2, system_pb2, property_pb2, storage_pb2, application_pb2, gui_pb2
    else:
        flipper_pb2 = None
        system_pb2 = None
        property_pb2 = None
        storage_pb2 = None
        application_pb2 = None
        gui_pb2 = None


class ProtobufRPC:
    """
    Flipper Zero Protobuf RPC client.
    
    Implements the RPC protocol using protobuf messages as defined in
    the flipperzero-protobuf repository.
    """
    
    def __init__(self, transport: FlipperTransport):
        """
        Initialize Protobuf RPC client.
        
        Args:
            transport: Transport layer for communication
        """
        if not PROTOBUF_AVAILABLE:
            raise ImportError("Protobuf generated code not available. Run 'protoc' to generate Python code from .proto files.")
        
        self.transport = transport
        self.command_id = 0
        self.debug = os.environ.get("FLIPPER_DEBUG", "").lower() in ("1", "true", "yes", "on")
        self._rpc_session_started = False
    
    def _get_next_command_id(self) -> int:
        """Get next command ID for RPC calls."""
        self.command_id = (self.command_id + 1) % 0xFFFFFFFF
        return self.command_id

    @staticmethod
    def _encode_varint(n: int) -> bytes:
        out = bytearray()
        while True:
            b = n & 0x7F
            n >>= 7
            if n:
                out.append(b | 0x80)
            else:
                out.append(b)
                break
        return bytes(out)

    async def _read_varint(self, timeout: float = 2.5) -> Optional[int]:
        """
        Read a protobuf varint from the transport.

        Flipper firmware uses nanopb's PB_ENCODE_DELIMITED / PB_DECODE_DELIMITED,
        meaning each message is encoded as: [varint length][protobuf bytes].
        """
        try:
            value = 0
            shift = 0
            # Varint for message sizes should be small; cap at 5 bytes (32-bit).
            for _ in range(5):
                b = await self.transport.receive_exact(1, timeout=timeout)
                if not b:
                    return None
                byte = b[0]
                value |= (byte & 0x7F) << shift
                if not (byte & 0x80):
                    return value
                shift += 7
            return None
        except Exception:
            return None

    async def _receive_main_message(self, timeout: float = 2.5) -> Optional[Any]:  # Optional[flipper_pb2.Main]
        """Receive one nanopb-delimited Main message: [varint length][payload]."""
        try:
            payload_len = await self._read_varint(timeout=timeout)
            if payload_len is None or payload_len <= 0 or payload_len > 1_000_000:
                return None

            payload = await self.transport.receive_exact(payload_len, timeout=timeout)
            if not payload or len(payload) != payload_len:
                return None

            if self.debug:
                # stdout is reserved for MCP JSON-RPC when running under stdio.
                print(f"[protobuf] rx delimited len={payload_len}", file=sys.stderr)

            msg = flipper_pb2.Main()
            msg.ParseFromString(payload)
            return msg
        except Exception:
            return None

    async def _ensure_rpc_session_started(self) -> None:
        """
        Ensure the device is in RPC session mode.

        On firmware 1.4.3, the USB CDC port starts in CLI mode. The CLI command
        `start_rpc_session` switches the same port into nanopb-delimited RPC mode.

        Important detail: send the command terminated by CR-only ('\\r'), not CRLF,
        otherwise the trailing '\\n' can be consumed as the first byte of the first
        delimited message length and cause an immediate ERROR_DECODE + session close.
        """
        if self._rpc_session_started:
            return

        async def drain_host_rx(max_seconds: float = 0.6) -> None:
            """
            Drain any pending device->host bytes (CLI banner/prompt/echo).

            If we don't drain this before the first RPC call, we may misinterpret
            CLI output bytes as the first RPC response varint length prefix.
            """
            try:
                import time

                end = time.monotonic() + max_seconds
                while time.monotonic() < end:
                    chunk = await self.transport.receive(timeout=0.05)
                    if not chunk:
                        # Keep draining until the deadline to avoid stopping in the middle
                        # of a multi-chunk CLI banner/echo.
                        time.sleep(0.01)
                        continue
            except Exception:
                pass

        # Best-effort: clear any buffered host-side bytes.
        try:
            self.transport.clear_receive_buffer()
        except Exception:
            pass

        # Give the device a moment to finish emitting the CLI banner/prompt after opening the port.
        try:
            import asyncio
            await asyncio.sleep(0.3)
        except Exception:
            pass

        async def probe_rpc(timeout: float = 0.4) -> bool:
            """
            Best-effort probe: send a protobuf ping request and see if we get a valid
            nanopb-delimited PB.Main ping response back.

            This is safer than trying to infer mode from idle output, because the CLI can
            be silent until the first keystroke.
            """
            try:
                # Clear any pending bytes so we only look at the probe response.
                try:
                    self.transport.clear_receive_buffer()
                except Exception:
                    pass
                await drain_host_rx(max_seconds=0.2)

                probe = flipper_pb2.Main()
                probe.command_id = 1
                probe.has_next = False
                probe.system_ping_request.CopyFrom(system_pb2.PingRequest(data=b"mcp"))
                payload = probe.SerializeToString()
                await self.transport.send(self._encode_varint(len(payload)) + payload)

                # Robustly read one nanopb-delimited message.
                msg = await self._receive_main_message(timeout=timeout)
                return (
                    bool(msg)
                    and msg.HasField("system_ping_response")
                    and msg.system_ping_response.data == b"mcp"
                )
            except Exception:
                # If we probed while in CLI mode, the device may have emitted text output;
                # drain it so it doesn't interfere with subsequent session negotiation.
                await drain_host_rx(max_seconds=0.5)
                return False

        force_start = os.environ.get("FLIPPER_FORCE_START_RPC_SESSION", "").lower() in (
            "1",
            "true",
            "yes",
            "on",
        )

        # WiFi Dev Board transport already speaks nanopb-delimited protobuf over TCP (no CLI mode).
        # Attempting to send `start_rpc_session` bytes would corrupt the session.
        try:
            transport_name = ""
            if hasattr(self.transport, "get_name"):
                transport_name = str(self.transport.get_name() or "")
            is_wifi_transport = "wifi" in transport_name.lower() or hasattr(self.transport, "host")
        except Exception:
            is_wifi_transport = False

        # For WiFi transport, there is no CLI->RPC mode switch. Treat the session as started
        # and avoid sending any probe pings here (those can race with the caller's real ping
        # and cause false negatives in health checks).
        if is_wifi_transport:
            self._rpc_session_started = True
            return

        if not force_start:
            # WiFi can have slightly higher latency; probe longer before deciding it's not RPC.
            probe_timeout = 1.2 if is_wifi_transport else 0.4
            if await probe_rpc(timeout=probe_timeout):
                self._rpc_session_started = True
                return

            # On WiFi transport, do NOT attempt CLI session switching.
            if is_wifi_transport:
                self._rpc_session_started = False
                return

        # Switch to RPC mode via CLI command (CR-only) and verify by probing.
        # Important: do NOT assume the mode switch succeeded; if it didn't, subsequent
        # protobuf reads will interpret CLI output as varint framing and fail hard.
        async def start_session_attempt() -> bool:
            try:
                # Cancel any partially typed CLI input that could prevent the command
                # from being recognized (the CLI may remain open across host reconnects).
                await self.transport.send(b"\x03\r")
                await self.transport.send(b"start_rpc_session\r")
            except Exception:
                pass

            await drain_host_rx(max_seconds=0.4)
            try:
                self.transport.clear_receive_buffer()
            except Exception:
                pass
            # Give the device a moment to switch modes before probing.
            try:
                import asyncio
                await asyncio.sleep(0.2)
            except Exception:
                pass

            return await probe_rpc(timeout=1.2)

        # One or two attempts is usually enough; keep it bounded to avoid long hangs.
        ok = await start_session_attempt()
        if not ok:
            ok = await start_session_attempt()
        if not ok:
            ok = await start_session_attempt()

        self._rpc_session_started = bool(ok)
    
    async def _send_rpc_message(
        self, 
        main_message: Any  # flipper_pb2.Main
    ) -> Optional[Any]:  # Optional[flipper_pb2.Main]
        """
        Send a protobuf RPC message and receive response.
        
        Flipper Zero RPC protocol:
        1. Send: [4 bytes: message_length][protobuf Main message]
        2. Receive: [4 bytes: response_length][protobuf Main message]
        
        Args:
            main_message: Main protobuf message to send
            
        Returns:
            Main response message or None
        """
        try:
            await self._ensure_rpc_session_started()

            # Serialize Main message
            message_data = main_message.SerializeToString()

            # Nanopb-delimited framing: [varint length][payload]
            message = self._encode_varint(len(message_data)) + message_data
            
            # Send message
            await self.transport.send(message)
            
            # Receive one response Main message
            return await self._receive_main_message(timeout=2.5)
            
        except Exception:
            return None

    async def ping(self, data: bytes = b"ping") -> Optional[bytes]:
        """
        Send a protobuf ping request.

        Returns the echoed bytes (if any) or None on failure.
        """
        try:
            main_request = flipper_pb2.Main()
            main_request.command_id = self._get_next_command_id()
            main_request.has_next = False
            ping_req = system_pb2.PingRequest()
            ping_req.data = data
            main_request.system_ping_request.CopyFrom(ping_req)

            resp = await self._send_rpc_message(main_request)
            if resp and resp.command_status == flipper_pb2.CommandStatus.OK and resp.HasField("system_ping_response"):
                return resp.system_ping_response.data
        except Exception:
            pass
        return None

    async def app_start(self, name: str, args: str = "") -> bool:
        """
        Start an application via protobuf RPC (PB_App.StartRequest).

        Note: On some firmwares, starting certain apps (e.g. BadUSB) may change USB mode
        and disrupt the current transport (especially USB CDC). Callers should be prepared
        for the connection to drop even if the start succeeded.
        """
        try:
            main_request = flipper_pb2.Main()
            main_request.command_id = self._get_next_command_id()
            main_request.has_next = False

            req = application_pb2.StartRequest()
            req.name = name
            req.args = args or ""
            main_request.app_start_request.CopyFrom(req)

            resp = await self._send_rpc_message(main_request)
            return bool(resp and resp.command_status == flipper_pb2.CommandStatus.OK)
        except Exception:
            return False
    
    async def get_device_info(self) -> Dict[str, Any]:
        """
        Get device information using system.get_device_info RPC.
        
        DeviceInfo returns multiple key-value pairs, so we need to
        collect all responses until has_next is false.
        
        Returns:
            Dictionary of device information key-value pairs
        """
        info = {}
        
        # Add overall timeout to prevent hanging
        import asyncio
        try:
            return await asyncio.wait_for(self._get_device_info_internal(), timeout=15.0)
        except (asyncio.TimeoutError, Exception):
            return info
    
    async def _get_device_info_internal(self) -> Dict[str, Any]:
        """Internal implementation of get_device_info."""
        info = {}
        
        try:
            # Build Main message with DeviceInfoRequest
            main_request = flipper_pb2.Main()
            main_request.command_id = self._get_next_command_id()
            main_request.has_next = False
            main_request.system_device_info_request.CopyFrom(system_pb2.DeviceInfoRequest())
            
            # Send request and get response
            main_response = await self._send_rpc_message(main_request)
            
            if main_response and main_response.command_status == flipper_pb2.CommandStatus.OK:
                # Check if we have a DeviceInfoResponse
                if main_response.HasField('system_device_info_response'):
                    device_info = main_response.system_device_info_response
                    if device_info.key and device_info.value:
                        info[device_info.key] = device_info.value
                
                # Handle has_next flag - collect all key-value pairs
                # Note: DeviceInfo can return multiple responses
                # Limit to prevent infinite loops
                max_iterations = 100
                iteration = 0
                while main_response.has_next and iteration < max_iterations:
                    iteration += 1
                    try:
                        next_response = await self._receive_main_message(timeout=2.5)
                        if not next_response:
                            break
                        main_response = next_response
                        
                        if main_response.HasField('system_device_info_response'):
                            device_info = main_response.system_device_info_response
                            if device_info.key and device_info.value:
                                info[device_info.key] = device_info.value
                        
                        if main_response.command_status != flipper_pb2.CommandStatus.OK:
                            break
                    except Exception:
                        # Timeout or error reading next response - stop collecting
                        break
                
        except Exception:
            pass
        
        # If we didn't get info from DeviceInfo, try property.get for common keys
        if not info:
            property_keys = [
                'firmware_version',
                'hardware_model',
                'hardware_version',
                'serial_number',
                'firmware_build_date',
                'firmware_git_hash'
            ]
            
            for key in property_keys:
                try:
                    value = await self.get_property(key)
                    if value:
                        info[key] = value
                except Exception:
                    pass
        
        return info
    
    async def get_property(self, key: str) -> Optional[str]:
        """
        Get a property value using property.get RPC.
        
        Args:
            key: Property key
            
        Returns:
            Property value or None
        """
        # Add overall timeout to prevent hanging
        import asyncio
        try:
            return await asyncio.wait_for(self._get_property_internal(key), timeout=2.0)
        except (asyncio.TimeoutError, Exception):
            return None
    
    async def _get_property_internal(self, key: str) -> Optional[str]:
        """Internal implementation of get_property."""
        try:
            # Build Main message with Property.GetRequest
            main_request = flipper_pb2.Main()
            main_request.command_id = self._get_next_command_id()
            main_request.has_next = False
            
            # Set property_get_request
            get_request = property_pb2.GetRequest()
            get_request.key = key
            main_request.property_get_request.CopyFrom(get_request)
            
            # Send request and get response
            main_response = await self._send_rpc_message(main_request)
            
            if main_response and main_response.command_status == flipper_pb2.CommandStatus.OK:
                if main_response.HasField('property_get_response'):
                    return main_response.property_get_response.value
            
        except Exception:
            pass
        
        return None

    async def storage_list(
        self, path: str, include_md5: bool = False, filter_max_size: int = 0
    ) -> list[str]:
        """
        List entries in a directory via protobuf storage_list_request.

        Returns a list of names (files/dirs). If the device streams results using has_next,
        we collect all frames.
        """
        names: list[str] = []
        import asyncio
        try:
            return await asyncio.wait_for(
                self._storage_list_internal(path, include_md5=include_md5, filter_max_size=filter_max_size),
                timeout=15.0,
            )
        except Exception:
            return names

    async def storage_list_detailed(
        self, path: str, include_md5: bool = False, filter_max_size: int = 0
    ) -> list[dict[str, Any]]:
        """
        List entries in a directory via protobuf storage_list_request (detailed).

        Returns a list of dicts with:
        - name: entry name
        - type: "FILE" | "DIR"
        - size: uint32 size (0 for dirs on most firmwares)
        - md5sum: optional md5 (only when include_md5=True and device provides it)
        """
        entries: list[dict[str, Any]] = []
        import asyncio
        try:
            return await asyncio.wait_for(
                self._storage_list_detailed_internal(
                    path, include_md5=include_md5, filter_max_size=filter_max_size
                ),
                timeout=15.0,
            )
        except Exception:
            return entries

    async def _storage_list_internal(
        self, path: str, include_md5: bool = False, filter_max_size: int = 0
    ) -> list[str]:
        names: list[str] = []
        try:
            main_request = flipper_pb2.Main()
            main_request.command_id = self._get_next_command_id()
            main_request.has_next = False

            req = storage_pb2.ListRequest()
            req.path = path
            req.include_md5 = include_md5
            if filter_max_size:
                req.filter_max_size = int(filter_max_size)
            main_request.storage_list_request.CopyFrom(req)

            main_response = await self._send_rpc_message(main_request)
            if not main_response or main_response.command_status != flipper_pb2.CommandStatus.OK:
                return names

            def collect(resp: Any) -> None:
                if resp.HasField("storage_list_response"):
                    for f in resp.storage_list_response.file:
                        if f.name:
                            names.append(f.name)

            collect(main_response)

            max_iterations = 100
            iteration = 0
            while main_response.has_next and iteration < max_iterations:
                iteration += 1
                next_response = await self._receive_main_message(timeout=2.5)
                if not next_response:
                    break
                main_response = next_response
                if main_response.command_status != flipper_pb2.CommandStatus.OK:
                    break
                collect(main_response)

        except Exception:
            pass
        return names

    async def _storage_list_detailed_internal(
        self, path: str, include_md5: bool = False, filter_max_size: int = 0
    ) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        try:
            main_request = flipper_pb2.Main()
            main_request.command_id = self._get_next_command_id()
            main_request.has_next = False

            req = storage_pb2.ListRequest()
            req.path = path
            req.include_md5 = include_md5
            if filter_max_size:
                req.filter_max_size = int(filter_max_size)
            main_request.storage_list_request.CopyFrom(req)

            main_response = await self._send_rpc_message(main_request)
            if not main_response or main_response.command_status != flipper_pb2.CommandStatus.OK:
                return entries

            def collect(resp: Any) -> None:
                if resp.HasField("storage_list_response"):
                    for f in resp.storage_list_response.file:
                        if not f.name:
                            continue
                        ftype = "DIR" if f.type == storage_pb2.File.DIR else "FILE"
                        item: dict[str, Any] = {"name": f.name, "type": ftype, "size": int(f.size)}
                        if include_md5 and getattr(f, "md5sum", ""):
                            item["md5sum"] = f.md5sum
                        entries.append(item)

            collect(main_response)

            max_iterations = 100
            iteration = 0
            while main_response.has_next and iteration < max_iterations:
                iteration += 1
                next_response = await self._receive_main_message(timeout=2.5)
                if not next_response:
                    break
                main_response = next_response
                if main_response.command_status != flipper_pb2.CommandStatus.OK:
                    break
                collect(main_response)
        except Exception:
            pass
        return entries

    async def storage_read(self, path: str) -> bytes:
        """
        Read a file via protobuf storage_read_request.

        Note: Some firmwares may stream large files or require chunking; this is a best-effort
        read for small files where `ReadResponse.file.data` is populated.
        """
        import asyncio
        try:
            return await asyncio.wait_for(self._storage_read_internal(path), timeout=15.0)
        except Exception:
            return b""

    async def _storage_read_internal(self, path: str) -> bytes:
        try:
            main_request = flipper_pb2.Main()
            main_request.command_id = self._get_next_command_id()
            main_request.has_next = False

            req = storage_pb2.ReadRequest()
            req.path = path
            main_request.storage_read_request.CopyFrom(req)

            main_response = await self._send_rpc_message(main_request)
            if (
                main_response
                and main_response.command_status == flipper_pb2.CommandStatus.OK
                and main_response.HasField("storage_read_response")
            ):
                return bytes(main_response.storage_read_response.file.data)
        except Exception:
            pass
        return b""

    async def storage_info(self, path: str) -> Optional[tuple[int, int]]:
        """
        Query storage info for a path (e.g. /ext for SD card).

        Returns (total_space, free_space) or None on failure.
        """
        import asyncio
        try:
            return await asyncio.wait_for(self._storage_info_internal(path), timeout=15.0)
        except Exception:
            return None

    async def _storage_info_internal(self, path: str) -> Optional[tuple[int, int]]:
        try:
            main_request = flipper_pb2.Main()
            main_request.command_id = self._get_next_command_id()
            main_request.has_next = False

            req = storage_pb2.InfoRequest()
            req.path = path
            main_request.storage_info_request.CopyFrom(req)

            main_response = await self._send_rpc_message(main_request)
            if (
                main_response
                and main_response.command_status == flipper_pb2.CommandStatus.OK
                and main_response.HasField("storage_info_response")
            ):
                r = main_response.storage_info_response
                return int(r.total_space), int(r.free_space)
        except Exception:
            pass
        return None

    async def storage_mkdir(self, path: str) -> bool:
        import asyncio
        try:
            return await asyncio.wait_for(self._storage_mkdir_internal(path), timeout=15.0)
        except Exception:
            return False

    async def _storage_mkdir_internal(self, path: str) -> bool:
        try:
            main_request = flipper_pb2.Main()
            main_request.command_id = self._get_next_command_id()
            main_request.has_next = False

            req = storage_pb2.MkdirRequest()
            req.path = path
            main_request.storage_mkdir_request.CopyFrom(req)

            main_response = await self._send_rpc_message(main_request)
            return bool(main_response and main_response.command_status == flipper_pb2.CommandStatus.OK)
        except Exception:
            return False

    async def storage_delete(self, path: str, recursive: bool = False) -> bool:
        import asyncio
        try:
            return await asyncio.wait_for(
                self._storage_delete_internal(path, recursive=recursive), timeout=15.0
            )
        except Exception:
            return False

    async def _storage_delete_internal(self, path: str, recursive: bool = False) -> bool:
        try:
            main_request = flipper_pb2.Main()
            main_request.command_id = self._get_next_command_id()
            main_request.has_next = False

            req = storage_pb2.DeleteRequest()
            req.path = path
            req.recursive = recursive
            main_request.storage_delete_request.CopyFrom(req)

            main_response = await self._send_rpc_message(main_request)
            return bool(main_response and main_response.command_status == flipper_pb2.CommandStatus.OK)
        except Exception:
            return False

    async def storage_write(self, path: str, content: bytes) -> bool:
        import asyncio
        timeout = 15.0 + len(content) / 1024  # extra 1s per KB for large files
        try:
            return await asyncio.wait_for(self._storage_write_internal(path, content), timeout=timeout)
        except Exception:
            return False

    async def _storage_write_internal(self, path: str, content: bytes) -> bool:
        _CHUNK = 512
        try:
            await self._ensure_rpc_session_started()
            cmd_id = self._get_next_command_id()
            chunks = [content[i:i + _CHUNK] for i in range(0, max(len(content), 1), _CHUNK)]

            for idx, chunk in enumerate(chunks):
                is_last = (idx == len(chunks) - 1)
                msg = flipper_pb2.Main()
                msg.command_id = cmd_id
                msg.has_next = not is_last
                req = storage_pb2.WriteRequest()
                req.path = path
                f = storage_pb2.File()
                f.data = chunk
                req.file.CopyFrom(f)
                msg.storage_write_request.CopyFrom(req)
                data = msg.SerializeToString()
                await self.transport.send(self._encode_varint(len(data)) + data)

            # Wait for the single OK response to the final chunk
            resp = await self._receive_main_message(timeout=10.0)
            return bool(resp and resp.command_status == flipper_pb2.CommandStatus.OK)
        except Exception:
            return False

    # ------------------------------------------------------------------ GUI RPC

    async def gui_capture_screen(self) -> Optional[bytes]:
        """Capture one screen frame: start stream → receive frame → stop stream."""
        import asyncio
        try:
            return await asyncio.wait_for(self._gui_capture_screen_internal(), timeout=15.0)
        except Exception:
            return None

    async def _gui_capture_screen_internal(self) -> Optional[bytes]:
        try:
            await self._ensure_rpc_session_started()

            # Send StartScreenStreamRequest (no response expected before frames arrive)
            start_req = flipper_pb2.Main()
            start_req.command_id = self._get_next_command_id()
            start_req.has_next = False
            start_req.gui_start_screen_stream_request.CopyFrom(
                gui_pb2.StartScreenStreamRequest()
            )
            start_data = start_req.SerializeToString()
            await self.transport.send(self._encode_varint(len(start_data)) + start_data)

            # Read messages until we get a gui_screen_frame
            frame_data: Optional[bytes] = None
            for _ in range(30):
                msg = await self._receive_main_message(timeout=1.0)
                if not msg:
                    break
                if msg.HasField("gui_screen_frame"):
                    frame_data = bytes(msg.gui_screen_frame.data)
                    break

            # Send StopScreenStreamRequest regardless
            stop_req = flipper_pb2.Main()
            stop_req.command_id = self._get_next_command_id()
            stop_req.has_next = False
            stop_req.gui_stop_screen_stream_request.CopyFrom(
                gui_pb2.StopScreenStreamRequest()
            )
            stop_data = stop_req.SerializeToString()
            await self.transport.send(self._encode_varint(len(stop_data)) + stop_data)

            # Drain remaining frames + the StopScreenStream response to avoid buffer desync.
            # Without this, the next RPC call reads a stale response instead of its own.
            stop_cmd_id = stop_req.command_id
            for _ in range(20):
                msg = await self._receive_main_message(timeout=0.3)
                if not msg:
                    break
                if msg.command_id == stop_cmd_id:
                    break  # consumed the stop response

            return frame_data
        except Exception:
            return None

    async def gui_send_input_event(self, key: int, input_type: int) -> bool:
        """Send a GUI input event (key press/release/short/long)."""
        import asyncio
        try:
            return await asyncio.wait_for(
                self._gui_send_input_event_internal(key, input_type), timeout=15.0
            )
        except Exception:
            return False

    async def _gui_send_input_event_internal(self, key: int, input_type: int) -> bool:
        try:
            main_request = flipper_pb2.Main()
            main_request.command_id = self._get_next_command_id()
            main_request.has_next = False
            req = gui_pb2.SendInputEventRequest()
            req.key = key
            req.type = input_type
            main_request.gui_send_input_event_request.CopyFrom(req)
            resp = await self._send_rpc_message(main_request)
            return bool(resp and resp.command_status == flipper_pb2.CommandStatus.OK)
        except Exception:
            return False
