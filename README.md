
<div align="center">

![:name](https://count.getloli.com/@astrbot_plugin_parser?name=astrbot_plugin_parser&theme=minecraft&padding=6&offset=0&align=top&scale=1&pixelated=1&darkmode=auto)

# astrbot_plugin_parser

_✨ 万能解析 ✨_

[![License](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)](https://www.gnu.org/licenses/agpl-3.0.html)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-blue.svg)](https://www.python.org/)
[![AstrBot](https://img.shields.io/badge/AstrBot-4.29.4%2B-orange.svg)](https://github.com/Soulter/AstrBot)

</div>

## 📖 介绍

万能解析器致力于解析各大媒体平台的链接，这是插件当前版本内置解析器的适配矩阵：

| 平台 | 视频 | 图文 | 搜索 | 登录 | 备注 |
| --- | :---: | :---: | :---: | :---: | --- |
| B站 | ✅ | ✅ | ✅ | ✅ | 支持指定分 P、番剧选集和按需压制弹幕 |
| 抖音 | ✅ | ✅ | ✅ | ✅ | 登录时不一定可用；直播仅展示房间信息 |
| 快手 | ✅ | ✅ | ❌ | ❌ |  |
| 小红书 | ✅ | ✅ | ❌ | ✅ | 登录后可消除水印 |
| 小黑盒 | ✅ | ✅ | ❌ | ✅ |  |
| 微博 | ✅ | ✅ | ❌ | ✅ |  |
| 知乎 | ✅ | ✅ | ❌ | ✅ | 登录时不一定可用 |
| QQ空间 | ✅ | ✅ | ❌ | ❌ | 通过 OneBot 获取 Cookie |
| 微信视频号 | ✅ | ❌ | ❌ | ✅ | 短链需腾讯元宝登录态 |
| 微信公众号 | ❌ | ✅ | ❌ | ❌ |  |
| 腾讯频道 | ✅ | ✅ | ❌ | ❌ | 支持公开帖子直链和 QQ 分享卡片 |
| Linux DO | ❌ | ✅ | ❌ | ❌ | 部分主题需要登录 Cookie |
| TapTap | ✅ | ✅ | ❌ | ❌ | 社区动态 |
| 贴吧 | ✅ | ✅ | ❌ | ✅ | 仅解析首帖 |
| 番茄小说 | ❌ | ❌ | ❌ | ❌ | 仅展示作品信息和封面 |
| V2EX | ❌ | ✅ | ❌ | ❌ | 仅主帖 |
| 虎扑 | ✅ | ✅ | ❌ | ❌ | 仅主帖 |
| 博客园 | ❌ | ✅ | ❌ | ❌ |  |
| 今日头条 | ✅ | ✅ | ❌ | ❌ |  |
| 米游社 | ✅ | ✅ | ❌ | ❌ | 公开帖子 |
| 微视 | ✅ | ❌ | ❌ | ❌ | 公开视频分享链接 |
| 豆瓣 | ❌ | ❌ | ❌ | ❌ | 电影、图书条目预览 |
| Acfun | ✅ | ✅ | ✅ | ❌ |  |
| CPP | ❌ | ✅ | ❌ | ❌ | 未登录的展品仅返回封面 |
| Pixiv | ❌ | ✅ | ❌ | ❌ | R18 内容已被限制 |
| NGA | ❌ | ✅ | ❌ | ❌ | 登录可见内容需要 Cookie |
| Steam | ✅ | ✅ | ❌ | ❌ | 商店页 |
| CSDN | ❌ | ✅ | ❌ | ❌ |  |
| GitHub | ❌ | ❌ | ❌ | ❌ | 仅预览公开仓库主页 |
| Gitee | ❌ | ❌ | ❌ | ❌ | 公开仓库和 Issue 预览 |
| GitLab | ❌ | ❌ | ❌ | ❌ | GitLab.com 公开项目和 Issue 预览 |
| Tiktok | ✅ | ✅ | ❌ | ❌ | 海外抖音 |
| Instagram | ✅ | ✅ | ❌ | ❌ |  |
| X | ✅ | ✅ | ❌ | ❌ | 前身名为 Twitter |
| YouTube | ✅ | ❌ | ❌ | ❌ |  |
| Metube | ✅ | ❌ | ❌ | ❌ | 需独立服务；启用后接管YouTube视频路由 |

本插件目标：凡是链接皆可解析！尽请期待更新（如果可以,请提交PR）

已有配置的实例可在插件设置的「解析器」列表中添加新平台。登录列表示扫码登录能力。

---

## 🎨 效果图

B 站视频和番剧使用 Pillow 生成高清 PNG。卡片展示当前分 P 或剧集的弹幕选段，普通视频还展示同一 UP 主的其他投稿。评论图片按原比例排版，过长的卡片自动分页。QQ 聊天记录里的解析文本按内容分段，过长的简介或评论会提示前往原视频查看。

通用媒体卡片使用 Pillow 渲染，效果图如下

<div align="center">

<img src="https://raw.githubusercontent.com/fllesser/nonebot-plugin-parser/refs/heads/resources/resources/renderdamine/video.png" width="160" />
<img src="https://raw.githubusercontent.com/fllesser/nonebot-plugin-parser/refs/heads/resources/resources/renderdamine/9_pic.png" width="160" />
<img src="https://raw.githubusercontent.com/fllesser/nonebot-plugin-parser/refs/heads/resources/resources/renderdamine/4_pic.png" width="160" />
<img src="https://raw.githubusercontent.com/fllesser/nonebot-plugin-parser/refs/heads/resources/resources/renderdamine/repost_video.png" width="160" />
<img src="https://raw.githubusercontent.com/fllesser/nonebot-plugin-parser/refs/heads/resources/resources/renderdamine/repost_2_pic.png" width="160" />

</div>

---

## 💿 安装

直接在astrbot的插件市场搜索`万能解析`，点击安装，等待完成即可

## ⚙️ 配置

首次初始化默认启用 B 站、抖音、快手、小红书、小黑盒、微博、知乎、微信公众号和 GitHub。其他平台可在 AstrBot 插件设置的「解析器」列表中按需启用，保存后重新加载插件。

OneBot 客户端与 AstrBot 分开部署时，在「发送配置」的「OneBot 媒体下载地址」中填写客户端能访问的 AstrBot 面板根地址，例如 `https://astrbot.example.com`。客户端会通过 AstrBot 生成的临时链接下载视频和文件。在「发送配置」中开启「全部解析结果合并转发」后，OneBot 会把各平台的解析内容发成一条聊天记录。视频和文件各占一个节点。客户端拒绝媒体节点时尝试把可合并的内容打包，再单独发送相关媒体。

协议端支持 `upload_file_stream` 时，可在「发送配置」打开「优先上传视频到 OneBot 协议端本地」。插件通过现有 OneBot 连接分块上传，核对大小和 SHA-256 后使用协议端的本地路径发送。独立视频和合并转发中的视频均可使用。SnowLuma 临时文件保留 5 分钟，插件在前 3 分钟内可复用同一账号已上传的相同文件。上传失败时自动回退到原发送方式，分机部署请保留「OneBot 媒体下载地址」。关闭开关即可恢复原发送方式。

QQ OneBot 的 B 站聊天记录包含解析卡片和可复制文本。普通视频附带一份默认 720P 的预览，画质受视频源和登录权限影响。10 分钟内引用整条聊天记录回复数字即可，无需 @ 机器人。

| 解析内容 | 回复 1 | 回复 2 | 回复 3 |
| --- | --- | --- | --- |
| 普通视频 | 选择高于 720P 的画质 | 选择弹幕版画质（含可用的 720P 及以下档位） | — |
| 番剧 | 选择本集画质 | 选择本集弹幕版画质 | 查看其他剧集 |

弹幕版按当前分 P 或剧集的时间轴生成 ASS 字幕，再由服务器 FFmpeg 烧录进 MP4。需要 ffprobe、支持 libass 和 libx264 的 FFmpeg 以及中文字体。OneBot 客户端拒绝聊天记录里的视频节点时，插件会单独发送视频，仍可引用带操作提示的聊天记录。

通过引用申请的高清、弹幕版和确认下载的番剧会直接发到当前会话。视频发送失败时，插件默认再试 3 次，重试沿用已下载的文件。可在「发送配置」修改次数，设为 0 可关闭重试。「解析规则」可设置同时解析任务数和同时压制弹幕任务数，默认分别为 2 和 1。

## ⌨️ 使用说明

### 命令表

请在下列指令前加上当前会话的 AstrBot 唤醒前缀。例如前缀为 `-` 时，发送 `-下载进度` 可查询进度。群聊解析记录末尾会显示本群开关指令。

|   指令   |         权限          |        说明        |
| :------: | :-------------------: |  :---------------: |
| `parserhelp`、`解析帮助` | 所有人 | 显示插件的指令帮助图片和已启用的搜索、登录平台 |
| `bilidown`、`下载b站` | 已开启解析的会话 | 下载 B 站视频或番剧，留空进入分步引导 |
| `开启解析` | 群主、群管理员、机器人管理员 | 开启本群解析，仍需符合解析白名单 |
| `关闭解析` | 群主、群管理员、机器人管理员 | 关闭本群解析，设置保存到解析黑名单 |
| `找片 <关键词>` | 所有人 | 通用搜索依平台顺序试搜 |
| `{平台名}找片 <关键词>`... | 所有人 | 例如`B站找片 <关键词>`只在B站平台搜索 |
| `找番 <关键词>` | 所有人 | 搜索 B 站番剧与影视，也可使用 `番剧搜索` |
| `下载进度` | 下载发起人 | 查看本会话内普通视频和番剧的下载、弹幕压制、协议端上传进度及发送状态 |
| `暂停下载` | 下载发起人 | 暂停本会话中正在下载的番剧 |
| `继续下载` | 下载发起人 | 恢复本会话中暂停的番剧下载 |
| `扫码登录 <平台>` | ADMIN | 例如使用 `扫码登录 小黑盒` 发起登录。 |

普通视频和番剧都先列出可用画质。直接回复画质编号，机器人会显示含音频的预计下载大小。可重新回复编号更改选择，回复「确认下载」才开始下载，回复「取消下载」结束本次选择。弹幕版会在下载后按所选画质压制，最终大小会有变化。

### B 站直接下载

发送 `-bilidown` 逐步填写，或直接使用 `-bilidown ID或链接 [清晰度] [弹幕] [集数或分P]`。也可以用 `-下载b站`。前缀跟随 AstrBot 当前会话配置。

- `-bilidown BV1XM4m1y7QB` 使用默认 720P 和无弹幕模式。
- `-bilidown BV1XM4m1y7QB 1080P60 是` 申请 1080P 60 帧弹幕版。
- `-下载b站 ss26801 默认 是 2` 选择第 2 集，按默认 720P 压制弹幕。
- `-bilidown ep267851` 选择该剧集。也支持 `md` 号、B 站视频和番剧链接、`b23.tv` 短链。

可用「默认」跳过可选参数。弹幕填「是」或「否」，也可填 1 或 0。集数和分 P 从 1 开始，省略时优先使用 ep 号或链接中的分 P，其他情况取第 1 集或 P1。可选画质受片源、账号权限和插件配置影响，指定档位不可用时可按提示重选。

核对标题、集数或分 P、清晰度、弹幕和预计大小后，直接回复「确认下载」。确认前可回复「取消下载」退出。下载和压制期间发送 `-下载进度` 查看状态，完成后单独发送视频。

### WebUI

本插件已支持面板操作，方便使用和快速测试，在 AstrBot 控制台打开「万能解析」插件页即可体验。

输入框旁的「测试链接」菜单展示当前平台的全部样例，点击即可测试。

---

## 🧠 插件工作流程

当插件运行后，每一条消息的处理流程如下：

1. **消息接收**  
   监听所有消息事件，获取消息链与原始文本内容  
   - 支持普通文本、链接、卡片（Json 组件）

2. **基础过滤**  
   - 跳过已被禁用的会话  
   - 跳过空消息  
   - 若消息首段为 `@` 且目标不是本 Bot，则不解析

3. **链接提取与匹配**  
   - 若为卡片消息，先从 Json 中提取 URL  
   - 使用「关键词 + 正则」双重匹配，定位对应解析器  
   - 未匹配到解析规则则直接退出

4. **仲裁判定（Emoji Like Arbiter）**  
   - 仅在 `aiocqhttp` 平台生效  
   - 通过固定表情进行 Bot 间仲裁  
   - 未胜出的 Bot 自动放弃解析

5. **防抖判定（Link Debouncer）**  
   - 对同一会话内的相同链接进行时间窗口限制  
   - 命中防抖规则则跳过解析，避免短时间重复处理

6. **内容解析**  
   - 调用对应平台解析器获取媒体信息  
   - 生成统一的 `ParseResult` 数据结构

7. **媒体下载与消息构建**  
   - 下载视频 / 图片 / 音频 / 文件  
   - 根据配置决定音频发送方式  
   - 可按配置提示下载失败项

8. **卡片渲染（可选）**  
   - 在非简洁模式或无直传媒体时生成媒体卡片  
   - 使用 PIL 渲染并缓存图片

9. **消息合并与发送**  
    - 当消息段数量超过阈值时自动合并为转发消息  
    - 最终将结果发送到对应会话

---

## 🧩 扩展

- Star 这个项目！（点右上角的星星，感谢支持！）
- 提交 Issue 报告问题
- 提出新功能建议
- 提交 Pull Request 改进代码

新增或维护解析器时，可从开发指南查看代码示例、注册与配置步骤、平台登录接口和测试写法。 [解析器开发指南](DEVELOPMENT.md)

## 🎉 致谢

- 本项目初始版本改自 [nonebot-plugin-parser](https://github.com/fllesser/nonebot-plugin-parser) 插件，如果想支持 parser 生态，可以给原仓库点个Star!

## ⚠️ 注意事项

- 音乐平台解析和点歌可使用插件市场中的聚合点歌插件。它支持网易云音乐、QQ 音乐、酷狗音乐、酷我音乐、汽水音乐和其他多种聚合音源。[astrbot_plugin_music](https://github.com/Zhalstar/astrbot_plugin_music)
- 公共 API 需要 AstrBot 4.30.4 或更新版本，启用「万能解析」后即可使用。 [开发指南](DEVELOPMENT.md#插件-api)
- 如果想第一时间得到反馈的可以来作者的插件反馈群（QQ群）：460973561（不点star不给进）
