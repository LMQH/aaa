"""图片的无依赖解析：尺寸与一行文本标签。

放在包顶层是因为 `cli`（终端显示）与 `tools`（read_file 读图）都要用，
而两者不得互相 import。
"""

import struct
from pathlib import Path
from typing import Optional

IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})


def dimensions(data: bytes) -> Optional[tuple]:
    """PNG / GIF / JPEG 的宽高；解析不了返回 None。"""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        width, height = struct.unpack(">II", data[16:24])
        return int(width), int(height)
    if data[:6] in (b"GIF87a", b"GIF89a"):
        width, height = struct.unpack("<HH", data[6:10])
        return int(width), int(height)
    if data[:2] == b"\xff\xd8":
        index = 2
        while index + 9 < len(data):
            if data[index] != 0xFF:
                index += 1
                continue
            marker = data[index + 1]
            if marker in (0xC0, 0xC1, 0xC2):
                height, width = struct.unpack(">HH", data[index + 5:index + 9])
                return int(width), int(height)
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                index += 2
                continue
            length = struct.unpack(">H", data[index + 2:index + 4])[0]
            index += 2 + length
    return None


def label(path: Path, data: bytes) -> str:
    """文本降级标签：`[图片] 名称 800x600 123KB`。"""
    size = f"{max(1, round(len(data) / 1024))}KB"
    dim = dimensions(data)
    shape = f" {dim[0]}x{dim[1]}" if dim else ""
    return f"[图片] {path.name}{shape} {size}"


def describe(path: Path, data: bytes) -> str:
    """给模型的图片元数据行：MIME、字节、尺寸。"""
    from mimetypes import guess_type

    mime = guess_type(path.name)[0] or "application/octet-stream"
    dim = dimensions(data)
    shape = f"{dim[0]}x{dim[1]}" if dim else "尺寸未知"
    return f"{path.name}：{mime}，{shape}，{max(1, round(len(data) / 1024))} KB"
