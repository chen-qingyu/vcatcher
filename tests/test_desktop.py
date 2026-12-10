"""Desktop hand-off: quoting rules for the Windows file manager."""

import sys
from typing import TYPE_CHECKING

import pytest

from vcatcher import desktop

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.skipif(not sys.platform.startswith("win"), reason="Windows explorer syntax")
def test_reveal_quotes_only_the_path_not_the_switch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []
    monkeypatch.setattr("vcatcher.desktop.subprocess.Popen", lambda args, **_kwargs: calls.append(args))
    target = tmp_path / "带 空格 的文件.mp4"
    target.write_bytes(b"x")

    desktop.reveal_path(target, select=True)

    assert calls == [f'explorer /select,"{target}"']


@pytest.mark.skipif(not sys.platform.startswith("win"), reason="Windows explorer syntax")
def test_reveal_opens_the_folder_without_select(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []
    monkeypatch.setattr("vcatcher.desktop.subprocess.Popen", lambda args, **_kwargs: calls.append(args))

    desktop.reveal_path(tmp_path, select=False)

    assert calls == [f'explorer "{tmp_path}"']
