// Never return arbitrary provider messages, URLs, credentials or response bodies.
export function safeAuthReason(message) {
  const match = /^exchange_http_[1-5][0-9]{2}$/.exec(message ?? '');
  if (match && match[0] === message) return message;
  const allowed = new Set(['exchange_invalid_payload', 'exchange_missing_token',
    'exchange_transport_failure', 'exchange_invalid_json', 'exchange_provider_error',
    'exchange_missing_verifier',
    'exchange_incorrect_client_credentials', 'exchange_bad_verification_code',
    'exchange_incorrect_code_verifier', 'exchange_redirect_uri_mismatch',
    'exchange_invalid_client', 'exchange_access_denied']);
  return allowed.has(message) ? message : 'unexpected';
}
