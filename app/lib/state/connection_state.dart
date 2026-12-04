import 'dart:async';

import 'package:agy_client/agy_client.dart';
import 'package:connectivity_plus/connectivity_plus.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import 'hosts_state.dart';

enum HostLinkStatus { noHost, racing, connected, offline }

class ActiveConnectionState {
  const ActiveConnectionState({
    this.status = HostLinkStatus.noHost,
    this.host,
    this.primaryHost,
    this.usingFallback = false,
    this.activeEndpoint,
    this.latencyMs,
    this.probes = const [],
    this.httpApi,
    this.wsClient,
    this.wsState = WsConnectionState.disconnected,
    this.error,
  });

  final HostLinkStatus status;
  final HostProfile? host;
  final HostProfile? primaryHost;
  final bool usingFallback;
  final ChannelEndpoint? activeEndpoint;
  final int? latencyMs;
  final List<ChannelProbeResult> probes;
  final AgyHttpApi? httpApi;
  final AgyWsClient? wsClient;
  final WsConnectionState wsState;
  final String? error;

  bool get isReady => status == HostLinkStatus.connected && httpApi != null && wsClient != null;

  ActiveConnectionState copyWith({
    HostLinkStatus? status,
    HostProfile? host,
    HostProfile? primaryHost,
    bool clearPrimaryHost = false,
    bool? usingFallback,
    ChannelEndpoint? activeEndpoint,
    int? latencyMs,
    List<ChannelProbeResult>? probes,
    AgyHttpApi? httpApi,
    AgyWsClient? wsClient,
    WsConnectionState? wsState,
    String? error,
    bool clearError = false,
  }) {
    return ActiveConnectionState(
      status: status ?? this.status,
      host: host ?? this.host,
      primaryHost: clearPrimaryHost ? null : (primaryHost ?? this.primaryHost),
      usingFallback: usingFallback ?? this.usingFallback,
      activeEndpoint: activeEndpoint ?? this.activeEndpoint,
      latencyMs: latencyMs ?? this.latencyMs,
      probes: probes ?? this.probes,
      httpApi: httpApi ?? this.httpApi,
      wsClient: wsClient ?? this.wsClient,
      wsState: wsState ?? this.wsState,
      error: clearError ? null : (error ?? this.error),
    );
  }
}

final activeConnectionProvider =
    NotifierProvider<ActiveConnectionNotifier, ActiveConnectionState>(
  ActiveConnectionNotifier.new,
);

class ActiveConnectionNotifier extends Notifier<ActiveConnectionState> {
  StreamSubscription<List<ConnectivityResult>>? _connSub;
  StreamSubscription<WsConnectionState>? _wsStateSub;
  int _generation = 0;

  @override
  ActiveConnectionState build() {
    ref.onDispose(_disposeConnections);

    _connSub?.cancel();
    _connSub = Connectivity().onConnectivityChanged.listen((_) {
      if (state.host != null || state.primaryHost != null) {
        unawaited(reconnect());
      }
    });

    final activeHostId = ref.watch(
      hostsProvider.select((asyncHosts) => asyncHosts.valueOrNull?.activeHost?.id),
    );
    final host = ref.read(hostsProvider).valueOrNull?.activeHost;
    if (activeHostId == null || host == null) {
      unawaited(_teardownTransport());
      return const ActiveConnectionState(status: HostLinkStatus.noHost);
    }

    Future.microtask(() => _connectToHost(host));
    return ActiveConnectionState(
      status: HostLinkStatus.racing,
      host: host,
    );
  }

  Future<void> reconnect() async {
    // Always re-probe the primary desktop host first when currently on standby fallback
    final target = (state.usingFallback ? state.primaryHost : null) ??
        ref.read(hostsProvider).valueOrNull?.activeHost ??
        state.host;
    if (target == null) return;
    await _connectToHost(target);
  }

  Future<void> retryPrimaryHost() async {
    final primary = state.primaryHost ?? ref.read(hostsProvider).valueOrNull?.activeHost;
    if (primary == null) return;
    await _connectToHost(primary);
  }

  HostProfile? _findHostById(String? hostId) {
    if (hostId == null || hostId.isEmpty) return null;
    final list = ref.read(hostsProvider).valueOrNull?.hosts ?? const <HostProfile>[];
    for (final h in list) {
      if (h.id == hostId) return h;
    }
    return null;
  }

  Future<void> _connectToHost(
    HostProfile host, {
    HostProfile? fallbackFromPrimary,
  }) async {
    final gen = ++_generation;
    await _teardownTransport();

    state = ActiveConnectionState(
      status: HostLinkStatus.racing,
      host: host,
      primaryHost: fallbackFromPrimary,
      usingFallback: fallbackFromPrimary != null,
    );

    final token = await ref.read(hostsProvider.notifier).readDeviceToken(host.id);
    if (gen != _generation) return;
    if (token == null || token.isEmpty) {
      state = state.copyWith(
        status: HostLinkStatus.offline,
        error: 'Device token missing — please re-pair this host.',
      );
      return;
    }

    final racer = ChannelRacer();
    final winner = await racer.selectFastest(host.endpoints);
    if (gen != _generation) return;

    if (winner == null) {
      // Automatic failover to configured Cloud Standby host when Primary PC is offline
      if (fallbackFromPrimary == null && host.fallbackHostId != null) {
        final standby = _findHostById(host.fallbackHostId);
        if (standby != null && standby.id != host.id) {
          await _connectToHost(standby, fallbackFromPrimary: host);
          return;
        }
      }

      final failedProbes = host.endpoints
          .map(
            (e) => ChannelProbeResult(
              endpoint: e,
              reachable: false,
              error: 'Unreachable',
            ),
          )
          .toList();
      state = state.copyWith(
        status: HostLinkStatus.offline,
        probes: failedProbes,
        error: fallbackFromPrimary != null
            ? '主电脑 (${fallbackFromPrimary.name}) 与云端备用机 (${host.name}) 当前均不可达。'
            : 'All configured channels are unreachable.',
      );
      return;
    }

    final api = AgyHttpApi(baseUrl: winner.endpoint.baseUrl, deviceToken: token);
    final ws = AgyWsClient(baseUrl: winner.endpoint.baseUrl, deviceToken: token);

    _wsStateSub = ws.connectionStates.listen((wsState) {
      if (gen != _generation) return;
      state = state.copyWith(wsState: wsState);
    });

    state = ActiveConnectionState(
      status: HostLinkStatus.connected,
      host: host,
      primaryHost: fallbackFromPrimary,
      usingFallback: fallbackFromPrimary != null,
      activeEndpoint: winner.endpoint,
      latencyMs: winner.latencyMs,
      probes: [winner],
      httpApi: api,
      wsClient: ws,
      wsState: WsConnectionState.connecting,
    );

    await ws.connect();

    unawaited(
      racer.probeAll(host.endpoints).then((allProbes) {
        if (gen == _generation && allProbes.isNotEmpty) {
          state = state.copyWith(probes: allProbes);
        }
      }),
    );

    try {
      final status = await api.getChannels();
      if (gen == _generation && status.endpoints.isNotEmpty) {
        await ref.read(hostsProvider.notifier).updateHostEndpoints(host.id, status.endpoints);
      }
    } catch (_) {}
  }

  Future<void> _teardownTransport() async {
    await _wsStateSub?.cancel();
    _wsStateSub = null;
    state.httpApi?.close();
    await state.wsClient?.dispose();
  }

  void _disposeConnections() {
    _generation++;
    _connSub?.cancel();
    unawaited(_teardownTransport());
  }
}
