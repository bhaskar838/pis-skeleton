//go:build odbcstandin

package main

import (
	"dcs-pis.app/bridge/agent/internal/database"
	"dcs-pis.app/bridge/agent/internal/odbc/odbctest"
	"dcs-pis.app/bridge/agent/internal/update"
	"dcs-pis.app/bridge/agent/internal/work"
)

// dataSources is a stand-in, for the tests that take an Access file through the whole of DCS (tests/bridge): the agent
// is the one that ships, but what it takes for an Access file is a SQLite database, read by package odbctest.
func dataSources(*update.Helpers) []work.Adapter {
	return []work.Adapter{database.NewDataSources(odbctest.Files().Start)}
}
