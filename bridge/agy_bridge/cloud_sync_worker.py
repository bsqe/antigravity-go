"""Background read-only incremental desktop conversation mirror (Home PC -> Cloud Standby)."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import logging
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .api.routes_sync import MAX_ARTIFACT_BYTES, MAX_TRANSCRIPT_BYTES, SAFE_ARTIFACT_NAME_RE
from .config import ConfigManager
from .desktop_sync import IGNORED_BRAIN_DIRS, SAFE_CONV_ID_RE
from .protocol import (
    DesktopSnapshotPushRequest,
    SyncedArtifactPayload,
    SyncedConversationPayload,
)
from .store import now_ms

logger = logging.getLogger(__name__)


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _bounded_transcript_bytes(raw: bytes) -> bytes:
    """Keep transcript within MAX_TRANSCRIPT_BYTES by preserving the most recent JSONL lines."""
    if len(raw) <= MAX_TRANSCRIPT_BYTES:
        return raw
    lines = raw.splitlines(keepends=True)
    kept: list[bytes] = []
    total = 0
    for line in reversed(lines):
        if total + len(line) > MAX_TRANSCRIPT_BYTES:
            break
        kept.append(line)
        total += len(line)
    kept.reverse()
    return b"".join(kept)


def collect_incremental_snapshot(
    brain_root: Path,
    *,
    source_host: str,
    max_conversations: int = 40,
    known_manifest: dict[str, dict[str, Any]] | None = None,
) -> tuple[DesktopSnapshotPushRequest, dict[str, dict[str, Any]]]:
    """Scan local desktop brain read-only and package ONLY new or changed text files.

    Never reads images, media, binaries, or credential files.
    Returns `(delta_request, next_manifest)`.
    """
    prev = known_manifest or {}
    next_manifest: dict[str, dict[str, Any]] = {
        k: {
            "transcriptSha256": v.get("transcriptSha256"),
            "artifacts": dict(v.get("artifacts") or {}),
        }
        for k, v in prev.items()
    }

    if not brain_root.is_dir():
        return DesktopSnapshotPushRequest(sourceHost=source_host, conversations=[]), next_manifest

    candidates: list[tuple[float, Path]] = []
    try:
        for entry in brain_root.iterdir():
            if not entry.is_dir():
                continue
            cid = entry.name
            if cid.lower() in IGNORED_BRAIN_DIRS or not SAFE_CONV_ID_RE.match(cid):
                continue
            t_path = entry / ".system_generated" / "logs" / "transcript.jsonl"
            if not t_path.is_file():
                continue
            try:
                mtime = t_path.stat().st_mtime
            except OSError:
                continue
            candidates.append((mtime, entry))
    except OSError:
        return DesktopSnapshotPushRequest(sourceHost=source_host, conversations=[]), next_manifest

    candidates.sort(key=lambda item: item[0], reverse=True)
    selected = candidates[: max(1, max_conversations)]

    delta_conversations: list[SyncedConversationPayload] = []

    for _, conv_dir in selected:
        cid = conv_dir.name
        prev_entry = prev.get(cid) or {}
        prev_t_hash = prev_entry.get("transcriptSha256")
        prev_art_hashes: dict[str, str] = dict(prev_entry.get("artifacts") or {})

        t_path = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
        send_t_hash: str | None = None
        send_t_text: str | None = None
        send_t_mtime_ms = 0
        new_t_hash = prev_t_hash

        try:
            st = t_path.stat()
            t_bytes = _bounded_transcript_bytes(t_path.read_bytes())
            t_hash = _sha256_bytes(t_bytes)
            new_t_hash = t_hash
            if t_hash != prev_t_hash:
                send_t_hash = t_hash
                send_t_text = t_bytes.decode("utf-8", errors="replace")
                send_t_mtime_ms = int(st.st_mtime * 1000)
        except OSError:
            continue

        send_artifacts: list[SyncedArtifactPayload] = []
        new_art_hashes = dict(prev_art_hashes)
        try:
            for item in conv_dir.iterdir():
                if not item.is_file() or not SAFE_ARTIFACT_NAME_RE.match(item.name):
                    continue
                try:
                    ast = item.stat()
                    if ast.st_size <= 0 or ast.st_size > MAX_ARTIFACT_BYTES:
                        continue
                    a_bytes = item.read_bytes()
                    a_hash = _sha256_bytes(a_bytes)
                    new_art_hashes[item.name] = a_hash
                    if prev_art_hashes.get(item.name) != a_hash:
                        send_artifacts.append(
                            SyncedArtifactPayload(
                                name=item.name,
                                sha256=a_hash,
                                content=a_bytes.decode("utf-8", errors="replace"),
                                mtimeMs=int(ast.st_mtime * 1000),
                            )
                        )
                except OSError:
                    continue
        except OSError:
            pass

        next_manifest[cid] = {
            "transcriptSha256": new_t_hash,
            "artifacts": new_art_hashes,
        }

        if send_t_text is not None or send_artifacts:
            delta_conversations.append(
                SyncedConversationPayload(
                    conversationId=cid,
                    transcriptSha256=send_t_hash,
                    transcriptJsonl=send_t_text,
                    transcriptMtimeMs=send_t_mtime_ms,
                    artifacts=send_artifacts,
                )
            )

    req = DesktopSnapshotPushRequest(sourceHost=source_host, conversations=delta_conversations)
    return req, next_manifest


def _http_fetch_manifest(target_url: str, sync_token: str, timeout_sec: float = 10.0) -> dict[str, dict[str, Any]]:
    url = f"{target_url.rstrip('/')}/api/v1/sync/manifest"
    req = urllib.request.Request(
        url,
        method="GET",
        headers={"X-Agy-Sync-Token": sync_token},
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    convs = data.get("conversations") if isinstance(data, dict) else {}
    return convs if isinstance(convs, dict) else {}


def _http_push_snapshot(
    target_url: str,
    sync_token: str,
    payload: DesktopSnapshotPushRequest,
    timeout_sec: float = 20.0,
) -> dict[str, Any]:
    url = f"{target_url.rstrip('/')}/api/v1/sync/desktop-snapshot"
    raw_json = payload.model_dump_json().encode("utf-8")
    compressed = gzip.compress(raw_json, compresslevel=6)
    req = urllib.request.Request(
        url,
        data=compressed,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Content-Encoding": "gzip",
            "X-Agy-Sync-Token": sync_token,
        },
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        return json.loads(resp.read().decode("utf-8"))


class CloudSyncWorker:
    """Periodically mirrors local desktop Antigravity transcripts to Cloud Standby."""

    def __init__(self, cfg_mgr: ConfigManager) -> None:
        self._cfg_mgr = cfg_mgr
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._manifest: dict[str, dict[str, Any]] | None = None
        self.last_push_at_ms: int = 0
        self.last_error: str = ""

    def start(self) -> None:
        cfg = self._cfg_mgr.config
        if not cfg.cloud_sync_enabled or not cfg.cloud_sync_target_url.strip() or not cfg.cloud_sync_token.strip():
            return
        if self._task is not None and not self._task.done():
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="agy-cloud-sync")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._task = None

    async def sync_once(self) -> dict[str, Any] | None:
        cfg = self._cfg_mgr.config
        target = cfg.cloud_sync_target_url.strip().rstrip("/")
        token = cfg.cloud_sync_token.strip()
        if not cfg.cloud_sync_enabled or not target or not token:
            return None

        brain_root = cfg.effective_desktop_brain_dir(self._cfg_mgr.data_dir)
        try:
            if self._manifest is None:
                self._manifest = await asyncio.to_thread(_http_fetch_manifest, target, token)

            delta_req, next_manifest = await asyncio.to_thread(
                collect_incremental_snapshot,
                brain_root,
                source_host=cfg.host_name,
                max_conversations=cfg.cloud_sync_max_conversations,
                known_manifest=self._manifest,
            )
            if not delta_req.conversations:
                self.last_error = ""
                return {"ok": True, "updatedConversations": 0, "updatedFiles": 0}

            res = await asyncio.to_thread(_http_push_snapshot, target, token, delta_req)
            self._manifest = next_manifest
            self.last_push_at_ms = now_ms()
            self.last_error = ""
            logger.info(
                "Cloud sync pushed %d conversation(s), %d file(s) -> %s",
                res.get("updatedConversations", 0),
                res.get("updatedFiles", 0),
                target,
            )
            return res
        except Exception as exc:
            self.last_error = str(exc)
            # Reset cached manifest on transport/auth error so next attempt re-handshakes cleanly
            self._manifest = None
            logger.warning("Cloud desktop sync attempt failed: %s", exc)
            return None

    async def _loop(self) -> None:
        # Short initial delay so Bridge HTTP server starts first
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=3.0)
            return
        except asyncio.TimeoutError:
            pass

        while not self._stop_event.is_set():
            await self.sync_once()
            interval = max(15, int(self._cfg_mgr.config.cloud_sync_interval_sec or 60))
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=float(interval))
            except asyncio.TimeoutError:
                continue
