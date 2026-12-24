package protocol_test

import (
	"strings"
	"testing"

	"google.golang.org/protobuf/reflect/protoreflect"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// Every field in which DCS can send a client's machine text or bytes, and why it is not a way to make the machine do
// something (Phase 5 plan D6). A new one fails this test until its reason is written here: SQL, a command, a path or
// an address never is one.
var fromDCS = map[string]string{
	"Welcome.agent_id":               "an ID",
	"Welcome.organisation_name":      "shown on the local page as text",
	"Policy.time_zone":               "a name looked up in the built-in time zone table",
	"Job.job_id":                     "an ID",
	"Job.resource_id":                "an ID the agent made; any other is refused",
	"CancelJob.job_id":               "an ID",
	"ChunkAck.job_id":                "an ID",
	"JobClosed.job_id":               "an ID",
	"TallyCompanyRef.guid":           "compared with the loaded company's",
	"TallyCompanyRef.name":           "a value in the export request, escaped; the company must be loaded",
	"DateRange.first_day":            "a date by its pattern",
	"DateRange.last_day":             "a date by its pattern",
	"CollectFiles.last_kept_job_id":  "an ID, compared with those of the jobs the agent did",
	"ReadTable.key":                  "a name looked up among the columns the agent found",
	"ReadTable.cursor":               "a name looked up among the columns the agent found",
	"TableRef.namespace":             "a name looked up among the tables the agent found",
	"TableRef.name":                  "a name looked up among the tables the agent found",
	"Value.text":                     "a bound parameter, never part of a statement",
	"Certificate.chain_der":          "the agent's own certificate, checked against its key",
	"UpdateOffer.manifest":           "read only after its signature is checked",
	"UpdateOffer.signature":          "a signature",
	"UpdateOffer.key_id":             "which of the built-in keys checks it",
	"PairResponse.agent_id":          "an ID",
	"PairResponse.organisation_name": "shown on the local page as text",
}

func TestWhatDCSCanSendAMachine(t *testing.T) {
	found := map[string]bool{}
	seen := map[protoreflect.FullName]bool{}
	var walk func(m protoreflect.MessageDescriptor)
	walk = func(m protoreflect.MessageDescriptor) {
		if seen[m.FullName()] || strings.HasPrefix(string(m.FullName()), "google.protobuf.") {
			return
		}
		seen[m.FullName()] = true
		for i := range m.Fields().Len() {
			f := m.Fields().Get(i)
			switch f.Kind() {
			case protoreflect.StringKind, protoreflect.BytesKind:
				found[string(m.Name())+"."+string(f.Name())] = true
			case protoreflect.MessageKind, protoreflect.GroupKind:
				walk(f.Message())
			default:
			}
		}
	}
	for _, m := range []interface{ ProtoReflect() protoreflect.Message }{
		&bridgev1.ConnectResponse{}, &bridgev1.PairResponse{}, &bridgev1.PairRefusal{},
	} {
		walk(m.ProtoReflect().Descriptor())
	}
	for name := range found {
		if fromDCS[name] == "" {
			t.Errorf("%s: DCS can send it to a client's machine; say in fromDCS why that is safe", name)
		}
	}
	for name := range fromDCS {
		if !found[name] {
			t.Errorf("%s is no longer in the contract", name)
		}
	}
}
