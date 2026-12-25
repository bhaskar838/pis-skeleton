package page_test

import (
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"dcs-pis.app/bridge/agent/internal/agent"
	"dcs-pis.app/bridge/agent/internal/link"
	"dcs-pis.app/bridge/agent/internal/page"
	"dcs-pis.app/bridge/agent/internal/relaytest"
	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/spool"
	"dcs-pis.app/bridge/agent/internal/vault"
	"dcs-pis.app/bridge/agent/internal/work"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
	"dcs-pis.app/bridge/protocol/jsonlog"
)

const (
	here = "127.0.0.1:18473"
	key  = "the-key-of-this-page"
	org  = "0b9f2a52-6f4e-4c39-9d5f-8a1d2c3b4e5f"
	who  = "7c1e4d80-93a5-4b1e-a0ce-5d6f7a8b9c0d"
)

// dcs is a relay that pairs, and does not connect.
type dcs struct {
	t   *testing.T
	ca  *relaytest.CA
	err error
}

func (d *dcs) Pair(_ context.Context, _ link.Way, request *bridgev1.PairRequest) (*bridgev1.PairResponse, error) {
	if d.err != nil {
		return nil, d.err
	}
	now := time.Now()
	return &bridgev1.PairResponse{
		AgentId: who, OrganisationName: "Shree Traders", Certificate: d.ca.Issue(d.t, request.GetCsrDer(), org, who, now, now.Add(time.Hour)),
	}, nil
}

func (d *dcs) Connect(context.Context, link.Way, tls.Certificate) (link.Stream, error) {
	return nil, errors.New("not in this test")
}

// ledger is an adapter as the page sees one.
type ledger struct{ work.Adapter }

func (ledger) Kind() bridgev1.Adapter { return bridgev1.Adapter_ADAPTER_TALLY }

func (ledger) Form() work.Form {
	return work.Form{Title: "A ledger", Help: "Any ledger.", Fields: []work.Field{
		{Name: "address", Title: "Address", Default: "localhost:9000"}, {Name: "password", Title: "Password", Secret: true},
		{Name: "years", Title: "Years", Default: "one", Choices: []work.Choice{{Value: "one", Title: "This one"}, {Value: "all", Title: "All"}}},
	}}
}

func (ledger) Offer(values map[string]string) (settings.Resource, error) {
	if values["address"] == "" {
		return settings.Resource{}, settings.Wrong("Where is it?")
	}
	reach, err := json.Marshal(values)
	return settings.Resource{Reach: reach}, err
}

func (ledger) Place(resource settings.Resource) string {
	var values map[string]string
	_ = json.Unmarshal(resource.Reach, &values)
	return values["address"]
}

type lines string

func (l lines) Tail(int) ([]byte, error) { return []byte(l), nil }

// release is what there is to say about one.
type release struct{ status *bridgev1.UpdateStatus }

func (*release) Offer(*bridgev1.UpdateOffer) {}

func (r *release) Status() (*bridgev1.UpdateStatus, <-chan struct{}) { return r.status, nil }

func (*release) Steady() {}

type machine struct {
	t     *testing.T
	news  *release
	relay *dcs
	owner *settings.Settings
	page  *page.Page
}

func newMachine(t *testing.T) *machine {
	t.Helper()
	files, err := vault.Open(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	owner, err := settings.Open(files)
	if err != nil {
		t.Fatal(err)
	}
	log := jsonlog.New(io.Discard, "test", slog.LevelInfo)
	m := &machine{t: t, news: &release{}, relay: &dcs{t: t, ca: relaytest.NewCA(t)}, owner: owner}
	readers := []work.Adapter{ledger{}}
	engine, err := work.NewEngine(spool.NewMemory(1<<20), readers,
		func(id string) (settings.Resource, bool) { values, _ := owner.Now(); return values.Find(id) }, nil, time.Now, log)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(engine.Stop)
	it, err := agent.New(agent.Options{
		Relay: m.relay, Files: files, Settings: owner, Engine: engine, Adapters: readers, Clock: &agent.Clock{},
		Host: &bridgev1.Host{
			Hostname: "TILL-1", Os: bridgev1.OperatingSystem_OPERATING_SYSTEM_WINDOWS,
			Architecture: bridgev1.Architecture_ARCHITECTURE_AMD64,
		},
		Version: "1.2.3", Log: log, Updates: m.news,
	})
	if err != nil {
		t.Fatal(err)
	}
	if m.page, err = page.New(page.Options{
		Agent: it, Settings: owner, Adapters: readers, Updates: m.news, Log: lines("{\"msg\":\"started\"}\n"), Address: here, Key: key,
		Version: "1.2.3", Hostname: "TILL-1", Logger: log,
	}); err != nil {
		t.Fatal(err)
	}
	return m
}

func (m *machine) send(method, path, body string, change func(*http.Request)) *httptest.ResponseRecorder {
	m.t.Helper()
	request := httptest.NewRequestWithContext(m.t.Context(), method, "http://"+here+path, strings.NewReader(body))
	request.Header.Set("Authorization", "Bearer "+key)
	if change != nil {
		change(request)
	}
	answer := httptest.NewRecorder()
	m.page.ServeHTTP(answer, request)
	return answer
}

func (m *machine) ask(method, path, body string, code int) page.Status {
	m.t.Helper()
	answer := m.send(method, path, body, nil)
	if answer.Code != code {
		m.t.Fatalf("%s %s: %d %s", method, path, answer.Code, answer.Body)
	}
	var now page.Status
	if err := json.Unmarshal(answer.Body.Bytes(), &now); err != nil {
		m.t.Fatal(err)
	}
	return now
}

func (m *machine) refused(method, path, body string, code int, word string) {
	m.t.Helper()
	answer := m.send(method, path, body, nil)
	if answer.Code != code || !strings.Contains(answer.Body.String(), `"error":"`+word+`"`) {
		m.t.Errorf("%s %s %s: %d %s", method, path, body, answer.Code, answer.Body)
	}
}

func TestNobodyElseIsAnswered(t *testing.T) {
	m := newMachine(t)
	for name, c := range map[string]struct {
		change func(*http.Request)
		want   int
	}{
		"without the key":         {func(r *http.Request) { r.Header.Del("Authorization") }, 401},
		"with another key":        {func(r *http.Request) { r.Header.Set("Authorization", "Bearer guess") }, 401},
		"a name pointed here":     {func(r *http.Request) { r.Host = "evil.example:18473" }, 403},
		"another port":            {func(r *http.Request) { r.Host = "127.0.0.1" }, 403},
		"from another page":       {func(r *http.Request) { r.Header.Set("Origin", "https://evil.example") }, 403},
		"from another local page": {func(r *http.Request) { r.Header.Set("Origin", "http://127.0.0.1:3000") }, 403},
		"itself":                  {func(r *http.Request) { r.Header.Set("Origin", "http://"+here) }, 200},
	} {
		if answer := m.send("PUT", "/api/paused", `{"paused": true}`, c.change); answer.Code != c.want {
			t.Errorf("%s: %d", name, answer.Code)
		}
	}
	for _, path := range []string{"/api/status", "/api/log"} {
		if answer := m.send("GET", path, "", func(r *http.Request) { r.Header.Del("Authorization") }); answer.Code != 401 {
			t.Errorf("%s: %d", path, answer.Code)
		}
	}
}

func TestThePageItselfSaysNothing(t *testing.T) {
	m := newMachine(t)
	for _, path := range []string{"/", "/page.js", "/page.css", "/icon.svg"} {
		answer := m.send("GET", path, "", func(r *http.Request) { r.Header.Del("Authorization") })
		policy := answer.Header().Get("Content-Security-Policy")
		if answer.Code != 200 || strings.Contains(answer.Body.String(), "TILL-1") || strings.Contains(answer.Body.String(), key) ||
			!strings.Contains(policy, "default-src 'none'") || strings.Contains(policy, "unsafe") ||
			answer.Header().Get("Cache-Control") != "no-store" {
			t.Errorf("%s: %d %v", path, answer.Code, answer.Header())
		}
	}
	if answer := m.send("GET", "/../page.go", "", nil); answer.Code == 200 {
		t.Error("a file of the program's")
	}
	if answer := m.send("POST", "/", "", nil); answer.Code != 405 {
		t.Errorf("%d", answer.Code)
	}
}

func TestPairing(t *testing.T) {
	m := newMachine(t)
	if now := m.ask("GET", "/api/status", "", 200); now.State != agent.NotPaired || now.Hostname != "TILL-1" || now.Version != "1.2.3" {
		t.Errorf("%+v", now)
	}
	m.refused("POST", "/api/pair", `{"code": "short"}`, 422, "code_malformed")
	m.refused("POST", "/api/pair", `{"kode": "ABCD2345"}`, 400, "not_understood")
	for reason, word := range map[bridgev1.PairRefusalReason]string{
		bridgev1.PairRefusalReason_PAIR_REFUSAL_REASON_CODE_NOT_VALID: "code_not_valid",
		bridgev1.PairRefusalReason_PAIR_REFUSAL_REASON_TOO_MANY_TRIES: "too_many_tries",
		bridgev1.PairRefusalReason_PAIR_REFUSAL_REASON_AGENT_TOO_OLD:  "agent_too_old",
	} {
		m.relay.err = &link.Refused{Reason: reason}
		m.refused("POST", "/api/pair", `{"code": "ABCD2345"}`, 422, word)
	}
	m.relay.err = link.ErrProxySignIn
	m.refused("POST", "/api/pair", `{"code": "ABCD2345"}`, 502, "proxy_sign_in")
	m.relay.err = nil
	if now := m.ask("POST", "/api/pair", `{"code": "abcd-2345"}`, 200); now.Organisation != "Shree Traders" || now.AgentID != who {
		t.Errorf("%+v", now)
	}
}

func TestWhatTheOwnerDecides(t *testing.T) {
	m := newMachine(t)
	if now := m.ask("PUT", "/api/paused", `{"paused": true}`, 200); !now.Paused {
		t.Errorf("%+v", now)
	}

	now := m.ask("PUT", "/api/proxy", `{"choice": " http://shop:s3cret@proxy.office.example:8080 "}`, 200)
	if now.Proxy != (page.Proxy{Choice: "http://proxy.office.example:8080", Password: true}) {
		t.Errorf("%+v", now.Proxy)
	}
	if values, _ := m.owner.Now(); values.Proxy != "http://shop:s3cret@proxy.office.example:8080" {
		t.Errorf("%s", values.Proxy)
	}
	m.refused("PUT", "/api/proxy", `{"choice": "ftp://proxy:21"}`, 422, "proxy_not_valid")
	if now = m.ask("PUT", "/api/proxy", `{"choice": "direct"}`, 200); now.Proxy.Choice != "direct" || now.Proxy.Password {
		t.Errorf("%+v", now.Proxy)
	}

	if len(now.Offers) != 1 || now.Offers[0].Adapter != "ADAPTER_TALLY" || now.Offers[0].Title != "A ledger" || len(now.Offers[0].Fields) != 3 {
		t.Errorf("%+v", now.Offers)
	}
	if years := now.Offers[0].Fields[2]; len(years.Choices) != 2 || years.Choices[1].Value != "all" || years.Choices[1].Title != "All" {
		t.Errorf("%+v", years)
	}
	now = m.ask("POST", "/api/resources",
		`{"adapter": "ADAPTER_TALLY", "label": " Head office ", "values": {"address": "10.0.0.5:9000", "password": "hunter2"}}`, 201)
	if len(now.Resources) != 1 || now.Resources[0].Label != "Head office" || now.Resources[0].Place != "10.0.0.5:9000" ||
		now.Resources[0].State != "RESOURCE_STATE_UNKNOWN" {
		t.Fatalf("%+v", now.Resources)
	}
	if text := m.send("GET", "/api/status", "", nil).Body.String(); strings.Contains(text, "hunter2") || strings.Contains(text, "s3cret") {
		t.Error("the page says a password")
	}
	for body, words := range map[string]string{
		`{"adapter": "ADAPTER_TALLY", "label": "Shop", "values": {}}`:                  "Where is it?",
		`{"adapter": "ADAPTER_TALLY", "label": "  ", "values": {"address": "a:9000"}}`: "Give it a name",
	} {
		if answer := m.send("POST", "/api/resources", body, nil); answer.Code != 422 || !strings.Contains(answer.Body.String(), words) {
			t.Errorf("%s: %d %s", body, answer.Code, answer.Body)
		}
	}
	m.refused("POST", "/api/resources", `{"adapter": "ADAPTER_ODBC", "label": "Shop", "values": {}}`, 422, "no_such_adapter")
	m.refused("POST", "/api/resources", `{"label": "`+strings.Repeat("a", 70<<10)+`"}`, 400, "not_understood")
	if now = m.ask("DELETE", "/api/resources/"+now.Resources[0].ID, "", 200); len(now.Resources) != 0 {
		t.Errorf("%+v", now.Resources)
	}
	if _, err := m.owner.Allow(settings.Resource{
		Adapter: bridgev1.Adapter_ADAPTER_SQL, Engine: bridgev1.DatabaseEngine_DATABASE_ENGINE_MSSQL, Label: "Till", Reach: []byte(`{}`),
	}); err != nil {
		t.Fatal(err)
	}
	if now = m.ask("GET", "/api/status", "", 200); len(now.Resources) != 1 || now.Resources[0].Engine != "DATABASE_ENGINE_MSSQL" {
		t.Errorf("%+v", now.Resources)
	}
	if answer := m.send("GET", "/api/log", "", nil); answer.Body.String() != "{\"msg\":\"started\"}\n" ||
		!strings.HasPrefix(answer.Header().Get("Content-Type"), "text/plain") {
		t.Errorf("%s %v", answer.Body, answer.Header())
	}
}

// TestThePageHasWordsForEverything: whatever the agent can say, the owner reads in words.
func TestThePageHasWordsForEverything(t *testing.T) {
	script, err := os.ReadFile("web/page.js")
	if err != nil {
		t.Fatal(err)
	}
	said := []string{"no_key", "code_malformed", "code_not_valid", "too_many_tries", "proxy_not_valid", "see_the_log"}
	for _, state := range []agent.State{agent.NotPaired, agent.Connecting, agent.Connected, agent.Waiting} {
		said = append(said, string(state))
	}
	for _, problem := range agent.Problems() {
		said = append(said, string(problem))
	}
	for number, name := range bridgev1.ResourceState_name {
		if number != 0 {
			said = append(said, name)
		}
	}
	for number, name := range bridgev1.UpdatePhase_name {
		if number != 0 {
			said = append(said, name)
		}
	}
	said = append(said, bridgev1.DatabaseEngine_DATABASE_ENGINE_MSSQL.String()) // the one that has to be let answer first
	for _, word := range said {
		if !strings.Contains(string(script), "\n  "+word+": ") {
			t.Errorf("the page has no words for %s", word)
		}
	}
	for _, way := range []string{"innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "Function("} {
		if strings.Contains(string(script), way) {
			t.Errorf("the page uses %s", way)
		}
	}
}

func TestHowAReleaseStands(t *testing.T) {
	m := newMachine(t)
	if now := m.ask("GET", "/api/status", "", 200); now.Update != nil {
		t.Errorf("%+v", now.Update)
	}
	m.news.status = &bridgev1.UpdateStatus{Version: "1.3.0", Phase: bridgev1.UpdatePhase_UPDATE_PHASE_ROLLED_BACK}
	if now := m.ask("GET", "/api/status", "", 200); now.Update == nil || now.Update.Version != "1.3.0" ||
		now.Update.Phase != "UPDATE_PHASE_ROLLED_BACK" {
		t.Errorf("%+v", now.Update)
	}
}

func TestTheKeyIsMadeOnce(t *testing.T) {
	dir := t.TempDir()
	first, err := page.Key(dir)
	if err != nil || len(first) != 43 {
		t.Fatalf("%q, %v", first, err)
	}
	if again, err := page.Key(dir); err != nil || again != first {
		t.Errorf("%q, %v", again, err)
	}
	if other, err := page.Key(t.TempDir()); err != nil || other == first {
		t.Errorf("%q, %v", other, err)
	}
	if page.Link(here, "k") != "http://127.0.0.1:18473/#k" {
		t.Errorf("%s", page.Link(here, "k"))
	}
}

func TestTheCommandLineAsksTheRunningAgent(t *testing.T) {
	m := newMachine(t)
	port, err := (&net.ListenConfig{}).Listen(t.Context(), "tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	m.page.Address = port.Addr().String()
	client := page.Client{Address: m.page.Address, Key: key}
	ctx, stop := context.WithCancel(t.Context())
	served := make(chan struct{})
	go func() { defer close(served); m.page.Serve(ctx) }() // the port is taken: it goes on without
	if _, err := (page.Client{Address: "127.0.0.1:1", Key: key}).Status(t.Context()); err == nil {
		t.Error("an agent that does not run answered")
	}
	stop()
	<-served
	if err := port.Close(); err != nil {
		t.Fatal(err)
	}

	ctx, stop = context.WithCancel(t.Context())
	served = make(chan struct{})
	go func() { defer close(served); m.page.Serve(ctx) }()
	var now page.Status
	for range 100 {
		if now, err = client.Status(t.Context()); err == nil {
			break
		}
		time.Sleep(20 * time.Millisecond)
	}
	if err != nil || now.State != agent.NotPaired {
		t.Fatalf("%+v, %v", now, err)
	}
	m.relay.err = &link.Refused{Reason: bridgev1.PairRefusalReason_PAIR_REFUSAL_REASON_CODE_NOT_VALID}
	var no *page.Refused
	if _, err := client.Pair(t.Context(), "ABCD2345"); !errors.As(err, &no) || no.Word != "code_not_valid" {
		t.Errorf("%v", err)
	}
	m.relay.err = nil
	if now, err := client.Pair(t.Context(), "ABCD2345"); err != nil || now.Organisation != "Shree Traders" {
		t.Errorf("%+v, %v", now, err)
	}
	stop()
	<-served
}
