package work

import (
	"bytes"
	"context"
	"crypto/sha256"
	"errors"
	"hash"
	"io"
	"sync"
	"time"

	"github.com/klauspost/compress/zstd"
	"google.golang.org/protobuf/proto"

	"dcs-pis.app/bridge/agent/internal/spool"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	// pieceBytes is a piece before it is compressed. A slow office line (128 kbit/s) must bring one through before the
	// relay takes the agent's silence for its end.
	pieceBytes = 1 << 20
	maxParts   = 2000 // JobFinished.parts
	// roomFor is how long a job waits for room in the spool while nothing leaves it.
	roomFor = 10 * time.Minute
)

var compressor = sync.OnceValues(func() (*zstd.Encoder, error) {
	return zstd.NewWriter(nil, zstd.WithEncoderConcurrency(1), zstd.WithEncoderLevel(zstd.SpeedDefault))
})

// output is one job's.
type output struct {
	ctx    context.Context //nolint:containedctx // the job's: an Output is made for one
	engine *Engine
	key    spool.Key
	spec   *bridgev1.Job
	next   uint64
	parts  []*bridgev1.Part
}

// Part is Output's.
func (o *output) Part(part *bridgev1.Part, write func(io.Writer) error) error {
	if len(o.parts) == maxParts {
		return Fail(bridgev1.JobReason_JOB_REASON_TOO_MANY_FILES, nil)
	}
	first := o.next
	doc := &document{output: o, whole: sha256.New()}
	if err := write(doc); err != nil {
		if doc.failed != nil { // the adapter may have dressed up the spool's own reason
			return doc.failed
		}
		return err
	}
	if doc.pending.Len() > 0 || o.next == first { // an empty document has one piece too
		if err := doc.flush(); err != nil {
			return err
		}
	}
	kept := proto.CloneOf(part)
	kept.FirstChunk, kept.ChunkCount, kept.SizeBytes = first, o.next-first, doc.size
	kept.Sha256 = doc.whole.Sum(nil)
	o.parts = append(o.parts, kept)
	return nil
}

// Rest is Output's.
func (o *output) Rest() error {
	if o.ctx.Err() != nil {
		return context.Cause(o.ctx)
	}
	return o.engine.mayGoOn(o.ctx, o.spec)
}

// document cuts what is written to it into pieces.
type document struct {
	output  *output
	pending bytes.Buffer
	whole   hash.Hash
	size    uint64
	failed  error
}

func (d *document) Write(data []byte) (int, error) {
	written := 0
	for len(data) > 0 {
		if d.failed != nil {
			return written, d.failed
		}
		take := min(len(data), pieceBytes-d.pending.Len())
		d.pending.Write(data[:take])
		written, data = written+take, data[take:]
		if d.pending.Len() == pieceBytes {
			if err := d.flush(); err != nil {
				return written, err
			}
		}
	}
	return written, nil
}

func (d *document) flush() error {
	plain := d.pending.Bytes()
	d.whole.Write(plain)
	d.size += uint64(len(plain))
	d.failed = d.output.keep(plain)
	d.pending.Reset()
	return d.failed
}

func (o *output) keep(plain []byte) error {
	encoder, err := compressor()
	if err != nil {
		return err
	}
	piece := spool.Piece{Compression: bridgev1.Compression_COMPRESSION_ZSTD, Data: encoder.EncodeAll(plain, nil)}
	if len(piece.Data) >= len(plain) && len(plain) > 0 { // a photograph, or a file that is compressed already
		piece = spool.Piece{Compression: bridgev1.Compression_COMPRESSION_NONE, Data: bytes.Clone(plain)}
	}
	sum := sha256.Sum256(piece.Data)
	piece.SHA256 = sum[:]
	if err := o.engine.append(o.ctx, o.key, o.next, piece); err != nil {
		return err
	}
	o.next++
	return nil
}

// append waits for room while pieces leave the spool.
func (e *Engine) append(ctx context.Context, key spool.Key, index uint64, piece spool.Piece) error {
	for {
		if ctx.Err() != nil {
			return context.Cause(ctx)
		}
		room := e.roomed()
		err := e.spool.Append(key, index, piece)
		switch {
		case err == nil:
			e.tell()
			return nil
		case !errors.Is(err, spool.ErrFull):
			return err
		}
		late := time.NewTimer(roomFor)
		select {
		case <-room:
			late.Stop()
		case <-ctx.Done():
			late.Stop()
		case <-late.C:
			return Fail(bridgev1.JobReason_JOB_REASON_SPOOL_FULL, err)
		}
	}
}
