//go:build installed

package installed

import (
	"bytes"
	"context"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
	"google.golang.org/protobuf/types/known/durationpb"
	"google.golang.org/protobuf/types/known/timestamppb"

	"dcs-pis.app/bridge/agent/internal/config"
	"dcs-pis.app/bridge/agent/internal/relaytest"
	"dcs-pis.app/bridge/agent/internal/tallysim"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	first  = "1.0.0"
	next   = "1.0.1"
	org    = "5b1f3c1e-8a55-4c0a-9a43-9a0f6f3c2d11"
	who    = "0d2f7a6e-3b7c-4a55-8d1e-6f2b9c4e7a10"
	code   = "ABCD-2345"
	within = 3 * time.Minute // a computer in CI is slow, and Windows' installer waits for the service
)

// office is what is outside the computer: DCS's relay, and a Tally that a clerk has open.
type office struct {
	t     *testing.T
	relay *relaytest.Relay
	said  chan *bridgev1.Hello
	jobs  chan *bridgev1.Job
	ends  chan *bridgev1.JobFinished
}

func opened(t *testing.T) *office {
	t.Helper()
	o := &office{
		t: t, relay: relaytest.Start(t), said: make(chan *bridgev1.Hello, 10), jobs: make(chan *bridgev1.Job),
		ends: make(chan *bridgev1.JobFinished, 1),
	}
	o.relay.OnPair = func(asked *bridgev1.PairRequest) (*bridgev1.PairResponse, *bridgev1.PairRefusal) {
		now := time.Now()
		return &bridgev1.PairResponse{
			AgentId: who, OrganisationName: "Shop",
			Certificate: o.relay.Issue(t, asked.GetCsrDer(), org, who, now.Add(-time.Minute), now.Add(24*time.Hour)),
		}, nil
	}
	o.relay.OnConnect = o.connected
	return o
}

// connected has one connection. The agent it knows by the certificate, so by the key in its vault.
func (o *office) connected(ctx context.Context, shown *x509.Certificate, stream relaytest.Stream) error {
	hello, err := stream.Recv()
	if err != nil || hello.GetHello() == nil || len(shown.URIs) != 1 || !strings.HasSuffix(shown.URIs[0].Path, "/agent/"+who) {
		return fmt.Errorf("not our agent: %v, %w", shown.URIs, err)
	}
	if err := stream.Send(&bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_Welcome{Welcome: &bridgev1.Welcome{
		AgentId: who, OrganisationName: "Shop", RelayTime: timestamppb.Now(), Policy: &bridgev1.Policy{
			HeartbeatEvery: durationpb.New(20 * time.Second), CpuPercent: 20, SpoolMaxBytes: 1 << 30, UnacknowledgedChunks: 2,
			TimeZone: "Asia/Kolkata",
		},
	}}}); err != nil {
		return err
	}
	o.said <- hello.GetHello()
	go func() {
		select {
		case job := <-o.jobs:
			_ = stream.Send(&bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_Job{Job: job}})
		case <-ctx.Done():
		}
	}()
	for {
		message, err := stream.Recv()
		if err != nil {
			return err
		}
		if end := message.GetJobFinished(); end != nil {
			o.ends <- end
		}
	}
}

func wait[T any](t *testing.T, what string, from <-chan T) T {
	t.Helper()
	select {
	case got := <-from:
		return got
	case <-time.After(within):
		t.Fatalf("never: %s", what)
		panic("unreachable")
	}
}

// installer is the file of a release for this computer.
func installer(t *testing.T, version string) string {
	t.Helper()
	path := filepath.Join(os.Getenv("DCS_INSTALLERS"), "DCS-Bridge-"+version+"-"+kind)
	if _, err := os.Stat(path); err != nil {
		t.Fatalf("DCS_INSTALLERS: %v", err)
	}
	return path
}

func run(t *testing.T, name string, args ...string) string {
	t.Helper()
	out, err := exec.CommandContext(t.Context(), name, args...).CombinedOutput() //nolint:gosec // the test's own words
	if err != nil {
		t.Fatalf("%s %s: %v\n%s", name, strings.Join(args, " "), err, out)
	}
	return string(out)
}

func ask(t *testing.T, given config.Config, method, path string, body any) map[string]any {
	t.Helper()
	key, err := os.ReadFile(filepath.Join(given.DataDir, "page.key"))
	if err != nil {
		t.Fatal(err)
	}
	text, err := json.Marshal(body)
	if err != nil {
		t.Fatal(err)
	}
	request, err := http.NewRequestWithContext(t.Context(), method, "http://"+given.Page+path, bytes.NewReader(text))
	if err != nil {
		t.Fatal(err)
	}
	request.Header.Set("Authorization", "Bearer "+strings.TrimSpace(string(key)))
	response, err := http.DefaultClient.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close() //nolint:errcheck // it is read
	said, err := io.ReadAll(response.Body)
	if err != nil || response.StatusCode >= http.StatusBadRequest {
		t.Fatalf("%s %s: %d %s, %v", method, path, response.StatusCode, said, err)
	}
	var now map[string]any
	if err := json.Unmarshal(said, &now); err != nil {
		t.Fatal(err)
	}
	return now
}

// opens waits until the agent has opened a resource, which its page says.
func opens(t *testing.T, given config.Config, id string) {
	t.Helper()
	state := ""
	for end := time.Now().Add(within); time.Now().Before(end); time.Sleep(time.Second) {
		resources, _ := ask(t, given, http.MethodGet, "/api/status", nil)["resources"].([]any)
		for _, one := range resources {
			if is, _ := one.(map[string]any); is["id"] == id {
				state, _ = is["state"].(string)
			}
		}
		if state == "RESOURCE_STATE_READY" {
			return
		}
	}
	t.Errorf("a driver does not open it: %s", state)
}

func TestAComputerFromInstallingToRemoving(t *testing.T) {
	path := config.DefaultPath()
	home := filepath.Dir(path)
	if _, err := os.Stat(home); err == nil {
		t.Fatalf("%s is there already: this test is for a computer without DCS Bridge", home)
	}
	o := opened(t)
	books, err := tallysim.New(tallysim.Company{Name: "Arjun Traders", Folder: filepath.Join("..", "..", "..", "fixtures", "corpus", "c_arjun_traders")})
	if err != nil {
		t.Fatal(err)
	}
	tally := httptest.NewServer(books)
	defer tally.Close()

	// what an administrator puts there before a silent install; a release needs none of it
	if err := os.MkdirAll(home, 0o755); err != nil { //nolint:gosec // as the package makes it
		t.Fatal(err)
	}
	ca := filepath.Join(home, "ca.pem")
	text, _ := json.Marshal(map[string]string{"relay": o.relay.Address, "ca_file": ca})
	for name, content := range map[string][]byte{
		ca: pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: o.relay.Authority()}), path: text,
	} {
		if err := os.WriteFile(name, content, 0o644); err != nil { //nolint:gosec // the service's account reads it
			t.Fatal(err)
		}
	}
	administrators(t, home)
	given, err := config.Read(path)
	if err != nil {
		t.Fatal(err)
	}

	t.Cleanup(func() {
		if t.Failed() {
			tellAll(t, given)
		}
	})
	install(t, first)
	hello := wait(t, "the new agent has called", o.said)
	if hello.GetAgentVersion() != first {
		t.Errorf("version %s", hello.GetAgentVersion())
	}
	look(t, given)
	listens(t, given)

	// its owner lets DCS read the Tally, and DCS asks what is open in it
	_, port, err := net.SplitHostPort(tally.Listener.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	now := ask(t, given, http.MethodPost, "/api/resources", map[string]any{
		"adapter": "ADAPTER_TALLY", "label": "Tally", "values": map[string]string{"computer": "127.0.0.1", "port": port},
	})
	resources, _ := now["resources"].([]any)
	if len(resources) != 1 {
		t.Fatalf("%v", now)
	}
	id, _ := resources[0].(map[string]any)["id"].(string)
	o.jobs <- &bridgev1.Job{
		JobId: uuid.NewString(), Attempt: 1, ResourceId: id, Deadline: timestamppb.New(time.Now().Add(within)), RunNow: true,
		Spec: &bridgev1.Job_ListTallyCompanies{ListTallyCompanies: &bridgev1.ListTallyCompanies{}},
	}
	end := wait(t, "the job has ended", o.ends)
	if found := end.GetTallyCompanies().GetCompanies(); len(found) != 1 || found[0].GetCompany().GetName() != "Arjun Traders" {
		t.Errorf("%v", end)
	}

	// a driver of somebody else's, in the program the agent carries for them
	now = ask(t, given, http.MethodPost, "/api/resources", map[string]any{
		"adapter": "ADAPTER_ODBC", "label": "Old shop", "values": driven(t),
	})
	if resources, _ = now["resources"].([]any); len(resources) != 2 {
		t.Fatalf("%v", now)
	}
	shop, _ := resources[1].(map[string]any)["id"].(string)
	opens(t, given, shop)

	// the next release over it: the same agent, with all it knew
	install(t, next)
	hello = wait(t, "the next release has called", o.said)
	var known []string
	for _, one := range hello.GetInventory().GetResources() {
		known = append(known, one.GetResourceId())
	}
	if hello.GetAgentVersion() != next || !slices.Equal(known, []string{id, shop}) {
		t.Errorf("%v", hello)
	}
	look(t, given)
	opens(t, given, shop)

	remove(t)
	gone(t, given)
	var left []string
	found, err := os.ReadDir(home)
	if err != nil {
		t.Fatal(err)
	}
	for _, one := range found {
		left = append(left, one.Name())
	}
	if strings.Join(left, " ") != "agent.json ca.pem" {
		t.Errorf("it left %v", left)
	}
	for _, dir := range []string{given.DataDir, given.LogDir} {
		if _, err := os.Stat(dir); err == nil {
			t.Errorf("it left %s", dir)
		}
	}
	for _, name := range []string{ca, path, home} {
		if err := os.Remove(name); err != nil {
			t.Error(err)
		}
	}
}

// tellAll shows what the agent wrote, for a test that failed on a computer nobody can look at.
func tellAll(t *testing.T, given config.Config) {
	t.Helper()
	logs, _ := filepath.Glob(filepath.Join(given.LogDir, "*.log"))
	for _, name := range logs {
		if text, err := os.ReadFile(name); err == nil {
			t.Logf("%s:\n%s", name, text[max(0, len(text)-4000):])
		}
	}
	about(t)
}
