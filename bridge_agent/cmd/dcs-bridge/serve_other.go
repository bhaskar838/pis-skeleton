//go:build !windows

package main

import (
	"context"
	"os"
)

// serve runs the agent for systemd, or for whoever typed the command.
func serve(ctx context.Context, path string) error { return keep(ctx, path, os.Stderr, false) }

// prepare: systemd makes the folders, for the unit's own user.
func prepare(string, []string) error { return errUsage }
