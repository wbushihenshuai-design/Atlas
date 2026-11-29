package gatewaylogic

// Shared helpers for the cross-language tests below.

import (
	"math"
	"strconv"
	"testing"
)

// sameFloat compares floats the way the pins do: NaN equals NaN and ±0.0 are
// distinguished (Go's == cannot tell them apart).
func sameFloat(a, b float64) bool {
	if math.IsNaN(a) || math.IsNaN(b) {
		return math.IsNaN(a) && math.IsNaN(b)
	}
	if a == 0 && b == 0 {
		return math.Signbit(a) == math.Signbit(b)
	}
	return a == b
}

// mustFloat parses a Python-verified repr pin. repr() round-trips by
// construction, so this yields the exact double CPython formatted.
func mustFloat(t *testing.T, pin string) float64 {
	t.Helper()
	value, err := strconv.ParseFloat(pin, 64)
	if err != nil {
		t.Fatalf("pinned float %q does not parse: %v", pin, err)
	}
	return value
}
