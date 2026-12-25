"""网易云协议加解密与 NCM 文件解密。

加解密算法参考 bi-software/b-music：
- src/core/crypto/ncm_crypto.cpp（WEAPI / EAPI / NCM 密钥流）
- src/app/music/NcmFile.cpp（NCM 文件头、元数据与音频解密）

本模块只做纯算法与文件处理，不依赖 AstrBot。
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import struct
from typing import Any, Dict, Optional, Tuple

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad


EAPI_KEY = b"e82ckenh8dichen8"
WEAPI_IV = b"0102030405060708"
WEAPI_PRESET_KEY = b"0CoJUm6Qyw8W8jud"
WEAPI_SECOND_KEY = b"FFFFFFFFFFFFFFFF"
# b-music 使用的固定 encSecKey（对应第二层 AES 密钥 FFFFFFFFFFFFFFFF）
WEAPI_ENC_SEC_KEY = (
    "257348aecb5e556c066de214e531faadd1c55d814f9be95fd06d6bff9f4c7a41f831f6394d"
    "5a3fd2e3881736d94a02ca919d952872e7d0a50ebfa1769a7a62d512f5f1ca21aec60bc381"
    "9a9c3ffca5eca9a0dba6d6f7249b06f5965ecfff3695b54e1c28f3f624750ed39e7de08fc8"
    "493242e26dbc4484a01c76f739e135637c"
)

NCM_MAGIC = b"CTENFDAM"
NCM_CORE_KEY = bytes((
    0x68, 0x7A, 0x48, 0x52, 0x41, 0x6D, 0x73, 0x6F,
    0x35, 0x6B, 0x49, 0x6E, 0x62, 0x61, 0x78, 0x57,
))
NCM_META_KEY = bytes((
    0x23, 0x31, 0x34, 0x6C, 0x6A, 0x6B, 0x5F, 0x21,
    0x5C, 0x5D, 0x26, 0x30, 0x55, 0x3C, 0x27, 0x28,
))
NCM_KEY_PREFIX = b"neteasecloudmusic"
NCM_TAG_PREFIX = b"163 key(Don't modify):"
NCM_LIMIT = 16 * 1024 * 1024


class NeteaseCryptoError(RuntimeError):
    pass


def _aes_ecb_encrypt(key: bytes, plaintext: bytes) -> bytes:
    cipher = AES.new(key, AES.MODE_ECB)
    return cipher.encrypt(pad(plaintext, 16))


def _aes_ecb_decrypt(key: bytes, ciphertext: bytes) -> bytes:
    cipher = AES.new(key, AES.MODE_ECB)
    return unpad(cipher.decrypt(ciphertext), 16)


def _aes_cbc_encrypt(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    cipher = AES.new(key, AES.MODE_CBC, iv)
    return cipher.encrypt(pad(plaintext, 16))


def md5_hex(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def eapi_encrypt_request(api_path: str, json_payload: str) -> str:
    """生成 EAPI 请求的 `params` 表单值（大写十六进制）。"""
    sign_input = "nobody" + api_path + "use" + json_payload + "md5forencrypt"
    digest = md5_hex(sign_input)
    plain = (
        api_path + "-36cd479b6b5-" + json_payload +
        "-36cd479b6b5-" + digest
    )
    encrypted = _aes_ecb_encrypt(EAPI_KEY, plain.encode("utf-8"))
    return encrypted.hex().upper()


def eapi_decrypt_params(hex_cipher: str) -> str:
    raw = bytes.fromhex(hex_cipher)
    plain = _aes_ecb_decrypt(EAPI_KEY, raw)
    return plain.decode("utf-8", "replace")


def eapi_decrypt_response(cipher_bytes: bytes) -> bytes:
    """解密 e_r=true 的响应，并在需要时解 gzip。"""
    try:
        plain = _aes_ecb_decrypt(EAPI_KEY, cipher_bytes)
    except (ValueError, OverflowError) as exc:
        raise NeteaseCryptoError(f"EAPI 响应解密失败: {exc}") from exc
    if plain[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(plain)
        except OSError as exc:
            raise NeteaseCryptoError(f"EAPI 响应解压失败: {exc}") from exc
    return plain


def weapi_encrypt(json_text: str) -> Tuple[str, str]:
    """生成 WEAPI 表单的 params 与 encSecKey。"""
    first = _aes_cbc_encrypt(
        WEAPI_PRESET_KEY, WEAPI_IV, json_text.encode("utf-8")
    )
    first_b64 = base64.b64encode(first).decode("ascii")
    second = _aes_cbc_encrypt(
        WEAPI_SECOND_KEY, WEAPI_IV, first_b64.encode("ascii")
    )
    return base64.b64encode(second).decode("ascii"), WEAPI_ENC_SEC_KEY


# ---------------------------------------------------------------------------
# NCM
# ---------------------------------------------------------------------------


def is_ncm_bytes(data: bytes) -> bool:
    return len(data) >= len(NCM_MAGIC) and data[:len(NCM_MAGIC)] == NCM_MAGIC


def is_ncm_file(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return is_ncm_bytes(f.read(len(NCM_MAGIC)))
    except OSError:
        return False


def _ncm_stream(key: bytes) -> bytes:
    box = list(range(256))
    last = 0
    offset = 0
    if not key:
        raise NeteaseCryptoError("NCM 密钥为空")
    for i in range(256):
        swap = box[i]
        c = (swap + last + key[offset]) & 0xFF
        offset = (offset + 1) % len(key)
        box[i] = box[c]
        box[c] = swap
        last = c
    stream = bytearray(256)
    for i in range(256):
        j = i & 0xFF
        stream[i] = box[(box[j] + box[(box[j] + j) & 0xFF]) & 0xFF]
    return bytes(stream)


def _ncm_decrypt(stream: bytes, data: bytes, offset: int) -> bytes:
    return bytes(
        byte ^ stream[(offset + i + 1) & 0xFF]
        for i, byte in enumerate(data)
    )


def _ncm_read_u32(f) -> int:
    raw = f.read(4)
    if len(raw) != 4:
        raise NeteaseCryptoError("NCM 文件头不完整")
    return struct.unpack("<I", raw)[0]


def _ncm_parse_meta(tag_bytes: bytes) -> Dict[str, Any]:
    if not tag_bytes:
        return {}
    found = tag_bytes.find(NCM_TAG_PREFIX)
    if found < 0:
        return {}
    encoded = tag_bytes[found + len(NCM_TAG_PREFIX):]
    for end_mark in (b"\x00", b"\r", b"\n"):
        pos = encoded.find(end_mark)
        if pos >= 0:
            encoded = encoded[:pos]
    try:
        cipher = base64.b64decode(encoded, validate=False)
        plain = _aes_ecb_decrypt(NCM_META_KEY, cipher)
    except (ValueError, NeteaseCryptoError):
        return {}
    text = plain.decode("utf-8", "replace")
    colon = text.find(":")
    if colon < 0 or colon > 16:
        return {}
    try:
        data = json.loads(text[colon + 1:])
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _ncm_audible(data: bytes) -> bool:
    if len(data) < 4:
        return False
    if data[:3] == b"ID3":
        return True
    if data[:4] == b"fLaC":
        return True
    if data[0] == 0xFF and (data[1] & 0xE0) == 0xE0:
        return True
    return False


def _ncm_audio_extension(probe: bytes, meta: Dict[str, Any]) -> str:
    fmt = str(meta.get("format") or "").lower().lstrip(".")
    if fmt in ("mp3", "flac", "m4a", "aac", "ogg", "wav"):
        return fmt
    if probe[:4] == b"fLaC":
        return "flac"
    if probe[:3] == b"ID3" or (
        len(probe) > 1 and probe[0] == 0xFF and (probe[1] & 0xE0) == 0xE0
    ):
        return "mp3"
    return "mp3"


def decrypt_ncm_file(
    input_path: str,
    output_path: Optional[str] = None,
    keep_original: bool = False,
    extract_cover: bool = False,
) -> Tuple[str, Dict[str, Any]]:
    """解开 NCM 文件，返回 (音频路径, 元数据)。

    元数据里可能包含 cover（bytes）、format、bitrate 等字段；
    默认不保留 cover，只有 extract_cover=True 时才放入返回值。
    """
    cover: Optional[bytes] = None
    try:
        with open(input_path, "rb") as f:
            if f.read(len(NCM_MAGIC)) != NCM_MAGIC:
                raise NeteaseCryptoError("不是 NCM 文件")
            f.seek(2, os.SEEK_CUR)
            key_len = _ncm_read_u32(f)
            if key_len == 0 or key_len > NCM_LIMIT:
                raise NeteaseCryptoError("NCM 密钥长度异常")
            key = bytearray(f.read(key_len))
            if len(key) != key_len:
                raise NeteaseCryptoError("NCM 密钥读取不完整")
            for i in range(len(key)):
                key[i] ^= 0x64
            plain_key = _aes_ecb_decrypt(NCM_CORE_KEY, bytes(key))
            if len(plain_key) <= len(NCM_KEY_PREFIX):
                raise NeteaseCryptoError("NCM 密钥解密失败")
            stream = _ncm_stream(plain_key[len(NCM_KEY_PREFIX):])

            meta_len = _ncm_read_u32(f)
            if meta_len > NCM_LIMIT:
                raise NeteaseCryptoError("NCM 元数据长度异常")
            meta_raw = bytearray(f.read(meta_len))
            if len(meta_raw) != meta_len:
                raise NeteaseCryptoError("NCM 元数据读取不完整")
            for i in range(len(meta_raw)):
                meta_raw[i] ^= 0x63
            meta = _ncm_parse_meta(bytes(meta_raw))

            gap = f.read(9)
            if len(gap) != 9:
                raise NeteaseCryptoError("NCM 文件头不完整")
            image_len = _ncm_read_u32(f)
            if image_len > NCM_LIMIT:
                raise NeteaseCryptoError("NCM 封面长度异常")
            data_start = f.tell()
            if extract_cover and image_len:
                cover = f.read(image_len)
                if len(cover) != image_len:
                    cover = None
            f.seek(data_start)

            frame_len = struct.unpack("<I", gap[5:9])[0]
            audio_start = None
            probe = b""
            for candidate in (data_start + image_len, data_start + frame_len):
                f.seek(candidate)
                raw = f.read(16)
                if len(raw) < 4:
                    continue
                decrypted = _ncm_decrypt(stream, raw, 0)
                if _ncm_audible(decrypted):
                    audio_start = candidate
                    probe = decrypted
                    break
            if audio_start is None:
                audio_start = data_start + image_len
                f.seek(audio_start)
                probe = _ncm_decrypt(stream, f.read(16), 0)

            ext = _ncm_audio_extension(probe, meta)
            if output_path is None:
                root, _ = os.path.splitext(input_path)
                output_path = root + "." + ext
                if os.path.abspath(output_path) == os.path.abspath(input_path):
                    # 下载 URL 的扩展名和真实格式不同，避免原地覆盖时沿用错误扩展名
                    output_path = root + ".decoded." + ext
            temp_path = output_path + ".ncmsrc"
            f.seek(audio_start)
            try:
                with open(temp_path, "wb") as out:
                    offset = 0
                    while True:
                        chunk = f.read(1024 * 1024)
                        if not chunk:
                            break
                        out.write(_ncm_decrypt(stream, chunk, offset))
                        offset += len(chunk)
                os.replace(temp_path, output_path)
            except Exception:
                try:
                    if os.path.exists(temp_path):
                        os.remove(temp_path)
                except OSError:
                    pass
                raise
    except OSError as exc:
        raise NeteaseCryptoError(f"NCM 解密失败: {exc}") from exc

    if extract_cover and cover:
        meta = dict(meta)
        meta["cover"] = cover
    if not keep_original and os.path.abspath(input_path) != os.path.abspath(output_path):
        try:
            os.remove(input_path)
        except OSError:
            pass
    return output_path, meta
