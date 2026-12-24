// Package staging writes the pieces agents send to the tenant's Bridge staging (ADR-0160). It writes and nothing else:
// the relay's role may put objects under that prefix, and neither read, list nor delete one.
package staging

import (
	"bytes"
	"context"
	"encoding/base64"
	"fmt"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/credentials"
	"github.com/aws/aws-sdk-go-v2/service/s3"
	"github.com/google/uuid"
)

// Key is where a piece lies: made from the organisation in the agent's certificate, never from its message, and the
// same as dcs_contracts.workflows.bridge_chunk_key (contracts/examples/bridge/staging.json).
func Key(prefix, tenant string, job uuid.UUID, attempt uint32, index uint64) string {
	return fmt.Sprintf("%sbridge-chunks/%s/%s/%d/%08d", prefix, tenant, job, attempt, index)
}

// Store is the bucket.
type Store struct {
	client         *s3.Client
	bucket, prefix string
}

// Options are a deployment's. In staging and production only Bucket, Prefix and the region of config are given: the
// relay's role signs its requests.
type Options struct {
	Bucket, Prefix       string
	Endpoint             string // development's S3 server
	AccessKey, SecretKey string // for it
}

// New opens the bucket.
func New(config aws.Config, o Options) *Store {
	client := s3.NewFromConfig(config, func(c *s3.Options) {
		if o.Endpoint != "" {
			c.BaseEndpoint = aws.String(o.Endpoint)
			c.UsePathStyle = true
			c.Credentials = credentials.NewStaticCredentialsProvider(o.AccessKey, o.SecretKey, "")
		}
	})
	return &Store{client: client, bucket: o.Bucket, prefix: o.Prefix}
}

// Put stores a piece. The server checks the hash of what it received.
func (s *Store) Put(
	ctx context.Context, tenant string, job uuid.UUID, attempt uint32, index uint64, data, sha256 []byte,
) error {
	_, err := s.client.PutObject(ctx, &s3.PutObjectInput{
		Bucket:         aws.String(s.bucket),
		Key:            aws.String(Key(s.prefix, tenant, job, attempt, index)),
		Body:           bytes.NewReader(data),
		ContentLength:  aws.Int64(int64(len(data))),
		ContentType:    aws.String("application/octet-stream"),
		ChecksumSHA256: aws.String(base64.StdEncoding.EncodeToString(sha256)),
	})
	return err
}
