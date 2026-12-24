package tally

import (
	"bytes"
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"mime"
	"net"
	"net/http"
	"net/netip"
	"syscall"
	"time"
	"unicode/utf16"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	dialling   = 5 * time.Second
	greeting   = 4 << 10
	everything = "text/xml;charset=utf-16" // the one encoding both ways that loses no letter in any version of Tally
)

// client speaks HTTP/1.1 with Tally: one connection a question, straight there, and nowhere else.
type client struct{ http *http.Client }

var errFar = errors.New("not on this computer nor in the office's own network")

// carrier is 100.64.0.0/10, which office VPNs use.
var carrier = netip.MustParsePrefix("100.64.0.0/10")

// near says whether ip is this machine or in the office's own network. What Tally says is not encrypted.
func near(ip netip.Addr) bool {
	ip = ip.Unmap()
	return ip.IsLoopback() || ip.IsPrivate() || ip.IsLinkLocalUnicast() || carrier.Contains(ip)
}

func newClient(silence time.Duration) *client {
	dialer := &net.Dialer{Timeout: dialling, Control: func(_, address string, _ syscall.RawConn) error {
		at, err := netip.ParseAddrPort(address) // what the name was found to be
		if err != nil {
			return err
		}
		if !near(at.Addr()) {
			return errFar
		}
		return nil
	}}
	return &client{&http.Client{
		Transport: &http.Transport{
			DialContext: func(ctx context.Context, network, address string) (net.Conn, error) {
				conn, err := dialer.DialContext(ctx, network, address)
				if err != nil {
					return nil, err
				}
				return &patient{Conn: conn, silence: silence}, nil
			},
			DisableKeepAlives: true, DisableCompression: true, MaxResponseHeaderBytes: 64 << 10,
		},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}}
}

// patient is a connection on which nothing may come for silence, and no longer.
type patient struct {
	net.Conn
	silence time.Duration
}

func (c *patient) Read(into []byte) (int, error) {
	if err := c.SetReadDeadline(time.Now().Add(c.silence)); err != nil {
		return 0, err
	}
	return c.Conn.Read(into)
}

// reply is an answer's text as Tally sends it.
type reply struct {
	io.ReadCloser
	charset string // as its header names it
}

func (r *reply) Read(into []byte) (int, error) {
	n, err := r.ReadCloser.Read(into)
	if err != nil && !errors.Is(err, io.EOF) {
		err = notAnswered(err)
	}
	return n, err
}

// ask posts one question. A *trouble says why there is no answer.
func (c *client) ask(ctx context.Context, address, question string) (*reply, error) {
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, "http://"+address+"/", bytes.NewReader(wide(question)))
	if err != nil {
		return nil, err
	}
	request.Header.Set("Content-Type", everything)
	answer, err := c.http.Do(request) //nolint:bodyclose // the reply's reader closes it
	if err != nil {
		return nil, notAnswered(err)
	}
	if answer.StatusCode != http.StatusOK {
		_ = answer.Body.Close()
		return nil, answeredBadly(fmt.Sprintf("HTTP status %d", answer.StatusCode))
	}
	_, about, _ := mime.ParseMediaType(answer.Header.Get("Content-Type")) // none is common
	return &reply{answer.Body, about["charset"]}, nil
}

// greet asks for nothing: Tally then says that it is running.
func (c *client) greet(ctx context.Context, address string) error {
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, "http://"+address+"/", nil)
	if err != nil {
		return err
	}
	answer, err := c.http.Do(request)
	if err != nil {
		return notAnswered(err)
	}
	defer answer.Body.Close() //nolint:errcheck // enough of it is read
	text, err := io.ReadAll(io.LimitReader(answer.Body, greeting))
	if err != nil {
		return notAnswered(err)
	}
	if text = bytes.ReplaceAll(text, []byte{0}, nil); !bytes.Contains(bytes.ToLower(text), []byte("tally")) {
		return answeredBadly("another program answers there")
	}
	return nil
}

func notAnswered(err error) error {
	reason := bridgev1.JobReason_JOB_REASON_UNREACHABLE
	var late net.Error
	var dialled *net.OpError
	switch {
	case errors.As(err, &dialled) && dialled.Op == "dial": // nobody there, however long it took to find out
	case errors.As(err, &late) && late.Timeout():
		reason = bridgev1.JobReason_JOB_REASON_TIMED_OUT
	}
	return &trouble{reason, err}
}

// wide is text in UTF-16, the low byte first.
func wide(text string) []byte {
	units := utf16.Encode([]rune(text))
	out := make([]byte, 0, 2*len(units))
	for _, unit := range units {
		out = binary.LittleEndian.AppendUint16(out, unit)
	}
	return out
}
