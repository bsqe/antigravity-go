"""Typed REST and WebSocket protocol schemas shared by Bridge and agy_client."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


# ── Auth & Pairing ────────────────────────────────────────────────────────────


class PingResponse(BaseModel):
    ok: bool = True
    service: str = "antigravity-go-bridge"
    version: str
    hostName: str
    timestampMs: int


class PairRequest(BaseModel):
    pairingToken: str = Field(min_length=24, max_length=128)
    deviceName: str = Field(default="Mobile Device", min_length=1, max_length=80)
    platform: str = Field(default="unknown", max_length=32)


class PairResponse(BaseModel):
    deviceId: str
    deviceToken: str
    hostName: str
    version: str


class DeviceInfo(BaseModel):
    id: str
    name: str
    platform: str
    createdAtMs: int
    lastSeenAtMs: int
    revoked: bool = False


# ── Projects & Sessions ───────────────────────────────────────────────────────


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    path: str = Field(min_length=1, max_length=1024)


class ProjectInfo(BaseModel):
    id: str
    name: str
    path: str
    createdAtMs: int
    sessionCount: int = 0


class SessionCreate(BaseModel):
    projectId: str = Field(min_length=1, max_length=64)
    title: str = Field(default="New Conversation", min_length=1, max_length=200)
    model: str | None = Field(default=None, max_length=120)
    agentId: str | None = Field(default=None, max_length=64)


class SessionUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    model: str | None = Field(default=None, max_length=120)


class SessionInfo(BaseModel):
    id: str
    projectId: str
    projectName: str
    title: str
    agentId: str = "antigravity"
    model: str | None = None
    status: Literal["idle", "running", "error"] = "idle"
    lastSeq: int = 0
    sourceDesktopId: str | None = None
    createdAtMs: int
    updatedAtMs: int


# ── Multi-Agent Runtime Discovery ─────────────────────────────────────────────


class AgentCapabilities(BaseModel):
    streaming: bool = True
    thoughts: bool = True
    tools: bool = True
    images: bool = False
    resume: bool = True
    cancel: bool = True
    acp: bool = False


class AgentRuntimeInfo(BaseModel):
    id: str
    name: str
    shortLabel: str
    kind: Literal["sdk", "acp", "cli"]
    available: bool
    status: Literal["ready", "not_installed", "needs_auth", "error"]
    version: str | None = None
    executablePath: str | None = None
    detail: str = ""
    installHint: str = ""
    isDefault: bool = False
    capabilities: AgentCapabilities = Field(default_factory=AgentCapabilities)


# ── Messages & Attachments ────────────────────────────────────────────────────


class AttachmentInfo(BaseModel):
    id: str
    sessionId: str
    filename: str
    mimeType: str
    sizeBytes: int
    sha256: str
    createdAtMs: int


class ToolEventRecord(BaseModel):
    id: str
    name: str
    args: dict[str, Any] = Field(default_factory=dict)
    status: Literal["running", "completed", "error"] = "running"
    outputPreview: str | None = None


class MessageRecord(BaseModel):
    id: str
    sessionId: str
    turnId: str
    role: Literal["user", "assistant", "system"]
    content: str = ""
    thoughts: str = ""
    toolEvents: list[ToolEventRecord] = Field(default_factory=list)
    attachments: list[AttachmentInfo] = Field(default_factory=list)
    status: Literal["streaming", "completed", "cancelled", "error"] = "completed"
    errorMessage: str | None = None
    seq: int
    createdAtMs: int
    updatedAtMs: int


class MessagesPageResponse(BaseModel):
    sessionId: str
    messages: list[MessageRecord]
    hasMore: bool
    lastSeq: int


# ── Channels & Tunnels ────────────────────────────────────────────────────────


class ChannelEndpoint(BaseModel):
    kind: Literal["lan", "tailscale", "relay", "cloudflare"]
    label: str
    baseUrl: str
    available: bool = True
    detail: str | None = None


class ChannelsStatusResponse(BaseModel):
    hostName: str
    hostRole: Literal["primary", "standby"] = "primary"
    port: int
    pairingUri: str
    endpoints: list[ChannelEndpoint]
    tailscaleInstalled: bool
    cloudflaredInstalled: bool
    cloudflaredMode: Literal["off", "quick", "named"]
    cloudflaredRunning: bool
    hasNamedTunnelToken: bool
    frpcInstalled: bool = False
    relayEnabled: bool = False
    relayRunning: bool = False
    relayPublicUrl: str = ""


class TunnelConfigRequest(BaseModel):
    mode: Literal["off", "quick", "named"]
    token: str | None = None
    hostname: str | None = None


# ── Desktop Conversation Sync & Settings ──────────────────────────────────────


class DesktopArtifactInfo(BaseModel):
    name: str
    sizeBytes: int
    updatedAtMs: int
    summary: str | None = None


class DesktopConversationSummary(BaseModel):
    id: str
    title: str
    preview: str = ""
    turnCount: int = 0
    messageCount: int = 0
    stepCount: int = 0
    artifacts: list[DesktopArtifactInfo] = Field(default_factory=list)
    inferredProjectId: str | None = None
    inferredWorkspacePath: str | None = None
    linkedSessionId: str | None = None
    updatedAtMs: int


class DesktopConversationDetailResponse(BaseModel):
    summary: DesktopConversationSummary
    messages: list[MessageRecord] = Field(default_factory=list)


class DesktopContinueRequest(BaseModel):
    projectId: str = Field(min_length=1, max_length=64)
    reuseExisting: bool = True
    model: str | None = Field(default=None, max_length=120)


class DesktopContinueResponse(BaseModel):
    session: SessionInfo
    importedMessages: int = 0
    reused: bool = False


class DesktopSyncResponse(BaseModel):
    sessionId: str
    sourceDesktopId: str
    addedMessages: int = 0
    syncedStep: int = -1


class BridgeSettingsResponse(BaseModel):
    toolPolicy: Literal["read_only", "edit_files", "full"] = "read_only"
    defaultModel: str = ""
    defaultAgentId: str = "antigravity"
    desktopBrainDir: str = ""
    desktopSyncAvailable: bool = False


class BridgeSettingsUpdateRequest(BaseModel):
    toolPolicy: Literal["read_only", "edit_files", "full"] | None = None
    defaultModel: str | None = Field(default=None, max_length=120)
    defaultAgentId: str | None = Field(default=None, max_length=64)


# ── PC -> Cloud Standby Incremental Desktop Snapshot Sync ─────────────────────


class SyncedArtifactPayload(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    sha256: str = Field(min_length=16, max_length=128)
    content: str
    mtimeMs: int = 0


class SyncedConversationPayload(BaseModel):
    conversationId: str = Field(min_length=8, max_length=128)
    transcriptSha256: str | None = None
    transcriptJsonl: str | None = None
    transcriptMtimeMs: int = 0
    artifacts: list[SyncedArtifactPayload] = Field(default_factory=list)


class DesktopSnapshotPushRequest(BaseModel):
    sourceHost: str = Field(default="Desktop", max_length=120)
    conversations: list[SyncedConversationPayload] = Field(default_factory=list)


class DesktopSnapshotPushResponse(BaseModel):
    ok: bool = True
    updatedConversations: int = 0
    updatedFiles: int = 0
    skippedFiles: int = 0
    mirroredConversations: int = 0
    lastSyncedAtMs: int = 0


class CloudSyncStatusResponse(BaseModel):
    role: Literal["primary", "standby"] = "primary"
    brainDir: str
    mirroredConversations: int = 0
    lastSyncedAtMs: int = 0
    sourceHost: str = ""
    pushEnabled: bool = False
    pushTargetUrl: str = ""
    lastPushAtMs: int = 0
    lastPushError: str = ""


# ── Antigravity Hooks ─────────────────────────────────────────────────────────


class HookEventPayload(BaseModel):
    hookEventName: str
    conversationId: str | None = None
    cwd: str | None = None
    modelName: str | None = None
    toolCall: dict[str, Any] | None = None
    terminationReason: str | None = None
    error: str | None = None
    raw: dict[str, Any] = Field(default_factory=dict)


# ── WebSocket Envelopes ───────────────────────────────────────────────────────


class WsStreamEvent(BaseModel):
    type: Literal[
        "auth.ok",
        "auth.error",
        "pong",
        "session.subscribed",
        "turn.started",
        "thought.delta",
        "text.delta",
        "tool.call",
        "tool.result",
        "turn.done",
        "hook.event",
        "error",
    ]
    sessionId: str | None = None
    turnId: str | None = None
    messageId: str | None = None
    seq: int | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    timestampMs: int
