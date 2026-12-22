//     ▄▄ ▄▄ ▄▄  ▄▄▄▄  ▄▄▄▄ ▄▄    ▄▄▄▄▄ ▄▄▄▄
//     ██ ██ ██ ██ ▄▄ ██ ▄▄ ██    ██▄▄  ██▄█▄   Copyright (c) 2026 Julian Storer
//   ▄▄█▀ ▀███▀ ▀███▀ ▀███▀ ██▄▄▄ ██▄▄▄ ██ ██   AGPL-3.0-or-later - see LICENSE

package extconfig

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

// TestAdoptLocalBrowserURLFillsAnEmptySetting: a fresh install gets the
// service address, so the backend is usable the first time Juggler starts.
func TestAdoptLocalBrowserURLFillsAnEmptySetting(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.json")
	adoptLocalBrowserURLIn(path)

	values, ok := readExtensionConfig(path)
	if !ok {
		t.Fatal("the file the upgrade wrote cannot be read back")
	}
	if got := values[localBrowserURLSetting]; got != localBrowserServiceURL {
		t.Errorf("%s = %v, want %q", localBrowserURLSetting, got, localBrowserServiceURL)
	}
	if got := values[localBrowserEngineKey]; got != localBrowserDefaultPool {
		t.Errorf("%s = %v, want %q", localBrowserEngineKey, got, localBrowserDefaultPool)
	}
}

// TestAdoptLocalBrowserURLKeepsAChosenAddress: an address the user set is
// never replaced by the default.
func TestAdoptLocalBrowserURLKeepsAChosenAddress(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.json")
	if err := writeExtensionConfig(path, map[string]any{
		localBrowserURLSetting: "http://127.0.0.1:9999",
		localBrowserEngineKey:  "baidu",
	}); err != nil {
		t.Fatalf("seeding the config: %v", err)
	}

	adoptLocalBrowserURLIn(path)

	values, _ := readExtensionConfig(path)
	if got := values[localBrowserURLSetting]; got != "http://127.0.0.1:9999" {
		t.Errorf("the chosen address was replaced: %v", got)
	}
	if got := values[localBrowserEngineKey]; got != "baidu" {
		t.Errorf("the chosen engine was replaced: %v", got)
	}
}

// TestAdoptLocalBrowserURLIsIdempotent: running it at every start changes
// nothing after the first.
func TestAdoptLocalBrowserURLIsIdempotent(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.json")
	adoptLocalBrowserURLIn(path)
	first, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("reading the first write: %v", err)
	}
	adoptLocalBrowserURLIn(path)
	second, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("reading the second write: %v", err)
	}
	if string(first) != string(second) {
		t.Errorf("a second run rewrote the file:\n%s\n---\n%s", first, second)
	}
}

// TestAdoptLocalBrowserURLLeavesAnUnreadableFileAlone: a config another build
// wrote must not be clobbered because this one cannot parse it.
func TestAdoptLocalBrowserURLLeavesAnUnreadableFileAlone(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.json")
	const broken = `{"browser_search_url": `
	if err := os.WriteFile(path, []byte(broken), 0o600); err != nil {
		t.Fatalf("seeding a broken config: %v", err)
	}

	adoptLocalBrowserURLIn(path)

	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("reading after the upgrade: %v", err)
	}
	if string(data) != broken {
		t.Errorf("an unreadable config was replaced: %s", data)
	}
}

// TestAdoptLocalBrowserURLPreservesOtherSettings: the file is shared with every
// other setting of the extension, and the upgrade only adds its own.
func TestAdoptLocalBrowserURLPreservesOtherSettings(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.json")
	if err := writeExtensionConfig(path, map[string]any{"tavily_api_key": "kept"}); err != nil {
		t.Fatalf("seeding the config: %v", err)
	}

	adoptLocalBrowserURLIn(path)

	values, _ := readExtensionConfig(path)
	if got := values["tavily_api_key"]; got != "kept" {
		t.Errorf("an unrelated setting was lost: %v", got)
	}
	encoded, _ := json.Marshal(values)
	if len(encoded) == 0 {
		t.Error("the config came back empty")
	}
}
