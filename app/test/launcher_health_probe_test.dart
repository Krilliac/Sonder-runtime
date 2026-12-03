import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:sonder_runtime/launcher_health.dart';
import 'package:sonder_runtime/local_manager_native.dart' as native_mgr;

const _token = 'tttttttttttttttttttttttttttttttttttttttt'; // 40 chars

/// A loopback stand-in for the managed runtime's launcher-health route.
///
/// With [proxyDeclared] it follows `launcher_health.admitted_nonce` behind a
/// declared TLS proxy: it signs only for exactly one valid request proof and
/// answers everything else with the generic 404. Without it, a nonce-only
/// probe is signed too (direct loopback). The request proof is checked
/// against [launcherHealthRequestProof], which launcher_health_test.dart pins
/// to vectors computed by the Python runtime.
Future<HttpServer> _fakeRuntime({
  required bool proxyDeclared,
  String token = _token,
}) async {
  final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
  server.listen((request) async {
    final nonce = request.headers.value(launcherHealthNonceHeader) ?? '';
    final proofs =
        request.headers[launcherHealthRequestProofHeader] ?? const <String>[];
    var admitted = RegExp(r'^[0-9a-f]{64}$').hasMatch(nonce) &&
        request.uri.path == launcherHealthPath;
    if (admitted && proofs.isEmpty) {
      admitted = !proxyDeclared;
    } else if (admitted) {
      admitted = proofs.length == 1 &&
          proofs.single == launcherHealthRequestProof(token, nonce);
    }
    final response = request.response
      ..headers.contentType = ContentType.json;
    if (!admitted) {
      response
        ..statusCode = HttpStatus.notFound
        ..write(jsonEncode({
          'error': {'message': 'not found', 'type': 'not_found'},
        }));
    } else {
      final payload = <String, dynamic>{
        'identity': 'sonder-launcher-health-v3',
        'service': 'sonder-serve',
        'version': 3,
        'role': launcherHealthManagedRole,
        'pid': 4321,
        'port': server.port,
        'nonce': nonce,
      };
      payload['proof'] = launcherHealthResponseProof(payload, token);
      response.write(jsonEncode(payload));
    }
    await response.close();
  });
  return server;
}

void main() {
  test('the probe proves its token so a runtime behind a TLS proxy answers',
      () async {
    final server = await _fakeRuntime(proxyDeclared: true);
    addTearDown(() => server.close(force: true));
    expect(
      await native_mgr.LocalManager.probeLauncherHealth(_token,
          port: server.port),
      isTrue,
    );
  });

  test('a direct loopback runtime still answers the probe', () async {
    final server = await _fakeRuntime(proxyDeclared: false);
    addTearDown(() => server.close(force: true));
    expect(
      await native_mgr.LocalManager.probeLauncherHealth(_token,
          port: server.port),
      isTrue,
    );
  });

  test('a runtime holding another token is not ours', () async {
    final server =
        await _fakeRuntime(proxyDeclared: false, token: 'u' * 40);
    addTearDown(() => server.close(force: true));
    expect(
      await native_mgr.LocalManager.probeLauncherHealth(_token,
          port: server.port),
      isFalse,
    );
  });
}
