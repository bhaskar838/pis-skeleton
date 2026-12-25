package update

import (
	"bufio"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sync"
	"time"

	"dcs-pis.app/bridge/agent/internal/odbc"
)

// This file is the one place at the Bridge that starts a program (.golangci.yml, ADR-0169, ADR-0179), and what it starts
// is the Bridge's own: the keeper starts the installed program again, or a release whose signature and hash it has just
// checked, as "work"; and the agent starts itself, or the 32-bit program it carries, as the process an ODBC driver runs
// in (helper.go). Nothing DCS sends becomes a program's name or an argument.

// stopWithin is what the agent gets to put its work away. systemd and Windows wait 30 seconds for the service.
const stopWithin = 25 * time.Second

// child is the agent as a process of its own. It stops when its input closes, also when the keeper is no more.
type child struct {
	process *os.Process
	input   *os.File
	lines   chan string
	ended   chan error
	gone    chan struct{}
}

// Starter starts programs with arguments. What they print as errors goes to stderr.
func Starter(arguments []string, stderr *os.File) func(program string) (process, error) {
	return func(program string) (process, error) {
		started, input, output, err := start(program, arguments, stderr)
		if err != nil {
			return nil, err
		}
		c := &child{
			process: started, input: input, lines: make(chan string), ended: make(chan error, 1), gone: make(chan struct{}),
		}
		go c.follow(output)
		return c, nil
	}
}

// start starts a program, and gives this end of its input and its output.
func start(program string, arguments []string, stderr *os.File) (_ *os.Process, input, output *os.File, err error) {
	theirInput, input, err := os.Pipe()
	if err != nil {
		return nil, nil, nil, err
	}
	output, theirOutput, err := os.Pipe()
	if err != nil {
		_, _ = theirInput.Close(), input.Close()
		return nil, nil, nil, err
	}
	started, err := os.StartProcess(program, append([]string{filepath.Base(program)}, arguments...), &os.ProcAttr{
		Files: []*os.File{theirInput, theirOutput, stderr}, Sys: attributes(),
	})
	_, _ = theirInput.Close(), theirOutput.Close()
	if err != nil {
		_, _ = input.Close(), output.Close()
		return nil, nil, nil, err
	}
	return started, input, output, nil
}

func (c *child) follow(output *os.File) {
	defer close(c.gone)
	said := bufio.NewScanner(output)
	for said.Scan() {
		c.lines <- said.Text()
	}
	close(c.lines)
	_, _ = io.Copy(io.Discard, output) // after a line that is too long to be one
	_ = output.Close()
	state, err := c.process.Wait()
	if err == nil && !state.Success() {
		err = fmt.Errorf("the agent ended: %s", state)
	}
	c.ended <- err
}

func (c *child) Lines() <-chan string { return c.lines }
func (c *child) Ended() <-chan error  { return c.ended }

func (c *child) Stop() {
	_ = c.input.Close()
	go func() {
		for range c.lines { // whatever it still says, so that it can end
		}
	}()
	late := time.NewTimer(stopWithin)
	defer late.Stop()
	select {
	case <-c.gone:
	case <-late.C:
		_ = c.process.Kill()
		<-c.gone
	}
}

// endWithin is what a helper gets to sign out of a data source.
const endWithin = 5 * time.Second

// Helper is a process that is spoken with over its input and its output. It is an odbc.Process.
type Helper struct {
	process       *os.Process
	input, output *os.File
	gone          chan struct{}
	hungUp        sync.Once
}

func startHelper(program string, arguments ...string) (odbc.Process, error) {
	started, input, output, err := start(program, arguments, os.Stderr)
	if err != nil {
		return nil, err
	}
	h := &Helper{process: started, input: input, output: output, gone: make(chan struct{})}
	go func() {
		defer close(h.gone)
		_, _ = h.process.Wait() //nolint:errcheck // how it ended is seen in what it did not say
	}()
	return h, nil
}

func (h *Helper) Read(into []byte) (int, error)  { return h.output.Read(into) }
func (h *Helper) Write(said []byte) (int, error) { return h.input.Write(said) }

// End is odbc.Process's.
func (h *Helper) End() {
	h.hangUp()
	late := time.NewTimer(endWithin)
	defer late.Stop()
	select {
	case <-h.gone:
	case <-late.C:
	}
	h.Kill()
}

// Kill is odbc.Process's.
func (h *Helper) Kill() {
	_ = h.process.Kill() //nolint:errcheck // it has ended by itself
	<-h.gone
	h.hangUp()
	_ = h.output.Close() //nolint:errcheck // once more
}

func (h *Helper) hangUp() { h.hungUp.Do(func() { _ = h.input.Close() }) } //nolint:errcheck // it has gone
