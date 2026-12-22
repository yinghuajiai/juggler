//     ▄▄ ▄▄ ▄▄  ▄▄▄▄  ▄▄▄▄ ▄▄    ▄▄▄▄▄ ▄▄▄▄
//     ██ ██ ██ ██ ▄▄ ██ ▄▄ ██    ██▄▄  ██▄█▄   Copyright (c) 2026 Julian Storer
//   ▄▄█▀ ▀███▀ ▀███▀ ▀███▀ ██▄▄▄ ██▄▄▄ ██ ██   Apache-2.0 - see LICENSE
// SPDX-License-Identifier: Apache-2.0

/**
 * Unit tests: the local browser search backend.
 *
 * The service itself is a separate process, so these drive the backend over a
 * scripted `send`, the seam its requests go through. What they hold is the
 * contract Guggler's WebSearch tool relies on: the engine the caller names
 * wins, an unreachable service is a setup problem and not a crash, and a
 * challenge becomes a block the tool can rest on rather than a failure.
 * @module unit-tests/local-browser-backend-test
 */

import LocalBrowserSearchBackend from '../search-backends/local-browser-backend.js';

/**
 * A backend whose settings and requests are scripted.
 * @param {{url?: string, engine?: string}} settings - What the settings return
 * @param {Array<{status: number, body: string} | Error>} responses - What each request answers
 * @returns {{backend: LocalBrowserSearchBackend, calls: string[]}} The backend and its request log
 */
function scripted(settings, responses) {
  const backend = new LocalBrowserSearchBackend();
  /** @type {string[]} */
  const calls = [];
  const queue = [...responses];
  /** @type {any} */ (backend).readSettings = async () => ({
    url: settings.url ?? 'http://127.0.0.1:8765',
    engine: settings.engine ?? ''
  });
  /** @type {any} */ (backend).send = async (/** @type {string} */ url) => {
    calls.push(url);
    const next = queue.shift();
    if (!next) throw new Error('the test scripted fewer responses than were requested');
    if (next instanceof Error) throw next;
    return { status: next.status, body: next.body };
  };
  return { backend, calls };
}

/**
 * @param {unknown} error - What was thrown
 * @returns {string} Its name
 */
function nameOf(error) {
  return error && typeof error === 'object' && 'name' in error ? /** @type {any} */ (error).name : '';
}

/**
 * @returns {Promise<{passed: number, failed: number, errors: string[]}>} Test results
 */
export async function runTests() {
  /** @type {Array<{name: string, fn: () => Promise<void>}>} */
  const tests = [];
  /** @type {string[]} */
  const errors = [];

  tests.push({
    name: 'the engine the caller names wins over the default',
    fn: async () => {
      const { backend, calls } = scripted({ engine: 'bing' }, [{
        status: 200,
        body: JSON.stringify({ results: [{ title: 'T', url: 'https://example.com', snippet: 'S' }] })
      }]);
      const response = await backend.search({ query: 'asyncio', count: 5, engine: 'baidu' });
      if (response.results.length !== 1) throw new Error(`expected one result, got ${response.results.length}`);
      const sent = calls[0] ?? '';
      if (!sent.includes('engine=baidu')) throw new Error(`the named engine was not sent: ${sent}`);
    }
  });

  tests.push({
    name: 'the default engine is used when the caller names none',
    fn: async () => {
      const { backend, calls } = scripted({ engine: 'baidu' }, [{ status: 200, body: '{"results":[]}' }]);
      await backend.search({ query: 'asyncio', count: 5 });
      const sent = calls[0] ?? '';
      if (!sent.includes('engine=baidu')) throw new Error(`the default engine was not sent: ${sent}`);
    }
  });

  tests.push({
    name: 'an unset address is a setup problem, not a request',
    fn: async () => {
      const { backend, calls } = scripted({ url: '' }, []);
      try {
        await backend.search({ query: 'asyncio', count: 5 });
      } catch (error) {
        if (nameOf(error) !== 'SearchNotConfiguredError') throw new Error(`wrong error: ${nameOf(error)}`, { cause: error });
        if (calls.length !== 0) throw new Error('a request was sent with no address set', { cause: error });
        return;
      }
      throw new Error('a search with no address set did not throw');
    }
  });

  tests.push({
    name: 'a service that is not running is reported as not configured',
    fn: async () => {
      const { backend } = scripted({}, [new Error('connect ECONNREFUSED')]);
      try {
        await backend.search({ query: 'asyncio', count: 5 });
      } catch (error) {
        if (nameOf(error) !== 'SearchNotConfiguredError') throw new Error(`wrong error: ${nameOf(error)}`, { cause: error });
        if (!String(/** @type {Error} */ (error).message).includes('not answering')) {
          throw new Error('the message does not say the service is not answering', { cause: error });
        }
        return;
      }
      throw new Error('an unreachable service did not throw');
    }
  });

  tests.push({
    name: 'a challenge is a rest-able block, not a plain failure',
    fn: async () => {
      const { backend } = scripted({}, [{
        status: 502,
        body: JSON.stringify({ status: 'error', message: '百度 asked for a human check; it is rate-limiting this connection' })
      }]);
      try {
        await backend.search({ query: 'asyncio', count: 5 });
      } catch (error) {
        if (nameOf(error) !== 'SearchBlockedError') throw new Error(`wrong error: ${nameOf(error)}`, { cause: error });
        const wait = /** @type {any} */ (error).retryAfterMs;
        if (!(wait > 0)) throw new Error('a block named no rest period', { cause: error });
        return;
      }
      throw new Error('a challenge did not throw');
    }
  });

  tests.push({
    name: 'results become the tool\'s shape, and entries without a url are dropped',
    fn: async () => {
      const { backend } = scripted({}, [{
        status: 200,
        body: JSON.stringify({
          results: [
            { title: 'One', url: 'https://example.com/1', snippet: 'first' },
            { title: 'No url', snippet: 'dropped' },
            { url: 'https://example.com/2' }
          ]
        })
      }]);
      const response = await backend.search({ query: 'asyncio', count: 10 });
      if (response.results.length !== 2) throw new Error(`expected two results, got ${response.results.length}`);
      const first = response.results[0];
      const second = response.results[1];
      if (!first || !second) throw new Error('expected two results');
      if (first.description !== 'first') throw new Error('the snippet was not mapped to description');
      if (second.title !== 'https://example.com/2') throw new Error('an untitled result should fall back to its url');
    }
  });

  let passed = 0;
  for (const test of tests) {
    try {
      await test.fn();
      passed++;
    } catch (error) {
      errors.push(`${test.name}: ${error instanceof Error ? error.message : String(error)}`);
    }
  }
  return { passed, failed: tests.length - passed, errors };
}
