"""Draw the command reference in one mobile-readable PNG."""

from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


def render_help(
    font_path: Path, prefix: str, search_platforms: tuple[str, ...], login_platforms: tuple[str, ...],
) -> bytes:
    width, margin = 1180, 40
    ink, muted, blue = "#112D47", "#465E76", "#0868B7"
    fonts = {size: ImageFont.truetype(str(font_path), size) for size in (28, 32, 34, 40, 66)}

    def wrap(text: str, size: int, limit: int) -> list[str]:
        result = []
        for line in text.splitlines():
            current = ""
            for char in line:
                if current and fonts[size].getlength(current + char) > limit:
                    result.append(current.rstrip())
                    current = ""
                current += char
            result.append(current.strip())
        return result

    def platforms(names: tuple[str, ...]) -> str:
        return "、".join(names) if names else "当前未启用相关平台"

    # A row has a command, its alias and its explanation. Full-width rows
    # contain the usage example or the platforms available in this instance.
    sections = [
        ("查找与解析", blue, [
            ("找片 关键词", "", "跨平台搜索，回复编号选择结果。"),
            ("〈平台名〉找片 关键词", "", f"限定平台搜索，例如 {prefix}B站找片 日出。"),
            ("找番 关键词", "番剧搜索", "搜索 B 站番剧或影视，回复编号选片。"),
            ("", "", "可搜索平台    " + platforms(search_platforms)),
        ]),
        ("B 站下载", "#007E78", [
            ("bilidown", "下载b站", "逐步引导下载，也可一次填完参数。"),
            ("", "", f"{prefix}bilidown  ID 或链接  [清晰度]  [弹幕]  [集数或分 P]\n"
             f"示例    {prefix}bilidown ss26801 1080P 是 2    （第 2 集，压制弹幕）\n"
             "支持 AV、BV、ep、ss、md 号及链接。填「默认」可跳过一项。\n"
             "默认 720P、无弹幕。未指定集数或分 P 时，从第一集或 P1 开始。"),
            ("确认下载", "", "核对画质和大小后直接回复以下载。"),
            ("取消下载", "", "退出引导或取消待确认的下载。"),
            ("下载进度", "", "查看下载、压制、上传和发送进度。"),
            ("暂停下载", "", "暂停自己正在下载的番剧。"),
            ("继续下载", "", "恢复已暂停的番剧下载。"),
            ("", "", "引用解析聊天记录回复 1 选画质，2 选弹幕版，番剧还可回复 3 选集。"),
        ]),
        ("群管理与登录", "#6353B6", [
            ("开启解析", "开启本群解析", "开启本群解析。仅限群主、群管理员\n和机器人管理员。"),
            ("关闭解析", "关闭本群解析", "关闭本群解析。与开启解析权限相同。"),
            ("扫码登录 平台名", "", "机器人管理员扫码登录指定平台。"),
            ("", "", "可登录平台    " + platforms(login_platforms)),
        ]),
    ]
    cards = []
    for title, accent, rows in sections:
        y = 94
        layout = []
        for command, alias, description in rows:
            plain_reply = command in {"确认下载", "取消下载"}
            lead = "" if plain_reply else prefix
            left = wrap(lead + command, 34, 422) if command else []
            extra = wrap(lead + alias, 28, 422) if alias else []
            right = wrap(description, 32 if command else 28, 595 if command else 1016)
            row_height = max(len(left) * 48 + len(extra) * 40, len(right) * (45 if command else 42)) + 36
            layout.append((y, row_height, left, extra, right))
            y += row_height
        cards.append((title, accent, layout, y + 12))

    header = wrap(f"{prefix}parserhelp    或    {prefix}解析帮助    查看此图", 32, 830)
    top = 160 + 46 * len(header)
    height = top + sum(h + 26 for _, _, _, h in cards) + 16
    image = Image.new("RGB", (width, height), "#EDF3F8")
    draw = ImageDraw.Draw(image)

    def text(x: int, y: int, value: str, size: int, color: str, bold: bool = False):
        draw.text((x, y), value, font=fonts[size], fill=color, anchor="lm", stroke_width=int(bold))

    draw.rectangle((0, 0, width, top + 60), fill=ink)
    text(72, 83, "万能解析", 66, "white", True)
    text(370, 92, "指令帮助", 40, "#77E3D3")
    for i, line in enumerate(header):
        text(75, 153 + 46 * i, line, 32, "#DBEAF8")
    draw.rounded_rectangle((934, 45, 1074, 141), 20, outline="#4482AB", width=5)
    draw.rounded_rectangle((957, 67, 1097, 163), 20, fill="#76E4D1")
    draw.polygon(((1011, 91), (1011, 140), (1053, 116)), fill=ink)
    draw.line((1094, 44, 1109, 29), fill="#76E4D1", width=6)
    draw.line((1110, 59, 1132, 54), fill="#76E4D1", width=6)

    for title, accent, layout, h in cards:
        draw.rounded_rectangle((margin, top, width - margin, top + h), radius=28, fill="white")
        draw.rounded_rectangle((78, top + 34, 88, top + 73), radius=5, fill=accent)
        text(108, top + 51, title, 40, accent, True)
        for y, row_height, left, extra, right in layout:
            row_top = top + y
            if not left:
                draw.rounded_rectangle((63, row_top, width - 63, row_top + row_height - 4), 14, fill="#F1F6FA")
                for i, line in enumerate(right):
                    text(83, row_top + 35 + 42 * i, line, 28, muted)
                continue
            draw.line((80, row_top, width - 80, row_top), fill="#DFE8F0", width=2)
            pos = row_top + (row_height - len(left) * 48 - len(extra) * 40) // 2 + 23
            for line in left:
                text(80, pos, line, 34, ink, True)
                pos += 48
            for line in extra:
                text(80, pos - 4, line, 28, muted)
                pos += 40
            pos = row_top + (row_height - len(right) * 45) // 2 + 22
            for line in right:
                text(510, pos, line, 32, muted)
                pos += 45
        top += h + 26

    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()
