/// Strongly-typed protocol models matching `bridge/agy_bridge/protocol.py`.
enum ChannelKind {
  lan,
  tailscale,
  relay,
  cloudflare;

  static ChannelKind fromWire(String raw) {
    switch (raw.toLowerCase()) {
      case 'tailscale':
        return ChannelKind.tailscale;
      case 'relay':
        return ChannelKind.relay;
      case 'cloudflare':
        return ChannelKind.cloudflare;
      default:
        return ChannelKind.lan;
    }
  }

  String get wire => name;

  String get shortLabel {
    switch (this) {
      case ChannelKind.lan:
        return 'LAN';
      case ChannelKind.tailscale:
        return 'TS';
      case ChannelKind.relay:
        return 'SRV';
      case ChannelKind.cloudflare:
        return 'CF';
    }
  }
}

class ChannelEndpoint {
  const ChannelEndpoint({
    required this.kind,
    required this.label,
    required this.baseUrl,
    this.available = true,
    this.detail,
  });

  final ChannelKind kind;
  final String label;
  final String baseUrl;
  final bool available;
  final String? detail;

  factory ChannelEndpoint.fromJson(Map<String, dynamic> json) {
    return ChannelEndpoint(
      kind: ChannelKind.fromWire((json['kind'] ?? json['k'] ?? 'lan').toString()),
      label: (json['label'] ?? json['l'] ?? 'Endpoint').toString(),
      baseUrl: (json['baseUrl'] ?? json['u'] ?? '').toString().replaceAll(RegExp(r'/+$'), ''),
      available: json['available'] is bool ? json['available'] as bool : true,
      detail: json['detail']?.toString(),
    );
  }

  Map<String, dynamic> toJson() => {
        'kind': kind.wire,
        'label': label,
        'baseUrl': baseUrl,
        'available': available,
        if (detail != null) 'detail': detail,
      };
}

class HostProfile {
  const HostProfile({
    required this.id,
    required this.name,
    required this.deviceId,
    required this.endpoints,
    this.fallbackHostId,
  });

  final String id;
  final String name;
  final String deviceId;
  final List<ChannelEndpoint> endpoints;
  final String? fallbackHostId;

  HostProfile copyWith({
    String? name,
    String? deviceId,
    List<ChannelEndpoint>? endpoints,
    String? fallbackHostId,
    bool clearFallback = false,
  }) {
    return HostProfile(
      id: id,
      name: name ?? this.name,
      deviceId: deviceId ?? this.deviceId,
      endpoints: endpoints ?? this.endpoints,
      fallbackHostId:
          clearFallback ? null : (fallbackHostId ?? this.fallbackHostId),
    );
  }

  factory HostProfile.fromJson(Map<String, dynamic> json) {
    final rawEps = (json['endpoints'] as List<dynamic>? ?? const []);
    final rawFallback = json['fallbackHostId']?.toString().trim();
    return HostProfile(
      id: json['id'].toString(),
      name: json['name'].toString(),
      deviceId: (json['deviceId'] ?? '').toString(),
      endpoints: rawEps
          .whereType<Map<String, dynamic>>()
          .map(ChannelEndpoint.fromJson)
          .toList(),
      fallbackHostId:
          (rawFallback != null && rawFallback.isNotEmpty) ? rawFallback : null,
    );
  }

  Map<String, dynamic> toJson() => {
        'id': id,
        'name': name,
        'deviceId': deviceId,
        'endpoints': endpoints.map((e) => e.toJson()).toList(),
        if (fallbackHostId != null && fallbackHostId!.isNotEmpty)
          'fallbackHostId': fallbackHostId,
      };
}

class PairingPayload {
  const PairingPayload({
    required this.version,
    required this.hostName,
    required this.pairingToken,
    required this.endpoints,
  });

  final int version;
  final String hostName;
  final String pairingToken;
  final List<ChannelEndpoint> endpoints;
}

class PairResult {
  const PairResult({
    required this.deviceId,
    required this.deviceToken,
    required this.hostName,
    required this.version,
  });

  final String deviceId;
  final String deviceToken;
  final String hostName;
  final String version;

  factory PairResult.fromJson(Map<String, dynamic> json) {
    return PairResult(
      deviceId: json['deviceId'].toString(),
      deviceToken: json['deviceToken'].toString(),
      hostName: json['hostName'].toString(),
      version: (json['version'] ?? '').toString(),
    );
  }
}

class ProjectInfo {
  const ProjectInfo({
    required this.id,
    required this.name,
    required this.path,
    required this.createdAtMs,
    this.sessionCount = 0,
  });

  final String id;
  final String name;
  final String path;
  final int createdAtMs;
  final int sessionCount;

  factory ProjectInfo.fromJson(Map<String, dynamic> json) {
    return ProjectInfo(
      id: json['id'].toString(),
      name: json['name'].toString(),
      path: json['path'].toString(),
      createdAtMs: (json['createdAtMs'] as num?)?.toInt() ?? 0,
      sessionCount: (json['sessionCount'] as num?)?.toInt() ?? 0,
    );
  }
}

class SessionInfo {
  const SessionInfo({
    required this.id,
    required this.projectId,
    required this.projectName,
    required this.title,
    this.agentId = 'antigravity',
    this.model,
    this.status = 'idle',
    this.lastSeq = 0,
    this.sourceDesktopId,
    required this.createdAtMs,
    required this.updatedAtMs,
  });

  final String id;
  final String projectId;
  final String projectName;
  final String title;
  final String agentId;
  final String? model;
  final String status;
  final int lastSeq;
  final String? sourceDesktopId;
  final int createdAtMs;
  final int updatedAtMs;

  String get agentShortLabel {
    switch (agentId) {
      case 'antigravity':
        return 'AGY';
      case 'deepseek_harness':
        return 'DSH';
      case 'claude_code':
        return 'Claude';
      case 'codex':
        return 'Codex';
      case 'gemini_cli':
        return 'Gemini';
      default:
        return agentId.toUpperCase();
    }
  }

  SessionInfo copyWith({
    String? title,
    String? agentId,
    String? model,
    String? status,
    int? lastSeq,
    String? sourceDesktopId,
    int? updatedAtMs,
  }) {
    return SessionInfo(
      id: id,
      projectId: projectId,
      projectName: projectName,
      title: title ?? this.title,
      agentId: agentId ?? this.agentId,
      model: model ?? this.model,
      status: status ?? this.status,
      lastSeq: lastSeq ?? this.lastSeq,
      sourceDesktopId: sourceDesktopId ?? this.sourceDesktopId,
      createdAtMs: createdAtMs,
      updatedAtMs: updatedAtMs ?? this.updatedAtMs,
    );
  }

  factory SessionInfo.fromJson(Map<String, dynamic> json) {
    return SessionInfo(
      id: json['id'].toString(),
      projectId: json['projectId'].toString(),
      projectName: (json['projectName'] ?? '').toString(),
      title: (json['title'] ?? 'New Conversation').toString(),
      agentId: (json['agentId'] ?? 'antigravity').toString(),
      model: json['model']?.toString(),
      status: (json['status'] ?? 'idle').toString(),
      lastSeq: (json['lastSeq'] as num?)?.toInt() ?? 0,
      sourceDesktopId: json['sourceDesktopId']?.toString(),
      createdAtMs: (json['createdAtMs'] as num?)?.toInt() ?? 0,
      updatedAtMs: (json['updatedAtMs'] as num?)?.toInt() ?? 0,
    );
  }
}

class AgentCapabilities {
  const AgentCapabilities({
    this.streaming = true,
    this.thoughts = true,
    this.tools = true,
    this.images = false,
    this.resume = true,
    this.cancel = true,
    this.acp = false,
  });

  final bool streaming;
  final bool thoughts;
  final bool tools;
  final bool images;
  final bool resume;
  final bool cancel;
  final bool acp;

  factory AgentCapabilities.fromJson(Map<String, dynamic> json) {
    return AgentCapabilities(
      streaming: json['streaming'] != false,
      thoughts: json['thoughts'] != false,
      tools: json['tools'] != false,
      images: json['images'] == true,
      resume: json['resume'] != false,
      cancel: json['cancel'] != false,
      acp: json['acp'] == true,
    );
  }
}

class AgentRuntimeInfo {
  const AgentRuntimeInfo({
    required this.id,
    required this.name,
    required this.shortLabel,
    required this.kind,
    required this.available,
    required this.status,
    this.version,
    this.executablePath,
    this.detail = '',
    this.installHint = '',
    this.isDefault = false,
    this.capabilities = const AgentCapabilities(),
  });

  final String id;
  final String name;
  final String shortLabel;
  final String kind;
  final bool available;
  final String status;
  final String? version;
  final String? executablePath;
  final String detail;
  final String installHint;
  final bool isDefault;
  final AgentCapabilities capabilities;

  bool get isReady => status == 'ready';

  factory AgentRuntimeInfo.fromJson(Map<String, dynamic> json) {
    return AgentRuntimeInfo(
      id: (json['id'] ?? '').toString(),
      name: (json['name'] ?? '').toString(),
      shortLabel: (json['shortLabel'] ?? json['id'] ?? '').toString(),
      kind: (json['kind'] ?? 'cli').toString(),
      available: json['available'] == true,
      status: (json['status'] ?? 'not_installed').toString(),
      version: json['version']?.toString(),
      executablePath: json['executablePath']?.toString(),
      detail: (json['detail'] ?? '').toString(),
      installHint: (json['installHint'] ?? '').toString(),
      isDefault: json['isDefault'] == true,
      capabilities: AgentCapabilities.fromJson(
        (json['capabilities'] as Map<String, dynamic>?) ?? const {},
      ),
    );
  }
}

class AttachmentInfo {
  const AttachmentInfo({
    required this.id,
    required this.sessionId,
    required this.filename,
    required this.mimeType,
    required this.sizeBytes,
    required this.sha256,
    required this.createdAtMs,
  });

  final String id;
  final String sessionId;
  final String filename;
  final String mimeType;
  final int sizeBytes;
  final String sha256;
  final int createdAtMs;

  factory AttachmentInfo.fromJson(Map<String, dynamic> json) {
    return AttachmentInfo(
      id: json['id'].toString(),
      sessionId: (json['sessionId'] ?? '').toString(),
      filename: (json['filename'] ?? 'image.png').toString(),
      mimeType: (json['mimeType'] ?? 'image/png').toString(),
      sizeBytes: (json['sizeBytes'] as num?)?.toInt() ?? 0,
      sha256: (json['sha256'] ?? '').toString(),
      createdAtMs: (json['createdAtMs'] as num?)?.toInt() ?? 0,
    );
  }
}

class ToolEventRecord {
  const ToolEventRecord({
    required this.id,
    required this.name,
    this.args = const {},
    this.status = 'running',
    this.outputPreview,
  });

  final String id;
  final String name;
  final Map<String, dynamic> args;
  final String status;
  final String? outputPreview;

  factory ToolEventRecord.fromJson(Map<String, dynamic> json) {
    return ToolEventRecord(
      id: (json['id'] ?? '').toString(),
      name: (json['name'] ?? 'tool').toString(),
      args: (json['args'] as Map<String, dynamic>?) ?? const {},
      status: (json['status'] ?? 'running').toString(),
      outputPreview: json['outputPreview']?.toString(),
    );
  }
}

class MessageRecord {
  const MessageRecord({
    required this.id,
    required this.sessionId,
    required this.turnId,
    required this.role,
    this.content = '',
    this.thoughts = '',
    this.toolEvents = const [],
    this.attachments = const [],
    this.status = 'completed',
    this.errorMessage,
    required this.seq,
    required this.createdAtMs,
    required this.updatedAtMs,
  });

  final String id;
  final String sessionId;
  final String turnId;
  final String role;
  final String content;
  final String thoughts;
  final List<ToolEventRecord> toolEvents;
  final List<AttachmentInfo> attachments;
  final String status;
  final String? errorMessage;
  final int seq;
  final int createdAtMs;
  final int updatedAtMs;

  MessageRecord copyWith({
    String? content,
    String? thoughts,
    List<ToolEventRecord>? toolEvents,
    List<AttachmentInfo>? attachments,
    String? status,
    String? errorMessage,
    int? seq,
    int? updatedAtMs,
  }) {
    return MessageRecord(
      id: id,
      sessionId: sessionId,
      turnId: turnId,
      role: role,
      content: content ?? this.content,
      thoughts: thoughts ?? this.thoughts,
      toolEvents: toolEvents ?? this.toolEvents,
      attachments: attachments ?? this.attachments,
      status: status ?? this.status,
      errorMessage: errorMessage ?? this.errorMessage,
      seq: seq ?? this.seq,
      createdAtMs: createdAtMs,
      updatedAtMs: updatedAtMs ?? this.updatedAtMs,
    );
  }

  factory MessageRecord.fromJson(Map<String, dynamic> json) {
    return MessageRecord(
      id: json['id'].toString(),
      sessionId: json['sessionId'].toString(),
      turnId: (json['turnId'] ?? '').toString(),
      role: (json['role'] ?? 'assistant').toString(),
      content: (json['content'] ?? '').toString(),
      thoughts: (json['thoughts'] ?? '').toString(),
      toolEvents: (json['toolEvents'] as List<dynamic>? ?? const [])
          .whereType<Map<String, dynamic>>()
          .map(ToolEventRecord.fromJson)
          .toList(),
      attachments: (json['attachments'] as List<dynamic>? ?? const [])
          .whereType<Map<String, dynamic>>()
          .map(AttachmentInfo.fromJson)
          .toList(),
      status: (json['status'] ?? 'completed').toString(),
      errorMessage: json['errorMessage']?.toString(),
      seq: (json['seq'] as num?)?.toInt() ?? 0,
      createdAtMs: (json['createdAtMs'] as num?)?.toInt() ?? 0,
      updatedAtMs: (json['updatedAtMs'] as num?)?.toInt() ?? 0,
    );
  }
}

class MessagesPage {
  const MessagesPage({
    required this.sessionId,
    required this.messages,
    required this.hasMore,
    required this.lastSeq,
  });

  final String sessionId;
  final List<MessageRecord> messages;
  final bool hasMore;
  final int lastSeq;

  factory MessagesPage.fromJson(Map<String, dynamic> json) {
    return MessagesPage(
      sessionId: json['sessionId'].toString(),
      messages: (json['messages'] as List<dynamic>? ?? const [])
          .whereType<Map<String, dynamic>>()
          .map(MessageRecord.fromJson)
          .toList(),
      hasMore: json['hasMore'] == true,
      lastSeq: (json['lastSeq'] as num?)?.toInt() ?? 0,
    );
  }
}

class ChannelsStatus {
  const ChannelsStatus({
    required this.hostName,
    this.hostRole = 'primary',
    required this.port,
    required this.pairingUri,
    required this.endpoints,
    required this.tailscaleInstalled,
    required this.cloudflaredInstalled,
    required this.cloudflaredMode,
    required this.cloudflaredRunning,
    required this.hasNamedTunnelToken,
    this.frpcInstalled = false,
    this.relayEnabled = false,
    this.relayRunning = false,
    this.relayPublicUrl = '',
  });

  final String hostName;
  final String hostRole;
  final int port;
  final String pairingUri;
  final List<ChannelEndpoint> endpoints;
  final bool tailscaleInstalled;
  final bool cloudflaredInstalled;
  final String cloudflaredMode;
  final bool cloudflaredRunning;
  final bool hasNamedTunnelToken;
  final bool frpcInstalled;
  final bool relayEnabled;
  final bool relayRunning;
  final String relayPublicUrl;

  factory ChannelsStatus.fromJson(Map<String, dynamic> json) {
    return ChannelsStatus(
      hostName: (json['hostName'] ?? '').toString(),
      hostRole: (json['hostRole'] ?? 'primary').toString(),
      port: (json['port'] as num?)?.toInt() ?? 18790,
      pairingUri: (json['pairingUri'] ?? '').toString(),
      endpoints: (json['endpoints'] as List<dynamic>? ?? const [])
          .whereType<Map<String, dynamic>>()
          .map(ChannelEndpoint.fromJson)
          .toList(),
      tailscaleInstalled: json['tailscaleInstalled'] == true,
      cloudflaredInstalled: json['cloudflaredInstalled'] == true,
      cloudflaredMode: (json['cloudflaredMode'] ?? 'off').toString(),
      cloudflaredRunning: json['cloudflaredRunning'] == true,
      hasNamedTunnelToken: json['hasNamedTunnelToken'] == true,
      frpcInstalled: json['frpcInstalled'] == true,
      relayEnabled: json['relayEnabled'] == true,
      relayRunning: json['relayRunning'] == true,
      relayPublicUrl: (json['relayPublicUrl'] ?? '').toString(),
    );
  }
}

class StreamEvent {
  const StreamEvent({
    required this.type,
    this.sessionId,
    this.turnId,
    this.messageId,
    this.seq,
    this.data = const {},
    required this.timestampMs,
  });

  final String type;
  final String? sessionId;
  final String? turnId;
  final String? messageId;
  final int? seq;
  final Map<String, dynamic> data;
  final int timestampMs;

  factory StreamEvent.fromJson(Map<String, dynamic> json) {
    return StreamEvent(
      type: (json['type'] ?? 'error').toString(),
      sessionId: json['sessionId']?.toString(),
      turnId: json['turnId']?.toString(),
      messageId: json['messageId']?.toString(),
      seq: (json['seq'] as num?)?.toInt(),
      data: (json['data'] as Map<String, dynamic>?) ?? const {},
      timestampMs: (json['timestampMs'] as num?)?.toInt() ?? 0,
    );
  }
}

class DesktopArtifactInfo {
  const DesktopArtifactInfo({
    required this.name,
    required this.sizeBytes,
    required this.updatedAtMs,
    this.summary,
  });

  final String name;
  final int sizeBytes;
  final int updatedAtMs;
  final String? summary;

  factory DesktopArtifactInfo.fromJson(Map<String, dynamic> json) {
    return DesktopArtifactInfo(
      name: (json['name'] ?? '').toString(),
      sizeBytes: (json['sizeBytes'] as num?)?.toInt() ?? 0,
      updatedAtMs: (json['updatedAtMs'] as num?)?.toInt() ?? 0,
      summary: json['summary']?.toString(),
    );
  }
}

class DesktopConversationSummary {
  const DesktopConversationSummary({
    required this.id,
    required this.title,
    this.preview = '',
    this.turnCount = 0,
    this.messageCount = 0,
    this.stepCount = 0,
    this.artifacts = const [],
    this.inferredProjectId,
    this.inferredWorkspacePath,
    this.linkedSessionId,
    required this.updatedAtMs,
  });

  final String id;
  final String title;
  final String preview;
  final int turnCount;
  final int messageCount;
  final int stepCount;
  final List<DesktopArtifactInfo> artifacts;
  final String? inferredProjectId;
  final String? inferredWorkspacePath;
  final String? linkedSessionId;
  final int updatedAtMs;

  factory DesktopConversationSummary.fromJson(Map<String, dynamic> json) {
    return DesktopConversationSummary(
      id: (json['id'] ?? '').toString(),
      title: (json['title'] ?? 'Desktop Conversation').toString(),
      preview: (json['preview'] ?? '').toString(),
      turnCount: (json['turnCount'] as num?)?.toInt() ?? 0,
      messageCount: (json['messageCount'] as num?)?.toInt() ?? 0,
      stepCount: (json['stepCount'] as num?)?.toInt() ?? 0,
      artifacts: (json['artifacts'] as List<dynamic>? ?? const [])
          .whereType<Map<String, dynamic>>()
          .map(DesktopArtifactInfo.fromJson)
          .toList(),
      inferredProjectId: json['inferredProjectId']?.toString(),
      inferredWorkspacePath: json['inferredWorkspacePath']?.toString(),
      linkedSessionId: json['linkedSessionId']?.toString(),
      updatedAtMs: (json['updatedAtMs'] as num?)?.toInt() ?? 0,
    );
  }
}

class DesktopConversationDetail {
  const DesktopConversationDetail({
    required this.summary,
    required this.messages,
  });

  final DesktopConversationSummary summary;
  final List<MessageRecord> messages;

  factory DesktopConversationDetail.fromJson(Map<String, dynamic> json) {
    return DesktopConversationDetail(
      summary: DesktopConversationSummary.fromJson(
        (json['summary'] as Map<String, dynamic>?) ?? const {},
      ),
      messages: (json['messages'] as List<dynamic>? ?? const [])
          .whereType<Map<String, dynamic>>()
          .map(MessageRecord.fromJson)
          .toList(),
    );
  }
}

class DesktopContinueResult {
  const DesktopContinueResult({
    required this.session,
    this.importedMessages = 0,
    this.reused = false,
  });

  final SessionInfo session;
  final int importedMessages;
  final bool reused;

  factory DesktopContinueResult.fromJson(Map<String, dynamic> json) {
    return DesktopContinueResult(
      session: SessionInfo.fromJson(
        (json['session'] as Map<String, dynamic>?) ?? const {},
      ),
      importedMessages: (json['importedMessages'] as num?)?.toInt() ?? 0,
      reused: json['reused'] == true,
    );
  }
}

class DesktopSyncResult {
  const DesktopSyncResult({
    required this.sessionId,
    required this.sourceDesktopId,
    this.addedMessages = 0,
    this.syncedStep = -1,
  });

  final String sessionId;
  final String sourceDesktopId;
  final int addedMessages;
  final int syncedStep;

  factory DesktopSyncResult.fromJson(Map<String, dynamic> json) {
    return DesktopSyncResult(
      sessionId: (json['sessionId'] ?? '').toString(),
      sourceDesktopId: (json['sourceDesktopId'] ?? '').toString(),
      addedMessages: (json['addedMessages'] as num?)?.toInt() ?? 0,
      syncedStep: (json['syncedStep'] as num?)?.toInt() ?? -1,
    );
  }
}

class BridgeSettings {
  const BridgeSettings({
    this.toolPolicy = 'read_only',
    this.defaultModel = '',
    this.defaultAgentId = 'antigravity',
    this.desktopBrainDir = '',
    this.desktopSyncAvailable = false,
  });

  final String toolPolicy;
  final String defaultModel;
  final String defaultAgentId;
  final String desktopBrainDir;
  final bool desktopSyncAvailable;

  factory BridgeSettings.fromJson(Map<String, dynamic> json) {
    return BridgeSettings(
      toolPolicy: (json['toolPolicy'] ?? 'read_only').toString(),
      defaultModel: (json['defaultModel'] ?? '').toString(),
      defaultAgentId: (json['defaultAgentId'] ?? 'antigravity').toString(),
      desktopBrainDir: (json['desktopBrainDir'] ?? '').toString(),
      desktopSyncAvailable: json['desktopSyncAvailable'] == true,
    );
  }
}
