//go:build !windows

package main

import (
	"context"
	"os"
)

// serve runs the agent for systemd, or for whoever typed the command.
func serve(ctx context.Context, path string) error { return keep(ctx, path, os.Stderr, false) }
