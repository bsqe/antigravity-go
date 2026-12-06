"""Cloud-side endpoints receiving read-only incremental desktop conversation mirrors."""

from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import os
import re
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status

from ..auth import get_config_manager, require_device_auth
from ..config import ConfigManager
from ..desktop_sync import IGNORED_BRAIN_DIRS, SAFE_CONV_ID_RE
from ..protocol import (
    CloudSyncStatusResponse,
    DesktopSnapshotPushRequest,
    DesktopSnapshotPushResponse,
)
from ..store import DeviceRecord, now_ms

router = APIRouter(prefix="/api/v1/sync", tags=["sync"])

SAFE_ARTIFACT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.md$")
MAX_PUSH_BODY_BYTES = 32 * 1024 * 1024  # 32 MB decompressed limit
MAX_TRANSCRIPT_BYTES = 4 * 1024 * 1024  # 4 MB per transcript
MAX_ARTIFACT_BYTES = 512 * 1024  # 512 KB per .md artifact


def _require_sync_token(
    x_agy_sync_token: str | None = Header(default=None, alias="X-Agy-Sync-Token"),
    cfg_mgr: ConfigManager = Depends(get_config_manager),
) -> None:
    expected = cfg_mgr.config.effective_sync_secret()
    provided = (x_agy_sync_token or "").strip()
    if not expected or not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-Agy-Sync-Token",
        )


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _atomic_write_bytes(target: Path, data: bytes, *, mtime_ms: int = 0) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, target)
    if mtime_ms > 0:
        ts = mtime_ms / 1000.0
        try:
            os.utime(target, (ts, ts))
        except OSError:
            pass


def _build_manifest(brain_root: Path) -> dict[str, dict[str, Any]]:
    manifest: dict[str, dict[str, Any]] = {}
    if not brain_root.is_dir():
        return manifest
    try:
        entries = list(brain_root.iterdir())
    except OSError:
        return manifest

    for conv_dir in entries:
        if not conv_dir.is_dir():
            continue
        cid = conv_dir.name
        if cid.lower() in IGNORED_BRAIN_DIRS or not SAFE_CONV_ID_RE.match(cid):
            continue
        transcript_path = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
        t_hash: str | None = None
        if transcript_path.is_file():
            try:
                t_hash = _sha256_bytes(transcript_path.read_bytes())
            except OSError:
                t_hash = None
        artifacts: dict[str, str] = {}
        try:
            for item in conv_dir.iterdir():
                if item.is_file() and SAFE_ARTIFACT_NAME_RE.match(item.name):
                    try:
                        artifacts[item.name] = _sha256_bytes(item.read_bytes())
                    except OSError:
                        pass
        except OSError:
            pass
        if t_hash is not None or artifacts:
            manifest[cid] = {"transcriptSha256": t_hash, "artifacts": artifacts}
    return manifest


def _read_sync_meta(brain_root: Path) -> dict[str, Any]:
    meta_path = brain_root / ".sync_meta.json"
    if not meta_path.is_file():
        return {}
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


@router.get("/manifest")
async def get_sync_manifest(
    _: None = Depends(_require_sync_token),
    cfg_mgr: ConfigManager = Depends(get_config_manager),
) -> dict[str, Any]:
    brain_root = cfg_mgr.config.effective_desktop_brain_dir(cfg_mgr.data_dir)
    manifest = _build_manifest(brain_root)
    return {"conversations": manifest, "mirroredConversations": len(manifest)}


@router.post("/desktop-snapshot", response_model=DesktopSnapshotPushResponse)
async def push_desktop_snapshot(
    request: Request,
    _: None = Depends(_require_sync_token),
    cfg_mgr: ConfigManager = Depends(get_config_manager),
) -> DesktopSnapshotPushResponse:
    raw_body = await request.body()
    if request.headers.get("content-encoding", "").strip().lower() == "gzip":
        try:
            raw_body = gzip.decompress(raw_body)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid gzip payload: {exc}",
            ) from exc

    if len(raw_body) > MAX_PUSH_BODY_BYTES:
        raise HTTPException(
            status_code=413,
            detail="Desktop snapshot payload exceeds 32 MB limit",
        )

    try:
        payload = DesktopSnapshotPushRequest.model_validate_json(raw_body)
    except Exception as exc:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid snapshot payload: {exc}",
        ) from exc

    brain_root = cfg_mgr.config.effective_desktop_brain_dir(cfg_mgr.data_dir)
    brain_root.mkdir(parents=True, exist_ok=True)
    brain_root_resolved = brain_root.resolve()

    updated_convs = 0
    updated_files = 0
    skipped_files = 0

    for conv in payload.conversations:
        cid = conv.conversationId.strip()
        if cid.lower() in IGNORED_BRAIN_DIRS or not SAFE_CONV_ID_RE.match(cid):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid conversationId: {cid}",
            )
        conv_dir = (brain_root_resolved / cid).resolve()
        try:
            conv_dir.relative_to(brain_root_resolved)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Conversation path escapes brain root",
            ) from exc

        conv_changed = False

        if conv.transcriptJsonl is not None:
            t_bytes = conv.transcriptJsonl.encode("utf-8")
            if len(t_bytes) > MAX_TRANSCRIPT_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"Transcript too large for {cid}",
                )
            t_path = (conv_dir / ".system_generated" / "logs" / "transcript.jsonl").resolve()
            t_path.relative_to(conv_dir)
            new_hash = _sha256_bytes(t_bytes)
            existing_hash = _sha256_bytes(t_path.read_bytes()) if t_path.is_file() else None
            if existing_hash == new_hash:
                skipped_files += 1
            else:
                _atomic_write_bytes(t_path, t_bytes, mtime_ms=conv.transcriptMtimeMs)
                updated_files += 1
                conv_changed = True

        for art in conv.artifacts:
            aname = art.name.strip()
            if not SAFE_ARTIFACT_NAME_RE.match(aname):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Unsupported artifact filename (only top-level .md allowed): {aname}",
                )
            a_bytes = art.content.encode("utf-8")
            if len(a_bytes) > MAX_ARTIFACT_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"Artifact too large: {aname}",
                )
            a_path = (conv_dir / aname).resolve()
            a_path.relative_to(conv_dir)
            new_hash = _sha256_bytes(a_bytes)
            existing_hash = _sha256_bytes(a_path.read_bytes()) if a_path.is_file() else None
            if existing_hash == new_hash:
                skipped_files += 1
            else:
                _atomic_write_bytes(a_path, a_bytes, mtime_ms=art.mtimeMs)
                updated_files += 1
                conv_changed = True

        if conv_changed:
            updated_convs += 1

    ts = now_ms()
    mirrored_count = len(_build_manifest(brain_root_resolved))
    meta = {
        "lastSyncedAtMs": ts,
        "sourceHost": payload.sourceHost,
        "mirroredConversations": mirrored_count,
    }
    _atomic_write_bytes(
        brain_root_resolved / ".sync_meta.json",
        json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"),
    )
    return DesktopSnapshotPushResponse(
        ok=True,
        updatedConversations=updated_convs,
        updatedFiles=updated_files,
        skippedFiles=skipped_files,
        mirroredConversations=mirrored_count,
        lastSyncedAtMs=ts,
    )


@router.get("/status", response_model=CloudSyncStatusResponse)
async def get_sync_status(
    request: Request,
    _: DeviceRecord = Depends(require_device_auth),
    cfg_mgr: ConfigManager = Depends(get_config_manager),
) -> CloudSyncStatusResponse:
    cfg = cfg_mgr.config
    brain_root = cfg.effective_desktop_brain_dir(cfg_mgr.data_dir)
    meta = _read_sync_meta(brain_root)
    mirrored = len(_build_manifest(brain_root)) if cfg.host_role == "standby" else 0
    worker = getattr(request.app.state, "cloud_sync_worker", None)
    return CloudSyncStatusResponse(
        role=cfg.host_role,
        brainDir=str(brain_root),
        mirroredConversations=mirrored,
        lastSyncedAtMs=int(meta.get("lastSyncedAtMs") or 0),
        sourceHost=str(meta.get("sourceHost") or ""),
        pushEnabled=cfg.cloud_sync_enabled,
        pushTargetUrl=cfg.cloud_sync_target_url.strip().rstrip("/"),
        lastPushAtMs=worker.last_push_at_ms if worker is not None else 0,
        lastPushError=worker.last_error if worker is not None else "",
    )
