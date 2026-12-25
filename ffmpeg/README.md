# 内嵌 FFmpeg

本目录包含 **FFmpeg 8.1.2 audio-encode** 精简构建，仅用于音频解码、转码、标签与封面处理。
这些二进制来自开源项目 [acoustid/ffmpeg-build](https://github.com/acoustid/ffmpeg-build)
的 `v8.1.2-1` 发行版（`audio-encode` 变体），采用 LGPL 许可，不包含 GPL 组件。

| 文件 | 平台 |
|---|---|
| `win_amd64.exe.xz` | Windows x86_64 |
| `manylinux_2_28_x86_64.xz` | Linux x86_64 |
| `manylinux_2_28_aarch64.xz` | Linux arm64 |
| `macosx_12_0_arm64.xz` | macOS arm64 |
| `macosx_10_13_x86_64.xz` | macOS x86_64 |

插件会在没有现成 ffmpeg（环境变量、系统 PATH、imageio-ffmpeg）时，
按当前平台选取对应文件，解压到插件数据目录后使用；
如果当前平台不在上表中，会尝试从 PyPI 自动下载 imageio-ffmpeg 轮子。
精简构建没有 `loudnorm` 滤镜和 `ffmetadata` 支持，插件会自动降级；
封面由 Python 的 `mutagen` 补写。

FFmpeg 源代码：<https://ffmpeg.org/download.html>  
构建脚本与发行版：<https://github.com/acoustid/ffmpeg-build>  
许可证全文见同目录的 `COPYING.LGPLv2.1` 与 `COPYING.LGPLv3`。
