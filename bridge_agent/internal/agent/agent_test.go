package agent_test

import (
	"context"
	"crypto/x509"
	"errors"
	"io"
	"slices"
	"strconv"
	"testing"
	"testing/synctest"
	"time"

	"github.com/google/uuid"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/encoding/protowire"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/timestamppb"

	"dcs-pis.app/bridge/agent/internal/agent"
	"dcs-pis.app/bridge/agent/internal/link"
	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/spool"
	"dcs-pis.app/bridge/agent/internal/work"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

func companies(resource string) *bridgev1.Job {
	return &bridgev1.Job{
		JobId: uuid.NewString(), Attempt: 1, ResourceId: resource, Deadline: timestamppb.New(time.Now().Add(100 * time.Hour)),
		Spec: &bridgev1.Job_ListTallyCompanies{ListTallyCompanies: &bridgev1.ListTallyCompanies{}},
	}
}

// writes makes an adapter that writes so many documents, a piece each.
func writes(documents int) func(context.Context, *bridgev1.Job, work.Output) (*bridgev1.JobFinished, error) {
	return func(_ context.Context, _ *bridgev1.Job, out work.Output) (*bridgev1.JobFinished, error) {
		for i := range documents {
			part := &bridgev1.Part{Content: &bridgev1.Part_File{File: &bridgev1.FilePart{Name: "a.xml", ModifiedAt: timestamppb.Now()}}}
			if err := out.Part(part, func(w io.Writer) error { _, err := io.WriteString(w, strconv.Itoa(i)); return err }); err != nil {
				return nil, err
			}
		}
		return &bridgev1.JobFinished{Outcome: bridgev1.JobOutcome_JOB_OUTCOME_SUCCEEDED}, nil
	}
}

func TestAJobFromPairingToItsEnd(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := newMachine(t, newOffice(t), t.TempDir(), spool.NewMemory(1<<30))
		defer m.stop()
		m.stands(agent.NotPaired, agent.NoProblem)
		if err := m.agent.Pair(t.Context(), " abcd-2345\r\n"); err != nil {
			t.Fatal(err)
		}
		books := m.allow("Tally on this PC")
		m.clerk.do = writes(3)
		l, hello := m.welcomed()
		m.stands(agent.Connected, agent.NoProblem)
		if now := m.agent.Status(); now.AgentID != who || now.Organisation != "Shop" || now.OrganisationID != org {
			t.Errorf("%+v", now)
		}
		if hello.GetAgentVersion() != "1.2.3" || len(hello.GetHeldJobs()) != 0 || hello.GetHost().GetHostname() != "PC" {
			t.Errorf("%v", hello)
		}
		if p := <-m.policed; p.GetTimeZone() != "Asia/Kolkata" {
			t.Errorf("%v", p)
		}

		job := l.give(companies(books))
		if msg := l.but(); msg.GetJobAccepted().GetJobId() != job.Job || msg.GetJobAccepted().GetAttempt() != 1 {
			t.Fatalf("%v", msg)
		}
		for index := range uint64(2) { // as many as may be unacknowledged
			if chunk := l.but().GetChunk(); chunk.GetJobId() != job.Job || chunk.GetIndex() != index {
				t.Fatalf("%v", chunk)
			}
		}
		l.quiet(time.Hour)
		l.acknowledge(job, 1)
		if chunk := l.but().GetChunk(); chunk.GetIndex() != 2 {
			t.Fatalf("%v", chunk)
		}
		l.acknowledge(job, 2)
		l.quiet(time.Hour) // not finished before DCS has everything
		l.acknowledge(job, 3)
		end := l.but().GetJobFinished()
		if end.GetOutcome() != bridgev1.JobOutcome_JOB_OUTCOME_SUCCEEDED || end.GetChunkCount() != 3 || len(end.GetParts()) != 3 {
			t.Fatalf("%v", end)
		}
		l.close(job)
		l.quiet(time.Hour)
		if jobs, err := m.engine.Jobs(); err != nil || len(jobs) != 0 {
			t.Errorf("%v, %v", jobs, err)
		}
	})
}

func TestANewConnectionGoesOn(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := paired(t)
		books := m.allow("Books")
		m.clerk.do = writes(4)
		l, _ := m.welcomed()
		job := l.give(companies(books))
		l.but() // accepted
		l.but()
		l.but() // two pieces, of which DCS kept one
		l.ended <- status.Error(codes.Unavailable, "gone")

		l = m.call()
		hello := l.next().GetHello()
		if held := hello.GetHeldJobs(); len(held) != 1 || held[0].GetJobId() != job.Job || held[0].GetAttempt() != 1 {
			t.Fatalf("%v", held)
		}
		l.tell(welcome())
		l.quiet(time.Minute) // until DCS says how far it has the job
		l.acknowledge(job, 1)
		for index := uint64(1); index < 4; index++ {
			if chunk := l.but().GetChunk(); chunk.GetIndex() != index {
				t.Fatalf("%d: %v", index, chunk)
			}
			l.acknowledge(job, index+1)
		}
		if l.but().GetJobFinished() == nil {
			t.Fatal("no end")
		}
		l.ended <- errNetwork // before DCS answered

		l, hello = m.welcomed()
		if len(hello.GetHeldJobs()) != 1 {
			t.Fatalf("%v", hello)
		}
		l.acknowledge(job, 4)
		if l.but().GetJobFinished() == nil {
			t.Fatal("the end was not sent again")
		}
		l.close(job)
		synctest.Wait()
		l.ended <- io.EOF
		if _, hello = m.welcomed(); len(hello.GetHeldJobs()) != 0 {
			t.Errorf("%v", hello)
		}
	})
}

// forgetful is a spool whose disk lost a piece.
type forgetful struct{ spool.Spool }

func (forgetful) Piece(spool.Key, uint64) (spool.Piece, error) {
	return spool.Piece{}, spool.ErrDamaged
}

func TestAPieceThatIsLostHasTheJobDoneAgain(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := newMachine(t, newOffice(t), t.TempDir(), forgetful{spool.NewMemory(1 << 30)})
		t.Cleanup(m.stop)
		if err := m.agent.Pair(t.Context(), code); err != nil {
			t.Fatal(err)
		}
		books := m.allow("Books")
		m.clerk.do = writes(1)
		l, _ := m.welcomed()
		l.give(companies(books))
		l.hungUp() // whether or not its "accepted" went first
		if _, hello := m.welcomed(); len(hello.GetHeldJobs()) != 0 {
			t.Errorf("%v", hello) // DCS sends what is not named here again
		}
	})
}

func TestWhatTheRelayTakesBack(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := paired(t)
		books := m.allow("Books")
		stopped := make(chan struct{})
		m.clerk.do = func(ctx context.Context, _ *bridgev1.Job, _ work.Output) (*bridgev1.JobFinished, error) {
			<-ctx.Done()
			close(stopped)
			return nil, ctx.Err()
		}
		l, _ := m.welcomed()
		job := l.give(companies(books))
		l.but()
		synctest.Wait() // it runs
		l.tell(&bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_CancelJob{
			CancelJob: &bridgev1.CancelJob{JobId: job.Job, Attempt: job.Attempt},
		}})
		<-stopped
		l.quiet(time.Minute)

		m.clerk.do = writes(1)
		ahead := l.give(companies(books))
		l.but()
		l.but()
		l.acknowledge(ahead, 5) // more than this machine has read
		l.quiet(time.Minute)
		if jobs, err := m.engine.Jobs(); err != nil || len(jobs) != 0 {
			t.Errorf("%v, %v", jobs, err)
		}
	})
}

func TestASlowLineHearsWhatDCSSays(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := paired(t)
		books := m.allow("Books")
		m.clerk.do = writes(1)
		l, _ := m.welcomed()
		job := l.give(companies(books))
		l.but()
		synctest.Wait() // the piece is on its way, and nobody takes it
		l.close(job)
		l.tell(&bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_Policy{Policy: policy()}})
		l.disconnect(bridgev1.DisconnectReason_DISCONNECT_REASON_REVOKED, 0)
		m.stands(agent.NotPaired, agent.Revoked)
	})
}

func TestARevokedMachineForgets(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := paired(t)
		books := m.allow("Books")
		m.clerk.do = writes(1)
		l, _ := m.welcomed()
		l.give(companies(books))
		l.but()
		l.but()
		l.disconnect(bridgev1.DisconnectReason_DISCONNECT_REASON_REVOKED, 0)
		l.hungUp()
		m.stands(agent.NotPaired, agent.Revoked)
		if jobs, err := m.engine.Jobs(); err != nil || len(jobs) != 0 || m.agent.Status().AgentID != "" {
			t.Errorf("%v, %v", jobs, err)
		}
		select {
		case <-m.office.incoming:
			t.Error("it called again")
		case <-time.After(48 * time.Hour):
		}
		m.stop()

		again := newMachine(t, m.office, m.dir, spool.NewMemory(1<<30))
		defer again.stop()
		again.stands(agent.NotPaired, agent.NoProblem)
		if values, _ := again.owner.Now(); len(values.Resources) != 1 {
			t.Errorf("the owner's own settings: %+v", values)
		}
		if err := again.agent.Pair(t.Context(), code); err != nil {
			t.Fatal(err)
		}
		again.welcomed()
		again.stands(agent.Connected, agent.NoProblem)
	})
}

// between is the wait before the n-th call and the one after it.
func (o *office) between(n int) time.Duration {
	o.mu.Lock()
	defer o.mu.Unlock()
	return o.dialled[n+1].Sub(o.dialled[n])
}

func TestHowLongItWaits(t *testing.T) {
	for _, c := range []struct {
		name        string
		reason      bridgev1.DisconnectReason
		retry       time.Duration
		least, most time.Duration
		problem     agent.Problem
	}{
		{"replaced", bridgev1.DisconnectReason_DISCONNECT_REASON_REPLACED, 0, 5 * time.Minute, 10 * time.Minute, agent.Replaced},
		{"draining", bridgev1.DisconnectReason_DISCONNECT_REASON_DRAINING, 8 * time.Second, 4 * time.Second, 8 * time.Second, agent.NoProblem},
		{"too old", bridgev1.DisconnectReason_DISCONNECT_REASON_AGENT_TOO_OLD, 0, 30 * time.Minute, time.Hour, agent.AgentTooOld},
		{"broken", bridgev1.DisconnectReason_DISCONNECT_REASON_PROTOCOL_ERROR, 0, 30 * time.Second, time.Minute, agent.RelayAway},
		{"suspended", bridgev1.DisconnectReason_DISCONNECT_REASON_ORGANISATION_NOT_ACTIVE, 2 * time.Hour, time.Hour, 2 * time.Hour, agent.NotActive},
		{"for ever", bridgev1.DisconnectReason_DISCONNECT_REASON_ORGANISATION_NOT_ACTIVE, 9000 * time.Hour, 12 * time.Hour, 24 * time.Hour, agent.NotActive},
	} {
		t.Run(c.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				m := paired(t)
				l, _ := m.welcomed()
				l.disconnect(c.reason, c.retry)
				m.stands(agent.Waiting, c.problem)
				if next := time.Until(m.agent.Status().NextTry); next < c.least || next > c.most {
					t.Errorf("the page says %s", next)
				}
				m.call()
				if waited := m.office.between(0); waited < c.least || waited > c.most {
					t.Errorf("waited %s", waited)
				}
			})
		})
	}
}

func TestItTriesLessAndLessOftenAndBothWays(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := paired(t)
		l, _ := m.welcomed()
		m.office.mu.Lock()
		m.office.down = func(link.Way) error { return errNetwork }
		m.office.mu.Unlock()
		l.ended <- errNetwork
		time.Sleep(3 * time.Hour)
		m.office.mu.Lock()
		dialled, ways := slices.Clone(m.office.dialled), slices.Clone(m.office.ways)
		m.office.down = nil
		m.office.mu.Unlock()
		if len(dialled) < 36 || len(dialled) > 90 { // five minutes apart at the most
			t.Errorf("%d calls in three hours", len(dialled))
		}
		if last := dialled[len(dialled)-1].Sub(dialled[len(dialled)-2]); last < 150*time.Second || last > 5*time.Minute {
			t.Errorf("the last ones %s apart", last)
		}
		if ways[1] != link.GRPC || ways[2] != link.WebSocket || ways[3] != link.GRPC { // a connection that worked keeps its way
			t.Errorf("%v", ways[:5])
		}
		l, _ = m.welcomed()
		time.Sleep(time.Minute)
		l.ended <- errNetwork
		m.call() // a good connection: soon
		if waited := m.office.between(len(dialled)); waited > time.Minute+5*time.Second {
			t.Errorf("%s after a good connection began", waited)
		}
	})
}

func TestTheOwnersChangeIsTriedAtOnce(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := paired(t)
		m.welcomedThen(bridgev1.DisconnectReason_DISCONNECT_REASON_AGENT_TOO_OLD)
		synctest.Wait()
		if err := m.owner.Change(func(v *settings.Values) error { v.Proxy = "proxy:8080"; return nil }); err != nil {
			t.Fatal(err)
		}
		m.call()
		if waited := m.office.between(0); waited != 0 {
			t.Errorf("waited %s", waited)
		}
	})
}

func (m *machine) welcomedThen(reason bridgev1.DisconnectReason) {
	m.t.Helper()
	l, _ := m.welcomed()
	l.disconnect(reason, 0)
}

func TestTheCertificateIsRenewed(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := newMachine(t, newOffice(t), t.TempDir(), spool.NewMemory(1<<30))
		defer m.stop()
		m.office.life = 6 * time.Hour
		if err := m.agent.Pair(t.Context(), code); err != nil {
			t.Fatal(err)
		}
		books := m.allow("Books")
		began := time.Now()
		l, _ := m.welcomed()
		var request *bridgev1.RenewCertificate
		for request == nil {
			request = l.next().GetRenewCertificate()
		}
		if after := time.Since(began); after < 4*time.Hour-time.Minute || after > 4*time.Hour+time.Minute {
			t.Errorf("asked after %s", after)
		}
		// the relay is silent: asked again, and only the last request's answer counts
		var second *bridgev1.RenewCertificate
		for second == nil {
			second = l.next().GetRenewCertificate()
		}
		m.clerk.do = writes(1)
		job := l.give(companies(books))
		l.but()
		l.but()
		l.tell(&bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_Certificate{Certificate: m.office.issue(second.GetCsrDer())}})
		l.quiet(time.Minute) // it goes on with this connection while it has a job
		l.acknowledge(job, 1)
		l.but()
		l.close(job)
		next, _ := m.welcomed()
		m.office.mu.Lock()
		shown := m.office.shown
		m.office.mu.Unlock()
		if len(shown) != 2 || shown[0].Leaf.Equal(shown[1].Leaf) || !m.agent.Status().CertificateEnd.Equal(shown[1].Leaf.NotAfter) {
			t.Errorf("%d certificates shown", len(shown))
		}
		next.quiet(2 * time.Hour)
	})
}

func TestACertificateThatIsNotThisMachines(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := newMachine(t, newOffice(t), t.TempDir(), spool.NewMemory(1<<30))
		defer m.stop()
		m.office.life = time.Hour
		if err := m.agent.Pair(t.Context(), code); err != nil {
			t.Fatal(err)
		}
		l, _ := m.welcomed()
		for l.next().GetRenewCertificate() == nil {
		}
		stranger := newMachine(t, m.office, t.TempDir(), spool.NewMemory(1<<30))
		defer stranger.stop()
		if err := stranger.agent.Pair(t.Context(), code); err != nil {
			t.Fatal(err)
		}
		theirs := <-m.office.incoming // its certificate is in shown once it has called
		defer theirs.Close()
		m.office.mu.Lock()
		chain := m.office.shown[len(m.office.shown)-1].Certificate
		m.office.mu.Unlock()
		l.tell(&bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_Certificate{
			Certificate: &bridgev1.Certificate{ChainDer: chain, NotAfter: timestamppb.Now()},
		}})
		l.hungUp()
	})
}

func TestWhatTheOwnerOffersAndWhetherItWorks(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := paired(t)
		l, hello := m.welcomed()
		if len(hello.GetInventory().GetResources()) != 0 {
			t.Errorf("%v", hello)
		}
		time.Sleep(time.Minute)
		books := m.allow("Books")
		l.offers(books, "Books", bridgev1.ResourceState_RESOURCE_STATE_READY)
		m.clerk.is(bridgev1.ResourceState_RESOURCE_STATE_UNREACHABLE)
		l.offers(books, "Books", bridgev1.ResourceState_RESOURCE_STATE_UNREACHABLE)
		synctest.Wait()
		time.Sleep(time.Minute)

		if err := m.owner.Change(func(v *settings.Values) error { v.Paused = true; return nil }); err != nil {
			t.Fatal(err)
		}
		l.beats(true)
		synctest.Wait()
		if now := m.agent.Status(); !now.Paused {
			t.Errorf("%+v", now)
		}
		l.give(companies(books))
		l.but()
		if end := l.but().GetJobFinished(); end.GetReason() != bridgev1.JobReason_JOB_REASON_PAUSED {
			t.Errorf("%v", end)
		}
		if err := m.owner.Change(func(v *settings.Values) error { v.Paused = false; return nil }); err != nil {
			t.Fatal(err)
		}
		l.beats(false)
	})
}

func TestWhatDCSOffersAndHowItStands(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := paired(t)
		m.updates.say(bridgev1.UpdatePhase_UPDATE_PHASE_INSTALLED)
		l, _ := m.welcomed()
		if status := l.but().GetUpdateStatus(); status.GetVersion() != "1.3.0" ||
			status.GetPhase() != bridgev1.UpdatePhase_UPDATE_PHASE_INSTALLED {
			t.Errorf("after Welcome: %v", status)
		}
		offer := &bridgev1.UpdateOffer{Manifest: []byte("m"), Signature: []byte("s"), KeyId: "k"}
		l.tell(&bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_UpdateOffer{UpdateOffer: offer}})
		synctest.Wait()
		if last, _, steady := m.updates.heard(); !proto.Equal(last, offer) || steady != 0 {
			t.Errorf("%v, steady %d times", last, steady)
		}
		m.updates.say(bridgev1.UpdatePhase_UPDATE_PHASE_WAITING)
		if status := l.but().GetUpdateStatus(); status.GetPhase() != bridgev1.UpdatePhase_UPDATE_PHASE_WAITING {
			t.Errorf("%v", status)
		}
		l.quiet(time.Minute) // said once
		l.tell(&bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_WithdrawUpdate{WithdrawUpdate: &bridgev1.WithdrawUpdate{}}})
		synctest.Wait()
		last, before, steady := m.updates.heard()
		if last != nil || steady != 1 {
			t.Errorf("%v, steady %d times in a minute", last, steady)
		}

		l.tell(&bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_UpdateOffer{UpdateOffer: offer}})
		l.ended <- io.EOF
		l, _ = m.welcomed()
		if last, offers, _ := m.updates.heard(); last != nil || offers != before+2 {
			t.Errorf("an offer outlives its connection: %v of %d", last, offers)
		}
		l.but()
		l.ended <- io.EOF
		m.call() // one that ends at once is no proof that this agent works
		if _, _, steady := m.updates.heard(); steady != 1 {
			t.Errorf("steady %d times", steady)
		}
	})
}

func TestMessagesThatBreakTheProtocol(t *testing.T) {
	unknown := &bridgev1.ConnectResponse{}
	unknown.ProtoReflect().SetUnknown(protowire.AppendVarint(protowire.AppendTag(nil, 99, protowire.VarintType), 1))
	nameless := companies(uuid.NewString())
	nameless.JobId = "../../etc"
	stranger := welcome()
	stranger.GetWelcome().AgentId = uuid.NewString()
	for name, c := range map[string]struct {
		welcomed bool
		msg      *bridgev1.ConnectResponse
		stays    bool
	}{
		"nothing":            {true, &bridgev1.ConnectResponse{}, false},
		"a newer message":    {true, unknown, true},
		"a job without name": {true, &bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_Job{Job: nameless}}, false},
		"a second Welcome":   {true, welcome(), false},
		"a job first":        {false, &bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_Job{Job: companies(uuid.NewString())}}, false},
		"another's Welcome":  {false, stranger, false},
		"half a Welcome": {false, &bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_Welcome{
			Welcome: &bridgev1.Welcome{AgentId: who},
		}}, false},
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				m := paired(t)
				var l *line
				if c.welcomed {
					l, _ = m.welcomed()
				} else {
					l = m.call()
					l.next()
				}
				l.tell(c.msg)
				if c.stays {
					l.quiet(time.Hour)
				} else {
					l.hungUp()
				}
			})
		})
	}
}

func TestARelayThatSaysNothing(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := paired(t)
		l := m.call()
		began := time.Now()
		l.next()
		l.hungUp()
		if waited := time.Since(began); waited != 30*time.Second {
			t.Errorf("waited %s", waited)
		}
		m.stands(agent.Waiting, agent.RelayAway)
	})
}

func TestTheReasonAfterAMessageThatCouldNotBeSent(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := paired(t)
		l, _ := m.welcomed()
		go func() { // the relay has ended the stream: a Send fails first, and then its reason arrives
			time.Sleep(2 * time.Second)
			l.down <- &bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_Policy{Policy: policy()}}
			l.down <- &bridgev1.ConnectResponse{Message: &bridgev1.ConnectResponse_Disconnect{Disconnect: &bridgev1.Disconnect{
				Reason: bridgev1.DisconnectReason_DISCONNECT_REASON_REPLACED,
			}}}
		}()
		time.Sleep(3 * time.Second)
		m.stands(agent.Waiting, agent.Replaced)
	})
}

func TestPairing(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := paired(t)
		m.allow("Books")
		l, _ := m.welcomed()
		for _, wrong := range []string{"", "ABC", "ABCD2340", "ABCD23456"} { // no 0 in a code
			if err := m.agent.Pair(t.Context(), wrong); !errors.Is(err, agent.ErrCode) {
				t.Errorf("%q: %v", wrong, err)
			}
		}
		var refused *link.Refused
		if err := m.agent.Pair(t.Context(), "WXYZ6789"); !errors.As(err, &refused) {
			t.Errorf("%v", err)
		}
		m.stands(agent.Connected, agent.NoProblem) // a code that did not work changes nothing

		// the next organisation's code, on a network that ends HTTP/2
		m.office.mu.Lock()
		m.office.org = otherOrg
		m.office.down = func(way link.Way) error {
			if way == link.GRPC {
				return errNetwork
			}
			return nil
		}
		m.office.mu.Unlock()
		if err := m.agent.Pair(t.Context(), code); err != nil {
			t.Fatal(err)
		}
		l.hungUp()
		_, hello := m.welcomed()
		if len(hello.GetInventory().GetResources()) != 0 {
			t.Errorf("another organisation is offered %v", hello.GetInventory())
		}
		if way := m.office.ways[len(m.office.ways)-1]; way != link.WebSocket || m.agent.Status().OrganisationID != otherOrg {
			t.Errorf("%s, %+v", way, m.agent.Status())
		}
	})
}

func TestWhatIsWrongInWords(t *testing.T) {
	for want, err := range map[agent.Problem]error{
		agent.WrongClock:         x509.CertificateInvalidError{Reason: x509.Expired},
		agent.NotTheRelay:        x509.UnknownAuthorityError{},
		agent.ProxySignIn:        link.ErrProxySignIn,
		agent.ProxyRefused:       &link.ProxyError{Status: 403},
		agent.CertificateRefused: link.ErrCertificateRefused,
		agent.RelayAway:          status.Error(codes.Unavailable, "gone"),
	} {
		t.Run(string(want), func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				m := paired(t)
				l := m.call()
				m.office.mu.Lock()
				m.office.down = func(link.Way) error { return err }
				m.office.mu.Unlock()
				l.ended <- io.EOF
				time.Sleep(time.Minute)
				m.stands(agent.Waiting, want)
				if want == agent.CertificateRefused {
					time.Sleep(31 * 24 * time.Hour)
					m.stands(agent.Waiting, agent.CertificateEnded)
				}
			})
		})
	}
}
