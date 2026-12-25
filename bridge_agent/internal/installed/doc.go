// Package installed is the test of the Bridge Agent's installers (ADR-0183): on a computer of its own, it installs a
// release as an owner does, pairs it, has it read a Tally, puts the next release over it and removes it, and looks at
// what each step leaves. It needs an administrator and leaves nothing behind but the installer's own account on Linux.
// scripts/ci/bridge_installers.sh builds the installers and runs it; without its tag there is nothing here to run.
package installed
