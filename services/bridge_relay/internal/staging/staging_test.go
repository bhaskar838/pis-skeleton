package staging

import (
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"testing"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/google/uuid"
)

func TestKeysAreTheContracts(t *testing.T) {
	raw, err := os.ReadFile("../../../../contracts/examples/bridge/staging.json")
	if err != nil {
		t.Fatal(err)
	}
	var examples struct {
		Keys []struct {
			Prefix  string    `json:"staging_prefix"`
			Tenant  string    `json:"tenant_id"`
			Job     uuid.UUID `json:"job_id"`
			Attempt uint32    `json:"attempt"`
			Index   uint64    `json:"index"`
			Key     string    `json:"key"`
		} `json:"keys"`
	}
	if err := json.Unmarshal(raw, &examples); err != nil || len(examples.Keys) == 0 {
		t.Fatal("no examples", err)
	}
	for _, want := range examples.Keys {
		if got := Key(want.Prefix, want.Tenant, want.Job, want.Attempt, want.Index); got != want.Key {
			t.Errorf("%s, want %s", got, want.Key)
		}
	}
}

func TestPutNamesTheHashAndNothingElse(t *testing.T) {
	data := []byte("a piece")
	sum := sha256.Sum256(data)
	var asked *http.Request
	var body []byte
	server := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
		asked = r
		body, _ = io.ReadAll(r.Body)
	}))
	defer server.Close()
	to := New(aws.Config{Region: "us-east-1"}, Options{
		Bucket: "b", Prefix: "staging/", Endpoint: server.URL, AccessKey: "a", SecretKey: "s",
	})
	job := uuid.MustParse("0b8f5a52-6c55-4a7e-9a8e-5b3c3d6f1e17")
	if err := to.Put(t.Context(), "t_test", job, 2, 7, data, sum[:]); err != nil {
		t.Fatal(err)
	}
	if asked.Method != http.MethodPut || asked.URL.Path != "/b/staging/bridge-chunks/t_test/"+job.String()+"/2/00000007" {
		t.Errorf("%s %s", asked.Method, asked.URL.Path)
	}
	if string(body) != "a piece" || asked.Header.Get("X-Amz-Checksum-Sha256") != base64.StdEncoding.EncodeToString(sum[:]) {
		t.Errorf("sent %q with %v", body, asked.Header)
	}
}

func TestPutSaysWhenItFailed(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusForbidden)
	}))
	defer server.Close()
	to := New(aws.Config{Region: "us-east-1"}, Options{Bucket: "b", Endpoint: server.URL, AccessKey: "a", SecretKey: "s"})
	sum := sha256.Sum256([]byte("x"))
	if err := to.Put(t.Context(), "t_test", uuid.New(), 1, 0, []byte("x"), sum[:]); err == nil {
		t.Error("a refused write passed")
	}
}
