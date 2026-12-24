// Package protocol is what the Bridge Relay and the Bridge Agent share of Bridge Protocol v1 (ADR-0157): the
// generated messages (bridge/v1) and the one way both check them.
package protocol

import (
	"errors"
	"fmt"
	"strings"
	"sync"

	"buf.build/go/protovalidate"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/reflect/protoreflect"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	// Minor is this build's minor version of the protocol (Hello.protocol_minor).
	Minor = 0
	// MaxMessageBytes is the largest message either end reads: a full chunk with room for what surrounds it.
	MaxMessageBytes = 4 << 20

	maxRules = 20
)

// InvalidError is a message that breaks the contract. Rules lists "<field path>: <rule>", never a value: a message
// can hold names from a client's books.
type InvalidError struct{ Rules []string }

func (e *InvalidError) Error() string {
	return "breaks Bridge Protocol v1: " + strings.Join(e.Rules, "; ")
}

var validator = sync.OnceValues(func() (protovalidate.Validator, error) {
	return protovalidate.New(protovalidate.WithMessages(
		&bridgev1.PairRequest{}, &bridgev1.PairResponse{}, &bridgev1.PairRefusal{},
		&bridgev1.ConnectRequest{}, &bridgev1.ConnectResponse{}, &bridgev1.TableCatalog{}, &bridgev1.ReleaseManifest{},
	))
})

// Check says whether msg keeps the rules written in bridge.proto: an *InvalidError when it does not.
func Check(msg proto.Message) error {
	v, err := validator()
	if err != nil {
		return fmt.Errorf("the protocol's rules do not compile: %w", err)
	}
	err = v.Validate(msg)
	if err == nil {
		return nil
	}
	var broken *protovalidate.ValidationError
	if !errors.As(err, &broken) {
		// A rule that could not be evaluated (a runtime error) refuses the message like a broken one.
		return &InvalidError{Rules: []string{"/: not_checked"}}
	}
	rules := make([]string, 0, min(len(broken.Violations), maxRules))
	for _, violation := range broken.Violations {
		if len(rules) == maxRules {
			break
		}
		path := protovalidate.FieldPathString(violation.Proto.GetField())
		if path == "" {
			path = "/"
		}
		rules = append(rules, path+": "+violation.Proto.GetRuleId())
	}
	return &InvalidError{Rules: rules}
}

// HasUnknown says whether msg, or any message in it, holds a field this build does not know. The agent refuses such a
// job (UNSUPPORTED): what it cannot read may be a limit it would then ignore.
func HasUnknown(msg proto.Message) bool { return hasUnknown(msg.ProtoReflect()) }

func hasUnknown(m protoreflect.Message) bool {
	if len(m.GetUnknown()) > 0 {
		return true
	}
	found := false
	m.Range(func(field protoreflect.FieldDescriptor, value protoreflect.Value) bool {
		if field.Message() == nil {
			return true
		}
		if field.IsList() {
			for i := range value.List().Len() {
				found = found || hasUnknown(value.List().Get(i).Message())
			}
		} else {
			found = hasUnknown(value.Message())
		}
		return !found
	})
	return found
}
