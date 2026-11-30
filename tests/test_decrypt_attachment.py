from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import os
import tempfile
from pathlib import Path

from conftest import make_config
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from mcp_signal.server import build_server


def _decrypt(source_dir, encrypted_path, local_key):
    server = build_server(make_config(source_dir=source_dir))
    result = asyncio.run(
        server.call_tool(
            "decrypt_attachment",
            {"encrypted_path": str(encrypted_path), "local_key": local_key},
        )
    )
    return result.structured_content["result"]


def _make_encrypted_attachment(tmp_path, *, tampered=False):
    plaintext = b"hello world" + bytes([5]) * 5
    cipher_key = os.urandom(32)
    mac_key = os.urandom(32)
    local_key = base64.b64encode(cipher_key + mac_key).decode()

    iv = os.urandom(16)
    encryptor = Cipher(algorithms.AES(cipher_key), modes.CBC(iv)).encryptor()
    ciphertext = encryptor.update(plaintext) + encryptor.finalize()
    digest = hmac.new(mac_key, iv + ciphertext, hashlib.sha256).digest()
    if tampered:
        digest = bytes([digest[0] ^ 0xFF]) + digest[1:]

    attachment_dir = tmp_path / "attachments.noindex"
    attachment_dir.mkdir()
    encrypted_path = attachment_dir / "encrypted.bin"
    encrypted_path.write_bytes(iv + ciphertext + digest)
    return encrypted_path, local_key


def test_decrypt_attachment_success(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    encrypted_path, local_key = _make_encrypted_attachment(tmp_path)
    output = _decrypt(tmp_path, encrypted_path, local_key)
    assert Path(output).read_bytes() == b"hello world"


def test_decrypt_attachment_hmac_tamper(tmp_path):
    encrypted_path, local_key = _make_encrypted_attachment(tmp_path, tampered=True)
    assert _decrypt(tmp_path, encrypted_path, local_key) == "Error: HMAC verification failed"


def test_decrypt_attachment_keeps_reads_inside_the_store(tmp_path):
    encrypted_path, local_key = _make_encrypted_attachment(tmp_path)
    outside = tmp_path / "outside.bin"
    encrypted_path.rename(outside)
    encrypted_path.symlink_to(outside)

    expected = "Error: attachment path is outside the Signal attachment store"
    assert _decrypt(tmp_path, outside, local_key) == expected
    assert _decrypt(tmp_path, tmp_path / "missing.bin", local_key) == expected
    assert _decrypt(tmp_path, encrypted_path, local_key) == expected


def test_decrypt_attachment_rejects_oversize_file(tmp_path, monkeypatch):
    encrypted_path, local_key = _make_encrypted_attachment(tmp_path)
    monkeypatch.setattr("mcp_signal.server._MAX_ENCRYPTED_ATTACHMENT_BYTES", 32)
    assert _decrypt(tmp_path, encrypted_path, local_key).startswith(
        "Error: encrypted attachment exceeds"
    )
