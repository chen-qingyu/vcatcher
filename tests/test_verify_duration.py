"""Final output duration is compared loosely with the playlist expectation."""

from typing import TYPE_CHECKING

from vcatcher.download.pipeline import TaskPipeline
from vcatcher.models import MediaKind, MediaTask, Segment

if TYPE_CHECKING:
    from support import Assets


def _task(*, seconds: float, end_list: bool = True) -> MediaTask:
    return MediaTask.create(
        f"https://cdn.example.com/verify/{seconds}.m3u8",
        MediaKind.HLS,
        segments=[
            Segment(idx=0, url="https://cdn.example.com/verify/0.ts", duration=seconds / 2),
            Segment(idx=1, url="https://cdn.example.com/verify/1.ts", duration=seconds / 2),
        ],
        extra={"hls": {"end_list": end_list}},
    )


def test_verify_warns_when_finished_duration_is_much_shorter_than_expected(
    media_assets: Assets, store, settings
) -> None:
    messages: list[tuple[str, str]] = []
    pipeline = TaskPipeline(store, settings, on_log=lambda level, message: messages.append((level, message)))
    task = _task(seconds=12.0)
    store.upsert_task(task)
    pipeline._verify(task, media_assets.clip)

    warnings = [message for level, message in messages if level == "WARNING"]
    assert any("明显短于预期" in message for message in warnings)
    assert task.extra["media_info"]["duration"] == 2.0


def test_verify_accepts_matching_duration_and_skips_live_or_tiny_rounding(
    media_assets: Assets, store, settings
) -> None:
    messages: list[tuple[str, str]] = []
    pipeline = TaskPipeline(store, settings, on_log=lambda level, message: messages.append((level, message)))
    for task in (_task(seconds=2.0), _task(seconds=3.5), _task(seconds=12.0, end_list=False)):
        store.upsert_task(task)
        pipeline._verify(task, media_assets.clip)

    assert not [message for level, message in messages if level == "WARNING"]
