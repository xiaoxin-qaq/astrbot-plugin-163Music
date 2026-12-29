<div align="center">

# 🐱 猫猫播放器

**把想听的歌，交给一只会叼歌的猫娘。网易云 & 企鹅音乐双平台点歌。**

基于 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 的网易云音乐 / QQ 音乐（企鹅音乐）点歌、歌单下载与逐字歌词内嵌插件。

<p>
  <img alt="AstrBot" src="https://img.shields.io/badge/AstrBot-Plugin-ff69b4?style=flat-square">
  <img alt="Python" src="https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white">
  <img alt="API" src="https://img.shields.io/badge/API-builtin-00A1D6?style=flat-square">
  <a href="https://github.com/the-shop/mitnc?tab=License-1-ov-file">
    <img alt="License: MITNC-1.1" src="https://img.shields.io/badge/License-MITNC--1.1-red?style=flat-square">
  </a>
</p>

<p>
  点歌 · 双平台（网易云 / 企鹅音乐） · 歌单下载 · 多音质 · 逐字歌词 · 语音消息 · 自动清理
</p>

</div>

> **内置网易云协议直连（WEAPI / EAPI）**，默认不需要先部署 API 服务；QQ 音乐需部署 [xiaoxin-qaq/QQmusicapi](https://github.com/xiaoxin-qaq/QQmusicapi) 并配置 `qq_api_url`。  
> **ffmpeg 已内嵌**，首次使用无需手动安装。  
> `/163下载` 会把逐字歌词、翻译、封面和歌曲信息写进音频文件。

> **许可证提示**：本项目采用 [MIT + No Capture License (MITNC-1.1)](https://github.com/the-shop/mitnc?tab=License-1-ov-file)。
> 它属于 **source-available** 许可，并不是 OSI 认证的开源许可证；完整条款以根目录 [LICENSE](LICENSE) 为准。

---

## ✨ 功能亮点

| 🎵 **点歌** | 🎚️ **多音质** | 🧾 **信息卡** |
|:---:|:---:|:---:|
| `/点歌` / `/QQmusic`<br>选平台后搜歌曲或歌手 | 超清母带、杜比、无损、Hi-Res<br>按账号 VIP 自动降级 | 封面 + 歌名 + 歌手<br>专辑 + 时长 + 音质 |
| 📁 **文件 + 语音** | 📝 **逐字歌词内嵌** | 🧹 **自动收尾** |
| 音频文件 + WAV 语音<br>失败时补播放链接 | `/163下载` 写入增强型 LRC<br>网易云 / AMLL / QQ 音乐三来源 + 翻译 | 点歌 1:50、下载 100 秒<br>无操作自动清理中间消息 |
| 📚 **歌单下载** | 🔐 **扫码登录** | 🛡️ **LLM 隔离** |
| 个人歌单、歌单 ID、分享链接<br>关键词搜索都能下载 | 管理员 `/login` 扫码<br>Cookie 自动保存 | 插件交互全程阻断默认 LLM<br>不会误触发对话 |

---

## 🚀 快速开始

### 1. 安装插件

将本目录放入 AstrBot 的 `data/plugins/`，或通过插件管理安装，然后重启 AstrBot。

```text
插件目录：astrbot_plugin_163music
显示名称：猫猫播放器
```

### 2. 配置（可选）

在 WebUI 的插件配置中填写参数，或使用：

```yaml
use_internal: true          # 使用内置网易云协议直连，默认开启
quality: "jymaster"
qq_api_url: "http://127.0.0.1:3001"   # QQ 音乐 API（xiaoxin-qaq/QQmusicapi）
qq_quality: "lossless"
qq_cookie: ""
search_limit: 30
page_size: 10
max_fetch_songs: 1000
cookie: ""
```

`use_internal` 默认开启，直接使用插件内置的 WEAPI / EAPI 加解密，不需要部署 NeteaseCloudMusicApi。  
只有关闭它时才需要填写 `api_url`，作为备用接口地址。

QQ 音乐（企鹅音乐）需要部署 [xiaoxin-qaq/QQmusicapi](https://github.com/xiaoxin-qaq/QQmusicapi)，默认地址 `http://127.0.0.1:3001`：
```bash
qqmusic-api --host 0.0.0.0 --port 3001
```
`qq_cookie` 可填 `uin=123456; qm_keyst=Q_H_L_xxx`，留空则匿名请求。

`cookie` 推荐留空，扫码登录后会自动写入。

### 3. 扫码登录

歌单下载需要登录。管理员发送：

```text
/login
```

使用网易云音乐 APP 扫码，并在手机上确认登录即可。登录成功后 Cookie 会自动保存，重启后无需重复登录。

### 4. 依赖说明

`requirements.txt` 中的 Python 依赖由 AstrBot 自动安装：

```text
pycryptodome   # 网易云 WEAPI / EAPI 加解密与 NCM 解密
qrcode         # 本地生成登录二维码
mutagen        # MP3 / FLAC / M4A 封面写入
```

ffmpeg 已放在项目的 `ffmpeg/` 目录中；没有现成 ffmpeg 时，插件会按平台自动解压使用，
仍找不到时会自动从 PyPI 下载当前平台版本，无需手动安装。

---

## 🎮 命令

| 命令 | 说明 | 权限 |
|:---:|:---:|:---:|
| `/点歌 <关键词>` | 先选平台（1 网易云 / 2 企鹅音乐），再搜歌曲或歌手 | 所有人 |
| `/163music <关键词>` | 与 `/点歌` 相同的入口 | 所有人 |
| `/QQmusic <关键词>` | 直接用企鹅音乐（QQ 音乐）搜索歌曲 | 所有人 |
| `/163下载` | 查看并下载自己的歌单（需登录） | 所有人 |
| `/163下载 <歌单ID>` | 下载指定歌单 | 所有人 |
| `/163下载 <分享链接>` | 粘贴网易云歌单分享链接 | 所有人 |
| `/163下载 <关键词>` | 搜索歌手或歌曲后下载 | 所有人 |
| `p2` / `/p2` | 翻到第 2 页 | 所有人 |
| `1` / `1 2 3` | 选择歌曲；点歌一次一首，下载可多首 | 所有人 |
| `*` | 取消当前会话并清理消息 | 所有人 |
| `/163help` | 查看插件内置帮助 | 所有人 |
| `/login` | 扫码登录网易云账号 | 管理员 |
| `/logins` | 查看登录状态与 VIP 信息 | 管理员 |

> 💡 `/点歌` 会先选择平台：`1` 网易云音乐、`2` 企鹅音乐（QQ 音乐）；`/QQmusic` 直接走企鹅音乐。  
> 点歌回复多个数字时只取第一个；歌单下载需要先 `/login`。  
> 点歌和下载的中间提示都会在发送完成后自动撤回，尽量只留下歌曲文件与语音。

---

## 🎼 使用示例

```text
你  /点歌 Lemon
猫  要怎么去找呢？回复数字告诉喵：
    1. 搜歌曲
    2. 搜歌手
你  1
猫  「Lemon」的歌，本喵都叼回来啦
    1. Lemon - 米津玄師 [4:16]
    2. ……
你  1
猫  [封面信息卡]
    [Lemon - 米津玄師.mp3]
    [语音消息]
    （列表与中间提示已撤回，只留文件与语音）
```

歌曲信息卡 → 原始音频文件 → WAV 语音消息。  
文件发送失败时，补发语音并附上网易云播放链接。发送完成后统一撤回列表与中间提示。

歌单下载支持一次选择多首，文件内会写入逐字歌词、封面、歌名、歌手与专辑。  
下载固定使用标准音质；点歌会按配置的音质链尝试更高音质。

---

## 🎚️ 音质与 VIP

| 名称 | Key | 备注 |
|:---:|:---:|:---:|
| 超清母带 | `jymaster` | 默认音质，SVIP 可用 |
| 杜比全景声 | `dolby` | SVIP 可用 |
| 臻音全景声 | `vivid` | 高音质 |
| 沉浸环绕声 | `sky` | 高音质 |
| 高清环绕声 | `jyeffect` | 高音质 |
| Hi-Res | `hires` | 高解析度 |
| 无损 | `lossless` | 黑胶 VIP 推荐 |
| 极高 | `exhigh` | 约 320 kbps |
| 较高 | `higher` | 约 192 kbps |
| 标准 | `standard` | 约 128 kbps |

点歌会优先尝试配置的音质，再按从高到低自动降级。  
SVIP 可用全部音质；普通 VIP 会剔除母带与杜比；无 VIP 时回退到免费可用音质。

---

## ⚙️ 配置

| 配置项 | 类型 | 默认值 | 说明 |
|:---:|:---:|:---:|:---:|
| `use_internal` | bool | `true` | 使用内置网易云协议直连，无需外部 API |
| `api_url` | string | `http://127.0.0.1:3000` | 关闭内置直连后使用的备用 API 地址 |
| `quality` | string | `jymaster` | 点歌优先音质 |
| `qq_api_url` | string | `http://127.0.0.1:3001` | QQ 音乐 API 服务地址（xiaoxin-qaq/QQmusicapi） |
| `qq_quality` | string | `lossless` | QQ 音乐优先音质：`master` / `hires` / `lossless` / `high` / `standard` |
| `qq_cookie` | text | 空 | QQ 音乐登录凭证，如 `uin=123456; qm_keyst=Q_H_L_xxx` |
| `search_limit` | int | `30` | 搜索抓取数量，实际不低于 `page_size × 3` |
| `page_size` | int | `10` | 列表每页显示数量 |
| `max_fetch_songs` | int | `1000` | 歌单最大抓取数，上限 1000 |
| `cookie` | text | 空 | 网易云 Cookie，推荐 `/login` 自动获取 |

---

## 📝 逐字歌词内嵌

歌词内嵌仅用于 `/163下载`，三个来源按顺序尝试：

1. **网易云 YRC**：优先读取网易云逐字歌词，转换为增强型 LRC。
2. **AMLL TTML**：YRC 缺失或不完整时，从 AMLL TTML 数据库补逐字歌词。
3. **QQ 音乐 QRC**：前两个来源都不完整时，自动搜索并匹配 QQ 音乐，解密 QRC 逐字歌词。

判断是否完整时，会检查逐字标记、歌词行数，以及最后一个歌词时间是否覆盖到歌曲时长的 60% 以上。

QQ 音乐搜索优先使用移动端接口，失败时依次回退桌面端与旧版搜索接口；匹配时综合标题、歌手、专辑和时长，艺人明显不匹配的结果会被拒绝。

最终写入的歌词格式为增强型 LRC：

```text
[00:12.58]<00:12.58>难<00:12.83>以<00:13.13>忘<00:13.50>记  Hard to forget
```

- 翻译按时间轴并入，逐字原歌词与翻译一起内嵌。
- MP3 使用标准 ID3v2 `USLT` 帧；FLAC / M4A 写入对应容器的歌词标签。
- 保留封面、歌名、歌手、专辑等标签；精简 ffmpeg 缺少 `mjpeg` 时用 mutagen 补封面。
- 下载结果如果是 NCM 加密文件，会自动解密成 MP3 / FLAC。
- 接口没有歌词时，文件仍会正常下载。
- `/点歌` 不会改写音频歌词。

<details>
<summary><b>歌词来源与实现细节</b></summary>

- 网易云协议加解密参考 [bi-software/b-music](https://github.com/bi-software/b-music)。
- QQ 音乐 QRC 解密参考 [Lyricify-Lyrics-Helper](https://github.com/WXRIW/Lyricify-Lyrics-Helper)，保留腾讯历史版本的特殊 DES S-box。
- AMLL TTML 来自 [amll-dev/amll-ttml-db](https://github.com/amll-dev/amll-ttml-db)。
- 长歌词在完整 ffmpeg 下通过 `ffmetadata` 文件传入；精简 ffmpeg 不支持时自动降级。

</details>

---

## 🧹 会话清理与撤回

中间消息会自动清理，歌曲文件不会被误删。

| 会话类型 | 无操作超时 | 收尾行为 |
|:---:|:---:|:---:|
| 点歌 | 1 分 50 秒 | 撤回列表与中间提示，发送超时提示 |
| 歌单下载 | 100 秒 | 撤回歌曲列表、数字选择提示和所有中间提示，只保留歌曲文件（不再发超时提示） |
| 手动取消 `*` | 立即 | 撤回列表、数字选择提示和中间消息，仅保留歌曲文件 |

批量下载时，每首歌的提示会先保留，整批下载完再统一撤回。  
为保证在 QQ 撤回时限内，单条提示超过 100 秒会提前撤回。  
临时文件保存在插件数据目录的 `temp` 文件夹（`data/astrbot_plugin_163music/temp`），超过 1 小时自动删除。

---

## 🗣️ 语音与文件发送

点歌在 ffmpeg 可用时会发送 WAV 语音，转换参数：

```bash
-ac 1 -ar 24000 -acodec pcm_s16le -af loudnorm=I=-16:TP=-1.5:LRA=11
```

- 单声道、24 kHz，适配 QQ 语音。
- 完整 ffmpeg 会使用 `loudnorm` 做响度归一化；精简内嵌版缺少该滤镜时自动去掉再转。
- 文件发送失败时附上播放链接。

```text
https://music.163.com/song?id=<歌曲ID>
```

歌单下载只发送音频文件，不额外发送语音。

---

## 🔐 扫码登录

1. 管理员发送 `/login`。
2. 使用网易云 APP 扫描二维码。
3. 在手机上点击确认登录。
4. Cookie 自动保存，重启后无需重复登录。

登录成功后，`/logins` 可查看昵称、VIP 类型和登录状态。

> 🔐 Cookie 保存在插件数据目录的 `netease_login.json`，包含账号凭据，请勿提交到公开仓库。

> 内置扫码登录走网易云直连，个别网络可能触发网易云风控。如果遇到 `-462` 等限制，可关闭 `use_internal`，改用自建 API 服务登录。

---

## 🛠️ 常见问题

| 现象 | 可能原因 | 处理方式 |
|:---:|:---:|:---:|
| 搜索无结果 / 连接失败 | 网络无法访问网易云，或内置直连被风控 | 稍后重试；关闭 `use_internal` 后改用自建 API |
| 点歌没有语音 | ffmpeg 无法运行 | 查看日志里的 ffmpeg 路径；`ffmpeg/` 内嵌版本会自动解压 |
| 音质偏低 | Cookie 失效或非会员 | 使用 `/login` 重新登录 |
| 二维码不生成 | 网易云风控或网络异常 | 稍后重试；关闭 `use_internal` 后用 API 服务登录 |
| 下载没有逐字歌词 | 前三个歌词来源都没有逐字歌词 | 文件仍会下载；可检查网络或稍后重试 |
| 选歌后提示无法获取歌曲详情 | 未登录 / 歌曲下架 / 内置接口被风控 | 用 `/login` 登录；或关闭 `use_internal` 检查备用 API |
| 会话突然结束 | 触发超时清理 | 重新发送命令即可 |
| 临时文件堆积 | 清理任务异常 | 检查 `data/astrbot_plugin_163music/temp` |
| 机器人不回复 LLM | 插件主动阻断 | 预期行为 |

---

## 📁 项目结构

```text
astrbot_plugin_163music/
├── main.py                  # 插件主程序
├── netease_crypto.py        # 网易云 WEAPI / EAPI / NCM 解密
├── qqmusic_lyrics.py        # QQ 音乐搜索与 QRC 解密
├── ffmpeg/                  # 五平台精简 ffmpeg 与许可证
├── LICENSES/                # 第三方许可证
├── LICENSE                  # MITNC-1.1 许可证
├── THIRD_PARTY_NOTICES.md   # 第三方组件说明
├── metadata.yaml            # 插件元数据
├── _conf_schema.json        # WebUI 配置定义
├── requirements.txt         # Python 依赖
├── README.md                # 使用说明
├── CHANGELOG.md             # 更新日志
└── netease_login.json       # 运行时 Cookie，请勿提交
```

| 项目 | 内容 |
|:---:|:---:|
| 插件名 | `astrbot_plugin_163music` |
| 显示名 | 网易云音乐点歌插件 |
| 作者 | [xiaoxin](https://github.com/xiaoxin-qaq) |
| 许可证 | MITNC-1.1（source-available） |

---

## 🙏 致谢

感谢这些项目让插件变得更好：

- [AstrBot](https://github.com/AstrBotDevs/AstrBot)
- [bi-software/b-music](https://github.com/bi-software/b-music)
- [WXRIW/Lyricify-Lyrics-Helper](https://github.com/WXRIW/Lyricify-Lyrics-Helper)
- [acoustid/ffmpeg-build](https://github.com/acoustid/ffmpeg-build)
- [AMLL TTML DB](https://github.com/amll-dev/amll-ttml-db)
- [NeteaseCloudMusicApiEnhanced](https://github.com/neteasecloudmusicapienhanced/api-enhanced)
- [Binaryify / NeteaseCloudMusicApi](https://github.com/Binaryify/NeteaseCloudMusicApi)
- [FFmpeg](https://ffmpeg.org/)

---

## 📄 许可证

本项目采用 **[MIT + No Capture License (MITNC-1.1)](https://github.com/the-shop/mitnc?tab=License-1-ov-file)**。

- SPDX-License-Identifier：`LicenseRef-MITNC-1.1`
- 这是 **source-available** 许可，不是 OSI 认证的开源许可证。
- `NC` 指 **No Capture（不捕获）**，不是 Creative Commons NonCommercial。
- 完整条款、版权声明和限制以根目录 [LICENSE](LICENSE) 为准。
- 内嵌 FFmpeg 二进制采用 LGPL 许可，详见 `ffmpeg/COPYING.LGPLv2.1` 与 `ffmpeg/COPYING.LGPLv3`。
- 其他第三方组件保留各自原有许可，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) 与 `LICENSES/`。

音乐版权归网易云音乐、QQ 音乐及相应版权方所有，请勿用于商业用途。
