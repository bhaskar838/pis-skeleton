package agent

import (
	"context"
	"maps"
	"sync"
	"time"

	"dcs-pis.app/bridge/agent/internal/settings"
	"dcs-pis.app/bridge/agent/internal/work"
	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	lookEvery = 5 * time.Minute
	lookFor   = 15 * time.Second
	looksOnce = 4
)

// looks knows whether what the owner offers can be reached now.
type looks struct {
	adapters map[bridgev1.Adapter]work.Adapter
	settings *settings.Settings
	engine   *work.Engine

	mu      sync.Mutex
	states  map[string]bridgev1.ResourceState
	changed chan struct{}
}

func newLooks(adapters []work.Adapter, owner *settings.Settings, engine *work.Engine) *looks {
	l := &looks{
		adapters: map[bridgev1.Adapter]work.Adapter{}, settings: owner, engine: engine,
		states: map[string]bridgev1.ResourceState{}, changed: make(chan struct{}),
	}
	for _, adapter := range adapters {
		l.adapters[adapter.Kind()] = adapter
	}
	return l
}

func (l *looks) run(ctx context.Context) {
	tick := time.NewTicker(lookEvery)
	defer tick.Stop()
	for {
		values, decided := l.settings.Now()
		l.look(ctx, values.Resources)
		select {
		case <-ctx.Done():
			return
		case <-decided:
		case <-tick.C:
		}
	}
}

func (l *looks) look(ctx context.Context, resources []settings.Resource) {
	found := make(map[string]bridgev1.ResourceState, len(resources))
	var kept sync.Mutex
	var all sync.WaitGroup
	places := make(chan struct{}, looksOnce)
	for _, resource := range resources {
		places <- struct{}{}
		all.Go(func() {
			defer func() { <-places }()
			state := l.one(ctx, resource)
			kept.Lock()
			defer kept.Unlock()
			found[resource.ID] = state
		})
	}
	all.Wait()
	if ctx.Err() != nil {
		return
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	if !maps.Equal(found, l.states) {
		l.states = found
		close(l.changed)
		l.changed = make(chan struct{})
	}
}

func (l *looks) one(ctx context.Context, resource settings.Resource) bridgev1.ResourceState {
	adapter := l.adapters[resource.Adapter]
	if adapter == nil {
		return bridgev1.ResourceState_RESOURCE_STATE_DRIVER_MISSING
	}
	if l.engine.Busy(resource.ID) { // it answers a job now
		l.mu.Lock()
		defer l.mu.Unlock()
		if known, ok := l.states[resource.ID]; ok {
			return known
		}
		return bridgev1.ResourceState_RESOURCE_STATE_UNKNOWN
	}
	ctx, cancel := context.WithTimeout(ctx, lookFor)
	defer cancel()
	return adapter.Look(ctx, resource)
}

// inventory is what the owner offers, by its label and state alone, and a channel that closes when a state changes.
func (l *looks) inventory(values settings.Values) (*bridgev1.Inventory, <-chan struct{}) {
	l.mu.Lock()
	defer l.mu.Unlock()
	offered := &bridgev1.Inventory{}
	for _, resource := range values.Resources {
		state := l.states[resource.ID]
		if state == bridgev1.ResourceState_RESOURCE_STATE_UNSPECIFIED {
			state = bridgev1.ResourceState_RESOURCE_STATE_UNKNOWN
		}
		offered.Resources = append(offered.Resources, &bridgev1.Resource{
			ResourceId: resource.ID, Adapter: resource.Adapter, Label: resource.Label, State: state, Engine: resource.Engine,
		})
	}
	return offered, l.changed
}
