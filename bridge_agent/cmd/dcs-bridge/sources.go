//go:build !odbcstandin

package main

import (
	"dcs-pis.app/bridge/agent/internal/database"
	"dcs-pis.app/bridge/agent/internal/update"
	"dcs-pis.app/bridge/agent/internal/work"
)

// dataSources is the adapter for what this computer's ODBC drivers read, if this build has a program for them to run in:
// one for Windows always has (ADR-0179), and one for Linux when it carries one (ADR-0189).
func dataSources(helpers *update.Helpers) []work.Adapter {
	if !helpers.Any() {
		return nil
	}
	return []work.Adapter{database.NewDataSources(helpers.Start)}
}
