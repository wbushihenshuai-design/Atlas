// Package legacysessions is the Go port of the frozen M1 legacy
// session/messages/compact/stats SHAPE PROJECTION and AGGREGATION:
//
//   - store.py (the monolith file the run owner imports read-only):
//     list_sessions (SELECT id,title,updated_at,summary IS NOT NULL AS
//     has_summary, compacted_upto ORDER BY updated_at DESC LIMIT ?) and the
//     legacy messages projection (SELECT id,role,content,created_at ORDER BY id,
//     no reasoning field is ever added) — ported as the pure row→DTO projection
//     plus the ordering/LIMIT semantics;
//   - store.py ensure_session's legacy sid format `s_<12 lowercase hex>` and the
//     run router's SESSION_ID_RE guard (`ses_<uuid>` | `s_<12hex>`, 400
//     VALIDATION_FAILED "session id must match ses_<uuid> or legacy s_<12hex>");
//   - services/run/repository.py stats(): the two-key {sessions,messages}
//     projection that deliberately drops the store's third `memories` count;
//   - services/run/service.py sessions()/messages() (the frozen delegation) and
//     stats() (the three-key {sessions,messages,memories} envelope whose
//     memories value is owner-reported, never a run-side guess);
//   - services/run/service.py compact(): the pure aggregation half — the 500-row
//     history window, the token/count gates, the `old` message list handed to
//     the summarizer, the previous-summary carry-forward, the compacted_upto
//     cutoff, and the frozen {compacted,summary,compact_at} response;
//   - services/gateway/legacy.py: _sessions_url (P01 opt-in run-v1 target
//     selection, base rstrip("/") and query passthrough) and the legacy route →
//     run internal-path table for the frozen quartet (sessions, messages,
//     compact, stats), including which routes legacy.py already switches to v1.
//
// Everything ported here is pure: rows in, DTOs/decisions out. I/O stays with
// the caller — the SQL SELECTs, sqlite3 connections, `store.set_summary`, the
// model summarization call, the memory owner's count HTTP call, FastAPI
// handlers/middleware and the gateway proxy all remain Python/caller-side.
//
// NOT duplicated (reused from already-ported sibling owners):
//   - token estimation: runorchestration.EstimateTokens (execution.py
//     estimate_tokens; identical CJK ranges and int(cjk+other/3.5)+1);
//   - ordered JSON + CPython float repr: runevents.Obj / runevents.EncodeJSON
//     (the frozen DTO objects are order-sensitive: dict(sqlite3.Row) keeps the
//     SELECT column order);
//   - run-side contract error envelope: runstate.Error (services/run/errors.py
//     RunError, 400 VALIDATION_FAILED);
//   - gateway-side contract error envelope: gatewaylogic.Error
//     (services/gateway/errors.py GatewayError, 503 UPSTREAM_UNAVAILABLE);
//   - run context/message assembly: internal/runsession (this package never
//     builds model context; compact only picks which stored messages are fed).
//
// Known divergences (documented, not silently "fixed"):
//   - ORDER BY updated_at DESC ties: SQLite's sorter order for equal keys is not
//     part of the SQL contract. The probe observed insertion (rowid) order and
//     the Go helper mirrors it with a STABLE descending sort; a future SQLite
//     version is free to differ.
//   - `has_summary` is SQLite's `summary IS NOT NULL`, so an EMPTY summary still
//     reports 1 (pinned). It is not Python truthiness.
//   - `compacted_upto` NULL stays NULL (JSON null) in the DTO: the SQL `id>upto`
//     filter's `or 0` coercion belongs to the query/caller, not this projection.
//   - Row ids are int64 (SQLite rowids); CPython ints are unbounded.
//   - History `content` values that are truthy non-strings would raise TypeError
//     in estimate_tokens (`.findall` on a non-str); Go counts them as "" (the
//     messages.content column is TEXT NOT NULL, so this is out of contract).
//   - Map-shaped chat messages have no insertion order in Go; the pinned DTO
//     wire shapes avoid maps (Obj carries order) and `ToSummarize` is a
//     pass-through of the caller's messages, so no wire ordering is invented.
//
// Documented edge cases (each pinned by the cross-language probe):
//   - compactable ids (unbounded query) can exceed the 500-row history window:
//     the positional zip then pairs the OLDEST ids with the NEWEST messages, so
//     keep_recent does not protect the newest messages and the cutoff lands
//     behind the newest id — the newest messages stay in history even though
//     their content was summarized. Mirrored verbatim, not "fixed".
//   - keep_recent == 0 disables retention entirely (falsy in Python).
//   - keep_recent < 0 follows Python slice arithmetic (`ids[-keep:] == ids[k:]`),
//     so only the OLDEST k messages are summarized.
//   - `if not old` is unreachable while compactable ids ⊇ history; the guard is
//     still mirrored (and unit-tested with a contract-violating input).
//   - a missing session row yields history [] → used 0 → the token gate keeps it
//     uncompacted and nothing is written.
//   - the DTO keeps title NULL and compacted_upto NULL as JSON null, while an
//     EMPTY summary still reports has_summary 1 (`summary IS NOT NULL`).
package legacysessions

import (
	"regexp"
	"sort"
	"strings"

	"atlas/internal/gatewaylogic"
	"atlas/internal/runevents"
	"atlas/internal/runstate"
)

// Contract constants mirrored from the Python owners.
const (
	// SessionsLimit is store.list_sessions's default argument (the frozen
	// GET /api/sessions list length).
	SessionsLimit = 50
	// DefaultSessionTitle is store.ensure_session's default title.
	DefaultSessionTitle = "新会话"
	// CompactHistoryLimit is service.compact's history window
	// (store.history(sid, limit=500)).
	CompactHistoryLimit = 500
	// LegacySIDPrefix prefixes the legacy session id shape.
	LegacySIDPrefix = "s_"
	// LegacySIDHexLen is the hex-digit count of a legacy session id
	// (uuid.uuid4().hex[:12]).
	LegacySIDHexLen = 12
	// SessionIDMessage is the exact 400 message of the run router's session-id
	// guard (router.py session_messages / session_compact).
	SessionIDMessage = "session id must match ses_<uuid> or legacy s_<12hex>"
	// RunUpstreamMessage is the exact 503 message of require_upstream for the
	// run owner (services/gateway/upstream.py).
	RunUpstreamMessage = "run upstream is not configured"
)

// PreviousSummaryPrefix is the system-message prefix carrying the previous
// compaction summary forward (app.py maybe_compact / service.py compact). The
// prefix plus the stored summary is the FIRST message fed to the summarizer, so
// a second compaction merges rather than overwrites the original goals.
const PreviousSummaryPrefix = "[上一轮摘要：其中的目标、约束、产物路径和未决问题必须保留并合并]\n"

// ChatMessage is one OpenAI-style chat message dict as store.history returns it
// (role/content plus optional tool_calls/tool_call_id/name). It is the same
// underlying type as runsession.Message (a map alias), so JSON-decoded dicts
// interoperate without conversion.
type ChatMessage = map[string]any

// SessionRow is one `sessions` store row as the legacy list query sees it
// (id,title,updated_at,summary,compacted_upto). Title/Summary/CompactedUpto are
// pointers because the columns are nullable; Summary is only used to derive
// HasSummary.
type SessionRow struct {
	ID            string
	Title         *string
	UpdatedAt     float64
	Summary       *string
	CompactedUpto *int64
}

// SessionDTO is the frozen GET /api/sessions array element
// (compatibility.md: id,title,updated_at,has_summary,compacted_upto — epoch
// seconds are NOT converted to RFC 3339 on the legacy face).
type SessionDTO struct {
	ID            string
	Title         *string
	UpdatedAt     float64
	HasSummary    int64 // int(summary is not None): 0 or 1
	CompactedUpto *int64
}

// MessageRow is one `messages` row as store.messages sees it. Only these four
// columns are selected: the legacy projection deliberately omits tool_calls,
// tool_call_id, name and the separately stored reasoning_content (v1 messages
// API only).
type MessageRow struct {
	ID        int64
	Role      string
	Content   string
	CreatedAt float64
}

// MessageDTO is the frozen GET /api/sessions/{sid}/messages array element
// (id,role,content,created_at; no reasoning_content is added).
type MessageDTO struct {
	ID        int64
	Role      string
	Content   string
	CreatedAt float64
}

// ToObj projects the session into the frozen DTO object, in SELECT-column order.
func (s SessionDTO) ToObj() runevents.Obj {
	var upto any
	if s.CompactedUpto != nil {
		upto = *s.CompactedUpto
	}
	var title any
	if s.Title != nil {
		title = *s.Title
	}
	return runevents.Obj{
		{Key: "id", Value: s.ID},
		{Key: "title", Value: title},
		{Key: "updated_at", Value: s.UpdatedAt},
		{Key: "has_summary", Value: s.HasSummary},
		{Key: "compacted_upto", Value: upto},
	}
}

// ToObj projects the message into the frozen DTO object, in SELECT-column order.
func (m MessageDTO) ToObj() runevents.Obj {
	return runevents.Obj{
		{Key: "id", Value: m.ID},
		{Key: "role", Value: m.Role},
		{Key: "content", Value: m.Content},
		{Key: "created_at", Value: m.CreatedAt},
	}
}

// ProjectSession mirrors dict(sqlite3.Row) for the legacy list row.
func ProjectSession(row SessionRow) SessionDTO {
	dto := SessionDTO{
		ID:            row.ID,
		Title:         row.Title,
		UpdatedAt:     row.UpdatedAt,
		CompactedUpto: row.CompactedUpto,
	}
	if row.Summary != nil {
		dto.HasSummary = 1
	}
	return dto
}

// SessionList mirrors store.list_sessions: `ORDER BY updated_at DESC LIMIT ?`
// projection. limit < 0 means "no limit" (SQLite LIMIT -1); limit == 0 returns
// an empty list. The sort is stable, mirroring the observed SQLite tie order
// (see the package divergence note).
func SessionList(rows []SessionRow, limit int) []SessionDTO {
	ordered := make([]SessionRow, len(rows))
	copy(ordered, rows)
	sort.SliceStable(ordered, func(i, j int) bool {
		return ordered[i].UpdatedAt > ordered[j].UpdatedAt
	})
	if limit >= 0 && len(ordered) > limit {
		ordered = ordered[:limit]
	}
	out := make([]SessionDTO, 0, len(ordered))
	for _, row := range ordered {
		out = append(out, ProjectSession(row))
	}
	return out
}

// MessageList mirrors store.messages: `ORDER BY id` (ascending) projection of
// the four legacy columns.
func MessageList(rows []MessageRow) []MessageDTO {
	ordered := make([]MessageRow, len(rows))
	copy(ordered, rows)
	sort.SliceStable(ordered, func(i, j int) bool { return ordered[i].ID < ordered[j].ID })
	out := make([]MessageDTO, 0, len(ordered))
	for _, row := range ordered {
		out = append(out, MessageDTO{ID: row.ID, Role: row.Role, Content: row.Content, CreatedAt: row.CreatedAt})
	}
	return out
}

// EncodeSessionList renders the frozen JSON array (json.dumps with
// ensure_ascii=False, separators=(",",":") key order preserved).
func EncodeSessionList(rows []SessionRow, limit int) (string, error) {
	dtos := SessionList(rows, limit)
	items := make([]any, len(dtos))
	for i, dto := range dtos {
		items[i] = dto.ToObj()
	}
	return runevents.EncodeJSON(items)
}

// EncodeMessageList renders the frozen JSON array.
func EncodeMessageList(rows []MessageRow) (string, error) {
	dtos := MessageList(rows)
	items := make([]any, len(dtos))
	for i, dto := range dtos {
		items[i] = dto.ToObj()
	}
	return runevents.EncodeJSON(items)
}

// sessionIDRe mirrors services/run/ids.py SESSION_ID_RE. Go's `$` (without the
// m flag) matches only end-of-text, exactly like re.fullmatch on the Python
// pattern, so a trailing newline or space is rejected.
var sessionIDRe = regexp.MustCompile(
	`^(?:ses_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|s_[0-9a-f]{12})$`)

// ValidateSessionID mirrors the run router's inline guard for the messages and
// compact routes: 400 VALIDATION_FAILED with the frozen message.
func ValidateSessionID(sid string) error {
	if sessionIDRe.MatchString(sid) {
		return nil
	}
	return &runstate.Error{StatusCode: 400, Code: "VALIDATION_FAILED", Message: SessionIDMessage}
}

// ValidSessionID reports whether sid matches SESSION_ID_RE (no error value).
func ValidSessionID(sid string) bool { return sessionIDRe.MatchString(sid) }

// NewLegacySID composes the legacy sid `s_<12 lowercase hex>` from the 12 hex
// digits of a uuid4 (store.ensure_session: f"s_{uuid.uuid4().hex[:12]}"). The
// Python owner does not re-validate the uuid hex, so neither does this helper;
// use ValidateSessionID for the frozen pattern check.
func NewLegacySID(hex12 string) string { return LegacySIDPrefix + hex12 }

// EnsureSessionID mirrors `sid = sid or store.ensure_session()`: a nil pointer or
// an empty string generates a fresh id, any other value is kept verbatim. The
// generator returns the full sid (callers compose NewLegacySID with a uuid4 hex
// source), because the Python owner mints it inside store.ensure_session.
func EnsureSessionID(sid *string, generate func() string) string {
	if sid != nil && *sid != "" {
		return *sid
	}
	return generate()
}

// SessionsURLConfig mirrors the two legacy.py inputs of _sessions_url: the run
// owner base URL and the P01 opt-in flag.
type SessionsURLConfig struct {
	RunURL     string
	SessionsV1 bool // config.legacy_sessions_v1
}

// InternalURL mirrors legacy.py _sessions_url: when the opt-in flag is off the
// run store is not consulted (enabled=false ≙ Python None, keeping the M1
// default); otherwise the run base URL is required (503 UPSTREAM_UNAVAILABLE
// "run upstream is not configured"), right-trimmed of "/", concatenated with
// internalPath and — only when non-empty — "?" + query. The query is forwarded
// VERBATIM (request.url.query), never re-encoded.
func (c SessionsURLConfig) InternalURL(internalPath, query string) (url string, enabled bool, err error) {
	if !c.SessionsV1 {
		return "", false, nil
	}
	if c.RunURL == "" {
		return "", true, &gatewaylogic.Error{
			StatusCode: 503,
			Code:       "UPSTREAM_UNAVAILABLE",
			Message:    RunUpstreamMessage,
			Retryable:  true,
		}
	}
	base := strings.TrimRight(c.RunURL, "/")
	target := base + internalPath
	if query != "" {
		target += "?" + query
	}
	return target, true, nil
}

// LegacyRoute is one route of the frozen M1 legacy quartet: the legacy surface
// path (the proxy's target on the M1 upstream) and the run owner's internal path
// that replaces it once the quartet is wired to v1. "{sid}" marks the path
// parameter, exactly like the FastAPI templates.
//
// SessionsV1 records whether legacy.py ALREADY switches this route to the run v1
// store today (only sessions and messages pass url=_sessions_url(...)); compact
// and stats still proxy the M1 upstream verbatim, so their internal paths are the
// documented wiring target, not current behavior.
type LegacyRoute struct {
	Name         string
	Method       string
	LegacyPath   string
	InternalPath string
	SessionsV1   bool
}

// LegacyRoutes returns the frozen quartet table in the order it is declared.
func LegacyRoutes() []LegacyRoute {
	return []LegacyRoute{
		{
			Name: "sessions", Method: "GET",
			LegacyPath: "/api/sessions", InternalPath: "/internal/v1/sessions",
			SessionsV1: true,
		},
		{
			Name: "session_messages", Method: "GET",
			LegacyPath:   "/api/sessions/{sid}/messages",
			InternalPath: "/internal/v1/sessions/{sid}/messages",
			SessionsV1:   true,
		},
		{
			Name: "compact", Method: "POST",
			LegacyPath: "/api/compact", InternalPath: "/internal/v1/sessions/{sid}/compact",
			SessionsV1: false,
		},
		{
			// The legacy status surface aggregates model/tools/ctx_window/... at
			// the M1 upstream; the run owner's stats face only carries the counts.
			Name: "stats", Method: "GET",
			LegacyPath: "/status", InternalPath: "/internal/v1/stats",
			SessionsV1: false,
		},
	}
}

// LegacyRouteByName looks a route up by its frozen name.
func LegacyRouteByName(name string) (LegacyRoute, bool) {
	for _, route := range LegacyRoutes() {
		if route.Name == name {
			return route, true
		}
	}
	return LegacyRoute{}, false
}

// LegacyTarget renders the M1 upstream path for the route (sid substitution
// without escaping, like the Python f-string) and appends the raw query when one
// is present (legacy.py _legacy_url).
func (r LegacyRoute) LegacyTarget(sid, query string) string {
	return withQuery(strings.ReplaceAll(r.LegacyPath, "{sid}", sid), query)
}

// InternalTarget renders the run owner's internal path for the route.
func (r LegacyRoute) InternalTarget(sid string) string {
	return strings.ReplaceAll(r.InternalPath, "{sid}", sid)
}

func withQuery(path, query string) string {
	if query == "" {
		return path
	}
	return path + "?" + query
}
