// Package jsonlog writes the Bridge's log lines as every DCS service writes them (dcs_common.logging, SPEC §12): one
// JSON object a line with the same fields, and nothing in it that a log may not hold. Fields named like a secret or a
// personal detail are replaced; tokens and e-mail addresses inside any text are masked.
package jsonlog

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"regexp"
	"slices"
	"strings"
	"sync"
	"time"
)

const (
	redacted  = "[REDACTED]"
	truncated = "[TRUNCATED]"
	maxDepth  = 8
)

// The rules of dcs_common.logging. contracts/examples/bridge/redaction.json keeps the two alike.
var (
	sensitiveKey = regexp.MustCompile(`(?i)(pass(word|wd)?|secret|token|authori[sz]ation|cookie|api[_-]?key|\bdek\b|` +
		`wrapped_dek|private[_-]?key|credential|ciphertext)`)
	personalKey = regexp.MustCompile(`(?i)^(email|phone|mobile|full_name|name|address|pan|aadhaar)$`)
	jwt         = regexp.MustCompile(`eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}`)
	bearer      = regexp.MustCompile(`(?i)bearer\s+[A-Za-z0-9._~+/=-]+`)
	email       = regexp.MustCompile(`([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9.-]+\.[A-Za-z]{2,})`)
)

// Scrub masks tokens and e-mail addresses inside text.
func Scrub(text string) string {
	text = jwt.ReplaceAllLiteralString(text, redacted)
	text = bearer.ReplaceAllLiteralString(text, "Bearer "+redacted)
	return maskEmail(text)
}

func maskEmail(text string) string { return email.ReplaceAllString(text, "${1}***@${2}") }

func redact(key string, value any, depth int) any {
	if key != "" && sensitiveKey.MatchString(key) {
		return redacted
	}
	if key != "" && value != nil && personalKey.MatchString(key) {
		if text, ok := value.(string); ok && strings.Contains(text, "@") {
			return maskEmail(text)
		}
		return redacted
	}
	if depth > maxDepth {
		return truncated
	}
	switch v := value.(type) {
	case nil, bool, int, int64, uint64, float64, json.Number:
		return v
	case string:
		return Scrub(v)
	case []byte:
		return redacted
	case time.Time:
		return v.UTC().Format(time.RFC3339Nano)
	case time.Duration:
		return v.String()
	case error:
		return Scrub(v.Error())
	case fmt.Stringer:
		return Scrub(v.String())
	case map[string]any:
		out := make(map[string]any, len(v))
		for k, item := range v {
			out[k] = redact(k, item, depth+1)
		}
		return out
	case []any:
		out := make([]any, len(v))
		for i, item := range v {
			out[i] = redact("", item, depth+1)
		}
		return out
	default: // any other type: as JSON reads it, by the same rules
		text, err := json.Marshal(v)
		if err != nil {
			return fmt.Sprintf("(%T)", v)
		}
		var plain any
		if err := json.Unmarshal(text, &plain); err != nil {
			return fmt.Sprintf("(%T)", v)
		}
		return redact("", plain, depth+1)
	}
}

// Attributes with these names, outside a group, are the line's own fields; every other one goes under "extra".
const (
	Logger    = "logger"
	TenantID  = "tenant_id"
	OrgID     = "org_id"
	RequestID = "request_id"
)

type line struct {
	TS         string         `json:"ts"`
	Level      string         `json:"level"`
	Logger     string         `json:"logger"`
	Service    string         `json:"service"`
	Msg        string         `json:"msg"`
	TenantID   *string        `json:"tenant_id"`
	OrgID      *string        `json:"org_id"`
	TraceID    *string        `json:"trace_id"`
	WorkflowID *string        `json:"workflow_id"`
	RequestID  *string        `json:"request_id"`
	Extra      map[string]any `json:"extra,omitempty"`
}

type output struct {
	mu sync.Mutex
	w  io.Writer
}

type placed struct {
	groups []string
	attr   slog.Attr
}

type handler struct {
	out     *output
	service string
	level   slog.Leveler
	attrs   []placed
	groups  []string
}

// New is a logger that writes service's lines of at least level to w.
func New(w io.Writer, service string, level slog.Leveler) *slog.Logger {
	return slog.New(&handler{out: &output{w: w}, service: service, level: level})
}

func (h *handler) Enabled(_ context.Context, level slog.Level) bool { return level >= h.level.Level() }

func (h *handler) WithAttrs(attrs []slog.Attr) slog.Handler {
	next := *h
	next.attrs = slices.Clone(h.attrs)
	for _, attr := range attrs {
		next.attrs = append(next.attrs, placed{h.groups, attr})
	}
	return &next
}

func (h *handler) WithGroup(name string) slog.Handler {
	if name == "" {
		return h
	}
	next := *h
	next.groups = append(slices.Clone(h.groups), name)
	return &next
}

func (h *handler) Handle(_ context.Context, record slog.Record) error {
	out := line{
		TS: record.Time.UTC().Format(time.RFC3339Nano), Level: levelName(record.Level), Logger: h.service,
		Service: h.service, Msg: Scrub(record.Message), Extra: map[string]any{},
	}
	for _, p := range h.attrs {
		out.put(p.groups, p.attr)
	}
	record.Attrs(func(attr slog.Attr) bool {
		out.put(h.groups, attr)
		return true
	})
	h.out.mu.Lock()
	defer h.out.mu.Unlock()
	encoder := json.NewEncoder(h.out.w)
	encoder.SetEscapeHTML(false)
	return encoder.Encode(out)
}

func (l *line) put(groups []string, attr slog.Attr) {
	value := attr.Value.Resolve()
	if value.Kind() == slog.KindGroup {
		if attr.Key != "" {
			groups = append(slices.Clone(groups), attr.Key)
		}
		for _, inner := range value.Group() {
			l.put(groups, inner)
		}
		return
	}
	if attr.Key == "" {
		return
	}
	if len(groups) == 0 {
		if field := l.own(attr.Key); field != nil {
			text := Scrub(value.String())
			*field = &text
			return
		}
		if attr.Key == Logger {
			l.Logger = value.String()
			return
		}
	}
	into := l.Extra
	for _, group := range groups {
		if sensitiveKey.MatchString(group) {
			into[group] = redacted
			return
		}
		inner, ok := into[group].(map[string]any)
		if !ok {
			inner = map[string]any{}
			into[group] = inner
		}
		into = inner
	}
	into[attr.Key] = redact(attr.Key, value.Any(), len(groups))
}

func (l *line) own(key string) **string {
	switch key {
	case TenantID:
		return &l.TenantID
	case OrgID:
		return &l.OrgID
	case RequestID:
		return &l.RequestID
	}
	return nil
}

func levelName(level slog.Level) string {
	switch {
	case level >= slog.LevelError:
		return "error"
	case level >= slog.LevelWarn:
		return "warning"
	case level >= slog.LevelInfo:
		return "info"
	}
	return "debug"
}
