/// Decides when a chat request carries `session_top_k`.
///
/// The server keeps a top-k per session (also set by typing `/topk 40`),
/// and an absent field leaves it alone. Same rules as
/// [SessionTemperatureSync]: send the Settings value on a session's first
/// request and after any change; a value counts as sent only after
/// [confirm].
class SessionTopKSync {
  /// The wire value `session_top_k` takes for Auto.
  static const auto = 'auto';

  final Map<String, Object> _confirmed = <String, Object>{};

  /// The `session_top_k` for the next request on [sessionId] ([topK], null
  /// for Auto), or null to leave the field out. Does not record anything.
  Object? pending(String sessionId, int? topK) {
    final Object wanted = topK ?? auto;
    return _confirmed[sessionId] == wanted ? null : wanted;
  }

  /// The server accepted a request that carried [sent] for [sessionId].
  void confirm(String sessionId, Object sent) => _confirmed[sessionId] = sent;

  /// Forget what the server holds for [sessionId] (its request failed).
  void forget(String sessionId) => _confirmed.remove(sessionId);

  /// Forget every session (a different or restarted server).
  void reset() => _confirmed.clear();
}
