"""相册：浏览本次会话拍下的照片。

只索引本服务拍的照片，不扫卡。理由是实测扫卡很慢——104 目录 803 张要 18.8s，
103 目录 1427 张要 34.3s，而且扫的时候相机被独占，会打断预览与延时任务。
本服务每拍一张都知道路径，直接记下来就够了。

取图三档（实测速度，见 docs/hardware-findings.md 3.11）：
  缩略图    160x120     12 ms
  全尺寸预览 6000x4000  JPEG 0.15s / NEF 0.05s
  原图      3.4MB/23MB  0.15s / 1.05s

NEF 不下整个 23MB：文件头部内嵌了一张 6000x4000 的 JPEG 预览，
用 file_read 定点读一段就能抽出来，0.05s。
"""
from __future__ import annotations

import io
import logging
import threading
from dataclasses import dataclass, field
from typing import Any

import gphoto2 as gp

from .camera import CameraWorker

log = logging.getLogger(__name__)

# NEF 内嵌预览的扫描窗口。实测三张 D7200 的 NEF 里 6000x4000 预览都在
# offset 403456 附近，读 393216 起的 1MB 足够覆盖，且只花 0.05s。
NEF_PREVIEW_OFFSET = 393216
NEF_PREVIEW_WINDOW = 1024 * 1024

RAW_EXT = (".NEF", ".NRW", ".CR2", ".CR3", ".ARW", ".RAF", ".ORF", ".DNG")

# RAW+JPEG 时用来推算 RAW 兄弟文件名的扩展名。本项目按需求只面向 Nikon
# D 系列，换品牌需要改这里（佳能 .CR3 / 索尼 .ARW）。
RAW_SIBLING_EXT = ".NEF"

# 相册最多记多少张。延时跑几小时可能上千张，缩略图缓存要有上限
MAX_ENTRIES = 2000
MAX_THUMB_CACHE = 300


@dataclass
class Photo:
    """一张照片。同一次快门的 RAW+JPEG 合成一条。"""
    seq: int
    at: str
    folder: str
    names: list[str] = field(default_factory=list)   # 同次快门的所有文件
    size: int | None = None
    source: str = "manual"                            # manual | timelapse

    @property
    def key(self) -> str:
        return f"{self.folder}/{self.names[0]}"

    def pick(self, prefer_raw: bool = False) -> str:
        """挑一个文件用于取图。默认优先 JPEG——它取全尺寸更省事。"""
        raws = [n for n in self.names if n.upper().endswith(RAW_EXT)]
        jpgs = [n for n in self.names if not n.upper().endswith(RAW_EXT)]
        if prefer_raw:
            return (raws or jpgs)[0]
        return (jpgs or raws)[0]

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "at": self.at,
            "key": self.key,
            "folder": self.folder,
            "names": self.names,
            "size": self.size,
            "source": self.source,
            "has_raw": any(n.upper().endswith(RAW_EXT) for n in self.names),
        }


def _is_same_shot(a: str, b: str) -> bool:
    """DSC_4146.NEF 与 DSC_4146.JPG 是同一次快门。"""
    return a.rsplit(".", 1)[0] == b.rsplit(".", 1)[0]


class Gallery:
    """本次会话拍摄的照片索引 + 缩略图缓存。"""

    def __init__(self, worker: CameraWorker) -> None:
        self._worker = worker
        self._lock = threading.Lock()
        self._photos: list[Photo] = []
        self._thumbs: dict[str, bytes] = {}
        self._seq = 0

    # ---------- 索引 ----------

    def add(self, folder: str, name: str, at: str, *,
            source: str = "manual", thumb: bytes | None = None,
            raw_pair: bool = False) -> Photo:
        """登记一张新照片。

        raw_pair=True 表示这是 RAW+JPEG 中的 JPG，卡上还有个同名 RAW。
        capture() 不会告诉我们那个 RAW 的文件名，但它必然是同名换扩展名。
        """
        with self._lock:
            # 同次快门的另一个格式：合进上一条
            for p in reversed(self._photos[-4:]):
                if p.folder == folder and _is_same_shot(p.names[0], name):
                    if name not in p.names:
                        p.names.append(name)
                    return p

            self._seq += 1
            names = [name]
            if raw_pair and not name.upper().endswith(RAW_EXT):
                names.append(name.rsplit(".", 1)[0] + RAW_SIBLING_EXT)
            photo = Photo(seq=self._seq, at=at, folder=folder,
                          names=names, source=source)
            self._photos.append(photo)
            if len(self._photos) > MAX_ENTRIES:
                dropped = self._photos[:-MAX_ENTRIES]
                del self._photos[:-MAX_ENTRIES]
                for d in dropped:
                    self._thumbs.pop(d.key, None)
            if thumb:
                self._cache_thumb(photo.key, thumb)
            return photo

    def list(self, limit: int = 60, offset: int = 0) -> dict[str, Any]:
        with self._lock:
            total = len(self._photos)
            # 最新的在前
            items = list(reversed(self._photos))[offset:offset + limit]
            return {
                "total": total,
                "offset": offset,
                "limit": limit,
                "photos": [p.to_dict() for p in items],
            }

    def get(self, seq: int) -> Photo | None:
        with self._lock:
            for p in self._photos:
                if p.seq == seq:
                    return p
        return None

    # ---------- 取图 ----------

    def _cache_thumb(self, key: str, data: bytes) -> None:
        self._thumbs[key] = data
        if len(self._thumbs) > MAX_THUMB_CACHE:
            for k in list(self._thumbs)[:len(self._thumbs) - MAX_THUMB_CACHE]:
                del self._thumbs[k]

    def thumbnail(self, photo: Photo) -> bytes:
        with self._lock:
            hit = self._thumbs.get(photo.key)
        if hit:
            return hit

        name = photo.pick()

        def job(cam: gp.Camera) -> bytes:
            cf = cam.file_get(photo.folder, name, gp.GP_FILE_TYPE_PREVIEW)
            data = bytes(cf.get_data_and_size())    # CameraFile 必须存活到拷贝完
            del cf
            return data

        data = self._worker.submit(job, timeout=30.0)
        with self._lock:
            self._cache_thumb(photo.key, data)
        return data

    def preview(self, photo: Photo) -> tuple[bytes, str]:
        """全尺寸预览。返回 (数据, 说明来源)。

        JPEG 直接取原图（3.4MB / 0.15s）；只有 RAW 的才去抽内嵌预览。
        """
        name = photo.pick()
        if not name.upper().endswith(RAW_EXT):
            return self._full(photo.folder, name), "jpeg-original"

        try:
            return self._raw_embedded(photo.folder, name), "raw-embedded"
        except (gp.GPhoto2Error, ValueError) as e:
            # 内嵌预览的偏移是按 D7200 实测定的，换机身/换设置可能不在窗口内。
            # 退回缩略图，别为了看一眼去拉 23MB。
            log.warning("抽取 %s 内嵌预览失败(%s)，退回缩略图", name, e)
            return self.thumbnail(photo), "thumbnail-fallback"

    def _full(self, folder: str, name: str) -> bytes:
        def job(cam: gp.Camera) -> bytes:
            cf = cam.file_get(folder, name, gp.GP_FILE_TYPE_NORMAL)
            data = bytes(cf.get_data_and_size())
            del cf
            return data

        return self._worker.submit(job, timeout=120.0)

    def _raw_embedded(self, folder: str, name: str) -> bytes:
        """只读 RAW 头部一段，抽出里面那张全尺寸 JPEG。"""
        def job(cam: gp.Camera) -> bytes:
            buf = bytearray(NEF_PREVIEW_WINDOW)
            cam.file_read(folder, name, gp.GP_FILE_TYPE_NORMAL,
                          NEF_PREVIEW_OFFSET, memoryview(buf))
            return bytes(buf)

        chunk = self._worker.submit(job, timeout=60.0)
        return _largest_jpeg(chunk)

    def original(self, photo: Photo, *, prefer_raw: bool = False
                 ) -> tuple[bytes, str]:
        name = photo.pick(prefer_raw=prefer_raw)
        return self._full(photo.folder, name), name


def _largest_jpeg(chunk: bytes) -> bytes:
    """从一段字节里找出最大的那张完整 JPEG。"""
    best = b""
    pos = 0
    while True:
        s = chunk.find(b"\xff\xd8\xff", pos)
        if s < 0:
            break
        e = chunk.find(b"\xff\xd9", s)
        if e < 0:
            break
        cand = chunk[s:e + 2]
        if len(cand) > len(best):
            best = cand
        pos = e + 2
    if not best:
        raise ValueError("该窗口内没有完整的内嵌 JPEG")
    return best
