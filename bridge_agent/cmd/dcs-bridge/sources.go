//go:build !odbcstandin

package main

import (
	"runtime"

	"dcs-pis.app/bridge/agent/internal/database"
	"dcs-pis.app/bridge/agent/internal/update"
	"dcs-pis.app/bridge/agent/internal/work"
)

// dataSources is the adapter for what this computer's ODBC drivers read. ODBC is Windows' here (ADR-0179).
func dataSources(helpers *update.Helpers) []work.Adapter {
	if runtime.GOOS != "windows" {
		return nil
	}
	return []work.Adapter{database.NewDataSources(helpers.Start)}
}
