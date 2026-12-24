package relay

import "time"

// Impatient has the certificate look at its files on every handshake.
func Impatient(c *ServerCertificate) { c.lookEvery = 0 * time.Second }
