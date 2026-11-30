from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import os
import tempfile
from pathlib import Path
from threading import Event

from conftest import make_config
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7

from mcp_signal.server import build_server


def _decrypt(source_dir, encrypted_path, local_key, **options):
    server = build_server(make_config(source_dir=source_dir))
    result = asyncio.run(
        server.call_tool(
            "decrypt_attachment",
            {"encrypted_path": str(encrypted_path), "local_key": local_key, **options},
        )
    )
    return result.structured_content["result"]


def _make_encrypted_attachment(
    tmp_path, *, plaintext=b"hello world", tampered=False, padded_plaintext=None
):
    if padded_plaintext is None:
        padder = PKCS7(128).padder()
        padded_plaintext = padder.update(plaintext) + padder.finalize()
    cipher_key = os.urandom(32)
    mac_key = os.urandom(32)
    local_key = base64.b64encode(cipher_key + mac_key).decode()

    iv = os.urandom(16)
    encryptor = Cipher(algorithms.AES(cipher_key), modes.CBC(iv)).encryptor()
    ciphertext = encryptor.update(padded_plaintext) + encryptor.finalize()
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


def test_original_size_removes_only_extra_padding(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    original = b"hello world" + bytes(1)
    padded = original + bytes(20)
    encrypted_path, local_key = _make_encrypted_attachment(tmp_path, plaintext=padded)

    output = _decrypt(tmp_path, encrypted_path, local_key, size=len(original))
    assert Path(output).read_bytes() == original
    assert Path(_decrypt(tmp_path, encrypted_path, local_key)).read_bytes() == padded
    assert _decrypt(tmp_path, encrypted_path, local_key, size=len(padded) + 1) == (
        "Error: attachment size is outside the decrypted data"
    )


def test_rejects_authenticated_invalid_padding(tmp_path):
    encrypted_path, local_key = _make_encrypted_attachment(
        tmp_path, padded_plaintext=b"hello world" + bytes([0, 5, 5, 5, 5])
    )
    assert _decrypt(tmp_path, encrypted_path, local_key) == (
        "Error: invalid encrypted attachment padding"
    )


def test_busy_decryption_does_not_block_other_tools(tmp_path, monkeypatch):
    entered = Event()
    release = Event()
    original_mkdtemp = tempfile.mkdtemp

    def wait_for_release(*, prefix):
        entered.set()
        if not release.wait(timeout=5):
            raise TimeoutError("fixture did not release attachment")
        return original_mkdtemp(prefix=prefix, dir=tmp_path)

    monkeypatch.setattr(tempfile, "mkdtemp", wait_for_release)
    encrypted_path, local_key = _make_encrypted_attachment(tmp_path)
    server = build_server(make_config(source_dir=tmp_path))
    arguments = {"encrypted_path": str(encrypted_path), "local_key": local_key}

    async def check_tools():
        first = asyncio.create_task(server.call_tool("decrypt_attachment", arguments))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            status = await asyncio.wait_for(server.call_tool("get_status", {}), timeout=2)
            assert status.structured_content["source_dir_exists"] is True

            busy = await asyncio.wait_for(
                server.call_tool("decrypt_attachment", arguments), timeout=2
            )
            assert busy.structured_content["result"] == (
                "Error: another attachment is being decrypted. Try again."
            )
        finally:
            release.set()
            result = await first
        assert Path(result.structured_content["result"]).read_bytes() == b"hello world"

    asyncio.run(check_tools())
