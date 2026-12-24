module dcs-pis.app/bridge/agent

go 1.27.5

require (
	dcs-pis.app/bridge/protocol v0.0.0
	github.com/coder/websocket v1.8.17
	github.com/google/uuid v1.6.0
	github.com/klauspost/compress v1.21.0
	golang.org/x/net v0.65.0
	golang.org/x/sys v0.51.0
	google.golang.org/grpc v1.86.0
	google.golang.org/protobuf v1.36.12
)

require (
	buf.build/gen/go/bufbuild/protovalidate/protocolbuffers/go v1.36.12-20260825204119-511051f7f437.2 // indirect
	buf.build/go/protovalidate v1.4.1 // indirect
	cel.dev/cel-go v0.33.2 // indirect
	cel.dev/expr v0.25.3 // indirect
	github.com/antlr4-go/antlr/v4 v4.13.1 // indirect
	go.yaml.in/yaml/v3 v3.0.5 // indirect
	golang.org/x/exp v0.0.0-20260820142414-ca536658362e // indirect
	golang.org/x/text v0.45.0 // indirect
	google.golang.org/genproto/googleapis/api v0.0.0-20260921155816-b14227669459 // indirect
	google.golang.org/genproto/googleapis/rpc v0.0.0-20260921155816-b14227669459 // indirect
)

replace dcs-pis.app/bridge/protocol => ../packages/go/bridge_protocol
