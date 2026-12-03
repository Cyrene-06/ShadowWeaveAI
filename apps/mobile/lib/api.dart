import 'dart:async';
import 'dart:convert';
import 'dart:typed_data';

import 'package:http/http.dart' as http;

import 'contracts.dart';

class ApiFailure implements Exception {
  final String message;
  ApiFailure(this.message);
  @override
  String toString() => message;
}

class ShadowApi {
  String _baseUrl;
  final http.Client client;
  final ContractCatalog catalog;
  String token = '', refreshToken = '', displayName = '';
  int _counter = 0;
  ShadowApi({
    required this.catalog,
    http.Client? client,
    String baseUrl = const String.fromEnvironment(
      'API_BASE_URL',
      defaultValue: 'http://127.0.0.1:8000/api/v1',
    ),
  }) : _baseUrl = _normalizeBaseUrl(baseUrl),
       client = client ?? http.Client();

  String get baseUrl => _baseUrl;

  set baseUrl(String value) {
    final normalized = _normalizeBaseUrl(value);
    if (normalized == _baseUrl) return;
    _baseUrl = normalized;
    _clearSession();
  }

  static String _normalizeBaseUrl(String value) {
    final uri = Uri.tryParse(value.trim());
    if (uri == null ||
        (uri.scheme != 'http' && uri.scheme != 'https') ||
        uri.host.isEmpty ||
        uri.userInfo.isNotEmpty ||
        uri.hasQuery ||
        uri.hasFragment) {
      throw ApiFailure('API 地址必须是有效的 HTTP 或 HTTPS 地址');
    }
    final endpoint = uri.path.replaceFirst(RegExp(r'/+$'), '');
    return uri
        .replace(path: endpoint.isEmpty ? '/api/v1' : endpoint)
        .toString();
  }

  void _clearSession() {
    token = '';
    refreshToken = '';
    displayName = '';
  }

  Uri shootingWebSocketUri(String projectId) {
    final base = Uri.parse(baseUrl);
    final prefix = base.path.endsWith('/api/v1')
        ? base.pathSegments.take(base.pathSegments.length - 2)
        : const <String>[];
    return base.replace(
      scheme: base.scheme == 'https' ? 'wss' : 'ws',
      pathSegments: [...prefix, 'ws', 'projects', projectId, 'shooting'],
      queryParameters: {'token': token},
    );
  }

  Uri edlVideoUri(String projectId, int version) {
    final base = Uri.parse(baseUrl);
    return base.replace(
      pathSegments: [
        ...base.pathSegments,
        'projects',
        projectId,
        'edl',
        '$version',
        'video',
      ],
    );
  }

  /// A short-lived URL for players that cannot set Authorization headers.
  Future<Uri> edlVideoPlaybackUri(String projectId, int version) async {
    final video = edlVideoUri(projectId, version);
    final grant = await _object(
      '/projects/${Uri.encodeComponent(projectId)}/edl/$version/video-token',
      method: 'POST',
    );
    return video.replace(queryParameters: {'token': grant['token'] as String});
  }

  Future<dynamic> request(
    String path, {
    String method = 'GET',
    Object? body,
    Map<String, String>? extra,
  }) async {
    final endpoint = baseUrl;
    final timeout = method == 'POST' && path.endsWith('/render')
        ? const Duration(minutes: 5)
        : const Duration(seconds: 20);
    final headers = {
      'Content-Type': 'application/json',
      if (token.isNotEmpty) 'Authorization': 'Bearer $token',
      ...?extra,
    };
    try {
      final req = http.Request(method, Uri.parse('$endpoint$path'))
        ..headers.addAll(headers);
      if (body != null) req.body = jsonEncode(body);
      final streamed = await client.send(req).timeout(timeout);
      final response = await http.Response.fromStream(streamed)
          .timeout(timeout);
      dynamic parsed;
      if (response.bodyBytes.isNotEmpty) {
        try {
          parsed = jsonDecode(utf8.decode(response.bodyBytes));
        } on FormatException {
          if (response.statusCode < 400) {
            throw ApiFailure('API 返回了无法解析的响应');
          }
        }
      }
      if (response.statusCode >= 400) {
        if (response.statusCode == 401 && endpoint == baseUrl) {
          _clearSession();
        }
        final error = parsed is Map ? parsed['error'] : null;
        final code = error is Map ? error['code'] : null;
        final message = error is Map ? error['message'] : null;
        throw ApiFailure('${code ?? response.statusCode}：${message ?? '请求失败'}');
      }
      return parsed;
    } on TimeoutException {
      throw ApiFailure('请求超时，请检查 API 连接后重试');
    } on http.ClientException {
      throw ApiFailure('无法连接 API，请检查服务地址和网络');
    }
  }

  Future<void> authenticate(
    String email,
    String password, {
    bool register = false,
  }) async {
    final endpoint = baseUrl;
    final body = await request(
      '/auth/${register ? 'register' : 'login'}',
      method: 'POST',
      body: {
        'email': email,
        'password': password,
        'client_kind': 'mobile',
        if (register) 'display_name': email.split('@').first,
      },
    );
    if (endpoint != baseUrl) throw ApiFailure('API 地址已更改，请重新登录');
    token = body['access_token'];
    refreshToken = body['refresh_token'];
    displayName = body['user']['display_name'];
  }

  Future<void> logout() async {
    final endpoint = baseUrl;
    try {
      await request(
        '/auth/logout',
        method: 'POST',
        body: {'refresh_token': refreshToken},
      );
    } finally {
      if (endpoint == baseUrl) _clearSession();
    }
  }

  Future<List<Map<String, dynamic>>> projects() async {
    final rows = await request('/projects') as List;
    return rows.map((row) => catalog.parse('Project', row)).toList();
  }

  Future<Map<String, dynamic>> createProject(String name, {String? key}) async {
    final requestKey =
        key ?? 'mobile-${DateTime.now().microsecondsSinceEpoch}-${_counter++}';
    return catalog.parse(
      'Project',
      await request(
        '/projects',
        method: 'POST',
        body: {'name': name, 'scenario': 'campus'},
        extra: {'Idempotency-Key': requestKey},
      ),
    );
  }

  Future<Map<String, dynamic>> replay(String project) async {
    final prefix = '/projects/$project/phase-one';
    await request('$prefix/seed', method: 'POST');
    return await request('$prefix/replay', method: 'POST')
        as Map<String, dynamic>;
  }

  Future<Map<String, dynamic>> probe(
    String project,
    Uint8List bytes,
    String name,
  ) async {
    if (bytes.length > 16 * 1024 * 1024) throw ApiFailure('探针视频不能超过 16 MiB');
    final req =
        http.MultipartRequest(
            'POST',
            Uri.parse('$baseUrl/projects/$project/phase-one/media-probe'),
          )
          ..headers['Authorization'] = 'Bearer $token'
          ..files.add(
            http.MultipartFile.fromBytes('upload', bytes, filename: name),
          );
    try {
      final response = await http.Response.fromStream(
        await client.send(req).timeout(const Duration(seconds: 30)),
      );
      final body =
          jsonDecode(utf8.decode(response.bodyBytes)) as Map<String, dynamic>;
      if (response.statusCode >= 400) {
        throw ApiFailure(
          '${body['error']?['code']}：${body['error']?['message']}',
        );
      }
      return body;
    } on TimeoutException {
      throw ApiFailure('媒体探针超时，请重试');
    }
  }

  String _withQuery(String path, Map<String, String> parameters) {
    if (parameters.isEmpty) return path;
    return '$path?${Uri(queryParameters: parameters).query}';
  }

  Future<Map<String, dynamic>> _object(
    String path, {
    String method = 'GET',
    Object? body,
  }) async =>
      await request(path, method: method, body: body) as Map<String, dynamic>;

  Future<List<Map<String, dynamic>>> _objects(String path) async =>
      (await request(path) as List).cast<Map<String, dynamic>>();

  Future<Map<String, dynamic>> extractEvents(
    String projectId, {
    bool force = false,
    double? windowHours,
  }) => _object(
    '/projects/$projectId/events/extract',
    method: 'POST',
    body: {
      'force': force,
      if (windowHours != null) 'window_hours': windowHours,
    },
  );

  Future<Map<String, dynamic>> listEvents(
    String projectId, {
    String? eventType,
    String? mood,
  }) => _object(
    _withQuery('/projects/$projectId/events', {
      if (eventType != null) 'event_type': eventType,
      if (mood != null) 'mood': mood,
    }),
  );

  Future<Map<String, dynamic>> semanticSearch(
    String projectId,
    String query, {
    String target = 'all',
    int topK = 10,
    String? eventType,
    String? mood,
  }) => _object(
    '/projects/$projectId/search',
    method: 'POST',
    body: {
      'query': query,
      'target': target,
      'top_k': topK,
      if (eventType != null) 'event_type': eventType,
      if (mood != null) 'mood': mood,
    },
  );

  Future<Map<String, dynamic>> shootingChecklist(
    String projectId, {
    String? userIntent,
    int? itemCount,
  }) => _object(
    '/projects/$projectId/shooting-checklist',
    method: 'POST',
    body: {
      if (userIntent != null) 'user_intent': userIntent,
      if (itemCount != null) 'item_count': itemCount,
    },
  );

  Future<Map<String, dynamic>> analyzeFrame(
    String projectId,
    Uint8List bytes, {
    int? clientTsMs,
    String? activeTaskId,
    String? activeTaskTitle,
    bool requestVlmAdvice = false,
  }) => _object(
    '/projects/$projectId/shooting/analyze-frame',
    method: 'POST',
    body: {
      'frame_base64': base64Encode(bytes),
      if (clientTsMs != null) 'client_ts_ms': clientTsMs,
      if (activeTaskId != null) 'active_task_id': activeTaskId,
      if (activeTaskTitle != null) 'active_task_title': activeTaskTitle,
      'request_vlm_advice': requestVlmAdvice,
    },
  );

  Future<Map<String, dynamic>> parseIntent(
    String projectId,
    String promptText, {
    int? targetDurationSec,
    String? style,
    String? mood,
  }) => _object(
    '/projects/$projectId/intent',
    method: 'POST',
    body: {
      'prompt_text': promptText,
      if (targetDurationSec != null) 'target_duration_sec': targetDurationSec,
      if (style != null) 'style': style,
      if (mood != null) 'mood': mood,
    },
  );

  Future<Map<String, dynamic>> generateStoryboard(
    String projectId, {
    double? coverageThreshold,
    String? promptOverride,
  }) => _object(
    '/projects/$projectId/storyboard/generate',
    method: 'POST',
    body: {
      if (coverageThreshold != null) 'coverage_threshold': coverageThreshold,
      if (promptOverride != null) 'prompt_override': promptOverride,
    },
  );

  Future<Map<String, dynamic>> getStoryboard(String projectId) =>
      _object('/projects/$projectId/storyboard');

  Future<List<Map<String, dynamic>>> reshootTasks(String projectId) =>
      _objects('/projects/$projectId/reshoot-tasks');

  Future<Map<String, dynamic>> updateReshootTask(
    String taskId,
    String status,
  ) => _object(
    '/reshoot-tasks/$taskId',
    method: 'PATCH',
    body: {'status': status},
  );

  Future<Map<String, dynamic>> fulfillReshootTask(
    String taskId,
    String newAssetId,
  ) => _object(
    '/reshoot-tasks/$taskId/fulfill',
    method: 'POST',
    body: {'new_asset_id': newAssetId},
  );

  Future<Map<String, dynamic>> listBgm({
    String? mood,
    String? style,
    String? energyLevel,
  }) => _object(
    _withQuery('/bgm', {
      if (mood != null) 'mood': mood,
      if (style != null) 'style': style,
      if (energyLevel != null) 'energy_level': energyLevel,
    }),
  );

  Future<Map<String, dynamic>> recommendBgm({
    String? mood,
    String? style,
    String? energyLevel,
    int? limit,
  }) => _object(
    _withQuery('/bgm/recommend', {
      if (mood != null) 'mood': mood,
      if (style != null) 'style': style,
      if (energyLevel != null) 'energy_level': energyLevel,
      if (limit != null) 'limit': limit.toString(),
    }),
  );

  Future<Map<String, dynamic>> runAgents(
    String projectId, {
    String? prompt,
    bool autoSkipMissing = false,
    double? coverageThreshold,
  }) => _object(
    '/projects/$projectId/agents/run',
    method: 'POST',
    body: {
      if (prompt != null) 'prompt': prompt,
      'auto_skip_missing': autoSkipMissing,
      if (coverageThreshold != null) 'coverage_threshold': coverageThreshold,
    },
  );

  Future<Map<String, dynamic>> confirmAgents(
    String projectId,
    String threadId,
    String action, {
    String? note,
  }) => _object(
    '/projects/$projectId/agents/${Uri.encodeComponent(threadId)}/confirm',
    method: 'POST',
    body: {'action': action, if (note != null) 'note': note},
  );

  Future<List<Map<String, dynamic>>> agentRuns(
    String projectId, {
    String? threadId,
  }) => _objects(
    _withQuery('/projects/$projectId/agents/runs', {
      if (threadId != null) 'thread_id': threadId,
    }),
  );

  Future<List<Map<String, dynamic>>> edlVersions(String projectId) =>
      _objects('/projects/$projectId/edl/versions');

  Future<Map<String, dynamic>> edlDetail(String projectId, int version) =>
      _object('/projects/$projectId/edl/$version');

  Future<Map<String, dynamic>> edlDiff(String projectId, int v1, int v2) =>
      _object('/projects/$projectId/edl/diff?v1=$v1&v2=$v2');

  Future<Map<String, dynamic>> nlEditEdl(
    String projectId,
    String instruction, {
    int? baseVersion,
  }) => _object(
    '/projects/$projectId/edl/nl-edit',
    method: 'POST',
    body: {
      'instruction': instruction,
      if (baseVersion != null) 'base_version': baseVersion,
    },
  );

  Future<Map<String, dynamic>> rollbackEdl(String projectId, int version) =>
      _object('/projects/$projectId/edl/$version/rollback', method: 'POST');

  Future<Map<String, dynamic>> renderEdl(
    String projectId,
    int version, {
    bool sync = true,
  }) => _object(
    '/projects/$projectId/edl/$version/render',
    method: 'POST',
    body: {'sync': sync},
  );

  Future<Map<String, dynamic>> projectMetrics(String projectId) =>
      _object('/projects/$projectId/metrics');

  void close() => client.close();
}
