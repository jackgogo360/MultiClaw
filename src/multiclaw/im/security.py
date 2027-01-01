from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import os
import struct
import time
from typing import Any
from xml.etree import ElementTree as ET

from cryptography.hazmat.primitives import padding as crypto_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


class IMSecurityError(ValueError):
    """Raised when IM signature verification, timestamp check, or payload decryption fails."""


class IMReplayWindowError(IMSecurityError):
    """Raised when a callback timestamp falls outside the accepted skew window."""


class IMXmlParseError(IMSecurityError):
    """Raised when an XML callback body is malformed or unsafe."""


# ── Safe XML helpers ─────────────────────────────────────────────────────────


def parse_safe_xml_dict(raw_xml: str | bytes) -> dict[str, str]:
    text = raw_xml.decode("utf-8") if isinstance(raw_xml, (bytes, bytearray)) else raw_xml
    stripped = text.strip()
    if not stripped:
        raise IMXmlParseError("empty XML payload")
    lowered = stripped.lower()
    if "<!doctype" in lowered or "<!entity" in lowered:
        raise IMXmlParseError("XML DTD/entity declarations are forbidden")
    try:
        root = ET.fromstring(stripped)
    except ET.ParseError as exc:
        raise IMXmlParseError("malformed XML payload") from exc
    result: dict[str, str] = {}
    for child in root:
        if child.tag in result:
            continue
        result[child.tag] = child.text or ""
    return result


# ── Slack security ───────────────────────────────────────────────────────────


def compute_slack_signature(signing_secret: str, timestamp: str, raw_body: bytes) -> str:
    base = b"v0:" + timestamp.encode("utf-8") + b":" + raw_body
    digest = hmac.new(signing_secret.encode("utf-8"), base, hashlib.sha256).hexdigest()
    return f"v0={digest}"


def verify_slack_request(
    *,
    signing_secret: str,
    timestamp: str | None,
    signature: str | None,
    raw_body: bytes,
    max_skew_seconds: int = 300,
    now_seconds: int | None = None,
) -> None:
    if not signing_secret:
        raise IMSecurityError("missing Slack signing secret")
    if not timestamp or not signature:
        raise IMSecurityError("missing Slack signature headers")
    try:
        ts_val = int(timestamp)
    except ValueError as exc:
        raise IMSecurityError("invalid Slack timestamp header") from exc
    current = int(time.time()) if now_seconds is None else now_seconds
    if abs(current - ts_val) > max_skew_seconds:
        raise IMReplayWindowError("Slack callback timestamp outside replay window")
    expected = compute_slack_signature(signing_secret, timestamp, raw_body)
    if not hmac.compare_digest(expected, signature):
        raise IMSecurityError("invalid Slack signature")


# ── Feishu security + pbbp2 Frame codec ──────────────────────────────────────


def compute_feishu_signature(
    *,
    timestamp: str,
    nonce: str,
    encrypt_key: str,
    raw_body: bytes,
) -> str:
    payload = (
        timestamp.encode("utf-8")
        + nonce.encode("utf-8")
        + encrypt_key.encode("utf-8")
        + raw_body
    )
    return hashlib.sha256(payload).hexdigest()


def verify_feishu_signature(
    *,
    encrypt_key: str,
    timestamp: str | None,
    nonce: str | None,
    signature: str | None,
    raw_body: bytes,
) -> None:
    if not encrypt_key:
        return
    if not timestamp or not nonce or not signature:
        raise IMSecurityError("missing Feishu signature headers")
    expected = compute_feishu_signature(
        timestamp=timestamp,
        nonce=nonce,
        encrypt_key=encrypt_key,
        raw_body=raw_body,
    )
    if not hmac.compare_digest(expected, signature):
        raise IMSecurityError("invalid Feishu callback signature")


def decrypt_feishu_payload(encrypt_key: str, encrypted_b64: str) -> dict[str, Any]:
    if not encrypt_key:
        raise IMSecurityError("missing Feishu encrypt_key")
    try:
        raw = base64.b64decode(encrypted_b64)
    except Exception as exc:
        raise IMSecurityError("invalid base64 Feishu encrypted payload") from exc
    if len(raw) <= 16:
        raise IMSecurityError("Feishu encrypted payload too short")
    key = hashlib.sha256(encrypt_key.encode("utf-8")).digest()
    iv, ciphertext = raw[:16], raw[16:]
    if len(ciphertext) % 16 != 0:
        raise IMSecurityError("invalid AES block length in Feishu payload")
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    unpadder = crypto_padding.PKCS7(128).unpadder()
    try:
        plain = unpadder.update(padded) + unpadder.finalize()
        data = json.loads(plain.decode("utf-8"))
    except Exception as exc:
        raise IMSecurityError("failed to decrypt Feishu payload") from exc
    if not isinstance(data, dict):
        raise IMSecurityError("decrypted Feishu payload must be a JSON object")
    return data


def encrypt_feishu_payload(
    encrypt_key: str,
    payload: dict[str, Any],
    *,
    iv: bytes | None = None,
) -> str:
    key = hashlib.sha256(encrypt_key.encode("utf-8")).digest()
    nonce_iv = os.urandom(16) if iv is None else iv
    if len(nonce_iv) != 16:
        raise ValueError("Feishu AES IV must be 16 bytes")
    raw_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    padder = crypto_padding.PKCS7(128).padder()
    padded = padder.update(raw_json) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(nonce_iv)).encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()
    return base64.b64encode(nonce_iv + ciphertext).decode("ascii")


def _encode_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _decode_varint(buf: memoryview, offset: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while offset < len(buf):
        byte = buf[offset]
        offset += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, offset
        shift += 7
        if shift > 63:
            raise IMSecurityError("malformed protobuf varint")
    raise IMSecurityError("truncated protobuf varint")


def _encode_len_field(field_number: int, data: bytes) -> bytes:
    tag = _encode_varint((field_number << 3) | 2)
    return tag + _encode_varint(len(data)) + data


def _skip_protobuf_field(buf: memoryview, offset: int, wire_type: int) -> int:
    if wire_type == 0:
        _, offset = _decode_varint(buf, offset)
        return offset
    if wire_type == 1:
        if offset + 8 > len(buf):
            raise IMSecurityError("truncated 64-bit protobuf field")
        return offset + 8
    if wire_type == 2:
        length, offset = _decode_varint(buf, offset)
        if offset + length > len(buf):
            raise IMSecurityError("truncated delimited protobuf field")
        return offset + length
    if wire_type == 5:
        if offset + 4 > len(buf):
            raise IMSecurityError("truncated 32-bit protobuf field")
        return offset + 4
    raise IMSecurityError(f"unsupported protobuf wire type: {wire_type}")


@dataclass(slots=True)
class FeishuWsFrame:
    """Wire-compatible pbbp2.Frame for Feishu OpenAPI long-connection WebSocket."""

    seq_id: int = 0
    log_id: int = 0
    service: int = 0
    method: int = 0
    headers: dict[str, str] = field(default_factory=dict)
    payload_encoding: str = ""
    payload_type: str = ""
    payload: bytes = b""
    log_id_new: str = ""

    def to_bytes(self) -> bytes:
        chunks = [
            _encode_varint((1 << 3) | 0) + _encode_varint(self.seq_id),
            _encode_varint((2 << 3) | 0) + _encode_varint(self.log_id),
            _encode_varint((3 << 3) | 0) + _encode_varint(self.service),
            _encode_varint((4 << 3) | 0) + _encode_varint(self.method),
        ]
        for key, value in self.headers.items():
            header_bytes = _encode_len_field(1, key.encode("utf-8")) + _encode_len_field(
                2, value.encode("utf-8")
            )
            chunks.append(_encode_len_field(5, header_bytes))
        if self.payload_encoding:
            chunks.append(_encode_len_field(6, self.payload_encoding.encode("utf-8")))
        if self.payload_type:
            chunks.append(_encode_len_field(7, self.payload_type.encode("utf-8")))
        if self.payload:
            chunks.append(_encode_len_field(8, self.payload))
        if self.log_id_new:
            chunks.append(_encode_len_field(9, self.log_id_new.encode("utf-8")))
        return b"".join(chunks)

    @classmethod
    def from_bytes(cls, data: bytes) -> "FeishuWsFrame":
        buf = memoryview(data)
        offset = 0
        frame = cls()
        while offset < len(buf):
            tag, offset = _decode_varint(buf, offset)
            field_number = tag >> 3
            wire_type = tag & 0x07
            if field_number in (1, 2, 3, 4) and wire_type == 0:
                val, offset = _decode_varint(buf, offset)
                if field_number == 1:
                    frame.seq_id = val
                elif field_number == 2:
                    frame.log_id = val
                elif field_number == 3:
                    frame.service = val if val < (1 << 31) else val - (1 << 64)
                else:
                    frame.method = val if val < (1 << 31) else val - (1 << 64)
            elif field_number == 5 and wire_type == 2:
                length, offset = _decode_varint(buf, offset)
                if offset + length > len(buf):
                    raise IMSecurityError("truncated pbbp2 Header")
                header_view = buf[offset : offset + length]
                offset += length
                h_off = 0
                h_key = ""
                h_val = ""
                while h_off < len(header_view):
                    h_tag, h_off = _decode_varint(header_view, h_off)
                    h_num = h_tag >> 3
                    h_wire = h_tag & 0x07
                    if h_num in (1, 2) and h_wire == 2:
                        h_len, h_off = _decode_varint(header_view, h_off)
                        if h_off + h_len > len(header_view):
                            raise IMSecurityError("truncated pbbp2 Header string")
                        text = bytes(header_view[h_off : h_off + h_len]).decode("utf-8")
                        h_off += h_len
                        if h_num == 1:
                            h_key = text
                        else:
                            h_val = text
                    else:
                        h_off = _skip_protobuf_field(header_view, h_off, h_wire)
                if h_key:
                    frame.headers[h_key] = h_val
            elif field_number in (6, 7, 8, 9) and wire_type == 2:
                length, offset = _decode_varint(buf, offset)
                if offset + length > len(buf):
                    raise IMSecurityError("truncated pbbp2 payload field")
                raw = bytes(buf[offset : offset + length])
                offset += length
                if field_number == 6:
                    frame.payload_encoding = raw.decode("utf-8")
                elif field_number == 7:
                    frame.payload_type = raw.decode("utf-8")
                elif field_number == 8:
                    frame.payload = raw
                else:
                    frame.log_id_new = raw.decode("utf-8")
            else:
                offset = _skip_protobuf_field(buf, offset, wire_type)
        return frame


# ── WeCom WXBizMsgCrypt ──────────────────────────────────────────────────────


def _decode_wecom_aes_key(encoding_aes_key: str) -> bytes:
    cleaned = encoding_aes_key.strip()
    padded = cleaned + ("=" * (-len(cleaned) % 4))
    try:
        key = base64.b64decode(padded)
    except Exception as exc:
        raise IMSecurityError("invalid WeCom EncodingAESKey") from exc
    if len(key) != 32:
        raise IMSecurityError("WeCom EncodingAESKey must decode to 32 bytes")
    return key


def compute_wecom_signature(token: str, timestamp: str, nonce: str, msg_encrypt: str) -> str:
    items = sorted([token, timestamp, nonce, msg_encrypt])
    return hashlib.sha1("".join(items).encode("utf-8")).hexdigest()


def verify_wecom_signature(
    *,
    token: str,
    timestamp: str | None,
    nonce: str | None,
    msg_encrypt: str | None,
    msg_signature: str | None,
) -> None:
    if not token or not timestamp or not nonce or not msg_encrypt or not msg_signature:
        raise IMSecurityError("missing WeCom signature parameters")
    expected = compute_wecom_signature(token, timestamp, nonce, msg_encrypt)
    if not hmac.compare_digest(expected, msg_signature):
        raise IMSecurityError("invalid WeCom msg_signature")


def decrypt_wecom_ciphertext(
    *,
    encoding_aes_key: str,
    msg_encrypt: str,
    expected_receive_id: str | None = None,
) -> str:
    key = _decode_wecom_aes_key(encoding_aes_key)
    iv = key[:16]
    try:
        ciphertext = base64.b64decode(msg_encrypt)
    except Exception as exc:
        raise IMSecurityError("invalid base64 WeCom ciphertext") from exc
    if not ciphertext or len(ciphertext) % 16 != 0:
        raise IMSecurityError("invalid WeCom ciphertext block size")
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    unpadder = crypto_padding.PKCS7(256).unpadder()
    try:
        plain = unpadder.update(padded) + unpadder.finalize()
    except Exception as exc:
        raise IMSecurityError("failed to unpad WeCom ciphertext") from exc
    if len(plain) < 20:
        raise IMSecurityError("WeCom decrypted payload too short")
    content = plain[16:]
    msg_len = struct.unpack(">I", content[:4])[0]
    if 4 + msg_len > len(content):
        raise IMSecurityError("invalid WeCom message length header")
    xml_bytes = content[4 : 4 + msg_len]
    receive_id = content[4 + msg_len :].decode("utf-8")
    if expected_receive_id and not hmac.compare_digest(receive_id, expected_receive_id):
        raise IMSecurityError("WeCom ReceiveId mismatch")
    return xml_bytes.decode("utf-8")


def encrypt_wecom_plaintext(
    *,
    encoding_aes_key: str,
    plaintext: str,
    receive_id: str,
    random_prefix: bytes | None = None,
) -> str:
    key = _decode_wecom_aes_key(encoding_aes_key)
    iv = key[:16]
    prefix = os.urandom(16) if random_prefix is None else random_prefix
    if len(prefix) != 16:
        raise ValueError("WeCom random prefix must be 16 bytes")
    msg_bytes = plaintext.encode("utf-8")
    body = prefix + struct.pack(">I", len(msg_bytes)) + msg_bytes + receive_id.encode("utf-8")
    padder = crypto_padding.PKCS7(256).padder()
    padded = padder.update(body) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()
    return base64.b64encode(ciphertext).decode("ascii")
