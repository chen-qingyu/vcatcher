"""Turn wire observations into deduplicated, enriched media tasks.

HLS/DASH manifests are fetched and parsed on discovery, so a task already knows
its segments, duration, DRM status and audio track before it is downloaded.
"""

import logging
from itertools import chain
from typing import TYPE_CHECKING

import httpx

from ..config import DEFAULT_USER_AGENT, DOWNLOAD_TIMEOUT, Settings
from ..media.classify import MANIFEST_KINDS, is_wrapped_hls_candidate, looks_like_segment
from ..media.dash import ManifestError, parse_manifest, select_representation
from ..media.hls import (
    PlaylistError,
    Variant,
    parse_playlist,
    select_audio_rendition,
    select_variant,
)
from ..media.wrapped import (
    DEFAULT_MAX_DECODED_BYTES,
    DEFAULT_MAX_ENCODED_BYTES,
    PNG_SIGNATURE,
    iter_unwrap_png,
)
from ..models import MediaKind, MediaTask, TaskStatus, human_size, make_task_id
from .proxy import resolve_download_proxy

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from ..store import Store
    from .cdp import MediaObservation
    from .injector import BlobInfo, MediaElement, ProbeSnapshot

logger = logging.getLogger("vcatcher.detector")

# A long duration on a tiny file means an ad or a preview, not the real video.
_AD_DURATION_SECONDS = 300
_AD_SIZE_BYTES = 2 * 1024 * 1024


class ManifestFetcher:
    """Fetch a playlist with the request headers observed in the browser."""

    def __init__(self, timeout: float = 20.0, user_agent: str = "", proxy: str = "") -> None:
        """Store the timeout, user agent and download proxy to use."""
        self.timeout = timeout
        self.user_agent = user_agent
        self.proxy = proxy

    def fetch(self, url: str, headers: dict[str, str]) -> str:
        """Fetch ``url`` as bounded text, unwrapping a PNG ``roUd`` stream if present."""
        request_headers = _prepare_headers(headers, self.user_agent)
        with (
            httpx.Client(
                timeout=self.timeout,
                follow_redirects=True,
                headers=request_headers,
                proxy=self.proxy or None,
            ) as client,
            client.stream("GET", url) as response,
        ):
            response.raise_for_status()
            chunks = response.iter_bytes()
            head = bytearray()
            for chunk in chunks:
                if not chunk:
                    continue
                head.extend(chunk)
                if len(head) >= len(PNG_SIGNATURE):
                    break
            combined = chain((bytes(head),), chunks)
            if bytes(head).startswith(PNG_SIGNATURE):
                decoded = b"".join(
                    iter_unwrap_png(
                        combined,
                        max_encoded_bytes=DEFAULT_MAX_ENCODED_BYTES,
                        max_decoded_bytes=DEFAULT_MAX_DECODED_BYTES,
                    )
                )
                return decoded.decode("utf-8-sig")
            return _read_manifest_text(combined)


def _read_manifest_text(chunks: Iterable[bytes]) -> str:
    """Accumulate plain manifest text with a hard encoded-size cap."""
    data = bytearray()
    for chunk in chunks:
        if not chunk:
            continue
        if len(data) + len(chunk) > DEFAULT_MAX_ENCODED_BYTES:
            raise ValueError(f"播放列表响应超过大小上限（{DEFAULT_MAX_ENCODED_BYTES} 字节）")
        data.extend(chunk)
    return bytes(data).decode("utf-8-sig")


def _prepare_headers(headers: dict[str, str], user_agent: str = "") -> dict[str, str]:
    """Keep auth-relevant headers, drop hop-by-hop / range headers."""
    prepared: dict[str, str] = {}
    for key, value in headers.items():
        name = key.lower()
        if not value or name.startswith(":"):
            continue
        if name in {"range", "content-length", "host", "connection", "accept-encoding"}:
            continue
        prepared[name] = value
    if user_agent and "user-agent" not in prepared:
        prepared["user-agent"] = user_agent
    return prepared


def _parse_cookie_header(raw: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in raw.split(";"):
        name, _, value = part.strip().partition("=")
        if name:
            cookies[name] = value
    return cookies


class MediaDetector:
    """Stateful detector shared by one capture session."""

    def __init__(
        self,
        store: Store,
        settings: Settings,
        *,
        on_new: Callable[[MediaTask], None] | None = None,
        on_update: Callable[[MediaTask], None] | None = None,
        fetcher: ManifestFetcher | None = None,
    ) -> None:
        """Wire the detector to its store, settings and callbacks."""
        self.store = store
        self.settings = settings
        self.on_new = on_new
        self.on_update = on_update
        self.fetcher = fetcher or ManifestFetcher(
            timeout=DOWNLOAD_TIMEOUT,
            user_agent=DEFAULT_USER_AGENT,
            proxy=resolve_download_proxy(settings),
        )
        # Proxy events carry no page context; the capture loop keeps this fresh.
        self.current_page_url = ""
        self.current_title = ""
        self.session_ids: list[str] = []
        self._variant_index: dict[str, str] = {}
        self._manifest_task_ids: list[str] = []
        self._known_manifest_pages: set[str] = self._load_known_manifest_pages()
        # DRM can be detected before any task exists for a page.
        self._drm_pages: dict[str, list[str]] = {}
        # Likewise the player's duration, which auto-download uses as a filter.
        # Only durations measured from the element actually playing that URL
        # are attributable; a page-level number also matches ad creatives.
        self._url_durations: dict[str, float] = {}
        self._probe_seen: set[tuple[str, str]] = set()

    def handle(self, obs: MediaObservation) -> MediaTask | None:
        """Turn one observation into a task, merging it into a known one if possible."""
        if obs.kind is None:
            return None
        self._seed_page_context(obs)
        if obs.kind is MediaKind.BLOB:
            return self._handle_blob(obs)
        if self._is_tracked_fragment(obs.url, obs.page_url):
            return None
        prefetched: str | None = None
        if obs.kind is MediaKind.HLS and is_wrapped_hls_candidate(obs.url):
            prefetched = self._fetch_wrapped_manifest(obs)
            if prefetched is None:
                return None
        resolved = self._resolve_existing(obs)
        if resolved is not None:
            return resolved

        task, is_new = self._load_or_create_task(obs)
        self._merge(task, obs)
        self._prepare_task(task, is_new=is_new, prefetched=prefetched)
        self._apply_page_signals(task)
        self._publish(task, obs, is_new=is_new)
        return task

    def _seed_page_context(self, obs: MediaObservation) -> None:
        """Fill in the page URL and title the proxy events do not carry."""
        if not obs.page_url:
            obs.page_url = self.current_page_url
        if not obs.title:
            obs.title = self.current_title

    def _resolve_existing(self, obs: MediaObservation) -> MediaTask | None:
        """Return the task that already owns this URL, if there is one."""
        owner = self._variant_index.get(obs.url)
        if owner:
            task = self.store.get_task(owner)
            if task is not None:
                if obs.url not in {task.url, task.extra.get("variant_url")}:
                    alt = task.extra.setdefault("alt_renditions", [])
                    if isinstance(alt, list) and obs.url not in alt:
                        alt.append(obs.url)
                self._merge(task, obs)
                self.store.upsert_task(task)
                return task

        # Players often start on a rendition we did not pick; fold it in.
        return self._merge_alternate_rendition(obs)

    def _merge_alternate_rendition(self, obs: MediaObservation) -> MediaTask | None:
        """Fold an unselected rendition into the manifest task that owns it."""
        related = self._find_alternate_rendition(obs.url, obs.page_url)
        if related is None:
            return None
        self._variant_index[obs.url] = related.id
        renditions = related.extra.setdefault("alt_renditions", [])
        if isinstance(renditions, list) and obs.url not in renditions:
            renditions.append(obs.url)
        self._merge(related, obs)
        self.store.upsert_task(related)
        return related

    def _load_or_create_task(self, obs: MediaObservation) -> tuple[MediaTask, bool]:
        """Load the task for this URL or build an empty one."""
        task_id = make_task_id(obs.url)
        task = self.store.get_task(task_id)
        if task is not None:
            return task, False
        task = MediaTask(
            id=task_id,
            url=obs.url,
            kind=obs.kind,
            source=obs.source,
        )
        return task, True

    def _fetch_wrapped_manifest(self, obs: MediaObservation) -> str | None:
        """Fetch a wrapped candidate and keep only a verified HLS manifest."""
        try:
            text = self.fetcher.fetch(obs.url, obs.headers)
            playlist = parse_playlist(text, obs.url)
        except (httpx.HTTPError, PlaylistError, ValueError, OSError) as exc:
            logger.debug("not a wrapped HLS manifest %s: %s", obs.url, exc)
            return None
        if not playlist.segments and not playlist.is_master:
            return None
        return text

    def _prepare_task(self, task: MediaTask, *, is_new: bool, prefetched: str | None = None) -> None:
        """Enrich a manifest task, or mark a complete media file ready."""
        if task.kind in MANIFEST_KINDS and not task.segments and not task.extra.get("enrich_failed"):
            if is_new:
                # Insert first: enrichment writes task_logs rows (FK to tasks).
                self.store.upsert_task(task)
            self._enrich(task, prefetched=prefetched)
        elif not task.is_playlist and task.status is TaskStatus.DISCOVERED:
            task.status = TaskStatus.READY

        if task.kind in MANIFEST_KINDS and task.segments:
            self._absorb_mse_placeholders(task)

    def _apply_page_signals(self, task: MediaTask) -> None:
        """Attach the page's DRM and duration knowledge to the task."""
        for page in self._associated_pages(task):
            drm_signals = self._drm_pages.get(page)
            if drm_signals is not None and not task.extra.get("drm"):
                task.extra["drm"] = True
                task.extra["drm_signals"] = drm_signals
        self._apply_duration(task)

    def _publish(self, task: MediaTask, obs: MediaObservation, *, is_new: bool) -> None:
        """Persist the task and tell the front end what changed."""
        self.store.upsert_task(task)
        self._track(task)
        if is_new:
            self.store.add_log(task.id, f"识别到 {task.kind.value} 媒体（来源 {obs.source}）")
            self._emit(self.on_new, task)
        else:
            self._emit(self.on_update, task)

    def _merge(self, task: MediaTask, obs: MediaObservation) -> None:  # noqa: C901 - observation metadata merge
        if obs.mime and not task.mime:
            task.mime = obs.mime
        if obs.page_url:
            if not task.page_url:
                task.page_url = obs.page_url
            elif obs.page_url != task.page_url:
                # Keep the first page as the canonical owner, but remember
                # every page that reused this URL so probe signals from any of
                # them still reach the task (the title stays the first one).
                pages = task.extra.get("page_urls")
                known = list(pages) if isinstance(pages, list) else []
                for page in (task.page_url, obs.page_url):
                    if page not in known:
                        known.append(page)
                task.extra["page_urls"] = known
                if task.kind in MANIFEST_KINDS:
                    self._known_manifest_pages.update(known)
        if obs.title and not task.title:
            task.title = obs.title
        # A playlist's byte size is not the media size; only whole files count.
        if obs.size_bytes and task.kind not in MANIFEST_KINDS:
            task.size_bytes = obs.size_bytes
        if obs.source == "blob":
            task.source = "blob"
        sources = task.extra.setdefault("sources", [])
        if isinstance(sources, list) and obs.source and obs.source not in sources:
            sources.append(obs.source)
        task.headers.update(obs.headers)
        cookie_header = task.headers.get("cookie")
        if cookie_header:
            task.cookies.update(_parse_cookie_header(cookie_header))
        task.extra.setdefault("resource_type", obs.resource_type)

    def _enrich(self, task: MediaTask, *, prefetched: str | None = None) -> None:
        try:
            text = prefetched if prefetched is not None else self.fetcher.fetch(task.url, task.headers)
            if task.kind is MediaKind.HLS:
                self._enrich_hls(task, text)
            else:
                self._enrich_dash(task, text)
        except (httpx.HTTPError, PlaylistError, ManifestError, ValueError, OSError) as exc:
            task.extra["enrich_failed"] = True
            task.extra["enrich_error"] = str(exc)[:300]
            self.store.add_log(task.id, f"解析播放列表失败：{exc}", "WARNING")
            logger.info("playlist parse failed for %s: %s", task.url, exc)
            return

        if task.extra.get("drm"):
            message = "检测到 DRM 加密，可能无法下载"
            self.store.add_log(task.id, message, "WARNING")
            logger.warning("%s: %s", task.id, message)
        task.status = TaskStatus.READY
        task.error = ""
        self._known_manifest_pages.add(task.page_url)
        self._known_manifest_pages.add(task.url)
        if task.id not in self._manifest_task_ids:
            self._manifest_task_ids.append(task.id)
        self.store.add_log(
            task.id,
            f"已解析 {task.segment_count} 个分片"
            + (f"，时长 {task.duration_seconds:.1f}s" if task.duration_seconds else ""),
        )

    def _enrich_hls(self, task: MediaTask, text: str) -> None:  # noqa: C901 - variant/audio enrichment
        playlist = parse_playlist(text, task.url)
        task.extra["variants"] = [
            {
                "bandwidth": variant.bandwidth,
                "resolution": list(variant.resolution) if variant.resolution else None,
                "uri": variant.uri,
            }
            for variant in playlist.variants
        ]
        audio_rendition = None
        if playlist.is_master:
            variant = select_variant(playlist)
            task.extra["master_url"] = task.url
            task.extra["variant"] = variant.label
            task.extra["variant_url"] = variant.uri
            media_text = self.fetcher.fetch(variant.uri, task.headers)
            media = parse_playlist(media_text, variant.uri)
            self._variant_index[variant.uri] = task.id
            self._known_manifest_pages.add(variant.uri)
            if variant.audio_group:
                audio_rendition = select_audio_rendition(playlist, group_id=variant.audio_group)
        else:
            media = playlist

        task.segments = media.segments
        task.size_bytes = None
        task.extra.pop("init_url", None)
        task.extra.pop("init_range", None)
        first_map = media.init_segments[0] if media.init_segments else media.init_segment
        if first_map is not None:
            task.extra["init_url"] = first_map.url
            if first_map.byte_range is not None:
                task.extra["init_range"] = list(first_map.byte_range)
        task.extra["hls"] = {
            "target_duration": media.target_duration,
            "media_sequence": media.media_sequence,
            "end_list": media.end_list,
            "warnings": media.warnings,
        }
        if media.has_drm:
            task.extra["drm"] = True
        task.extra.pop("audio", None)
        if audio_rendition is not None and audio_rendition.uri:
            audio_text = self.fetcher.fetch(audio_rendition.uri, task.headers)
            audio_playlist = parse_playlist(audio_text, audio_rendition.uri)
            audio_info: dict[str, object] = {
                "id": audio_rendition.group_id or audio_rendition.name or "audio",
                "label": audio_rendition.name or audio_rendition.group_id or "audio",
                "language": audio_rendition.language,
                "channels": audio_rendition.channels,
                "uri": audio_rendition.uri,
                "segments": [segment.to_dict() for segment in audio_playlist.segments],
                "duration": audio_playlist.total_duration,
                "media_sequence": audio_playlist.media_sequence,
                "end_list": audio_playlist.end_list,
                "warnings": audio_playlist.warnings,
            }
            audio_map = (
                audio_playlist.init_segments[0]
                if audio_playlist.init_segments
                else audio_playlist.init_segment
            )
            if audio_map is not None:
                audio_info["init_url"] = audio_map.url
                if audio_map.byte_range is not None:
                    audio_info["init_range"] = list(audio_map.byte_range)
            task.extra["audio"] = audio_info
            if audio_playlist.has_drm:
                task.extra["drm"] = True
        if playlist.is_master:
            self._absorb_variant_tasks(task, playlist.variants)

    def _absorb_variant_tasks(self, task: MediaTask, variants: list[Variant]) -> None:
        """Fold leaf media-playlist tasks into the master that declares them."""
        for variant in variants:
            uri = str(variant.uri)
            self._variant_index[uri] = task.id
            self._known_manifest_pages.add(uri)
            leaf_id = make_task_id(uri)
            if leaf_id == task.id:
                continue
            leaf = self.store.get_task(leaf_id)
            if leaf is None or leaf.kind is not MediaKind.HLS or leaf.extra.get("master_url"):
                continue
            if leaf.status not in {TaskStatus.DISCOVERED, TaskStatus.READY, TaskStatus.FAILED}:
                continue
            was_tracked = leaf.id in self.session_ids
            leaf.status = TaskStatus.SKIPPED
            leaf.error = f"同一媒体已由 master 任务 {task.id} 接管"
            leaf.extra["merged_into"] = task.id
            self.store.delete_task(leaf.id)
            if leaf.id in self.session_ids:
                self.session_ids.remove(leaf.id)
            if leaf.id in self._manifest_task_ids:
                self._manifest_task_ids.remove(leaf.id)
            task.extra.setdefault("absorbed_leaf_tasks", []).append(leaf.id)
            if was_tracked:
                # Lets the session/auto-downloader withdraw the stale leaf
                # candidate while the master becomes the single owner.
                self._emit(self.on_update, leaf)

    def _enrich_dash(self, task: MediaTask, text: str) -> None:
        manifest = parse_manifest(text, task.url)
        task.extra["live"] = manifest.is_live
        task.extra["representations"] = [
            {
                "id": rep.id,
                "kind": rep.kind,
                "bandwidth": rep.bandwidth,
                "height": rep.height,
                "codecs": rep.codecs,
            }
            for rep in manifest.representations
        ]
        try:
            rep = select_representation(manifest, "video")
        except ManifestError:
            rep = select_representation(manifest)
        task.extra["representation"] = rep.label
        task.segments = rep.segments
        task.size_bytes = None
        task.extra.pop("init_url", None)
        task.extra.pop("init_range", None)
        if rep.init_url:
            task.extra["init_url"] = rep.init_url

        audios = manifest.audio_representations
        if audios:
            audio = max(audios, key=lambda item: item.bandwidth)
            task.extra["audio"] = {
                "id": audio.id,
                "label": audio.label,
                "init_url": audio.init_url,
                "segments": [seg.to_dict() for seg in audio.segments],
                "duration": audio.total_duration,
            }
        else:
            task.extra.pop("audio", None)
        if manifest.has_drm:
            task.extra["drm"] = True
        if manifest.warnings:
            task.extra.setdefault("manifest_warnings", []).extend(manifest.warnings)

    def _handle_blob(self, obs: MediaObservation) -> MediaTask:
        task_id = make_task_id(f"{obs.page_url}|{obs.url}")
        task = self.store.get_task(task_id)
        if task is None:
            task = MediaTask(
                id=task_id,
                url=obs.url,
                kind=MediaKind.BLOB,
                source="blob",
                mime=obs.mime,
                page_url=obs.page_url,
                title=obs.title,
                status=TaskStatus.SKIPPED,
                error=self._blob_error(obs.page_url),
            )
            task.extra["downloadable"] = False
            task.headers.update(obs.headers)
            self.store.upsert_task(task)
            self.store.add_log(task.id, "发现 blob 媒体地址，暂不可直接下载", "WARNING")
            self._track(task)
            self._emit(self.on_new, task)
        return task

    def _blob_error(self, page_url: str) -> str:
        if self._page_manifest_tasks(page_url):
            return "blob: 由清单分片拼接而成，请下载同页面的 HLS/DASH 任务"
        return "blob: URL 无法直接下载（未能找到可下载的清单）"

    def ingest_probe(self, snapshot: ProbeSnapshot, page_url: str, title: str = "") -> list[MediaTask]:
        """Fold page-probe results into tasks. Returns tasks that changed."""
        if not page_url:
            return []

        touched: list[MediaTask] = []
        signals = snapshot.drm_signals
        if signals:
            touched.extend(self._mark_page_drm(page_url, signals))

        codecs = snapshot.codecs
        if codecs:
            touched.extend(self._annotate_page(page_url, codecs, snapshot))
        touched.extend(self._record_duration(page_url, snapshot))

        for blob_url, info in snapshot.mse_blobs.items():
            task = self._upsert_mse_task(blob_url, info, page_url, title, snapshot)
            if task is not None:
                touched.append(task)
        return _unique(touched)

    def _mark_page_drm(self, page_url: str, signals: list[str]) -> list[MediaTask]:
        first_time = page_url not in self._drm_pages
        self._drm_pages[page_url] = signals
        touched: list[MediaTask] = []
        for task in self._page_tasks(page_url):
            if task.extra.get("drm"):
                continue
            task.extra["drm"] = True
            task.extra["drm_signals"] = signals
            self.store.upsert_task(task)
            if first_time:
                self.store.add_log(task.id, f"检测到 DRM（{', '.join(signals)}），可能无法下载", "WARNING")
            touched.append(task)
        if first_time and not touched:
            logger.info("DRM detected on %s before any task: %s", page_url, signals)
        return touched

    def _annotate_page(self, page_url: str, codecs: list[str], snapshot: ProbeSnapshot) -> list[MediaTask]:
        touched: list[MediaTask] = []
        for task in self._page_tasks(page_url):
            changed = False
            if not task.extra.get("mse"):
                task.extra["mse"] = True
                changed = True
            if task.extra.get("mse_codecs") != codecs:
                task.extra["mse_codecs"] = codecs
                changed = True
            if snapshot.appended_bytes and not task.extra.get("mse_appended_bytes"):
                task.extra["mse_appended_bytes"] = snapshot.appended_bytes
                changed = True
            if changed:
                self.store.upsert_task(task)
                touched.append(task)
        return touched

    def _record_duration(self, page_url: str, snapshot: ProbeSnapshot) -> list[MediaTask]:
        """Remember what the player says the media is long (used by auto-download)."""
        measured: dict[str, float] = {}
        for element in snapshot.elements:
            url = element.active_url
            duration = element.duration or 0.0
            if not url or url.startswith("blob:") or duration < 1:
                continue
            measured[url] = max(measured.get(url, 0.0), round(duration, 3))
        if not measured:
            return []
        self._url_durations.update(measured)
        touched: list[MediaTask] = []
        for task in self._page_tasks(page_url):
            if self._apply_duration(task, measured.get(task.url)):
                self.store.upsert_task(task)
                touched.append(task)
        return touched

    def _apply_duration(self, task: MediaTask, duration: float | None = None) -> bool:
        if duration is None:
            duration = self._url_durations.get(task.url)
        if not duration or task.kind is MediaKind.BLOB:
            return False
        # A playlist already knows its own length; the page element describes
        # the main video, which is usually not the 6-second ad manifest.
        if task.is_playlist and task.duration_seconds:
            return False
        # A two-hour page cannot be a sub-2 MiB file: that is an ad, a preview
        # or a fragment. Reusing the page duration makes it pass auto-download
        # thresholds and shows up as a full-length video in the panel.
        if task.size_bytes and task.size_bytes < _AD_SIZE_BYTES and duration > _AD_DURATION_SECONDS:
            return False
        if task.extra.get("probe_duration") == duration:
            return False
        task.extra["probe_duration"] = round(duration, 3)
        return True

    def _upsert_mse_task(
        self,
        blob_url: str,
        info: BlobInfo,
        page_url: str,
        title: str,
        snapshot: ProbeSnapshot,
    ) -> MediaTask | None:
        manifest_tasks = self._page_manifest_tasks(page_url)
        if manifest_tasks:
            # The real media is already known; just record that it was played
            # through MSE and which blob it used.
            owner = manifest_tasks[0]
            if owner.extra.get("mse_blob") != blob_url:
                owner.extra["mse_blob"] = blob_url
                owner.extra["mse"] = True
                if snapshot.codecs:
                    owner.extra["mse_codecs"] = snapshot.codecs
                self.store.upsert_task(owner)
            return owner

        key = (page_url, blob_url)
        if key in self._probe_seen:
            return None
        self._probe_seen.add(key)

        task_id = make_task_id(f"{page_url}|{blob_url}|mse")
        existing = self.store.get_task(task_id)
        if existing is not None:
            return None

        element = self._element_for(snapshot, blob_url)
        task = MediaTask(
            id=task_id,
            url=blob_url,
            kind=MediaKind.BLOB,
            source="mse",
            mime=info.type,
            page_url=page_url,
            title=title,
            status=TaskStatus.SKIPPED,
            error="MSE 流没有可直接下载的地址（页面未暴露清单），已记录以便排查",
        )
        task.extra.update(
            {
                "downloadable": False,
                "mse": True,
                "mse_codecs": snapshot.codecs,
                "mse_source": info.mse_id,
                "mse_appended_bytes": snapshot.appended_bytes,
            }
        )
        if element is not None:
            task.extra["mse_resolution"] = [element.width, element.height]
            if element.duration:
                task.extra["mse_duration"] = round(element.duration, 3)
        if page_url in self._drm_pages:
            task.extra["drm"] = True
            task.extra["drm_signals"] = self._drm_pages[page_url]

        self.store.upsert_task(task)
        self.store.add_log(
            task.id,
            "页面通过 MediaSource 播放但不暴露清单：" + ", ".join(snapshot.codecs or ["未知编码"]),
            "WARNING",
        )
        self._track(task)
        self._emit(self.on_new, task)
        return task

    def _absorb_mse_placeholders(self, manifest_task: MediaTask) -> None:
        """Fold MSE placeholder tasks into the manifest task that replaces them.

        The page probe can spot the ``blob:`` sink before the manifest request
        arrives; once we know the real stream, the placeholder is redundant.
        """
        placeholders = {
            placeholder.id: placeholder
            for page in self._associated_pages(manifest_task)
            for placeholder in self._page_tasks(page)
        }
        for placeholder in placeholders.values():
            if (
                placeholder.id == manifest_task.id
                or placeholder.source != "mse"
                or placeholder.kind is not MediaKind.BLOB
            ):
                continue
            manifest_task.extra["mse"] = True
            manifest_task.extra["mse_blob"] = placeholder.url
            codecs = placeholder.extra.get("mse_codecs")
            if codecs:
                manifest_task.extra["mse_codecs"] = codecs
            self.store.delete_task(placeholder.id)
            self.session_ids.remove(placeholder.id)
            self.store.add_log(manifest_task.id, "blob/MSE 占位任务已合并到本任务（同一播放器实例）")
            logger.debug("merged MSE placeholder %s into %s", placeholder.id, manifest_task.id)

    @staticmethod
    def _element_for(snapshot: ProbeSnapshot, blob_url: str) -> MediaElement | None:
        for element in snapshot.elements:
            if element.active_url == blob_url:
                return element
        return None

    def _page_tasks(self, page_url: str) -> list[MediaTask]:
        tasks: list[MediaTask] = []
        for task_id in self.session_ids:
            task = self.store.get_task(task_id)
            if task is not None and self._belongs_to_page(task, page_url):
                tasks.append(task)
        return tasks

    def _page_manifest_tasks(self, page_url: str) -> list[MediaTask]:
        tasks: list[MediaTask] = []
        for task_id in self._manifest_task_ids:
            task = self.store.get_task(task_id)
            if (
                task is not None
                and self._belongs_to_page(task, page_url)
                and task.kind in MANIFEST_KINDS
                and task.segments
            ):
                tasks.append(task)
        return tasks

    @staticmethod
    def _belongs_to_page(task: MediaTask, page_url: str) -> bool:
        if task.page_url == page_url:
            return True
        pages = task.extra.get("page_urls")
        return isinstance(pages, list) and page_url in pages

    @staticmethod
    def _associated_pages(task: MediaTask) -> list[str]:
        pages: list[str] = []
        if task.page_url:
            pages.append(task.page_url)
        extra = task.extra.get("page_urls")
        if isinstance(extra, list):
            for page in extra:
                if isinstance(page, str) and page and page not in pages:
                    pages.append(page)
        return pages

    def _track(self, task: MediaTask) -> None:
        if task.id not in self.session_ids:
            self.session_ids.append(task.id)

    def _find_alternate_rendition(self, url: str, page_url: str) -> MediaTask | None:
        for task_id in self._manifest_task_ids:
            task = self.store.get_task(task_id)
            if task is None or not self._belongs_to_page(task, page_url):
                continue
            for variant in task.extra.get("variants") or []:
                if isinstance(variant, dict) and variant.get("uri") == url:
                    return task
        return None

    def _is_tracked_fragment(self, url: str, page_url: str) -> bool:
        if not looks_like_segment(url):
            return False
        return page_url in self._known_manifest_pages

    def _load_known_manifest_pages(self) -> set[str]:
        """Seed session state from previous runs.

        Re-capturing the same page must not create a second task for the
        rendition the player happens to request first, so the variant index and
        the manifest task list are rebuilt from the database.
        """
        pages: set[str] = set()
        for kind in ("hls", "dash"):
            for task in self.store.list_tasks(kind=kind, limit=200):
                pages.update(MediaDetector._associated_pages(task))
                if task.segments and task.id not in self._manifest_task_ids:
                    self._manifest_task_ids.append(task.id)
                for variant in task.extra.get("variants") or []:
                    uri = variant.get("uri") if isinstance(variant, dict) else None
                    if uri and uri not in self._variant_index:
                        self._variant_index[str(uri)] = task.id
        return pages

    def _emit(self, callback: Callable[[MediaTask], None] | None, task: MediaTask) -> None:
        if callback is None:
            return
        try:
            callback(task)
        except Exception:
            logger.debug("detector callback failed", exc_info=True)


def _unique(tasks: list[MediaTask]) -> list[MediaTask]:
    """Collapse duplicates to the newest object, keeping first-seen order."""
    order: list[str] = []
    latest: dict[str, MediaTask] = {}
    for task in tasks:
        if task.id not in latest:
            order.append(task.id)
        latest[task.id] = task
    return [latest[task_id] for task_id in order]


def summarize_task(task: MediaTask) -> str:
    """One-line description used by the capture console output."""
    parts = [task.kind.value]
    if task.extra.get("variant"):
        parts.append(str(task.extra["variant"]))
    elif task.extra.get("representation"):
        parts.append(str(task.extra["representation"]))
    if task.extra.get("mse"):
        parts.append("MSE")
    if task.extra.get("drm"):
        parts.append("DRM")
    if task.segment_count:
        parts.append(f"{task.segment_count} 分片")
    if task.size_bytes:
        parts.append(human_size(task.size_bytes))
    return " · ".join(parts)
