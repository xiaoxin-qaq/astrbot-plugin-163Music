"""QQ 音乐歌词搜索与 QRC 逐字歌词解密。

QRC 解密算法参考：
- https://github.com/WXRIW/Lyricify-Lyrics-Helper（Decrypter/Qrc）
  该部分版权归 XY Wang / WXRIW，Apache-2.0，
  许可证见项目 LICENSES/Lyricify-Lyrics-Helper-Apache-2.0.txt
- https://github.com/TLittlePrince/qrcDecrypt

QQ 音乐的历史 DES S-box 与标准 DES 有细微差异，因此这里保留参考实现，
不能直接用标准库/通用密码库的 DES。
"""

from __future__ import annotations

import base64
import difflib
import html
import json
import re
import unicodedata
import xml.etree.ElementTree as ET
import zlib
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

import aiohttp


class DESMode(Enum):
    DES_ENCRYPT = 'DES_ENCRYPT'
    DES_DECRYPT = 'DES_DECRYPT'


def bit_num(a: bytearray, b: int, c: int):
    byte_index = (b // 32) * 4 + 3 - (b % 32) // 8
    bit_position = 7 - (b % 8)
    extracted_bit = (a[byte_index] >> bit_position) & 0x01
    return extracted_bit << c


def bit_num_int_r(a: int, b: int, c: int) -> int:
    extracted_bit = (a >> (31 - b)) & 0x00000001
    return extracted_bit << c


def bit_num_int_l(a: int, b: int, c: int) -> int:
    extracted_bit = (a << b) & 0x80000000
    return extracted_bit >> c


def s_box_bit(a: int) -> int:
    part1 = (a & 0x20)
    part2 = ((a & 0x1f) >> 1)
    part3 = ((a & 0x01) << 4)
    return part1 | part2 | part3


s_box1 = list([
    14, 4, 13, 1, 2, 15, 11, 8, 3, 10, 6, 12, 5, 9, 0, 7,
    0, 15, 7, 4, 14, 2, 13, 1, 10, 6, 12, 11, 9, 5, 3, 8,
    4, 1, 14, 8, 13, 6, 2, 11, 15, 12, 9, 7, 3, 10, 5, 0,
    15, 12, 8, 2, 4, 9, 1, 7, 5, 11, 3, 14, 10, 0, 6, 13
])

s_box2 = list([
    15, 1, 8, 14, 6, 11, 3, 4, 9, 7, 2, 13, 12, 0, 5, 10,
	3, 13, 4, 7, 15, 2, 8, 15, 12, 0, 1, 10, 6, 9, 11, 5,
    0, 14, 7, 11, 10, 4, 13, 1, 5, 8, 12, 6, 9, 3, 2, 15,
    13, 8, 10, 1, 3, 15, 4, 2, 11, 6, 7, 12, 0, 5, 14, 9
])

s_box3 = list([
    10, 0, 9, 14, 6, 3, 15, 5, 1, 13, 12, 7, 11, 4, 2, 8,
    13, 7, 0, 9, 3, 4, 6, 10, 2, 8, 5, 14, 12, 11, 15, 1,
    13, 6, 4, 9, 8, 15, 3, 0, 11, 1, 2, 12, 5, 10, 14, 7,
    1, 10, 13, 0, 6, 9, 8, 7, 4, 15, 14, 3, 11, 5, 2, 12
])

s_box4 = list([
    7, 13, 14, 3, 0, 6, 9, 10, 1, 2, 8, 5, 11, 12, 4, 15,
    13, 8, 11, 5, 6, 15, 0, 3, 4, 7, 2, 12, 1, 10, 14, 9,
    10, 6, 9, 0, 12, 11, 7, 13, 15, 1, 3, 14, 5, 2, 8, 4,
    3, 15, 0, 6, 10, 10, 13, 8, 9, 4, 5, 11, 12, 7, 2, 14
])

s_box5 = list([
    2, 12, 4, 1, 7, 10, 11, 6, 8, 5, 3, 15, 13, 0, 14, 9,
    14, 11, 2, 12, 4, 7, 13, 1, 5, 0, 15, 10, 3, 9, 8, 6,
    4, 2, 1, 11, 10, 13, 7, 8, 15, 9, 12, 5, 6, 3, 0, 14,
    11, 8, 12, 7, 1, 14, 2, 13, 6, 15, 0, 9, 10, 4, 5, 3
])

s_box6 = list([
    12, 1, 10, 15, 9, 2, 6, 8, 0, 13, 3, 4, 14, 7, 5, 11,
    10, 15, 4, 2, 7, 12, 9, 5, 6, 1, 13, 14, 0, 11, 3, 8,
    9, 14, 15, 5, 2, 8, 12, 3, 7, 0, 4, 10, 1, 13, 11, 6,
    4, 3, 2, 12, 9, 5, 15, 10, 11, 14, 1, 7, 6, 0, 8, 13
])

s_box7 = list([
    4, 11, 2, 14, 15, 0, 8, 13, 3, 12, 9, 7, 5, 10, 6, 1,
    13, 0, 11, 7, 4, 9, 1, 10, 14, 3, 5, 12, 2, 15, 8, 6,
    1, 4, 11, 13, 12, 3, 7, 14, 10, 15, 6, 8, 0, 5, 9, 2,
    6, 11, 13, 8, 1, 4, 10, 7, 9, 5, 0, 15, 14, 2, 3, 12
])

s_box8 = list([
    13, 2, 8, 4, 6, 15, 11, 1, 10, 9, 3, 14, 5, 0, 12, 7,
    1, 15, 13, 8, 10, 3, 7, 4, 12, 5, 6, 11, 0, 14, 9, 2,
    7, 11, 4, 1, 9, 12, 14, 2, 0, 6, 10, 13, 15, 3, 5, 8,
    2, 1, 14, 7, 4, 10, 8, 13, 15, 12, 9, 0, 3, 5, 6, 11
])


def ip(state: list, in_bytes: bytearray):
    state[0] = (
            bit_num(in_bytes, 57, 31) | bit_num(in_bytes, 49, 30) | bit_num(in_bytes, 41, 29) |
            bit_num(in_bytes, 33, 28) | bit_num(in_bytes, 25, 27) | bit_num(in_bytes, 17, 26) |
            bit_num(in_bytes, 9, 25) | bit_num(in_bytes, 1, 24) | bit_num(in_bytes, 59, 23) |
            bit_num(in_bytes, 51, 22) | bit_num(in_bytes, 43, 21) | bit_num(in_bytes, 35, 20) |
            bit_num(in_bytes, 27, 19) | bit_num(in_bytes, 19, 18) | bit_num(in_bytes, 11, 17) |
            bit_num(in_bytes, 3, 16) | bit_num(in_bytes, 61, 15) | bit_num(in_bytes, 53, 14) |
            bit_num(in_bytes, 45, 13) | bit_num(in_bytes, 37, 12) | bit_num(in_bytes, 29, 11) |
            bit_num(in_bytes, 21, 10) | bit_num(in_bytes, 13, 9) | bit_num(in_bytes, 5, 8) |
            bit_num(in_bytes, 63, 7) | bit_num(in_bytes, 55, 6) | bit_num(in_bytes, 47, 5) |
            bit_num(in_bytes, 39, 4) | bit_num(in_bytes, 31, 3) | bit_num(in_bytes, 23, 2) |
            bit_num(in_bytes, 15, 1) | bit_num(in_bytes, 7, 0)
    )
    state[1] = (
            bit_num(in_bytes, 56, 31) | bit_num(in_bytes, 48, 30) | bit_num(in_bytes, 40, 29) |
            bit_num(in_bytes, 32, 28) | bit_num(in_bytes, 24, 27) | bit_num(in_bytes, 16, 26) |
            bit_num(in_bytes, 8, 25) | bit_num(in_bytes, 0, 24) | bit_num(in_bytes, 58, 23) |
            bit_num(in_bytes, 50, 22) | bit_num(in_bytes, 42, 21) | bit_num(in_bytes, 34, 20) |
            bit_num(in_bytes, 26, 19) | bit_num(in_bytes, 18, 18) | bit_num(in_bytes, 10, 17) |
            bit_num(in_bytes, 2, 16) | bit_num(in_bytes, 60, 15) | bit_num(in_bytes, 52, 14) |
            bit_num(in_bytes, 44, 13) | bit_num(in_bytes, 36, 12) | bit_num(in_bytes, 28, 11) |
            bit_num(in_bytes, 20, 10) | bit_num(in_bytes, 12, 9) | bit_num(in_bytes, 4, 8) |
            bit_num(in_bytes, 62, 7) | bit_num(in_bytes, 54, 6) | bit_num(in_bytes, 46, 5) |
            bit_num(in_bytes, 38, 4) | bit_num(in_bytes, 30, 3) | bit_num(in_bytes, 22, 2) |
            bit_num(in_bytes, 14, 1) | bit_num(in_bytes, 6, 0)
    )
    return state


def inv_ip(state: list, in_bytes: bytearray):
    in_bytes[3] = (
            bit_num_int_r(state[1], 7, 7) | bit_num_int_r(state[0], 7, 6) |
            bit_num_int_r(state[1], 15, 5) | bit_num_int_r(state[0], 15, 4) |
            bit_num_int_r(state[1], 23, 3) | bit_num_int_r(state[0], 23, 2) |
            bit_num_int_r(state[1], 31, 1) | bit_num_int_r(state[0], 31, 0)
    )
    in_bytes[2] = (
            bit_num_int_r(state[1], 6, 7) | bit_num_int_r(state[0], 6, 6) |
            bit_num_int_r(state[1], 14, 5) | bit_num_int_r(state[0], 14, 4) |
            bit_num_int_r(state[1], 22, 3) | bit_num_int_r(state[0], 22, 2) |
            bit_num_int_r(state[1], 30, 1) | bit_num_int_r(state[0], 30, 0)
    )
    in_bytes[1] = (
            bit_num_int_r(state[1], 5, 7) | bit_num_int_r(state[0], 5, 6) |
            bit_num_int_r(state[1], 13, 5) | bit_num_int_r(state[0], 13, 4) |
            bit_num_int_r(state[1], 21, 3) | bit_num_int_r(state[0], 21, 2) |
            bit_num_int_r(state[1], 29, 1) | bit_num_int_r(state[0], 29, 0)
    )
    in_bytes[0] = (
            bit_num_int_r(state[1], 4, 7) | bit_num_int_r(state[0], 4, 6) |
            bit_num_int_r(state[1], 12, 5) | bit_num_int_r(state[0], 12, 4) |
            bit_num_int_r(state[1], 20, 3) | bit_num_int_r(state[0], 20, 2) |
            bit_num_int_r(state[1], 28, 1) | bit_num_int_r(state[0], 28, 0)
    )
    in_bytes[7] = (
            bit_num_int_r(state[1], 3, 7) | bit_num_int_r(state[0], 3, 6) |
            bit_num_int_r(state[1], 11, 5) | bit_num_int_r(state[0], 11, 4) |
            bit_num_int_r(state[1], 19, 3) | bit_num_int_r(state[0], 19, 2) |
            bit_num_int_r(state[1], 27, 1) | bit_num_int_r(state[0], 27, 0)
    )
    in_bytes[6] = (
            bit_num_int_r(state[1], 2, 7) | bit_num_int_r(state[0], 2, 6) |
            bit_num_int_r(state[1], 10, 5) | bit_num_int_r(state[0], 10, 4) |
            bit_num_int_r(state[1], 18, 3) | bit_num_int_r(state[0], 18, 2) |
            bit_num_int_r(state[1], 26, 1) | bit_num_int_r(state[0], 26, 0)
    )
    in_bytes[5] = (
            bit_num_int_r(state[1], 1, 7) | bit_num_int_r(state[0], 1, 6) |
            bit_num_int_r(state[1], 9, 5) | bit_num_int_r(state[0], 9, 4) |
            bit_num_int_r(state[1], 17, 3) | bit_num_int_r(state[0], 17, 2) |
            bit_num_int_r(state[1], 25, 1) | bit_num_int_r(state[0], 25, 0)
    )
    in_bytes[4] = (
            bit_num_int_r(state[1], 0, 7) | bit_num_int_r(state[0], 0, 6) |
            bit_num_int_r(state[1], 8, 5) | bit_num_int_r(state[0], 8, 4) |
            bit_num_int_r(state[1], 16, 3) | bit_num_int_r(state[0], 16, 2) |
            bit_num_int_r(state[1], 24, 1) | bit_num_int_r(state[0], 24, 0)
    )
    return in_bytes


def f(state: int, key: list) -> int:
    lrgstate = [0] * 6

    # Expansion Permutation
    t1 = (bit_num_int_l(state, 31, 0) | ((state & 0xf0000000) >> 1) | bit_num_int_l(state, 4, 5) |
          bit_num_int_l(state, 3, 6) | ((state & 0x0f000000) >> 3) | bit_num_int_l(state, 8, 11) |
          bit_num_int_l(state, 7, 12) | ((state & 0x00f00000) >> 5) | bit_num_int_l(state, 12, 17) |
          bit_num_int_l(state, 11, 18) | ((state & 0x000f0000) >> 7) | bit_num_int_l(state, 16, 23))

    t2 = (bit_num_int_l(state, 15, 0) | ((state & 0x0000f000) << 15) | bit_num_int_l(state, 20, 5) |
          bit_num_int_l(state, 19, 6) | ((state & 0x00000f00) << 13) | bit_num_int_l(state, 24, 11) |
          bit_num_int_l(state, 23, 12) | ((state & 0x000000f0) << 11) | bit_num_int_l(state, 28, 17) |
          bit_num_int_l(state, 27, 18) | ((state & 0x0000000f) << 9) | bit_num_int_l(state, 0, 23))

    lrgstate[0] = (t1 >> 24) & 0x000000ff
    lrgstate[1] = (t1 >> 16) & 0x000000ff
    lrgstate[2] = (t1 >> 8) & 0x000000ff
    lrgstate[3] = (t2 >> 24) & 0x000000ff
    lrgstate[4] = (t2 >> 16) & 0x000000ff
    lrgstate[5] = (t2 >> 8) & 0x000000ff

    # Key XOR
    for i in range(6):
        lrgstate[i] ^= key[i]

    # S-Box Permutation
    state = (s_box1[s_box_bit(lrgstate[0] >> 2)] << 28) | \
            (s_box2[s_box_bit(((lrgstate[0] & 0x03) << 4) | (lrgstate[1] >> 4))] << 24) | \
            (s_box3[s_box_bit(((lrgstate[1] & 0x0f) << 2) | (lrgstate[2] >> 6))] << 20) | \
            (s_box4[s_box_bit(lrgstate[2] & 0x3f)] << 16) | \
            (s_box5[s_box_bit(lrgstate[3] >> 2)] << 12) | \
            (s_box6[s_box_bit(((lrgstate[3] & 0x03) << 4) | (lrgstate[4] >> 4))] << 8) | \
            (s_box7[s_box_bit(((lrgstate[4] & 0x0f) << 2) | (lrgstate[5] >> 6))] << 4) | \
            s_box8[s_box_bit(lrgstate[5] & 0x3f)]

    # P-Box Permutation
    state = (bit_num_int_l(state, 15, 0) | bit_num_int_l(state, 6, 1) | bit_num_int_l(state, 19, 2) |
             bit_num_int_l(state, 20, 3) | bit_num_int_l(state, 28, 4) | bit_num_int_l(state, 11, 5) |
             bit_num_int_l(state, 27, 6) | bit_num_int_l(state, 16, 7) | bit_num_int_l(state, 0, 8) |
             bit_num_int_l(state, 14, 9) | bit_num_int_l(state, 22, 10) | bit_num_int_l(state, 25, 11) |
             bit_num_int_l(state, 4, 12) | bit_num_int_l(state, 17, 13) | bit_num_int_l(state, 30, 14) |
             bit_num_int_l(state, 9, 15) | bit_num_int_l(state, 1, 16) | bit_num_int_l(state, 7, 17) |
             bit_num_int_l(state, 23, 18) | bit_num_int_l(state, 13, 19) | bit_num_int_l(state, 31, 20) |
             bit_num_int_l(state, 26, 21) | bit_num_int_l(state, 2, 22) | bit_num_int_l(state, 8, 23) |
             bit_num_int_l(state, 18, 24) | bit_num_int_l(state, 12, 25) | bit_num_int_l(state, 29, 26) |
             bit_num_int_l(state, 5, 27) | bit_num_int_l(state, 21, 28) | bit_num_int_l(state, 10, 29) |
             bit_num_int_l(state, 3, 30) | bit_num_int_l(state, 24, 31))

    # Return the final state value
    return state


def des_key_setup(key: bytearray, schedule: list, mode: DESMode):
    key_rnd_shift = [1, 1, 2, 2, 2, 2, 2, 2, 1, 2, 2, 2, 2, 2, 2, 1]
    key_perm_c = [56, 48, 40, 32, 24, 16, 8, 0, 57, 49, 41, 33, 25, 17,
                  9, 1, 58, 50, 42, 34, 26, 18, 10, 2, 59, 51, 43, 35]
    key_perm_d = [62, 54, 46, 38, 30, 22, 14, 6, 61, 53, 45, 37, 29, 21,
                  13, 5, 60, 52, 44, 36, 28, 20, 12, 4, 27, 19, 11, 3]
    key_compression = [13, 16, 10, 23, 0, 4, 2, 27, 14, 5, 20, 9,
                       22, 18, 11, 3, 25, 7, 15, 6, 26, 19, 12, 1,
                       40, 51, 30, 36, 46, 54, 29, 39, 50, 44, 32, 47,
                       43, 48, 38, 55, 33, 52, 45, 41, 49, 35, 28, 31]

    # Permutated Choice #1 (copy the key in, ignoring parity bits).
    c = 0
    d = 0
    for i in range(28):
        c |= bit_num(key, key_perm_c[i], 31 - i)
        d |= bit_num(key, key_perm_d[i], 31 - i)

    # Generate the 16 subkeys.
    for i in range(16):
        c = ((c << key_rnd_shift[i]) | (c >> (28 - key_rnd_shift[i]))) & 0xfffffff0
        d = ((d << key_rnd_shift[i]) | (d >> (28 - key_rnd_shift[i]))) & 0xfffffff0

        # Decryption subkeys are reverse order of encryption subkeys
        to_gen = 15 - i if mode == DESMode.DES_DECRYPT else i

        # Initialize the array
        schedule[to_gen] = [0] * 6
        for j in range(24):
            schedule[to_gen][j // 8] |= bit_num_int_r(c, key_compression[j], 7 - (j % 8))
        for j in range(24, 48):
            schedule[to_gen][j // 8] |= bit_num_int_r(d, key_compression[j] - 27, 7 - (j % 8))
    return 0


def des_crypt(input_bytes: bytearray, key_schedule: list):
    state = [0, 0]

    # Initial Permutation
    ip(state, input_bytes)

    for idx in range(15):
        t = state[1]
        i = f(state[1], key_schedule[idx])
        state[1] = i ^ state[0]
        state[0] = t

    # Perform the final loop manually as it doesn't switch sides
    state[0] = f(state[1], key_schedule[15]) ^ state[0]

    # Inverse Initial Permutation
    # output_bytes = inv_ip(state, output_bytes)
    inv_ip(state, input_bytes)
    return input_bytes


KEY1 = b"!@#)(NHLiuy*$%^&"
KEY2 = b"123ZXC!@#)(*$%^&"
KEY3 = b"!@#)(*$%^&abcDEF"


def func_des(buff: bytearray, key: bytes, length: int) -> bytearray:
    schedule = [[0] * 6 for _ in range(16)]
    des_key_setup(bytearray(key), schedule, DESMode.DES_ENCRYPT)
    output = bytearray()
    for i in range(0, length, 8):
        output += des_crypt(buff[i:i + 8], schedule)
    return output


def func_ddes(buff: bytearray, key: bytes, length: int) -> bytearray:
    schedule = [[0] * 6 for _ in range(16)]
    des_key_setup(bytearray(key), schedule, DESMode.DES_DECRYPT)
    output = bytearray()
    for i in range(0, length, 8):
        output += des_crypt(buff[i:i + 8], schedule)
    return output


def lyric_decode(content: bytearray, length: int) -> bytearray:
    content = func_ddes(content, KEY1, length)
    content = func_des(content, KEY2, length)
    content = func_ddes(content, KEY3, length)
    return content




# ---------------------------------------------------------------------------
# QQ 音乐接口
# ---------------------------------------------------------------------------

_QQ_SEARCH_URL = "https://u6.y.qq.com/cgi-bin/musicu.fcg"
_QQ_LYRIC_URL = "https://c.y.qq.com/qqmusic/fcgi-bin/lyric_download.fcg"
_QQ_SIMPLE_LYRIC_URL = "https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg"
_QQ_MOBILE_UA = "QQMusic 20080508(android)"
_QQ_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
_QQ_HEADERS = {
    "Referer": "https://y.qq.com/",
    "Accept": "*/*",
}


def _extract_lyric_content(text: str) -> str:
    """从解密后的 QRC XML 中取出 LyricContent；不是 XML 就原样返回。"""
    if not text:
        return ""
    if "LyricContent" not in text:
        return text
    # 先用正则取原始属性值，保留歌词里的换行；ElementTree 会把属性换行折叠成空格。
    match = re.search(r'LyricContent\s*=\s*"([^"]*)"', text)
    if not match:
        match = re.search(r"LyricContent\s*=\s*'([^']*)'", text)
    if match:
        return html.unescape(match.group(1))
    try:
        root = ET.fromstring(text)
        for node in root.iter():
            if node.tag.rsplit("}", 1)[-1] == "Lyric_1":
                content = node.attrib.get("LyricContent")
                if content:
                    return content
    except (ET.ParseError, TypeError, ValueError):
        pass
    return text


def _looks_like_lyrics(text: str) -> bool:
    if not text:
        return False
    return ("[" in text and "]" in text) or "<Lyric_1" in text


def decrypt_qrc_text(text: str) -> Optional[str]:
    """解密接口返回的十六进制 QRC 文本；不是加密内容时返回 None。"""
    clean = (text or "").strip()
    if not clean or len(clean) % 2:
        return None
    if not re.fullmatch(r"[0-9A-Fa-f]+", clean):
        return None
    try:
        data = bytearray.fromhex(clean)
        if len(data) % 8:
            return None
        plain = lyric_decode(data, len(data))
        inflated = zlib.decompress(bytes(plain))
        result = inflated.decode("utf-8-sig", "replace")
    except Exception:
        return None
    return _extract_lyric_content(result)


def _decode_lyric_field(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    decrypted = decrypt_qrc_text(raw)
    if decrypted:
        return decrypted
    if _looks_like_lyrics(raw):
        return _extract_lyric_content(raw)
    return ""


def _extract_cdata(text: str, tag: str) -> str:
    match = re.search(
        r"<" + re.escape(tag) + r"\b[^>]*>(.*?)</" + re.escape(tag) + r">",
        text,
        re.S,
    )
    if not match:
        return ""
    body = match.group(1)
    cdata = re.search(r"<!\[CDATA\[(.*?)\]\]>", body, re.S)
    return (cdata.group(1) if cdata else body).strip()


def parse_qq_lyric_response(text: str) -> Tuple[str, str]:
    """解析 lyric_download.fcg 返回，得到 (逐字/原文歌词, 翻译)。"""
    if not text:
        return "", ""
    cleaned = text.replace("<!--", "").replace("-->", "")
    original = _decode_lyric_field(_extract_cdata(cleaned, "content"))
    translation = _decode_lyric_field(_extract_cdata(cleaned, "contentts"))
    # contentroma 暂不内嵌
    return original, translation


def _clean_search_text(value: Any) -> str:
    text = str(value or "")
    text = re.sub(r"</?em>", "", text).strip()
    return html.unescape(text)


def _normalize_name(value: str) -> str:
    text = unicodedata.normalize("NFKC", value or "").lower()
    text = text.replace("’", "'").replace("‘", "'")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _name_base(value: str) -> str:
    text = value
    for sep in ("(", "[", "（", "【"):
        if sep in text:
            text = text.split(sep, 1)[0]
    text = re.split(r"\s+-\s+", text, 1)[0]
    return text.strip()


def _name_similarity(a: str, b: str) -> float:
    a = _normalize_name(a)
    b = _normalize_name(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if a in b or b in a:
        return min(len(a), len(b)) / max(len(a), len(b))
    return difflib.SequenceMatcher(None, a, b).ratio()


def _artist_similarity(track_artists: List[str], candidate_artists: List[str]) -> float:
    track_artists = [a for a in track_artists if a]
    candidate_artists = [a for a in candidate_artists if a]
    if not track_artists or not candidate_artists:
        return 0.5
    normalized = {_normalize_name(a) for a in track_artists}
    if normalized & {
        "群星", "various", "various artists", "unknown artist", "未知歌手",
    }:
        return 0.85
    scores = []
    for artist in track_artists:
        best = max(
            (_name_similarity(artist, other) for other in candidate_artists),
            default=0.0,
        )
        scores.append(best)
    strong = sum(1 for score in scores if score >= 0.8)
    if strong:
        return 1.0 if strong == len(scores) else 0.85
    return sum(scores) / len(scores)


def _duration_score(track_ms: int, candidate_ms: int) -> float:
    if not track_ms or not candidate_ms:
        return 0.5
    diff = abs(track_ms - candidate_ms)
    if diff <= 1500:
        return 1.0
    if diff <= 4000:
        return 0.8
    if diff <= 8000:
        return 0.45
    if diff <= 15000:
        return 0.15
    return 0.0


def _album_score(track_album: str, candidate_album: str) -> float:
    if not track_album or not candidate_album:
        return 0.5
    return max(
        _name_similarity(track_album, candidate_album),
        _name_similarity(_name_base(track_album), _name_base(candidate_album)),
    )


def score_qq_song(
    track: Dict[str, Any], candidate: Dict[str, Any]
) -> float:
    title_score = max(
        _name_similarity(track.get("title", ""), candidate.get("title", "")),
        _name_similarity(
            _name_base(track.get("title", "")),
            _name_base(candidate.get("title", "")),
        ),
    )
    artist_score = _artist_similarity(
        track.get("artists", []), candidate.get("artists", [])
    )
    duration_score = _duration_score(
        int(track.get("duration_ms") or 0),
        int(candidate.get("duration_ms") or 0),
    )
    album_score = _album_score(
        track.get("album", ""), candidate.get("album", "")
    )
    total = (
        title_score * 0.55 +
        artist_score * 0.25 +
        duration_score * 0.15 +
        album_score * 0.05
    )
    if title_score < 0.5:
        total -= 0.15
    if artist_score < 0.5:
        total -= 0.25
    return total


class QQMusicLyricsClient:
    """QQ 音乐搜索与歌词客户端（复用插件的 aiohttp session）。"""

    def __init__(self, session: aiohttp.ClientSession):
        self.session = session

    async def _post_json(self, url: str, payload: Dict[str, Any],
                         headers: Dict[str, str]) -> Optional[Dict[str, Any]]:
        try:
            async with self.session.post(
                url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=15, sock_connect=5),
            ) as response:
                if response.status != 200:
                    return None
                return await response.json(content_type=None)
        except Exception:
            return None

    async def _search_mobile(self, keyword: str) -> List[Dict[str, Any]]:
        request_key = (
            "music.search.SearchCgiService.DoSearchForQQMusicMobile"
        )
        payload = {
            "comm": {
                "ct": "11",
                "v": "20080508",
                "tmeLoginType": "0",
                "tmeLoginMethod": "0",
            },
            request_key: {
                "module": "music.search.SearchCgiService",
                "method": "DoSearchForQQMusicMobile",
                "param": {
                    "query": keyword,
                    "highlight": 1,
                    "searchid": "",
                    "sub_searchid": 0,
                    "search_type": 0,
                    "nqc_flag": 0,
                    "sin": 0,
                    "ein": 30,
                    "page_num": 1,
                    "num_per_page": 30,
                    "cat": 2,
                    "grp": 1,
                    "remoteplace": "",
                    "from": "",
                    "multi_zhida": 1,
                    "sem": 0,
                    "related_data": "",
                    "ambi_data": "",
                },
            },
        }
        headers = {
            "User-Agent": _QQ_MOBILE_UA,
            "Content-Type": "application/x-www-form-urlencoded",
            **_QQ_HEADERS,
        }
        data = await self._post_json(_QQ_SEARCH_URL, payload, headers)
        if not isinstance(data, dict):
            return []
        node = data.get(request_key)
        if not isinstance(node, dict):
            return []
        body = ((node.get("data") or {}).get("body") or {})
        songs = body.get("item_song") or []
        if not songs:
            songs = ((body.get("song") or {}).get("list") or [])
        return self._parse_song_list(songs)

    async def _search_desktop(self, keyword: str) -> List[Dict[str, Any]]:
        payload = {
            "req_1": {
                "method": "DoSearchForQQMusicDesktop",
                "module": "music.search.SearchCgiService",
                "param": {
                    "num_per_page": "20",
                    "page_num": "1",
                    "query": keyword,
                    "search_type": 0,
                },
            }
        }
        headers = {
            "User-Agent": _QQ_DESKTOP_UA,
            "Content-Type": "application/json",
            **_QQ_HEADERS,
        }
        data = await self._post_json(_QQ_SEARCH_URL, payload, headers)
        if not isinstance(data, dict):
            return []
        node = data.get("req_1")
        if not isinstance(node, dict):
            return []
        body = ((node.get("data") or {}).get("body") or {})
        songs = ((body.get("song") or {}).get("list") or [])
        return self._parse_song_list(songs)

    async def _search_legacy(self, keyword: str) -> List[Dict[str, Any]]:
        """QQ 音乐旧版搜索入口，移动端被风控时作为兜底。"""
        url = "https://c.y.qq.com/soso/fcgi-bin/client_search_cp"
        params = {
            "w": keyword,
            "format": "json",
            "p": 1,
            "n": 30,
            "aggr": 1,
            "cr": 1,
            "new_json": 1,
        }
        headers = {
            "User-Agent": _QQ_DESKTOP_UA,
            **_QQ_HEADERS,
        }
        try:
            async with self.session.get(
                url,
                params=params,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=15, sock_connect=5),
            ) as response:
                if response.status != 200:
                    return []
                data = await response.json(content_type=None)
        except Exception:
            return []
        if not isinstance(data, dict):
            return []
        songs = ((data.get("data") or {}).get("song") or {}).get("list") or []
        return self._parse_song_list(songs)

    @staticmethod
    def _parse_song_list(songs: Any) -> List[Dict[str, Any]]:
        if not isinstance(songs, list):
            return []
        parsed: List[Dict[str, Any]] = []
        for song in songs:
            if not isinstance(song, dict):
                continue
            item = QQMusicLyricsClient._parse_song(song)
            if item:
                parsed.append(item)
            group = song.get("grp") or song.get("group") or []
            if isinstance(group, list):
                for sub in group:
                    if not isinstance(sub, dict):
                        continue
                    sub_item = QQMusicLyricsClient._parse_song(sub)
                    if sub_item:
                        parsed.append(sub_item)
        return parsed

    @staticmethod
    def _parse_song(song: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        song_id = str(song.get("id") or song.get("songid") or "").strip()
        mid = str(song.get("mid") or "").strip()
        if not song_id and not mid:
            return None
        title = _clean_search_text(song.get("title") or song.get("name"))
        singers = []
        for singer in song.get("singer") or []:
            if isinstance(singer, dict):
                name = _clean_search_text(singer.get("name"))
                if name:
                    singers.append(name)
        album = ""
        album_obj = song.get("album")
        if isinstance(album_obj, dict):
            album = _clean_search_text(
                album_obj.get("title") or album_obj.get("name")
            )
        try:
            interval = int(song.get("interval") or 0)
        except (TypeError, ValueError):
            interval = 0
        return {
            "id": song_id,
            "mid": mid,
            "title": title,
            "artists": singers,
            "album": album,
            "duration_ms": interval * 1000,
        }

    async def search(self, keyword: str) -> List[Dict[str, Any]]:
        keyword = (keyword or "").strip()
        if not keyword:
            return []
        results = await self._search_mobile(keyword)
        if results:
            return results
        results = await self._search_desktop(keyword)
        if results:
            return results
        return await self._search_legacy(keyword)

    async def find_best_song(
        self, title: str, artists: List[str], album: str, duration_ms: int
    ) -> Optional[Dict[str, Any]]:
        artists_text = " ".join(a for a in artists if a)
        variants = []
        for parts in (
            (title, artists_text, album),
            (title, artists_text),
            (title,),
        ):
            query = " ".join(p for p in parts if p).strip()
            if query and query not in variants:
                variants.append(query)

        track = {
            "title": title,
            "artists": artists,
            "album": album,
            "duration_ms": duration_ms,
        }
        best: Optional[Dict[str, Any]] = None
        best_score = 0.0
        for query in variants:
            results = await self.search(query)
            for candidate in results:
                score = score_qq_song(track, candidate)
                if score > best_score:
                    best_score = score
                    best = candidate
            if best is not None and best_score >= 0.72:
                return best
        return best if best_score >= 0.62 else None

    async def fetch_lyrics(self, song: Dict[str, Any]) -> Tuple[str, str]:
        """获取 QQ 音乐歌词，返回 (原文 QRC/LRC, 翻译 LRC)。"""
        song_id = str(song.get("id") or "").strip()
        mid = str(song.get("mid") or "").strip()
        if song_id:
            data = await self._fetch_qrc(song_id)
            if data[0] or data[1]:
                return data
        if mid:
            return await self._fetch_simple_lrc(mid)
        return "", ""

    async def _fetch_qrc(self, song_id: str) -> Tuple[str, str]:
        payload = {
            "version": "15",
            "miniversion": "82",
            "lrctype": "4",
            "musicid": song_id,
        }
        headers = {
            "User-Agent": _QQ_DESKTOP_UA,
            "Content-Type": "application/x-www-form-urlencoded",
            **_QQ_HEADERS,
        }
        try:
            async with self.session.post(
                _QQ_LYRIC_URL,
                data=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=15, sock_connect=5),
            ) as response:
                if response.status != 200:
                    return "", ""
                text = await response.text(errors="ignore")
        except Exception:
            return "", ""
        return parse_qq_lyric_response(text)

    async def _fetch_simple_lrc(self, song_mid: str) -> Tuple[str, str]:
        payload = {
            "callback": "MusicJsonCallback_lrc",
            "pcachetime": "0",
            "songmid": song_mid,
            "g_tk": "5381",
            "jsonpCallback": "MusicJsonCallback_lrc",
            "loginUin": "0",
            "hostUin": "0",
            "format": "jsonp",
            "inCharset": "utf8",
            "outCharset": "utf8",
            "notice": "0",
            "platform": "yqq",
            "needNewCode": "0",
        }
        headers = {
            "User-Agent": _QQ_DESKTOP_UA,
            "Content-Type": "application/x-www-form-urlencoded",
            **_QQ_HEADERS,
        }
        try:
            async with self.session.post(
                _QQ_SIMPLE_LYRIC_URL,
                data=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=15, sock_connect=5),
            ) as response:
                if response.status != 200:
                    return "", ""
                text = await response.text(errors="ignore")
        except Exception:
            return "", ""
        match = re.search(r"\{.*\}", text, re.S)
        if not match:
            return "", ""
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            return "", ""
        original = data.get("lyric") or ""
        translation = data.get("trans") or ""
        try:
            original = base64.b64decode(original).decode("utf-8", "replace")
        except Exception:
            original = ""
        try:
            translation = base64.b64decode(translation).decode("utf-8", "replace")
        except Exception:
            translation = ""
        return original, translation
