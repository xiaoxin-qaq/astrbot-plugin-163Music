import os
import re
import time
import random
import sys
import gzip
import platform
import hashlib
import zipfile
import lzma
import base64
import xml.etree.ElementTree as ET
import aiohttp
import asyncio
import shutil
import subprocess
import urllib.parse
import json
import struct
import zlib
from typing import Dict, Any, Optional, List, Tuple

try:
    import imageio_ffmpeg
except ImportError:
    imageio_ffmpeg = None

try:
    import qrcode
except ImportError:
    qrcode = None

try:
    from .netease_crypto import (
        decrypt_ncm_file,
        eapi_decrypt_response,
        eapi_encrypt_request,
        is_ncm_file,
        weapi_encrypt,
    )
except ImportError:
    from netease_crypto import (
        decrypt_ncm_file,
        eapi_decrypt_response,
        eapi_encrypt_request,
        is_ncm_file,
        weapi_encrypt,
    )

try:
    from .qqmusic_direct import QQMusicDirectAPI
except ImportError:
    from qqmusic_direct import QQMusicDirectAPI

from astrbot.api import star, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.core.message.message_event_result import MessageChain
from astrbot.api.message_components import Plain, Image, Record, File

# 音质从高到低排列：jymaster 超清母带 / dolby 杜比全景声 / vivid 臻音全景声 /
# sky 沉浸环绕声 / jyeffect 高清环绕声 / hires Hi-Res / lossless 无损 /
# exhigh 极高 / higher 较高 / standard 标准
QUALITY_LADDER = [
    "jymaster", "dolby", "vivid", "sky", "jyeffect",
    "hires", "lossless", "exhigh", "higher", "standard",
]
# 无 VIP 时可回退的音质
FREE_QUALITIES = ("lossless", "exhigh", "higher", "standard")
# 无 YRC 逐字歌词时，从 AMLL TTML 数据库补逐字歌词（与 b-music 相同来源）
AMLL_TTML_MIRRORS = (
    "https://cdn.jsdelivr.net/gh/amll-dev/amll-ttml-db@main/ncm-lyrics/",
    "https://fastly.jsdelivr.net/gh/amll-dev/amll-ttml-db@main/ncm-lyrics/",
    "https://cdn.jsdmirror.com/gh/amll-dev/amll-ttml-db@main/ncm-lyrics/",
    "https://raw.githubusercontent.com/amll-dev/amll-ttml-db/main/ncm-lyrics/",
)
# 点歌会话 1 分 50 秒无新操作时收尾，赶在 QQ 2 分钟撤回窗口内
POINT_SONG_IDLE_SECONDS = 110
POINT_SONG_STAGES = ("platform", "type", "artist", "song")

# 下载会话 100 秒没有新的点歌/下载操作时自动收尾
DOWNLOAD_IDLE_SECONDS = 100
DOWNLOAD_STAGES = ("track", "dl_type", "dl_artist", "playlist", "qqdl_type", "qqdl_artist")

# 音质等级的中文名（展示用，附赠猫娘理解）
QUALITY_NAMES = {
    "jymaster": "超清母带",
    "dolby": "杜比全景声",
    "vivid": "臻音全景声",
    "sky": "沉浸环绕声",
    "jyeffect": "高清环绕声",
    "hires": "Hi-Res",
    "lossless": "无损",
    "exhigh": "极高",
    "higher": "较高",
    "standard": "标准",
}

# ---------- QQ 音乐（企鹅音乐） ----------
PLATFORM_NAMES = {
    "netease": "网易云",
    "qq": "企鹅音乐",
}
# QQ 音乐音质从高到低
QQ_QUALITY_LADDER = ["master", "hires", "lossless", "high", "standard"]
# QQ 音乐音质中文名（展示用）
QQ_QUALITY_NAMES = {
    "master": "臻品母带",
    "hires": "Hi-Res",
    "lossless": "无损",
    "high": "320k",
    "standard": "128k",
}


def _qq_unavailable_hint(info: Dict[str, Any]) -> str:
    """把 QQ 音乐接口的失败信息翻译成能看懂的提示。"""
    code = (info or {}).get("code")
    if code in (1000, 104400, 104401):
        return "QQ 音乐登录已失效，请用 /login 重新扫码登录"
    if code == 104003:
        return "歌曲当前不可播放（版权 / VIP / 地区限制）"
    if code == 2001:
        return "QQ 音乐触发风控，需要登录或稍后再试"
    if code:
        return f"QQ 音乐接口返回 code={code}"
    return "QQ 音乐没有返回播放链接（可能是版权 / VIP 限制）"


# fee：0 免费 / 1 VIP / 4 购买专辑 / 8 低音质免费
_FEE_HINTS = {
    1: "VIP 专属",
    4: "需要购买专辑",
    8: "仅低音质可听",
}


def _audio_unavailable_hint(info: Dict[str, Any]) -> str:
    """把网易云 /song/url 的空链接翻译成能看懂的失败原因。"""
    code = (info or {}).get("code")
    fee = (info or {}).get("fee")
    if code in (301, 401, -462):
        return "接口要求登录，先 /login 扫码登录"
    if fee in _FEE_HINTS:
        return f"{_FEE_HINTS[fee]}，当前账号拿不到播放链接"
    if code and code != 200:
        return f"接口返回 code={code}"
    return "接口没有返回播放链接（可能是版权/地区限制）"

# LRC 时间标签：[mm:ss]、[mm:ss.xx]、[mm:ss.xxx]、[mm:ss:xx]
_LRC_TIMESTAMP_RE = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")


def _lrc_timestamp_ms(match) -> int:
    minutes = int(match.group(1))
    seconds = int(match.group(2))
    fraction = match.group(3) or "0"
    if len(fraction) == 1:
        fraction += "00"
    elif len(fraction) == 2:
        fraction += "0"
    else:
        fraction = fraction[:3]
    return (minutes * 60 + seconds) * 1000 + int(fraction)


def _is_lrc_credit_json_line(line: str) -> bool:
    """新版歌词接口会在 lrc / yrc 顶部塞入角色信息 JSON 行，不能当歌词。"""
    stripped = (line or "").strip()
    if not stripped.startswith("{"):
        return False
    try:
        obj = json.loads(stripped)
    except (TypeError, ValueError):
        return False
    return isinstance(obj, dict) and "t" in obj and "c" in obj


def _clean_lrc_text(text: str) -> str:
    lines = []
    for line in (text or "").splitlines():
        if _is_lrc_credit_json_line(line):
            continue
        lines.append(line)
    return "\n".join(lines).strip()


def _drop_empty_lrc_lines(text: str) -> str:
    """去掉只有时间戳没有歌词的空行，避免播放器显示连续空行/留口。"""
    out: List[str] = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        matches = list(_LRC_TIMESTAMP_RE.finditer(stripped))
        if matches:
            body = _LRC_TIMESTAMP_RE.sub("", stripped)
            body = _LRC_WORD_TAG_RE.sub("", body).strip()
            if not body or set(body) <= {"/"}:
                continue
        out.append(line)
    return "\n".join(out).strip()


def _merge_lrc_lyrics(original: str, translation: str = "") -> str:
    """把翻译按时间轴并进原文，得到播放器可直接显示的双语 LRC。"""
    original = _drop_empty_lrc_lines(_clean_lrc_text(original))
    translation = _drop_empty_lrc_lines(_clean_lrc_text(translation))
    if not original:
        return translation
    if not translation:
        return original

    translated_lines: Dict[int, List[str]] = {}
    for line in translation.splitlines():
        matches = list(_LRC_TIMESTAMP_RE.finditer(line))
        if not matches:
            continue
        text = _LRC_TIMESTAMP_RE.sub("", line).strip()
        if not text:
            continue
        for m in matches:
            bucket = translated_lines.setdefault(_lrc_timestamp_ms(m), [])
            if text not in bucket:
                bucket.append(text)

    if not translated_lines:
        return f"{original}\n\n{translation}"

    merged: List[str] = []
    matched = False
    for line in original.splitlines():
        matches = list(_LRC_TIMESTAMP_RE.finditer(line))
        if not matches:
            merged.append(line)
            continue
        text = _LRC_TIMESTAMP_RE.sub("", line).strip()
        if not text:
            merged.append(line)
            continue
        extra: List[str] = []
        for m in matches:
            for translated in translated_lines.get(_lrc_timestamp_ms(m), []):
                if translated and translated not in text and translated not in extra:
                    extra.append(translated)
        if extra:
            line = f"{line.rstrip()}  {' / '.join(extra)}"
            matched = True
        merged.append(line)
    if not matched:
        return f"{original}\n\n{translation}"
    return "\n".join(merged).strip()


_YRC_LINE_RE = re.compile(r"^\[(\d+),(\d+)\](.*)$")
_YRC_WORD_META_RE = re.compile(r"\((\d+),(\d+),(-?\d+)\)")


def _format_lrc_time(ms: int) -> str:
    ms = max(0, int(ms))
    minutes, rem = divmod(ms, 60000)
    seconds, millis = divmod(rem, 1000)
    return f"{minutes:02d}:{seconds:02d}.{millis // 10:02d}"


def _lrc_timed_texts(text: str) -> List[Tuple[int, str]]:
    """解析普通 LRC，返回按时间排序的 (毫秒, 文本)。"""
    result: List[Tuple[int, str]] = []
    for line in _clean_lrc_text(text).splitlines():
        matches = list(_LRC_TIMESTAMP_RE.finditer(line))
        if not matches:
            continue
        lyric = _LRC_TIMESTAMP_RE.sub("", line).strip()
        if not lyric or set(lyric) <= {"/"}:
            continue
        for match in matches:
            result.append((_lrc_timestamp_ms(match), lyric))
    result.sort(key=lambda item: item[0])
    return result


_LRC_WORD_TAG_RE = re.compile(r"<\d{1,3}:\d{1,2}(?:[.:]\d{1,3})?>")


def _lyric_metrics(text: str) -> Tuple[int, int, int]:
    """返回 (有内容的行数, 逐字标记数, 最后一个歌词时间/毫秒)。"""
    line_count = 0
    word_count = 0
    last_ms = 0
    for line in (text or "").splitlines():
        matches = list(_LRC_TIMESTAMP_RE.finditer(line))
        if not matches:
            continue
        plain = _LRC_TIMESTAMP_RE.sub("", line)
        tags = _LRC_WORD_TAG_RE.findall(plain)
        word_count += len(tags)
        plain = _LRC_WORD_TAG_RE.sub("", plain).strip()
        if not plain:
            continue
        line_count += 1
        last_ms = max(last_ms, max(_lrc_timestamp_ms(m) for m in matches))
    return line_count, word_count, last_ms


def _lyric_is_complete(text: str, duration_ms: int = 0,
                       require_words: bool = True) -> bool:
    """判断歌词是否完整：至少几行、有逐字标记，且覆盖到歌曲后段。"""
    line_count, word_count, last_ms = _lyric_metrics(text)
    if line_count < 3:
        return False
    if require_words and word_count <= line_count:
        return False
    if duration_ms and duration_ms > 0:
        if last_ms < int(duration_ms * 0.6):
            return False
    return True


def _lyric_quality(text: str, duration_ms: int = 0) -> Tuple[int, float, int, int]:
    """候选歌词排序依据：逐字 > 覆盖度 > 行数 > 逐字数量。"""
    line_count, word_count, last_ms = _lyric_metrics(text)
    coverage = 1.0
    if duration_ms and duration_ms > 0:
        coverage = min(1.0, last_ms / duration_ms)
    return (
        1 if line_count and word_count > line_count else 0,
        coverage,
        line_count,
        word_count,
    )


def _parse_yrc_lines(text: str) -> List[Tuple[int, int, List[Tuple[int, int, str]]]]:
    """解析网易云 YRC 逐字歌词：[行开始,行时长](字开始,字时长,标记)字。"""
    result: List[Tuple[int, int, List[Tuple[int, int, str]]]] = []
    for raw_line in (text or "").splitlines():
        match = _YRC_LINE_RE.match(raw_line.strip())
        if not match:
            continue
        line_start = int(match.group(1))
        line_duration = int(match.group(2))
        rest = match.group(3)
        metas = list(_YRC_WORD_META_RE.finditer(rest))
        words: List[Tuple[int, int, str]] = []
        for index, meta in enumerate(metas):
            word_end = metas[index + 1].start() if index + 1 < len(metas) else len(rest)
            word = rest[meta.end():word_end]
            if not word:
                continue
            words.append((int(meta.group(1)), int(meta.group(2)), word))
        if not words:
            plain = _YRC_WORD_META_RE.sub("", rest).strip()
            if plain:
                words.append((line_start, line_duration, plain))
        result.append((line_start, line_duration, words))
    result.sort(key=lambda item: item[0])
    return result


def _render_enhanced_lrc(
    lines: List[Tuple[int, int, List[Tuple[int, int, str]]]],
    translation: str = "",
) -> str:
    """把逐字行渲染成增强型 LRC（A2）：[行时间]<字时间>字...。"""
    if not lines:
        return ""

    translations = _lrc_timed_texts(translation)
    translation_buckets: Dict[int, List[str]] = {}
    for time_ms, text in translations:
        bucket = translation_buckets.setdefault(time_ms, [])
        if text not in bucket:
            bucket.append(text)
    translation_times = sorted(translation_buckets)

    def nearest_translation(time_ms: int) -> str:
        if not translation_times:
            return ""
        # 二分查找最近时间点，容忍 YRC 与 LRC 之间 10ms 左右的取整差。
        import bisect
        pos = bisect.bisect_left(translation_times, time_ms)
        candidates: List[int] = []
        if pos < len(translation_times):
            candidates.append(translation_times[pos])
        if pos > 0:
            candidates.append(translation_times[pos - 1])
        best_time = min(candidates, key=lambda value: abs(value - time_ms))
        if abs(best_time - time_ms) > 250:
            return ""
        return " / ".join(translation_buckets[best_time])

    output: List[str] = []
    for line_start, line_duration, words in lines:
        if not words:
            line_body = ""
        else:
            line_body = ""
            for word_start, _word_duration, word in words:
                line_body += f"<{_format_lrc_time(word_start)}>{word}"
        translated = nearest_translation(line_start)
        if translated and translated not in line_body:
            line_body += f"  {translated}"
        if line_body.strip():
            output.append(f"[{_format_lrc_time(line_start)}]{line_body}")
        # 空行（只有时间戳）不写入，避免播放器留空
    return "\n".join(output).strip()


def _build_enhanced_lrc(yrc_text: str, translation: str = "") -> str:
    """把网易云 YRC 转成增强型 LRC。"""
    return _render_enhanced_lrc(_parse_yrc_lines(yrc_text), translation)


_QRC_LINE_RE = re.compile(r"^\[(\d+),(\d+)\](.*)$", re.MULTILINE)
_QRC_WORD_META_RE = re.compile(r"\((\d+),(\d+)\)")


def _parse_qrc_lines(text: str) -> List[Tuple[int, int, List[Tuple[int, int, str]]]]:
    """解析 QQ 音乐 QRC 逐字歌词：字(开始,时长)字(开始,时长)...。"""
    result: List[Tuple[int, int, List[Tuple[int, int, str]]]] = []
    for raw_line in (text or "").splitlines():
        match = _QRC_LINE_RE.match(raw_line.strip())
        if not match:
            continue
        line_start = int(match.group(1))
        line_duration = int(match.group(2))
        rest = match.group(3)
        words: List[Tuple[int, int, str]] = []
        pos = 0
        for meta in _QRC_WORD_META_RE.finditer(rest):
            word = rest[pos:meta.start()]
            if word:
                words.append((int(meta.group(1)), int(meta.group(2)), word))
            pos = meta.end()
        if pos < len(rest):
            tail = rest[pos:]
            if tail:
                if words:
                    first, duration, last_word = words[-1]
                    words[-1] = (first, duration, last_word + tail)
                else:
                    words.append((line_start, line_duration, tail))
        result.append((line_start, line_duration, words))
    result.sort(key=lambda item: item[0])
    return result


def _build_enhanced_lrc_from_qrc(qrc_text: str, translation: str = "") -> str:
    """把 QQ 音乐 QRC 转成增强型 LRC。"""
    return _render_enhanced_lrc(_parse_qrc_lines(qrc_text), translation)


def _xml_local_name(name: str) -> str:
    return name.rsplit("}", 1)[-1] if "}" in name else name


def _xml_attr(element, local_name: str) -> str:
    for key, value in element.attrib.items():
        if _xml_local_name(key) == local_name:
            return value
    return ""


def _ttml_time_ms(value: str) -> Optional[int]:
    text = (value or "").strip()
    if not text:
        return None
    multiplier = 1000.0
    lowered = text.lower()
    if lowered.endswith("ms"):
        text = text[:-2]
        multiplier = 1.0
    elif lowered.endswith("s"):
        text = text[:-1]
    try:
        if ":" in text:
            seconds = 0.0
            for part in text.split(":"):
                seconds = seconds * 60 + float(part)
            return int(round(seconds * 1000))
        return int(round(float(text) * multiplier))
    except ValueError:
        return None


def _ttml_pick_translation(spans: List[Tuple[str, str]]) -> str:
    best_text = ""
    best_rank = -1
    for lang, text in spans:
        if not text:
            continue
        code = (lang or "").lower().replace("_", "-")
        if code in ("zh", "zh-cn", "zh-sg") or code.startswith("zh-hans"):
            rank = 100
        elif code.startswith("zh"):
            rank = 80
        elif not code:
            rank = 10
        else:
            rank = 0
        if rank > best_rank:
            best_text = text
            best_rank = rank
    return best_text.strip()


def _build_enhanced_lrc_from_ttml(ttml_text: str, fallback_translation: str = "") -> str:
    """把 AMLL TTML（逐字 span）转成增强型 LRC，供 /163下载 内嵌。"""
    try:
        root = ET.fromstring(ttml_text)
    except (ET.ParseError, TypeError, ValueError):
        return ""

    body = next(
        (node for node in root.iter() if _xml_local_name(node.tag) == "body"),
        None,
    )
    if body is None:
        return ""
    divs = [node for node in list(body) if _xml_local_name(node.tag) == "div"]

    def has_word_spans(p_node) -> bool:
        for child in list(p_node):
            if _xml_local_name(child.tag) != "span":
                continue
            role = _xml_attr(child, "role").strip().lower()
            if not role and _xml_attr(child, "begin"):
                return True
        return False

    chosen = None
    for div in divs:
        paragraphs = [
            node for node in div.iter()
            if _xml_local_name(node.tag) == "p"
        ]
        if any(has_word_spans(node) for node in paragraphs):
            chosen = div
            break
    if chosen is None:
        chosen = divs[0] if divs else body

    fallback_buckets: Dict[int, List[str]] = {}
    for time_ms, text in _lrc_timed_texts(fallback_translation):
        bucket = fallback_buckets.setdefault(time_ms, [])
        if text not in bucket:
            bucket.append(text)
    fallback_times = sorted(fallback_buckets)

    def nearest_fallback(time_ms: int) -> str:
        if not fallback_times:
            return ""
        import bisect
        pos = bisect.bisect_left(fallback_times, time_ms)
        candidates = []
        if pos < len(fallback_times):
            candidates.append(fallback_times[pos])
        if pos > 0:
            candidates.append(fallback_times[pos - 1])
        best_time = min(candidates, key=lambda value: abs(value - time_ms))
        if abs(best_time - time_ms) > 250:
            return ""
        return " / ".join(fallback_buckets[best_time])

    output: List[str] = []
    for paragraph in chosen.iter():
        if _xml_local_name(paragraph.tag) != "p":
            continue
        p_start = _ttml_time_ms(_xml_attr(paragraph, "begin")) or 0
        p_end = _ttml_time_ms(_xml_attr(paragraph, "end"))
        words: List[Tuple[int, int, str]] = []
        translation_spans: List[Tuple[str, str]] = []
        explicit_word_times = False
        pending_text = paragraph.text or ""
        for child in list(paragraph):
            if _xml_local_name(child.tag) != "span":
                pending_text += "".join(child.itertext()) + (child.tail or "")
                continue
            role = _xml_attr(child, "role").strip().lower()
            span_text = "".join(child.itertext())
            tail = child.tail or ""
            if role in ("x-translation", "translation"):
                if span_text.strip():
                    translation_spans.append(
                        ((_xml_attr(child, "lang") or ""), span_text.strip())
                    )
                pending_text += tail
                continue
            if role in ("x-roman", "roman", "x-bg", "bg"):
                pending_text += tail
                continue
            if role:
                pending_text += tail
                continue
            begin = _ttml_time_ms(_xml_attr(child, "begin"))
            end = _ttml_time_ms(_xml_attr(child, "end"))
            if begin is None:
                begin = p_start
            else:
                explicit_word_times = True
            if end is None:
                end = p_end if p_end is not None else begin
            text = (pending_text + span_text) if pending_text.strip() else span_text
            pending_text = tail
            if text:
                words.append((begin, max(0, end - begin), text))

        if pending_text.strip() and words:
            last_start, last_duration, last_text = words[-1]
            words[-1] = (last_start, last_duration, last_text + pending_text)
        if words and not explicit_word_times:
            combined = "".join(text for _begin, _duration, text in words)
            words = [
                (p_start, max(0, (p_end or p_start) - p_start), combined)
            ]
        if not words:
            plain = pending_text.strip()
            if plain:
                words.append((p_start, max(0, (p_end or p_start) - p_start), plain))
        if not words:
            continue

        line_body = "".join(
            f"<{_format_lrc_time(begin)}>{text}"
            for begin, _duration, text in words
        )
        translation = _ttml_pick_translation(translation_spans)
        if not translation:
            translation = nearest_fallback(p_start)
        if translation and translation not in line_body:
            line_body += f"  {translation}"
        output.append(f"[{_format_lrc_time(p_start)}]{line_body}")
    return "\n".join(output).strip()


def _id3_synchsafe_decode(data: bytes) -> int:
    value = 0
    for byte in data:
        value = (value << 7) | (byte & 0x7F)
    return value


def _id3_synchsafe_encode(value: int) -> bytes:
    return bytes((
        (value >> 21) & 0x7F,
        (value >> 14) & 0x7F,
        (value >> 7) & 0x7F,
        value & 0x7F,
    ))


def _id3_text_end(data: bytes, encoding: int) -> int:
    if encoding in (0, 3):
        pos = data.find(b"\x00")
        return len(data) if pos < 0 else pos
    start = 2 if encoding == 1 and data[:2] in (b"\xff\xfe", b"\xfe\xff") else 0
    pos = start
    while pos + 1 < len(data):
        if data[pos:pos + 2] == b"\x00\x00":
            return pos
        pos += 2
    return len(data)


def _id3_decode_text(data: bytes, encoding: int) -> str:
    raw = data[:_id3_text_end(data, encoding)]
    try:
        if encoding == 0:
            return raw.decode("latin-1")
        if encoding == 1:
            if raw[:2] == b"\xff\xfe":
                return raw[2:].decode("utf-16-le")
            if raw[:2] == b"\xfe\xff":
                return raw[2:].decode("utf-16-be")
            return raw.decode("utf-16-le")
        if encoding == 2:
            return raw.decode("utf-16-be")
        if encoding == 3:
            return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("utf-8", "replace")
    return ""


def _id3_txxx_description(payload: bytes) -> str:
    if not payload:
        return ""
    return _id3_decode_text(payload[1:], payload[0]).strip()


def _id3_parse_frames(body: bytes, version: int) -> List[Tuple[bytes, bytes, bytes]]:
    frames: List[Tuple[bytes, bytes, bytes]] = []
    offset = 0
    while offset + 10 <= len(body):
        frame_id = body[offset:offset + 4]
        if not re.fullmatch(rb"[A-Z0-9]{4}", frame_id):
            break
        if version == 4:
            size = _id3_synchsafe_decode(body[offset + 4:offset + 8])
        else:
            size = int.from_bytes(body[offset + 4:offset + 8], "big")
        if size < 0 or offset + 10 + size > len(body):
            break
        flags = body[offset + 8:offset + 10]
        payload = body[offset + 10:offset + 10 + size]
        frames.append((frame_id, flags, payload))
        offset += 10 + size
    return frames


def _id3_build_frame(frame_id: bytes, flags: bytes, payload: bytes, version: int) -> bytes:
    if version == 4:
        size = _id3_synchsafe_encode(len(payload))
    else:
        size = len(payload).to_bytes(4, "big")
    return frame_id + size + flags + payload


def _id3_build_uslt_payload(lyrics: str) -> bytes:
    text = (lyrics or "").replace("\x00", "")

    def encode(value: str) -> bytes:
        return b"\xff\xfe" + value.encode("utf-16-le") + b"\x00\x00"

    # 编码 1 = UTF-16 + BOM；语言 und = 未指定
    return b"\x01" + b"und" + encode("") + encode(text)


def _write_mp3_uslt(audio_path: str, lyrics: str) -> bool:
    """给 MP3 写入标准 USLT 歌词帧。

    ffmpeg 7.x 会把 `-metadata lyrics` 写成 description 为 USLT 的 TXXX 帧，
    部分播放器不识别。这里直接重写 ID3v2 标签，确保生成真正的 USLT 帧。
    """
    if not lyrics:
        return False

    try:
        with open(audio_path, "rb") as f:
            data = f.read()
    except OSError as e:
        logger.warning(f"Netease Music plugin: read mp3 for lyrics failed: {e!s}")
        return False

    version = 3
    frames: List[Tuple[bytes, bytes, bytes]] = []
    audio = data
    if len(data) >= 10 and data[:3] == b"ID3":
        version = data[3]
        if version not in (3, 4):
            logger.warning(f"Netease Music plugin: unsupported ID3v2.{version}, skip USLT")
            return False
        if data[5]:
            logger.warning(f"Netease Music plugin: unsupported ID3 flags 0x{data[5]:02x}, skip USLT")
            return False
        tag_size = _id3_synchsafe_decode(data[6:10])
        body = data[10:10 + tag_size]
        audio = data[10 + tag_size:]
        frames = _id3_parse_frames(body, version)

    kept: List[Tuple[bytes, bytes, bytes]] = []
    for frame_id, flags, payload in frames:
        if frame_id == b"USLT":
            continue
        if frame_id == b"TXXX":
            desc = _id3_txxx_description(payload).upper()
            if desc in ("USLT", "LYRICS", "UNSYNCEDLYRICS"):
                continue
        kept.append((frame_id, flags, payload))
    kept.append((b"USLT", b"\x00\x00", _id3_build_uslt_payload(lyrics)))

    new_body = b"".join(
        _id3_build_frame(frame_id, flags, payload, version)
        for frame_id, flags, payload in kept
    )
    padding = b"\x00" * 1024
    tag_size = len(new_body) + len(padding)
    header = b"ID3" + bytes((version, 0, 0)) + _id3_synchsafe_encode(tag_size)
    temp_path = audio_path + ".id3tmp"
    try:
        with open(temp_path, "wb") as f:
            f.write(header + new_body + padding + audio)
        os.replace(temp_path, audio_path)
        return True
    except OSError as e:
        logger.warning(f"Netease Music plugin: write USLT failed: {e!s}")
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            pass
    return False


def _embed_cover_with_mutagen(audio_path: str, cover_path: str, ext: str) -> bool:
    """用纯 Python 的 mutagen 补封面，供没有 mjpeg 的精简 ffmpeg 使用。"""
    try:
        with open(cover_path, "rb") as f:
            data = f.read()
    except OSError:
        return False
    if not data:
        return False
    ext = ext.lower()
    is_png = data[:8] == b"\x89PNG\r\n\x1a\n"
    is_jpeg = data[:2] == b"\xff\xd8"
    mime = "image/png" if is_png else "image/jpeg"
    try:
        if ext == ".mp3":
            from mutagen.id3 import APIC, ID3, ID3NoHeaderError
            try:
                tags = ID3(audio_path)
            except ID3NoHeaderError:
                tags = ID3()
            tags.delall("APIC")
            tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=data))
            tags.save(audio_path, v2_version=3)
            return True
        if ext == ".flac":
            from mutagen.flac import FLAC, Picture
            audio = FLAC(audio_path)
            audio.clear_pictures()
            picture = Picture()
            picture.type = 3
            picture.mime = mime
            picture.desc = "Cover"
            picture.data = data
            audio.add_picture(picture)
            audio.save()
            return True
        if ext in (".m4a", ".mp4", ".m4b"):
            from mutagen.mp4 import MP4, MP4Cover
            if not (is_png or is_jpeg):
                return False
            audio = MP4(audio_path)
            audio["covr"] = [
                MP4Cover(
                    data,
                    imageformat=(
                        MP4Cover.FORMAT_PNG if is_png else MP4Cover.FORMAT_JPEG
                    ),
                )
            ]
            audio.save()
            return True
    except Exception as e:
        logger.warning(f"Netease Music plugin: mutagen cover failed: {e!s}")
    return False


FFMPEG_PYPI_JSON_URLS = (
    "https://pypi.tuna.tsinghua.edu.cn/pypi/imageio-ffmpeg/json",
    "https://mirrors.aliyun.com/pypi/web/json/imageio-ffmpeg",
    "https://pypi.org/pypi/imageio-ffmpeg/json",
)


def _ffmpeg_platform_tag() -> Tuple[str, str]:
    """返回 (imageio-ffmpeg 轮子平台标记, ffmpeg 可执行文件名)。"""
    machine = platform.machine().lower()
    arm = machine in ("aarch64", "arm64", "armv8l")
    if sys.platform.startswith("win"):
        if arm:
            return "win_arm64", "ffmpeg.exe"
        if machine in ("x86", "i386", "i686"):
            return "win32", "ffmpeg.exe"
        return "win_amd64", "ffmpeg.exe"
    if sys.platform == "darwin":
        return (
            ("macosx_12_0_arm64" if arm else "macosx_10_13_x86_64"),
            "ffmpeg",
        )
    return (
        "manylinux_2_28_aarch64" if arm else "manylinux_2_28_x86_64",
        "ffmpeg",
    )


def _extract_gzip_file(source: str, target: str) -> bool:
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        temp_path = target + ".extracting"
        with gzip.open(source, "rb") as src, open(temp_path, "wb") as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
        os.replace(temp_path, target)
        try:
            os.chmod(target, 0o755)
        except OSError:
            pass
        return True
    except Exception as e:
        logger.warning(f"Netease Music plugin: extract bundled ffmpeg failed: {e!s}")
        try:
            if os.path.exists(target + ".extracting"):
                os.remove(target + ".extracting")
        except OSError:
            pass
        return False


def _extract_xz_file(source: str, target: str) -> bool:
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        temp_path = target + ".extracting"
        with lzma.open(source, "rb") as src, open(temp_path, "wb") as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
        os.replace(temp_path, target)
        try:
            os.chmod(target, 0o755)
        except OSError:
            pass
        return True
    except Exception as e:
        logger.warning(f"Netease Music plugin: extract bundled ffmpeg failed: {e!s}")
        try:
            if os.path.exists(target + ".extracting"):
                os.remove(target + ".extracting")
        except OSError:
            pass
        return False


def _find_bundled_ffmpeg(extract_dir: Optional[str] = None) -> Optional[str]:
    """查找项目目录内嵌的 ffmpeg（直接二进制或 .gz 压缩包）。"""
    base = os.path.dirname(os.path.abspath(__file__))
    tag, exe_name = _ffmpeg_platform_tag()
    exe_ext = ".exe" if exe_name.endswith(".exe") else ""
    root = os.path.join(base, "ffmpeg")
    direct_candidates = (
        os.path.join(root, tag, exe_name),
        os.path.join(root, tag, "ffmpeg" + exe_ext),
        os.path.join(root, "bin", tag, exe_name),
        os.path.join(root, "bin", "ffmpeg" + exe_ext),
    )
    for candidate in direct_candidates:
        if os.path.isfile(candidate):
            return candidate

    compressed_candidates = (
        os.path.join(root, tag + exe_ext + ".gz"),
        os.path.join(root, tag + ".gz"),
        os.path.join(root, "bin", tag + exe_ext + ".gz"),
        os.path.join(root, "bin", tag + ".gz"),
    )
    for source in compressed_candidates:
        if not os.path.isfile(source):
            continue
        target_root = extract_dir or os.path.join(root, ".cache")
        target = os.path.join(target_root, "ffmpeg", tag, exe_name)
        if not os.path.isfile(target):
            if not _extract_gzip_file(source, target):
                continue
        return target

    xz_candidates = (
        os.path.join(root, tag + exe_ext + ".xz"),
        os.path.join(root, tag + ".xz"),
        os.path.join(root, "bin", tag + exe_ext + ".xz"),
        os.path.join(root, "bin", tag + ".xz"),
    )
    for source in xz_candidates:
        if not os.path.isfile(source):
            continue
        target_root = extract_dir or os.path.join(root, ".cache")
        target = os.path.join(target_root, "ffmpeg", tag, exe_name)
        if not os.path.isfile(target):
            if not _extract_xz_file(source, target):
                continue
        return target
    return None


def _ffmpeg_has_mp3(path: str) -> bool:
    try:
        proc = subprocess.run(
            [path, "-hide_banner", "-demuxers"],
            capture_output=True, timeout=6,
        )
        return proc.returncode == 0 and b"mp3" in (proc.stdout or b"").lower()
    except (OSError, subprocess.SubprocessError):
        return False


def _find_ffmpeg(extract_dir: Optional[str] = None) -> Optional[str]:
    env_path = os.environ.get("FFMPEG_BINARY", "").strip()
    if env_path and os.path.isfile(env_path):
        return env_path

    if imageio_ffmpeg:
        try:
            path = imageio_ffmpeg.get_ffmpeg_exe()
            if path and os.path.isfile(path):
                return path
        except Exception:
            pass
    path = shutil.which("ffmpeg")
    if path and _ffmpeg_has_mp3(path):
        return path
    candidates = [
        r"C:\ffmpeg\bin\ffmpeg.exe",
        r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
        r"C:\Program Files (x86)\ffmpeg\bin\ffmpeg.exe",
        r"C:\Users\Administrator\ffmpeg\bin\ffmpeg.exe",
        r"C:\Windows\ffmpeg\bin\ffmpeg.exe",
        os.path.join(os.getcwd(), "ffmpeg", "bin", "ffmpeg.exe"),
    ]
    for candidate in candidates:
        if os.path.isfile(candidate) and _ffmpeg_has_mp3(candidate):
            return candidate
    bundled = _find_bundled_ffmpeg(extract_dir)
    if bundled:
        return bundled
    return None


async def _download_ffmpeg_from_pypi(
    session: aiohttp.ClientSession, data_dir: str
) -> Optional[str]:
    """下载当前平台的 imageio-ffmpeg 轮子，解出 ffmpeg 到插件数据目录。"""
    tag, exe_name = _ffmpeg_platform_tag()
    wheel_info: Optional[Dict[str, Any]] = None
    for meta_url in FFMPEG_PYPI_JSON_URLS:
        try:
            timeout = aiohttp.ClientTimeout(total=30, sock_connect=10)
            async with session.get(meta_url, timeout=timeout) as response:
                if response.status != 200:
                    continue
                meta = await response.json(content_type=None)
            urls = meta.get("urls") or []
            for item in urls:
                filename = str(item.get("filename") or "")
                if (
                    filename.endswith(".whl") and tag in filename and
                    item.get("url")
                ):
                    wheel_info = {
                        "url": item["url"],
                        "filename": filename,
                        "sha256": (item.get("digests") or {}).get("sha256", ""),
                    }
                    break
            if wheel_info:
                break
        except Exception as e:
            logger.debug(
                f"Netease Music plugin: fetch ffmpeg metadata failed "
                f"({meta_url}): {e!s}"
            )
    if not wheel_info:
        return None

    ffmpeg_root = os.path.join(data_dir, "ffmpeg")
    target_dir = os.path.join(ffmpeg_root, tag)
    target = os.path.join(target_dir, exe_name)
    if os.path.isfile(target):
        return target
    try:
        os.makedirs(ffmpeg_root, exist_ok=True)
    except OSError as e:
        logger.warning(f"Netease Music plugin: create ffmpeg dir failed: {e!s}")
        return None

    wheel_path = os.path.join(ffmpeg_root, wheel_info["filename"])
    part_path = wheel_path + ".part"
    logger.info(
        "Netease Music plugin: downloading ffmpeg for "
        f"{tag} from {wheel_info['url']}"
    )
    try:
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=300)
        async with session.get(wheel_info["url"], timeout=timeout) as response:
            if response.status != 200:
                logger.warning(
                    f"Netease Music plugin: ffmpeg download HTTP {response.status}"
                )
                return None
            digest = hashlib.sha256()
            with open(part_path, "wb") as f:
                async for chunk in response.content.iter_chunked(128 * 1024):
                    if chunk:
                        f.write(chunk)
                        digest.update(chunk)
        expected = wheel_info.get("sha256") or ""
        if expected and digest.hexdigest().lower() != expected.lower():
            logger.warning("Netease Music plugin: ffmpeg wheel checksum mismatch")
            return None
        os.replace(part_path, wheel_path)

        os.makedirs(target_dir, exist_ok=True)
        temp_target = target + ".extracting"
        with zipfile.ZipFile(wheel_path) as archive:
            member = next(
                (
                    name for name in archive.namelist()
                    if "/binaries/ffmpeg" in name and not name.endswith("/")
                ),
                None,
            )
            if not member:
                logger.warning("Netease Music plugin: ffmpeg wheel has no binary")
                return None
            with archive.open(member) as src, open(temp_target, "wb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
        os.replace(temp_target, target)
        try:
            os.chmod(target, 0o755)
        except OSError:
            pass
        logger.info(f"Netease Music plugin: ffmpeg downloaded to {target}")
        return target
    except Exception as e:
        logger.warning(f"Netease Music plugin: download ffmpeg failed: {e!s}")
        return None
    finally:
        for leftover in (part_path, wheel_path):
            try:
                if os.path.exists(leftover):
                    os.remove(leftover)
            except OSError:
                pass


def _clean_cookie(cookie: str) -> str:
    """整理 Cookie：去掉空段和多余空格，避免拼进 URL 后签名失效。"""
    if not cookie:
        return ""
    return "; ".join(part.strip() for part in cookie.split(";") if part.strip())


class NeteaseMusicAPI:
    def __init__(self, api_url: str, session: aiohttp.ClientSession):
        self.base_url = api_url.rstrip("/")
        self.session = session

    async def search_songs(self, keyword: str, limit: int) -> List[Dict[str, Any]]:
        url = f"{self.base_url}/search?keywords={urllib.parse.quote(keyword)}&limit={limit}&type=1"
        async with self.session.get(url) as r:
            r.raise_for_status()
            data = await r.json()
            return data.get("result", {}).get("songs", [])

    async def search_artists(self, keyword: str, limit: int) -> List[Dict[str, Any]]:
        url = f"{self.base_url}/search?keywords={urllib.parse.quote(keyword)}&limit={limit}&type=100"
        async with self.session.get(url) as r:
            r.raise_for_status()
            data = await r.json()
            return data.get("result", {}).get("artists", [])

    async def get_artist_top_songs(self, artist_id: int, limit: int) -> List[Dict[str, Any]]:
        url = f"{self.base_url}/artist/top/song?id={str(artist_id)}"
        async with self.session.get(url) as r:
            r.raise_for_status()
            data = await r.json()
            return (data.get("songs") or [])[:limit]

    async def get_song_details(
        self, song_id: int, cookie: str = ""
    ) -> Optional[Dict[str, Any]]:
        """获取歌曲详情；部分 API 部署要求带 Cookie 才返回数据。"""
        params: Dict[str, Any] = {"ids": str(song_id)}
        clean_cookie = _clean_cookie(cookie)
        if clean_cookie:
            params["cookie"] = clean_cookie
        async with self.session.get(f"{self.base_url}/song/detail", params=params) as r:
            r.raise_for_status()
            data = await r.json()
        if not isinstance(data, dict):
            logger.warning(f"Netease Music plugin: song detail not a dict: {data!r:.200}")
            return None
        songs = data.get("songs") or []
        if not songs:
            # 常见原因：接口要求登录、歌曲已下架 / 地区受限、API 版本过旧
            logger.warning(
                "Netease Music plugin: song detail empty "
                f"(id={song_id}, code={data.get('code')}, msg={data.get('msg', '')})"
            )
            return None
        return songs[0]

    async def get_lyrics(self, song_id: int, cookie: str = "") -> Dict[str, Any]:
        clean_cookie = _clean_cookie(cookie)
        url = f"{self.base_url}/lyric"
        # 要求接口同时返回 YRC 逐字歌词与翻译，老接口会忽略不认识的参数。
        params = {
            "id": str(song_id),
            "lv": "-1",
            "kv": "-1",
            "tv": "-1",
            "rv": "-1",
            "yv": "-1",
            "yrc": "true",
        }
        if clean_cookie:
            params["cookie"] = clean_cookie
        async with self.session.get(url, params=params) as r:
            r.raise_for_status()
            data = await r.json()
            return data if isinstance(data, dict) else {}

    async def get_audio_url(self, song_id: int, quality: str, cookie: str = "") -> Optional[Dict[str, Any]]:
        clean_cookie = _clean_cookie(cookie)
        params: Dict[str, Any] = {"id": str(song_id), "level": quality}
        if clean_cookie:
            params["cookie"] = clean_cookie
        # 用 params 让 aiohttp 负责 URL 编码，避免 Cookie 里的空格 / 分号把请求弄坏
        async with self.session.get(f"{self.base_url}/song/url/v1", params=params) as r:
            r.raise_for_status()
            data = await r.json()
        if not isinstance(data, dict):
            return {}
        audio_list = data.get("data") or []
        return audio_list[0] if audio_list else {}

    async def qr_key(self) -> Optional[str]:
        url = f"{self.base_url}/login/qr/key?timestamp={int(time.time() * 1000)}"
        async with self.session.get(url) as r:
            r.raise_for_status()
            data = await r.json()
            return data.get("data", {}).get("unikey")

    async def qr_create(self, key: str) -> Optional[str]:
        url = f"{self.base_url}/login/qr/create?key={key}&qrimg=true&timestamp={int(time.time() * 1000)}"
        async with self.session.get(url) as r:
            r.raise_for_status()
            data = await r.json()
            return data.get("data", {}).get("qrimg")

    async def qr_check(self, key: str) -> Dict[str, Any]:
        url = f"{self.base_url}/login/qr/check?key={key}&timestamp={int(time.time() * 1000)}"
        async with self.session.get(url) as r:
            r.raise_for_status()
            return await r.json()

    async def login_status(self, cookie: str) -> Dict[str, Any]:
        url = f"{self.base_url}/login/status?timestamp={int(time.time() * 1000)}"
        async with self.session.post(url, json={"cookie": cookie}) as r:
            r.raise_for_status()
            return await r.json()

    async def get_user_playlists(self, uid: int, cookie: str = "", limit: int = 50) -> List[Dict[str, Any]]:
        clean_cookie = _clean_cookie(cookie)
        url = (
            f"{self.base_url}/user/playlist?uid={uid}&limit={limit}"
            f"&cookie={clean_cookie}&timestamp={int(time.time() * 1000)}"
        )
        async with self.session.get(url) as r:
            r.raise_for_status()
            data = await r.json()
            return data.get("playlist") or []

    async def get_playlist_detail(self, playlist_id: int, cookie: str = "") -> Optional[Dict[str, Any]]:
        clean_cookie = _clean_cookie(cookie)
        url = f"{self.base_url}/playlist/detail?id={playlist_id}&cookie={clean_cookie}&timestamp={int(time.time() * 1000)}"
        async with self.session.get(url) as r:
            r.raise_for_status()
            data = await r.json()
            return data.get("playlist")

    async def get_playlist_tracks(self, playlist_id: int, limit: int, cookie: str = "") -> List[Dict[str, Any]]:
        clean_cookie = _clean_cookie(cookie)
        url = f"{self.base_url}/playlist/track/all?id={playlist_id}&limit={limit}&cookie={clean_cookie}"
        async with self.session.get(url) as r:
            r.raise_for_status()
            data = await r.json()
            return data.get("songs") or []

    async def download_image(self, url: str) -> Optional[bytes]:
        if not url:
            return None
        async with self.session.get(url) as r:
            if r.status == 200:
                return await r.read()
        return None

    async def download_audio(self, url: str, save_path: str,
                             referer: str = "https://music.163.com/") -> bool:
        """下载音频，失败时重试；避免大文件被全局 60 秒超时误杀。"""
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Referer": referer,
            "Accept": "*/*",
        }
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=300)
        part_path = f"{save_path}.part"
        last_error = "unknown error"

        for attempt in range(1, 4):
            try:
                try:
                    if os.path.exists(part_path):
                        os.remove(part_path)
                except OSError:
                    pass
                async with self.session.get(url, headers=headers, timeout=timeout) as r:
                    if r.status != 200:
                        last_error = f"HTTP {r.status}"
                        logger.warning(
                            f"Netease Music plugin: download audio attempt {attempt}/3 "
                            f"failed: {last_error}"
                        )
                    else:
                        with open(part_path, "wb") as f:
                            async for chunk in r.content.iter_chunked(64 * 1024):
                                if chunk:
                                    f.write(chunk)
                        if os.path.getsize(part_path) > 0:
                            os.replace(part_path, save_path)
                            return True
                        last_error = "empty response"
                        logger.warning(
                            f"Netease Music plugin: download audio attempt {attempt}/3 "
                            "failed: empty response"
                        )
            except asyncio.TimeoutError:
                last_error = (
                    f"timeout after {timeout.sock_read}s without audio data"
                )
                logger.warning(
                    f"Netease Music plugin: download audio attempt {attempt}/3 "
                    f"failed: {last_error}"
                )
            except Exception as e:
                last_error = f"{type(e).__name__}: {e!r}"
                logger.warning(
                    f"Netease Music plugin: download audio attempt {attempt}/3 "
                    f"failed: {last_error}"
                )

            try:
                if os.path.exists(part_path):
                    os.remove(part_path)
            except OSError:
                pass
            if attempt < 3:
                await asyncio.sleep(0.5 * attempt)

        logger.error(
            f"Netease Music plugin: Failed to download audio after 3 attempts: {last_error}"
        )
        return False


def _ffmetadata_escape(value: str) -> str:
    """按 FFmpeg ffmetadata 规则转义值；换行写成反斜杠 + 真实换行。"""
    text = (value or "").replace("\r\n", "\n").replace("\r", "\n")
    out: List[str] = []
    for char in text:
        if char == "\\":
            out.append("\\\\")
        elif char in "=;#":
            out.append("\\" + char)
        elif char == "\n":
            out.append("\\\n")
        else:
            out.append(char)
    return "".join(out)


def _make_qr_png_data_uri(text: str) -> Optional[str]:
    """本地生成二维码 PNG（data URI），不依赖外部 API 或 Pillow。"""
    if qrcode is None:
        logger.warning("Netease Music plugin: qrcode package is not installed.")
        return None
    try:
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=1,
            border=0,
        )
        qr.add_data(text)
        qr.make(fit=True)
        matrix = qr.get_matrix()
    except Exception as e:
        logger.warning(f"Netease Music plugin: QR build failed: {e!s}")
        return None

    scale = 8
    border = 4
    modules = len(matrix)
    size = (modules + border * 2) * scale
    rows = bytearray()
    for y in range(size):
        rows.append(0)
        my = y // scale - border
        for x in range(size):
            mx = x // scale - border
            black = (
                0 <= my < modules and 0 <= mx < modules and
                bool(matrix[my][mx])
            )
            rows.append(0 if black else 255)

    def chunk(kind: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload)) + kind + payload +
            struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 0, 0, 0, 0)
    png = (
        b"\x89PNG\r\n\x1a\n" +
        chunk(b"IHDR", ihdr) +
        chunk(b"IDAT", zlib.compress(bytes(rows), 9)) +
        chunk(b"IEND", b"")
    )
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


class NeteaseDirectAPI(NeteaseMusicAPI):
    """内置直连网易云接口（WEAPI / EAPI），不再依赖外部 API 服务。

    协议加解密来自 b-music；
    对插件暴露的方法签名和返回结构与 NeteaseMusicAPI 保持一致。
    """

    is_direct = True
    APP_VER = "3.1.44.205670"
    DEVICE_ID = "85AB8BCFA09AAC6B2AB29B93E50D6106B4F62F1D00E04C8E4D0B"
    OS_VER = "Microsoft-Windows-10-Home-China-build-22621-64bit"
    CLIENT_SIGN = (
        "A0:29:42:EA:F5:F6@@@303030305F303030305F303030305F303030315F363437395F41"
        "3741305F464132305F30443046@@@@@@916b3d6e-c58d-47f7-a316-8f753e2a075a312"
        "44077e6f6945327b380d9d975dbb7"
    )
    PC_UA = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_6) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/13.1.2 "
        "Safari/605.1.15"
    )
    CLIENT_UA = (
        "Mozilla/5.0 (Windows NT 10.0; WOW64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Safari/537.36 Chrome/91.0.4472.164 "
        "NeteaseMusicDesktop/3.1.44.205670"
    )

    def __init__(self, session: aiohttp.ClientSession):
        super().__init__("https://music.163.com", session)
        self._cookies: Dict[str, str] = {}

    def _remember_cookie(self, cookie: str) -> None:
        if not cookie:
            return
        for part in cookie.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            key, value = part.split("=", 1)
            key = key.strip()
            if not key:
                continue
            if key.lower() in {
                "path", "domain", "expires", "max-age", "secure",
                "httponly", "samesite", "priority", "version",
            }:
                continue
            self._cookies[key] = value.strip()

    def _cookie_header(self, include_os: bool = True) -> str:
        parts = [f"{key}={value}" for key, value in self._cookies.items() if key]
        if include_os and not any(part.startswith("os=") for part in parts):
            parts.append("os=pc")
        return "; ".join(parts)

    def _client_header(self) -> Dict[str, Any]:
        header: Dict[str, Any] = {
            "os": "pc",
            "appver": self.APP_VER,
            "deviceId": self.DEVICE_ID,
            "requestId": str(random.randint(10000000, 99999999)),
            "clientSign": self.CLIENT_SIGN,
            "osver": self.OS_VER,
            "Nm-GCore-Status": "1",
        }
        music_u = self._cookies.get("MUSIC_U")
        music_a = self._cookies.get("MUSIC_A")
        if music_u:
            header["MUSIC_U"] = music_u
        elif music_a:
            header["MUSIC_A"] = music_a
        csrf = self._cookies.get("__csrf")
        if csrf:
            header["__csrf"] = csrf
        return header

    def _save_response_cookies(self, response) -> None:
        try:
            headers = response.headers.getall("Set-Cookie", [])
        except Exception:
            headers = []
        for header in headers:
            self._remember_cookie(header.split(";", 1)[0])

    async def _post_json(self, url: str, body: bytes, headers: Dict[str, str]) -> Dict[str, Any]:
        async with self.session.post(url, data=body, headers=headers) as r:
            raw = await r.read()
            self._save_response_cookies(r)
            if r.status >= 400:
                text = raw[:500].decode("utf-8", "replace")
                raise RuntimeError(f"HTTP {r.status}: {text}")
        if not raw:
            return {}
        stripped = raw.lstrip()
        if not (stripped[:1] in (b"{", b"[")):
            if len(raw) % 16 == 0:
                try:
                    raw = eapi_decrypt_response(raw)
                except Exception as e:
                    logger.warning(f"Netease Music plugin: EAPI response decrypt failed: {e!s}")
            stripped = raw.lstrip()
            if not (stripped[:1] in (b"{", b"[")):
                raise RuntimeError(
                    "网易云接口返回了无法解析的内容: " +
                    raw[:300].decode("utf-8", "replace")
                )
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as e:
            raise RuntimeError(f"网易云接口 JSON 解析失败: {e!s}") from e
        if not isinstance(data, dict):
            raise RuntimeError(f"网易云接口返回了意外结构: {type(data).__name__}")
        return data

    async def _eapi(self, api_path: str, data: Optional[Dict[str, Any]] = None,
                    cookie: str = "") -> Dict[str, Any]:
        self._remember_cookie(cookie)
        payload: Dict[str, Any] = dict(data or {})
        payload["e_r"] = False
        payload["https"] = "true"
        payload["header"] = self._client_header()
        json_payload = json.dumps(
            payload, separators=(",", ":"), ensure_ascii=False
        )
        params = eapi_encrypt_request(api_path, json_payload)
        subpath = (
            api_path[len("/api/"):] if api_path.startswith("/api/")
            else api_path.lstrip("/")
        )
        url = "https://interface.music.163.com/eapi/" + subpath
        headers = {
            "Accept": "*/*",
            "User-Agent": self.CLIENT_UA,
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": "orpheus://orpheus",
            "MConfig-Info": (
                '{"IuRPVVmc3WWul9fT":{"version":401408,"appver":"'
                + self.APP_VER + '"}}'
            ),
            "MG-Product-Name": "music",
            "Nm-GCore-Status": "1",
        }
        cookie_header = self._cookie_header()
        if cookie_header:
            headers["Cookie"] = cookie_header
        return await self._post_json(
            url, ("params=" + params).encode("utf-8"), headers
        )

    async def _weapi(self, api_path: str, data: Optional[Dict[str, Any]] = None,
                     cookie: str = "") -> Dict[str, Any]:
        self._remember_cookie(cookie)
        json_payload = json.dumps(
            data or {}, separators=(",", ":"), ensure_ascii=False
        )
        params, enc_sec_key = weapi_encrypt(json_payload)
        body = urllib.parse.urlencode(
            {"params": params, "encSecKey": enc_sec_key}
        ).encode("utf-8")
        subpath = (
            api_path[len("/api/"):] if api_path.startswith("/api/")
            else api_path.lstrip("/")
        )
        headers = {
            "Accept": "*/*",
            "User-Agent": self.PC_UA,
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": "https://music.163.com",
        }
        cookie_header = self._cookie_header()
        if cookie_header:
            headers["Cookie"] = cookie_header
        return await self._post_json(
            "https://music.163.com/weapi/" + subpath, body, headers
        )

    async def search_songs(self, keyword: str, limit: int) -> List[Dict[str, Any]]:
        data = await self._eapi("/api/cloudsearch/pc", {
            "s": keyword,
            "type": 1,
            "limit": int(limit),
            "offset": 0,
            "total": True,
        })
        result = data.get("result") or {}
        songs = result.get("songs") or []
        return songs if isinstance(songs, list) else []

    async def search_artists(self, keyword: str, limit: int) -> List[Dict[str, Any]]:
        data = await self._eapi("/api/cloudsearch/pc", {
            "s": keyword,
            "type": 100,
            "limit": int(limit),
            "offset": 0,
            "total": True,
        })
        result = data.get("result") or {}
        artists = result.get("artists") or []
        return artists if isinstance(artists, list) else []

    async def get_artist_top_songs(self, artist_id: int, limit: int) -> List[Dict[str, Any]]:
        data = await self._eapi("/api/v1/artist/songs", {
            "id": int(artist_id),
            "private_cloud": "true",
            "work_type": 1,
            "order": "hot",
            "offset": 0,
            "limit": int(limit),
        })
        songs = data.get("songs") or []
        return songs if isinstance(songs, list) else []

    async def get_song_details(self, song_id: int, cookie: str = "") -> Optional[Dict[str, Any]]:
        data = await self._eapi("/api/v3/song/detail", {
            "c": json.dumps([{"id": int(song_id)}], separators=(",", ":")),
        }, cookie)
        songs = data.get("songs") or []
        if not songs:
            logger.warning(
                "Netease Music plugin: direct song detail empty "
                f"(id={song_id}, code={data.get('code')}, msg={data.get('msg', '')})"
            )
            return None
        return songs[0]

    async def get_lyrics(self, song_id: int, cookie: str = "") -> Dict[str, Any]:
        return await self._eapi("/api/song/lyric/v1", {
            "os": "pc",
            "id": int(song_id),
            "lv": -1,
            "kv": -1,
            "tv": -1,
            "rv": -1,
            "yv": -1,
            "yrc": "true",
            "showRole": "true",
            "cp": "true",
        }, cookie)

    async def get_audio_url(self, song_id: int, quality: str,
                            cookie: str = "") -> Optional[Dict[str, Any]]:
        encode_type = (
            "flac" if quality in (
                "lossless", "hires", "jyeffect", "sky", "jymaster",
                "vivid", "dolby",
            ) else "mp3"
        )
        payload: Dict[str, Any] = {
            "ids": json.dumps([int(song_id)], separators=(",", ":")),
            "level": quality,
            "encodeType": encode_type,
        }
        if quality == "sky":
            payload["immerseType"] = "c51"
        data = await self._eapi(
            "/api/song/enhance/player/url/v1", payload, cookie
        )
        audio_list = data.get("data") or []
        if not audio_list:
            return {}
        return audio_list[0]

    async def qr_key(self) -> Optional[str]:
        data = await self._eapi("/api/login/qrcode/unikey", {"type": 3})
        key = data.get("unikey")
        return str(key) if key else None

    async def qr_create(self, key: str) -> Optional[str]:
        link = "https://music.163.com/login?codekey=" + str(key)
        return _make_qr_png_data_uri(link)

    async def qr_check(self, key: str) -> Dict[str, Any]:
        data = await self._eapi(
            "/api/login/qrcode/client/login", {"key": str(key), "type": 3}
        )
        if data.get("code") == 803:
            data["cookie"] = self._cookie_header(include_os=False)
        return data

    async def login_status(self, cookie: str) -> Dict[str, Any]:
        data = await self._eapi("/api/w/nuser/account/get", {}, cookie)
        return {
            "code": data.get("code", 200),
            "data": {
                "profile": data.get("profile"),
                "account": data.get("account"),
            },
        }

    async def get_user_playlists(self, uid: int, cookie: str = "",
                                 limit: int = 50) -> List[Dict[str, Any]]:
        data = await self._weapi("/api/user/playlist", {
            "uid": int(uid),
            "limit": int(limit),
            "offset": 0,
            "includeVideo": True,
        }, cookie)
        playlists = data.get("playlist") or []
        return playlists if isinstance(playlists, list) else []

    async def get_playlist_detail(self, playlist_id: int,
                                  cookie: str = "") -> Optional[Dict[str, Any]]:
        data = await self._eapi("/api/v6/playlist/detail", {
            "id": int(playlist_id),
            "n": 100000,
            "s": 8,
        }, cookie)
        return data.get("playlist")

    async def get_playlist_tracks(self, playlist_id: int, limit: int,
                                  cookie: str = "") -> List[Dict[str, Any]]:
        detail = await self.get_playlist_detail(playlist_id, cookie) or {}
        track_ids: List[int] = []
        for item in detail.get("trackIds") or []:
            if isinstance(item, dict) and item.get("id"):
                track_ids.append(int(item["id"]))
            elif isinstance(item, (int, str)) and str(item).isdigit():
                track_ids.append(int(item))
        if not track_ids:
            tracks = detail.get("tracks") or []
            return tracks[:int(limit)] if isinstance(tracks, list) else []
        track_ids = track_ids[:int(limit)]

        songs: List[Dict[str, Any]] = []
        for start in range(0, len(track_ids), 500):
            chunk = track_ids[start:start + 500]
            data = await self._eapi("/api/v3/song/detail", {
                "c": json.dumps(
                    [{"id": song_id} for song_id in chunk],
                    separators=(",", ":"),
                ),
            }, cookie)
            chunk_songs = data.get("songs") or []
            if isinstance(chunk_songs, list):
                songs.extend(chunk_songs)
        return songs[:int(limit)]


class Main(star.Star):
    def __init__(self, context, config: Optional[Dict[str, Any]] = None):
        super().__init__(context)
        self.config = config or {}
        self.config.setdefault("api_url", "http://127.0.0.1:3000")
        self.config.setdefault("use_internal", True)
        self.config.setdefault("quality", "jymaster")
        self.config.setdefault("search_limit", 30)
        self.config.setdefault("page_size", 10)
        self.config.setdefault("max_fetch_songs", 1000)
        self.config.setdefault("cookie", "")
        self.config.setdefault("qq_quality", "master")
        # AstrBot 会把配置项的 schema 默认值写进配置，空字符串时回退到默认地址
        api_url = str(self.config.get("api_url") or "").strip()
        self.config["api_url"] = api_url or "http://127.0.0.1:3000"
        raw_use_internal = self.config.get("use_internal", True)
        if isinstance(raw_use_internal, str):
            use_internal = raw_use_internal.strip().lower() not in (
                "0", "false", "no", "off",
            )
        else:
            use_internal = bool(raw_use_internal)
        self.config["use_internal"] = use_internal

        self.waiting_users: Dict[str, Dict[str, Any]] = {}
        self.download_pending_recall: Dict[str, List[int]] = {}
        self._pending_recall_times: Dict[int, float] = {}
        self._recall_unsupported_warned = False
        self._session_timers: Dict[str, asyncio.Task] = {}
        self.download_timers: Dict[str, asyncio.Task] = {}
        self._vip_cache: Optional[Tuple[float, int]] = None
        self._ttml_cache: Dict[int, str] = {}
        self._ffmpeg_caps: Dict[Tuple[str, str], bool] = {}

        self.http_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
        if use_internal:
            self.api = NeteaseDirectAPI(self.http_session)
        else:
            self.api = NeteaseMusicAPI(self.config["api_url"], self.http_session)

        # 按 AstrBot 规范统一使用插件数据目录，避免系统临时目录被系统清理后
        # 路径失效（Windows 下会抛 WinError 3），也方便随插件一起备份/删除
        self.data_dir = star.StarTools.get_data_dir("astrbot_plugin_163music")
        self.temp_dir = os.path.join(str(self.data_dir), "temp")
        self._ensure_temp_dir()

        # QQ 音乐本地直连（不依赖任何外部 API 服务）
        self.qq_api = QQMusicDirectAPI(self.http_session, str(self.data_dir))

        self._ffmpeg_path = _find_ffmpeg(str(self.data_dir))
        if self._ffmpeg_path:
            ffmpeg_dir = os.path.dirname(self._ffmpeg_path)
            current_path = os.environ.get("PATH", "")
            if ffmpeg_dir not in current_path:
                os.environ["PATH"] = ffmpeg_dir + os.pathsep + current_path
            logger.info(f"Netease Music plugin: ffmpeg found at {self._ffmpeg_path}")
        else:
            logger.warning("Netease Music plugin: ffmpeg not found.")

        self.cleanup_task: Optional[asyncio.Task] = None

        self._qr_task: Optional[asyncio.Task] = None
        self._qr_phase: str = "idle"
        self._qq_qr_task: Optional[asyncio.Task] = None
        self._cookie_path = os.path.join(str(self.data_dir), "netease_login.json")
        self._load_saved_cookie()

    # ---------- 配置读取（统一来自 _conf_schema.json 对应的配置项） ----------

    def _cfg_int(self, key: str, default: int, upper: Optional[int] = None) -> int:
        try:
            val = int(self.config.get(key, default) or default)
        except (TypeError, ValueError):
            val = default
        val = max(1, val)
        if upper is not None:
            val = min(upper, val)
        return val

    def _search_limit(self) -> int:
        """搜索时抓取的歌曲 / 歌手数量。
        保底为每页数量的 3 倍，确保列表一定能翻页；
        配置值更大时按配置抓取。"""
        return max(self._cfg_int("search_limit", 30), self._page_size() * 3)

    def _page_size(self) -> int:
        """歌曲列表每页显示数量（点歌与下载共用）。"""
        return self._cfg_int("page_size", 10)

    def _max_fetch(self) -> int:
        """下载歌单时最大抓取的歌曲数量（上限 1000）。"""
        return self._cfg_int("max_fetch_songs", 1000, upper=1000)

    def _qq_quality(self) -> str:
        """QQ 音乐优先音质：默认最高音质，失败后逐个降级。"""
        quality = str(self.config.get("qq_quality", "master") or "master").strip().lower()
        if quality not in QQ_QUALITY_LADDER:
            quality = "master"
        return quality

    def _ensure_temp_dir(self) -> str:
        """确保临时目录存在后再使用（目录可能被系统或用户清理）。"""
        try:
            os.makedirs(self.temp_dir, exist_ok=True)
        except OSError as e:
            logger.warning(f"Netease Music plugin: create temp dir failed: {e!s}")
        return self.temp_dir

    def _temp_path(self, filename: str) -> str:
        """生成临时文件路径，并保证父目录存在。"""
        return os.path.join(self._ensure_temp_dir(), filename)

    def _apply_ffmpeg_path(self, path: str) -> None:
        if not path:
            return
        self._ffmpeg_path = path
        ffmpeg_dir = os.path.dirname(path)
        current_path = os.environ.get("PATH", "")
        if ffmpeg_dir and ffmpeg_dir not in current_path:
            os.environ["PATH"] = ffmpeg_dir + os.pathsep + current_path
        logger.info(f"Netease Music plugin: ffmpeg ready at {path}")

    def _ffmpeg_supports(self, flag: str, token: str) -> bool:
        """检查当前 ffmpeg 是否编入了某个格式 / 滤镜 / 编解码器。"""
        if not self._ffmpeg_path:
            return False
        key = (flag, token)
        cached = self._ffmpeg_caps.get(key)
        if cached is not None:
            return cached
        supported = False
        try:
            proc = subprocess.run(
                [self._ffmpeg_path, "-hide_banner", flag],
                capture_output=True, timeout=8,
            )
            output = (proc.stdout or b"").decode("utf-8", "ignore").lower()
            supported = proc.returncode == 0 and token.lower() in output
        except (OSError, subprocess.SubprocessError):
            supported = False
        self._ffmpeg_caps[key] = supported
        return supported

    async def _decrypt_ncm_if_needed(self, path: str, ext: str) -> Tuple[str, str]:
        """下载结果如果是 NCM，就用内置算法解开，返回音频路径与新扩展名。"""
        if not path or not is_ncm_file(path):
            return path, ext
        try:
            logger.info(f"Netease Music plugin: decrypting NCM file {path}")
            new_path, _meta = await asyncio.to_thread(decrypt_ncm_file, path)
            new_ext = os.path.splitext(new_path)[1] or ext
            return new_path, new_ext
        except Exception as e:
            logger.warning(f"Netease Music plugin: decrypt NCM failed: {e!s}")
            return path, ext

    async def _get_vip_type(self) -> int:
        """读取当前登录账号的 VIP 等级（缓存 10 分钟，避免频繁请求）。"""
        now = time.time()
        if self._vip_cache and now - self._vip_cache[0] < 600:
            return self._vip_cache[1]
        vip = 0
        cookie = self.config.get("cookie", "")
        if cookie:
            try:
                data = await self.api.login_status(cookie)
                profile = (data.get("data") or {}).get("profile") or {}
                vip = int(profile.get("vipType", 0) or 0)
            except Exception as e:
                logger.warning(f"Netease Music plugin: get vip type failed: {e!s}")
                vip = 0
        self._vip_cache = (now, vip)
        logger.info(f"Netease Music plugin: vipType={vip}")
        return vip

    async def _quality_chain(self) -> List[str]:
        """构建点歌的音质尝试链：配置的优先音质在最前，
        其余按从高到低排列；按 VIP 等级过滤：
        - 黑胶SVIP（vipType>=110）：可用全部音质（含母带/杜比）
        - 普通黑胶VIP（vipType>0）：剔除 SVIP 专属的母带和杜比
        - 无 VIP：退回免费可获取的最高音质"""
        preferred = str(self.config.get("quality", "jymaster") or "jymaster").strip()
        chain: List[str] = []
        if preferred in QUALITY_LADDER:
            chain.append(preferred)
        for q in QUALITY_LADDER:
            if q not in chain:
                chain.append(q)
        vip = await self._get_vip_type()
        if vip >= 110:
            pass
        elif vip > 0:
            chain = [q for q in chain if q not in ("jymaster", "dolby")]
        else:
            chain = [q for q in chain if q in FREE_QUALITIES]
        return chain

    # ---------- 消息工具 ----------

    def _get_plain_text(self, event: AstrMessageEvent) -> str:
        try:
            obj = getattr(event, "message_obj", None)
            if obj is not None:
                parts = []
                for comp in getattr(obj, "message", []) or []:
                    t = getattr(comp, "text", None)
                    if t:
                        parts.append(t)
                if parts:
                    return "".join(parts).strip()
        except Exception:
            pass
        return (getattr(event, "message_str", "") or "").strip()

    @staticmethod
    def _disable_llm(event: AstrMessageEvent) -> None:
        """彻底阻断本插件消息的默认 LLM 链路。

        AstrBot v4 中 event.call_llm=True 表示禁止默认 LLM 请求；
        这里同时 stop_event()，兼容旧版本并确保后续 handler / LLM 不再执行。
        """
        try:
            event.should_call_llm(True)
        except Exception:
            try:
                event.call_llm = True
            except Exception:
                pass
        try:
            event.stop_event()
        except Exception:
            pass

    def _chain_to_cqhttp(self, chain: MessageChain) -> List[Dict[str, Any]]:
        segs: List[Dict[str, Any]] = []
        for comp in chain.chain:
            if isinstance(comp, Plain):
                segs.append({"type": "text", "data": {"text": comp.text}})
            elif isinstance(comp, Image):
                f = getattr(comp, "file", None)
                url = getattr(comp, "url", None)
                b64 = getattr(comp, "base64", None)
                if f:
                    segs.append({"type": "image", "data": {"file": f}})
                elif b64:
                    segs.append({"type": "image", "data": {"file": "base64://" + b64}})
                elif url:
                    segs.append({"type": "image", "data": {"file": url}})
                else:
                    raise ValueError("Image component has no file/url/base64")
            elif isinstance(comp, Record):
                f = getattr(comp, "file", None) or getattr(comp, "url", None)
                if not f:
                    raise ValueError("Record component has no file/url")
                segs.append({"type": "record", "data": {"file": f}})
            elif isinstance(comp, File):
                f = getattr(comp, "file", None)
                if not f:
                    raise ValueError("File component has no file")
                segs.append({"type": "file", "data": {"file": f, "name": getattr(comp, "name", None)}})
            else:
                raise ValueError(f"unsupported component: {type(comp).__name__}")
        return segs

    @staticmethod
    def _get_cqhttp_client(event: AstrMessageEvent):
        try:
            if str(event.get_platform_name()).lower() != "aiocqhttp":
                return None
        except Exception:
            return None
        client = getattr(event, "bot", None) or getattr(event, "client", None)
        if client is None:
            return None
        return getattr(client, "api", None) or client

    @staticmethod
    def _get_event_message_id(event: AstrMessageEvent) -> Optional[int]:
        try:
            obj = getattr(event, "message_obj", None)
            if obj is not None:
                mid = getattr(obj, "message_id", None)
                if mid:
                    return int(mid)
        except Exception:
            pass
        try:
            mid = getattr(event, "message_id", None)
            if mid:
                return int(mid)
        except Exception:
            pass
        return None

    async def _send_track(self, event: AstrMessageEvent, chain: MessageChain) -> Optional[int]:
        try:
            api = self._get_cqhttp_client(event)
            if api is not None:
                segs = self._chain_to_cqhttp(chain)
                if "GROUP" in str(event.get_message_type()).upper():
                    res = await api.call_action("send_group_msg", group_id=event.get_group_id(), message=segs)
                else:
                    res = await api.call_action("send_private_msg", user_id=event.get_sender_id(), message=segs)
                if isinstance(res, dict):
                    data = res.get("data") or {}
                    mid = res.get("message_id") or data.get("message_id")
                    if mid:
                        return int(mid)
        except Exception as e:
            logger.warning(f"Netease Music plugin: tracked send failed, fallback. {e!s}")
        await event.send(chain)
        return None

    async def _recall(self, event: AstrMessageEvent, message_id: Optional[int]) -> bool:
        if not message_id:
            return False
        try:
            api = self._get_cqhttp_client(event)
            if api is None:
                if not self._recall_unsupported_warned:
                    self._recall_unsupported_warned = True
                    logger.warning(
                        "Netease Music plugin: current platform does not support "
                        "message recall, cleanup will be skipped."
                    )
                return False
            res = await api.call_action("delete_msg", message_id=message_id)
            if isinstance(res, dict):
                status = str(res.get("status", "")).lower()
                retcode = res.get("retcode")
                if status == "failed" or (retcode is not None and int(retcode) != 0):
                    logger.warning(
                        f"Netease Music plugin: recall {message_id} rejected: {res}"
                    )
                    return False
            return True
        except Exception as e:
            logger.warning(f"Netease Music plugin: failed to recall {message_id}: {e!s}")
        return False

    async def _recall_user_message(self, event: AstrMessageEvent) -> bool:
        mid = self._get_event_message_id(event)
        if not mid:
            return False
        return await self._recall(event, mid)

    def _track_pending_recall(self, event: AstrMessageEvent, msg_id: Optional[int]) -> None:
        if not msg_id:
            return
        try:
            sid = event.get_session_id()
            mid = int(msg_id)
            self.download_pending_recall.setdefault(sid, []).append(mid)
            self._pending_recall_times[mid] = time.time()
        except Exception:
            pass

    def _track_user_message(self, event: AstrMessageEvent) -> None:
        self._track_pending_recall(event, self._get_event_message_id(event))

    async def _send_download_msg(self, event: AstrMessageEvent, chain: MessageChain) -> Optional[int]:
        mid = await self._send_track(event, chain)
        self._track_pending_recall(event, mid)
        return mid

    async def _recall_all_pending(self, event: AstrMessageEvent) -> int:
        sid = event.get_session_id()
        pending = self.download_pending_recall.pop(sid, [])
        if not pending:
            return 0
        seen = set()
        unique_ids: List[int] = []
        for mid in pending:
            if mid in seen:
                continue
            seen.add(mid)
            unique_ids.append(mid)
        count = 0
        for mid in unique_ids:
            ok = await self._recall(event, mid)
            self._pending_recall_times.pop(int(mid), None)
            if ok:
                count += 1
        return count

    async def _recall_pending_except(self, event: AstrMessageEvent, keep_ids: List[Optional[int]]) -> int:
        """撤回下载会话的中间消息，但保留歌曲列表等指定消息。"""
        sid = event.get_session_id()
        keep = {int(mid) for mid in keep_ids if mid}
        pending = self.download_pending_recall.get(sid, [])
        recall_ids: List[int] = []
        remaining: List[int] = []
        for mid in pending:
            if int(mid) in keep:
                remaining.append(int(mid))
            else:
                recall_ids.append(int(mid))
        self.download_pending_recall[sid] = remaining
        for mid in recall_ids:
            self._pending_recall_times.pop(mid, None)
        return await self._recall_ids(event, recall_ids)

    async def _recall_ids(self, event: AstrMessageEvent, msg_ids: List[Optional[int]]) -> int:
        """按顺序撤回一组消息（自动去重、跳过空值）。

        QQ 对连续撤回有频率限制，一次撤太多会只成功最后几条。这里分批撤退：
        每条之间留间隔，失败的等一会儿再补，最多补两轮。
        """
        seen = set()
        pending: List[int] = []
        for mid in msg_ids:
            if not mid or mid in seen:
                continue
            seen.add(mid)
            pending.append(int(mid))
        if not pending:
            return 0
        if self._get_cqhttp_client(event) is None:
            if not self._recall_unsupported_warned:
                self._recall_unsupported_warned = True
                logger.warning(
                    "Netease Music plugin: current platform does not support "
                    "message recall, cleanup will be skipped."
                )
            return 0

        count = 0
        for attempt in range(3):
            if not pending:
                break
            if attempt > 0:
                await asyncio.sleep(1.5 * attempt)
            failed: List[int] = []
            for mid in pending:
                if await self._recall(event, mid):
                    count += 1
                else:
                    failed.append(mid)
                await asyncio.sleep(0.35)
            pending = failed
        if pending:
            logger.warning(
                f"Netease Music plugin: {len(pending)} message(s) could not be recalled: {pending}"
            )
        return count

    async def _flush_expired_pending(self, event: AstrMessageEvent, max_age: int = 100) -> int:
        """把快到平台撤回时限的提示先撤掉，剩下的留到整批下载完再统一撤回。

        QQ 群消息约 2 分钟内可撤回，批量下载超过这个时间时要提前收掉旧提示，
        否则最后统一撤回时旧消息已经过期。
        """
        sid = event.get_session_id()
        pending = self.download_pending_recall.get(sid) or []
        if not pending:
            return 0
        now = time.time()
        expired: List[int] = []
        remaining: List[int] = []
        for mid in pending:
            mid_int = int(mid)
            sent_at = self._pending_recall_times.get(mid_int, now)
            if now - sent_at > max_age:
                expired.append(mid_int)
            else:
                remaining.append(mid_int)
        if not expired:
            return 0
        self.download_pending_recall[sid] = remaining
        for mid in expired:
            self._pending_recall_times.pop(mid, None)
        return await self._recall_ids(event, expired)

    async def _recall_and_forget(self, event: AstrMessageEvent, msg_id: Optional[int]) -> bool:
        """撤回单条消息，并从待撤回列表里移除，避免之后重复撤回。"""
        if not msg_id:
            return False
        sid = event.get_session_id()
        pending = self.download_pending_recall.get(sid) or []
        self.download_pending_recall[sid] = [m for m in pending if int(m) != int(msg_id)]
        self._pending_recall_times.pop(int(msg_id), None)
        return await self._recall(event, msg_id)

    async def _recall_quiet(self, event: AstrMessageEvent, msg_id: Optional[int]) -> bool:
        """尽力撤回单条消息；失败不重试、不报错（切换列表时用）。"""
        if not msg_id:
            return False
        sid = event.get_session_id()
        pending = self.download_pending_recall.get(sid) or []
        self.download_pending_recall[sid] = [m for m in pending if int(m) != int(msg_id)]
        self._pending_recall_times.pop(int(msg_id), None)
        return await self._recall(event, msg_id)

    async def _switch_list_cleanup(self, event: AstrMessageEvent, session_id: str) -> None:
        """切换到新列表时，尽力撤回上一个会话的列表与提示（失败就放弃）。"""
        old_us = self.waiting_users.pop(session_id, None)
        seen: set = set()
        ids: List[int] = []
        if old_us:
            for mid in [old_us.get("msg_id"), *(old_us.get("list_msg_ids") or [])]:
                if mid and int(mid) not in seen:
                    seen.add(int(mid))
                    ids.append(int(mid))
        pending = self.download_pending_recall.pop(session_id, None) or []
        for mid in pending:
            if mid and int(mid) not in seen:
                seen.add(int(mid))
                ids.append(int(mid))
        for mid in ids:
            await self._recall_quiet(event, mid)

    def _load_saved_cookie(self):
        if self.config.get("cookie"):
            return
        try:
            if os.path.isfile(self._cookie_path):
                with open(self._cookie_path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                if saved.get("cookie"):
                    self.config["cookie"] = saved["cookie"]
                    logger.info("Netease Music plugin: Restored login cookie.")
        except Exception as e:
            logger.warning(f"Netease Music plugin: Failed to load cookie: {e!s}")

    def _save_cookie(self, cookie: str):
        try:
            with open(self._cookie_path, "w", encoding="utf-8") as f:
                json.dump({"cookie": cookie}, f)
        except Exception as e:
            logger.warning(f"Netease Music plugin: Failed to save cookie: {e!s}")

    async def initialize(self):
        self.cleanup_task = asyncio.create_task(self._periodic_cleanup())
        logger.info("Netease Music plugin: cleanup task started.")
        if not self._ffmpeg_path:
            try:
                path = await _download_ffmpeg_from_pypi(
                    self.http_session, str(self.data_dir)
                )
                if path:
                    self._apply_ffmpeg_path(path)
            except Exception as e:
                logger.warning(
                    f"Netease Music plugin: prepare ffmpeg failed: {e!s}"
                )
        if getattr(self.api, "is_direct", False):
            logger.info("Netease Music plugin: using built-in NetEase direct API.")
        else:
            try:
                timeout = aiohttp.ClientTimeout(total=10)
                async with self.http_session.get(self.api.base_url, timeout=timeout) as r:
                    await r.read()
                logger.info(f"Netease Music plugin: API reachable at {self.api.base_url}")
            except Exception as e:
                logger.error(
                    "Netease Music plugin: API not reachable at "
                    f"{self.api.base_url}: {type(e).__name__}: {e!s}"
                )
    async def terminate(self):
        if self.cleanup_task and not self.cleanup_task.done():
            self.cleanup_task.cancel()
            try:
                await self.cleanup_task
            except asyncio.CancelledError:
                pass
        if self._qq_qr_task and not self._qq_qr_task.done():
            self._qq_qr_task.cancel()
        for task in self._session_timers.values():
            task.cancel()
        self._session_timers.clear()
        for task in self.download_timers.values():
            task.cancel()
        self.download_timers.clear()
        if self.http_session and not self.http_session.closed:
            await self.http_session.close()
        # 插件卸载时尽量清掉本次运行留下的临时文件
        try:
            self._cleanup_temp_files(max_age=0)
        except Exception as e:
            logger.debug(f"Netease Music plugin: temp cleanup on terminate failed: {e!s}")

    async def _periodic_cleanup(self):
        while True:
            try:
                await asyncio.sleep(60)
                self._cleanup_expired_sessions()
                self._cleanup_temp_files()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                # 清理任务本身不能挂掉，否则后续临时文件会一直堆积
                logger.warning(f"Netease Music plugin: cleanup error: {e!s}")

    def _cleanup_expired_sessions(self) -> None:
        """回收已超时的点歌 / 下载会话。

        这两类会话有自己的看门狗负责超时提示与收尾，这里只做兜底，
        避免插件重启后残留的会话一直占用内存。
        """
        now = time.time()
        expired = [
            sid for sid, us in self.waiting_users.items()
            if us.get("expire", 0) < now
            and not us.get("busy")
            and sid not in self._session_timers
            and sid not in self.download_timers
        ]
        for sid in expired:
            self._stop_song_timer(sid)
            self._stop_download_timer(sid)
            self.waiting_users.pop(sid, None)
            self.download_pending_recall.pop(sid, None)

    def _cleanup_temp_files(self, max_age: int = 3600) -> int:
        """删除临时目录中超过 ``max_age`` 秒的残留文件。

        目录被系统清理掉时会自动重建，不作为错误抛出。
        """
        if not os.path.isdir(self.temp_dir):
            self._ensure_temp_dir()
            return 0
        now = time.time()
        removed = 0
        try:
            filenames = os.listdir(self.temp_dir)
        except OSError as e:
            logger.warning(f"Netease Music plugin: list temp dir failed: {e!s}")
            return 0
        for filename in filenames:
            filepath = os.path.join(self.temp_dir, filename)
            try:
                if not os.path.isfile(filepath):
                    continue
                if now - os.path.getmtime(filepath) <= max_age:
                    continue
                os.remove(filepath)
                removed += 1
            except FileNotFoundError:
                # 并发发送/清理时文件可能已被删除，直接跳过
                continue
            except OSError as e:
                logger.debug(
                    f"Netease Music plugin: skip temp file {filename}: {e!s}"
                )
        return removed

    def _start_song_timer(self, session_id: str):
        old = self._session_timers.get(session_id)
        if old and not old.done():
            old.cancel()
        self._session_timers[session_id] = asyncio.create_task(self._song_timeout_watchdog(session_id))

    def _stop_song_timer(self, session_id: str):
        task = self._session_timers.pop(session_id, None)
        if task and not task.done():
            task.cancel()

    async def _song_timeout_watchdog(self, session_id: str):
        """点歌会话看门狗：1分50秒无操作时单独发提示并结束会话。

        结束动作（含撤回列表）赶在 QQ 2 分钟撤回窗口内完成，
        保证列表等中间消息一定能撤掉。"""
        try:
            while True:
                us = self.waiting_users.get(session_id)
                if not us or us.get("stage") not in POINT_SONG_STAGES:
                    return
                remain = us.get("expire", 0) - time.time()
                if remain <= 0:
                    break
                await asyncio.sleep(min(remain, 5))

            us = self.waiting_users.get(session_id)
            if not us or us.get("stage") not in POINT_SONG_STAGES:
                return
            if time.time() < us.get("expire", 0):
                return  # 刚刚续期了，交给新的看门狗
            self.waiting_users.pop(session_id, None)
            self._session_timers.pop(session_id, None)
            event = us.get("_event")
            if event:
                # 此刻距离列表发出约 1 分 50 秒，仍在 QQ 撤回窗口内
                list_msg_ids = list(us.get("list_msg_ids") or [])
                if not list_msg_ids and us.get("msg_id"):
                    list_msg_ids = [us.get("msg_id")]
                await self._recall_ids(event, list_msg_ids)
                # 撤回期间如果主人已经开了新会话，就不要动新会话的待撤回消息
                if self.waiting_users.get(session_id) is not None:
                    return
                await self._recall_all_pending(event)
                if self.waiting_users.get(session_id) is not None:
                    return
                try:
                    await event.send(MessageChain([Plain(
                        "1 分 50 秒到啦…本喵没有等到数字喵…\n"
                        "消息收好爪，先收工下班啦~\n"
                        "想听歌随时再 /点歌 哦！ (=;ω;=)"
                    )]))
                except Exception as e:
                    logger.warning(f"Netease Music plugin: timeout end msg failed: {e!s}")
        except asyncio.CancelledError:
            pass
        finally:
            if self._session_timers.get(session_id) is asyncio.current_task():
                self._session_timers.pop(session_id, None)

    def _start_download_timer(self, session_id: str):
        old = self.download_timers.get(session_id)
        if old and not old.done():
            old.cancel()
        self.download_timers[session_id] = asyncio.create_task(self._download_timeout_watchdog(session_id))

    def _stop_download_timer(self, session_id: str):
        task = self.download_timers.pop(session_id, None)
        if task and not task.done():
            task.cancel()

    async def _download_timeout_watchdog(self, session_id: str):
        """下载会话看门狗：100 秒没有新的点歌/下载操作时收尾。

        收尾时撤回选择提示、中间提示和用户指令；下载歌曲列表保留，
        等用户切换到其他列表时才撤回上一张。
        """
        try:
            while True:
                us = self.waiting_users.get(session_id)
                if not us or us.get("stage") not in DOWNLOAD_STAGES:
                    self.download_timers.pop(session_id, None)
                    return
                if us.get("busy"):
                    await asyncio.sleep(5)
                    continue
                remain = us.get("expire", 0) - time.time()
                if remain > 0:
                    await asyncio.sleep(min(remain, 5))
                    continue

                self.waiting_users.pop(session_id, None)
                self.download_timers.pop(session_id, None)
                event = us.get("_event")
                if not event:
                    self.download_pending_recall.pop(session_id, None)
                    return

                # 超时收尾：下载歌曲列表不在撤回范围，保留给用户继续选；
                # 选择提示、中间提示和用户指令撤回。
                keep_ids: List[Optional[int]] = []
                if us.get("stage") == "track":
                    if us.get("msg_id"):
                        keep_ids.append(us.get("msg_id"))
                    keep_ids.extend(us.get("list_msg_ids") or [])
                await self._recall_pending_except(event, keep_ids)
                # 撤回期间如果主人已经开了新会话，就不要动新会话的待撤回消息
                if self.waiting_users.get(session_id) is not None:
                    return
                self.download_pending_recall.pop(session_id, None)
                return
        except asyncio.CancelledError:
            pass
        finally:
            if self.download_timers.get(session_id) is asyncio.current_task():
                self.download_timers.pop(session_id, None)

    @staticmethod
    def _extract_playlist_id(text: str) -> Optional[int]:
        if not text:
            return None
        s = text.strip()
        if s.isdigit():
            return int(s)
        m = re.search(r"[?&]id=(\d+)", s)
        if m:
            return int(m.group(1))
        m = re.search(r"playlist[/=](\d+)", s)
        if m:
            return int(m.group(1))
        m = re.search(r"(?<!\d)(\d{6,})(?!\d)", s)
        if m:
            return int(m.group(1))
        return None

    @staticmethod
    def _extract_qq_playlist_id(text: str) -> Optional[int]:
        """从用户提供的 QQ 歌单链接 / ID 中提取歌单 ID（不读取账号歌单）。"""
        if not text:
            return None
        s = text.strip()
        if s.isdigit() and len(s) >= 5:
            return int(s)
        m = re.search(r"playlist/(\d+)", s)
        if m:
            return int(m.group(1))
        m = re.search(r"[?&](?:disstid|id)=(\d+)", s)
        if m:
            return int(m.group(1))
        return None

    @staticmethod
    def _song_artists(song: Dict[str, Any]) -> str:
        if song.get("artists"):
            return " / ".join(a.get("name", "") for a in song["artists"])
        return " / ".join(ar.get("name", "") for ar in (song.get("ar") or []))

    @staticmethod
    def _primary_artist(song: Dict[str, Any]) -> str:
        """主作者（第一个歌手），用于文件名与内嵌标签。"""
        artists = song.get("artists") or song.get("ar") or []
        for artist in artists:
            if isinstance(artist, dict):
                name = str(artist.get("name") or "").strip()
                if name:
                    return name
        return ""

    @staticmethod
    def _song_artist_list(song: Dict[str, Any]) -> List[str]:
        artists = song.get("ar") or song.get("artists") or []
        names: List[str] = []
        for artist in artists:
            if not isinstance(artist, dict):
                continue
            name = artist.get("name")
            if name:
                names.append(str(name))
            for alias in artist.get("alias") or artist.get("alia") or []:
                if alias and str(alias) not in names:
                    names.append(str(alias))
        return names

    @staticmethod
    def _song_album(song: Dict[str, Any]) -> str:
        return (song.get("album") or song.get("al") or {}).get("name") or "未知专辑"

    @staticmethod
    def _song_duration(song: Dict[str, Any]) -> int:
        return song.get("duration") or song.get("dt") or 0

    @filter.command("163help")
    async def help_handler(self, event: AstrMessageEvent):
        self._disable_llm(event)
        help_text = (
            "喵~ 主人欢迎回来！这里是猫猫播放器 (=^･ω･^=)\n"
            "================================\n"
            "\n"
            "【点歌】\n"
            "  /点歌 <关键词>       先选平台：1 网易云 / 2 企鹅音乐\n"
            "  /163music <关键词>   直接用网易云音乐找歌\n"
            "  /QQmusic <关键词>    直接用企鹅音乐（QQ音乐）找歌\n"
            "  例：/点歌 Lemon\n"
            "  例：/QQmusic 晴天\n"
            "  说个歌名或歌手名，本喵竖起耳朵就去叼喵~\n"
            "\n"
            "【歌单下载】\n"
            "  /163下载              翻出主人的歌单小仓库（仅管理员）\n"
            "  /163下载 <歌单ID>     叼回指定歌单\n"
            "  /163下载 <分享链接>   直接贴链接也可以喵\n"
            "  /163下载 <关键词>     搜歌手或歌曲下载\n"
            "  例：/163下载 2935523602\n"
            "  例：/163下载 周杰伦\n"
            "  /QQ下载 <歌名/歌手>   企鹅音乐下载（按歌名/歌手搜索）\n"
            "  /QQ下载 <歌单链接/ID> 下载用户提供的 QQ 歌单（不读账号歌单）\n"
            "\n"
            "【翻页与选择】\n"
            "  点歌：回复数字选一首（全局编号）\n"
            "  下载：回复数字可多个，如 1 2 3\n"
            "  p2 或 /p2      翻到第 2 页\n"
            "  回复 *         本喵就收爪休息喵\n"
            "  点歌 1 分 50 秒、下载 100 秒没新操作，\n"
            "  本喵会自动清理中间消息并收爪下班喵\n"
            "  下载结束后只保留歌曲文件喵\n"
            "\n"
            "【登录】\n"
            "  /login     选择平台扫码登录（1 网易云 / 2 企鹅音乐）\n"
            "  /logins    看看两个平台的登录状态\n"
            "\n"
            "【小贴士】\n"
            "  · 点歌会同时发文件和语音；\n"
            "    文件发不出去时，只发语音并提示喵~\n"
            "  · 本喵默认叼「超清母带」级别的鱼，\n"
            "    项圈等级不够时自动换成当前能叼动\n"
            "    的最肥美的一条喵（VIP自动降级）\n"
            "  · 下载的歌会把封面、歌名、歌手、逐字歌词\n"
            "    像藏小鱼干一样仔细藏进文件里喵\n"
            "  · 搜索数量、每页数量、最大抓取数\n"
            "    都能在插件配置里调整喵\n"
            "\n"
            "================================\n"
            "随时叫本喵哦，主人~ (ฅ'ω'ฅ)"
        )
        await event.send(MessageChain([Plain(help_text)]))

    @filter.command("163music")
    async def cmd_handler(self, event: AstrMessageEvent, keyword: str = ""):
        # /163music 固定使用网易云，不询问平台
        await self._handle_music_request(event, keyword, platform="netease")

    @filter.command("点歌")
    async def diange_handler(self, event: AstrMessageEvent, keyword: str = ""):
        await self._handle_music_request(event, keyword)

    @filter.command("QQmusic")
    async def qqmusic_handler(self, event: AstrMessageEvent, keyword: str = ""):
        await self._handle_qq_music_request(event, keyword)

    @filter.command("qqmusic")
    async def qqmusic_lower_handler(self, event: AstrMessageEvent, keyword: str = ""):
        await self._handle_qq_music_request(event, keyword)

    async def _handle_music_request(
        self, event: AstrMessageEvent, keyword: str = "",
        platform: Optional[str] = None,
    ):
        self._disable_llm(event)
        session_id = event.get_session_id()
        self._stop_song_timer(session_id)
        self._stop_download_timer(session_id)
        await self._switch_list_cleanup(event, session_id)
        logger.info(
            f"Netease Music plugin: music request, keyword={keyword!r}, "
            f"platform={platform!r}"
        )
        if not keyword.strip():
            await event.send(MessageChain([Plain(
                "喵呜~ 主人想让本喵放什么歌呀？\n"
                "本喵歪着头等主人开口呢，比如：\n"
                "  /点歌 Lemon          （可选平台）\n"
                "  /163music Lemon      （直接用网易云）\n"
                "  /QQmusic Lemon       （直接用企鹅音乐）\n"
                "只要说出口，立刻叼回来给主人喵！ (=ΦωΦ=)"
            )]))
            return
        if platform:
            await self.ask_search_type(event, keyword.strip(), platform)
        else:
            await self.ask_platform(event, keyword.strip())

    async def _handle_qq_music_request(self, event: AstrMessageEvent, keyword: str = ""):
        self._disable_llm(event)
        session_id = event.get_session_id()
        self._stop_song_timer(session_id)
        self._stop_download_timer(session_id)
        await self._switch_list_cleanup(event, session_id)
        logger.info(f"Netease Music plugin: QQmusic request, keyword={keyword!r}")
        if not keyword.strip():
            await event.send(MessageChain([Plain(
                "喵呜~ 主人想听企鹅音乐（QQ音乐）的什么歌呀？\n"
                "比如：/QQmusic 晴天\n"
                "也可以 /点歌 <关键词> 后选择 2 企鹅音乐喵~"
            )]))
            return
        await self.ask_search_type(event, keyword.strip(), "qq")

    @filter.command("QQ下载")
    async def qq_download_handler(self, event: AstrMessageEvent, keyword: str = ""):
        self._disable_llm(event)
        session_id = event.get_session_id()
        self._stop_song_timer(session_id)
        self._stop_download_timer(session_id)
        await self._switch_list_cleanup(event, session_id)

        raw = self._get_plain_text(event)
        raw = re.sub(r"^[/!！]?QQ下载\s*", "", raw).strip()
        if not raw:
            raw = (keyword or "").strip()
        logger.info(f"猫猫播放器: /QQ下载, raw={raw!r}")
        if not raw:
            await event.send(MessageChain([Plain(
                "喵~ 企鹅音乐下载需要歌名或歌手名喵！\n"
                "例如：/QQ下载 晴天\n"
                "或 /QQ下载 周杰伦\n"
                "也可以贴你自己的 QQ 歌单链接/ID 喵~"
            )]))
            return
        pid = self._extract_qq_playlist_id(raw)
        if pid is not None:
            await self._show_qq_playlist_tracks(event, pid, raw)
            return
        self._track_user_message(event)
        msg_id = await self._send_download_msg(event, MessageChain([Plain(
            f"喵~ 主人想在企鹅音乐下载「{raw}」呀！\n"
            "回复数字告诉本喵去哪里找：\n"
            "  1. 搜歌手（按歌手名下载）\n"
            "  2. 搜歌曲（按歌名下载）"
        )]))
        self.waiting_users[session_id] = {
            "stage": "qqdl_type",
            "keyword": raw,
            "expire": time.time() + DOWNLOAD_IDLE_SECONDS,
            "busy": False,
            "msg_id": msg_id,
            "_event": event,
        }
        self._start_download_timer(session_id)

    @filter.command("163下载")
    async def download_handler(self, event: AstrMessageEvent, playlist_id: str = ""):
        self._disable_llm(event)
        session_id = event.get_session_id()
        self._stop_song_timer(session_id)
        self._stop_download_timer(session_id)
        await self._switch_list_cleanup(event, session_id)

        raw = self._get_plain_text(event)
        raw = re.sub(r"^[/!！]?163下载\s*", "", raw).strip()
        if not raw:
            raw = (playlist_id or "").strip()

        logger.info(f"Netease Music plugin: /163下载, raw={raw!r}")

        is_admin = False
        try:
            is_admin = bool(event.is_admin())
        except Exception:
            is_admin = False

        if not raw:
            if not is_admin:
                await event.send(MessageChain([Plain(
                    "喵？歌单仓库只有主人能直接翻喵~\n"
                    "非管理员请在 /163下载 后面加上歌单链接或歌曲信息，\n"
                    "例如：/163下载 https://music.163.com/playlist?id=2935523602\n"
                    "或 /163下载 周杰伦 晴天"
                )]))
                return
            if not self.config.get("cookie"):
                await event.send(MessageChain([Plain(
                    "呜喵…歌单仓库的门没登录打不开喵…\n"
                    "主人用 /login 扫一下「喵之契约」，\n"
                    "给本喵系上项圈好不好嘛？ (=;ω;=)"
                )]))
                return
            await self.show_user_playlists(event)
            return

        if not self.config.get("cookie"):
            await event.send(MessageChain([Plain(
                "呜喵…歌单仓库的门没登录打不开喵…\n"
                "主人用 /login 扫一下「喵之契约」，\n"
                "给本喵系上项圈好不好嘛？ (=;ω;=)"
            )]))
            return

        pid = self._extract_playlist_id(raw)
        if pid is not None:
            await self.show_playlist_tracks(event, pid, "")
            return

        await self._start_download_search(event, raw)

    @filter.command("login")
    async def login_handler(self, event: AstrMessageEvent):
        self._disable_llm(event)
        if not event.is_admin():
            await event.send(MessageChain([Plain(
                "喵嗷！这是主人的专属铃铛喵！\n"
                "别人乱碰的话，本喵会炸毛的哦 (｀ω´)"
            )]))
            return
        raw = self._get_plain_text(event)
        arg = re.sub(r"^[/!！]?login\s*", "", raw).strip()
        if arg in ("1", "2"):
            if arg == "1":
                await self._login_netease(event)
            else:
                await self._login_qq(event)
            return
        session_id = event.get_session_id()
        self._stop_song_timer(session_id)
        msg_id = await self._send_track(event, MessageChain([Plain(
            "喵~ 主人要登录哪个平台呀？回复数字告诉喵：\n"
            "  1. 网易云音乐\n"
            "  2. 企鹅音乐（QQ音乐）\n"
            "QQ 音乐的二维码支持 QQ音乐 App / QQ / 微信 扫一扫喵~"
        )]))
        self.waiting_users[session_id] = {
            "stage": "login_platform",
            "expire": time.time() + POINT_SONG_IDLE_SECONDS,
            "msg_id": msg_id,
            "_event": event,
        }

    async def _login_netease(self, event: AstrMessageEvent):
        if self._qr_task and not self._qr_task.done():
            self._qr_task.cancel()
        try:
            key = await self.api.qr_key()
            qrimg = await self.api.qr_create(key) if key else None
        except Exception as e:
            logger.error(f"猫猫播放器: QR error: {e!s}")
            await event.send(MessageChain([Plain("呜喵…本喵没能画好二维码…再试一次好不好嘛？ (=;ω;=)")]))
            return
        if not key or not qrimg:
            await event.send(MessageChain([Plain("呜喵…二维码生不出来…本喵的网络胡须好像打结了喵…")]))
            return
        b64 = qrimg.split(",", 1)[-1]
        await event.send(MessageChain([
            Plain(
                "喵~ 请主人打开网易云音乐APP，\n"
                "扫一扫下面这张「喵之契约」！\n"
                "扫完在手机上点「确认登录」，\n"
                "本喵会竖着尾巴等好消息的喵~ (=^･ω･^=)"
            ),
            Image.fromBase64(b64),
        ]))
        self._qr_phase = "scanning"
        self._qr_task = asyncio.create_task(self._poll_qr(key, event))

    async def _login_qq(self, event: AstrMessageEvent):
        if self._qq_qr_task and not self._qq_qr_task.done():
            self._qq_qr_task.cancel()
        try:
            qrsig, b64 = await self.qq_api.qr_create()
        except Exception as e:
            logger.error(f"猫猫播放器: QQ QR error: {e!s}")
            await event.send(MessageChain([Plain("呜喵…企鹅音乐的二维码没画出来…稍后再试一次好不好嘛？ (=;ω;=)")]))
            return
        await event.send(MessageChain([
            Plain(
                "喵~ 请用 QQ音乐 App / QQ / 微信 扫一扫下面的二维码！\n"
                "扫完在手机上点「确认登录」，\n"
                "本喵会竖着尾巴等好消息的喵~ (=^･ω･^=)"
            ),
            Image.fromBase64(b64),
        ]))
        self._qq_qr_task = asyncio.create_task(self._poll_qq_qr(qrsig, event))

    async def _poll_qq_qr(self, qrsig: str, event: AstrMessageEvent):
        last_code = None
        try:
            for _ in range(60):
                await asyncio.sleep(2)
                try:
                    res = await self.qq_api.qr_check(qrsig)
                except Exception as e:
                    logger.warning(f"猫猫播放器: QQ qr_check error: {e!s}")
                    continue
                code = res.get("code")
                if code == 66:
                    pass
                elif code == 67:
                    if last_code != 67:
                        await event.send(MessageChain([Plain(
                            "喵！本喵看到主人扫到了！\n"
                            "快在手机上点「确认登录」，\n"
                            "尾巴都已经翘起来等着啦！ (=^･ω･^=)"
                        )]))
                elif code == 0:
                    url = res.get("url") or ""
                    if not url:
                        continue
                    # check_sig 的 ptsigx 是一次性的，换票失败后不能原样重试，
                    # 否则第二次只会拿到空的 p_skey，掩盖真正的失败原因。
                    cred = None
                    last_err: Optional[Exception] = None
                    try:
                        cred = await self.qq_api.exchange_credential(
                            url, res.get("cookies")
                        )
                    except Exception as e:
                        last_err = e
                        logger.error(
                            f"猫猫播放器: QQ credential exchange error: {e!s}"
                        )
                    if not cred:
                        reason = str(last_err)[:80] if last_err else "未知原因"
                        await event.send(MessageChain([Plain(
                            "呜喵…企鹅音乐的登录凭证没换到…\n"
                            f"（{reason}）\n"
                            "主人再扫一次 /login 好不好嘛？ (=;ω;=)"
                        )]))
                        return
                    nick = cred.get("nick") or ""
                    name_line = f"  昵称：{nick}\n" if nick else ""
                    await event.send(MessageChain([Plain(
                        "契约达成，企鹅音乐登录成功啦喵！\n"
                        + name_line
                        + "以后想听什么歌，摇摇喵的铃铛就好啦~ (=￣ω￣=)"
                    )]))
                    return
                elif code == 68:
                    await event.send(MessageChain([Plain(
                        "呜喵…主人在手机上取消了企鹅音乐登录喵…\n"
                        "想登的话再 /login 画一张吧~"
                    )]))
                    return
                elif code == 65:
                    await event.send(MessageChain([Plain(
                        "呜喵…企鹅音乐的二维码过期了喵…\n"
                        "重新用 /login 画一张吧~"
                    )]))
                    return
                last_code = code
            await event.send(MessageChain([Plain(
                "喵呜…等太久了，企鹅音乐的二维码过期了喵…重新 /login 一下吧~"
            )]))
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"猫猫播放器: QQ QR polling error: {e!s}")

    @filter.command("logins")
    async def login_status_handler(self, event: AstrMessageEvent):
        self._disable_llm(event)
        if not event.is_admin():
            await event.send(MessageChain([Plain("喵？项圈状态只有主人能看喵~ 不给看不给看，哼喵 (｀ω´)")]))
            return
        lines: List[str] = []
        cookie = self.config.get("cookie", "")
        if cookie:
            try:
                data = await self.api.login_status(cookie)
                profile = data.get("data", {}).get("profile")
                if profile:
                    try:
                        vip_type = int(profile.get("vipType", 0) or 0)
                    except (TypeError, ValueError):
                        vip_type = 0
                    try:
                        red_vip = int(profile.get("redVipLevel", 0) or 0)
                    except (TypeError, ValueError):
                        red_vip = 0
                    if vip_type == 110 or red_vip >= 7:
                        vip = "黑胶SVIP（项圈都镶钻了喵！）"
                    elif vip_type == 10:
                        vip = "黑胶VIP（连毛色都亮了喵）"
                    elif vip_type == 11:
                        vip = "试用黑胶VIP（借来的项圈喵）"
                    elif vip_type > 0:
                        vip = f"VIP（vipType={vip_type}）"
                    else:
                        vip = "普通账号"
                    lines.append(
                        "【网易云】已登录\n"
                        f"  昵称：{profile.get('nickname', '未知')}\n"
                        f"  类型：{vip}"
                    )
                else:
                    lines.append("【网易云】项圈松了，登录已失效喵…")
            except Exception as e:
                logger.error(f"猫猫播放器: login status error: {e!s}")
                lines.append("【网易云】检查登录状态失败喵…")
        else:
            lines.append("【网易云】未登录喵…用 /login 选 1 扫码吧~")

        if self.qq_api.is_logged_in():
            info = await self.qq_api.login_info()
            nick = info.get("nick") or self.qq_api.credential.get("nick") or "未知"
            try:
                vip_type = int(info.get("vipType") or 0)
            except (TypeError, ValueError):
                vip_type = 0
            try:
                vip_level = int(info.get("vipLevel") or 0)
            except (TypeError, ValueError):
                vip_level = 0
            if vip_type >= 2:
                vip = "超级会员 SVIP"
            elif vip_type == 1:
                vip = "绿钻 VIP"
            else:
                vip = "普通账号"
            if vip_level > 0:
                vip = f"{vip} Lv.{vip_level}"
            lines.append(
                "【企鹅音乐】已登录\n"
                f"  昵称：{nick}\n"
                f"  VIP等级：{vip}"
            )
        else:
            lines.append("【企鹅音乐】未登录喵…用 /login 选 2 扫码吧~")

        await event.send(MessageChain([Plain("咕噜咕噜~ 项圈状态如下喵：\n\n" + "\n\n".join(lines))]))

    async def _poll_qr(self, key: str, event: AstrMessageEvent):
        last_code = None
        try:
            for _ in range(60):
                await asyncio.sleep(3)
                try:
                    res = await self.api.qr_check(key)
                except Exception as e:
                    logger.warning(f"Netease Music plugin: qr_check error: {e!s}")
                    continue
                code = res.get("code")
                if code == 801:
                    pass
                elif code == 802:
                    if last_code != 802:
                        self._qr_phase = "confirmed"
                        await event.send(MessageChain([Plain(
                            "喵！本喵看到主人扫到了！\n"
                            "快在手机上点「确认登录」，\n"
                            "尾巴都已经翘起来等着啦！ (=^･ω･^=)"
                        )]))
                elif code == 803:
                    cookie = res.get("cookie", "")
                    if cookie:
                        self.config["cookie"] = cookie
                        self._save_cookie(cookie)
                    self._vip_cache = None
                    self._qr_phase = "success"
                    await event.send(MessageChain([Plain(
                        "契约达成，登录成功啦喵！\n"
                        "以后想听什么歌，摇摇喵的铃铛就好啦~ (=￣ω￣=)"
                    )]))
                    return
                elif code == 800:
                    self._qr_phase = "expired"
                    await event.send(MessageChain([Plain(
                        "呜喵…「喵之契约」过期了喵…\n"
                        "重新用 /login 画一张吧~"
                    )]))
                    return
                last_code = code
            self._qr_phase = "expired"
            await event.send(MessageChain([Plain("喵呜…等太久了，本喵蜷成一团睡着了…契约也过期了喵…重新 /login 一下吧~")]))
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Netease Music plugin: QR polling error: {e!s}")

    @filter.regex(r"^[/／]?\s*[pP]\s*\d+$", priority=1000)
    async def page_handler(self, event: AstrMessageEvent):
        text = self._get_plain_text(event)
        logger.info(f"Netease Music plugin: page_handler raw={text!r}")

        m = re.match(r"^[/／]?\s*[pP]\s*(\d+)$", text)
        if not m:
            return

        session_id = event.get_session_id()
        if session_id not in self.waiting_users:
            logger.info(f"Netease Music plugin: page_handler no session {session_id}")
            return
        us = self.waiting_users[session_id]
        if time.time() > us.get("expire", 0):
            logger.info("Netease Music plugin: page_handler session expired")
            return
        self._disable_llm(event)

        stage = us.get("stage")
        page = int(m.group(1))
        if page < 1:
            page = 1

        # 点歌与下载的歌曲列表共用同一套翻页逻辑
        if stage in ("song", "track"):
            us["page"] = page
            if stage == "song":
                us["expire"] = time.time() + POINT_SONG_IDLE_SECONDS
                self._start_song_timer(session_id)
            else:
                us["expire"] = time.time() + DOWNLOAD_IDLE_SECONDS
                us["busy"] = False
            self._track_user_message(event)
            await self._render_list_page(event, session_id)
            if stage == "track":
                self._start_download_timer(session_id)
            return

    @filter.regex(r"^[\d\s,，]+$", priority=999)
    async def number_selection_handler(self, event: AstrMessageEvent):
        session_id = event.get_session_id()
        if session_id not in self.waiting_users:
            return
        us = self.waiting_users[session_id]
        if time.time() > us.get("expire", 0):
            return
        self._disable_llm(event)

        nums = [int(n) for n in re.findall(r"\d+", self._get_plain_text(event))]
        if not nums:
            return

        stage = us.get("stage", "song")

        if stage == "login_platform":
            num = nums[0]
            if num not in (1, 2):
                return
            event.stop_event()
            self._stop_song_timer(session_id)
            self.waiting_users.pop(session_id, None)
            await self._recall_and_forget(event, us.get("msg_id"))
            await self._recall_user_message(event)
            if num == 1:
                await self._login_netease(event)
            else:
                await self._login_qq(event)
            return

        if stage == "platform":
            num = nums[0]
            if num not in (1, 2):
                return
            event.stop_event()
            self._stop_song_timer(session_id)
            self.waiting_users.pop(session_id, None)
            platform = "netease" if num == 1 else "qq"
            await self.ask_search_type(event, us.get("keyword", ""), platform)
            await self._recall_and_forget(event, us.get("msg_id"))
            await self._recall_user_message(event)
            return

        if stage == "type":
            num = nums[0]
            if num not in (1, 2):
                return
            event.stop_event()
            self._stop_song_timer(session_id)
            self.waiting_users.pop(session_id, None)
            platform = us.get("platform", "netease")
            if num == 1:
                await self.search_songs_and_show(event, us["keyword"], platform)
            else:
                await self.search_artists_and_show(event, us["keyword"], platform)
            # 新列表出来之后再撤回旧提示与用户指令，避免出现空窗
            await self._recall_and_forget(event, us.get("msg_id"))
            await self._recall_user_message(event)
            return

        if stage == "artist":
            num = nums[0]
            artists = us.get("artists") or []
            if not (1 <= num <= len(artists)):
                return
            event.stop_event()
            self._stop_song_timer(session_id)
            self.waiting_users.pop(session_id, None)
            await self.show_artist_top_songs(
                event, artists[num - 1], us.get("platform", "netease")
            )
            await self._recall_and_forget(event, us.get("msg_id"))
            await self._recall_user_message(event)
            return

        if stage == "song":
            songs = us.get("items") or []
            # 点歌一次只能选一首：只取用户输入的第一个数字
            num = nums[0]
            if not (1 <= num <= len(songs)):
                return
            event.stop_event()
            self._stop_song_timer(session_id)
            self.waiting_users.pop(session_id, None)
            await self._play_selected_songs(event, songs, [num], us)
            return

        if stage == "qqdl_type":
            num = nums[0]
            if num not in (1, 2):
                return
            event.stop_event()
            keyword = us.get("keyword", "")
            self._stop_download_timer(session_id)
            self.waiting_users.pop(session_id, None)
            if num == 1:
                await self._show_qq_download_artists(event, keyword)
            else:
                await self._show_qq_download_songs(event, keyword)
            await self._recall_and_forget(event, us.get("msg_id"))
            await self._recall_user_message(event)
            return

        if stage == "qqdl_artist":
            num = nums[0]
            artists = us.get("artists") or []
            if not (1 <= num <= len(artists)):
                return
            event.stop_event()
            self._stop_download_timer(session_id)
            self.waiting_users.pop(session_id, None)
            await self._recall_and_forget(event, us.get("msg_id"))
            await self._recall_user_message(event)
            await self._start_qq_download_artist_tracks(event, artists[num - 1])
            return

        if stage == "dl_type":
            num = nums[0]
            if num not in (1, 2):
                return
            event.stop_event()
            keyword = us.get("keyword", "")
            self._stop_download_timer(session_id)
            self.waiting_users.pop(session_id, None)
            if num == 1:
                await self._show_download_artists(event, keyword)
            else:
                await self._show_download_songs(event, keyword)
            await self._recall_and_forget(event, us.get("msg_id"))
            await self._recall_user_message(event)
            return

        if stage == "dl_artist":
            num = nums[0]
            artists = us.get("artists") or []
            if not (1 <= num <= len(artists)):
                return
            event.stop_event()
            self._stop_download_timer(session_id)
            self.waiting_users.pop(session_id, None)
            await self._start_download_artist_tracks(event, artists[num - 1])
            await self._recall_and_forget(event, us.get("msg_id"))
            await self._recall_user_message(event)
            return

        if stage == "playlist":
            num = nums[0]
            playlists = us.get("playlists") or []
            if not (1 <= num <= len(playlists)):
                return
            event.stop_event()
            self._stop_download_timer(session_id)
            self.waiting_users.pop(session_id, None)
            await self._recall_quiet(event, us.get("msg_id"))
            self._track_user_message(event)
            pl = playlists[num - 1]
            await self.show_playlist_tracks(event, pl.get("id"), pl.get("name", ""))
            return

        if stage == "track":
            tracks = us.get("items") or []
            event.stop_event()
            self._track_user_message(event)
            # 批量下载期间暂停倒计时，避免下载到一半被超时收尾
            us["busy"] = True
            us["expire"] = time.time() + DOWNLOAD_IDLE_SECONDS
            self._stop_download_timer(session_id)
            try:
                for num in nums:
                    if 1 <= num <= len(tracks):
                        await self.download_selected_track(
                            event, tracks, num, us.get("platform", "netease")
                        )
                        # 批量下载较久时，先收掉接近撤回时限的提示
                        await self._flush_expired_pending(event)
                # 全部下完再统一撤回提示和数字消息，只留歌曲文件与列表
                await self._recall_all_pending(event)
            finally:
                if self.waiting_users.get(session_id) is us:
                    us["busy"] = False
                    us["expire"] = time.time() + DOWNLOAD_IDLE_SECONDS
                    self._start_download_timer(session_id)
            return

    @filter.regex(r"^\*$", priority=999)
    async def cancel_selection_handler(self, event: AstrMessageEvent):
        session_id = event.get_session_id()
        if session_id not in self.waiting_users:
            return
        us = self.waiting_users[session_id]
        if time.time() > us.get("expire", 0):
            return
        self._disable_llm(event)
        self._stop_song_timer(session_id)
        self._stop_download_timer(session_id)
        self.waiting_users.pop(session_id, None)

        list_msg_ids = list(us.get("list_msg_ids") or [])
        if not list_msg_ids and us.get("msg_id"):
            list_msg_ids = [us.get("msg_id")]

        await self._recall_ids(event, list_msg_ids)
        await self._recall_all_pending(event)
        await self._recall_user_message(event)
        await event.send(MessageChain([Plain(
            "好啦~ 本喵收爪下班，蜷回猫窝啦~\n"
            "想听歌随时摇铃铛叫喵哦！ (ฅ'ω'ฅ)"
        )]))

    @filter.event_message_type(filter.EventMessageType.ALL, priority=-1)
    async def llm_guard_handler(self, event: AstrMessageEvent):
        """点歌/下载会话进行中时，拦截所有未匹配消息，避免误触 LLM。"""
        session_id = event.get_session_id()
        us = self.waiting_users.get(session_id)
        if not us:
            return
        if time.time() > us.get("expire", 0):
            return
        self._disable_llm(event)

    async def ask_platform(self, event: AstrMessageEvent, keyword: str):
        """点歌第一步：选择音乐平台（1 网易云 / 2 企鹅音乐）。"""
        session_id = event.get_session_id()
        self._stop_song_timer(session_id)
        text = (
            f"喵~ 主人想听「{keyword}」呀！\n"
            "要听哪家的歌呢？回复数字告诉喵：\n"
            "  1. 网易云音乐\n"
            "  2. 企鹅音乐（QQ音乐）"
        )
        msg_id = await self._send_track(event, MessageChain([Plain(text)]))
        self.waiting_users[session_id] = {
            "stage": "platform",
            "keyword": keyword,
            "expire": time.time() + POINT_SONG_IDLE_SECONDS,
            "msg_id": msg_id,
            "_event": event,
        }
        self._start_song_timer(session_id)

    async def ask_search_type(self, event: AstrMessageEvent, keyword: str,
                              platform: str = "netease"):
        session_id = event.get_session_id()
        # 先停掉可能残留的旧看门狗，避免它误伤新会话
        self._stop_song_timer(session_id)
        platform = platform if platform in PLATFORM_NAMES else "netease"
        platform_name = PLATFORM_NAMES[platform]
        text = (
            f"喵~ 主人想听「{keyword}」（{platform_name}）呀！\n"
            "本喵的耳朵唰地竖起来了！\n"
            "要怎么去找呢？回复数字告诉喵：\n"
            "  1. 搜歌曲（去唱片堆里刨一刨）\n"
            "  2. 搜歌手（竖起胡须闻一闻）"
        )
        msg_id = await self._send_track(event, MessageChain([Plain(text)]))
        self.waiting_users[session_id] = {
            "stage": "type",
            "keyword": keyword,
            "platform": platform,
            "expire": time.time() + POINT_SONG_IDLE_SECONDS,
            "msg_id": msg_id,
            "_event": event,
        }
        self._start_song_timer(session_id)

    async def search_songs_and_show(self, event: AstrMessageEvent, keyword: str,
                                    platform: str = "netease"):
        try:
            if platform == "qq":
                songs = await self.qq_api.search_songs(keyword, self._search_limit())
            else:
                songs = await self.api.search_songs(keyword, self._search_limit())
        except Exception as e:
            logger.error(f"Netease Music plugin: search songs error ({platform}): {e!s}")
            await event.send(MessageChain([Plain(
                "呜喵…本喵和音乐服务器的线断掉了…\n"
                "主人看看 API 服务是不是睡着了？\n"
                "拍醒它再让喵跑一趟嘛~ (=;ω;=)"
            )]))
            return
        if not songs:
            await event.send(MessageChain([Plain(
                f"呜…本喵把唱片堆都刨遍了，\n"
                f"也没找到「{keyword}」这首歌喵…\n"
                "是不是名字打错了呀？再给喵一次机会嘛~ (=;ω;=)"
            )]))
            return
        header = f"「{keyword}」的歌，本喵都叼回来啦"
        await self._show_song_list(event, songs, header, page=1, platform=platform)

    async def search_artists_and_show(self, event: AstrMessageEvent, keyword: str,
                                      platform: str = "netease"):
        try:
            if platform == "qq":
                artists = await self.qq_api.search_artists(keyword, self._search_limit())
            else:
                artists = await self.api.search_artists(keyword, self._search_limit())
        except Exception as e:
            logger.error(f"Netease Music plugin: search artists error ({platform}): {e!s}")
            await event.send(MessageChain([Plain(
                "呜喵…本喵和音乐服务器的线断掉了…\n"
                "主人看看 API 服务是不是睡着了？\n"
                "拍醒它再让喵跑一趟嘛~ (=;ω;=)"
            )]))
            return
        if not artists:
            await event.send(MessageChain([Plain(
                f"呜…本喵闻遍了整个院子，\n"
                f"也没找到「{keyword}」这位歌手喵…\n"
                "换个名字再试试好不好？ (=;ω;=)"
            )]))
            return
        lines = [f"闻着味儿找到 {len(artists)} 位歌手喵！主人想听谁家的歌？"]
        for i, ar in enumerate(artists, 1):
            name = ar.get("name", "")
            alias = " / ".join(ar.get("alias") or [])
            music_size = ar.get("musicSize", 0)
            alias_str = f"（{alias}）" if alias else ""
            size_str = f"（{music_size} 首）" if music_size else ""
            lines.append(f"  {i}. {name}{alias_str} {size_str}".rstrip())
        msg_id = await self._send_track(event, MessageChain([Plain("\n".join(lines))]))
        session_id = event.get_session_id()
        self.waiting_users[session_id] = {
            "stage": "artist",
            "artists": artists,
            "platform": platform,
            "expire": time.time() + POINT_SONG_IDLE_SECONDS,
            "msg_id": msg_id,
            "_event": event,
        }
        self._start_song_timer(session_id)

    async def show_artist_top_songs(self, event: AstrMessageEvent, artist: Dict[str, Any],
                                    platform: str = "netease"):
        artist_id = artist.get("mid") or artist.get("id")
        artist_name = artist.get("name", "")
        try:
            if platform == "qq":
                songs = await self.qq_api.get_artist_top_songs(
                    artist_id, self._search_limit()
                )
            else:
                songs = await self.api.get_artist_top_songs(artist_id, self._search_limit())
        except Exception as e:
            logger.error(f"Netease Music plugin: top songs error ({platform}): {e!s}")
            await event.send(MessageChain([Plain("呜喵…本喵去叼热门歌曲的路上滑了一跤…再试一次好不好嘛~")]))
            return
        if not songs:
            await event.send(MessageChain([Plain(f"呜喵…「{artist_name}」还没把歌唱给本喵听过喵… (=;ω;=)")]))
            return
        header = f"「{artist_name}」的拿手好歌，都排好队啦"
        await self._show_song_list(event, songs, header, page=1, platform=platform)

    async def _show_song_list(self, event: AstrMessageEvent, items: List[Dict[str, Any]],
                              header: str, page: int = 1, platform: str = "netease"):
        session_id = event.get_session_id()
        prev_us = self.waiting_users.get(session_id) or {}
        list_msg_ids = list(prev_us.get("list_msg_ids") or [])
        platform = platform if platform in PLATFORM_NAMES else "netease"
        platform_name = PLATFORM_NAMES[platform]
        self.waiting_users[session_id] = {
            "stage": "song",
            "items": items,
            "title": f"【{platform_name}】{header}",
            "page": page,
            "platform": platform,
            "expire": time.time() + POINT_SONG_IDLE_SECONDS,
            "msg_id": None,
            "list_msg_ids": list_msg_ids,
            "_event": event,
        }
        self._start_song_timer(session_id)
        await self._render_list_page(event, session_id)

    async def _render_list_page(self, event: AstrMessageEvent, session_id: str):
        """点歌 / 下载共用的歌曲列表渲染：全局编号 + 翻页提示。"""
        us = self.waiting_users.get(session_id)
        if not us:
            return
        items = us.get("items") or []
        title = (us.get("title") or "歌曲列表").strip()
        page = us.get("page", 1)
        page_size = self._page_size()

        total = len(items)
        total_pages = max(1, (total + page_size - 1) // page_size)
        if page < 1:
            page = 1
        if page > total_pages:
            page = total_pages

        start = (page - 1) * page_size
        end = min(start + page_size, total)

        if us.get("stage") == "track":
            select_hint = "爪爪回复数字下载（可多个，如 1 2 3）"
        else:
            select_hint = "爪爪回复数字点歌（一次一首）"
        lines = [
            f"{title} · 共 {total} 首",
            f"第 {page}/{total_pages} 页 · 第 {start + 1}-{end} 首",
            select_hint,
            "p2 或 /p2 翻页 · 回复 * 让本喵收工",
        ]
        for i, song in enumerate(items[start:end], start + 1):
            name = song.get("name", "")
            artists = self._song_artists(song)
            dur_ms = self._song_duration(song)
            dur_str = f"{dur_ms // 60000}:{(dur_ms % 60000) // 1000:02d}" if dur_ms else ""
            line = f"  {i}. {name}"
            if artists:
                line += f" - {artists}"
            if dur_str:
                line += f" [{dur_str}]"
            lines.append(line)

        chain = MessageChain([Plain("\n".join(lines))])
        if us.get("stage") == "track":
            # 下载歌曲列表不进入待撤回队列（不随超时/批次结束被撤回）；
            # 只在切换到新列表（翻页 / 重新搜索 / 换歌单）时撤回上一张列表。
            old_msg_id = us.get("msg_id")
            if old_msg_id:
                await self._recall_quiet(event, old_msg_id)
            msg_id = await self._send_track(event, chain)
            us["list_msg_ids"] = [int(msg_id)] if msg_id else []
        else:
            msg_id = await self._send_track(event, chain)
            if msg_id:
                us.setdefault("list_msg_ids", []).append(int(msg_id))
        us["page"] = page
        us["msg_id"] = msg_id

    async def _start_download_search(self, event: AstrMessageEvent, keyword: str):
        self._track_user_message(event)
        text = (
            f"喵~ 主人想把「{keyword}」抱回家呀！\n"
            "回复数字告诉本喵去哪里找：\n"
            "  1. 搜歌手（竖起胡须闻一闻）\n"
            "  2. 搜歌曲（去唱片堆里刨一刨）"
        )
        msg_id = await self._send_download_msg(event, MessageChain([Plain(text)]))
        session_id = event.get_session_id()
        self.waiting_users[session_id] = {
            "stage": "dl_type",
            "keyword": keyword,
            "expire": time.time() + DOWNLOAD_IDLE_SECONDS,
            "busy": False,
            "msg_id": msg_id,
            "_event": event,
        }
        self._start_download_timer(session_id)

    async def _show_download_artists(self, event: AstrMessageEvent, keyword: str):
        try:
            artists = await self.api.search_artists(keyword, self._search_limit())
        except Exception as e:
            logger.error(f"Netease Music plugin: search artists error: {e!s}")
            await event.send(MessageChain([Plain("呜喵…本喵闻歌手的时候出了点岔子…稍后再让喵闻一次嘛~")]))
            return
        if not artists:
            await event.send(MessageChain([Plain(f"呜喵…本喵没闻到「{keyword}」这位歌手的味道喵… (=;ω;=)")]))
            return

        self._track_user_message(event)
        lines = [f"闻着味儿找到 {len(artists)} 位歌手喵！主人要把谁家的歌抱回家？"]
        for i, ar in enumerate(artists, 1):
            name = ar.get("name", "")
            alias = " / ".join(ar.get("alias") or [])
            music_size = ar.get("musicSize", 0)
            alias_str = f"（{alias}）" if alias else ""
            size_str = f"（{music_size} 首）" if music_size else ""
            lines.append(f"  {i}. {name}{alias_str} {size_str}".rstrip())
        lines.append("\n回复 * 本喵就收爪停下喵~")

        msg_id = await self._send_download_msg(event, MessageChain([Plain("\n".join(lines))]))
        session_id = event.get_session_id()
        self.waiting_users[session_id] = {
            "stage": "dl_artist",
            "artists": artists,
            "expire": time.time() + DOWNLOAD_IDLE_SECONDS,
            "busy": False,
            "msg_id": msg_id,
            "_event": event,
        }
        self._start_download_timer(session_id)

    async def _show_download_songs(self, event: AstrMessageEvent, keyword: str):
        try:
            songs = await self.api.search_songs(keyword, self._search_limit())
        except Exception as e:
            logger.error(f"Netease Music plugin: search songs error: {e!s}")
            await event.send(MessageChain([Plain("呜喵…本喵刨歌曲堆的时候出了点岔子…稍后再试嘛~")]))
            return
        if not songs:
            await event.send(MessageChain([Plain(f"呜喵…本喵没刨到「{keyword}」相关的歌喵… (=;ω;=)")]))
            return
        await self._enter_download_tracks(event, songs, f"「{keyword}」的歌，本喵刨出来了")

    async def _show_qq_playlist_tracks(self, event: AstrMessageEvent,
                                       playlist_id: int, raw: str = ""):
        try:
            detail = await self.qq_api.get_playlist_detail(
                playlist_id, self._max_fetch()
            )
        except Exception as e:
            logger.error(f"猫猫播放器: QQ playlist detail error: {e!s}")
            await event.send(MessageChain([Plain("呜喵…本喵翻企鹅音乐歌单的时候爪爪打滑了…稍后再试试嘛~")]))
            return
        songs = detail.get("songlist") or []
        if not songs:
            await event.send(MessageChain([Plain(
                f"呜喵…企鹅音乐歌单「{playlist_id}」里空空的，没有能叼的歌喵… (=;ω;=)"
            )]))
            return
        name = detail.get("name") or str(playlist_id)
        await self._enter_download_tracks(
            event, songs, f"企鹅音乐歌单「{name}」", platform="qq"
        )

    async def _show_qq_download_artists(self, event: AstrMessageEvent, keyword: str):
        try:
            artists = await self.qq_api.search_artists(keyword, self._search_limit())
        except Exception as e:
            logger.error(f"猫猫播放器: QQ search artists error: {e!s}")
            await event.send(MessageChain([Plain("呜喵…本喵在企鹅音乐没闻到歌手…稍后再试一次嘛~")]))
            return
        if not artists:
            await event.send(MessageChain([Plain(f"呜喵…本喵没闻到企鹅音乐里的「{keyword}」这位歌手喵… (=;ω;=)")]))
            return
        self._track_user_message(event)
        lines = [f"闻着味儿找到 {len(artists)} 位企鹅音乐歌手喵！主人要把谁家的歌抱回家？"]
        for i, ar in enumerate(artists, 1):
            name = ar.get("name", "")
            alias = " / ".join(ar.get("alias") or [])
            music_size = ar.get("musicSize", 0)
            alias_str = f"（{alias}）" if alias else ""
            size_str = f"（{music_size} 首）" if music_size else ""
            lines.append(f"  {i}. {name}{alias_str} {size_str}".rstrip())
        lines.append("\n回复 * 本喵就收爪停下喵~")
        msg_id = await self._send_download_msg(event, MessageChain([Plain("\n".join(lines))]))
        session_id = event.get_session_id()
        self.waiting_users[session_id] = {
            "stage": "qqdl_artist",
            "artists": artists,
            "expire": time.time() + DOWNLOAD_IDLE_SECONDS,
            "busy": False,
            "msg_id": msg_id,
            "_event": event,
        }
        self._start_download_timer(session_id)

    async def _show_qq_download_songs(self, event: AstrMessageEvent, keyword: str):
        try:
            songs = await self.qq_api.search_songs(keyword, self._search_limit())
        except Exception as e:
            logger.error(f"猫猫播放器: QQ search songs error: {e!s}")
            await event.send(MessageChain([Plain("呜喵…本喵在企鹅音乐没刨到歌曲…稍后再试一次嘛~")]))
            return
        if not songs:
            await event.send(MessageChain([Plain(f"呜喵…本喵没刨到企鹅音乐里「{keyword}」相关的歌喵… (=;ω;=)")]))
            return
        await self._enter_download_tracks(
            event, songs, f"企鹅音乐「{keyword}」的歌，本喵刨出来了", platform="qq"
        )

    async def _start_qq_download_artist_tracks(self, event: AstrMessageEvent, artist: Dict[str, Any]):
        artist_id = artist.get("mid") or artist.get("id")
        artist_name = artist.get("name", "")
        try:
            songs = await self.qq_api.get_artist_top_songs(artist_id, self._search_limit())
        except Exception as e:
            logger.error(f"猫猫播放器: QQ artist top songs error: {e!s}")
            await event.send(MessageChain([Plain("呜喵…本喵去企鹅音乐叼热门歌曲的路上滑了一跤…再试一次好不好嘛~")]))
            return
        if not songs:
            await event.send(MessageChain([Plain(f"呜喵…企鹅音乐里「{artist_name}」还没把歌唱给本喵听过喵… (=;ω;=)")]))
            return
        await self._enter_download_tracks(
            event, songs, f"企鹅音乐「{artist_name}」的拿手好歌", platform="qq"
        )

    async def _start_download_artist_tracks(self, event: AstrMessageEvent, artist: Dict[str, Any]):
        artist_id = artist.get("id")
        artist_name = artist.get("name", "")
        try:
            songs = await self.api.get_artist_top_songs(artist_id, self._search_limit())
        except Exception as e:
            logger.error(f"Netease Music plugin: top songs error: {e!s}")
            await event.send(MessageChain([Plain("呜喵…本喵去叼热门歌曲的路上滑了一跤…再试一次好不好嘛~")]))
            return
        if not songs:
            await event.send(MessageChain([Plain(f"呜喵…「{artist_name}」还没把歌唱给本喵听过喵… (=;ω;=)")]))
            return
        await self._enter_download_tracks(event, songs, f"「{artist_name}」的拿手好歌")

    async def _enter_download_tracks(self, event: AstrMessageEvent, tracks: List[Dict[str, Any]],
                                     title: str, platform: str = "netease"):
        session_id = event.get_session_id()
        self._track_user_message(event)
        self.waiting_users[session_id] = {
            "stage": "track",
            "items": tracks,
            "title": title,
            "platform": platform,
            "page": 1,
            "expire": time.time() + DOWNLOAD_IDLE_SECONDS,
            "busy": False,
            "msg_id": None,
            "_event": event,
        }
        await self._render_list_page(event, session_id)
        self._start_download_timer(session_id)

    async def show_user_playlists(self, event: AstrMessageEvent):
        cookie = self.config.get("cookie", "")
        try:
            status = await self.api.login_status(cookie)
            profile = (status.get("data") or {}).get("profile")
            if not profile or not profile.get("userId"):
                await event.send(MessageChain([Plain(
                    "呜喵…项圈松了，登录失效了喵…\n"
                    "主人再帮本喵扫一次 /login 好不好嘛？ (=;ω;=)"
                )]))
                return
            uid = profile["userId"]
            playlists = await self.api.get_user_playlists(uid, cookie, limit=50)
        except Exception as e:
            logger.error(f"Netease Music plugin: user playlists error: {e!s}")
            await event.send(MessageChain([Plain("呜喵…本喵翻歌单仓库时被门夹了爪爪…稍后再试试嘛~")]))
            return

        if not playlists:
            await event.send(MessageChain([Plain(
                "喵呜~ 主人的歌单仓库空空如也，\n"
                "连一颗猫粮都翻不出来喵…\n"
                "主人先去攒点歌，本喵帮您看着家~ (=^･ω･^=)"
            )]))
            return

        self._track_user_message(event)
        lines = [f"喵呜~ 主人的歌单小仓库里有 {len(playlists)} 个歌单喵！回复数字让本喵去叼~"]
        for i, pl in enumerate(playlists, 1):
            name = pl.get("name", "未命名歌单")
            count = pl.get("trackCount", 0)
            lines.append(f"  {i}. {name}（{count} 首）")
        lines.append("\n回复 * 本喵就收爪停下喵~")

        msg_id = await self._send_download_msg(event, MessageChain([Plain("\n".join(lines))]))
        session_id = event.get_session_id()
        self.waiting_users[session_id] = {
            "stage": "playlist",
            "playlists": playlists,
            "expire": time.time() + DOWNLOAD_IDLE_SECONDS,
            "busy": False,
            "msg_id": msg_id,
            "_event": event,
        }
        self._start_download_timer(session_id)

    async def show_playlist_tracks(self, event: AstrMessageEvent, playlist_id: int, playlist_name: str = ""):
        cookie = self.config.get("cookie", "")
        try:
            if not playlist_name:
                detail = await self.api.get_playlist_detail(playlist_id, cookie)
                playlist_name = (detail or {}).get("name") or f"歌单 {playlist_id}"
            tracks = await self.api.get_playlist_tracks(playlist_id, self._max_fetch(), cookie)
        except Exception as e:
            logger.error(f"Netease Music plugin: playlist tracks error: {e!s}")
            await event.send(MessageChain([Plain("呜喵…本喵翻歌单的时候爪爪打滑了…稍后再试试嘛~")]))
            return

        if not tracks:
            await event.send(MessageChain([Plain(f"呜喵…歌单「{playlist_name}」里空空的，没有能叼的歌喵… (=;ω;=)")]))
            return

        self._track_user_message(event)
        session_id = event.get_session_id()
        self.waiting_users[session_id] = {
            "stage": "track",
            "items": tracks,
            "title": f"歌单「{playlist_name}」",
            "platform": "netease",
            "page": 1,
            "expire": time.time() + DOWNLOAD_IDLE_SECONDS,
            "busy": False,
            "msg_id": None,
            "_event": event,
        }
        await self._render_list_page(event, session_id)
        self._start_download_timer(session_id)

    @staticmethod
    def _metadata_args(title: str, artists: str, album: str, lyrics: str = "") -> List[str]:
        args = [
            "-metadata", f"title={title}",
            "-metadata", f"artist={artists}",
            "-metadata", f"album={album}",
        ]
        if lyrics:
            # ffmpeg 会按容器写入：MP3 -> USLT / FLAC -> LYRICS / M4A -> ©lyr
            args.extend(["-metadata", f"lyrics={lyrics}"])
        return args

    async def _fetch_ttml_for_embedding(self, song_id: int) -> str:
        """无 YRC 时从 AMLL TTML 数据库补逐字歌词；失败返回空字符串。"""
        cached = self._ttml_cache.get(song_id)
        if cached is not None:
            return cached
        timeout = aiohttp.ClientTimeout(total=12, sock_connect=5, sock_read=8)
        for base in AMLL_TTML_MIRRORS:
            url = f"{base}{song_id}.ttml"
            try:
                async with self.http_session.get(url, timeout=timeout) as response:
                    if response.status != 200:
                        continue
                    text = await response.text(errors="ignore")
                if "<tt" in text[:4096] or "<tt" in text:
                    if len(self._ttml_cache) >= 128:
                        try:
                            self._ttml_cache.pop(next(iter(self._ttml_cache)))
                        except (StopIteration, KeyError):
                            pass
                    self._ttml_cache[song_id] = text
                    return text
            except Exception as e:
                logger.debug(
                    f"Netease Music plugin: fetch TTML failed ({url}): {e!s}"
                )
        self._ttml_cache[song_id] = ""
        return ""

    async def _fetch_qq_lyrics_for_embedding_song(self, mid: str) -> str:
        """获取 QQ 音乐歌词（原文 + 翻译），失败返回空字符串。"""
        try:
            data = await self.qq_api.get_lyrics(str(mid))
        except Exception as e:
            logger.warning(f"猫猫播放器: QQ get lyrics failed: {e!s}")
            return ""
        original = str((data or {}).get("lyric") or "").strip()
        translation = str((data or {}).get("trans") or "").strip()
        if not original:
            original = translation
            translation = ""
        if not original:
            return ""
        if _QRC_LINE_RE.search(original):
            merged = _build_enhanced_lrc_from_qrc(original, translation)
        else:
            merged = _merge_lrc_lyrics(original, translation)
        merged = merged.replace("\x00", "").strip()
        merged = _drop_empty_lrc_lines(merged)
        if len(merged) > 60000:
            merged = merged[:60000]
        return merged

    async def _fetch_lyrics_for_embedding(
        self, song_id: int,
        song_details: Optional[Dict[str, Any]] = None,
    ) -> str:
        """获取歌词（原文 + 翻译 + 逐字），失败时静默返回空字符串。"""
        try:
            data = await self.api.get_lyrics(song_id, self.config.get("cookie", ""))
        except Exception as e:
            logger.warning(f"Netease Music plugin: get lyrics failed: {e!s}")
            return ""
        if not isinstance(data, dict):
            return ""
        if song_details is None:
            try:
                song_details = await self.api.get_song_details(
                    song_id, self.config.get("cookie", "")
                )
            except Exception:
                song_details = None

        def node_lyric(key: str) -> str:
            node = data.get(key)
            if isinstance(node, dict):
                lyric = node.get("lyric")
                if isinstance(lyric, str) and lyric.strip():
                    return lyric
            return ""

        lrc_text = node_lyric("lrc")
        yrc_text = node_lyric("yrc")
        klyric_text = node_lyric("klyric")
        translation = ""
        for key in ("ytlrc", "ttlrc", "tlyric"):
            translation = node_lyric(key)
            if translation:
                break

        duration_ms = int(self._song_duration(song_details or {}) or 0)
        netease_word = ""
        if yrc_text:
            netease_word = _build_enhanced_lrc(yrc_text, translation)
        netease_line = ""
        line_source = lrc_text or klyric_text
        if line_source:
            netease_line = _merge_lrc_lyrics(line_source, translation)
        elif translation and not netease_word:
            netease_line = _merge_lrc_lyrics(translation, "")

        merged = ""
        if _lyric_is_complete(netease_word, duration_ms, require_words=True):
            merged = netease_word
        else:
            ttml_text = await self._fetch_ttml_for_embedding(song_id)
            amll_word = ""
            if ttml_text:
                amll_word = _build_enhanced_lrc_from_ttml(
                    ttml_text, translation
                )
            if _lyric_is_complete(amll_word, duration_ms, require_words=True):
                merged = amll_word
            else:
                candidates = [
                    text for text in (
                        netease_word, amll_word, netease_line
                    ) if text
                ]
                if candidates:
                    merged = max(
                        candidates,
                        key=lambda text: _lyric_quality(text, duration_ms),
                    )
                else:
                    merged = translation
        if not merged:
            return ""

        merged = merged.replace("\x00", "").strip()
        merged = _drop_empty_lrc_lines(merged)
        # 逐字歌词比普通 LRC 长得多；MP3 走 USLT 帧，不受命令行长度限制。
        if len(merged) > 60000:
            merged = merged[:60000]
        return merged

    async def _embed_tags(self, audio_path: str, title: str, artists: str, album: str,
                          cover_path: Optional[str], ext: str, lyrics: str = "") -> bool:
        if not self._ffmpeg_path:
            return False
        lyrics = _drop_empty_lrc_lines(lyrics) if lyrics else ""

        # ffmpeg 7.x 的 -metadata lyrics 在 MP3 中会写成 TXXX(USLT)，
        # 播放器不识别；MP3 改为 ffmpeg 处理完后直接写标准 USLT 帧。
        is_mp3 = ext.lower() == ".mp3"
        cover_embedded = False
        use_ffmpeg_cover = bool(
            cover_path and os.path.isfile(cover_path) and
            self._ffmpeg_supports("-decoders", "mjpeg") and
            self._ffmpeg_supports("-encoders", "mjpeg")
        )
        metadata_file: Optional[str] = None
        cli_lyrics = "" if is_mp3 else lyrics
        if (
            cli_lyrics and len(cli_lyrics) > 28000 and
            not self._ffmpeg_supports("-formats", "ffmetadata")
        ):
            # 精简 ffmpeg 没有 ffmetadata 输入，只能走命令行参数；
            # 截短到 Windows 命令行可以承受的长度。
            cli_lyrics = cli_lyrics[:28000]
        metadata_args = self._metadata_args(title, artists, album, cli_lyrics)
        # 逐字歌词比普通 LRC 长很多，非 MP3 格式用 ffmetadata 文件传给 ffmpeg，
        # 避免 Windows 命令行长度上限把歌词截断。
        if (
            lyrics and not is_mp3 and
            self._ffmpeg_supports("-formats", "ffmetadata")
        ):
            metadata_file = audio_path + ".ffmetadata.txt"
            try:
                with open(metadata_file, "w", encoding="utf-8", newline="\n") as f:
                    f.write(";FFMETADATA1\n")
                    f.write("title=" + _ffmetadata_escape(title) + "\n")
                    f.write("artist=" + _ffmetadata_escape(artists) + "\n")
                    f.write("album=" + _ffmetadata_escape(album) + "\n")
                    f.write("lyrics=" + _ffmetadata_escape(lyrics) + "\n")
                metadata_args = []
            except OSError as e:
                logger.warning(
                    f"Netease Music plugin: write ffmetadata failed: {e!s}"
                )
                metadata_file = None

        try:
            if use_ffmpeg_cover:
                tagged_with_cover = audio_path + ".tagged_cover" + ext
                cmd_cover = [
                    self._ffmpeg_path,
                    "-i", audio_path,
                    "-i", cover_path,
                ]
                if metadata_file:
                    cmd_cover += ["-f", "ffmetadata", "-i", metadata_file]
                cmd_cover += ["-map", "0:a", "-map", "1:v"]
                if metadata_file:
                    cmd_cover += ["-map_metadata", "2"]
                else:
                    cmd_cover += metadata_args
                cmd_cover += ["-c:a", "copy", "-c:v", "mjpeg"]
                cmd_cover += ["-disposition:v", "attached_pic"]
                if ext.lower() == ".mp3":
                    cmd_cover += ["-id3v2_version", "3"]
                cmd_cover += [
                    "-metadata:s:v", "title=Album cover",
                    "-metadata:s:v", "comment=Cover (front)",
                    "-y", tagged_with_cover,
                ]
                try:
                    process = await asyncio.create_subprocess_exec(
                        *cmd_cover, stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE
                    )
                    _, stderr = await process.communicate()
                    if (
                        process.returncode == 0 and
                        os.path.exists(tagged_with_cover) and
                        os.path.getsize(tagged_with_cover) > 0
                    ):
                        os.replace(tagged_with_cover, audio_path)
                        cover_embedded = True
                        if lyrics and is_mp3 and not _write_mp3_uslt(audio_path, lyrics):
                            return False
                        return True
                    err = stderr.decode(errors="ignore") if stderr else "unknown"
                    logger.warning(
                        f"Netease Music plugin: cover embed failed: {err[:200]}"
                    )
                    if os.path.exists(tagged_with_cover):
                        try:
                            os.remove(tagged_with_cover)
                        except Exception:
                            pass
                except Exception as e:
                    logger.warning(
                        f"Netease Music plugin: cover embed error: {e!s}"
                    )

            tagged_text = audio_path + ".tagged_text" + ext
            cmd_text = [self._ffmpeg_path, "-i", audio_path]
            if metadata_file:
                cmd_text += [
                    "-f", "ffmetadata", "-i", metadata_file,
                    "-map", "0:a", "-map_metadata", "1",
                ]
            else:
                cmd_text += metadata_args
            cmd_text += ["-codec", "copy"]
            if ext.lower() == ".mp3":
                cmd_text += ["-id3v2_version", "3"]
            cmd_text += ["-y", tagged_text]
            try:
                process = await asyncio.create_subprocess_exec(
                    *cmd_text, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE
                )
                _, stderr = await process.communicate()
                if (
                    process.returncode == 0 and
                    os.path.exists(tagged_text) and
                    os.path.getsize(tagged_text) > 0
                ):
                    os.replace(tagged_text, audio_path)
                    if lyrics and is_mp3 and not _write_mp3_uslt(audio_path, lyrics):
                        return False
                    if (
                        not cover_embedded and cover_path and
                        os.path.isfile(cover_path)
                    ):
                        _embed_cover_with_mutagen(
                            audio_path, cover_path, ext
                        )
                    return True
                err = stderr.decode(errors="ignore") if stderr else "unknown"
                logger.warning(
                    f"Netease Music plugin: text tag failed: {err[:200]}"
                )
            except Exception as e:
                logger.warning(f"Netease Music plugin: text tag error: {e!s}")
            finally:
                try:
                    if os.path.exists(tagged_text):
                        os.remove(tagged_text)
                except Exception:
                    pass

            return False
        finally:
            if metadata_file:
                try:
                    if os.path.exists(metadata_file):
                        os.remove(metadata_file)
                except Exception:
                    pass

    async def download_selected_track(self, event: AstrMessageEvent, tracks: List[Dict[str, Any]],
                                      num: int, platform: str = "netease"):
        if not (1 <= num <= len(tracks)):
            await self._send_download_msg(event, MessageChain([Plain(f"喵？列表里没有第 {num} 首喵…主人再对对编号嘛？ (｀ω´)")]))
            return

        selected = tracks[num - 1]
        platform = platform if platform in PLATFORM_NAMES else "netease"
        song_id = selected.get("id") or selected.get("mid")
        if not song_id:
            await self._send_download_msg(event, MessageChain([Plain("呜喵…这首歌没有ID，本喵叼不动它喵… (=;ω;=)")]))
            return

        temp_original: Optional[str] = None
        temp_cover: Optional[str] = None
        download_referer = "https://music.163.com/"
        try:
            if platform == "qq":
                try:
                    detail = await self.qq_api.get_song_details(str(song_id))
                    song_details = dict(selected) if isinstance(selected, dict) else {}
                    if detail:
                        for key, value in detail.items():
                            if value not in (None, "", [], {}):
                                song_details[key] = value
                except Exception as e:
                    logger.warning(f"猫猫播放器: QQ song detail error: {e!s}")
                    song_details = dict(selected) if isinstance(selected, dict) else {}
                media_mid = (
                    selected.get("media_mid")
                    or song_details.get("media_mid")
                    or str(song_id)
                )
                try:
                    # QQ 下载固定使用普通音质（standard），不按点歌音质配置
                    audio_info = await self.qq_api.get_audio_url(
                        str(song_id), media_mid, "standard"
                    )
                except Exception as e:
                    logger.warning(f"猫猫播放器: QQ get_audio_url error: {e!s}")
                    audio_info = {}
                if not audio_info or not audio_info.get("url"):
                    hint = _qq_unavailable_hint(audio_info or {})
                    logger.warning(
                        f"猫猫播放器: no QQ audio for song {song_id}: {hint} "
                        f"(info={audio_info}, logged_in={self.qq_api.is_logged_in()})"
                    )
                    await self._send_download_msg(event, MessageChain([Plain(
                        f"喵~ 第 {num} 首暂时叼不到链接…\n"
                        f"（{hint}）\n"
                        "本喵先跳过它啦~"
                    )]))
                    return
                audio_url = audio_info["url"]
                download_referer = "https://y.qq.com/"
            else:
                song_details = await self.api.get_song_details(
                    song_id, self.config.get("cookie", "")
                )
                if not song_details:
                    logger.warning(
                        "Netease Music plugin: song detail empty, fallback to list item "
                        f"(id={song_id})"
                    )
                    song_details = selected if isinstance(selected, dict) else {}

                try:
                    audio_info = await self.api.get_audio_url(
                        song_id, "standard", self.config.get("cookie", "")
                    )
                except Exception as e:
                    logger.warning(f"Netease Music plugin: get_audio_url error: {e!s}")
                    audio_info = None
                if not audio_info or not audio_info.get("url"):
                    hint = _audio_unavailable_hint(audio_info or {})
                    logger.warning(
                        f"Netease Music plugin: no audio for song {song_id}: {hint} "
                        f"(info={audio_info}, has_cookie={bool(self.config.get('cookie'))})"
                    )
                    await self._send_download_msg(event, MessageChain([Plain(
                        f"喵~ 第 {num} 首暂时叼不到链接…\n"
                        f"（{hint}）\n"
                        "本喵先跳过它啦~"
                    )]))
                    return
                audio_url = audio_info["url"]

            title = song_details.get("name") or f"第 {num} 首"
            artists = self._primary_artist(song_details) or "未知歌手"
            album = self._song_album(song_details)
            cover_url = (
                song_details.get("al") or song_details.get("album") or {}
            ).get("picUrl", "")
            ext = os.path.splitext(urllib.parse.urlparse(audio_url).path)[1] or ".mp3"
            if platform == "qq" and ext == ".mp3":
                file_ext = os.path.splitext(str(audio_info.get("filename") or ""))[1]
                if file_ext:
                    ext = file_ext
            temp_original = self._temp_path(f"{song_id}_{int(time.time())}{ext}")

            await self._send_download_msg(event, MessageChain([Plain(
                f"正在下载第 {num} 首：{title}\n请稍等一下喵~"
            )]))

            download_ok = await self.api.download_audio(
                audio_url, temp_original, referer=download_referer
            )
            if not download_ok:
                await self._send_download_msg(event, MessageChain([Plain(
                    f"呜喵…第 {num} 首搬运失败了…是不是网线被别的猫咬了呀？ (=;ω;=)"
                )]))
                return

            temp_original, ext = await self._decrypt_ncm_if_needed(temp_original, ext)

            if cover_url and self._ffmpeg_path:
                try:
                    cover_bytes = await self.api.download_image(cover_url)
                    if cover_bytes:
                        temp_cover = self._temp_path(
                            f"{song_id}_{int(time.time())}_cover.jpg"
                        )
                        with open(temp_cover, "wb") as f:
                            f.write(cover_bytes)
                except Exception as e:
                    logger.warning(f"Netease Music plugin: cover download failed: {e!s}")
                    temp_cover = None

            if platform == "qq":
                lyrics = await self._fetch_qq_lyrics_for_embedding_song(str(song_id))
            else:
                lyrics = await self._fetch_lyrics_for_embedding(
                    song_id, song_details
                )
            tagged = await self._embed_tags(
                temp_original, title, artists, album, temp_cover, ext, lyrics
            )

            file_name = f"{title} - {artists}{ext}"
            try:
                await event.send(MessageChain([File(file=temp_original, name=file_name)]))
                lyrics_note = "（歌词已内嵌）" if (lyrics and tagged) else ""
                await self._send_download_msg(event, MessageChain([Plain(
                    f"第 {num} 首完成：{title} - {artists}\n"
                    f"文件已发送喵~{lyrics_note}"
                )]))
            except Exception as e:
                logger.warning(f"Netease Music plugin: send file failed: {e!s}")
                await self._send_download_msg(event, MessageChain([Plain(
                    f"呜喵…第 {num} 首文件递不出去…\n"
                    "可能被群门口的门卫拦住了喵… (=;ω;=)"
                )]))

        except Exception as e:
            logger.error(f"Netease Music plugin: download failed: {e!s}", exc_info=True)
            await self._send_download_msg(event, MessageChain([Plain(
                f"呜…搬运第 {num} 首的时候，\n"
                f"本喵摔了个猫跟头喵…\n"
                f"({type(e).__name__}: {e!s})"
            )]))
        finally:
            for fpath in (temp_original, temp_cover):
                if fpath and os.path.exists(fpath):
                    try:
                        os.remove(fpath)
                    except Exception as e:
                        logger.warning(f"Netease Music plugin: remove failed: {e!s}")

    async def _play_selected_songs(self, event: AstrMessageEvent, songs: List[Dict[str, Any]],
                                   nums: List[int], us: Dict[str, Any]):
        """点歌选定的歌曲逐首下载发送；所有文件与语音都发完之后，才统一撤回中间消息。"""
        user_msg_id = self._get_event_message_id(event)

        recall_ids: List[Optional[int]] = []
        for mid in (us.get("list_msg_ids") or []):
            recall_ids.append(mid)
        if not recall_ids and us.get("msg_id"):
            recall_ids.append(us.get("msg_id"))

        results = []
        carry_msg_id: Optional[int] = None
        if len(nums) > 1:
            carry_msg_id = await self._send_track(event, MessageChain([Plain(
                f"喵呜~ 主人一口气点了 {len(nums)} 首！\n"
                "本喵一趟只能叼一只，现在开始来回跑腿，\n"
                "主人摸摸头等一等嘛~ (=^･ω･^=)"
            )]))
        for num in nums:
            result = await self._play_one_song(
                event, songs, num, us.get("platform", "netease")
            )
            results.append(result)
            recall_ids.extend(result["recall"])

        # 所有文件（含语音）发送完毕，此时才统一撤回，不提前撤回
        pending = self.download_pending_recall.pop(event.get_session_id(), [])
        recall_ids.extend(pending)
        recall_ids.append(user_msg_id)
        if carry_msg_id:
            recall_ids.append(carry_msg_id)
        await self._recall_ids(event, recall_ids)

        sent = [r for r in results if r["ok"]]
        if sent:
            # 成功时不再补发汇总，避免歌曲文件和语音后面又留下新的文字消息
            for r in results:
                if not r["ok"]:
                    logger.warning(
                        "Netease Music plugin: point song failed: "
                        f"{r['title']} {r['note']}"
                    )
        else:
            lines = ["呜喵…这次一件战利品都没叼回来…"]
            for idx, r in enumerate(results, 1):
                lines.append(f"  {idx}. {r['title']} {r['note'] or '（未知原因）'}")
            lines.append("")
            lines.append(
                "如果是登录或版权问题，可以先 /login 给本喵系上项圈，\n"
                "再让本喵跑一趟喵~ (=;ω;=)"
            )
            await event.send(MessageChain([Plain("\n".join(lines))]))

    async def _send_voice_record(self, event: AstrMessageEvent, wav_path: str) -> bool:
        """发送语音；兼容 file:// URI 与本地路径两种组件写法。"""
        for attempt in (1, 2):
            try:
                if attempt == 1:
                    record_comp = Record.fromFileSystem(wav_path)
                else:
                    # 某些平台对 file:// URI 兼容性不佳，第二次直接用本地路径。
                    record_comp = Record(file=wav_path, path=wav_path)
                await event.send(MessageChain([record_comp]))
                return True
            except Exception as e:
                logger.error(
                    "Netease Music plugin: Failed to send Record "
                    f"(attempt {attempt}): {type(e).__name__}: {e!r}"
                )
        return False

    async def _play_one_song(self, event: AstrMessageEvent, songs: List[Dict[str, Any]],
                             num: int, platform: str = "netease") -> Dict[str, Any]:
        """下载并发送一首歌；文件发送失败时改发语音并提示。

        返回 {"title", "recall", "note", "ok"}：recall 为需要稍后撤回的消息ID，
        note 为附加说明（为空表示文件和语音都发送成功）。
        """
        recall_mids: List[Optional[int]] = []
        platform = platform if platform in PLATFORM_NAMES else "netease"
        selected = songs[num - 1]
        song_id = selected.get("id") or selected.get("mid")
        title_guess = selected.get("name") or f"第 {num} 首"

        def _result(title: str, note: str, ok: bool) -> Dict[str, Any]:
            return {"title": title, "recall": recall_mids, "note": note, "ok": ok}

        if not song_id:
            return _result(title_guess, "（找不到ID，本喵叼不动喵）", False)

        temp_original: Optional[str] = None
        temp_wav: Optional[str] = None
        try:
            song_details: Dict[str, Any] = selected if isinstance(selected, dict) else {}
            audio_info: Dict[str, Any] = {}
            audio_url = ""
            audio_level = ""
            download_referer = "https://music.163.com/"

            if platform == "qq":
                try:
                    detail = await self.qq_api.get_song_details(str(song_id))
                    if detail:
                        merged_details = dict(song_details)
                        for key, value in detail.items():
                            if value not in (None, "", [], {}):
                                merged_details[key] = value
                        song_details = merged_details
                except Exception as e:
                    logger.warning(f"Netease Music plugin: QQ song detail error: {e!s}")
                media_mid = (
                    selected.get("media_mid")
                    or song_details.get("media_mid")
                    or str(song_id)
                )
                try:
                    audio_info = await self.qq_api.get_audio_url(
                        str(song_id), media_mid, self._qq_quality()
                    )
                except Exception as e:
                    logger.warning(f"Netease Music plugin: QQ get_audio_url error: {e!s}")
                    audio_info = {}
                if not audio_info or not audio_info.get("url"):
                    hint = _qq_unavailable_hint(audio_info or {})
                    logger.warning(
                        f"Netease Music plugin: no QQ audio for song {song_id}: {hint} "
                        f"(info={audio_info}, logged_in={self.qq_api.is_logged_in()})"
                    )
                    return _result(title_guess, f"（{hint}喵）", False)
                audio_url = audio_info["url"]
                qq_level = audio_info.get("level", "")
                audio_level = QQ_QUALITY_NAMES.get(qq_level, qq_level)
                download_referer = "https://y.qq.com/"
            else:
                song_details = await self.api.get_song_details(
                    song_id, self.config.get("cookie", "")
                )
                if not song_details:
                    # 部分 API 部署在未登录时 song/detail 会返回空列表，
                    # 这里退回列表项自带的元数据，保证还能继续取播放链接
                    logger.warning(
                        "Netease Music plugin: song detail empty, fallback to list item "
                        f"(id={song_id})"
                    )
                    song_details = selected if isinstance(selected, dict) else {}

                quality_chain = await self._quality_chain()

                audio_info = None
                last_info: Dict[str, Any] = {}
                for q in quality_chain:
                    try:
                        info = await self.api.get_audio_url(
                            song_id, q, self.config.get("cookie", "")
                        )
                    except Exception as e:
                        logger.warning(
                            f"Netease Music plugin: get_audio_url({q}) error: {e!s}"
                        )
                        continue
                    last_info = info or {}
                    if info and info.get("url"):
                        audio_info = info
                        break
                    if info:
                        logger.warning(
                            f"Netease Music plugin: no playable url at {q} "
                            f"(code={info.get('code')}, fee={info.get('fee')})"
                        )
                if not audio_info:
                    hint = _audio_unavailable_hint(last_info)
                    logger.warning(
                        f"Netease Music plugin: no audio for song {song_id}: {hint} "
                        f"(last={last_info}, has_cookie={bool(self.config.get('cookie'))})"
                    )
                    return _result(title_guess, f"（{hint}喵）", False)
                audio_url = audio_info["url"]
                audio_level = audio_info.get("level", self.config.get("quality", ""))

            title = song_details.get("name") or title_guess
            display_artists = self._song_artists(song_details) or "未知歌手"
            artists = self._primary_artist(song_details) or display_artists
            album = self._song_album(song_details)
            cover_url = (song_details.get("al") or song_details.get("album") or {}).get("picUrl", "")
            duration_ms = self._song_duration(song_details)
            dur_str = f"{duration_ms // 60000}:{(duration_ms % 60000) // 1000:02d}"
            display = f"{title} - {display_artists}".rstrip(" -")

            ext = os.path.splitext(urllib.parse.urlparse(audio_url).path)[1] or ".mp3"
            if platform == "qq" and ext == ".mp3":
                file_ext = os.path.splitext(str(audio_info.get("filename") or ""))[1]
                if file_ext:
                    ext = file_ext
            temp_original = self._temp_path(f"{song_id}_{int(time.time())}{ext}")
            dl_msg_id = await self._send_track(event, MessageChain([Plain(
                f"喵~ 本喵去叼第 {num} 首「{title}」了，\n尾巴摇啊摇，稍等一下下喵~"
            )]))
            recall_mids.append(dl_msg_id)

            download_ok = await self.api.download_audio(
                audio_url, temp_original, referer=download_referer
            )
            if not download_ok:
                return _result(display, "（搬运失败了喵 T_T）", False)

            temp_original, ext = await self._decrypt_ncm_if_needed(temp_original, ext)

            voice_note = ""
            if not self._ffmpeg_path:
                voice_note = "（没找到 ffmpeg，只叼得动文件喵）"
            else:
                temp_wav = self._temp_path(f"{song_id}_{int(time.time())}.wav")
                convert_cmd = [
                    self._ffmpeg_path,
                    "-i", temp_original,
                    "-vn",
                    "-ac", "1",
                    "-ar", "24000",
                    "-acodec", "pcm_s16le",
                    "-sample_fmt", "s16",
                    "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
                    "-y", temp_wav
                ]
                process = await asyncio.create_subprocess_exec(
                    *convert_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
                )
                stdout, stderr = await process.communicate()
                if process.returncode != 0:
                    err_text = stderr.decode("utf-8", errors="ignore").strip()[-500:]
                    logger.error(
                        "Netease Music plugin: ffmpeg convert failed: "
                        f"{err_text}"
                    )
                    # 精简版 ffmpeg 可能没编入 loudnorm，去掉滤镜再转一次。
                    retry_cmd = [
                        self._ffmpeg_path,
                        "-i", temp_original,
                        "-vn",
                        "-ac", "1",
                        "-ar", "24000",
                        "-acodec", "pcm_s16le",
                        "-sample_fmt", "s16",
                        "-y", temp_wav
                    ]
                    process = await asyncio.create_subprocess_exec(
                        *retry_cmd, stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE
                    )
                    _, stderr = await process.communicate()
                    if process.returncode == 0 and os.path.exists(temp_wav) and os.path.getsize(temp_wav) > 0:
                        logger.info(
                            "Netease Music plugin: voice converted without loudnorm"
                        )
                    else:
                        err_text = stderr.decode("utf-8", errors="ignore").strip()[-500:]
                        logger.error(
                            "Netease Music plugin: ffmpeg convert retry failed: "
                            f"{err_text}"
                        )
                        temp_wav = None
                        voice_note = "（语音没磨好，只有文件喵）"

            info_msg_id = await self._send_song_with_cover(
                event, num, title, display_artists, album, dur_str, cover_url,
                audio_level
            )
            recall_mids.append(info_msg_id)

            file_sent = False
            file_name = f"{title} - {artists}{ext}"
            for attempt in (1, 2):
                try:
                    await event.send(MessageChain([File(file=temp_original, name=file_name)]))
                    file_sent = True
                    break
                except Exception as e:
                    logger.warning(f"Netease Music plugin: send file failed (attempt {attempt}): {e!s}")
                    if attempt == 1:
                        # 第一次失败：文件可能损坏，重新下载并重新内嵌标签后再试一次。
                        # 先下载到新路径，成功后再替换，避免重下失败时丢掉可用的原文件。
                        retry_path = self._temp_path(
                            f"{song_id}_{int(time.time())}_retry{ext}"
                        )
                        redownload_ok = await self.api.download_audio(
                            audio_url, retry_path, referer=download_referer
                        )
                        if redownload_ok:
                            try:
                                if temp_original and os.path.exists(temp_original):
                                    os.remove(temp_original)
                            except Exception:
                                pass
                            temp_original = retry_path
                            await self._embed_tags(temp_original, title, artists, album, None, ext)
                        else:
                            try:
                                if os.path.exists(retry_path):
                                    os.remove(retry_path)
                            except Exception:
                                pass
                            logger.warning(
                                "Netease Music plugin: re-download failed, "
                                "keep original for voice fallback"
                            )
                            break

            voice_sent = False
            if temp_wav and os.path.exists(temp_wav) and os.path.getsize(temp_wav) > 0:
                voice_sent = await self._send_voice_record(event, temp_wav)
            elif not file_sent and self._ffmpeg_path and temp_original and os.path.exists(temp_original):
                # 文件发不出去、语音又没转出来：补转一次语音，保证主人至少能听到
                try:
                    temp_wav = self._temp_path(f"{song_id}_{int(time.time())}_voice.wav")
                    fallback_cmd = [
                        self._ffmpeg_path,
                        "-i", temp_original,
                        "-vn",
                        "-ac", "1",
                        "-ar", "24000",
                        "-acodec", "pcm_s16le",
                        "-sample_fmt", "s16",
                        "-y", temp_wav
                    ]
                    process = await asyncio.create_subprocess_exec(
                        *fallback_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
                    )
                    _, stderr = await process.communicate()
                    if process.returncode != 0:
                        err_text = stderr.decode("utf-8", errors="ignore").strip()[-500:]
                        logger.error(
                            "Netease Music plugin: fallback ffmpeg convert failed: "
                            f"{err_text}"
                        )
                    if process.returncode == 0 and os.path.exists(temp_wav) and os.path.getsize(temp_wav) > 0:
                        voice_sent = await self._send_voice_record(event, temp_wav)
                except Exception as e:
                    logger.error(
                        "Netease Music plugin: Failed to convert fallback voice: "
                        f"{type(e).__name__}: {e!r}"
                    )

            if not file_sent:
                if voice_sent:
                    prompt = (
                        f"「{display}」的文件没能递出去喵…\n"
                        "本喵已经改用语音发给主人啦，先听听看喵~"
                    )
                else:
                    prompt = (
                        f"「{display}」的文件没能递出去喵…\n"
                        "本喵的语音也没能递出去，稍后再叫本喵试试吧 T_T"
                    )
                try:
                    await event.send(MessageChain([Plain(prompt)]))
                except Exception as e:
                    logger.warning(f"Netease Music plugin: send fallback prompt failed: {e!s}")

            if file_sent and voice_sent:
                note = ""
            elif file_sent:
                note = voice_note or "（语音没递出去，只有文件喵）"
            elif voice_sent:
                note = "（文件没发出去，已改发语音喵）"
            else:
                note = "（文件、语音都没递出去喵 T_T）"
            return _result(display, note, file_sent or voice_sent)

        except Exception as e:
            logger.error(f"Netease Music plugin: play failed: {e!s}", exc_info=True)
            await event.send(MessageChain([Plain(
                f"呜…叼第 {num} 首的时候，本喵摔了一跤喵…\n"
                f"({type(e).__name__}: {e!s})"
            )]))
            return _result(title_guess, "（出错了，已跳过喵 T_T）", False)
        finally:
            for fpath in (temp_original, temp_wav):
                if fpath and os.path.exists(fpath):
                    try:
                        os.remove(fpath)
                    except Exception as e:
                        logger.warning(f"Netease Music plugin: remove failed: {e!s}")

    async def _send_song_with_cover(self, event: AstrMessageEvent, num: int, title: str, artists: str,
                                     album: str, dur_str: str, cover_url: str, level: str = "") -> Optional[int]:
        level_display = QUALITY_NAMES.get(level, level or "")
        if level == "jymaster":
            level_display += "（顶配）"
        elif level == "lossless":
            level_display += "（无损）"
        detail_lines = [f"第 {num} 首 · {title}"]
        byline = "｜".join(part for part in (artists, album) if part)
        if byline:
            detail_lines.append(byline)
        meta_line = f"时长 {dur_str}"
        if level_display:
            meta_line += f"｜音质 {level_display}"
        detail_lines.append(meta_line)
        info_components = [Plain("\n".join(detail_lines))]
        image_data = await self.api.download_image(cover_url)
        if image_data:
            info_components.append(Image.fromBase64(base64.b64encode(image_data).decode()))
        return await self._send_track(event, MessageChain(info_components))
