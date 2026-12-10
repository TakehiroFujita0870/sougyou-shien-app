import test from 'node:test';
import assert from 'node:assert/strict';
import { safeAuthReason } from '../src/auth-diagnostics.mjs';

test('auth diagnostics expose only fixed provider categories and HTTP status', () => {
  assert.equal(safeAuthReason('exchange_http_403'), 'exchange_http_403');
  assert.equal(safeAuthReason('exchange_incorrect_client_credentials'),
    'exchange_incorrect_client_credentials');
  for (const value of ['token=private-secret', 'https://example.com/?code=secret',
    'exchange_http_403 secret', 'exchange_http_403\n', 'exchange_unknown_secret', undefined, null]) {
    assert.equal(safeAuthReason(value), 'unexpected');
  }
});
