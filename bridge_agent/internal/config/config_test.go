package config

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func read(t *testing.T, text string) (Config, error) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "agent.json")
	if err := os.WriteFile(path, []byte(text), 0o600); err != nil {
		t.Fatal(err)
	}
	return Read(path)
}

func TestTheFilesValuesOverTheDefaults(t *testing.T) {
	c, err := Read(filepath.Join(t.TempDir(), "none.json"))
	if err != nil || c.Relay != Relay || c.DataDir != dataDir() || c.LogDir != logDir() || c.CAFile != "" ||
		c.Downloads != Downloads {
		t.Errorf("without a file: %+v, %v", c, err)
	}
	dir, err := json.Marshal(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	c, err = read(t, "\xef\xbb\xbf"+`{"relay": "localhost:8443", "data_dir": `+string(dir)+`}`)
	if err != nil || c.Relay != "localhost:8443" || c.LogDir != logDir() {
		t.Errorf("%+v, %v", c, err)
	}
	for _, place := range []string{"https://files.example.com/", "http://127.0.0.1:9000/bridge/", "http://localhost:9000/"} {
		if c, err := read(t, `{"downloads": "`+place+`"}`); err != nil || c.Downloads != place {
			t.Errorf("%+v, %v", c, err)
		}
	}
}

func TestAFileThatIsWrongIsRefused(t *testing.T) {
	for _, text := range []string{
		``, `{`, `{"relay": "bridge.example.com"}`, `{"relay": ":443"}`, `{"relay": "a:0"}`, `{"relay": "a:https"}`,
		`{"relay": "a:70000"}`, `{"data_dir": "data"}`, `{"log_dir": "logs"}`, `{"rely": "a:443"}`, `{} {}`,
		`{"page": "0.0.0.0:18473"}`, `{"page": "192.168.1.5:18473"}`, `{"page": "localhost:18473"}`, `{"page": "127.0.0.1:0"}`,
		`{"downloads": ""}`, `{"downloads": "files.example.com/"}`, `{"downloads": "https://files.example.com/bridge"}`,
		`{"downloads": "http://files.example.com/"}`, `{"downloads": "http://192.168.1.5/"}`, `{"downloads": "file:///bridge/"}`,
	} {
		if c, err := read(t, text); err == nil {
			t.Errorf("%s: %+v", text, c)
		}
	}
}
