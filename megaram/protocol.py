"""Binary TCP wire protocol for MEGA RAM GAMING CLUSTER.

Frame layout (40-byte fixed header + variable payload):
  - magic      : 8 bytes  (b"MGRAM1\\x00\\x01")
  - version    : uint8    (1)
  - opcode     : uint8    (OpCode)
  - flags      : uint16   (bitmask)
  - seq        : uint64   (monotonic request sequence id)
  - payload_len: uint32   (payload byte count, bounded by MAX_PAYLOAD_BYTES)
  - crc32      : uint32   (zlib.crc32 of payload)
  - auth_tag   : 16 bytes (HMAC-SHA256[:16] over header[:24] + payload, or zeroes if unauthenticated)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import socket
import struct
import zlib
from dataclasses import dataclass
from enum import IntEnum
from typing import Any, Optional

MAGIC = b"MGRAM1\x00\x01"
PROTOCOL_VERSION = 1
HEADER_STRUCT = struct.Struct("!8sBBHQII16s")
HEADER_SIZE = HEADER_STRUCT.size  # 40 bytes
MAX_PAYLOAD_BYTES = 16 * 1024 * 1024  # 16 MiB frame safety limit


class OpCode(IntEnum):
    REGISTER_NODE = 0x01
    REGISTER_ACK = 0x02
    HEARTBEAT = 0x03
    HEARTBEAT_ACK = 0x04
    PUT_PAGE = 0x05
    PUT_ACK = 0x06
    GET_PAGE = 0x07
    GET_ACK = 0x08
    DEL_PAGE = 0x09
    DEL_ACK = 0x0A
    DRAIN_REQUEST = 0x0B
    DRAIN_ACK = 0x0C
    LIST_PAGES = 0x0D
    LIST_PAGES_ACK = 0x0E
    PING = 0x0F
    PONG = 0x10
    ERROR_RESP = 0xFF


class ProtocolError(Exception):
    """Raised on malformed frame, checksum mismatch, auth failure, or EOF."""


@dataclass(frozen=True)
class Frame:
    opcode: OpCode
    flags: int
    seq: int
    payload: bytes


def _compute_auth_tag(secret: Optional[bytes], header_prefix: bytes, payload: bytes) -> bytes:
    if not secret:
        return b"\x00" * 16
    mac = hmac.new(secret, header_prefix + payload, hashlib.sha256).digest()
    return mac[:16]


def encode_frame(
    opcode: OpCode,
    seq: int,
    payload: bytes = b"",
    flags: int = 0,
    secret: Optional[bytes] = None,
) -> bytes:
    """Serialize a protocol frame with CRC32 and optional HMAC-SHA256 tag."""
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise ProtocolError(f"Payload length {len(payload)} exceeds MAX_PAYLOAD_BYTES={MAX_PAYLOAD_BYTES}")
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    header_prefix = struct.pack(
        "!8sBBHQII",
        MAGIC,
        PROTOCOL_VERSION,
        int(opcode),
        flags,
        seq,
        len(payload),
        crc,
    )
    tag = _compute_auth_tag(secret, header_prefix, payload)
    return header_prefix + tag + payload


def recv_exact(sock: socket.socket, n: int) -> bytes:
    """Read exactly n bytes from socket or raise ProtocolError on EOF."""
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ProtocolError("Connection closed by peer before frame completed")
        buf.extend(chunk)
    return bytes(buf)


def decode_frame(sock: socket.socket, secret: Optional[bytes] = None) -> Frame:
    """Read and validate one complete frame from a blocking TCP socket."""
    raw_hdr = recv_exact(sock, HEADER_SIZE)
    magic, version, raw_op, flags, seq, payload_len, expected_crc, tag = HEADER_STRUCT.unpack(raw_hdr)
    if magic != MAGIC:
        raise ProtocolError(f"Invalid frame magic: {magic!r}")
    if version != PROTOCOL_VERSION:
        raise ProtocolError(f"Unsupported protocol version: {version}")
    if payload_len > MAX_PAYLOAD_BYTES:
        raise ProtocolError(f"Payload too large: {payload_len}")
    try:
        opcode = OpCode(raw_op)
    except ValueError as exc:
        raise ProtocolError(f"Unknown opcode: {raw_op}") from exc

    payload = recv_exact(sock, payload_len) if payload_len else b""
    actual_crc = zlib.crc32(payload) & 0xFFFFFFFF
    if actual_crc != expected_crc:
        raise ProtocolError(f"CRC32 mismatch: expected={expected_crc:#x} actual={actual_crc:#x}")

    if secret:
        expected_tag = _compute_auth_tag(secret, raw_hdr[: HEADER_SIZE - 16], payload)
        if not hmac.compare_digest(tag, expected_tag):
            raise ProtocolError("HMAC authentication tag verification failed")

    return Frame(opcode=opcode, flags=flags, seq=seq, payload=payload)


def encode_json(data: dict[str, Any]) -> bytes:
    return json.dumps(data, separators=(",", ":")).encode("utf-8")


def decode_json(payload: bytes) -> dict[str, Any]:
    try:
        obj = json.loads(payload.decode("utf-8"))
    except Exception as exc:
        raise ProtocolError(f"Invalid JSON payload: {exc}") from exc
    if not isinstance(obj, dict):
        raise ProtocolError("Expected JSON object payload")
    return obj


PAGE_KEY_STRUCT = struct.Struct("!Q")
PUT_HEADER_STRUCT = struct.Struct("!QI")


def pack_put_page(page_id: int, data: bytes) -> bytes:
    return PUT_HEADER_STRUCT.pack(page_id, len(data)) + data


def unpack_put_page(payload: bytes) -> tuple[int, bytes]:
    if len(payload) < PUT_HEADER_STRUCT.size:
        raise ProtocolError("Malformed PUT_PAGE payload")
    page_id, data_len = PUT_HEADER_STRUCT.unpack_from(payload, 0)
    data = payload[PUT_HEADER_STRUCT.size :]
    if len(data) != data_len:
        raise ProtocolError(f"PUT_PAGE length mismatch: header={data_len} actual={len(data)}")
    return page_id, data


def pack_page_id(page_id: int) -> bytes:
    return PAGE_KEY_STRUCT.pack(page_id)


def unpack_page_id(payload: bytes) -> int:
    if len(payload) != PAGE_KEY_STRUCT.size:
        raise ProtocolError("Malformed page_id payload")
    return PAGE_KEY_STRUCT.unpack(payload)[0]
