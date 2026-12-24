package link

import (
	"net/url"
	"testing"
)

func TestWinHTTPsWords(t *testing.T) {
	relay := &url.URL{Scheme: "https", Host: "bridge.example.com:443"}
	for _, c := range []struct{ proxy, bypass, want string }{
		{"proxy:8080", "", "http://proxy:8080"},
		{"http=a:80;https=b:81", "<local>", "http://b:81"},
		{"http=a:80", "", ""},
		{"proxy:8080", "<local>;*.example.com", ""},
		{"proxy:8080", "*.example.org", "http://proxy:8080"},
		{"", "", ""},
	} {
		got, err := winHTTPProxy(c.proxy, c.bypass).ProxyFunc()(relay)
		if err != nil {
			t.Fatal(err)
		}
		text := ""
		if got != nil {
			text = got.String()
		}
		if text != c.want {
			t.Errorf("%q, %q: %q", c.proxy, c.bypass, text)
		}
	}
	_ = systemProxy() // whatever this machine has: it can be read
}
