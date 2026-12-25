package odbc

import (
	"bufio"
	"context"
	"encoding/gob"
	"errors"
	"fmt"
	"io"
	"time"
)

// late is how much longer than a statement may take its answer is waited for: a driver that keeps to its time limit ends
// it first, and many know of none.
const late = 30 * time.Second

// Process is a helper that runs. Reading it is hearing its output, writing it is saying something to its input.
type Process interface {
	io.ReadWriter
	// End lets it sign out and end by itself, and kills it when that takes too long.
	End()
	// Kill ends it, whatever its driver is doing, and waits until it is gone. Either may be called again.
	Kill()
}

// ErrHelper is a helper that ended by itself: a driver crashed, and took it along.
var ErrHelper = errors.New("the ODBC helper ended")

// ErrNoHelper is an agent that has no helper for drivers of that many bits.
var ErrNoHelper = errors.New("this build of the agent has no helper for such drivers")

// ErrUnfit is a helper that ended before it said a word: this computer's system is older than those it runs on.
var ErrUnfit = errors.New("the ODBC helper does not run on this computer")

// Client is the agent's end: one open data source in a helper of its own.
type Client struct {
	helper Process
	out    *bufio.Writer
	say    *gob.Encoder
	heard  *gob.Decoder
	is     About
}

// Dial has a new helper open a data source. Its errors, as the other questions', are a *Trouble, ErrHelper, or ctx's cause.
func Dial(ctx context.Context, start func() (Process, error), asked *Open) (_ *Client, err error) {
	helper, err := start()
	if err != nil {
		return nil, fmt.Errorf("the ODBC helper cannot be started: %w", err)
	}
	c := &Client{helper: helper, out: bufio.NewWriter(helper)}
	c.say, c.heard = gob.NewEncoder(c.out), gob.NewDecoder(bufio.NewReader(helper))
	defer func() {
		if err != nil {
			helper.Kill()
		}
	}()
	speaks := 0
	err = c.answers(ctx, asked.Within, func(reply *Reply) error { speaks = reply.Speaks; return nil })
	if errors.Is(err, ErrHelper) {
		err = ErrUnfit
	}
	if err == nil && speaks != Speaks {
		err = fmt.Errorf("the ODBC helper is of another release: it speaks %d, and this agent %d", speaks, Speaks)
	}
	if err != nil {
		return nil, err
	}
	err = c.question(ctx, &Request{Open: asked}, asked.Within, func(reply *Reply) error {
		if reply.About != nil {
			c.is = *reply.About
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	return c, nil
}

// About is what the data source says of itself.
func (c *Client) About() About { return c.is }

// Close signs out, and ends the helper.
func (c *Client) Close() { c.helper.End() }

// Look says what is there, and how many more tables there are.
func (c *Client) Look(ctx context.Context, asked *Look, within time.Duration) (found []Table, more int, err error) {
	err = c.question(ctx, &Request{Look: asked}, within, func(reply *Reply) error {
		found, more = append(found, reply.Tables...), reply.More
		return nil
	})
	return found, more, err
}

// Ask hands take every row of a SELECT. When take fails, its error is Ask's, and the helper has ended.
func (c *Client) Ask(ctx context.Context, asked *Ask, take func([]Cell) error) error {
	return c.question(ctx, &Request{Ask: asked}, asked.Within, func(reply *Reply) error {
		for _, row := range reply.Rows {
			if err := take(row); err != nil {
				return err
			}
		}
		return nil
	})
}

func (c *Client) question(ctx context.Context, asked *Request, within time.Duration, each func(*Reply) error) error {
	if err := errors.Join(c.say.Encode(asked), c.out.Flush()); err != nil {
		c.helper.Kill()
		return ErrHelper
	}
	return c.answers(ctx, within, each)
}

// answers hears one answer. Between two pieces of it a driver may take within, and no longer.
func (c *Client) answers(ctx context.Context, within time.Duration, each func(*Reply) error) error {
	silent := time.AfterFunc(within+late, c.helper.Kill)
	defer silent.Stop()
	defer context.AfterFunc(ctx, c.helper.Kill)()
	since := time.Now()
	for {
		var reply Reply
		if err := c.heard.Decode(&reply); err != nil {
			c.helper.Kill()
			switch {
			case ctx.Err() != nil:
				return context.Cause(ctx)
			case time.Since(since) >= within+late:
				return &Trouble{State: "HYT00", During: "wait"}
			}
			return ErrHelper
		}
		silent.Stop()
		if reply.Trouble != nil {
			return reply.Trouble
		}
		if err := each(&reply); err != nil {
			c.helper.Kill()
			return err
		}
		if reply.Done {
			return nil
		}
		silent.Reset(within + late)
		since = time.Now()
	}
}
