// tally-sim is a stand-in for TallyPrime's XML server (package tallysim), for tests, demonstrations and development:
//
//	tally-sim -listen 127.0.0.1:9000 -company "Arjun Traders=fixtures/corpus/c_arjun_traders"
package main

import (
	"errors"
	"flag"
	"fmt"
	"net/http"
	"os"
	"strings"
	"time"

	"dcs-pis.app/bridge/agent/internal/tallysim"
)

func main() {
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, "tally-sim:", err)
		os.Exit(1)
	}
}

func run(args []string) error {
	flags := flag.NewFlagSet("tally-sim", flag.ContinueOnError)
	listen := flags.String("listen", "127.0.0.1:9000", "the address to answer at")
	delay := flags.Duration("delay", 0, "how long each export takes")
	var open []tallysim.Company
	flags.Func("company", "a company that is open and the folder of its exports: name=folder", func(text string) error {
		name, folder, ok := strings.Cut(text, "=")
		if !ok || name == "" || folder == "" {
			return errors.New("name=folder")
		}
		open = append(open, tallysim.Company{Name: name, Folder: folder})
		return nil
	})
	if err := flags.Parse(args); err != nil {
		return err
	}
	tally, err := tallysim.New(open...)
	if err != nil {
		return err
	}
	tally.Delay = *delay
	fmt.Printf("%d companies at http://%s\n", len(open), *listen)
	server := &http.Server{Addr: *listen, Handler: tally, ReadHeaderTimeout: 10 * time.Second}
	return server.ListenAndServe()
}
