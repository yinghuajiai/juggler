//     ▄▄ ▄▄ ▄▄  ▄▄▄▄  ▄▄▄▄ ▄▄    ▄▄▄▄▄ ▄▄▄▄
//     ██ ██ ██ ██ ▄▄ ██ ▄▄ ██    ██▄▄  ██▄█▄   Copyright (c) 2026 Julian Storer
//   ▄▄█▀ ▀███▀ ▀███▀ ▀███▀ ██▄▄▄ ██▄▄▄ ██ ██   Apache-2.0 - see LICENSE
// SPDX-License-Identifier: Apache-2.0

import SearchBackend, { SearchBlockedError, SearchNotConfiguredError } from 'juggler/search-backend';
import { extensionConfigResolve, httpRequest } from 'juggler/ops';
import { markUntranslated } from 'juggler/i18n';

/** This extension's id, under which its settings are stored. */
const EXTENSION_ID = '@juggler/search-backends';

/**
 * LocalBrowserSearchBackend — a search engine driven by a real browser on this
 * machine (`tools/webproxy` in the repository).
 *
 * It exists for the case an API key is a poor fit: a search that costs nothing
 * per call, and can read the results a signed-in visitor sees. The service it
 * talks to keeps one persistent Chromium profile, so the engine sees a
 * returning browser rather than a fresh script, and a site the user logged into
 * once stays logged in.
 *
 * The service is a separate process the user starts (it runs at login). When
 * it is not running, this backend says so plainly instead of failing obscurely.
 *
 * Which engine answers is the caller's choice: the request's `engine`, when it
 * names one, otherwise the setting's default. That is what lets the model pick
 * Baidu for a Chinese query and Google for a technical one in the same task.
 * @augments SearchBackend
 */
class LocalBrowserSearchBackend extends SearchBackend {
  static MANIFEST = {
    id: 'local-browser',
    name: 'Local browser',
    version: '1.0.0',
    description: 'Searches through a browser on this machine — no API key, any engine, and logins a site remembers',
    author: 'Juggler',
    requiredSettings: ['browser_search_url']
  };

  static NOT_CONFIGURED = 'The local browser service address is not set (Settings → Extensions → Web Search Services → Local browser).';

  /** How long one search may take: the browser fetches and parses a page. */
  static TIMEOUT_MS = 90000;

  /**
   * This backend's settings: the service's address and the engine to use when
   * the caller names none.
   * @param {AbortSignal} [signal] - Abort signal
   * @returns {Promise<{url: string, engine: string}>} The settings
   */
  async readSettings(signal) {
    const config = /** @type {Record<string, unknown>} */ (
      await extensionConfigResolve({ extId: EXTENSION_ID }, signal)
    );
    const url = typeof config?.browser_search_url === 'string' ? config.browser_search_url.trim() : '';
    const engine = typeof config?.browser_search_engine === 'string' ? config.browser_search_engine.trim() : '';
    return { url, engine };
  }

  /**
   * The address the search is sent to, without a trailing slash.
   * @param {string} base - The setting
   * @returns {string} The service address
   */
  serviceUrl(base) {
    return base.replace(/\/+$/, '');
  }

  /**
   * Call the service. A seam for tests.
   * @param {string} url - Full URL
   * @param {AbortSignal} [signal] - Abort signal
   * @returns {Promise<{status: number, body: string}>} The response
   */
  send(url, signal) {
    return httpRequest({
      method: 'GET',
      url,
      // The user named this service, and it is on their own machine.
      allowPrivateHosts: true,
      timeoutMs: LocalBrowserSearchBackend.TIMEOUT_MS
    }, signal);
  }

  /**
   * The folder the service runs from, for the message that says how to start it.
   * The address alone does not say where it lives, so the setting's own page
   * gives it: the repository's tools/webproxy beside this extension's source.
   * @param {string} _base - The service's address
   * @returns {string} A folder to name
   */
  serviceFolder(_base) {
    return 'tools/webproxy';
  }

  /**
   * @param {import('juggler/search-backend').SearchRequest} request - What to search for
   * @returns {Promise<import('juggler/search-backend').SearchResponse>} The results
   */
  async search(request) {
    const { url: base, engine: fallbackEngine } = await this.readSettings(request.signal);
    if (!base) throw new SearchNotConfiguredError(markUntranslated(LocalBrowserSearchBackend.NOT_CONFIGURED));

    const engine = request.engine || fallbackEngine;
    const params = new URLSearchParams({ q: request.query, n: `${request.count || 10}` });
    if (engine) params.set('engine', engine);

    let response;
    try {
      response = await this.send(`${this.serviceUrl(base)}/search?${params}`, request.signal);
    } catch (error) {
      // An unreachable service is the ordinary first-run case, not a crash.
      throw new SearchNotConfiguredError(markUntranslated(
        `The local browser service at ${this.serviceUrl(base)} is not answering. ` +
        `Start it with start.bat in ${this.serviceFolder(base)}, or clear the address in Settings.`
      ));
    }

    /** @type {Record<string, unknown> | null} */
    let payload = null;
    try {
      payload = JSON.parse(response.body);
    } catch {
      // Reported below as an unreadable answer.
    }

    if (response.status === 502 || response.status === 503) {
      const message = typeof payload?.message === 'string' ? payload.message : '';
      // A challenge or a rate limit is the case the tool's rest period is for.
      if (/challenge|human check|rate-limit|rate limit|验证|限流/i.test(message)) {
        throw new SearchBlockedError(markUntranslated(message || `${engine || 'The engine'} refused the search.`), { retryAfterMs: 60000 });
      }
      throw new Error(markUntranslated(message || `The local browser service answered HTTP ${response.status}.`));
    }
    if (response.status < 200 || response.status >= 300) {
      throw new Error(markUntranslated(
        `The local browser service answered HTTP ${response.status}: ${
          typeof payload?.message === 'string' ? payload.message : response.body.slice(0, 200)
        }`
      ));
    }
    if (!payload || !Array.isArray(payload.results)) {
      throw new Error(markUntranslated('The local browser service returned a response with no result list.'));
    }

    /** @type {import('juggler/search-backend').SearchResultItem[]} */
    const results = [];
    for (const item of payload.results) {
      if (!item || typeof item !== 'object') continue;
      const entry = /** @type {Record<string, unknown>} */ (item);
      const url = typeof entry.url === 'string' ? entry.url : '';
      if (!url) continue;
      results.push({
        title: typeof entry.title === 'string' && entry.title ? entry.title : url,
        url,
        description: typeof entry.snippet === 'string' ? entry.snippet : ''
      });
    }
    return { results };
  }
}

export default LocalBrowserSearchBackend;
