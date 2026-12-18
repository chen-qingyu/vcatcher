"""Configuration handling for vcatcher.

Configuration is a plain TOML file split into sections that map 1:1 to the
dataclasses below. Only local files are read/written; nothing leaves the machine.

Resolution order for the config file:
    1. explicit ``--config PATH``
    2. ``$VCATCHER_HOME/config.toml``
    3. platform default home (see :func:`_default_home`)
"""

import contextlib
import copy
import os
import re
import sys
import tempfile
import threading
import tomllib
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any
from urllib.parse import urlsplit

import tomli_w

if TYPE_CHECKING:
    from collections.abc import Iterator

APP_NAME = "vcatcher"

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _project_root() -> Path | None:
    """Return the source checkout root, or ``None`` for an installed copy."""
    for candidate in Path(__file__).resolve().parents:
        if (candidate / "pyproject.toml").is_file() and (candidate / "src" / APP_NAME).is_dir():
            return candidate
    return None


def _default_home() -> Path:
    """Return the data directory: ``VCATCHER_HOME``, else ``<project>/.vcatcher``, else OS default."""
    env_home = os.environ.get("VCATCHER_HOME")
    if env_home:
        return Path(env_home).expanduser()

    root = _project_root()
    if root is not None:
        return root / ".vcatcher"

    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming")
        return Path(base) / APP_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return (Path(xdg) if xdg else Path.home() / ".config") / APP_NAME


def _default_output_dir() -> str:
    """Default download directory: inside the data home, or the project root."""
    env_home = os.environ.get("VCATCHER_HOME")
    if env_home:
        return str(Path(env_home).expanduser() / "downloads")
    root = _project_root()
    if root is not None:
        return str(root / "downloads")
    return str(_default_home() / "downloads")


# Fixed internals: deliberately not configurable, they only ever need one value.
VIEWPORT = (1280, 800)
DOWNLOAD_TIMEOUT = 30.0
RETRY_BACKOFF = 1.5  # first retry delay, doubled on every further attempt
CHUNK_SIZE = 1 << 20
MERGE_EXTRA_ARGS = ["-c", "copy"]
MERGE_TIMEOUT = 3600.0
PROXY_PORTS = range(8081, 8092)
PANEL_HOST = "127.0.0.1"
# Windows ships Edge: it decodes H.264/AAC out of the box and behaves less like
# automation. Elsewhere the bundled Chromium is the only safe default.
DEFAULT_CHANNEL = "msedge" if sys.platform == "win32" else "chromium"


def upstream_mode(upstream: str) -> str:
    """Mitmproxy ``--mode`` value for the upstream (Clash) chain."""
    return f"upstream:{upstream}" if upstream else "regular"


class ConfigError(ValueError):
    """config.toml holds a key we do not know, or a value of the wrong type."""


_CONFIG_LOCK = threading.RLock()

#: URL settings that may embed proxy credentials and must never be echoed raw.
SENSITIVE_URL_SETTINGS = frozenset({"capture.proxy.upstream", "download.proxy"})
_URL_USERINFO_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/\s@]+@")


def redact_url_credentials(value: str) -> str:
    """Mask userinfo in every URL contained in ``value`` (log/API safe)."""
    return _URL_USERINFO_RE.sub(r"\1***@", value)


if os.name == "nt":  # pragma: no cover - platform specific
    import msvcrt

    def _lock_config_handle(handle: IO[bytes]) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)

    def _unlock_config_handle(handle: IO[bytes]) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

else:  # pragma: no cover - platform specific
    import fcntl

    def _lock_config_handle(handle: IO[bytes]) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)

    def _unlock_config_handle(handle: IO[bytes]) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def _config_file_lock(target: Path) -> Iterator[None]:
    """Blocking cross-process lock around a config read-modify-write."""
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(f".{target.name}.lock")
    handle = lock_path.open("a+b")
    try:
        _lock_config_handle(handle)
        yield
    finally:
        with contextlib.suppress(OSError):
            _unlock_config_handle(handle)
        handle.close()


@dataclass
class GeneralSettings:
    """Output directory, workspace path and segment retention."""

    output_dir: str = field(default_factory=_default_output_dir)
    # Empty string means "<home>/work".
    work_dir: str = ""
    keep_segments: bool = False


@dataclass
class ProxySettings:
    """mitmproxy sidecar: browser -> mitmproxy -> upstream (Clash) -> internet."""

    enabled: bool = True
    # Credentials, if any, go inside the URL: http://user:pass@host:port
    upstream: str = "http://127.0.0.1:7897"

    @property
    def upstream_mode(self) -> str:
        """``upstream:http://host:port`` or ``regular``."""
        return upstream_mode(self.upstream)


@dataclass
class CaptureSettings:
    """Browser capture: channel, listen window and auto-download thresholds."""

    headless: bool = False
    # chrome | msedge (system, H.264/AAC) | chromium (bundled, needs install).
    channel: str = DEFAULT_CHANNEL
    listen_seconds: float = 3600.0
    # Download a discovered task immediately: signed URLs expire in minutes.
    auto_download: bool = True
    # Only tasks this long, or this big, download themselves.
    auto_download_min_seconds: float = 60.0
    auto_download_min_size_mb: float = 3.0
    proxy: ProxySettings = field(default_factory=ProxySettings)


@dataclass
class DownloadSettings:
    """Transfer tuning: concurrency, retries and rate limiting."""

    concurrency: int = 4
    segment_workers: int = 4
    retries: int = 3
    # 0 disables throttling, otherwise KiB/s per task.
    rate_limit_kbps: int = 0
    # HTTP proxy for downloads; empty means "direct" (or the capture upstream).
    proxy: str = ""


@dataclass
class FFmpegSettings:
    """Location of the ffmpeg binary used for merging."""

    # Empty string means "find ffmpeg on PATH".
    path: str = ""


@dataclass
class PanelSettings:
    """Local web panel: listen port and browser auto-open."""

    port: int = 8765
    auto_open: bool = True


# User-facing sections, in display order (runtime fields like home are not listed).
CONFIG_SECTIONS = ("general", "capture", "download", "ffmpeg", "panel")

SETTING_HELP: dict[str, str] = {
    "general.output_dir": "成品保存目录。留空 = 项目下的 downloads；相对路径按启动时的工作目录解析。",
    "general.work_dir": "分片与合并中间文件目录，最占磁盘。留空 = 数据目录下的 work，可指到别的盘。",
    "general.keep_segments": ("合并成功后是否保留分片。默认删除以省磁盘；下载失败时分片总会保留，方便续传。"),
    "capture.headless": "无窗口运行浏览器。需要登录、过验证码或站点反爬严格时关掉。",
    "capture.channel": (
        "msedge（Windows 默认）/ chrome＝系统浏览器，自带 H.264/AAC 解码，更不容易被风控识别；"
        "chromium＝Playwright 自带，需先 playwright install chromium。"
    ),
    "capture.listen_seconds": "「开始识别」后自动停止监听的上限秒数；不会关闭浏览器。",
    "capture.auto_download": "识别到媒体就自动下载。签名或令牌会过期的站点建议开启。",
    "capture.auto_download_min_seconds": "时长达到该值（秒）的媒体才自动下载。",
    "capture.auto_download_min_size_mb": "大小达到该值（MiB）的媒体才自动下载；与时长满足其一即可。",
    "capture.proxy.enabled": (
        "用 mitmproxy 兜底抓包（浏览器 → mitmproxy → 上游代理），能抓到 CDP 看不到的请求。"
    ),
    "capture.proxy.upstream": (
        "上游代理地址，Clash Verge 默认 7897；需要认证时把 user:pass 写进 URL。端口不通会自动探测常见端口。"
    ),
    "download.concurrency": "同时下载几个任务。",
    "download.segment_workers": "单个 HLS/DASH 任务同时下载几个分片；长视频调大更有效。",
    "download.retries": "单个请求的失败重试次数（408/425/429/5xx 与网络错误；403 另有短重试与降速）。",
    "download.rate_limit_kbps": "限速，单位 KiB/s；0 = 不限速。",
    "download.proxy": "下载走哪个代理。留空 = 直连（抓包时复用实际生效的上游）。",
    "ffmpeg.path": "ffmpeg 可执行文件路径，留空 = 从 PATH 查找。",
    "panel.port": "面板端口，重启面板生效。",
    "panel.auto_open": "启动面板时自动用默认浏览器打开页面。",
}


@dataclass
class Settings:
    """Full runtime configuration plus resolved local paths."""

    general: GeneralSettings = field(default_factory=GeneralSettings)
    capture: CaptureSettings = field(default_factory=CaptureSettings)
    download: DownloadSettings = field(default_factory=DownloadSettings)
    ffmpeg: FFmpegSettings = field(default_factory=FFmpegSettings)
    panel: PanelSettings = field(default_factory=PanelSettings)

    home: Path = field(default_factory=_default_home)
    config_path: Path | None = None

    @property
    def db_path(self) -> Path:
        """Return the SQLite task database path."""
        return self.home / "tasks.db"

    @property
    def log_dir(self) -> Path:
        """Return the directory holding per-run log files."""
        return self.home / "logs"

    @property
    def profile_dir(self) -> Path:
        """Return the persistent browser profile directory."""
        return self.home / "profile"

    @property
    def output_dir(self) -> Path:
        """Return the resolved directory for finished downloads."""
        raw = self.general.output_dir
        return _expand(raw) if raw else _expand(_default_output_dir())

    @property
    def work_dir(self) -> Path:
        """Return the resolved directory for segments and merge scratch files."""
        raw = self.general.work_dir
        return _expand(raw) if raw else self.home / "work"

    @property
    def proxy_dir(self) -> Path:
        """Return the mitmproxy certificate and state directory."""
        return self.home / "proxy"

    @property
    def download_proxy(self) -> str:
        """Httpx proxy: downloads skip mitmproxy (TLS re-signing) and use the upstream."""
        if self.download.proxy:
            return self.download.proxy
        if not self.capture.proxy.enabled:
            return ""
        active = runtime_upstream(self)
        return self.capture.proxy.upstream if active is None else active

    def ensure_dirs(self) -> None:
        """Create every directory the runtime needs, if missing."""
        for path in (self.home, self.log_dir, self.profile_dir, self.work_dir):
            path.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)


def set_runtime_upstream(settings: Settings, upstream: str, owner: object) -> None:
    """Record the upstream actually used by a live capture without touching config."""
    settings.__dict__["_runtime_upstream"] = (owner, upstream)


def clear_runtime_upstream(settings: Settings, owner: object) -> None:
    """Clear the runtime upstream only if this owner still holds it."""
    current = settings.__dict__.get("_runtime_upstream")
    if current is not None and current[0] is owner:
        settings.__dict__.pop("_runtime_upstream", None)


def runtime_upstream(settings: Settings) -> str | None:
    """Return the effective capture upstream, or None when no capture owns it."""
    current = settings.__dict__.get("_runtime_upstream")
    return None if current is None else current[1]


def _expand(raw: str) -> Path:
    """Expand ``~`` and make relative paths absolute against the cwd."""
    return Path(raw).expanduser().resolve()


def _to_dict(settings: Settings) -> dict[str, Any]:
    """Return the settings as a TOML-ready dict without resolved runtime paths."""
    data = asdict(settings)
    data.pop("home", None)
    data.pop("config_path", None)
    return data


def setting_leaves(node: Any, prefix: str = "") -> Iterator[tuple[str, Any]]:
    """Flatten nested settings dataclasses into dotted paths and values."""
    for attribute in fields(node):
        value = getattr(node, attribute.name)
        path = f"{prefix}{attribute.name}"
        if is_dataclass(value):
            yield from setting_leaves(value, prefix=f"{path}.")
        else:
            yield path, value


def load_settings(path: Path | str | None = None) -> Settings:
    """Load config from disk, using defaults for keys the file does not set."""
    cfg_path = Path(path).expanduser().resolve() if path is not None else _default_home() / "config.toml"

    settings = Settings(home=cfg_path.parent, config_path=cfg_path)
    if not cfg_path.is_file():
        return settings

    try:
        with cfg_path.open("rb") as fh:
            raw = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{cfg_path.name} 解析失败：{exc}") from exc
    _merge(settings, raw)
    return settings


_MASKED_USERINFO_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\*+@")


def _settings_target(settings: Settings, path: Path | str | None = None) -> Path:
    raw = path or settings.config_path or settings.home / "config.toml"
    return Path(raw).expanduser().resolve()


def _write_settings_atomic(settings: Settings, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    # Never truncate the only good config in place: a crash or disk error
    # mid-write must leave the previous file intact.
    fd, temporary = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            tomli_w.dump(_to_dict(settings), fh)
            fh.flush()
            os.fsync(fh.fileno())
        Path(temporary).replace(target)
    except BaseException:
        with contextlib.suppress(OSError):
            Path(temporary).unlink()
        raise


def _copy_live_values(settings: Settings, fresh: Settings) -> None:
    for attribute in fields(settings):
        if attribute.name in {"home", "config_path"}:
            continue
        setattr(settings, attribute.name, copy.deepcopy(getattr(fresh, attribute.name)))


def _set_live_leaf(settings: Settings, dotted: str, value: Any) -> None:
    """Apply one already-validated value to the live Settings object."""
    parts = dotted.split(".")
    parent: Any = settings
    for part in parts[:-1]:
        parent = getattr(parent, part)
    setattr(parent, parts[-1], copy.deepcopy(value))


def save_settings(settings: Settings, path: Path | str | None = None) -> Path:
    """Write settings back to TOML (creating parent dirs as needed)."""
    target = _settings_target(settings, path)
    with _CONFIG_LOCK, _config_file_lock(target):
        _write_settings_atomic(settings, target)
    return target


def update_setting(settings: Settings, dotted: str, raw: str) -> Any:
    """Atomically persist one setting and apply the result to the live object.

    The config file is re-read under a cross-process lock and only this key is
    changed, so a panel's stale in-memory copy cannot overwrite edits made by
    the CLI. The live object is updated only after the atomic file write has
    succeeded, therefore an OSError leaves memory and disk on the old values.
    Re-posting the masked credentials returned by the API is a safe no-op.
    """
    target = _settings_target(settings)
    with _CONFIG_LOCK, _config_file_lock(target):
        fresh = load_settings(target)
        if dotted in SENSITIVE_URL_SETTINGS and isinstance(raw, str):
            current = dict(setting_leaves(fresh)).get(dotted)
            if isinstance(current, str) and raw == redact_url_credentials(current):
                return current
            if _MASKED_USERINFO_RE.search(raw):
                raise ValueError(f"{dotted} 不能把脱敏掩码保存为真实代理地址，请输入完整的新地址")
        applied = set_value(fresh, dotted, raw)
        _write_settings_atomic(fresh, target)
        _set_live_leaf(settings, dotted, applied)
        return applied


def reload_settings(settings: Settings) -> Settings:
    """Re-read the config file into the live instance, keeping its identity.

    The store, the panel and every running job hold this same object, so the
    values are copied in place instead of replacing it.
    """
    target = _settings_target(settings)
    with _CONFIG_LOCK, _config_file_lock(target):
        fresh = load_settings(target)
        _copy_live_values(settings, fresh)
    return settings


def _merge(target: Any, raw: dict[str, Any], prefix: str = "") -> None:
    """Recursively merge a TOML dict into dataclass instances.

    Unknown keys and wrong types raise :class:`ConfigError` carrying the dotted
    path, so a typo is reported instead of silently ignored.
    """
    if not is_dataclass(target):
        raise TypeError(f"cannot merge into {type(target)!r}")
    known = {f.name for f in fields(target)}
    for key, value in raw.items():
        path = f"{prefix}{key}"
        if key not in known:
            raise ConfigError(f"未知配置项：{path}")
        current = getattr(target, key)
        if is_dataclass(current):
            if not isinstance(value, dict):
                raise ConfigError(f"配置项 {path} 是一个分组，需要写成 [{path}]")
            _merge(current, value, prefix=f"{path}.")
            continue
        _merge_scalar(target, key, path, current, value)


def _merge_scalar(target: Any, key: str, path: str, current: Any, value: Any) -> None:
    """Validate one TOML value against the field's current type, then store it."""
    if isinstance(current, bool):
        if not isinstance(value, bool):
            raise ConfigError(f"配置项 {path} 需要布尔值")
    elif isinstance(current, int):
        if not isinstance(value, int) or isinstance(value, bool):
            raise ConfigError(f"配置项 {path} 需要整数")
    elif isinstance(current, float):
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ConfigError(f"配置项 {path} 需要数字")
        value = float(value)
    elif isinstance(current, list) and isinstance(value, list):
        value = list(value)
    elif isinstance(current, str) and isinstance(value, str):
        pass
    else:
        raise ConfigError(f"配置项 {path} 的值类型不正确")
    _validate_value(path, value)
    setattr(target, key, value)


_MAX_PORT = 65535
_BOUNDED_INTS = {
    "panel.port": (1, _MAX_PORT),
    "download.concurrency": (1, None),
    "download.segment_workers": (1, None),
    "download.retries": (0, None),
    "download.rate_limit_kbps": (0, None),
}
_NON_NEGATIVE_FLOATS = {
    "capture.listen_seconds": 0.0,
    "capture.auto_download_min_seconds": 0.0,
    "capture.auto_download_min_size_mb": 0.0,
}


def _validate_value(path: str, value: Any) -> None:
    """Reject values that would break a running component after a reload."""
    if path in _BOUNDED_INTS:
        low, high = _BOUNDED_INTS[path]
        if value < low or (high is not None and value > high):
            limit = f"{low}–{high}" if high is not None else f"≥{low}"
            raise ConfigError(f"配置项 {path} 超出允许范围（{limit}）：{value!r}")
    if path in _NON_NEGATIVE_FLOATS:
        limit = _NON_NEGATIVE_FLOATS[path]
        if value < limit or (path == "capture.listen_seconds" and value == 0):
            raise ConfigError(f"配置项 {path} 超出允许范围：{value!r}")
    if path == "capture.channel" and value not in {"chromium", "chrome", "msedge"}:
        raise ConfigError(f"配置项 {path} 只支持 chromium / chrome / msedge：{value!r}")
    if path in {"capture.proxy.upstream", "download.proxy"} and value:
        try:
            parsed = urlsplit(value)
            port = parsed.port
        except ValueError as exc:
            raise ConfigError(f"配置项 {path} 不是有效代理地址：{exc}") from exc
        if parsed.scheme.lower() not in {"http", "https", "socks5", "socks5h"} or not parsed.hostname:
            raise ConfigError(f"配置项 {path} 不是有效代理地址：{value!r}")
        if port is not None and not 1 <= port <= _MAX_PORT:
            raise ConfigError(f"配置项 {path} 端口超出范围：{value!r}")


# A dotted path needs at least a section and a field name.
_MIN_DOTTED_PARTS = 2


def set_value(settings: Settings, dotted: str, raw: str) -> Any:  # noqa: C901 - one branch per field type
    """Set a value by dotted path using the existing field type for coercion."""
    parts = dotted.split(".")
    if len(parts) < _MIN_DOTTED_PARTS:
        raise KeyError(dotted)
    parent: Any = settings
    for part in parts[:-1]:
        if not is_dataclass(parent) or part not in {f.name for f in fields(parent)}:
            raise KeyError(dotted)
        parent = getattr(parent, part)
    leaf = parts[-1]
    if not is_dataclass(parent) or leaf not in {f.name for f in fields(parent)}:
        raise KeyError(dotted)

    current = getattr(parent, leaf)
    if is_dataclass(current):
        raise ValueError(f"{dotted} 是一个配置分组，不能直接赋值")
    if isinstance(current, bool):
        lowered = raw.strip().lower()
        if lowered not in {"1", "0", "true", "false", "yes", "no", "on", "off"}:
            raise ValueError(f"{dotted} expects a boolean, got {raw!r}")
        value: Any = lowered in {"1", "true", "yes", "on"}
    elif isinstance(current, int):
        value = int(raw, 0)
    elif isinstance(current, float):
        value = float(raw)
    elif isinstance(current, list):
        value = [item.strip() for item in raw.split(",") if item.strip()]
    else:
        value = raw
    try:
        _validate_value(dotted, value)
    except ConfigError as exc:
        raise ValueError(str(exc)) from exc
    setattr(parent, leaf, value)
    return value
