# 第三方组件与许可

本项目原创代码采用 **MIT + No Capture License (MITNC-1.1)**，详见根目录 [LICENSE](LICENSE)。
下列组件、参考实现和 Python 依赖保留各自原有许可，不因本项目许可证变更而改变。

| 组件 | 用途 | 许可 / 来源 |
|---|---|---|
| FFmpeg 8.1.2 audio-encode | 内嵌音频解码、转码、标签处理 | LGPL，来自 [acoustid/ffmpeg-build](https://github.com/acoustid/ffmpeg-build)；许可证见 `ffmpeg/COPYING.LGPLv2.1`、`ffmpeg/COPYING.LGPLv3` |
| Lyricify-Lyrics-Helper | QQ 音乐 QRC 解密参考 | Apache-2.0，Copyright 2023 XY Wang, WXRIW；许可证见 `LICENSES/Lyricify-Lyrics-Helper-Apache-2.0.txt` |
| TLittlePrince/qrcDecrypt | QRC 魔改 DES 的 Python 实现参考 | 源仓库未附单独许可证，仅作算法参考 |
| bi-software/b-music | 网易云 WEAPI / EAPI / NCM 加解密参考 | 以原项目许可为准 |
| AMLL TTML DB | 运行时获取逐字歌词 | 以原项目许可为准 |
| pycryptodome | 网易云接口与 NCM 解密 | 各自许可证，见 PyPI 发行包 |
| qrcode | 本地生成登录二维码 | 各自许可证，见 PyPI 发行包 |
| mutagen | MP3 / FLAC / M4A 封面写入 | 各自许可证，见 PyPI 发行包 |
| AstrBot | 插件框架 | 以原项目许可为准 |

如果你再分发本项目，请保留根目录 `LICENSE`、`LICENSES/` 与 `ffmpeg/` 中的许可证和版权声明。
