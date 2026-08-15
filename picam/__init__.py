"""PiCamControl：树莓派上的 gphoto2 相机 Web 遥控。

分层：`camera` 是唯一摸相机的线程，`ops`/`capture`/`gallery` 通过它排队下发操作，
`app` 只做 HTTP 与坐标换算。任何地方都不要直接调 `gp.Camera`——
libgphoto2 的 handle 不是线程安全的。
"""

__version__ = "1.0.0"
