# vcatcher · 视频捕手

开源的网页视频捕获与本地归档工具，完全在本机运行。你在受控浏览器里手动播放视频，
vcatcher 通过 CDP 旁路监听网络请求、配合页面内 JS 注入识别媒体流，形成任务记录，
再下载 / 合并 / 保存到本地。全程只访问目标网站和本机磁盘，不上传任何数据。

仓库：<https://github.com/chen-qingyu/vcatcher> · 欢迎提 Issue / PR。

## 环境要求

- Python **>= 3.14**，用 [uv](https://docs.astral.sh/uv/) 管理虚拟环境
- [ffmpeg](https://ffmpeg.org/download.html) 在 `PATH`（或配 `ffmpeg.path`）
- 系统 Edge / Chrome：Windows 默认驱动**系统 Edge**（自带 H.264/AAC 解码，也更像真人浏览器），
  不需要下载 Playwright 内核
- 可选：Playwright 自带 Chromium，仅当把 `capture.channel` 设为 `chromium` 时才需要
  `uv run playwright install chromium`

## 安装

```powershell
git clone https://github.com/chen-qingyu/vcatcher.git
cd vcatcher
uv sync                                    # 含 mitmproxy
uv run vcatcher doctor                     # 自检（默认用系统 Edge）
```

不想用 `uv run` 就 `.\.venv\Scripts\Activate.ps1`，之后直接敲 `vcatcher`。
想改用 Playwright 自带内核，先 `uv run playwright install chromium`，再
`vcatcher config set capture.channel chromium`。

## 快速开始

```powershell
vcatcher capture "https://example.com/watch"   # 打开浏览器，手动播放视频
vcatcher list                                  # 找到任务 ID（捕获结束也会打印）
vcatcher download <task-id>                    # 下载 / 合并到 .\downloads
```

怕签名过期就在第 1 步加 `--auto-download`，识别后自动挑最优候选下载，省掉 2、3 步。
想要图形界面：`vcatcher panel`。

## 数据存放位置

源码目录里运行时**一切都在项目内**，方便随时清空：

```powershell
git clean -xdf -e .venv     # 删 .vcatcher/ 和 downloads/；-e .venv 保住虚拟环境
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

不写注册表、不装系统证书、不留其他痕迹。

## 命令

```powershell
vcatcher config [set <点分路径> <值> | path | init]
vcatcher list [--status completed | --kind hls] [--json]
vcatcher show <task-id>                # 详情 + 最近日志（支持唯一前缀）
vcatcher delete <task-id>...           # 只删记录，成品与分片保留（--force 连下载中的也删）
vcatcher open <task-id> [--reveal]     # 播放成品 / 在文件管理器里定位；--output-dir 打开输出目录
vcatcher download <task-id> [--all]    # 单个任务，或 --all 逐个处理全部待下载
vcatcher clean [--dry-run | --failed | --completed | --all]
vcatcher doctor                        # Python / ffmpeg / Playwright / mitmdump / 上游代理 / 目录 / 任务库
```

- `clean` 默认只删「任务已不在数据库」的孤儿目录（重抓页面会因签名变化产生新任务）；
  `--failed` 顺带清失败/跳过任务、`--completed` 清已完成任务保留的分片；正在下载的永不删。
- 面板里同样能改配置、跑自检、清理、下载、删除、打开成品，详见下文；CLI 与面板共用同一份
  `CaptureSession` / `TaskPipeline` / `config.setting_leaves`，不存在只有一边有的功能。

## 捕获

```powershell
vcatcher capture <url>                        # 打开窗口并立即监听
vcatcher capture <url> --auto-download        # 识别后立刻后台下载（抢签名有效期）
vcatcher capture <url> --seconds 120          # 限制监听时长
vcatcher capture <url> --channel msedge       # 系统 Edge / Chrome（Windows 默认）
vcatcher capture <url> --headless             # 无界面（部分站点会识别自动化）
vcatcher capture <url> --no-proxy             # 本次只用 CDP + 探针
vcatcher capture <url> --open-only            # 只开浏览器，回车后再开始识别（先登录）
```

流程：启动使用**独立** profile 的受控浏览器（可复用登录态，不碰日常浏览器的数据）→ CDP `Network`
旁路监听，按响应 `Content-Type` 与 URL 后缀判定媒体 → 识别即入库并打印任务 ID，HLS/DASH 当场抓清单
解析分片数、时长、码率变体、音轨与 DRM 标记 → `Ctrl+C` 或关窗后输出汇总。

**两步式**（面板里也有）：只开浏览器不监听，适合先登录、找页面。

| 操作 | 行为 |
|---|---|
| 只启动浏览器 | 不挂 CDP、不读探针、不入库；`work/` 与任务库都不新增内容 |
| 开始识别 | 把已打开的标签页全部纳入监听；已在播的视频建议刷新重播一次，否则可能漏掉清单请求 |

**自动下载**（默认开启）：任务 ready 后先等 3 秒收齐候选（码率变体、音视频分轨），
**每页只下一个**，按「清单优先 → 带音轨 → 分辨率 → 码率 → 分片数 → 文件大小」排序；
后台线程下载、监听不中断。**关掉浏览器不会截断任务**：会话会等这条视频下完再退出，
期间每 5 秒打印一次进度；真要放弃就连按两次 Ctrl+C（已下载的分片可续传）。
DRM 和直播流只提示不下载。

只有**够大**的媒体才会自动下载：

| 条件 | 行为 |
|---|---|
| 时长 ≥ `auto_download_min_seconds`（默认 60 秒）**或** 大小 ≥ `auto_download_min_size_mb`（默认 3 MiB） | 自动下载 |
| 两者都低于阈值，或时长/大小都还不知道 | 不自动下载，留在任务列表里手动决定（面板默认折叠） |

时长的来源：HLS/DASH 用清单里各分片之和；直链文件用页面 `<video>` 元素上报的 duration。
关掉自动下载：`vcatcher config set capture.auto_download false`。

去重与降噪：

| 情况 | 行为 |
|---|---|
| 同一 URL 多次请求 | 合并为一个任务，补齐大小与请求头 |
| 清单已识别后出现的 `.ts` / `.m4s` 分片 | 忽略，不再生成任务 |
| 播放器切到主列表内的其他码率 | 归入同一任务（`extra.alt_renditions`） |
| 无清单页面（MSE）的音/视频分轨 `<资源>-<序号>-<质量>.<扩展名>` | 下载主轨时按同页同前缀补齐缺失轨道并合流；跨 CDN 的同一条轨只下载一次 |
| `blob:` 地址 | 记录但标记不可下载；探针会合并进对应清单任务 |
| HTTP 404 / 304 / 204 | 丢弃 |

多标签页各自独立 CDP 会话；浏览器实际发出的 `User-Agent`/`Referer`/`Cookie`/`Origin` 会保存下来供下载复用。

## 页面内探针

`capture/probe.js` 在任何页面脚本之前注入（`add_init_script`），只观察、不改变行为，出错不影响页面。

| 钩子 | 得到什么 |
|---|---|
| `MediaSource.addSourceBuffer` | 实际 codec 字符串 |
| `SourceBuffer.appendBuffer` | 追加字节数/次数，判断"确实在播" |
| `URL.createObjectURL` | `blob:` 是否为 MediaSource、原始 Blob 类型与大小 |
| `requestMediaKeySystemAccess` / `setMediaKeys` / `encrypted` | DRM 信号（Widevine / PlayReady / FairPlay / ClearKey） |
| `<video>`/`<audio>` 轮询 | `src`、时长、分辨率、buffered、是否已挂 MediaKeys |

结果每 2 秒与 CDP 观察合并：已有清单任务就只补 `extra.mse`/`mse_codecs`/`mse_blob`；
只有 MediaSource 且没暴露清单则记一条 `skipped` 的 blob 占位任务（附 codec、分辨率、已追加字节）；
占位任务在清单出现后自动合并；检测到 DRM 给该页面所有任务打 `extra.drm`。

## 配置

```powershell
vcatcher config                  # 列出全部配置项、当前值与说明
vcatcher config set download.concurrency 6
vcatcher config path             # 配置/数据/输出目录在哪
```

完整示例见 [`config.example.toml`](./config.example.toml)，面板「设置」页可逐项编辑。
只保留需要按需调整的项，其余（超时、重试退避、读块、视口、profile、mitmproxy 端口、
UA/Referer/Cookie 兜底等）都已内定成合理值，写进配置文件会当作未知配置项报错。

| 配置项 | 默认 | 说明 |
|---|---|---|
| `general.output_dir` | 空 = `<项目>/downloads` | 成品目录（相对路径按 cwd） |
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
| `download.retries` | `3` | 单请求重试次数（只重试 408/429/5xx 与网络错误） |
| `download.rate_limit_kbps` | `0` | 限速 KiB/s，0 = 不限 |
| `download.proxy` | 空 | 下载代理；空则复用实际生效的上游 |
| `ffmpeg.path` | 空 | ffmpeg 路径，空 = 从 PATH 查找 |
| `panel.port` / `auto_open` | `8765` / `true` | 面板端口 / 启动时自动开浏览器 |

## 下载与合并

```powershell
vcatcher download <task-id> [--force] [-o D:\Media] [--no-keep-segments] [--quiet]
```

状态机 `ready → downloading → merging → completed`，出错转 `failed` 并记录原因；`--force` 清空该任务工作目录重来。

| 能力 | 实现 |
|---|---|
| 原子写入 | 先写 `.part`，完整才 rename（被杀软/索引器短暂占用时自动重试），所以"文件存在"即"文件完整" |
| 独占下载 | 同一任务在进程内与跨进程（`<home>/locks/<id>.lock`）都独占，重复点击或多端同时下载会被拒绝，不会写坏分片 |
| AES-128 | 分片下到 `*.enc` 后立即解密再原子替换 |
| 断点续传 | `Range: bytes=<已有>-`；服务器返回 200 忽略 Range 则丢弃重下 |
| 重试 | 408/425/429/5xx 与网络异常重试（等待 1.5s 起每次翻倍），4xx 立即失败 |
| 并发 / 限速 | 线程池按 `segment_workers`；每任务一个共享令牌桶 |
| 请求头 | 复用浏览器实测值，强制 `Accept-Encoding: identity`（字节范围必须原样） |

合并（`-c copy` 不重编码）：直链直接保存；分片先按字节拼接（TS 与 fMP4 通用，比 concat 解复用器
快约 5 倍——Windows 上开销几乎全在逐个打开几千个文件），只有播放列表里出现 `EXT-X-DISCONTINUITY`
（时间戳重置）时才退回解复用器；DASH 音视频分离则 `-map` 合流；没有清单、被拆成独立文件下载的
音视频分轨，会用同页同名资源前缀的兄弟任务补上缺失轨道（对方已下载则直接读本地文件，不重复联网）；
mp4 不接受该编码时自动改用 mkv。
输出不做 `+faststart`（本地播放用不上，却要整文件重写一遍）。文件名取页面标题（过滤非法字符，
重名追加任务 ID），完成后 `ffprobe` 校验时长/分辨率/音轨写入 `extra.media_info`。

实测一个 1.91 GiB / 2371 分片的 HLS：拼接 3.5s + 转封装 7s ≈ 11s（旧路径是解复用器 19s + 转封装 8s ≈ 27s）。

**签名链接**：`?exp=…&sig=…` 的有效期通常只有几分钟。

- 有效期内正常下载，抓到的 Cookie/Referer/UA 会原样重放；
- 中途被杀或断流，重跑同一任务会跳过已落盘分片；
- 过期后剩余分片 403、任务 `failed`，重试无效（4xx 不重试），错误信息会提示重新捕获；
- 重新捕获会生成**新任务**（签名变 → URL 变），旧分片留在 `work/<旧 id>/`，用 `clean` 回收。

所以这类站点建议开 `--auto-download`，长视频把 `segment_workers` 调大。

## 本地面板

```powershell
vcatcher panel [--port 9000] [--no-browser] [-v]   # 默认 http://127.0.0.1:8765/
```

两个标签页覆盖 CLI 的全部功能，**捕获与任务在同一页**（上面操作、下面结果）：

| 标签页 | 能做什么 |
|---|---|
| 任务 | 上半：打开浏览器（只开不监听）/ 开始识别 / 停止，无头、mitmproxy、自动下载、通道、监听时长，实时事件流。下半：搜索 / 类型与状态筛选 / 点表头排序（降序→升序→默认）；下载（输出目录、强制重下、是否保留分片）、下载全部待下载、勾选批量删除（表头全选当前筛选结果）、详情 + 日志、打开成品、在文件管理器定位、打开输出目录；行内进度条。低于自动下载阈值的任务折叠在列表底部，展开即可手动下载 |
| 设置 | 配置项（分组展示并写回 `config.toml`，手改过文件点「重新加载」即从磁盘重读）、清理工作目录（勾选范围 → 预览 → 执行，正在下载的目录永不删）、环境自检（与 `vcatcher doctor` 同一份检查）、各项路径 |

细节：表单与每个配置项都有 `?` 悬浮说明（Tab 聚焦也显示，定位在固定层里，不会被窗口边缘裁掉）；
按 `/` 聚焦搜索框，在 URL 输入框按回车直接开始捕获，「使用说明」默认收起；
表格无变化不重绘、弹窗期间暂停重绘，否则每秒一次的刷新会吞掉点击；
捕获会话跑在后台线程，关掉页面不影响；重复下载/重复开会话返回 409。

安全：只监听 `127.0.0.1`（非回环 403）；所有写操作要求 `X-Vcatcher-Token`
（任何网站都能向 localhost 发跨域 POST，CORS 只挡读不挡发），token 每次启动随机生成、只嵌在页面里；
「打开文件/目录」只接受任务记录里已有的路径。

## 代理兜底抓包（mitmproxy + Clash）

CDP 只看到"浏览器发出的请求"；页面用 Worker、自建协议或混淆把请求藏起来时，把浏览器整体接到
mitmproxy 后面，网络层就能拦下来。

```
浏览器 ──► mitmproxy :8081（自动挑空闲端口）──upstream──► Clash :7897 ──► 互联网
                └── events.jsonl ──► vcatcher（分类 + 入库，与 CDP 结果去重）
```

**默认开启**：`uv sync` 已含 mitmproxy，`--no-proxy` 关闭，`--proxy` 强制开启（失败即报错）。
上游端口不通时自动探测 7890/7897/7891/1080/10808，全都没有就让 mitmproxy 直连——关掉 Clash 也能用。
Clash Verge Rev 默认 7897，经典 Clash 7890。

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

## 限制说明

1. **不是万能下载器**：只捕获"你本机浏览器实际请求过"的媒体，不绕过登录、付费墙或地区限制。
2. **真正的 DRM 无法下载**（Widevine / PlayReady / FairPlay / ClearKey / SAMPLE-AES）：只检测并提示。
   `EXT-X-KEY:METHOD=AES-128` 不属于 DRM，会自动解密（1871 分片 ≈ 5 秒）。
3. **纯 MSE 流可能抓不到**：分片由 JS 解密后只喂给 `MediaSource` 且不暴露清单时，只能留一条 blob 占位任务作线索。
4. **站点特有保护会降低识别率**：一次性签名、自定义协议、混淆、Worker 内创建的 blob URL 等；
   开代理抓包能提高命中率，但不能保证。
5. **链接有时效**：过期后只能重新捕获（见上）。
6. **无头模式可能被识别**：必要时用有界面模式或系统浏览器。
7. **只在本机运行**：面板不提供远程访问，不上传数据；不上传、不收集任何遥测。
8. **仅在合法授权范围内使用**：只捕获你有权保存的内容，遵守目标网站条款与当地法律。

## 开发与测试

```powershell
uv run pytest                     # 全量，默认并行（-n auto，约 13 秒）
uv run pytest -n0                 # 串行，便于调试
uv run pytest -q -k "not browser" # 跳过真实浏览器用例
uv run ruff check src tests        # lint
uv run ruff format src tests       # 格式化，统一 110 列
```

lint 用 ruff 的 **`ALL`** 规则集，例外只有三类，逐条写在 `pyproject.toml` 里并附理由：
与 formatter 冲突或互斥的（`COM812`/`ISC001`/`D203`/`D213`/`E501`）、本项目不适用的
（`CPY001` 版权头、`RUF001-3` 中文全角标点）、以及刻意保留的写法（相对导入、
`raise XxxError(f"…")` 形式的异常消息、函数内延迟导入、布尔位置参数、`Any`）。
测试目录额外豁免 docstring、裸 `assert` 与魔法数字，`cli.py` 豁免中文句号——
它的命令 docstring 就是 `--help` 文本。

9 个测试文件、229 个用例：`test_core`（配置/模型/SQLite）、`test_media`（识别 + HLS/DASH 解析）、
`test_capture`（CDP 降噪、探针、去重/DRM/MSE 合并）、`test_browser`（**真实 Chromium**）、
`test_download`（5xx/断流/Range/限速/AES）、`test_pipeline`（**真实 ffmpeg** 合并、状态机、清理）、
`test_cli`、`test_panel`（接口 + 真实下载）、`test_proxy`（**真实 mitmdump** 全链路）。
每个用例用自己的临时目录与随机端口，互不共享状态。

依赖策略：取当时最新稳定版，并按语义化版本封顶——1.0+ 限制到下一个大版本（`>=15.0,<16`），
0.x 限制到下一个次版本（`>=0.29,<0.30`，因为 0.x 的次版本号就是破坏位）。`uv.lock` 不入库，
`uv sync` 按区间取最新；升级用 `uv lock --upgrade` 后跑一遍全量测试。

## 项目结构

```
src/vcatcher/
├─ cli.py            # Typer：capture / download / list / show / clean / config / panel / doctor
├─ config.py         # TOML 配置、点分路径读写、路径解析
├─ models.py         # MediaKind / TaskStatus / Segment / MediaTask
├─ store.py          # SQLite：tasks + task_logs
├─ doctor.py         # 环境自检（CLI 与面板共用）
├─ media/            # 纯离线：classify / hls / dash
├─ capture/          # browser / cdp / detector / injector(+probe.js) / proxy(+mitm_addon) / session
├─ download/         # client / limiter / progress / ffmpeg / pipeline / auto / cleanup / hls_crypto
└─ panel/            # FastAPI + 单页前端
```
