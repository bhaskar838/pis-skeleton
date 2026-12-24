package link

import (
	"strings"
	"unsafe"

	"golang.org/x/net/http/httpproxy"
	"golang.org/x/sys/windows"
)

var (
	getDefaultProxy = windows.NewLazySystemDLL("winhttp.dll").NewProc("WinHttpGetDefaultProxyConfiguration")
	globalFree      = windows.NewLazySystemDLL("kernel32.dll").NewProc("GlobalFree")
)

const namedProxy = 3 // WINHTTP_ACCESS_TYPE_NAMED_PROXY

// WINHTTP_PROXY_INFO
type proxyInfo struct {
	accessType    uint32
	proxy, bypass *uint16
}

// systemProxy is what `netsh winhttp set proxy` keeps for services: a service has no user's settings to read.
func systemProxy() *httpproxy.Config {
	var info proxyInfo
	if err := getDefaultProxy.Find(); err != nil {
		return &httpproxy.Config{}
	}
	if ok, _, _ := getDefaultProxy.Call(uintptr(unsafe.Pointer(&info))); ok == 0 { //nolint:gosec // the call's own struct
		return &httpproxy.Config{}
	}
	defer freeGlobal(info.proxy)
	defer freeGlobal(info.bypass)
	if info.accessType != namedProxy {
		return &httpproxy.Config{}
	}
	return winHTTPProxy(windows.UTF16PtrToString(info.proxy), windows.UTF16PtrToString(info.bypass))
}

func freeGlobal(text *uint16) {
	if text != nil {
		_, _, _ = globalFree.Call(uintptr(unsafe.Pointer(text))) //nolint:gosec // WinHTTP's allocation, ours to free
	}
}

// winHTTPProxy reads WinHTTP's words: "proxy:8080" or "http=a:80;https=b:81", and "<local>;*.office.example".
func winHTTPProxy(proxy, bypass string) *httpproxy.Config {
	config := &httpproxy.Config{}
	apart := func(r rune) bool { return r == ';' || r == ' ' }
	for _, one := range strings.FieldsFunc(proxy, apart) {
		scheme, address, named := strings.Cut(one, "=")
		if !named {
			config.HTTPSProxy = one
		} else if strings.EqualFold(scheme, "https") {
			config.HTTPSProxy = address
			break
		}
	}
	var direct []string
	for _, one := range strings.FieldsFunc(bypass, apart) {
		if !strings.EqualFold(one, "<local>") { // names without a dot: the relay's has one
			direct = append(direct, strings.TrimPrefix(one, "*"))
		}
	}
	config.NoProxy = strings.Join(direct, ",")
	return config
}
