// Package page is the agent's page on this machine (ADR-0161 §6): the owner pairs it here, says what DCS may read, and
// sees what the agent does. It listens on this machine alone, and answers nobody who does not have its key: every
// account of a shared computer can reach the address, and so can any web page open in its browser.
package page

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"embed"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io/fs"
	"log/slog"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"dcs-pis.app/bridge/agent/internal/agent"
	"dcs-pis.app/bridge/agent/internal/link"
	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/vault"
	"dcs-pis.app/bridge/agent/internal/work"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	keyFile  = "page.key"
	mostBody = 64 << 10
	mostLog  = 256 << 10
	tryAgain = 30 * time.Second // when the port is taken
	drainFor = 2 * time.Second
	pairIn   = 2 * time.Minute
)

//go:embed web
var web embed.FS

// Key is the page's: made once, and kept beside the vault, where the machine's administrators can read it.
func Key(dir string) (string, error) {
	if kept, err := KeyIn(dir); err == nil || !errors.Is(err, fs.ErrNotExist) {
		return kept, err
	}
	random := make([]byte, 32)
	if _, err := rand.Read(random); err != nil {
		return "", err
	}
	key := base64.RawURLEncoding.EncodeToString(random)
	return key, vault.Replace(filepath.Join(dir, keyFile), []byte(key))
}

// KeyIn is the key there is: none is fs.ErrNotExist.
func KeyIn(dir string) (string, error) {
	kept, err := os.ReadFile(filepath.Join(dir, keyFile)) //nolint:gosec // the agent's own folder
	if err == nil && len(kept) == 0 {
		err = fs.ErrNotExist
	}
	return string(kept), err
}

// Link opens the page. A browser keeps what is after the # to itself.
func Link(address, key string) string { return "http://" + address + "/#" + key }

// Log is what the agent has logged.
type Log interface {
	Tail(bytes int) ([]byte, error)
}

// Options are the page's parts.
type Options struct {
	Agent    *agent.Agent
	Settings *settings.Settings
	Adapters []work.Adapter
	Updates  agent.Updates
	Log      Log
	Address  string // host:port, on this machine
	Key      string
	Version  string
	Hostname string
	Logger   *slog.Logger
}

// Page is its handler.
type Page struct {
	Options
	adapters map[string]work.Adapter
	mux      *http.ServeMux
}

// New is the page.
func New(options Options) (*Page, error) {
	p := &Page{Options: options, adapters: map[string]work.Adapter{}, mux: http.NewServeMux()}
	for _, adapter := range options.Adapters {
		p.adapters[adapter.Kind().String()] = adapter
	}
	files, err := fs.Sub(web, "web")
	if err != nil {
		return nil, err
	}
	p.mux.Handle("GET /", http.FileServerFS(files))
	p.mux.HandleFunc("GET /api/status", p.asked(p.status))
	p.mux.HandleFunc("GET /api/log", p.asked(p.log))
	p.mux.HandleFunc("POST /api/pair", p.asked(p.pair))
	p.mux.HandleFunc("PUT /api/paused", p.asked(p.pause))
	p.mux.HandleFunc("PUT /api/proxy", p.asked(p.proxy))
	p.mux.HandleFunc("POST /api/resources", p.asked(p.allow))
	p.mux.HandleFunc("DELETE /api/resources/{id}", p.asked(p.remove))
	return p, nil
}

// Serve answers until ctx ends. The agent works without its page when something else has the port.
func (p *Page) Serve(ctx context.Context) {
	server := &http.Server{
		Handler: p, ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 10 * time.Second, WriteTimeout: pairIn + 10*time.Second,
		IdleTimeout: time.Minute, MaxHeaderBytes: 16 << 10, ErrorLog: slog.NewLogLogger(p.Logger.Handler(), slog.LevelDebug),
		BaseContext: func(net.Listener) context.Context { return ctx },
	}
	stop := context.AfterFunc(ctx, func() {
		soon, cancel := context.WithTimeout(context.WithoutCancel(ctx), drainFor)
		defer cancel()
		if server.Shutdown(soon) != nil {
			_ = server.Close()
		}
	})
	defer stop()
	listen := net.ListenConfig{Control: alone}
	for ctx.Err() == nil {
		listener, err := listen.Listen(ctx, "tcp", p.Address)
		if err == nil {
			p.Logger.InfoContext(ctx, "the local page is open", slog.String("listens", p.Address))
			err = server.Serve(listener)
		}
		if ctx.Err() != nil || errors.Is(err, http.ErrServerClosed) {
			return
		}
		p.Logger.ErrorContext(ctx, "the local page cannot be opened", slog.String("listens", p.Address), slog.Any("error", err))
		select {
		case <-time.After(tryAgain):
		case <-ctx.Done():
		}
	}
}

// ServeHTTP answers one request to this address, by this name: a web page elsewhere can point a name of its own here.
func (p *Page) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	head := w.Header()
	head.Set("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "+
		"connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
	head.Set("X-Content-Type-Options", "nosniff")
	head.Set("X-Frame-Options", "DENY")
	head.Set("Referrer-Policy", "no-referrer")
	head.Set("Cross-Origin-Opener-Policy", "same-origin")
	head.Set("Cross-Origin-Resource-Policy", "same-origin")
	head.Set("Cache-Control", "no-store")
	origin := r.Header.Get("Origin")
	if r.Host != p.Address || (origin != "" && origin != "http://"+p.Address) {
		answer(w, http.StatusForbidden, failure{"not_from_here"})
		return
	}
	p.mux.ServeHTTP(w, r)
}

type failure struct {
	Error string `json:"error"`
}

func answer(w http.ResponseWriter, code int, body any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(body) // whoever asked has gone
}

// asked is a handler for whoever has the key.
func (p *Page) asked(do http.HandlerFunc) http.HandlerFunc {
	want := sha256.Sum256([]byte(p.Key))
	return func(w http.ResponseWriter, r *http.Request) {
		key, _ := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
		if got := sha256.Sum256([]byte(key)); subtle.ConstantTimeCompare(got[:], want[:]) != 1 {
			answer(w, http.StatusUnauthorized, failure{"no_key"})
			return
		}
		r.Body = http.MaxBytesReader(w, r.Body, mostBody)
		do(w, r)
	}
}

func read(w http.ResponseWriter, r *http.Request, into any) bool {
	decoder := json.NewDecoder(r.Body)
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(into); err != nil {
		answer(w, http.StatusBadRequest, failure{"not_understood"})
		return false
	}
	return true
}

// Status is what the page shows.
type Status struct {
	Version        string        `json:"version"`
	Hostname       string        `json:"hostname"`
	State          agent.State   `json:"state"`
	Problem        agent.Problem `json:"problem"`
	Since          time.Time     `json:"since,omitzero"`
	NextTry        time.Time     `json:"next_try,omitzero"`
	Organisation   string        `json:"organisation"`
	AgentID        string        `json:"agent_id"`
	CertificateEnd time.Time     `json:"certificate_end,omitzero"`
	Paused         bool          `json:"paused"`
	RunningJobs    uint32        `json:"running_jobs"`
	WaitingBytes   uint64        `json:"waiting_bytes"`
	Proxy          Proxy         `json:"proxy"`
	Resources      []Resource    `json:"resources"`
	Offers         []Offer       `json:"offers"`
	Update         *Update       `json:"update,omitempty"`
}

// Update is how this agent stands with a new release.
type Update struct {
	Version string `json:"version"`
	Phase   string `json:"phase"`
}

// Proxy is how the agent gets out. Its password is never shown again.
type Proxy struct {
	Choice   string `json:"choice"` // "", "direct" or its address
	Password bool   `json:"password"`
}

// Resource is something DCS may read.
type Resource struct {
	ID      string `json:"id"`
	Adapter string `json:"adapter"`
	Engine  string `json:"engine,omitempty"` // a database's
	Label   string `json:"label"`
	Place   string `json:"place"`
	State   string `json:"state"`
}

// Offer is what more could be allowed.
type Offer struct {
	Adapter string `json:"adapter"`
	work.Form
}

func (p *Page) status(w http.ResponseWriter, _ *http.Request) { answer(w, http.StatusOK, p.now()) }

func (p *Page) now() Status {
	is := p.Agent.Status()
	values, _ := p.Settings.Now()
	now := Status{
		Version: p.Version, Hostname: p.Hostname, State: is.State, Problem: is.Problem, Since: is.Since, NextTry: is.NextTry,
		Organisation: is.Organisation, AgentID: is.AgentID, CertificateEnd: is.CertificateEnd, Paused: is.Paused,
		RunningJobs: is.RunningJobs, WaitingBytes: is.WaitingBytes, Proxy: shown(values.Proxy),
		Resources: []Resource{}, Offers: []Offer{},
	}
	if release, _ := p.Updates.Status(); release != nil {
		now.Update = &Update{Version: release.GetVersion(), Phase: release.GetPhase().String()}
	}
	states := map[string]string{}
	for _, offered := range p.Agent.Offered() {
		states[offered.GetResourceId()] = offered.GetState().String()
	}
	for _, resource := range values.Resources {
		one := Resource{ID: resource.ID, Adapter: resource.Adapter.String(), Label: resource.Label, State: states[resource.ID]}
		if one.State == "" { // allowed this moment
			one.State = bridgev1.ResourceState_RESOURCE_STATE_UNKNOWN.String()
		}
		if resource.Engine != bridgev1.DatabaseEngine_DATABASE_ENGINE_UNSPECIFIED {
			one.Engine = resource.Engine.String()
		}
		if adapter := p.adapters[one.Adapter]; adapter != nil {
			one.Place = adapter.Place(resource)
		}
		now.Resources = append(now.Resources, one)
	}
	for _, adapter := range p.Adapters {
		now.Offers = append(now.Offers, Offer{Adapter: adapter.Kind().String(), Form: adapter.Form()})
	}
	return now
}

func shown(proxy string) Proxy {
	if proxy == "" || proxy == link.Direct {
		return Proxy{Choice: proxy}
	}
	address, err := link.ParseProxy(proxy)
	if err != nil {
		return Proxy{}
	}
	_, password := address.User.Password()
	address.User = nil
	return Proxy{Choice: address.String(), Password: password}
}

func (p *Page) log(w http.ResponseWriter, r *http.Request) {
	lines, err := p.Log.Tail(mostLog)
	if err != nil {
		p.failed(w, r, err)
		return
	}
	w.Header().Set("Content-Type", "text/plain; charset=utf-8")
	_, _ = w.Write(lines) //nolint:gosec // plain text, never sniffed: the log's own redacted lines
}

// failed is for what the owner can do nothing about: the log has it.
func (p *Page) failed(w http.ResponseWriter, r *http.Request, err error) {
	p.Logger.ErrorContext(r.Context(), "the local page could not do what was asked", slog.String("asked", r.Pattern),
		slog.Any("error", err))
	answer(w, http.StatusInternalServerError, failure{"see_the_log"})
}

func (p *Page) pair(w http.ResponseWriter, r *http.Request) {
	var given struct {
		Code string `json:"code"`
	}
	if !read(w, r, &given) {
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), pairIn)
	defer cancel()
	err := p.Agent.Pair(ctx, given.Code)
	var no *link.Refused
	switch {
	case err == nil:
		answer(w, http.StatusOK, p.now())
	case errors.Is(err, agent.ErrCode):
		answer(w, http.StatusUnprocessableEntity, failure{"code_malformed"})
	case errors.As(err, &no):
		answer(w, http.StatusUnprocessableEntity, failure{refusals[no.Reason]})
	default:
		answer(w, http.StatusBadGateway, failure{string(agent.ProblemOf(err))})
	}
}

var refusals = map[bridgev1.PairRefusalReason]string{
	bridgev1.PairRefusalReason_PAIR_REFUSAL_REASON_UNSPECIFIED:       "see_the_log",
	bridgev1.PairRefusalReason_PAIR_REFUSAL_REASON_REQUEST_NOT_VALID: "see_the_log",
	bridgev1.PairRefusalReason_PAIR_REFUSAL_REASON_CODE_NOT_VALID:    "code_not_valid",
	bridgev1.PairRefusalReason_PAIR_REFUSAL_REASON_TOO_MANY_TRIES:    "too_many_tries",
	bridgev1.PairRefusalReason_PAIR_REFUSAL_REASON_AGENT_TOO_OLD:     "agent_too_old",
}

func (p *Page) pause(w http.ResponseWriter, r *http.Request) {
	var given struct {
		Paused bool `json:"paused"`
	}
	if !read(w, r, &given) {
		return
	}
	p.change(w, r, func(v *settings.Values) error { v.Paused = given.Paused; return nil })
}

// change makes a change that cannot be the owner's mistake.
func (p *Page) change(w http.ResponseWriter, r *http.Request, change func(*settings.Values) error) {
	if err := p.Settings.Change(change); err != nil {
		p.failed(w, r, err)
		return
	}
	answer(w, http.StatusOK, p.now())
}

func (p *Page) proxy(w http.ResponseWriter, r *http.Request) {
	var given struct {
		Choice string `json:"choice"`
	}
	if !read(w, r, &given) {
		return
	}
	choice := strings.TrimSpace(given.Choice)
	if choice != "" && choice != link.Direct {
		if _, err := link.ParseProxy(choice); err != nil {
			answer(w, http.StatusUnprocessableEntity, failure{"proxy_not_valid"})
			return
		}
	}
	p.change(w, r, func(v *settings.Values) error { v.Proxy = choice; return nil })
}

// notValid is an adapter's own words about what the owner typed.
type notValid struct {
	Error string `json:"error"`
	Words string `json:"words"`
}

func (p *Page) allow(w http.ResponseWriter, r *http.Request) {
	var given struct {
		Adapter string            `json:"adapter"`
		Label   string            `json:"label"`
		Values  map[string]string `json:"values"`
	}
	if !read(w, r, &given) {
		return
	}
	adapter := p.adapters[given.Adapter]
	if adapter == nil {
		answer(w, http.StatusUnprocessableEntity, failure{"no_such_adapter"})
		return
	}
	resource, err := adapter.Offer(given.Values)
	if err == nil {
		resource.Adapter, resource.Label = adapter.Kind(), strings.TrimSpace(given.Label)
		_, err = p.Settings.Allow(resource)
	}
	var wrong *settings.Invalid
	switch {
	case err == nil:
		answer(w, http.StatusCreated, p.now())
	case errors.As(err, &wrong):
		answer(w, http.StatusUnprocessableEntity, notValid{"not_valid", wrong.Error()})
	default:
		p.failed(w, r, err)
	}
}

func (p *Page) remove(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	p.change(w, r, func(v *settings.Values) error {
		v.Resources = slices.DeleteFunc(v.Resources, func(one settings.Resource) bool { return one.ID == id })
		return nil
	})
}
