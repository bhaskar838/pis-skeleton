// Package logfile is the agent's log on the client's machine: a few files of bounded size, which the local page shows.
package logfile

import (
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"sync"
)

const name = "bridge.log"

// File is the newest file. When it is full it becomes bridge.1.log, that one bridge.2.log, and so on; the last is
// deleted.
type File struct {
	dir  string
	most int64 // bytes in each
	keep int   // files beside the newest

	mu   sync.Mutex
	file *os.File
	size int64
}

// Open goes on with the newest file in dir.
func Open(dir string, most int64, keep int) (*File, error) {
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, err
	}
	f := &File{dir: dir, most: most, keep: keep}
	return f, f.open()
}

func (f *File) path(number int) string {
	if number == 0 {
		return filepath.Join(f.dir, name)
	}
	return filepath.Join(f.dir, fmt.Sprintf("bridge.%d.log", number))
}

func (f *File) open() error {
	file, err := os.OpenFile(f.path(0), os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o600)
	if err != nil {
		return err
	}
	info, err := file.Stat()
	if err != nil {
		return errors.Join(err, file.Close())
	}
	f.file, f.size = file, info.Size()
	return nil
}

// Write adds one line. A disk that takes no more loses lines, never the agent's work.
func (f *File) Write(line []byte) (int, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.file == nil || (f.size > 0 && f.size+int64(len(line)) > f.most) {
		if err := f.turn(); err != nil {
			return 0, err
		}
	}
	n, err := f.file.Write(line)
	f.size += int64(n)
	return n, err
}

func (f *File) turn() error {
	if f.file != nil {
		_ = f.file.Close()
		f.file = nil
	}
	if err := os.Remove(f.path(f.keep)); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return errors.Join(err, f.open())
	}
	for number := f.keep - 1; number >= 0; number-- {
		if err := os.Rename(f.path(number), f.path(number+1)); err != nil && !errors.Is(err, fs.ErrNotExist) {
			return errors.Join(err, f.open()) // a viewer holds it: go on in the same file
		}
	}
	return f.open()
}

// Close ends the log.
func (f *File) Close() error {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.file == nil {
		return nil
	}
	err := f.file.Close()
	f.file = nil
	return err
}

// Tail is the newest of what was logged, whole lines, at most bytes of them.
func (f *File) Tail(bytes int) ([]byte, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	var all []byte
	for number := 0; number <= f.keep && len(all) < bytes; number++ {
		text, err := os.ReadFile(f.path(number))
		if errors.Is(err, fs.ErrNotExist) {
			break
		} else if err != nil {
			return nil, err
		}
		all = append(text, all...)
	}
	if len(all) <= bytes {
		return all, nil
	}
	all = all[len(all)-bytes:]
	for i, c := range all {
		if c == '\n' {
			return all[i+1:], nil
		}
	}
	return nil, nil
}
