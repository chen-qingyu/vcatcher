"""vcatcher command line interface."""

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

import typer
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from . import __version__
from .config import (
    CONFIG_SECTIONS,
    PANEL_HOST,
    SETTING_HELP,
    ConfigError,
    Settings,
    load_settings,
    redact_url_credentials,
    save_settings,
    setting_leaves,
    update_setting,
)
from .logging_setup import setup_logging
from .models import MediaKind, MediaTask, TaskStatus, human_duration, human_size, local_time
from .store import Store

console = Console()
logger = logging.getLogger("vcatcher.cli")

app = typer.Typer(
    name="vcatcher",
    help="视频捕手 · 本地网页视频流捕获与归档工具（仅本机使用）；不带子命令时启动本地面板",
    no_args_is_help=False,
    invoke_without_command=True,
    add_completion=False,
    rich_markup_mode="rich",
)
config_app = typer.Typer(help="查看 / 修改配置", no_args_is_help=False, invoke_without_command=True)
app.add_typer(config_app, name="config")


@dataclass
class AppContext:
    """Shared command context carrying settings and a lazily opened store."""

    settings: Settings
    verbose: bool = False
    log_file: Path | None = None
    _store: Store | None = None

    @property
    def store(self) -> Store:
        """Open the task store on first use."""
        if self._store is None:
            self._store = Store(self.settings.db_path)
        return self._store

    def bootstrap(self) -> None:
        """Prepare local directories and logging for a real command run."""
        if self.log_file is not None:
            return
        self.settings.ensure_dirs()
        self.log_file = setup_logging(self.settings, verbose=self.verbose)


def _app_ctx(ctx: typer.Context) -> AppContext:
    node: typer.Context | None = ctx
    while node is not None:
        if isinstance(node.obj, AppContext):
            return node.obj
        node = node.parent
    raise RuntimeError("application context missing")


def _fail(message: str, code: int = 1) -> typer.Exit:
    console.print(f"[red]错误：[/red]{message}")
    return typer.Exit(code)


@app.callback()
def main(
    ctx: typer.Context,
    config_path: Annotated[
        Path | None,
        typer.Option(
            "--config",
            "-c",
            metavar="PATH",
            help="指定配置文件（默认 $VCATCHER_HOME/config.toml）",
        ),
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="输出调试日志")] = False,
) -> None:
    """Load settings, or open the local panel when no subcommand is given."""
    try:
        settings = load_settings(config_path)
    except ConfigError as exc:
        raise _fail(f"配置文件有误：{exc}") from exc
    ctx.obj = AppContext(settings=settings, verbose=verbose)
    # The panel is the main entry point; ``vcatcher --help`` still lists commands.
    if ctx.invoked_subcommand is None:
        _run_panel(ctx)


@app.command("version")
def version_cmd() -> None:
    """显示版本信息。"""
    console.print(f"vcatcher {__version__}")


_EVENT_STYLE = {
    "info": "dim",
    "task": "green",
    "update": "cyan",
    "auto-start": "cyan",
    "auto-progress": "dim",
    "auto-done": "green",
    "auto-failed": "red",
    "auto-skipped": "yellow",
    "warning": "yellow",
    "error": "red",
    "done": "dim",
}
_EVENT_ICON = {
    "task": "+",
    "update": "↳",
    "auto-start": "↓",
    "auto-progress": "…",
    "auto-done": "✔",
    "auto-failed": "✘",
    "auto-skipped": "·",
    "warning": "!",
    "error": "✘",
}


def _recover_interrupted(store: Store, settings: Settings, note: str) -> None:
    """Recover tasks left active by a dead process before consuming queues."""
    from .download.pipeline import recover_interrupted_tasks

    recovered = recover_interrupted_tasks(store, settings)
    if recovered:
        console.print(f"[yellow]已恢复 {len(recovered)} 个上次中断的下载任务{note}[/yellow]")


def _render_capture_event(event: Any) -> None:
    """Print one capture session event (also used by `capture --json` consumers)."""
    style = _EVENT_STYLE.get(event.kind, "white")
    icon = _EVENT_ICON.get(event.kind, "")
    line = f"[{style}]{icon}[/{style}] " if icon else ""
    console.print(line + event.message, highlight=False)


@app.command()
def capture(  # noqa: PLR0913 - Typer 参数即 CLI 选项，不能合并为参数对象
    ctx: typer.Context,
    *,
    url: Annotated[str, typer.Argument(help="要打开的网页 URL")],
    headless: Annotated[bool | None, typer.Option("--headless/--headed", help="是否无头运行浏览器")] = None,
    seconds: Annotated[
        float | None, typer.Option("--seconds", "-s", help="监听时长（秒），默认取配置")
    ] = None,
    channel: Annotated[
        str | None,
        typer.Option(
            "--channel", help="浏览器通道：chromium / chrome / msedge（默认取配置，Windows 下为 msedge）"
        ),
    ] = None,
    proxy: Annotated[
        bool | None,
        typer.Option(
            "--proxy/--no-proxy",
            help="启用 mitmproxy 兜底抓包（浏览器 → mitmproxy → 上游代理）",
        ),
    ] = None,
    auto_download: Annotated[
        bool | None,
        typer.Option(
            "--auto-download/--no-auto-download",
            help="识别到可下载媒体后立即在后台下载（赶在签名失效前）",
        ),
    ] = None,
    open_only: Annotated[
        bool,
        typer.Option("--open-only", help="只打开浏览器不监听，回车后再开始识别（先登录/找页面）"),
    ] = False,
) -> None:
    """启动受控浏览器打开网页，监听并识别页面媒体资源。"""
    from .capture.session import CaptureOptions, CaptureSession

    if not url.lower().startswith(("http://", "https://")):
        raise _fail("URL 必须以 http:// 或 https:// 开头")

    app_ctx = _app_ctx(ctx)
    app_ctx.bootstrap()
    settings = app_ctx.settings
    store = app_ctx.store
    _recover_interrupted(store, settings, "，可继续自动下载。")

    session = CaptureSession(
        settings,
        store,
        CaptureOptions(
            url=url,
            headless=headless,
            channel=channel or "",
            seconds=seconds,
            use_proxy=proxy,
            auto_download=auto_download,
            start_armed=not open_only,
        ),
        on_event=_render_capture_event,
    )

    use_proxy = settings.capture.proxy.enabled if proxy is None else proxy
    listen = seconds if seconds is not None else settings.capture.listen_seconds
    auto = settings.capture.auto_download if auto_download is None else auto_download
    console.print(
        f"[cyan]{'打开浏览器' if open_only else '开始捕获'}[/cyan] {url}\n"
        f"[dim]监听上限 {_format_seconds(max(5.0, listen))} · 代理抓包{'开' if use_proxy else '关'}"
        f" · 自动下载{'开' if auto else '关'} · Ctrl+C 结束[/dim]"
    )

    try:
        session.start()
    except KeyboardInterrupt:
        session.stop()
        session.wait(10)
        console.print("\n[yellow]已中断[/yellow]")
        raise typer.Exit(130) from None
    if open_only:
        console.print(
            "[cyan]浏览器已打开[/cyan] 登录、找到播放页后按 [bold]回车[/bold] 开始识别（Ctrl+C 直接退出）"
        )
        try:
            input()
        except EOFError, KeyboardInterrupt:
            session.stop()
            session.wait(60)
            console.print("\n[yellow]未开始识别，已关闭浏览器。[/yellow]")
            return
        if not session.begin_capture():
            raise _fail("会话已结束，无法开始识别")
        console.print("[cyan]开始识别[/cyan] 请在浏览器里播放视频")
    try:
        session.wait()
    except KeyboardInterrupt:
        console.print("\n[yellow]正在停止监听…[/yellow][dim]（再按一次 Ctrl+C 立即退出）[/dim]")
        session.stop()
        try:
            # Wait for the whole video: closing the browser must not truncate a task.
            finished = session.wait()
        except KeyboardInterrupt:
            # A second Ctrl+C means "stop waiting": segments on disk can resume.
            console.print("\n[yellow]再次中断，立即退出（已下载的分片保留）[/yellow]")
            session.cancel_downloads()
            raise typer.Exit(130) from None
        if not finished:
            console.print("[yellow]自动下载未完成；已下载的分片可续传。[/yellow]")
    if session.state == "failed" and session.error:
        raise _fail(session.error)

    _print_capture_summary(store, session.task_ids, session.page_titles)


# Durations below this many seconds are shown in seconds instead of minutes.
_SECONDS_DISPLAY_LIMIT = 120


def _format_seconds(seconds: float) -> str:
    if seconds < _SECONDS_DISPLAY_LIMIT:
        return f"{seconds:.0f} 秒"
    return f"{seconds / 60:.0f} 分钟"


def _print_capture_summary(
    store: Store, task_ids: list[str], page_titles: dict[str, str] | None = None
) -> None:
    tasks = [task for task in (store.get_task(task_id) for task_id in task_ids) if task]
    if not tasks:
        console.print("[yellow]本次没有识别到媒体任务。[/yellow]")
        console.print("[dim]提示：确认视频已真正开始播放；稍等片刻再结束监听。[/dim]")
        return
    for task in tasks:
        if not task.title and page_titles and task.page_url in page_titles:
            task.title = page_titles[task.page_url]
            store.set_title(task.id, task.title)
    console.print(_tasks_table(tasks, f"本次捕获（{len(tasks)}）", show_created=False))
    console.print("[dim]查看详情：vcatcher show <ID>[/dim]")


@dataclass
class _DownloadOptions:
    """User-selected options for one download run (single task or waiting list)."""

    force: bool = False
    output_dir: Path | None = None
    keep_segments: bool | None = None
    quiet: bool = False


@app.command()
def download(  # noqa: PLR0913 - Typer 参数即 CLI 选项，不能合并为参数对象
    ctx: typer.Context,
    *,
    task_id: Annotated[str | None, typer.Argument(help="任务 ID（支持唯一前缀）；用 --all 时可省略")] = None,
    force: Annotated[bool, typer.Option("--force", "-f", help="忽略已完成状态，重新下载")] = False,
    output_dir: Annotated[Path | None, typer.Option("--output", "-o", help="覆盖输出目录")] = None,
    keep_segments: Annotated[
        bool | None,
        typer.Option("--keep-segments/--no-keep-segments", help="合并后是否保留分片"),
    ] = None,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="只输出最终结果")] = False,
    pending: Annotated[
        bool, typer.Option("--all", "-a", help="下载全部待下载与失败的任务（逐个进行）")
    ] = False,
) -> None:
    """下载并合并指定任务，或用 --all 处理全部待下载。"""
    from .download.pipeline import PipelineError

    app_ctx = _app_ctx(ctx)
    app_ctx.bootstrap()
    settings = app_ctx.settings
    store = app_ctx.store
    options = _DownloadOptions(force=force, output_dir=output_dir, keep_segments=keep_segments, quiet=quiet)

    _disable_download_proxy(settings)

    if pending:
        _download_pending(store, settings, options)
        return

    if not task_id:
        raise _fail("请给出任务 ID，或用 --all 下载全部待下载。")
    try:
        task = store.resolve_task(task_id)
    except (KeyError, ValueError) as exc:
        raise _fail(str(exc)) from None
    try:
        _download_one(store, settings, task, options)
    except PipelineError as exc:
        raise _fail(str(exc)) from None


def _disable_download_proxy(settings: Settings) -> None:
    """Fall back to a direct download when the configured upstream proxy is down."""
    # Clash may be off even though proxy capture is the default.
    if not settings.download_proxy:
        return
    from .capture.proxy import resolve_upstream

    if resolve_upstream(settings.capture.proxy, allow_detect=False):
        return
    console.print(
        f"[yellow]上游代理 {redact_url_credentials(settings.download_proxy)} 不可用，本次改为直连下载。[/yellow]"
    )
    settings.capture.proxy.enabled = False


def _download_pending(store: Store, settings: Settings, options: _DownloadOptions) -> None:
    """Download every waiting or failed task in turn, then report any failures."""
    from .download.pipeline import PipelineError

    _recover_interrupted(store, settings, "，可继续重试。")

    waitlist = [
        item
        for item in store.list_tasks(limit=500)
        if item.status in {TaskStatus.DISCOVERED, TaskStatus.READY, TaskStatus.FAILED}
        and item.extra.get("downloadable") is not False
        and item.kind is not MediaKind.BLOB
    ]
    if not waitlist:
        console.print("[dim]没有待下载的任务。[/dim]")
        return
    failed: list[str] = []
    for index, item in enumerate(waitlist, 1):
        console.print(f"[dim]── [{index}/{len(waitlist)}][/dim]")
        try:
            _download_one(store, settings, item, options)
        except PipelineError as exc:
            failed.append(f"{item.id}: {exc}")
    if failed:
        console.print(f"[red]{len(failed)} 个任务失败[/red]")
        for line in failed:
            console.print(f"[red]· {line}[/red]")
        raise typer.Exit(1)
    console.print(f"[green]全部完成（{len(waitlist)} 个任务）[/green]")


def _download_one(
    store: Store,
    settings: Settings,
    task: MediaTask,
    options: _DownloadOptions,
) -> None:
    """Download + merge a single task with a live progress bar."""
    from rich.progress import (
        BarColumn,
        DownloadColumn,
        Progress,
        TextColumn,
        TimeRemainingColumn,
        TransferSpeedColumn,
    )

    from .download.pipeline import TaskPipeline

    console.print(
        f"[bold]{task.id}[/bold] {task.kind.value} · {task.title or task.url}"
        + (f" · {task.segment_count} 分片" if task.is_playlist else "")
    )
    if task.extra.get("drm"):
        console.print("[yellow]注意：该任务被标记为 DRM 加密，通常无法成功下载。[/yellow]")

    progress = Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(bar_width=30),
        DownloadColumn(),
        TransferSpeedColumn(),
        TimeRemainingColumn(),
        console=console,
        transient=True,
        disable=options.quiet,
    )
    bar = progress.add_task("下载中", total=None)

    def on_progress(event: Any) -> None:
        if event.bytes_total:
            progress.update(bar, total=event.bytes_total)
        progress.update(
            bar,
            completed=max(event.bytes_done, 0),
            description=f"下载中 {event.completed}/{event.total}" if event.total else "下载中",
        )

    def on_log(level: str, message: str) -> None:
        if options.quiet:
            return
        style = {"WARNING": "yellow", "ERROR": "red"}.get(level, "dim")
        console.print(f"[{style}]· {message}[/{style}]")

    pipeline = TaskPipeline(
        store, settings, on_progress=None if options.quiet else on_progress, on_log=on_log
    )
    progress.start()
    interrupted = False
    try:
        outcome = pipeline.run(
            task,
            force=options.force,
            output_dir=options.output_dir,
            keep_segments=options.keep_segments,
        )
    except KeyboardInterrupt:
        interrupted = True
        raise typer.Exit(130) from None
    finally:
        progress.stop()
        if interrupted:
            # Leave the task resumable: the finished segments stay on disk.
            store.update_status(task.id, TaskStatus.READY, error="已中断，可续传")
            console.print("\n[yellow]已中断下载[/yellow]：已下载的分片保留，重跑同一任务会接着下。")

    if outcome.already_done:
        console.print(f"[green]已完成[/green] {outcome.output}")
        return
    console.print(f"[green]已保存[/green] {outcome.output}  [dim]{human_size(outcome.bytes)}[/dim]")


def _run_panel(ctx: typer.Context) -> None:
    """Serve the panel until interrupted, then report startup failures."""
    from .panel.app import serve

    app_ctx = _app_ctx(ctx)
    app_ctx.bootstrap()
    settings = app_ctx.settings
    listen_port = settings.panel.port
    console.print(
        f"[cyan]面板启动中[/cyan] http://{PANEL_HOST}:{listen_port}/  [dim]仅本机可访问 · Ctrl+C 停止[/dim]"
    )
    try:
        serve(settings, app_ctx.store, port=listen_port, open_browser=settings.panel.auto_open)
    except OSError as exc:
        raise _fail(
            f"端口 {listen_port} 无法监听：{exc}（用 `vcatcher config set panel.port` 换一个端口）"
        ) from None
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
        if code:
            raise _fail(f"面板启动失败（退出码 {code}），请查看上方错误或运行 `vcatcher doctor`") from None
    except KeyboardInterrupt:
        console.print("\n[yellow]面板已停止[/yellow]")


def _tasks_table(tasks: list[MediaTask], title: str, *, show_created: bool = True) -> Table:
    table = Table(title=title, show_lines=False, header_style="bold cyan")
    table.add_column("ID", style="bold", no_wrap=True)
    table.add_column("类型", no_wrap=True)
    table.add_column("状态", no_wrap=True)
    table.add_column("大小", justify="right", no_wrap=True)
    table.add_column("分片", justify="right", no_wrap=True)
    table.add_column("时长", justify="right", no_wrap=True)
    table.add_column("标题 / URL", overflow="fold", max_width=48)
    if show_created:
        table.add_column("创建时间", style="dim", no_wrap=True)
    for task in tasks:
        row = [
            task.id,
            task.kind.value,
            _status_text(task.status),
            human_size(task.size_bytes),
            str(task.segment_count) if task.is_playlist else "-",
            human_duration(task.effective_duration),
            task.title or task.url,
        ]
        if show_created:
            row.append(local_time(task.created_at, "%m-%d %H:%M"))
        table.add_row(*row)
    return table


@app.command("list")
def list_cmd(
    ctx: typer.Context,
    status: Annotated[str | None, typer.Option("--status", "-s", help="按状态过滤")] = None,
    kind: Annotated[str | None, typer.Option("--kind", "-k", help="按媒体类型过滤")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n", min=1, help="最多显示条数")] = 50,
    as_json: Annotated[bool, typer.Option("--json", help="以 JSON 输出（便于脚本处理）")] = False,
) -> None:
    """列出已识别的媒体任务。"""
    app_ctx = _app_ctx(ctx)
    app_ctx.bootstrap()

    parsed_status: TaskStatus | None = None
    if status:
        try:
            parsed_status = TaskStatus(status.lower())
        except ValueError:
            raise _fail(f"未知状态 {status!r}，可选：{', '.join(s.value for s in TaskStatus)}") from None

    tasks = app_ctx.store.list_tasks(status=parsed_status, kind=kind, limit=limit)
    if as_json:
        console.print_json(json.dumps([t.to_row() for t in tasks], ensure_ascii=False, default=str))
        return
    if not tasks:
        console.print("[dim]还没有识别到任何媒体任务。先运行 `vcatcher capture <url>`。[/dim]")
        return

    console.print(_tasks_table(tasks, f"媒体任务（{len(tasks)}）"))


@app.command()
def show(
    ctx: typer.Context,
    task_id: Annotated[str, typer.Argument(help="任务 ID（支持唯一前缀）")],
    logs: Annotated[int, typer.Option("--logs", "-l", min=0, help="显示最近 N 条任务日志")] = 20,
    as_json: Annotated[bool, typer.Option("--json", help="以 JSON 输出")] = False,
) -> None:
    """查看单个任务详情。"""
    app_ctx = _app_ctx(ctx)
    app_ctx.bootstrap()
    try:
        task = app_ctx.store.resolve_task(task_id)
    except (KeyError, ValueError) as exc:
        raise _fail(str(exc)) from None

    entries = app_ctx.store.logs(task.id, limit=logs) if logs else []
    if as_json:
        data = {"task": task.to_row(), "logs": entries}
        console.print_json(json.dumps(data, ensure_ascii=False, default=str))
        return

    console.print(_detail_panel(task))
    if entries:
        table = Table(title="任务日志", header_style="bold cyan")
        table.add_column("时间", style="dim")
        table.add_column("级别")
        table.add_column("内容", overflow="fold")
        for entry in entries:
            table.add_row(local_time(entry["ts"]), entry["level"], entry["message"])
        console.print(table)


@app.command()
def delete(
    ctx: typer.Context,
    task_ids: Annotated[list[str], typer.Argument(help="一个或多个任务 ID（支持唯一前缀）")],
    force: Annotated[
        bool, typer.Option("--force", "-f", help="正在下载的任务也删除（可能残留分片）")
    ] = False,
) -> None:
    """删除任务记录；已下载的成品与分片不会被删除。"""
    app_ctx = _app_ctx(ctx)
    app_ctx.bootstrap()
    store = app_ctx.store
    busy = {TaskStatus.DOWNLOADING, TaskStatus.MERGING}
    deleted: list[str] = []
    skipped: list[str] = []
    for raw in task_ids:
        try:
            task = store.resolve_task(raw)
        except (KeyError, ValueError) as exc:
            skipped.append(f"{raw}：{exc}")
            continue
        if task.status in busy and not force:
            skipped.append(f"{task.id}：正在下载中（加 --force 强制删除）")
            continue
        if store.delete_task(task.id):
            deleted.append(task.id)
        else:
            skipped.append(f"{task.id}：删除失败")
    for task_id in deleted:
        console.print(f"[green]已删除[/green] {task_id}")
    for line in skipped:
        console.print(f"[yellow]跳过[/yellow] {line}")
    if not deleted:
        raise typer.Exit(1)


@app.command("open")
def open_cmd(
    ctx: typer.Context,
    task_id: Annotated[str | None, typer.Argument(help="任务 ID（支持唯一前缀）")] = None,
    output_dir: Annotated[bool, typer.Option("--output-dir", help="打开成品输出目录")] = False,
    reveal: Annotated[bool, typer.Option("--reveal", help="在文件管理器里定位文件，而不是播放")] = False,
) -> None:
    """用系统默认程序打开成品，或在文件管理器里定位。"""
    from .desktop import open_path, reveal_path

    app_ctx = _app_ctx(ctx)
    app_ctx.bootstrap()
    settings = app_ctx.settings

    if output_dir:
        folder = settings.output_dir
        folder.mkdir(parents=True, exist_ok=True)
        reveal_path(folder, select=False)
        console.print(f"[green]已打开[/green] {folder}")
        return

    if not task_id:
        raise _fail("请给出任务 ID，或用 --output-dir 打开输出目录。")
    try:
        task = app_ctx.store.resolve_task(task_id)
    except (KeyError, ValueError) as exc:
        raise _fail(str(exc)) from None
    if not task.output_path:
        raise _fail(f"任务 {task.id} 还没有输出文件（先运行 vcatcher download {task.id}）")
    target = Path(task.output_path)
    if not target.exists():
        raise _fail(f"文件已不存在：{target}")
    if reveal:
        reveal_path(target, select=True)
        console.print(f"[green]已定位[/green] {target}")
        return
    try:
        open_path(target)
    except OSError as exc:
        raise _fail(f"无法打开：{exc}") from None
    console.print(f"[green]已打开[/green] {target}")


@app.command()
def clean(
    ctx: typer.Context,
    dry_run: Annotated[bool, typer.Option("--dry-run", "-n", help="只列出将删除的目录，不动磁盘")] = False,
    failed: Annotated[bool, typer.Option("--failed", help="同时清理失败/跳过任务的分片（不可续传）")] = False,
    completed: Annotated[bool, typer.Option("--completed", help="同时清理已完成任务保留的分片")] = False,
    everything: Annotated[bool, typer.Option("--all", help="清理除「正在下载」之外的全部工作目录")] = False,
) -> None:
    """清理工作目录：默认只删已不在数据库的旧任务分片。"""
    from .download.cleanup import apply_plan, build_plan, work_root

    app_ctx = _app_ctx(ctx)
    app_ctx.bootstrap()
    settings = app_ctx.settings
    store = app_ctx.store

    root = work_root(settings)
    if not root.is_dir():
        console.print(f"[dim]没有工作目录：{root}[/dim]")
        return

    plan = build_plan(settings, store, failed=failed, completed=completed, everything=everything)
    if plan.empty:
        console.print("[green]没有需要清理的工作目录。[/green]")
        if plan.keep:
            console.print(f"[dim]保留 {len(plan.keep)} 个：可用 --failed / --completed / --all 放宽。[/dim]")
        return

    table = Table(title="将删除的工作目录", header_style="bold cyan")
    table.add_column("任务")
    table.add_column("大小", justify="right")
    table.add_column("原因", overflow="fold")
    for entry in plan.remove:
        table.add_row(entry.path.name, human_size(entry.size), entry.reason)
    console.print(table)

    if dry_run:
        console.print(f"[yellow]--dry-run[/yellow] 可释放 {human_size(plan.total_bytes)}")
        return

    done = apply_plan(plan)
    console.print(f"[green]已删除 {len(done.remove)} 个目录，释放 {human_size(done.total_bytes)}[/green]")
    for entry in done.keep:
        if entry.reason.startswith("删除失败"):
            console.print(f"[red]{entry.path.name}[/red] {entry.reason}")


def _status_text(status: TaskStatus) -> Text:
    colors = {
        TaskStatus.DISCOVERED: "white",
        TaskStatus.READY: "cyan",
        TaskStatus.DOWNLOADING: "yellow",
        TaskStatus.MERGING: "magenta",
        TaskStatus.COMPLETED: "green",
        TaskStatus.FAILED: "red",
        TaskStatus.SKIPPED: "dim",
    }
    return Text(status.value, style=colors.get(status, "white"))


def _detail_panel(task: MediaTask) -> Panel:
    lines = [
        f"[bold]ID[/bold]        {task.id}",
        f"[bold]类型[/bold]      {task.kind.value}  ({task.mime or '未知 MIME'})",
        f"[bold]状态[/bold]      {task.status.value}",
        f"[bold]来源[/bold]      {task.source}",
        f"[bold]页面[/bold]      {task.page_url or '-'}",
        f"[bold]地址[/bold]      {task.url}",
        f"[bold]大小[/bold]      {human_size(task.size_bytes)}",
        f"[bold]分片[/bold]      {task.segment_count if task.is_playlist else '-'}",
        f"[bold]时长[/bold]      {human_duration(task.effective_duration)}",
        f"[bold]输出[/bold]      {task.output_path or '-'}",
        f"[bold]创建[/bold]      {local_time(task.created_at)}",
        f"[bold]更新[/bold]      {local_time(task.updated_at)}",
    ]
    if task.error:
        lines.append(f"[bold]错误[/bold]      [red]{task.error}[/red]")
    return Panel("\n".join(lines), title=f"任务 {task.id}", border_style="cyan", expand=False)


@config_app.callback()
def config_main(ctx: typer.Context) -> None:
    """不带子命令时显示当前配置。"""
    if ctx.invoked_subcommand is not None:
        return
    app_ctx = _app_ctx(ctx)
    _print_config(app_ctx.settings)


@config_app.command("set")
def config_set(
    ctx: typer.Context,
    key: Annotated[str, typer.Argument(help="点分路径，例如 download.concurrency")],
    value: Annotated[str, typer.Argument(help="新值")],
) -> None:
    """修改并保存一个配置项。"""
    app_ctx = _app_ctx(ctx)
    try:
        applied = update_setting(app_ctx.settings, key, value)
    except KeyError:
        raise _fail(f"未知配置项 {key!r}（用 `vcatcher config` 查看可用的点分路径）") from None
    except ValueError as exc:
        raise _fail(str(exc)) from None
    except OSError as exc:
        raise _fail(f"保存配置失败：{exc}") from None
    path = app_ctx.settings.config_path or (app_ctx.settings.home / "config.toml")
    shown = redact_url_credentials(applied) if isinstance(applied, str) else applied
    console.print(f"[green]已更新[/green] {key} = {shown!r}  →  {path}")


@config_app.command("path")
def config_path_cmd(ctx: typer.Context) -> None:
    """显示配置文件、数据库、日志与输出目录的位置。"""
    app_ctx = _app_ctx(ctx)
    settings = app_ctx.settings
    table = Table(show_header=False, box=None)
    table.add_column(style="bold")
    table.add_column(overflow="fold")
    table.add_row("配置文件", str(settings.config_path))
    table.add_row("数据目录", str(settings.home))
    table.add_row("任务库", str(settings.db_path))
    table.add_row("日志目录", str(settings.log_dir))
    table.add_row("分片工作目录", str(settings.work_dir))
    table.add_row("输出目录", str(settings.output_dir))
    table.add_row("浏览器 profile", str(settings.profile_dir))
    table.add_row("代理数据", str(settings.proxy_dir))
    console.print(table)


@config_app.command("init")
def config_init(ctx: typer.Context, force: Annotated[bool, typer.Option("--force")] = False) -> None:
    """把当前配置写入磁盘（默认配置即可用）。"""
    app_ctx = _app_ctx(ctx)
    target = app_ctx.settings.config_path or (app_ctx.settings.home / "config.toml")
    if target.exists() and not force:
        raise _fail(f"配置文件已存在：{target}（加 --force 覆盖）")
    path = save_settings(app_ctx.settings)
    console.print(f"[green]已写入[/green] {path}")


SECTION_TITLES = {
    "general": "通用",
    "capture": "捕获",
    "download": "下载",
    "ffmpeg": "合并",
    "panel": "面板",
}


def _print_config(settings: Settings) -> None:
    console.print(f"[dim]配置文件[/dim] {settings.config_path}")
    for section in CONFIG_SECTIONS:
        table = Table(
            title=SECTION_TITLES.get(section, section),
            title_justify="left",
            title_style="bold",
            header_style="bold cyan",
            box=box.SIMPLE_HEAD,
        )
        table.add_column("配置项", no_wrap=True)
        table.add_column("值", overflow="fold")
        table.add_column("说明", overflow="fold", style="dim")
        for path, value in setting_leaves(getattr(settings, section), prefix=f"{section}."):
            shown = redact_url_credentials(value) if isinstance(value, str) else value
            table.add_row(path.removeprefix(f"{section}."), repr(shown), SETTING_HELP.get(path, ""))
        console.print(table)


@app.command()
def doctor(ctx: typer.Context) -> None:
    """自检：Python、ffmpeg、Playwright、mitmproxy、上游代理、目录与任务库。"""
    from .doctor import run_checks

    app_ctx = _app_ctx(ctx)
    app_ctx.bootstrap()
    checks = run_checks(app_ctx.settings, app_ctx.store)

    table = Table(title="vcatcher 自检", header_style="bold cyan")
    table.add_column("项目")
    table.add_column("结果")
    table.add_column("详情", overflow="fold")
    styles = {"ok": "[green]OK[/green]", "warn": "[yellow]WARN[/yellow]", "fail": "[red]FAIL[/red]"}
    for check in checks:
        table.add_row(check.name, styles.get(check.status, check.status), check.detail)
    console.print(table)
    console.print(f"[dim]日志：{app_ctx.log_file}[/dim]")
    if any(not check.ok for check in checks):
        raise typer.Exit(1)


def run() -> None:
    """Console entry point: turn a stray Ctrl+C into a clean exit."""
    try:
        app()
    except KeyboardInterrupt:
        console.print("\n[yellow]已中断[/yellow]")
        raise SystemExit(130) from None


if __name__ == "__main__":  # pragma: no cover
    run()
