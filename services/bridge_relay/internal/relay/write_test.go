package relay

import (
	"context"
	"testing"
	"testing/synctest"
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

// deaf is an agent that never reads.
type deaf struct {
	Stream
	ctx context.Context //nolint:containedctx // a stream has one
}

func (d deaf) Send(*bridgev1.ConnectResponse) error {
	<-d.ctx.Done()
	return d.ctx.Err()
}

func TestAnAgentThatDoesNotReadIsGivenUp(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ctx, cancel := context.WithCancel(t.Context())
		defer cancel() // as the stream's end does
		s := &session{relay: &Relay{timings: DefaultTimings}, stream: deaf{ctx: ctx}}
		began := time.Now()
		if err := s.write(&bridgev1.ConnectResponse{}); status.Code(err) != codes.DeadlineExceeded {
			t.Errorf("%v", err)
		}
		if waited := time.Since(began); waited != DefaultTimings.Store {
			t.Errorf("waited %s", waited)
		}
	})
}
