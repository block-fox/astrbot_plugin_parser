from msgspec import Struct

WEB_BASE_URL = "https://www.bilibili.com"
VIDEO_BASE_URL = f"{WEB_BASE_URL}/video"


class Upper(Struct):
    mid: int
    """用户 ID"""
    name: str
    """作者"""
    face: str
    """头像"""
