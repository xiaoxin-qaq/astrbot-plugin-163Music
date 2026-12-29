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
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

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


class QQMusicDirectAPI:
    """QQ 音乐本地直连客户端。"""

    def __init__(self, session: aiohttp.ClientSession, data_dir: str):
        self.session = session
        self.data_dir = data_dir
        self.device_file = os.path.join(data_dir, "qq_device.json")
        self.login_file = os.path.join(data_dir, "qq_login.json")
        self.device = self._load_or_create_device()
        self.credential = self._load_credential()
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
                        sign: bool = False) -> Any:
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
            "req_0": {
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
        raw = data.get("req_0")
        if not isinstance(raw, dict):
            raise QQMusicError("QQ 音乐响应缺少 req_0")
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
                            quality: str = "standard") -> Dict[str, Any]:
        """获取播放地址。

        按 Rain120/qq-music-api 的协议调用 vkey.GetVkeyServer/CgiGetVkey：
        GET u.y.qq.com/cgi-bin/musicu.fcg?format=json&sign=...&data=...
        返回的 purl 需要拼上响应里的 sip 域名；匿名只能拿到免费歌曲，
        登录后带上 uin / cookie 才能拿到会员歌曲。
        """
        mid = str(mid)
        media_mid = str(media_mid or mid)
        uin = str(self.credential.get("musicid") or "0")
        login_flag = 1 if self.is_logged_in() else 0
        guid = self.device.get("open_udid") or DEFAULT_GUID
        # 按从高到低尝试，免费账号会自动跳过无权限音质
        quality_order = ["lossless", "high", "standard"]
        if quality in quality_order:
            quality_order = quality_order[quality_order.index(quality):] + [
                q for q in quality_order if quality_order.index(q) < quality_order.index(quality)
            ]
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
            "u1": PT_U1,
        }
        headers = {"User-Agent": WEB_UA, "Referer": "https://xui.ptlogin2.qq.com/"}
        async with self.session.get(
            "https://xui.ptlogin2.qq.com/ssl/ptqrshow",
            params=params,
            headers=headers,
            timeout=self._timeout,
        ) as r:
            body = await r.read()
            status = r.status
            set_cookies = r.headers.getall("Set-Cookie", [])
        if status != 200 or not body:
            raise QQMusicError(f"QQ 音乐二维码生成失败: HTTP {status}")
        jar = _parse_cookies(set_cookies)
        qrsig = jar.get("qrsig") or ""
        if not qrsig:
            raise QQMusicError("QQ 音乐二维码缺少 qrsig")
        return qrsig, base64.b64encode(body).decode("ascii")

    async def qr_check(self, qrsig: str) -> Dict[str, Any]:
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
            "js_ver": "23111510",
            "js_type": "1",
            "login_sig": "",
            "pt_uistyle": "40",
            "aid": PT_AID,
            "daid": PT_DAID,
            "pt_3rd_aid": PT_3RD_AID,
        }
        headers = {
            "User-Agent": WEB_UA,
            "Referer": "https://xui.ptlogin2.qq.com/",
            "Cookie": f"qrsig={qrsig}",
        }
        async with self.session.get(
            "https://ssl.ptlogin2.qq.com/ptqrlogin",
            params=params,
            headers=headers,
            timeout=self._timeout,
        ) as r:
            text = await r.text()
        match = re.search(r"ptuiCB\('(\d+)','[^']*','([^']*)','[^']*','([^']*)'", text)
        if not match:
            return {"code": -1, "url": "", "message": text[:120]}
        return {"code": int(match.group(1)), "url": match.group(2), "message": match.group(3)}

    async def _get_follow(self, url: str, headers: Dict[str, str],
                          jar: Dict[str, str], max_hops: int = 5) -> Tuple[str, str, str]:
        current = url
        body_text = ""
        for _ in range(max_hops):
            req_headers = dict(headers)
            if jar:
                req_headers["Cookie"] = _cookie_header(jar)
            async with self.session.get(
                current, headers=req_headers, timeout=self._timeout, allow_redirects=False
            ) as r:
                body_text = await r.text()
                status = r.status
                location = r.headers.get("Location") or ""
                jar.update(_parse_cookies(r.headers.getall("Set-Cookie", [])))
            if 300 <= status < 400 and location:
                current = urllib_join(current, location)
                continue
            return current, body_text, status
        return current, body_text, 0

    async def exchange_credential(self, check_sig_url: str) -> Dict[str, Any]:
        jar: Dict[str, str] = {}
        headers = {
            "User-Agent": WEB_UA,
            "Referer": "https://xui.ptlogin2.qq.com/",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
        # ① 跟随 check_sig 跳转，收集 p_skey
        current = check_sig_url
        for _ in range(3):
            req_headers = dict(headers)
            if jar:
                req_headers["Cookie"] = _cookie_header(jar)
            async with self.session.get(
                current, headers=req_headers, timeout=self._timeout, allow_redirects=False
            ) as r:
                status = r.status
                location = r.headers.get("Location") or ""
                jar.update(_parse_cookies(r.headers.getall("Set-Cookie", [])))
            if 300 <= status < 400 and location:
                current = urllib_join(current, location)
                continue
            break
        p_skey = jar.get("p_skey") or ""
        if not p_skey:
            raise QQMusicError("QQ 音乐登录检查失败：缺少 p_skey")

        # ② authorize 换 code
        gtk = _hash33(p_skey, 5381)
        params = {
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
            "ui": f"{os.urandom(4).hex()}-{os.urandom(2).hex()}-4{os.urandom(2).hex()[:3]}-a{os.urandom(2).hex()[:3]}-{os.urandom(6).hex()}",
        }
        authorize_url = "https://graph.qq.com/oauth2.0/authorize"
        code = ""
        body_text = ""
        for hop in range(5):
            req_headers = {
                "User-Agent": WEB_UA,
                "Referer": "https://graph.qq.com/",
            }
            if hop == 0:
                req_headers["Origin"] = "https://graph.qq.com"
                req_headers["Content-Type"] = "application/x-www-form-urlencoded"
            if jar:
                req_headers["Cookie"] = _cookie_header(jar)
            async with self.session.request(
                "POST" if hop == 0 else "GET",
                authorize_url,
                params=None if hop == 0 else params,
                data=params if hop == 0 else None,
                headers=req_headers,
                timeout=self._timeout,
                allow_redirects=False,
            ) as r:
                body_text = await r.text()
                status = r.status
                location = r.headers.get("Location") or ""
                jar.update(_parse_cookies(r.headers.getall("Set-Cookie", [])))
            match = re.search(r"[?&]code=([^&\"'\s]+)", location) or re.search(r"[?&]code=([^&\"'\s]+)", body_text)
            if match:
                code = match.group(1)
                break
            if 300 <= status < 400 and location:
                authorize_url = urllib_join("https://graph.qq.com/", location)
                continue
            break
        if not code:
            raise QQMusicError(f"QQ 音乐授权未拿到 code: {body_text[:120]}")

        # ③ musicu 换 qm_keyst
        comm = {"ct": "24", "cv": "0", "uin": "0", "format": "json", "g_tk": "5381", "platform": "yqq"}
        data = await self._post_cgi(
            "QQConnectLogin.LoginServer",
            "QQLogin",
            {"code": code},
            platform="web",
            comm=comm,
        )
        if not isinstance(data, dict) or not data.get("musickey") or not data.get("musicid"):
            raise QQMusicError(f"QQ 音乐凭证交换失败: {str(data)[:120]}")
        cred = {
            "musicid": str(data.get("musicid")),
            "musickey": str(data.get("musickey")),
            "loginType": int(data.get("loginType") or 2),
            "nick": str(data.get("nick") or ""),
            "logo": str(data.get("logo") or ""),
            "refresh_key": str(data.get("refresh_key") or ""),
            "expiresAt": data.get("expiresAt") or 0,
        }
        self._save_credential(cred)
        return cred

    async def login_info(self) -> Dict[str, Any]:
        if not self.is_logged_in():
            return {}
        try:
            data = await self._post_cgi(
                "music.UserInfo.userInfoServer",
                "GetLoginUserInfo",
                {},
                platform="android",
            )
        except Exception:
            return {
                "musicid": self.credential.get("musicid"),
                "nick": self.credential.get("nick") or "",
                "logo": self.credential.get("logo") or "",
            }
        info = (data or {}).get("info") or data or {}
        return {
            "musicid": str(info.get("musicid") or self.credential.get("musicid") or ""),
            "nick": str(info.get("nick") or info.get("nickname") or self.credential.get("nick") or ""),
            "logo": str(info.get("logo") or info.get("headpic") or self.credential.get("logo") or ""),
            "vipType": info.get("vipType") or info.get("vip_type") or 0,
        }


def urllib_join(base: str, location: str) -> str:
    from urllib.parse import urljoin
    return urljoin(base, location)
