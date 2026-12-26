#!/bin/sh
# The computer is switched on: Tally opens with two companies, which have the same books, and DCS Bridge starts.
set -eu
for company in main branch; do
  mkdir -p "/office/books/$company"
  cp /exports/tally_*.xml "/office/books/$company/"
done
tally-sim -listen 127.0.0.1:9100 \
  -company "Arjun Traders=/office/books/main" -company "अर्जुन ट्रेडर्स (पुणे)=/office/books/branch" &

mkdir -m 700 /office/data
printf office-page-key > /office/data/page.key # the agent would make one, which a browser in a test cannot read
chmod 600 /office/data/page.key
cat > /office/agent.json <<END
{"relay": "localhost:8443", "ca_file": "/relay/bridge-ca.pem", "data_dir": "/office/data", "log_dir": "/office/logs"}
END
exec dcs-bridge run --config /office/agent.json
