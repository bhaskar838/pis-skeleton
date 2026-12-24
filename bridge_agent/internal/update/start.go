package update

import (
	"bufio"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"time"
)

// This file is the one place at the Bridge that starts a program (.golangci.yml, ADR-0169): the keeper starts the
// installed program again, or a release whose signature and hash it has just checked, always as "work" with arguments of
// its own. Nothing DCS sends becomes a program's name or an argument.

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
		theirInput, input, err := os.Pipe()
		if err != nil {
			return nil, err
		}
		output, theirOutput, err := os.Pipe()
		if err != nil {
			_, _ = theirInput.Close(), input.Close()
			return nil, err
		}
		started, err := os.StartProcess(program, append([]string{filepath.Base(program)}, arguments...), &os.ProcAttr{
			Files: []*os.File{theirInput, theirOutput, stderr}, Sys: attributes(),
		})
		_, _ = theirInput.Close(), theirOutput.Close()
		if err != nil {
			_, _ = input.Close(), output.Close()
			return nil, err
		}
		c := &child{
			process: started, input: input, lines: make(chan string), ended: make(chan error, 1), gone: make(chan struct{}),
		}
		go c.follow(output)
		return c, nil
	}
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
