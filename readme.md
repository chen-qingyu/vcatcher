# vcatcher · 视频捕手

开源的网页视频捕获与本地归档工具，完全在本机运行。你在受控浏览器里手动播放视频，
vcatcher 通过 CDP 旁路监听网络请求、配合页面内 JS 探针识别媒体流，形成任务记录，
再下载、合并、保存到本地。全程只访问目标网站和本机磁盘，不上传数据、不装系统证书、不写注册表。

- **主入口是图形界面**：运行 `vcatcher` 即启动本地面板，在浏览器里完成捕获、下载、清理与配置。
- **同一套内核提供命令行**：`capture` / `download` / `list` / `clean` 等子命令，便于脚本与自动化。
- **识别后自动下载**：支持 HLS / DASH / 直链，自动挑选候选并下载，断点续传，403 自动降速。

仓库：<https://github.com/chen-qingyu/vcatcher> · 欢迎提 Issue / PR · [MIT License](./LICENSE)

## 环境要求

- Python **>= 3.14**，用 [uv](https://docs.astral.sh/uv/) 管理虚拟环境
- [ffmpeg](https://ffmpeg.org/download.html) 在 `PATH`（或配 `ffmpeg.path`）
- 系统 Edge / Chrome：Windows 默认驱动**系统 Edge**（自带 H.264/AAC 解码，也更像真人浏览器），
  不需要下载 Playwright 内核
- 可选：仅当把 `capture.channel` 设为 `chromium` 时需要 Playwright 自带的 Chromium，
  先执行 `uv run playwright install chromium`

## 安装

```powershell
git clone https://github.com/chen-qingyu/vcatcher.git
cd vcatcher
uv sync                                    # 含 mitmproxy
uv run vcatcher doctor                     # 自检（默认用系统 Edge）
```

`uv run` 可以直接加在每条命令前；也可以先 `.\.venv\Scripts\Activate.ps1`，之后直接敲 `vcatcher`。
改用 Playwright 自带内核：`uv run playwright install chromium`，再执行
`vcatcher config set capture.channel chromium`。

## 快速开始：图形界面

```powershell
uv run vcatcher                            # 启动面板并自动打开 http://127.0.0.1:8765/
```

端口与是否自动打开浏览器由 `panel.port`、`panel.auto_open` 控制，例如
`vcatcher config set panel.port 9000`。面板默认只监听 `127.0.0.1`。

1. 在「工作台」粘贴网页地址，点「开始捕获」。想先登录或找页面，就先点「仅打开浏览器」，
   登录后再回到面板点「开始识别」。
2. 在受控浏览器里手动播放视频。识别到的媒体会进入任务库；满足阈值的任务会**自动下载**，
   进度、自动下载状态与实时事件流都会显示在工作台。
3. 在「任务库」查看状态与进度；点任务标题打开详情抽屉，可查看完整字段、运行日志与下载进度。
   完成后点「打开成品」播放，或点「定位」在文件管理器里找到文件。低于阈值的小媒体折叠在列表底部。

自动下载默认开启，阈值见下文；在「配置」页或配置文件里调整 `capture.auto_download` 即可开关。

## 面板

面板使用 **React + TypeScript + Vite** 重写，覆盖捕获、下载、清理、配置与自检。构建产物随 Python 包分发
（`src/vcatcher/panel/web/`），**运行面板不需要 Node.js**。界面分为四个入口：

| 入口 | 能做什么 |
|---|---|
| 工作台 | 新建捕获：网页 URL、监听时长、浏览器通道、无头模式、mitmproxy 抓包、识别后自动下载；运行中显示计时、状态、实时事件流及「开始识别 / 停止」。下方是任务概览与最近任务，点击概览卡片可直接跳到对应筛选的任务库 |
| 任务库 | 搜索（按 `/` 聚焦）、按类型与状态筛选、按入库时间 / 标题 / 大小 / 时长 / 分片等字段排序并切换方向；下载（输出目录、重新下载、保留分片）、下载待下载、打开输出目录、单选 / 全选后批量删除、打开成品、在文件管理器定位；低于阈值的较小媒体折叠在底部，展开后可手动下载 |
| 配置 | 配置项按「通用与存储 / 捕获 / 代理抓包 / 下载 / 合并 / 面板」分组，使用中文标签并保留原始键名与说明；修改后显示未保存计数，可保存、撤销或确认后从磁盘重新加载；含凭据的地址脱敏显示 |
| 维护 | 清理预览与范围选择（失败 / 跳过、已完成、全部非活动目录），只有确认后才删除，正在下载的目录永不删；自动运行并可重新执行环境自检（与 `vcatcher doctor` 同一份检查）；展示各项本地路径并可一键复制 |

细节：

- 支持明暗主题（跟随系统初始值、可手动切换并记住偏好）；宽屏为完整侧栏，中等宽度压成图标栏，手机为顶部栏 + 底部导航。
- 任务详情是右侧抽屉，包含文件概况、来源地址、本地输出、技术信息与运行日志；复制、打开文件等反馈显示在抽屉内，不会阻挡正在操作的弹窗。
- 下载设置、删除确认等都用可键盘操作的模态对话，Esc 关闭；删除确认会明确区分「删记录」与「删本地文件」。
- 捕获设置的 `?` 说明支持悬停、Tab 聚焦与触屏点按，说明浮层不会被卡片边缘裁掉。
- 在 URL 输入框按回车直接开始捕获；任务库内按 `/` 聚焦搜索，搜索框内 Esc 清空；每秒自动刷新任务，标签页隐藏时暂停轮询。
- 捕获会话跑在后台线程，关掉页面不影响；重复下载或重复开会话返回 409。

安全：只监听 `127.0.0.1`（非回环 403）；所有写操作都要求 `X-Vcatcher-Token`
（任何网站都能向 localhost 发跨域 POST，CORS 只挡读不挡发），token 每次启动随机生成、只嵌在页面里；
「打开文件/目录」只接受任务记录里已有的路径；构建后的静态资源同样受本机 Host 校验保护，并限制在
`panel/web/assets/` 内读取。

面板与命令行共用同一套捕获、下载、任务库与配置；下文行为说明对两者都适用。

## 捕获与识别

### 捕获流程

启动使用**独立** profile 的受控浏览器（可复用登录态，不碰日常浏览器的数据）→ CDP `Network`
旁路监听，按响应 `Content-Type` 与 URL 后缀判定媒体 → 识别即入库并分配任务 ID，HLS/DASH 当场
抓清单解析分片数、时长、码率变体、音轨与 DRM 标记 → 监听结束（`Ctrl+C`、关闭浏览器或到达时限）。

多标签页各自独立 CDP 会话；浏览器实际发出的 `User-Agent` / `Referer` / `Cookie` / `Origin`
会随任务保存，供下载复用。

### 两步式

只开浏览器不监听，适合先登录、找页面（面板里点「打开浏览器」，命令行用 `--open-only`）：

| 操作 | 行为 |
|---|---|
| 只启动浏览器 | 不监听网络、不读探针、不入库；`work/` 与任务库都不新增内容 |
| 开始识别 | 把已打开的标签页全部纳入监听；已在播的视频建议刷新重播一次，否则可能漏掉清单请求 |

### 自动下载

任务 ready 后先等 3 秒收齐候选（码率变体、音视频分轨），**每页只下一个**，按
「清单优先 → 带音轨 → 分辨率 → 码率 → 分片数 → 文件大小」排序；后台线程下载、监听不中断。
**关掉浏览器不会截断任务**：会话会等这条视频下完再退出，期间持续显示进度（命令行每 5 秒打印一次）；
命令行下真要放弃就连按两次 Ctrl+C（已下载的分片可续传）。DRM 和直播流只提示不下载。

只有**够大**的媒体才会自动下载：

| 条件 | 行为 |
|---|---|
| 时长 ≥ `capture.auto_download_min_seconds`（默认 60 秒）**或** 大小 ≥ `capture.auto_download_min_size_mb`（默认 3 MiB） | 自动下载 |
| 两者都低于阈值，或时长/大小都还不知道 | 不自动下载，留在任务列表里手动决定（面板默认折叠） |

时长的来源：HLS/DASH 用清单里各分片之和；直链文件用页面 `<video>` 元素上报的 duration。
关掉自动下载：`vcatcher config set capture.auto_download false`。

### 去重与降噪

| 情况 | 行为 |
|---|---|
| 同一 URL 多次请求 | 合并为一个任务，补齐大小与请求头 |
| 清单已识别后出现的 `.ts` / `.m4s` 分片 | 忽略，不再生成任务 |
| 播放器切到主列表内的其他码率 | 归入同一任务（`extra.alt_renditions`） |
| 无清单页面（MSE）的音/视频分轨 `<资源>-<序号>-<质量>.<扩展名>` | 下载主轨时按同页同前缀补齐缺失轨道并合流；跨 CDN 的同一条轨只下载一次 |
| `blob:` 地址 | 记录但标记不可下载；探针会合并进对应清单任务 |
| HTTP 404 / 304 / 204 | 丢弃 |

### 页面内探针

`capture/probe.js` 在任何页面脚本之前注入（`add_init_script`），只观察、不改变行为，出错不影响页面。

| 钩子 | 得到什么 |
|---|---|
| `MediaSource.addSourceBuffer` | 实际 codec 字符串 |
| `SourceBuffer.appendBuffer` | 追加字节数/次数，判断"确实在播" |
| `URL.createObjectURL` | `blob:` 是否为 MediaSource、原始 Blob 类型与大小 |
| `requestMediaKeySystemAccess` / `setMediaKeys` / `encrypted` | DRM 信号（Widevine / PlayReady / FairPlay / ClearKey） |
| `<video>`/`<audio>` 轮询 | `src`、时长、分辨率、buffered、是否已挂 MediaKeys |

结果每 2 秒与 CDP 观察合并：已有清单任务就只补 `extra.mse` / `mse_codecs` / `mse_blob`；
只有 MediaSource 且没暴露清单则记一条 `skipped` 的 blob 占位任务（附 codec、分辨率、已追加字节）；
占位任务在清单出现后自动合并；检测到 DRM 给该页面所有任务打 `extra.drm`。

### 代理兜底抓包（mitmproxy + Clash）

CDP 只看到"浏览器发出的请求"；页面用 Worker、自建协议或混淆把请求藏起来时，把浏览器整体接到
mitmproxy 后面，网络层就能拦下来。

```
浏览器 ──► mitmproxy :8081（自动挑空闲端口）──upstream──► Clash :7897 ──► 互联网
                └── events.jsonl ──► vcatcher（分类 + 入库，与 CDP 结果去重）
```

**默认开启**：`uv sync` 已含 mitmproxy，命令行用 `--no-proxy` 关闭、`--proxy` 强制开启
（失败即报错）。上游端口不通时自动探测 7890/7897/7891/1080/10808/8889，全都没有就让
mitmproxy 直连——关掉 Clash 也能用。Clash Verge Rev 默认 7897，经典 Clash 7890。

| 关注点 | 做法 |
|---|---|
| 进程隔离 | mitmdump 独立子进程，崩了不影响捕获；日志在 `proxy/mitmdump.log` |
| 数据通道 | addon 只把元数据写 JSONL，主进程按偏移增量读取；`stream_large_bodies=1k` 不缓冲响应体 |
| 证书 | 自签 CA 存在 `proxy/conf`，抓包 profile 设 `ignore_https_errors`，**不写入系统证书库** |
| localhost | `--proxy-bypass-list=<-loopback>`，本地测试页也走代理链 |
| 去重 | 同一 URL 被 CDP 与代理各见一次 → 合并为一个任务，`extra.sources` 记 `["cdp","proxy"]` |
| 下载 | 走 `download.proxy`；未设置则复用实际生效的上游（直连 Clash，不经 mitmproxy） |

值得开：CDP 抓不到的站点（Worker/Service Worker、无扩展名 URL、JS 拼清单、WebSocket 传清单），
以及需要原始 Cookie 才能下载的站点。代价是专用 profile 失去证书校验、多一跳延迟；
证书固定/mTLS 站点仍会失败，QUIC/HTTP3 流量看不到。

## 下载与合并

状态机 `ready → downloading → merging → completed`，出错转 `failed` 并记录原因；
`--force` 清空该任务工作目录重来。

| 能力 | 实现 |
|---|---|
| 原子写入 | 先写 `.part`，完整才 rename（被杀软/索引器短暂占用时自动重试），所以"文件存在"即"文件完整" |
| 独占下载 | 同一任务在进程内与跨进程（`<home>/locks/<id>.lock`）都独占，重复点击或多端同时下载会被拒绝，不会写坏分片 |
| AES-128 | 分片下到 `*.enc` 后立即解密再原子替换 |
| 断点续传 | `Range: bytes=<已有>-`；服务器返回 200 忽略 Range 则丢弃重下 |
| 重试 | 408/425/429/5xx 与网络异常按 `download.retries` 重试（首次等待 1.5 秒，之后每次翻倍）；403 额外短重试一次（每个任务最多 12 次预算，间隔 0.3 秒），连续 3 次 403 自动降速（每请求间隔 0.25 秒），连续 5 次成功后恢复；其余 4xx 立即失败 |
| 并发 / 限速 | 线程池按 `segment_workers`；每任务一个共享令牌桶 |
| 请求头 | 复用浏览器实测值，强制 `Accept-Encoding: identity`（字节范围必须原样） |

合并（`-c copy` 不重编码）：直链直接保存；分片先按字节拼接（TS 与 fMP4 通用，比 concat 解复用器
快约 5 倍——Windows 上开销几乎全在逐个打开几千个文件），只有播放列表里出现 `EXT-X-DISCONTINUITY`
（时间戳重置）时才退回解复用器；DASH 音视频分离则 `-map` 合流；没有清单、被拆成独立文件下载的
音视频分轨，会用同页同名资源前缀的兄弟任务补上缺失轨道（对方已下载则直接读本地文件，不重复联网）；
mp4 不接受该编码时自动改用 mkv。输出不做 `+faststart`（本地播放用不上，却要整文件重写一遍）。
文件名取页面标题（过滤非法字符，重名追加任务 ID），完成后 `ffprobe` 校验时长/分辨率/音轨写入
`extra.media_info`。

实测一个 1.91 GiB / 2371 分片的 HLS：拼接 3.5s + 转封装 7s ≈ 11s（旧路径是解复用器 19s + 转封装 8s ≈ 27s）。

**签名链接**：`?exp=…&sig=…` 的有效期通常只有几分钟。

- 有效期内正常下载，抓到的 Cookie/Referer/UA 会原样重放；
- 中途被杀或断流，重跑同一任务会跳过已落盘分片；
- 过期后剩余分片返回 403，短暂重试后任务 `failed`，错误信息会提示重新捕获；
- 重新捕获会生成**新任务**（签名变 → URL 变），旧分片留在 `work/<旧 id>/`，用 `clean` 回收。

所以这类站点建议开自动下载，长视频把 `segment_workers` 调大。

## 命令行

不带子命令时启动面板；`vcatcher --help` 查看全部子命令。命令行适合脚本与自动化：

```powershell
vcatcher capture "https://example.com/watch"   # 打开浏览器，手动播放视频
vcatcher list                                  # 找到任务 ID（捕获结束也会打印）
vcatcher download <task-id>                    # 下载 / 合并到 .\downloads
```

怕签名过期就在第 1 步加 `--auto-download`，识别后自动挑最优候选下载，省掉第 2、3 步。

| 命令 | 作用 |
|---|---|
| `vcatcher` | 启动本地面板（主入口）；端口与自动打开由 `panel.*` 配置控制 |
| `vcatcher capture <url>` | 打开受控浏览器并监听，识别页面媒体 |
| `vcatcher download <task-id>` / `--all` | 下载并合并指定任务，或逐个处理全部待下载与失败任务 |
| `vcatcher list` | 列出任务（`--status`、`--kind`、`--limit`、`--json`） |
| `vcatcher show <task-id>` | 详情 + 最近日志（支持唯一前缀，`--json`） |
| `vcatcher open <task-id>` | 用系统默认程序打开成品；`--reveal` 定位文件，`--output-dir` 打开输出目录 |
| `vcatcher delete <task-id>...` | 只删记录，成品与分片保留（`--force` 连下载中的也删，可能残留分片） |
| `vcatcher clean` | 清理工作目录（默认只删孤儿；`--failed` / `--completed` / `--all`、`--dry-run`） |
| `vcatcher config` | 查看配置；`config set <点分路径> <值>`、`config path`、`config init` |
| `vcatcher doctor` | 环境自检：Python / ffmpeg / Playwright / mitmdump / 上游代理 / 目录 / 任务库 |
| `vcatcher version` | 显示版本 |

`clean` 默认只删「任务已不在数据库」的孤儿目录（重抓页面会因签名变化产生新任务）；
`--failed` 顺带清失败/跳过任务、`--completed` 清已完成任务保留的分片；正在下载的永不删。

### capture 选项

```powershell
vcatcher capture <url>                        # 打开窗口并立即监听
vcatcher capture <url> --auto-download        # 识别后立刻后台下载（抢签名有效期）
vcatcher capture <url> --seconds 120          # 限制监听时长
vcatcher capture <url> --channel msedge       # 系统 Edge / Chrome（Windows 默认）
vcatcher capture <url> --headless             # 无界面（部分站点会识别自动化）
vcatcher capture <url> --no-proxy             # 本次只用 CDP + 探针
vcatcher capture <url> --open-only            # 只开浏览器，回车后再开始识别（先登录）
```

### download 选项

```powershell
vcatcher download <task-id> [--force] [-o D:\Media] [--no-keep-segments] [--quiet]
```

- `--force` 清空该任务工作目录重来；`-o` 覆盖输出目录；`--no-keep-segments` 合并后删除分片。
- `--all` 逐个下载全部待下载与失败任务；`--quiet` 只输出最终结果。

## 配置

```powershell
vcatcher config                  # 列出全部配置项、当前值与说明
vcatcher config set download.concurrency 6
vcatcher config path             # 配置 / 数据 / 输出目录在哪
```

完整示例见 [`config.example.toml`](./config.example.toml)，面板「设置」页可逐项编辑。
只保留需要按需调整的项，其余（超时、重试退避、读块、视口、profile、mitmproxy 端口、
UA/Referer/Cookie 兜底等）都已内定成合理值，写进配置文件会当作未知配置项报错。

| 配置项 | 默认 | 说明 |
|---|---|---|
| `general.output_dir` | 空 = `<项目>/downloads`（设了 `VCATCHER_HOME` 时为 `<home>/downloads`） | 成品目录（相对路径按 cwd） |
| `general.work_dir` | 空 = `<home>/work` | 分片与合并中间文件，最占磁盘 |
| `general.keep_segments` | `false` | 合并成功后保留分片（默认删除省磁盘；失败的分片一定保留） |
| `capture.headless` | `false` | 无窗口运行；要登录/过验证码时关掉 |
| `capture.channel` | `msedge`（Windows）/ `chromium`（其他平台） | `msedge` / `chrome`＝系统浏览器；`chromium`＝Playwright 自带（需先 `playwright install chromium`） |
| `capture.listen_seconds` | `3600` | 「开始识别」后自动停止监听的上限 |
| `capture.auto_download` | `true` | 识别到媒体就自动下载 |
| `capture.auto_download_min_seconds` / `min_size_mb` | `60` / `3` | 自动下载的时长 / 大小阈值（满足其一） |
| `capture.proxy.enabled` | `true` | mitmproxy 兜底抓包（能拿到 CDP 看不到的请求） |
| `capture.proxy.upstream` | `http://127.0.0.1:7897` | 上游代理；认证写进 URL；端口不通自动探测 |
| `download.concurrency` / `segment_workers` | `4` / `4` | 并发任务数 / 单任务分片并发 |
| `download.retries` | `3` | 单请求重试次数（408/425/429/5xx 与网络错误；403 另有短重试与降速） |
| `download.rate_limit_kbps` | `0` | 限速 KiB/s，0 = 不限 |
| `download.proxy` | 空 | 下载代理；空则复用实际生效的上游 |
| `ffmpeg.path` | 空 | ffmpeg 路径，空 = 从 PATH 查找 |
| `panel.port` / `auto_open` | `8765` / `true` | 面板端口 / 启动时自动开浏览器 |

## 数据存放位置

源码目录里运行时**一切都在项目内**，方便随时清空：

```powershell
git clean -xdf -e .venv     # 删 .vcatcher/、downloads/ 与缓存；-e .venv 保住虚拟环境
```

| 内容 | 源码目录默认值 | 配置项 |
|---|---|---|
| 数据目录 home | `<项目>\.vcatcher` | `VCATCHER_HOME` 环境变量 |
| 配置 / 任务库 / 日志 | `<home>\config.toml`、`tasks.db`、`logs\` | 跟随 home |
| 分片工作目录 | `<home>\work\<task-id>` | `general.work_dir` |
| 浏览器 profile | `<home>\profile` | 跟随 home |
| 代理数据 | `<home>\proxy`（CA、`events.jsonl`、`mitmdump.log`） | 跟随 home |
| 输出文件 | `<项目>\downloads` | `general.output_dir`（留空即默认） |

安装版（不在源码目录）退回系统目录：Windows `%APPDATA%\vcatcher`、macOS
`~/Library/Application Support/vcatcher`、Linux `~/.config/vcatcher`，输出目录变成 `<home>\downloads`。

输出目录、分片目录都能单独指向别处，例如把最占空间的分片放到 D 盘：

```powershell
vcatcher config set general.work_dir "D:/vcatcher-work"
vcatcher config path          # 确认每一项最终落在哪
```

不写注册表、不装系统证书、不留其他痕迹。`git clean` 也会删掉未入库的 `uv.lock`，重新 `uv sync` 即可恢复。

## 限制说明

1. **不是万能下载器**：只捕获"你本机浏览器实际请求过"的媒体，不绕过登录、付费墙或地区限制。
2. **真正的 DRM 无法下载**（Widevine / PlayReady / FairPlay / ClearKey / SAMPLE-AES）：只检测并提示。
   `EXT-X-KEY:METHOD=AES-128` 不属于 DRM，会自动解密（1871 分片 ≈ 5 秒）。
3. **纯 MSE 流可能抓不到**：分片由 JS 解密后只喂给 `MediaSource` 且不暴露清单时，只能留一条 blob 占位任务作线索。
4. **站点特有保护会降低识别率**：一次性签名、自定义协议、混淆、Worker 内创建的 blob URL 等；
   开代理抓包能提高命中率，但不能保证。
5. **链接有时效**：过期后只能重新捕获（见上）。
6. **无头模式可能被识别**：必要时用有界面模式或系统浏览器。
7. **只在本机运行**：面板不提供远程访问，不上传、不收集任何遥测。
8. **仅在合法授权范围内使用**：只捕获你有权保存的内容，遵守目标网站条款与当地法律。

## 开发与测试

```powershell
uv run pytest                     # 全量（默认 -n auto 并行）
uv run pytest -n0                 # 串行，便于调试
uv run pytest -q -k "not browser" # 跳过真实浏览器用例
uv run ruff check src tests       # lint
uv run ruff format src tests      # 格式化，统一 110 列
```

只修改前端界面时需要 Node.js >= 22.12 和 npm：

```powershell
cd frontend
npm install
npm run build                     # 类型检查 + 构建到 src/vcatcher/panel/web/
npm test                          # Vitest + Testing Library（30 个用例）
```

前端构建产物直接提交在 `src/vcatcher/panel/web/`，所以正常使用、安装和发布都不需要 Node.js。
修改界面后重新执行 `npm run build` 并刷新面板即可（面板进程不需要重启）；`uv run vcatcher` 无需额外参数。

lint 用 ruff 的 **`ALL`** 规则集，例外只有三类，逐条写在 `pyproject.toml` 里并附理由：
与 formatter 冲突或互斥的（`COM812`/`ISC001`/`D203`/`D213`/`E501`）、本项目不适用的
（`CPY001` 版权头、`RUF001-3` 中文全角标点）、以及刻意保留的写法（相对导入、
`raise XxxError(f"…")` 形式的异常消息、函数内延迟导入、布尔位置参数、`Any`）。
测试目录额外豁免 docstring、裸 `assert` 与魔法数字，`cli.py` 豁免中文句号——
它的命令 docstring 就是 `--help` 文本。

10 个测试文件、236 个用例：`test_core`（配置/模型/SQLite）、`test_media`（识别 + HLS/DASH 解析）、
`test_capture`（CDP 降噪、探针、去重/DRM/MSE 合并）、`test_browser`（**真实 Chromium**）、
`test_download`（5xx/断流/Range/限速/AES/403 重试）、`test_pipeline`（**真实 ffmpeg** 合并、状态机、清理）、
`test_cli`、`test_panel`（接口 + 真实下载）、`test_desktop`（桌面打开/定位）、
`test_proxy`（**真实 mitmdump** 全链路）。
每个用例用自己的临时目录与随机端口，互不共享状态。

依赖策略：取当时最新稳定版，并按语义化版本封顶——1.0+ 限制到下一个大版本（`>=15.0,<16`），
0.x 限制到下一个次版本（`>=0.29,<0.30`，因为 0.x 的次版本号就是破坏位）。`uv.lock` 不入库，
`uv sync` 按区间取最新；升级用 `uv lock --upgrade` 后跑一遍全量测试。

## 项目结构

```
src/vcatcher/
├─ cli.py            # Typer 入口（不带子命令即启动面板）
├─ config.py         # TOML 配置、点分路径读写、路径解析
├─ desktop.py        # 打开系统默认程序 / 文件管理器
├─ doctor.py         # 环境自检（CLI 与面板共用）
├─ logging_setup.py  # 日志
├─ models.py         # MediaKind / TaskStatus / Segment / MediaTask
├─ store.py          # SQLite：tasks + task_logs
├─ media/            # 纯离线：classify / hls / dash
├─ capture/          # browser / cdp / detector / injector(+probe.js) / proxy(+mitm_addon) / session
├─ download/         # client / limiter / progress / ffmpeg / pipeline / auto / cleanup / hls_crypto / fsutil
└─ panel/            # FastAPI + React 前端（app.py / web/，web/ 为 Vite 构建产物）
frontend/            # React + TypeScript + Vite 源码与 Vitest 测试
```
