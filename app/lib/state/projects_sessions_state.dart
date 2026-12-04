import 'dart:async';

import 'package:agy_client/agy_client.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import 'connection_state.dart';

class WorkspaceState {
  const WorkspaceState({
    this.projects = const [],
    this.sessions = const [],
    this.agents = const [],
    this.selectedAgentId = 'antigravity',
    this.selectedProjectId,
    this.activeSessionId,
    this.loading = false,
    this.error,
  });

  final List<ProjectInfo> projects;
  final List<SessionInfo> sessions;
  final List<AgentRuntimeInfo> agents;
  final String selectedAgentId;
  final String? selectedProjectId;
  final String? activeSessionId;
  final bool loading;
  final String? error;

  List<SessionInfo> get visibleSessions {
    if (selectedProjectId == null) return sessions;
    return sessions.where((s) => s.projectId == selectedProjectId).toList();
  }

  SessionInfo? get activeSession {
    if (activeSessionId == null) return null;
    for (final s in sessions) {
      if (s.id == activeSessionId) return s;
    }
    return null;
  }

  AgentRuntimeInfo? agentById(String id) {
    for (final a in agents) {
      if (a.id == id) return a;
    }
    return null;
  }

  WorkspaceState copyWith({
    List<ProjectInfo>? projects,
    List<SessionInfo>? sessions,
    List<AgentRuntimeInfo>? agents,
    String? selectedAgentId,
    String? selectedProjectId,
    bool clearProjectFilter = false,
    String? activeSessionId,
    bool clearActiveSession = false,
    bool? loading,
    String? error,
    bool clearError = false,
  }) {
    return WorkspaceState(
      projects: projects ?? this.projects,
      sessions: sessions ?? this.sessions,
      agents: agents ?? this.agents,
      selectedAgentId: selectedAgentId ?? this.selectedAgentId,
      selectedProjectId:
          clearProjectFilter ? null : (selectedProjectId ?? this.selectedProjectId),
      activeSessionId:
          clearActiveSession ? null : (activeSessionId ?? this.activeSessionId),
      loading: loading ?? this.loading,
      error: clearError ? null : (error ?? this.error),
    );
  }
}

final workspaceProvider = NotifierProvider<WorkspaceNotifier, WorkspaceState>(
  WorkspaceNotifier.new,
);

class WorkspaceNotifier extends Notifier<WorkspaceState> {
  StreamSubscription<StreamEvent>? _wsSub;

  @override
  WorkspaceState build() {
    ref.onDispose(() => _wsSub?.cancel());
    final conn = ref.watch(activeConnectionProvider);
    _wsSub?.cancel();

    if (!conn.isReady) {
      return const WorkspaceState();
    }

    _wsSub = conn.wsClient!.events.listen(_handleStreamEvent);
    Future.microtask(refresh);
    return const WorkspaceState(loading: true);
  }

  void _handleStreamEvent(StreamEvent ev) {
    final sid = ev.sessionId;
    if (sid == null) return;
    if (ev.type == 'turn.started') {
      _patchSessionStatus(sid, 'running');
    } else if (ev.type == 'turn.done') {
      final st = ev.data['status']?.toString() == 'error' ? 'error' : 'idle';
      _patchSessionStatus(sid, st);
    }
  }

  void _patchSessionStatus(String sessionId, String nextStatus) {
    final updated = state.sessions
        .map((s) => s.id == sessionId ? s.copyWith(status: nextStatus) : s)
        .toList();
    state = state.copyWith(sessions: updated);
  }

  Future<void> refresh() async {
    final api = ref.read(activeConnectionProvider).httpApi;
    if (api == null) return;
    state = state.copyWith(loading: true, clearError: true);
    try {
      final results = await Future.wait([
        api.listProjects(),
        api.listSessions(),
        api.listAgents().catchError((_) => const <AgentRuntimeInfo>[]),
      ]);
      final projects = results[0] as List<ProjectInfo>;
      final sessions = results[1] as List<SessionInfo>;
      final agents = results[2] as List<AgentRuntimeInfo>;
      var activeId = state.activeSessionId;
      if (activeId == null || !sessions.any((s) => s.id == activeId)) {
        activeId = sessions.isNotEmpty ? sessions.first.id : null;
      }
      var nextAgentId = state.selectedAgentId;
      if (agents.isNotEmpty && !agents.any((a) => a.id == nextAgentId)) {
        final def = agents.where((a) => a.isDefault).toList();
        final ready = agents.where((a) => a.isReady).toList();
        nextAgentId = def.isNotEmpty
            ? def.first.id
            : (ready.isNotEmpty ? ready.first.id : agents.first.id);
      }
      state = state.copyWith(
        projects: projects,
        sessions: sessions,
        agents: agents,
        selectedAgentId: nextAgentId,
        activeSessionId: activeId,
        clearActiveSession: activeId == null,
        loading: false,
      );
    } catch (err) {
      state = state.copyWith(loading: false, error: err.toString());
    }
  }

  void setSelectedAgent(String agentId) {
    state = state.copyWith(selectedAgentId: agentId);
  }

  void setProjectFilter(String? projectId) {
    state = state.copyWith(
      selectedProjectId: projectId,
      clearProjectFilter: projectId == null,
    );
  }

  void selectSession(String sessionId) {
    state = state.copyWith(activeSessionId: sessionId);
  }

  Future<ProjectInfo> createProject({required String name, required String path}) async {
    final api = ref.read(activeConnectionProvider).httpApi;
    if (api == null) throw StateError('Not connected');
    final created = await api.createProject(name: name, path: path);
    await refresh();
    return created;
  }

  Future<SessionInfo> createSession({
    required String projectId,
    String title = 'New Conversation',
    String? model,
    String? agentId,
  }) async {
    final api = ref.read(activeConnectionProvider).httpApi;
    if (api == null) throw StateError('Not connected');
    final effectiveAgent = agentId ?? state.selectedAgentId;
    final created = await api.createSession(
      projectId: projectId,
      title: title,
      model: model,
      agentId: effectiveAgent,
    );
    state = state.copyWith(
      sessions: [created, ...state.sessions],
      activeSessionId: created.id,
      selectedAgentId: created.agentId,
    );
    return created;
  }

  Future<void> deleteSession(String sessionId) async {
    final api = ref.read(activeConnectionProvider).httpApi;
    if (api == null) return;
    await api.deleteSession(sessionId);
    final remaining = state.sessions.where((s) => s.id != sessionId).toList();
    final nextActive = state.activeSessionId == sessionId
        ? (remaining.isNotEmpty ? remaining.first.id : null)
        : state.activeSessionId;
    state = state.copyWith(
      sessions: remaining,
      activeSessionId: nextActive,
      clearActiveSession: nextActive == null,
    );
  }
}
