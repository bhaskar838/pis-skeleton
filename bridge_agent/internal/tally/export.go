package tally

import (
	"encoding/xml"
	"errors"
	"fmt"
	"strings"
	"time"

	bridgev1 "dcs-pis.app/bridge/protocol/bridge/v1"
)

const (
	isoDay   = time.DateOnly
	tallyDay = "2-Jan-2006" // as Tally's own samples give a report its days
	fileDay  = "20060102"   // as Tally writes a day
)

// master is one kind of master: what List of Accounts calls it, and the element Tally writes one as.
type master struct{ account, element string }

var masters = map[bridgev1.TallyMaster]master{
	bridgev1.TallyMaster_TALLY_MASTER_GROUPS:        {"Groups", "GROUP"},
	bridgev1.TallyMaster_TALLY_MASTER_LEDGERS:       {"Ledgers", "LEDGER"},
	bridgev1.TallyMaster_TALLY_MASTER_STOCK_GROUPS:  {"Stock Groups", "STOCKGROUP"},
	bridgev1.TallyMaster_TALLY_MASTER_STOCK_ITEMS:   {"Stock Items", "STOCKITEM"},
	bridgev1.TallyMaster_TALLY_MASTER_UNITS:         {"Units", "UNIT"},
	bridgev1.TallyMaster_TALLY_MASTER_GODOWNS:       {"Godowns", "GODOWN"},
	bridgev1.TallyMaster_TALLY_MASTER_COST_CENTRES:  {"Cost Centres", "COSTCENTRE"},
	bridgev1.TallyMaster_TALLY_MASTER_VOUCHER_TYPES: {"Voucher Types", "VOUCHERTYPE"},
	bridgev1.TallyMaster_TALLY_MASTER_CURRENCIES:    {"Currencies", "CURRENCY"},
}

// export is one report to ask for: a kind of master, or the Day Book from first to last.
type export struct {
	masters     bridgev1.TallyMaster
	first, last time.Time
}

func (e export) dayBook() bool { return e.masters == bridgev1.TallyMaster_TALLY_MASTER_UNSPECIFIED }

func (e export) String() string {
	if e.dayBook() {
		return "Day Book " + e.first.Format(isoDay) + " to " + e.last.Format(isoDay)
	}
	return masters[e.masters].account
}

// element is what the report is made of.
func (e export) element() string {
	if e.dayBook() {
		return "VOUCHER"
	}
	return masters[e.masters].element
}

func (e export) part() *bridgev1.Part {
	about := &bridgev1.TallyExportPart{}
	if e.dayBook() {
		about.Report = &bridgev1.TallyExportPart_DayBook{
			DayBook: &bridgev1.DateRange{FirstDay: e.first.Format(isoDay), LastDay: e.last.Format(isoDay)},
		}
	} else {
		about.Report = &bridgev1.TallyExportPart_Masters{Masters: e.masters}
	}
	return &bridgev1.Part{Content: &bridgev1.Part_TallyExport{TallyExport: about}}
}

// exportsOf is a job as Tally is asked for it: each kind of master, then the days, cut where months end.
func exportsOf(spec *bridgev1.ExportTally) ([]export, error) {
	var all []export
	for _, kind := range spec.GetMasters() {
		if _, ok := masters[kind]; !ok {
			return nil, fmt.Errorf("no such masters: %s", kind)
		}
		all = append(all, export{masters: kind})
	}
	for _, days := range spec.GetDayBook() {
		first, err := time.Parse(isoDay, days.GetFirstDay())
		last, wrong := time.Parse(isoDay, days.GetLastDay())
		if err := errors.Join(err, wrong); err != nil {
			return nil, err
		}
		for !first.After(last) {
			if len(all) == maxParts {
				return nil, fmt.Errorf("more than %d exports", maxParts)
			}
			next := time.Date(first.Year(), first.Month()+time.Month(spec.GetMonthsPerExport()), 1, 0, 0, 0, 0, time.UTC)
			end := next.AddDate(0, 0, -1)
			if end.After(last) {
				end = last
			}
			all = append(all, export{first: first, last: end})
			first = next
		}
	}
	return all, nil
}

func (e export) request(company string) string {
	about := variable("SVCURRENTCOMPANY", company) + asXML
	if !e.dayBook() {
		return envelope("Data", "List of Accounts", about+variable("ACCOUNTTYPE", masters[e.masters].account), "")
	}
	about += `<SVFROMDATE TYPE="Date">` + e.first.Format(tallyDay) + `</SVFROMDATE>` +
		`<SVTODATE TYPE="Date">` + e.last.Format(tallyDay) + `</SVTODATE><EXPLODEFLAG>Yes</EXPLODEFLAG>`
	return envelope("Data", "Day Book", about, "")
}

const (
	asXML     = `<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>`
	companies = "DCS Bridge Companies"
)

// companiesRequest asks for the companies that are open, and what changed last in each: TDL's Company collection.
var companiesRequest = envelope("Collection", companies, asXML,
	`<TDL><TDLMESSAGE><COLLECTION NAME="`+companies+`"><TYPE>Company</TYPE>`+
		`<FETCH>Name, GUID, BooksFrom, StartingFrom, AltMstId, AltVchId</FETCH></COLLECTION></TDLMESSAGE></TDL>`)

func envelope(kind, id, variables, tdl string) string {
	return `<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>` + kind + `</TYPE><ID>` + id +
		`</ID></HEADER><BODY><DESC><STATICVARIABLES>` + variables + `</STATICVARIABLES>` + tdl + `</DESC></BODY></ENVELOPE>`
}

func variable(name, value string) string {
	var text strings.Builder
	_ = xml.EscapeText(&text, []byte(value)) // a Builder takes everything
	return "<" + name + ">" + text.String() + "</" + name + ">"
}
