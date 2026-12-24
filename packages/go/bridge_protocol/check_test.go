package protocol_test

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"errors"
	"os"
	"slices"
	"strings"
	"testing"

	"google.golang.org/protobuf/encoding/protojson"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/reflect/protoreflect"
	"google.golang.org/protobuf/reflect/protoregistry"

	protocol "dcs-pis.app/bridge/protocol"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// The examples both languages read (dcs_contracts/tests/test_bridge.py reads the same file).
const examples = "../../../contracts/examples/bridge/messages.json"

type example struct {
	Name    string          `json:"name"`
	Message string          `json:"message"`
	JSON    json.RawMessage `json:"json"`
	// The rules it breaks; none: a valid message, with its bytes in Wire.
	Breaks []string `json:"breaks,omitempty"`
	Wire   string   `json:"wire,omitempty"`
}

func load(t *testing.T) []example {
	t.Helper()
	text, err := os.ReadFile(examples)
	if err != nil {
		t.Fatal(err)
	}
	var all []example
	if err := json.Unmarshal(text, &all); err != nil {
		t.Fatal(err)
	}
	return all
}

func parse(t *testing.T, e example) proto.Message {
	t.Helper()
	kind, err := protoregistry.GlobalTypes.FindMessageByName(protoreflect.FullName("bridge.v1." + e.Message))
	if err != nil {
		t.Fatal(err)
	}
	msg := kind.New().Interface()
	if err := protojson.Unmarshal(e.JSON, msg); err != nil {
		t.Fatal(err)
	}
	return msg
}

func TestExamples(t *testing.T) {
	all := load(t)
	update := os.Getenv("DCS_UPDATE_GOLDEN") == "1"
	for i, e := range all {
		t.Run(e.Name, func(t *testing.T) {
			msg := parse(t, e)
			err := protocol.Check(msg)
			if len(e.Breaks) > 0 {
				var invalid *protocol.InvalidError
				if !errors.As(err, &invalid) || !slices.Equal(invalid.Rules, e.Breaks) {
					t.Fatalf("breaks %q, want %q", err, e.Breaks)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			wire, err := proto.MarshalOptions{Deterministic: true}.Marshal(msg)
			if err != nil {
				t.Fatal(err)
			}
			if update {
				all[i].Wire = base64.StdEncoding.EncodeToString(wire)
				return
			}
			want, err := base64.StdEncoding.DecodeString(e.Wire)
			if err != nil {
				t.Fatal(err)
			}
			read := msg.ProtoReflect().New().Interface()
			if err := proto.Unmarshal(want, read); err != nil {
				t.Fatal(err)
			}
			if !proto.Equal(read, msg) || protocol.HasUnknown(read) {
				t.Fatal("its bytes are another message: DCS_UPDATE_GOLDEN=1 rewrites them")
			}
		})
	}
	if update {
		var out bytes.Buffer
		enc := json.NewEncoder(&out)
		enc.SetEscapeHTML(false)
		enc.SetIndent("", "  ")
		if err := enc.Encode(all); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(examples, out.Bytes(), 0o600); err != nil {
			t.Fatal(err)
		}
	}
}

// Every message of the contract is in a valid example, so no rule of it goes unread.
func TestExamplesHoldEveryMessage(t *testing.T) {
	seen := map[protoreflect.FullName]bool{}
	var walk func(m protoreflect.Message)
	walk = func(m protoreflect.Message) {
		seen[m.Descriptor().FullName()] = true
		m.Range(func(f protoreflect.FieldDescriptor, v protoreflect.Value) bool {
			switch {
			case f.Message() == nil:
			case f.IsList():
				for i := range v.List().Len() {
					walk(v.List().Get(i).Message())
				}
			default:
				walk(v.Message())
			}
			return true
		})
	}
	for _, e := range load(t) {
		if len(e.Breaks) == 0 {
			walk(parse(t, e).ProtoReflect())
		}
	}
	messages := bridgev1.File_bridge_v1_bridge_proto.Messages()
	for i := range messages.Len() {
		if name := messages.Get(i).FullName(); !seen[name] {
			t.Errorf("no valid example holds %s", name)
		}
	}
}

func TestAnErrorNamesRulesNotValues(t *testing.T) {
	err := protocol.Check(&bridgev1.PairRequest{PairingCode: "SECRET-1"})
	if err == nil || strings.Contains(err.Error(), "SECRET") {
		t.Fatalf("got %v", err)
	}
}

func TestAChunkHoldsTwoMebibytesAtMost(t *testing.T) {
	chunk := &bridgev1.Chunk{
		JobId: "0197d1c2-0000-7000-8000-000000000001", Attempt: 1,
		Compression: bridgev1.Compression_COMPRESSION_NONE, Data: make([]byte, 2<<20), Sha256: make([]byte, 32),
	}
	if err := protocol.Check(chunk); err != nil {
		t.Fatal(err)
	}
	message := &bridgev1.ConnectRequest{Message: &bridgev1.ConnectRequest_Chunk{Chunk: chunk}}
	if size := proto.Size(message); size >= protocol.MaxMessageBytes {
		t.Fatalf("a full chunk is %d bytes: neither end would read it", size)
	}
	chunk.Data = append(chunk.Data, 0)
	if err := protocol.Check(chunk); err == nil {
		t.Fatal("a chunk above two mebibytes passed")
	}
}

func TestAnErrorListsTwentyRulesAtMost(t *testing.T) {
	inventory := &bridgev1.Inventory{}
	for range 30 {
		inventory.Resources = append(inventory.Resources, &bridgev1.Resource{})
	}
	var invalid *protocol.InvalidError
	if !errors.As(protocol.Check(inventory), &invalid) || len(invalid.Rules) != 20 {
		t.Fatalf("got %v", invalid)
	}
}

func TestHasUnknown(t *testing.T) {
	// Field 99, a varint: what a newer relay might add.
	extra := []byte{0x98, 0x06, 0x01}
	export := &bridgev1.ExportTally{DayBook: []*bridgev1.DateRange{{FirstDay: "2024-04-01", LastDay: "2024-04-30"}}}
	job := &bridgev1.Job{Attempt: 1, Spec: &bridgev1.Job_ExportTally{ExportTally: export}}
	if protocol.HasUnknown(job) {
		t.Fatal("nothing is unknown yet")
	}
	export.DayBook[0].ProtoReflect().SetUnknown(extra)
	if !protocol.HasUnknown(job) {
		t.Fatal("an unknown field in a list was missed")
	}
	export.DayBook[0].ProtoReflect().SetUnknown(nil)
	export.ProtoReflect().SetUnknown(extra)
	if !protocol.HasUnknown(job) {
		t.Fatal("an unknown field in a job's spec was missed")
	}
	job.ProtoReflect().SetUnknown(extra)
	export.ProtoReflect().SetUnknown(nil)
	if !protocol.HasUnknown(job) {
		t.Fatal("an unknown field of the job was missed")
	}
}
