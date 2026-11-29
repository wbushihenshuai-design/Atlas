// Package gatewayhealth is the Go port of the gateway health/ready PURE
// aggregation logic in services/gateway/health.py:
//
//   - _probe's observation -> check projection: the status/error mapping
//     (HTTP 200 = "ok", any other status = "error" + "HTTP {n}", a raised
//     httpx.HTTPError/os.TimeoutError = "error" + the exception class name) and
//     the latency arithmetic `round((time.monotonic() - started) * 1000, 2)`;
//   - the legacy-upstream 404 fallback DECISION: only the upstream named
//     "legacy" falls back to /status, and only when the remaining budget is
//     strictly greater than 0.01s — the fallback shares the same <= 500ms
//     per-upstream budget (frozen M1 has no /health/live). No other upstream
//     falls back and /health/ready is never called on a downstream;
//   - check_upstreams' aggregation shape: config.upstreams() order is the probe
//     order, an EMPTY upstream set returns {} without reading
//     ready_timeout_ms, and `dict(results)` keeps the first position / last
//     value on duplicate names;
//   - ready_payload's status aggregation: a truthy config_error short-circuits
//     to not_ready AND replaces the checks with the synthetic config check;
//     otherwise a non-empty all-not-ok set is not_ready, any-not-ok is
//     degraded, everything else (including the empty set) is ok;
//   - status_payload's authenticated capability projection (degraded/ok +
//     replay window/capacity + feature_flags + the name -> status map);
//   - the <= 500ms readiness budget rule (/1000.0 seconds conversion and the
//     service.py `503 if not_ready else 200` mapping).
//
// Deliberately NOT ported: the HTTP probing itself (httpx.AsyncClient,
// trust_env/SSL_CONTEXT, asyncio.gather, per-probe transports), the FastAPI
// routes in service.py, the config loading/validation (services/gateway/config.py
// is internal/configlogic — the sole owner of `ready_timeout_ms <= 500`), and
// the caller's clock (time.monotonic / datetime.now are injected as float
// seconds / an ISO string). Probe results enter as values, so this package
// performs no I/O and never touches a socket.
//
// Byte-exact projections: ready_payload/status_payload/checks are returned as
// ordered runevents.Obj values, mirroring the Python dict insertion order that
// JSONResponse serializes. The payloads are the frozen /health/ready and
// /api/v1/status response bodies.
//
// Known divergences (documented, not silently "fixed"):
//   - Check carries its status as a value, so Python's KeyError on a
//     malformed check dict (a checks entry without "status") is not
//     representable; _probe only ever builds the two shapes mirrored here.
//   - latency_ms rounding uses the exact decimal value of the float with
//     half-to-even ties (strconv 'f' precision 2, correctly rounded), which is
//     what CPython round(x, 2) computes for every finite double; the sweep pin
//     in the tests covers 200 seeded deltas including exact ties and negatives.
//   - UTCTimestamp always renders four year digits (Go's time layout);
//     CPython delegates %Y to the platform strftime, which is also four digits
//     on the pinned win32/glibc hosts but is not a language guarantee.
//   - the synthetic config check carries latency_ms 0.0 as a float (Python
//     writes 0.0 so the JSON is "0.0", not "0").
package gatewayhealth

import (
	"fmt"
	"strconv"
	"time"

	"atlas/internal/configlogic"
	"atlas/internal/runevents"
)

// Frozen health.py constants.
const (
	// LegacyUpstreamName is the upstreams() key identifying the M1 monolith
	// (ATLAS_GATEWAY_LEGACY_URL); only it gets the /status fallback.
	LegacyUpstreamName = "legacy"

	// ReadyBudgetMaxMS is the contract bound on ready_timeout_ms ("dependency
	// checks <= 500ms"). configlogic.Validate enforces it; this constant is the
	// documented rule this owner's budget arithmetic assumes.
	ReadyBudgetMaxMS int64 = 500

	// LegacyFallbackMinRemainingSec is the strict `remaining > 0.01` gate before
	// the legacy /status fallback is attempted.
	LegacyFallbackMinRemainingSec = 0.01

	// ConfigCheckName is the synthetic checks key used when the gateway config
	// itself is invalid.
	ConfigCheckName = "config"

	// ConfigCheckError is the synthetic config check's error text.
	ConfigCheckError = "invalid gateway configuration"
)

// Check status values (health.py _probe / ready_payload) and ready_payload's
// three aggregate statuses.
const (
	StatusOK       = "ok"
	StatusError    = "error"
	StatusNotReady = "not_ready"
	StatusDegraded = "degraded"
)

// Check is one upstream probe result, mirroring the dict _probe returns:
// {"status": ..., "latency_ms": ...} plus "error" only on an error check.
type Check struct {
	// Status is StatusOK or StatusError.
	Status string
	// LatencyMS is the already-rounded probe latency in milliseconds.
	LatencyMS float64
	// Error is the "error" text ("HTTP 404", "ConnectError", ...) for StatusError.
	Error string
}

// Obj renders the check as an ordered Python dict: status, latency_ms, [error].
func (c Check) Obj() runevents.Obj {
	out := runevents.Obj{
		{Key: "status", Value: c.Status},
		{Key: "latency_ms", Value: c.LatencyMS},
	}
	if c.Status == StatusError {
		out = append(out, runevents.Field{Key: "error", Value: c.Error})
	}
	return out
}

// NamedCheck pairs an upstream name with its check (dict insertion order).
type NamedCheck struct {
	Name  string
	Check Check
}

// Checks is the ordered checks mapping (Python dict[str, dict]) exactly as
// ready_payload/status_payload iterate it.
type Checks []NamedCheck

// Status returns check["status"] for name. ok=false is Python's KeyError.
func (c Checks) Status(name string) (string, bool) {
	for _, named := range c {
		if named.Name == name {
			return named.Check.Status, true
		}
	}
	return "", false
}

// Obj renders the mapping in insertion order.
func (c Checks) Obj() runevents.Obj {
	out := make(runevents.Obj, len(c))
	for index, named := range c {
		out[index] = runevents.Field{Key: named.Name, Value: named.Check.Obj()}
	}
	return out
}

// UpstreamStatuses mirrors status_payload's {name: check["status"]} projection.
func (c Checks) UpstreamStatuses() runevents.Obj {
	out := make(runevents.Obj, len(c))
	for index, named := range c {
		out[index] = runevents.Field{Key: named.Name, Value: named.Check.Status}
	}
	return out
}

// Statuses lists the check statuses in order (checks.values()).
func (c Checks) Statuses() []string {
	out := make([]string, len(c))
	for index, named := range c {
		out[index] = named.Check.Status
	}
	return out
}

// Aggregate mirrors `dict(results)`: later duplicates replace the VALUE but keep
// the FIRST position (CPython dict semantics). check_upstreams cannot produce
// duplicates (upstreams() keys are unique) but the expression is pinned anyway.
func Aggregate(results []NamedCheck) Checks {
	out := make(Checks, 0, len(results))
	position := make(map[string]int, len(results))
	for _, result := range results {
		if at, seen := position[result.Name]; seen {
			out[at].Check = result.Check
			continue
		}
		position[result.Name] = len(out)
		out = append(out, result)
	}
	return out
}

// RoundLatencyMS mirrors round(value, 2) for finite doubles: the exact decimal
// value of the float rounded to two digits with half-to-even ties (CPython's
// correctly-rounded round). NaN/±Inf pass through like Python.
func RoundLatencyMS(value float64) float64 {
	text := strconv.FormatFloat(value, 'f', 2, 64)
	rounded, err := strconv.ParseFloat(text, 64)
	if err != nil { // "NaN", "+Inf", "-Inf" round-trip through ParseFloat as well
		return value
	}
	return rounded
}

// ProbeLatencyMS mirrors `round((time.monotonic() - started) * 1000, 2)`.
func ProbeLatencyMS(started, now float64) float64 {
	return RoundLatencyMS((now - started) * 1000)
}

// UpstreamCheck mirrors the tail of _probe: `errorName` is
// type(exc).__name__ for a raised probe ("" means the probe returned a
// response), otherwise statusCode == 200 is ok and every other status is
// "HTTP {status}".
func UpstreamCheck(statusCode int, errorName string, latencyMS float64) Check {
	if errorName != "" {
		return Check{Status: StatusError, LatencyMS: latencyMS, Error: errorName}
	}
	if statusCode == 200 {
		return Check{Status: StatusOK, LatencyMS: latencyMS}
	}
	return Check{Status: StatusError, LatencyMS: latencyMS, Error: fmt.Sprintf("HTTP %d", statusCode)}
}

// ProbeObservation is the pure whole-probe projection: latency from the injected
// monotonic readings plus UpstreamCheck.
func ProbeObservation(started, now float64, statusCode int, errorName string) Check {
	return UpstreamCheck(statusCode, errorName, ProbeLatencyMS(started, now))
}

// UpstreamTimeoutSeconds mirrors `config.ready_timeout_ms / 1000.0`: the
// per-upstream budget handed to every probe (ready_timeout_ms <= 500 is
// enforced by configlogic.Validate).
func UpstreamTimeoutSeconds(readyTimeoutMS int64) float64 {
	return float64(readyTimeoutMS) / 1000.0
}

// ProbeDeadline mirrors `deadline = started + timeout_sec`.
func ProbeDeadline(started, timeoutSec float64) float64 { return started + timeoutSec }

// LegacyFallbackDecision mirrors the guard inside _probe:
//
//	if response.status_code == 404 and name == LEGACY_UPSTREAM_NAME:
//	    remaining = deadline - time.monotonic()
//	    if remaining > 0.01: <probe /status within the same budget>
//
// remainingSec is `deadline - now` measured at the fallback point.
func LegacyFallbackDecision(name string, statusCode int, remainingSec float64) bool {
	return statusCode == 404 && name == LegacyUpstreamName && remainingSec > LegacyFallbackMinRemainingSec
}

// Target is one upstream probe target (name -> base URL).
type Target struct {
	Name string
	URL  string
}

// Plan mirrors check_upstreams' head:
//
//	upstreams = config.upstreams()
//	if not upstreams: return {}
//
// The returned targets are in config.upstreams() order (legacy, run, model,
// tools, memory, artifacts minus the deliberately excluded skills/voice), which
// is the probe order and therefore the checks insertion order. An empty slice
// means no probe runs at all: Python returns {} BEFORE reading ready_timeout_ms,
// so an empty plan has no budget.
func Plan(config configlogic.Config) []Target {
	upstreams := config.Upstreams()
	out := make([]Target, 0, len(upstreams))
	for _, field := range upstreams {
		url, ok := field.Value.(string)
		if !ok { // configlogic only ever stores strings here
			continue
		}
		out = append(out, Target{Name: field.Key, URL: url})
	}
	return out
}

// ReadyStatus mirrors ready_payload's status chain:
//
//	if config_error:                       not_ready
//	elif checks and all(not ok):           not_ready
//	elif any(not ok):                      degraded
//	else:                                  ok
//
// An empty checks mapping is NOT not_ready (the `checks and ...` guard) and has
// no non-ok entry, so it is "ok". configError is Python's config_error:
// "" is None/empty (falsy).
func ReadyStatus(checks Checks, configError string) string {
	if configError != "" {
		return StatusNotReady
	}
	if len(checks) > 0 {
		allNotOK := true
		for _, named := range checks {
			if named.Check.Status == StatusOK {
				allNotOK = false
				break
			}
		}
		if allNotOK {
			return StatusNotReady
		}
	}
	for _, named := range checks {
		if named.Check.Status != StatusOK {
			return StatusDegraded
		}
	}
	return StatusOK
}

// ReadyChecks mirrors ready_payload's checks replacement: a truthy config_error
// DISCARDS the probed checks and substitutes the synthetic config check
// (latency_ms 0.0, error "invalid gateway configuration"); otherwise the input
// mapping is returned unchanged (Python returns the same object).
func ReadyChecks(checks Checks, configError string) Checks {
	if configError == "" {
		return checks
	}
	return Checks{{
		Name: ConfigCheckName,
		Check: Check{
			Status: StatusError, LatencyMS: 0, Error: ConfigCheckError,
		},
	}}
}

// ReadyPayload mirrors ready_payload's six-key ordered envelope. The Python
// function takes a `config` argument but never reads it (the service identity is
// module-level), so this port omits it bug-for-bug. timeISO is utc_now_iso().
func ReadyPayload(checks Checks, configError, timeISO string) runevents.Obj {
	return runevents.Obj{
		{Key: "status", Value: ReadyStatus(checks, configError)},
		{Key: "service", Value: configlogic.ServiceName},
		{Key: "version", Value: configlogic.ServiceVersion},
		{Key: "schema_version", Value: configlogic.SchemaVersion},
		{Key: "time", Value: timeISO},
		{Key: "checks", Value: ReadyChecks(checks, configError).Obj()},
	}
}

// StatusPayload mirrors status_payload's authenticated capability projection:
//
//	degraded = any(check["status"] != "ok" for check in checks.values())
//
// with the frozen key order status, service, version, schema_version, time,
// replay_window_seconds, replay_capacity, feature_flags, upstreams. An empty
// checks mapping is "ok" with an empty upstreams object. feature_flags is a copy
// of the config's ordered flag mapping (dict(config.feature_flags)).
func StatusPayload(config configlogic.Config, checks Checks, timeISO string) runevents.Obj {
	status := StatusOK
	for _, named := range checks {
		if named.Check.Status != StatusOK {
			status = StatusDegraded
			break
		}
	}
	return runevents.Obj{
		{Key: "status", Value: status},
		{Key: "service", Value: configlogic.ServiceName},
		{Key: "version", Value: configlogic.ServiceVersion},
		{Key: "schema_version", Value: configlogic.SchemaVersion},
		{Key: "time", Value: timeISO},
		{Key: "replay_window_seconds", Value: config.ReplayWindowSeconds},
		{Key: "replay_capacity", Value: config.ReplayCapacity},
		{Key: "feature_flags", Value: featureFlagsObj(config.FeatureFlags)},
		{Key: "upstreams", Value: checks.UpstreamStatuses()},
	}
}

// ReadyHTTPStatus mirrors service.py's ready route: 503 when the payload status
// is not_ready, otherwise 200 (a degraded ready still answers 200).
func ReadyHTTPStatus(status string) int {
	if status == StatusNotReady {
		return 503
	}
	return 200
}

// UTCTimestamp mirrors utc_now_iso():
// datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") — UTC, second
// resolution, no fractional part, explicit Z.
func UTCTimestamp(now time.Time) string {
	return now.UTC().Format("2006-01-02T15:04:05") + "Z"
}

// featureFlagsObj renders the ordered flag mapping as an Obj.
func featureFlagsObj(flags configlogic.FeatureFlags) runevents.Obj {
	values := flags.All()
	out := make(runevents.Obj, len(values))
	for index, field := range values {
		out[index] = runevents.Field{Key: field.Key, Value: field.Value}
	}
	return out
}

// EncodeChecks renders the checks mapping compactly (the response body fragment).
func EncodeChecks(checks Checks) (string, error) {
	return runevents.EncodeJSON(checks.Obj())
}

// EncodeReadyPayload renders the /health/ready body byte-exactly.
func EncodeReadyPayload(checks Checks, configError, timeISO string) (string, error) {
	return runevents.EncodeJSON(ReadyPayload(checks, configError, timeISO))
}

// EncodeStatusPayload renders the /api/v1/status body byte-exactly.
func EncodeStatusPayload(config configlogic.Config, checks Checks, timeISO string) (string, error) {
	return runevents.EncodeJSON(StatusPayload(config, checks, timeISO))
}
