"""QQ 音乐（企鹅音乐）本地直连客户端。

不依赖任何外部 API 服务：直接按 QQ 音乐客户端协议请求
`u.y.qq.com`，包含搜索、歌手歌曲、歌曲详情、播放地址、歌词与扫码登录。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import re
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

try:
    from astrbot.api import logger
except ImportError:  # 独立运行时没有 AstrBot
    import logging
    logger = logging.getLogger("qqmusic_direct")

try:
    from .qqmusic_lyrics import _decode_lyric_field
except ImportError:
    from qqmusic_lyrics import _decode_lyric_field


MUSICU_URL = "https://u.y.qq.com/cgi-bin/musicu.fcg"
MUSICS_URL = "https://u.y.qq.com/cgi-bin/musics.fcg"
DEFAULT_CDN = "https://isure.stream.qqmusic.qq.com/"

WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
ANDROID_UA = "QQMusic 20090008(android 15)"

QQ_QUALITY_LADDER = ["master", "hires", "lossless", "high", "standard"]
QQ_QUALITY_NAMES = {
    "master": "臻品母带",
    "hires": "Hi-Res",
    "lossless": "无损",
    "high": "320k",
    "standard": "128k",
}
QQ_FILE_TYPES = {
    "master": ("AI00", ".flac"),
    "hires": ("RS01", ".flac"),
    "lossless": ("F000", ".flac"),
    "high": ("M800", ".mp3"),
    "standard": ("M500", ".mp3"),
}
QQ_ALBUM_COVER = "https://y.gtimg.cn/music/photo_new/T002R300x300M000{mid}.jpg"
HIGH_QUALITY_CT = [5, 7, 8, 9, 10, 12, 13, 14, 15, 16, 17, 20, 21, 22, 24, 25, 28, 29, 30]

# Rain120/qq-music-api 使用的静态签名与 vkey 参数
STATIC_SIGN = "zzannc1o6o9b4i971602f3554385022046ab796512b7012"
DEFAULT_GUID = "1429839143"
LEGACY_SEARCH_URL = "https://c.y.qq.com/soso/fcgi-bin/client_search_cp"
MUSICU_URL_RAIN = "https://u.y.qq.com/cgi-bin/musicu.fcg"

PT_AID = "716027609"
PT_DAID = "383"
PT_3RD_AID = "100497308"
PT_U1 = "https://graph.qq.com/oauth2.0/login_jump"
PT_CLIENT_ID = PT_3RD_AID

PTQRSHOW_URL = "https://xui.ptlogin2.qq.com/ssl/ptqrshow"
PTQRLOGIN_URL = "https://ssl.ptlogin2.qq.com/ptqrlogin"



class QQMusicError(RuntimeError):
    def __init__(self, message: str, code: Optional[int] = None, data: Any = None):
        super().__init__(message)
        self.code = code
        self.data = data


def _hash33(text: str, seed: int = 5381) -> int:
    h = seed
    for ch in text:
        h += (h << 5) + ord(ch)
        h &= 0x7FFFFFFF
    return h


def _guid() -> str:
    return "".join(random.choice("0123456789abcdef") for _ in range(32))


def _search_id() -> str:
    e = 1 + random.randint(0, 19)
    t = e * 18014398509481984
    n = random.randint(0, 4194303) * 4294967296
    r = int(time.time() * 1000) % 86400000
    return str(t + n + r)


def _bool_to_int(value: Any) -> Any:
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, list):
        return [_bool_to_int(v) for v in value]
    if isinstance(value, dict):
        return {k: _bool_to_int(v) for k, v in value.items()}
    return value


def _first(*values: Any) -> Any:
    for value in values:
        if value not in (None, ""):
            return value
    return ""


def _zzc_sign(payload: bytes) -> str:
    digest = hashlib.sha1(payload).digest()
    hex_digest = digest.hex().upper()
    part1 = "".join(hex_digest[i] for i in (23, 14, 6, 36, 16, 7, 19))
    part2 = "".join(hex_digest[i] for i in (16, 1, 32, 12, 19, 27, 8, 5))
    scramble = [
        89, 39, 179, 150, 218, 82, 58, 252, 177, 52, 186, 123,
        120, 64, 242, 133, 143, 161, 121, 179,
    ]
    part3 = bytes([scramble[i] ^ digest[i] for i in range(20)])
    b64 = base64.b64encode(part3).decode("ascii")
    b64 = re.sub(r"[\\/+=]", "", b64)
    return f"zzc{part1}{b64}{part2}".lower()


def html_unescape(value: str) -> str:
    import html
    return html.unescape(value or "")


def _parse_cookies(set_cookie_headers: List[str]) -> Dict[str, str]:
    jar: Dict[str, str] = {}
    for header in set_cookie_headers:
        pair = header.split(";", 1)[0]
        if "=" not in pair:
            continue
        key, value = pair.split("=", 1)
        jar[key.strip()] = value.strip()
    return jar


def _cookie_header(jar: Dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in jar.items() if v)


class CookieJar:
    """按域名/路径区分的 Cookie 容器。

    ptlogin 会同时为多个域名下发同名 Cookie（例如 p_skey 有真实值，
    也有给其他域名的空 p_skey=; 和 p_skey_forbid）。如果压平成
    name -> value 的字典，空值会把真实 p_skey 覆盖掉，graph.qq.com
    就拿不到有效会话，authorize 只会返回授权页而不是带 code 的跳转。
    """

    def __init__(self) -> None:
        self._cookies: List[Dict[str, Any]] = []
        self._seq = 0

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, str]]) -> "CookieJar":
        jar = cls()
        for key, value in (data or {}).items():
            jar._cookies.append({
                "name": str(key),
                "value": str(value),
                "domain": "qq.com",
                "path": "/",
                "hostOnly": False,
                "expiresAt": 0,
                "seq": jar._next_seq(),
            })
        return jar

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    @staticmethod
    def _default_path(url: str) -> str:
        path = urllib.parse.urlparse(url).path or "/"
        index = path.rfind("/")
        return "/" if index <= 0 else path[:index]

    def _store_one(self, header: str, url: str) -> None:
        segments = header.split(";")
        pair = segments[0].strip()
        if "=" not in pair:
            return
        name, value = pair.split("=", 1)
        name = name.strip()
        value = value.strip()
        if not name:
            return
        domain = ""
        path = ""
        expires_at = 0.0
        for segment in segments[1:]:
            if "=" not in segment:
                continue
            key, attr = segment.split("=", 1)
            key = key.strip().lower()
            attr = attr.strip()
            if key == "domain":
                domain = attr.lstrip(".").lower()
            elif key == "path":
                path = attr
            elif key == "max-age":
                try:
                    expires_at = time.time() + int(attr)
                except ValueError:
                    pass
            elif key == "expires":
                try:
                    from email.utils import parsedate_to_datetime
                    expires_at = parsedate_to_datetime(attr).timestamp()
                except Exception:
                    pass
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        host_only = not domain
        if not domain:
            domain = host
        if not path:
            path = self._default_path(url)
        if expires_at and expires_at <= time.time():
            # 过期 / 删除：移除同 name+domain+path 的旧值
            self._cookies = [
                c for c in self._cookies
                if not (
                    c["name"] == name
                    and c["domain"] == domain
                    and c["path"] == path
                )
            ]
            return
        # 替换同名同域同路径的旧 Cookie
        self._cookies = [
            c for c in self._cookies
            if not (
                c["name"] == name
                and c["domain"] == domain
                and c["path"] == path
            )
        ]
        self._cookies.append({
            "name": name,
            "value": value,
            "domain": domain,
            "path": path,
            "hostOnly": host_only,
            "expiresAt": expires_at,
            "seq": self._next_seq(),
        })

    def store_headers(self, set_cookie_headers: List[str], url: str) -> None:
        for header in set_cookie_headers or []:
            self._store_one(header, url)

    def _domain_matches(self, host: str, cookie: Dict[str, Any]) -> bool:
        if not host:
            return False
        domain = cookie["domain"]
        if cookie["hostOnly"]:
            return host == domain
        return host == domain or host.endswith("." + domain)

    @staticmethod
    def _path_matches(request_path: str, cookie_path: str) -> bool:
        if request_path == cookie_path:
            return True
        if not request_path.startswith(cookie_path):
            return False
        return cookie_path.endswith("/") or request_path[len(cookie_path)] == "/"

    def _matching(self, url: str) -> List[Dict[str, Any]]:
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").lower()
        request_path = parsed.path or "/"
        now = time.time()
        result = [
            c for c in self._cookies
            if (not c["expiresAt"] or c["expiresAt"] > now)
            and self._domain_matches(host, c)
            and self._path_matches(request_path, c["path"])
        ]
        # 更长的 path 优先；同 path 后写入的优先
        result.sort(key=lambda c: (len(c["path"]), c["seq"]), reverse=True)
        return result

    def get(self, name: str, url: Optional[str] = None) -> str:
        if url:
            candidates = [c for c in self._matching(url) if c["name"] == name]
        else:
            candidates = sorted(
                [c for c in self._cookies if c["name"] == name],
                key=lambda c: (len(c["path"]), c["seq"]),
                reverse=True,
            )
        for cookie in candidates:
            value = str(cookie.get("value") or "").strip()
            if value:
                return value
        return ""

    def header(self, url: str) -> str:
        matching = self._matching(url)
        names: List[str] = []
        for cookie in matching:
            if cookie["name"] not in names:
                names.append(cookie["name"])
        parts = []
        for name in names:
            value = self.get(name, url)
            if value:
                parts.append(f"{name}={value}")
        return "; ".join(parts)

    def names(self) -> List[str]:
        return sorted({c["name"] for c in self._cookies})

    def __bool__(self) -> bool:
        return bool(self._cookies)


class QQMusicDirectAPI:
    """QQ 音乐本地直连客户端。"""

    def __init__(self, session: aiohttp.ClientSession, data_dir: str):
        self.session = session
        self.data_dir = data_dir
        self.device_file = os.path.join(data_dir, "qq_device.json")
        self.login_file = os.path.join(data_dir, "qq_login.json")
        self.device = self._load_or_create_device()
        self.credential = self._load_credential()
        self._qr_states: Dict[str, Dict[str, Any]] = {}
        self._timeout = aiohttp.ClientTimeout(total=20, sock_connect=8)

    # ---------- 设备与凭证 ----------

    def _load_or_create_device(self) -> Dict[str, Any]:
        try:
            if os.path.isfile(self.device_file):
                with open(self.device_file, "r", encoding="utf-8") as f:
                    device = json.load(f)
                if isinstance(device, dict) and device.get("open_udid") and device.get("android_id"):
                    return device
        except Exception:
            pass
        device = {
            "model": random.choice(["24129PN74C", "V2408A", "PKB110"]),
            "brand": random.choice(["Xiaomi", "vivo", "OPPO"]),
            "release": "15",
            "sdk": 35,
            "android_id": os.urandom(8).hex(),
            "open_udid": _guid(),
            "open_udid2": _guid(),
        }
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            with open(self.device_file, "w", encoding="utf-8") as f:
                json.dump(device, f, ensure_ascii=False, indent=2)
        except OSError:
            pass
        return device

    def _load_credential(self) -> Dict[str, Any]:
        try:
            if os.path.isfile(self.login_file):
                with open(self.login_file, "r", encoding="utf-8") as f:
                    cred = json.load(f)
                if isinstance(cred, dict) and cred.get("musicid") and cred.get("musickey"):
                    return cred
        except Exception:
            pass
        return {}

    def _save_credential(self, cred: Dict[str, Any]) -> None:
        self.credential = cred
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            with open(self.login_file, "w", encoding="utf-8") as f:
                json.dump(cred, f, ensure_ascii=False, indent=2)
        except OSError:
            pass

    def is_logged_in(self) -> bool:
        return bool(self.credential.get("musicid") and self.credential.get("musickey"))

    def logout(self) -> None:
        self.credential = {}
        try:
            if os.path.isfile(self.login_file):
                os.remove(self.login_file)
        except OSError:
            pass

    # ---------- comm 构造 ----------

    def _comm_android(self) -> Dict[str, Any]:
        guid = self.device["open_udid"]
        uid_part = str(self.credential.get("musicid") or guid)
        comm: Dict[str, Any] = {
            "ct": "11",
            "cv": "20090008",
            "v": "20090008",
            "tmeAppID": "qqmusic",
            "chid": "10003505",
            "QIMEI36": "",
            "traceid": f"10002_{uid_part}_{int(time.time())}",
            "OpenUDID": guid,
            "OpenUDID2": self.device["open_udid2"],
            "udid": guid,
            "aid": self.device["android_id"],
            "os_ver": str(self.device.get("release", "15")),
            "phonetype": str(self.device.get("model", "MI 6")),
        }
        if self.credential.get("musicid"):
            comm["qq"] = str(self.credential["musicid"])
        if self.credential.get("musickey"):
            comm["authst"] = str(self.credential["musickey"])
            comm["tmeLoginType"] = str(self.credential.get("loginType") or 0)
        return comm

    def _comm_web(self) -> Dict[str, Any]:
        musicid = self.credential.get("musicid")
        musickey = self.credential.get("musickey") or ""
        tk = _hash33(musickey, 5381) if musickey else 5381
        return {
            "ct": "24",
            "cv": "4747474",
            "platform": "yqq.json",
            "chid": "0",
            "uin": str(musicid or 0),
            "g_tk": str(tk),
            "g_tk_new_20200303": str(tk),
            "format": "json",
            "inCharset": "utf-8",
            "outCharset": "utf-8",
            "notice": "0",
            "need_new_code": "1",
        }

    def _comm_desktop(self) -> Dict[str, Any]:
        musicid = self.credential.get("musicid")
        musickey = self.credential.get("musickey") or ""
        return {
            "ct": "19",
            "cv": "2201",
            "chid": "0",
            "uin": str(musicid or 0),
            "g_tk": str(_hash33(musickey, 5381) if musickey else 5381),
            "guid": _guid().upper(),
        }

    def _comm_bypass(self) -> Dict[str, Any]:
        guid = self.device["open_udid"]
        ct = HIGH_QUALITY_CT[hashlib.sha256(guid.encode()).digest()[0] % len(HIGH_QUALITY_CT)]
        comm: Dict[str, Any] = {"ct": str(ct), "cv": "0"}
        if self.credential.get("musicid"):
            comm["qq"] = str(self.credential["musicid"])
        if self.credential.get("musickey"):
            comm["authst"] = str(self.credential["musickey"])
        return comm

    def _comm_lite(self) -> Dict[str, Any]:
        return {
            "ct": "11",
            "cv": "1003006",
            "v": "1003006",
            "tmeAppID": "qqmusiclight",
            "nettype": "NETWORK_WIFI",
            "udid": "0",
            "uid": "0",
        }

    # ---------- CGI 请求 ----------

    async def _post_cgi(self, module: str, method: str, param: Dict[str, Any],
                        *, platform: str = "android", comm: Optional[Dict[str, Any]] = None,
                        bypass: bool = False, preserve_bool: bool = False,
                        sign: bool = False, req_key: str = "req_0") -> Any:
        if comm is None:
            if bypass:
                comm = self._comm_bypass()
            elif platform == "web":
                comm = self._comm_web()
            elif platform == "desktop":
                comm = self._comm_desktop()
            else:
                comm = self._comm_android()
        payload: Dict[str, Any] = {
            "comm": comm,
            req_key: {
                "module": module,
                "method": method,
                "param": param if preserve_bool else _bool_to_int(param),
            },
        }
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        url = MUSICU_URL
        if sign:
            url = f"{MUSICS_URL}?_={int(time.time() * 1000)}&sign={_zzc_sign(body)}"
        ua = ANDROID_UA if platform == "android" and not bypass else WEB_UA
        headers = {
            "Content-Type": "application/json",
            "User-Agent": ua,
            "Referer": "https://y.qq.com/",
        }
        if comm is not None:
            # 显式传入 comm 的请求（例如 QQLogin 换票）不要带 session jar 里的残留 Cookie
            headers["Cookie"] = ""
        elif self.is_logged_in():
            # 已登录的普通接口带上凭证 Cookie（网页/客户端接口都需要）
            uin = str(self.credential.get("musicid") or "")
            musickey = str(self.credential.get("musickey") or "")
            if uin and musickey:
                headers["Cookie"] = (
                    f"uin={uin}; qqmusic_uin={uin}; "
                    f"qm_keyst={musickey}; qqmusic_key={musickey}"
                )
        async with self.session.post(url, data=body, headers=headers, timeout=self._timeout) as r:
            text = await r.text()
            status = r.status
        if status != 200:
            raise QQMusicError(f"QQ 音乐请求失败: HTTP {status}")
        try:
            data = json.loads(text)
        except Exception:
            raise QQMusicError("QQ 音乐响应不是有效 JSON")
        if not isinstance(data, dict):
            raise QQMusicError("QQ 音乐响应格式异常")
        outer = data.get("code", 0)
        if outer not in (0, None):
            raise QQMusicError(f"QQ 音乐网关拒绝 (code={outer})", code=outer, data=data)
        raw = data.get(req_key)
        if not isinstance(raw, dict):
            raise QQMusicError(f"QQ 音乐响应缺少 {req_key}")
        code = raw.get("code", 0)
        if code not in (0, None):
            raise QQMusicError(f"QQ 音乐接口错误 (code={code})", code=code, data=raw.get("data"))
        return raw.get("data") or {}

    # ---------- 搜索 ----------

    async def _search_lite(self, keyword: str, search_type: int, num: int, page: int) -> Dict[str, Any]:
        effective_type = 7 if search_type == 0 and not self.is_logged_in() else search_type
        return await self._post_cgi(
            "music.search.SearchCgiService",
            "DoSearchForQQMusicLite",
            {
                "search_id": _search_id(),
                "remoteplace": "search.android.keyboard",
                "query": keyword,
                "search_type": effective_type,
                "num_per_page": num,
                "page_num": page,
                "highlight": 0,
                "nqc_flag": 0,
                "page_id": 1,
                "grp": 1,
            },
            platform="android",
            comm=self._comm_lite(),
        )

    async def _search_mobile(self, keyword: str, search_type: int, num: int, page: int) -> Dict[str, Any]:
        return await self._post_cgi(
            "music.search.SearchCgiService",
            "DoSearchForQQMusicMobile",
            {
                "searchid": _search_id(),
                "query": keyword,
                "search_type": search_type,
                "num_per_page": num,
                "page_num": page,
                "highlight": True,
                "grp": True,
                "selectors": {},
                "vec_selectors": [],
            },
            platform="android",
        )

    async def _search_legacy(self, keyword: str, search_type: int, num: int, page: int) -> Dict[str, Any]:
        """Rain120/qq-music-api 的旧版搜索接口，兼容性最好。"""
        params = {
            "w": keyword,
            "format": "json",
            "p": page,
            "n": num,
            "aggr": 1,
            "cr": 1,
            "new_json": 1,
            "platform": "yqq.json",
            "t": 0,
            "remoteplace": "txt.yqq.song",
            "ct": 24,
            "qqmusic_ver": 1298,
        }
        headers = {
            "User-Agent": WEB_UA,
            "Referer": "https://y.qq.com/",
        }
        async with self.session.get(
            LEGACY_SEARCH_URL, params=params, headers=headers, timeout=self._timeout
        ) as r:
            text = await r.text()
            status = r.status
        if status != 200:
            raise QQMusicError(f"QQ 音乐旧版搜索失败: HTTP {status}")
        data = json.loads(text)
        return data

    @staticmethod
    def _pick_legacy_search_items(data: Dict[str, Any], search_type: int) -> List[Dict[str, Any]]:
        if not isinstance(data, dict):
            return []
        payload = data.get("data") or {}
        if search_type == 1:
            return (
                ((payload.get("singer") or {}).get("list"))
                or payload.get("singer_list")
                or []
            )
        return (
            ((payload.get("song") or {}).get("list"))
            or payload.get("song_list")
            or []
        )

    async def _search_desktop(self, keyword: str, search_type: int, num: int, page: int) -> Dict[str, Any]:
        return await self._post_cgi(
            "music.search.SearchCgiService",
            "DoSearchForQQMusicDesktop",
            {
                "query": keyword,
                "num_per_page": num,
                "page_num": page,
                "search_type": search_type,
                "grp": 1,
            },
            platform="desktop",
        )

    @staticmethod
    def _pick_search_items(data: Dict[str, Any], search_type: int) -> List[Dict[str, Any]]:
        body = ((data or {}).get("body") or {}) if isinstance(data, dict) else {}
        if search_type == 1:
            for key in ("item_singer", "singer"):
                value = body.get(key)
                if isinstance(value, list):
                    return value
                if isinstance(value, dict) and isinstance(value.get("list"), list):
                    return value["list"]
        else:
            for key in ("item_song", "song"):
                value = body.get(key)
                if isinstance(value, list):
                    return value
                if isinstance(value, dict) and isinstance(value.get("list"), list):
                    return value["list"]
        # 宽松回退
        for value in body.values():
            if isinstance(value, list) and value and isinstance(value[0], dict):
                return value
        return []

    async def _search(self, keyword: str, search_type: int, num: int) -> List[Dict[str, Any]]:
        num = max(1, min(int(num or 10), 100))
        strategies = (
            [self._search_mobile, self._search_lite, self._search_legacy, self._search_desktop]
            if self.is_logged_in()
            else [self._search_legacy, self._search_lite, self._search_mobile, self._search_desktop]
        )
        last_error: Optional[Exception] = None
        for fn in strategies:
            try:
                data = await fn(keyword, search_type, num, 1)
            except Exception as e:
                last_error = e
                continue
            if fn is self._search_legacy:
                items = self._pick_legacy_search_items(data, search_type)
            else:
                items = self._pick_search_items(data, search_type)
            if items:
                return items[:num]
        if last_error:
            raise last_error
        return []

    async def search_songs(self, keyword: str, limit: int) -> List[Dict[str, Any]]:
        items = await self._search(keyword, 0, limit)
        songs = [s for s in (self._normalize_song(it) for it in items) if s]
        return songs[:limit]

    async def search_artists(self, keyword: str, limit: int) -> List[Dict[str, Any]]:
        items = await self._search(keyword, 1, limit)
        artists: List[Dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            mid = _first(
                item.get("singerMID"), item.get("mid"), item.get("singermid"),
                item.get("singer_mid"), item.get("id"),
            )
            if not mid:
                continue
            name = _first(
                item.get("singerName"), item.get("name"), item.get("title"),
                item.get("singername"),
            ) or "未知歌手"
            alias = item.get("alias") or item.get("othername") or []
            if isinstance(alias, str):
                alias = [alias]
            music_size = _first(
                item.get("songNum"), item.get("musicSize"), item.get("song_count"), 0
            )
            artists.append({
                "id": str(mid),
                "mid": str(mid),
                "name": name,
                "alias": alias,
                "musicSize": music_size,
                "pic": _first(item.get("singerPic"), item.get("pic"), ""),
            })
        return artists[:limit]

    # ---------- 歌曲 ----------

    @classmethod
    def _normalize_song(cls, item: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(item, dict):
            return None
        item = item.get("songInfo") or item.get("song_info") or item
        mid = _first(
            item.get("mid"), item.get("songmid"), item.get("songMid"), item.get("song_mid")
        )
        if not mid:
            return None
        name = _first(
            item.get("name"), item.get("title"), item.get("songname"), item.get("song_name")
        ) or "未知歌曲"
        singers = item.get("singer") or item.get("singers") or item.get("ar") or []
        if isinstance(singers, dict):
            singers = [singers]
        artists: List[Dict[str, str]] = []
        for singer in singers:
            if isinstance(singer, dict):
                singer_name = singer.get("name") or singer.get("title") or ""
            else:
                singer_name = str(singer)
            if singer_name:
                artists.append({"name": singer_name})
        album_obj = item.get("album") or item.get("al") or {}
        if isinstance(album_obj, dict):
            album_name = album_obj.get("name") or album_obj.get("title") or "未知专辑"
            album_mid = album_obj.get("mid") or album_obj.get("id") or ""
            cover_url = album_obj.get("picUrl") or album_obj.get("cover") or ""
        else:
            album_name, album_mid, cover_url = "未知专辑", "", ""
        if not cover_url and album_mid:
            cover_url = QQ_ALBUM_COVER.format(mid=album_mid)
        interval = _first(item.get("interval"), item.get("duration"), item.get("dt"))
        try:
            interval = int(interval or 0)
        except (TypeError, ValueError):
            interval = 0
        duration_ms = interval if interval >= 100000 else interval * 1000
        file_obj = item.get("file") or {}
        media_mid = ""
        if isinstance(file_obj, dict):
            media_mid = file_obj.get("media_mid") or file_obj.get("mediaMid") or ""
        media_mid = media_mid or item.get("media_mid") or mid
        return {
            "id": str(mid),
            "mid": str(mid),
            "media_mid": str(media_mid),
            "name": name,
            "ar": artists,
            "al": {"name": album_name, "mid": album_mid, "picUrl": cover_url},
            "dt": duration_ms,
            "platform": "qq",
        }

    async def get_song_details(self, mid: str) -> Optional[Dict[str, Any]]:
        data = await self._post_cgi(
            "music.pf_song_detail_svr",
            "get_song_detail_yqq",
            {"song_mid": str(mid)},
            platform="web",
        )
        if isinstance(data, list):
            data = data[0] if data else {}
        if not isinstance(data, dict):
            return None
        info = data.get("track_info") or data.get("trackInfo") or data.get("song") or data
        return self._normalize_song(info)

    async def get_playlist_detail(self, playlist_id: Any,
                                 limit: int = 1000) -> Dict[str, Any]:
        """获取 QQ 歌单详情与歌曲（用户自行提供的歌单链接/ID）。

        不读取登录账号的歌单列表，只读取传入的 playlist_id。
        """
        num = max(1, min(int(limit or 100), 1000))
        data = await self._post_cgi(
            "music.srfDissInfo.DissInfo",
            "CgiGetDiss",
            {
                "disstid": int(str(playlist_id)),
                "dirid": 0,
                "tag": 1,
                "userinfo": 0,
                "song_begin": 0,
                "song_num": num,
                "orderlist": True,
                "onlysonglist": False,
            },
            platform="web",
        )
        data = data or {}
        dirinfo = data.get("dirinfo") or {}
        raw_songs = data.get("songlist") or []
        songs = [s for s in (self._normalize_song(it) for it in raw_songs) if s]
        return {
            "name": str(dirinfo.get("title") or dirinfo.get("dissname") or ""),
            "songlist": songs,
            "total": data.get("total_song_num") or len(songs),
        }

    async def get_artist_top_songs(self, artist_mid: str, limit: int) -> List[Dict[str, Any]]:
        num = max(1, min(int(limit or 10), 100))
        data = await self._post_cgi(
            "musichall.song_list_server",
            "GetSingerSongList",
            {"singerMid": str(artist_mid), "order": 0, "number": num, "begin": 0},
            platform="android",
        )
        raw = []
        if isinstance(data, dict):
            raw = data.get("songList") or data.get("songs") or data.get("items") or []
        songs = [s for s in (self._normalize_song(it) for it in raw) if s]
        return songs[:num]

    async def get_audio_url(self, mid: str, media_mid: str = "",
                            quality: str = "master") -> Dict[str, Any]:
        """获取播放地址。

        按 Rain120/qq-music-api 的协议调用 vkey.GetVkeyServer/CgiGetVkey：
        GET u.y.qq.com/cgi-bin/musicu.fcg?format=json&sign=...&data=...
        返回的 purl 需要拼上响应里的 sip 域名；匿名只能拿到免费歌曲，
        登录后带上 uin / cookie 才能拿到会员歌曲。

        默认从最高音质（master）开始，逐个向下尝试，直到拿到可播放链接。
        """
        mid = str(mid)
        media_mid = str(media_mid or mid)
        uin = str(self.credential.get("musicid") or "0")
        login_flag = 1 if self.is_logged_in() else 0
        guid = self.device.get("open_udid") or DEFAULT_GUID
        # 从指定音质开始按音质阶梯逐个尝试（master -> hires -> lossless -> high -> standard）
        requested = str(quality or "master").strip().lower()
        if requested not in QQ_QUALITY_LADDER:
            requested = "master"
        start = QQ_QUALITY_LADDER.index(requested)
        quality_order = QQ_QUALITY_LADDER[start:]
        for q in quality_order:
            code, ext = QQ_FILE_TYPES.get(q, ("M500", ".mp3"))
            filename = f"{code}{media_mid}{ext}"
            payload = {
                "req_0": {
                    "module": "vkey.GetVkeyServer",
                    "method": "CgiGetVkey",
                    "param": {
                        "filename": [filename],
                        "guid": guid,
                        "songmid": [mid],
                        "songtype": [0],
                        "uin": uin,
                        "loginflag": 1,
                        "platform": "20",
                    },
                },
                "loginUin": uin,
                "comm": {"uin": uin, "format": "json", "ct": 24, "cv": 0},
            }
            params = {
                "format": "json",
                "sign": STATIC_SIGN,
                "data": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            }
            headers = {
                "User-Agent": WEB_UA,
                "Referer": "https://y.qq.com/portal/player.html",
            }
            if self.is_logged_in():
                headers["Cookie"] = (
                    f"uin={uin}; qqmusic_uin={uin}; "
                    f"qm_keyst={self.credential.get('musickey', '')}; "
                    f"qqmusic_key={self.credential.get('musickey', '')}"
                )
            else:
                headers["Cookie"] = ""
            async with self.session.get(
                MUSICU_URL_RAIN, params=params, headers=headers, timeout=self._timeout
            ) as r:
                text = await r.text()
                status = r.status
            if status != 200:
                continue
            try:
                data = json.loads(text)
            except Exception:
                continue
            if not isinstance(data, dict) or data.get("code") not in (0, None):
                continue
            raw = data.get("req_0") or {}
            if not isinstance(raw, dict) or raw.get("code") not in (0, None):
                continue
            result = raw.get("data") or {}
            infos = result.get("midurlinfo") or []
            info = infos[0] if infos and isinstance(infos[0], dict) else {}
            purl = str(info.get("purl") or "")
            if purl:
                sip_list = result.get("sip") or []
                domain = next(
                    (d for d in sip_list if isinstance(d, str) and not d.startswith("http://ws")),
                    sip_list[0] if sip_list else "",
                )
                url = purl if purl.startswith("http") else f"{domain}{purl}"
                if url.startswith("http://"):
                    url = "https://" + url[len("http://"):]
                return {
                    "url": url,
                    "filename": filename,
                    "level": q,
                    "code": 0,
                    "unavailable": [],
                }
            # 记录失败原因，继续尝试低音质
            last_code = info.get("result") or 0
        return {
            "url": "",
            "code": last_code if 'last_code' in locals() else 0,
            "unavailable": [{"quality": quality, "code": last_code if 'last_code' in locals() else 0}],
        }

    async def get_lyrics(self, mid: str) -> Dict[str, str]:
        data = await self._post_cgi(
            "music.musichallSong.PlayLyricInfo",
            "GetPlayLyricInfo",
            {
                "crypt": 1,
                "lrc_t": 0,
                "qrc": 1,
                "qrc_t": 0,
                "roma": 0,
                "roma_t": 0,
                "trans": 1,
                "trans_t": 0,
                "needSingingAnnotations": False,
                "type": 1,
                "songMid": str(mid),
            },
            platform="web",
            preserve_bool=True,
        )
        lyric_raw = str((data or {}).get("lyric") or "")
        trans_raw = str((data or {}).get("trans") or "")
        lyric = _decode_lyric_field(lyric_raw) if lyric_raw else ""
        trans = _decode_lyric_field(trans_raw) if trans_raw else ""
        return {"lyric": lyric, "trans": trans}

    # ---------- 扫码登录 ----------

    async def qr_create(self) -> Tuple[str, str]:
        """生成 QQ 音乐扫码登录二维码。

        按 qplayer-qqmusic-plugin 的已验证实现：
        直接 GET ssl.ptlogin2.qq.com/ptqrshow 拿二维码 PNG 与 qrsig Cookie；
        二维码内容就是这张图本身，QQ音乐 App / QQ / 微信 扫它即可。
        """
        params = {
            "appid": PT_AID,
            "e": "2",
            "l": "M",
            "s": "3",
            "d": "72",
            "v": "4",
            "t": str(random.random()),
            "daid": PT_DAID,
            "pt_3rd_aid": PT_3RD_AID,
        }
        headers = {
            "User-Agent": WEB_UA,
            "Referer": "https://xui.ptlogin2.qq.com/",
            # 显式空 Cookie，避免 session jar 残留 Cookie 干扰
            "Cookie": "",
        }
        async with self.session.get(
            PTQRSHOW_URL, params=params, headers=headers, timeout=self._timeout
        ) as r:
            body = await r.read()
            status = r.status
            jar = CookieJar()
            jar.store_headers(r.headers.getall("Set-Cookie", []), PTQRSHOW_URL)
        if status != 200 or not body:
            raise QQMusicError(f"QQ 音乐二维码生成失败: HTTP {status}")
        qrsig = jar.get("qrsig", PTQRSHOW_URL) or jar.get("qrsig")
        if not qrsig:
            raise QQMusicError("QQ 音乐二维码缺少 qrsig")
        self._qr_states[qrsig] = {"jar": jar}
        return qrsig, base64.b64encode(body).decode("ascii")

    async def qr_check(self, qrsig: str) -> Dict[str, Any]:
        state = self._qr_states.get(qrsig) or {}
        jar = state.get("jar")
        if not isinstance(jar, CookieJar):
            jar = CookieJar.from_dict(jar if isinstance(jar, dict) else {})
        params = {
            "u1": PT_U1,
            "ptqrtoken": str(_hash33(qrsig, 0)),
            "ptredirect": "0",
            "h": "1",
            "t": "1",
            "g": "1",
            "from_ui": "1",
            "ptlang": "2052",
            "action": f"0-0-{int(time.time() * 1000)}",
            "js_ver": "20102616",
            "js_type": "1",
            "login_sig": "",
            "pt_uistyle": "40",
            "aid": PT_AID,
            "daid": PT_DAID,
            "pt_3rd_aid": PT_3RD_AID,
            "has_onekey": "1",
        }
        headers = {
            "User-Agent": WEB_UA,
            "Referer": "https://xui.ptlogin2.qq.com/",
            "Cookie": f"qrsig={qrsig}",
        }
        status, _, text = await self._request_jar(
            "GET", PTQRLOGIN_URL, headers, jar, params=params, send_cookie=False
        )
        if qrsig in self._qr_states:
            self._qr_states[qrsig]["jar"] = jar
        match = re.search(r"ptuiCB\('(\d+)','[^']*','([^']*)','[^']*','([^']*)'", text)
        if not match:
            return {"code": -1, "url": "", "message": text[:120], "cookies": jar}
        code = int(match.group(1))
        if code in (65, 0):
            # 二维码过期或已确认：换票完成后不再需要这份状态
            if code == 65:
                self._qr_states.pop(qrsig, None)
        return {
            "code": code,
            "url": html_unescape(match.group(2)),
            "message": match.group(3),
            "cookies": jar,
        }

    async def _request_jar(self, method: str, url: str, headers: Dict[str, str],
                           jar: CookieJar, *, data: Any = None,
                           params: Optional[Dict[str, Any]] = None,
                           send_cookie: bool = True) -> Tuple[int, str, str]:
        """带 Cookie jar 发请求：按目标域名设置 Cookie 头，并收下响应的 Set-Cookie。"""
        req_headers = dict(headers)
        if send_cookie and jar:
            cookie_value = jar.header(url)
            if cookie_value:
                req_headers["Cookie"] = cookie_value
            elif "Cookie" not in req_headers:
                req_headers["Cookie"] = ""
        async with self.session.request(
            method,
            url,
            params=params,
            data=data,
            headers=req_headers,
            timeout=self._timeout,
            allow_redirects=False,
        ) as r:
            raw = await r.read()
            body_text = raw.decode("utf-8", errors="replace")
            status = r.status
            location = r.headers.get("Location") or ""
            jar.store_headers(r.headers.getall("Set-Cookie", []), url)
        return status, location, body_text

    async def _follow_jar(self, url: str, headers: Dict[str, str], jar: CookieJar,
                          max_hops: int = 6) -> Tuple[str, str, int]:
        current = url
        body_text = ""
        status = 0
        for _ in range(max_hops):
            status, location, body_text = await self._request_jar(
                "GET", current, headers, jar
            )
            if 300 <= status < 400 and location:
                current = urllib_join(current, location)
                continue
            return current, body_text, status
        return current, body_text, status

    async def exchange_credential(self, check_sig_url: str,
                                  cookies: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        """扫码确认后换取 QQ 音乐凭证。

        按 qplayer-qqmusic-plugin / folia-android 已验证的流程：
        ① 从 ptqrlogin 返回的 check_sig URL 里取 uin / ptsigx，
           GET ssl.ptlogin2.graph.qq.com/check_sig（不跟 302，只为拿 Set-Cookie 里的 p_skey）
        ② POST graph.qq.com/oauth2.0/authorize（g_tk = hash33(p_skey, 5381)），
           从它自己的 302 Location 里取一次性 code
        ③ POST musicu QQConnectLogin.LoginServer/QQLogin 用 code 换 musicid / musickey
        """
        from urllib.parse import unquote

        def _raw_query_value(url: str, key: str) -> str:
            # 不用 parse_qs：它会把 ptsigx 里的 '+' 解成空格，导致 check_sig 失败
            m = re.search(r"[?&]" + re.escape(key) + r"=([^&#]*)", url or "")
            return unquote(m.group(1)) if m else ""

        uin = _raw_query_value(check_sig_url, "uin")
        ptsigx = _raw_query_value(check_sig_url, "ptsigx")
        raw_check_jar = CookieJar()
        raw_check_status = 0
        raw_check_location = ""
        if not uin or not ptsigx:
            # 兜底：参数名不同的返回链接，直接请求原 URL 并收 Set-Cookie
            if not check_sig_url:
                raise QQMusicError("QQ 音乐登录确认链接缺少 uin / ptsigx")
            try:
                async with self.session.get(
                    check_sig_url,
                    headers={
                        "User-Agent": WEB_UA,
                        "Referer": "https://xui.ptlogin2.qq.com/",
                        "Cookie": "",
                    },
                    timeout=self._timeout,
                    allow_redirects=False,
                ) as r:
                    raw_check_status = r.status
                    raw_check_location = r.headers.get("Location") or ""
                    raw_check_jar = CookieJar()
                    raw_check_jar.store_headers(
                        r.headers.getall("Set-Cookie", []), check_sig_url
                    )
            except Exception as e:
                raise QQMusicError(
                    f"QQ 音乐登录确认失败: {type(e).__name__}: {e!s}"
                )
            if not raw_check_jar.get("p_skey"):
                raise QQMusicError("QQ 音乐登录确认链接缺少 uin / ptsigx")

        # 把调用方传入的 Cookie 转成按域名区分的 CookieJar
        if isinstance(cookies, CookieJar):
            jar = cookies
        elif isinstance(cookies, dict):
            jar = CookieJar.from_dict(cookies)
        else:
            jar = CookieJar()

        # ① check_sig：不跟随重定向，只收 Set-Cookie
        check_sig_params = {
            "uin": uin,
            "pttype": "1",
            "service": "ptqrlogin",
            "nodirect": "0",
            "ptsigx": ptsigx,
            "s_url": PT_U1,
            "ptlang": "2052",
            "ptredirect": "100",
            "aid": PT_AID,
            "daid": PT_DAID,
            "j_later": "0",
            "low_login_hour": "0",
            "regmaster": "0",
            "pt_login_type": "3",
            "pt_aid": "0",
            "pt_aaid": "16",
            "pt_light": "0",
            "pt_3rd_aid": PT_3RD_AID,
        }
        check_headers = {
            "User-Agent": WEB_UA,
            "Referer": "https://xui.ptlogin2.qq.com/",
            # 显式空 Cookie，阻止 aiohttp session jar 里残留的 Cookie 混进来
            "Cookie": "",
        }
        async def _check_sig(url: str, params: Dict[str, Any],
                             extra_cookie: str = "") -> Tuple[int, CookieJar, str]:
            req_headers = dict(check_headers)
            if extra_cookie:
                req_headers["Cookie"] = extra_cookie
            async with self.session.get(
                url,
                params=params,
                headers=req_headers,
                timeout=self._timeout,
                allow_redirects=False,
            ) as r:
                new_jar = CookieJar()
                new_jar.store_headers(r.headers.getall("Set-Cookie", []), url)
                return (
                    r.status,
                    new_jar,
                    r.headers.get("Location") or "",
                )

        check_jar = raw_check_jar
        status = raw_check_status
        location = raw_check_location

        def _graph_p_skey(cj: CookieJar) -> str:
            return (
                cj.get("p_skey", "https://graph.qq.com/oauth2.0/authorize")
                or cj.get("p_skey")
            )

        try:
            # 首选 qplayer / qq_direct 使用的 ssl.ptlogin2.graph.qq.com/check_sig
            if not _graph_p_skey(check_jar):
                status, new_jar, location = await _check_sig(
                    "https://ssl.ptlogin2.graph.qq.com/check_sig", check_sig_params
                )
                if _graph_p_skey(new_jar):
                    check_jar = new_jar
            if not _graph_p_skey(check_jar) and isinstance(cookies, CookieJar) and cookies:
                # 部分网络需要带上 ptqrlogin 阶段的 Cookie 再试一次
                status2, jar2, loc2 = await _check_sig(
                    "https://ssl.ptlogin2.graph.qq.com/check_sig",
                    check_sig_params,
                    cookies.header("https://ssl.ptlogin2.graph.qq.com/check_sig"),
                )
                if _graph_p_skey(jar2):
                    check_jar, status, location = jar2, status2, loc2
            if not _graph_p_skey(check_jar):
                # 兜底：直接请求 ptlogin2.qq.com/check_sig（完整的 check_sig URL）
                status3, jar3, loc3 = await _check_sig(
                    "https://ptlogin2.qq.com/check_sig",
                    check_sig_params,
                    cookies.header("https://ptlogin2.qq.com/check_sig")
                    if isinstance(cookies, CookieJar) else "",
                )
                if _graph_p_skey(jar3):
                    check_jar, status, location = jar3, status3, loc3
        except Exception as e:
            raise QQMusicError(
                f"QQ 音乐登录检查请求失败: {type(e).__name__}: {e!s}"
            )
        p_skey = _graph_p_skey(check_jar)
        if not p_skey:
            has_empty = any(
                c.get("name") == "p_skey" and not str(c.get("value") or "").strip()
                for c in check_jar._cookies
            )
            state = "p_skey 为空" if has_empty else "没有 p_skey"
            raise QQMusicError(
                "QQ 音乐登录检查失败："
                + state
                + "（HTTP "
                + str(status)
                + "，cookie 键: "
                + ",".join(check_jar.names()[:12])
                + "，Location: "
                + (location or "")[:60]
                + "）"
            )
        # 把 check_sig 拿到的 Cookie 合并回 jar（覆盖同名同域同路径，刷新顺序），供后续步骤使用
        for cookie in check_jar._cookies:
            jar._cookies = [
                c for c in jar._cookies
                if not (
                    c["name"] == cookie["name"]
                    and c["domain"] == cookie["domain"]
                    and c["path"] == cookie["path"]
                )
            ]
            merged = dict(cookie)
            merged["seq"] = jar._next_seq()
            jar._cookies.append(merged)
        logger.info(
            f"ChatGPT: QQ check_sig ok (uin={uin}, cookies={len(check_jar._cookies)})"
        )

        # ② authorize：只带 check_sig 返回的 Cookie，不跟随 302，从 Location 取 code
        gtk = _hash33(p_skey, 5381)
        authorize_body = {
            "response_type": "code",
            "client_id": PT_CLIENT_ID,
            "redirect_uri": "https://y.qq.com/portal/wx_redirect.html?login_type=1&surl=https://y.qq.com/",
            "scope": "get_user_info,get_app_friends",
            "state": "state",
            "switch": "",
            "from_ptlogin": "1",
            "src": "1",
            "update_auth": "1",
            "openapi": "1010_1030",
            "g_tk": str(gtk),
            "auth_time": str(int(time.time() * 1000)),
            "ui": f"{os.urandom(4).hex()}-{os.urandom(2).hex()}-4{os.urandom(2).hex()[:3]}-8{os.urandom(2).hex()[:3]}-{os.urandom(6).hex()}",
        }
        authorize_url = "https://graph.qq.com/oauth2.0/authorize"
        authorize_headers = {
            "User-Agent": WEB_UA,
            "Referer": "https://xui.ptlogin2.qq.com/",
            "Origin": "https://graph.qq.com",
            "Content-Type": "application/x-www-form-urlencoded",
            "Cookie": jar.header(authorize_url) or "",
        }
        try:
            async with self.session.post(
                authorize_url,
                data=authorize_body,
                headers=authorize_headers,
                timeout=self._timeout,
                allow_redirects=False,
            ) as r:
                status = r.status
                location = r.headers.get("Location") or ""
                body_text = (await r.read()).decode("utf-8", errors="replace")
        except Exception as e:
            raise QQMusicError(
                f"QQ 音乐授权请求失败: {type(e).__name__}: {e!s}"
            )
        match = re.search(r"[?&]code=([^&\"'\s]+)", location) or re.search(
            r"[?&]code=([^&\"'\s]+)", body_text
        )
        if not match:
            snippet = (location or body_text).replace("\n", " ")[:120]
            raise QQMusicError(f"QQ 音乐授权未拿到 code: HTTP {status} {snippet}")
        code = match.group(1)
        logger.info(f"ChatGPT: QQ authorize ok (code_len={len(code)})")

        # ③ musicu 换 qm_keyst（QQ 登录用 QQConnectLogin.LoginServer/QQLogin）
        # 参考 qplayer：comm 只需要 tmeLoginType / 字符集；用 req_0 发起。
        attempts = [
            (
                "req_0",
                {
                    "tmeLoginType": 2,
                    "format": "json",
                    "inCharset": "utf-8",
                    "outCharset": "utf-8",
                },
            ),
            (
                "req_1",
                {
                    "tmeLoginType": 2,
                    "format": "json",
                    "inCharset": "utf-8",
                    "outCharset": "utf-8",
                },
            ),
            (
                "req_0",
                {
                    "ct": 24,
                    "cv": 4747474,
                    "platform": "yqq.json",
                    "chid": "0",
                    "uin": "0",
                    "g_tk": 5381,
                    "g_tk_new_20200303": 5381,
                    "format": "json",
                    "inCharset": "utf-8",
                    "outCharset": "utf-8",
                    "notice": 0,
                    "need_new_code": 1,
                    "tmeLoginType": 1,
                },
            ),
        ]
        data: Any = {}
        last_exc: Optional[Exception] = None
        for req_key, comm in attempts:
            try:
                data = await self._post_cgi(
                    "QQConnectLogin.LoginServer",
                    "QQLogin",
                    {"code": code},
                    platform="web",
                    comm=comm,
                    req_key=req_key,
                )
            except Exception as e:
                last_exc = e
                continue
            if isinstance(data, dict) and data.get("musickey"):
                break
        if isinstance(data, dict) and not data.get("musickey"):
            # 有些响应把凭证包在 data / info 里
            inner = data.get("data") or data.get("info")
            if isinstance(inner, dict) and inner.get("musickey"):
                data = inner
        if not isinstance(data, dict) or not data.get("musickey"):
            detail = str(data)[:160] if data else str(last_exc)[:160]
            raise QQMusicError(f"QQ 音乐凭证交换失败: {detail}")
        musicid = data.get("musicid") or data.get("str_musicid") or data.get("uin")
        if not musicid:
            raise QQMusicError(f"QQ 音乐凭证缺少 musicid: {str(data)[:160]}")
        cred = {
            "musicid": str(musicid),
            "musickey": str(data.get("musickey")),
            "loginType": int(data.get("loginType") or 2),
            "nick": str(data.get("nick") or data.get("nickname") or ""),
            "logo": str(data.get("logo") or data.get("headurl") or ""),
            "refresh_key": str(data.get("refresh_key") or ""),
            "encryptUin": str(data.get("encryptUin") or ""),
            "expiresAt": data.get("expiresAt") or 0,
        }
        self._save_credential(cred)
        return cred

    async def login_info(self) -> Dict[str, Any]:
        if not self.is_logged_in():
            return {}
        musicid = str(self.credential.get("musicid") or "")
        nick = str(self.credential.get("nick") or "")
        logo = str(self.credential.get("logo") or "")
        vip_type = 0
        vip_level = 0
        try:
            data = await self._post_cgi(
                "music.UserInfo.userInfoServer",
                "GetLoginUserInfo",
                {},
                platform="android",
            )
            info = (data or {}).get("info") or data or {}
            musicid = str(info.get("musicid") or musicid)
            nick = str(info.get("nick") or info.get("nickname") or nick)
            logo = str(info.get("logo") or info.get("headpic") or logo)
            vip_type = int(info.get("vipType") or info.get("vip_type") or 0)
        except Exception:
            pass
        # 查询 QQ 音乐 VIP / 绿钻等级
        try:
            vip_data = await self._post_cgi(
                "userInfo.VipQueryServer",
                "SRFVipQuery_V2",
                {"uin_list": [musicid]},
                platform="android",
            )
            info_map = ((vip_data or {}).get("infoMap") or {})
            vip_info = info_map.get(musicid) or info_map.get(int(musicid)) or {}
            if isinstance(vip_info, dict):
                super_vip = bool(vip_info.get("iSuperVip"))
                vip_flag = bool(vip_info.get("iVipFlag"))
                if super_vip:
                    vip_type = 2
                elif vip_flag:
                    vip_type = 1
                try:
                    vip_level = int(
                        vip_info.get("iCurLevel")
                        or vip_info.get("iVipLevel")
                        or 0
                    )
                except (TypeError, ValueError):
                    vip_level = 0
        except Exception:
            pass
        return {
            "musicid": musicid,
            "nick": nick,
            "logo": logo,
            "vipType": vip_type,
            "vipLevel": vip_level,
        }


def urllib_join(base: str, location: str) -> str:
    from urllib.parse import urljoin
    return urljoin(base, location)
