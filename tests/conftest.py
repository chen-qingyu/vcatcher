from typing import TYPE_CHECKING

import pytest
from support import Assets, available_channel, build_assets, ffmpeg_available

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolated VCATCHER_HOME plus a cwd so ./downloads resolves inside tmp."""
    base = tmp_path / "home"
    base.mkdir()
    monkeypatch.setenv("VCATCHER_HOME", str(base))
    monkeypatch.chdir(tmp_path)
    return base


@pytest.fixture
def settings(home: Path):  # noqa: ARG001 - requesting `home` applies the isolated env
    from vcatcher.config import load_settings

    loaded = load_settings()
    # Proxy capture is on by default for real use; tests must not depend on a
    # locally running Clash, so it is opt-in per test.
    loaded.capture.proxy.enabled = False
    # Drive whichever browser this machine actually has (bundled or system).
    loaded.capture.channel = available_channel() or loaded.capture.channel
    loaded.ensure_dirs()
    return loaded


@pytest.fixture
def store(settings):
    from vcatcher.store import Store

    return Store(settings.db_path)


@pytest.fixture(scope="session")
def media_assets(tmp_path_factory: pytest.TempPathFactory) -> Assets:
    """Real 2-second media files generated once per test session."""
    if not ffmpeg_available():
        pytest.skip("ffmpeg 未安装，跳过真实媒体测试")
    import shutil

    return build_assets(shutil.which("ffmpeg") or "ffmpeg", tmp_path_factory.mktemp("assets"))
