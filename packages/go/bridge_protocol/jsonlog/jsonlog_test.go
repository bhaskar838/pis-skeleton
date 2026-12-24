package jsonlog_test

import (
	"bytes"
	"encoding/json"
	"errors"
	"log/slog"
	"os"
	"reflect"
	"strings"
	"testing"
	"time"

	"dcs-pis.app/bridge/protocol/jsonlog"
)

func write(t *testing.T, log func(*slog.Logger)) map[string]any {
	t.Helper()
	var out bytes.Buffer
	log(jsonlog.New(&out, "svc", slog.LevelInfo))
	if out.Len() == 0 {
		return nil
	}
	var line map[string]any
	if err := json.Unmarshal(out.Bytes(), &line); err != nil {
		t.Fatalf("not one JSON line: %v in %s", err, out.String())
	}
	return line
}

func TestTheSharedExamples(t *testing.T) {
	text, err := os.ReadFile("../../../../contracts/examples/bridge/redaction.json")
	if err != nil {
		t.Fatal(err)
	}
	var examples struct {
		Fields []struct {
			Key           string
			Value, Logged any
		}
		Texts []struct {
			Text   []string
			Logged string
		}
	}
	if err := json.Unmarshal(text, &examples); err != nil {
		t.Fatal(err)
	}
	if len(examples.Fields) == 0 || len(examples.Texts) == 0 {
		t.Fatal("no examples")
	}
	for _, e := range examples.Fields {
		line := write(t, func(log *slog.Logger) { log.Info("m", slog.Any(e.Key, e.Value)) })
		if got := line["extra"].(map[string]any)[e.Key]; !reflect.DeepEqual(got, e.Logged) {
			t.Errorf("%s: logged %v, not %v", e.Key, got, e.Logged)
		}
	}
	for _, e := range examples.Texts {
		whole := strings.Join(e.Text, "")
		line := write(t, func(log *slog.Logger) {
			log.Info(whole, slog.String("said", whole), slog.Any("err", errors.New(whole)))
		})
		extra := line["extra"].(map[string]any)
		if line["msg"] != e.Logged || extra["said"] != e.Logged || extra["err"] != e.Logged {
			t.Errorf("%q: logged %v", e.Logged, line)
		}
	}
}

func TestALineHasEveryServicesFields(t *testing.T) {
	line := write(t, func(log *slog.Logger) {
		log.With(slog.String(jsonlog.TenantID, "t_abc"), slog.String(jsonlog.Logger, "relay")).
			Warn("hello", slog.Int("rows", 3), slog.Duration("took", time.Second))
	})
	for _, key := range []string{"ts", "trace_id", "workflow_id", "request_id", "org_id"} {
		if _, there := line[key]; !there {
			t.Errorf("no %s", key)
		}
	}
	want := map[string]any{
		"level": "warning", "logger": "relay", "service": "svc", "msg": "hello", "tenant_id": "t_abc",
		"extra": map[string]any{"rows": 3.0, "took": "1s"},
	}
	for key, value := range want {
		if !reflect.DeepEqual(line[key], value) {
			t.Errorf("%s: %v, not %v", key, line[key], value)
		}
	}
}

func TestGroupsAndOtherTypes(t *testing.T) {
	line := write(t, func(log *slog.Logger) {
		log.WithGroup("job").With(slog.String(jsonlog.OrgID, "o")).Error("m",
			slog.Group("inner", slog.String("password", "p"), slog.Int("n", 1)),
			slog.Any("struct", struct{ Token, Kind string }{"t", "k"}),
			slog.Any("bytes", []byte("x")),
			slog.Time("at", time.Unix(0, 0)),
		)
		log.WithGroup("").Debug("too quiet to log")
	})
	want := map[string]any{"job": map[string]any{
		"org_id": "o",
		"inner":  map[string]any{"password": "[REDACTED]", "n": 1.0},
		"struct": map[string]any{"Token": "[REDACTED]", "Kind": "k"},
		"bytes":  "[REDACTED]",
		"at":     "1970-01-01T00:00:00Z",
	}}
	if !reflect.DeepEqual(line["extra"], want) {
		t.Errorf("logged %v", line["extra"])
	}
	secret := write(t, func(log *slog.Logger) { log.Info("m", slog.Group("credentials", slog.String("user", "sa"))) })
	if !reflect.DeepEqual(secret["extra"], map[string]any{"credentials": "[REDACTED]"}) {
		t.Errorf("logged %v", secret["extra"])
	}
}

func TestADeepValueIsCut(t *testing.T) {
	deep := map[string]any{}
	at := deep
	for range 20 {
		next := map[string]any{}
		at["k"] = next
		at = next
	}
	var out bytes.Buffer
	jsonlog.New(&out, "svc", slog.LevelDebug).Debug("m", slog.Any("deep", deep))
	if !strings.Contains(out.String(), "[TRUNCATED]") {
		t.Error(out.String())
	}
}
