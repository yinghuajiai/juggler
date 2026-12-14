//     ▄▄ ▄▄ ▄▄  ▄▄▄▄  ▄▄▄▄ ▄▄    ▄▄▄▄▄ ▄▄▄▄
//     ██ ██ ██ ██ ▄▄ ██ ▄▄ ██    ██▄▄  ██▄█▄   Copyright (c) 2026 Julian Storer
//   ▄▄█▀ ▀███▀ ▀███▀ ▀███▀ ██▄▄▄ ██▄▄▄ ██ ██   AGPL-3.0-or-later - see LICENSE

/**
 * The dialogs the model and services layers raise, as a typed port rather than
 * the `window.*` globals.
 *
 * The dialogs themselves are a component and this is a service, so the
 * dependency runs one way, as it does for {@link ./settings-launcher.js}:
 * `modal-dialog.js` registers its presenters as it loads, and the model and the
 * services ask {@link uiPort} for them without importing the component. Opening
 * settings is the one UI command not here; it has its own port,
 * `settings-launcher.js`.
 *
 * {@link uiPort} answers null until a presenter is registered — the engine
 * realm, a headless page, a test that mounts no UI — and every caller decides
 * what that means for it (a refusal falls back to an inline warning; a
 * confirmation the user cannot be asked proceeds). A test stands in for the
 * whole port with {@link registerUiPort} and puts the real one back with the
 * restorer it returns.
 *
 * The `window.show*` globals stay, as the API extensions reach the dialogs by.
 * @module services/ui-port
 */

import { t } from '../../sdk/lib/i18n.js';

/**
 * @typedef {object} ConfirmOptions
 * @property {string} [confirmText] - Confirm button label
 * @property {string} [cancelText] - Cancel button label
 * @property {boolean} [danger] - Style the confirm button as destructive
 */

/**
 * @typedef {object} UiPort
 * @property {(message: string, title?: string) => Promise<unknown>} alert - An alert with an OK button; settles when dismissed
 * @property {(message: string, title?: string, options?: ConfirmOptions) => Promise<boolean|null>} confirm - True when confirmed; false or null (dismissed) otherwise
 * @property {(message: string, defaultValue?: string, title?: string) => Promise<string|null>} prompt - The entered text, or null when cancelled
 * @property {(message: string, choices: string[], title?: string, allowCustom?: boolean, options?: {noneText?: string}) => Promise<string|null>} choice - The chosen (or typed) answer, or null
 * @property {(message: string, options?: {duration?: number}) => void} notice - A transient notice; `duration` 0 stays until dismissed
 */

/** @type {UiPort|null} */
let port = null;

/**
 * Ask, the one way, before an action that copies a whole conversation.
 *
 * Forking from a message and duplicating both clone the entire document first
 * and cut or keep it afterwards, so both cost a full copy on a slow disk — a
 * stray click once started a copy of a 285 MB conversation that could not be
 * cancelled. Anchored copy says what will happen; the source is not touched
 * either way.
 *
 * A page with no presenter (the engine realm, a headless test) proceeds: there
 * is nobody to ask, and the action is what was asked for.
 * @param {string} title - The question
 * @param {string} body - What the action will do
 * @param {string} confirmText - The confirm button's label
 * @returns {Promise<boolean>} True when it may go ahead
 */
export async function confirmConversationCopy(title, body, confirmText) {
  const presenters = uiPort();
  if (!presenters) {
    return true;
  }
  return !!(await presenters.confirm(body, title, { confirmText, cancelText: t('Cancel') }));
}

/**
 * Copying a conversation that is still running.
 *
 * The server snapshots the live document, so a copy made mid-turn is a copy of
 * a half-written answer. A fork or a handoff already refuses or asks in this
 * case; a plain duplicate used to go ahead silently. The copy is the user's
 * call, so this asks rather than refuses, and a page with no presenter cannot
 * be asked and proceeds (the same rule as {@link confirmConversationCopy}).
 * @param {boolean} running - Whether the source has a turn in flight
 * @returns {Promise<boolean>} True when it may go ahead
 */
export async function confirmCopyWhileRunning(running) {
  if (!running) {
    return true;
  }
  const presenters = uiPort();
  if (!presenters) {
    return true;
  }
  return !!(await presenters.confirm(
    t('This conversation is still working. The copy will hold the turn as far as it has got, not its answer.'),
    t('Copy a conversation that is still running?'),
    { confirmText: t('Copy anyway'), cancelText: t('Cancel') }
  ));
}

/**
 * Register the presenters that actually show the dialogs.
 *
 * Called once by `modal-dialog.js`; the returned function puts the previous
 * port back, which is how a test stands in for it for the length of one case.
 * @param {UiPort|null} next - The presenters, or null for none
 * @returns {() => void} Restores the port that was registered before this call
 */
export function registerUiPort(next) {
  const previous = port;
  port = next;
  return () => { port = previous; };
}

/**
 * The registered dialog presenters, or null when none is mounted.
 * @returns {UiPort|null} The port
 */
export function uiPort() {
  return port;
}
