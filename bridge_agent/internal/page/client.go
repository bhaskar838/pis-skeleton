package page

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"time"
)

// Client is the command line's way to the running agent: it asks what the page asks.
type Client struct {
	Address string
	Key     string
}

// Refused is the page's no, by its word for it.
type Refused struct{ Word string }

func (e *Refused) Error() string { return "the agent answered: " + e.Word }

// Status asks how the agent stands.
func (c Client) Status(ctx context.Context) (Status, error) {
	return c.ask(ctx, http.MethodGet, "/api/status", nil)
}

// Pair pairs the machine.
func (c Client) Pair(ctx context.Context, code string) (Status, error) {
	return c.ask(ctx, http.MethodPost, "/api/pair", map[string]string{"code": code})
}

func (c Client) ask(ctx context.Context, method, path string, body any) (now Status, err error) {
	ctx, cancel := context.WithTimeout(ctx, pairIn+10*time.Second)
	defer cancel()
	text, err := json.Marshal(body)
	if err != nil {
		return now, err
	}
	request, err := http.NewRequestWithContext(ctx, method, "http://"+c.Address+path, bytes.NewReader(text))
	if err != nil {
		return now, err
	}
	request.Header.Set("Authorization", "Bearer "+c.Key)
	here := &http.Client{Transport: &http.Transport{}} // never through a proxy
	defer here.CloseIdleConnections()
	response, err := here.Do(request)
	if err != nil {
		return now, fmt.Errorf("the agent does not answer (is its service running?): %w", err)
	}
	defer response.Body.Close() //nolint:errcheck // it has been read
	if response.StatusCode >= http.StatusBadRequest {
		var no failure
		if err := json.NewDecoder(response.Body).Decode(&no); err != nil {
			return now, fmt.Errorf("the agent answered %d", response.StatusCode)
		}
		return now, &Refused{Word: no.Error}
	}
	return now, json.NewDecoder(response.Body).Decode(&now)
}
