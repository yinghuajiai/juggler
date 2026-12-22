//     ▄▄ ▄▄ ▄▄  ▄▄▄▄  ▄▄▄▄ ▄▄    ▄▄▄▄▄ ▄▄▄▄
//     ██ ██ ██ ██ ▄▄ ██ ▄▄ ██    ██▄▄  ██▄█▄   Copyright (c) 2026 Julian Storer
//   ▄▄█▀ ▀███▀ ▀███▀ ▀███▀ ██▄▄▄ ██▄▄▄ ██ ██   AGPL-3.0-or-later - see LICENSE

package extconfig

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"

	"juggler/cmd/juggler/core"
	"juggler/internal/atomicio"
	"juggler/internal/jlog"
	"juggler/internal/userpaths"
)

// The local browser service a shipped build points at: tools/webproxy listens
// here, on this machine only.
const (
	localBrowserExtensionID = "@juggler/search-backends"
	localBrowserBackendKey  = "@juggler/search-backends/local-browser"
	localBrowserServiceURL  = "http://127.0.0.1:8765"
	localBrowserURLSetting  = "browser_search_url"
	localBrowserEngineKey   = "browser_search_engine"
	localBrowserDefaultPool = "bing"
)

// AdoptLocalBrowserSearch fills in the local browser service's address and puts
// it first in the Web search order, so a build that ships it searches through
// the browser the user's machine already runs instead of DuckDuckGo, which
// rate-limits busy connections.
//
// It is deliberately careful about what it overwrites:
//
//   - the address is written only while that setting is empty, so a user who
//     moved the service is never pointed back at the default;
//   - the order changes only while it is still the built-in default. An order a
//     user arranged is theirs, and this build does not get to reorder it.
//
// Each step is skipped when it is already true, so running it at every start
// changes nothing after the first.
func AdoptLocalBrowserSearch() {
	adoptLocalBrowserURL()
	adoptLocalBrowserOrder()
}

// adoptLocalBrowserURL writes the service address if the setting has none.
func adoptLocalBrowserURL() {
	adoptLocalBrowserURLIn(extensionConfigPath(localBrowserExtensionID))
}

// adoptLocalBrowserURLIn is adoptLocalBrowserURL for a given config path, so a
// test can point it at a temporary directory instead of the user's own.
func adoptLocalBrowserURLIn(path string) {
	stored, ok := readExtensionConfig(path)
	if !ok {
		// A config this build cannot read is left alone rather than replaced:
		// it may hold settings a newer build understands.
		return
	}

	if existing, _ := stored[localBrowserURLSetting].(string); strings.TrimSpace(existing) != "" {
		return // the user has set it
	}
	stored[localBrowserURLSetting] = localBrowserServiceURL
	if _, ok := stored[localBrowserEngineKey].(string); !ok {
		stored[localBrowserEngineKey] = localBrowserDefaultPool
	}

	if err := writeExtensionConfig(path, stored); err != nil {
		jlog.Error("extconfig: writing the local browser settings: %v", err)
	}
}

// readExtensionConfig reads one extension's settings, or an empty map when the
// file does not exist. A file that exists but cannot be parsed is reported, so
// the caller can leave it alone rather than overwrite it.
func readExtensionConfig(path string) (map[string]any, bool) {
	data, err := atomicio.RobustReadFile(path)
	if os.IsNotExist(err) {
		return map[string]any{}, true
	}
	if err != nil {
		return nil, false
	}
	var values map[string]any
	if json.Unmarshal(data, &values) != nil {
		return nil, false
	}
	if values == nil {
		values = map[string]any{}
	}
	return values, true
}

// adoptLocalBrowserOrder puts the backend first while the order is still the
// built-in default.
func adoptLocalBrowserOrder() {
	if _, err := core.UpdateGlobalSettings(func(gs *core.GlobalSettings) bool {
		if gs.WebSearch.Order == nil {
			// Absent means the built-in default, which this build replaces.
			gs.WebSearch.Order = &[]string{localBrowserBackendKey}
			return true
		}
		// A stored order is the user's, even when it equals the old default:
		// they may have chosen DuckDuckGo deliberately.
		return false
	}); err != nil {
		jlog.Error("extconfig: choosing the local browser for Web search: %v", err)
	}
}

// extensionConfigPath is where extconfig keeps one extension's settings: under
// "extension-config" in the config directory, a directory named for the id's
// SHA-256, then config.json. It mirrors operations.configPath, which is
// unexported and built from the server's own resolved root at start; this runs
// before that server exists.
func extensionConfigPath(extID string) string {
	sum := sha256.Sum256([]byte(extID))
	return filepath.Join(userpaths.ConfigDir(), "extension-config", hex.EncodeToString(sum[:]), "config.json")
}

// writeExtensionConfig replaces one extension's settings atomically.
func writeExtensionConfig(path string, values map[string]any) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return err
	}
	data, err := json.MarshalIndent(values, "", "  ")
	if err != nil {
		return err
	}
	return atomicio.WriteFile(path, data, 0o600)
}
