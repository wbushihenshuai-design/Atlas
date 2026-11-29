// Package memorylogic is the Go port of the pure memory search/ranking logic in
// services/memory/models.py (normalize_text: strip/length checks + NFC),
// services/memory/repository.py (SqliteBlobVectorIndex.search exact cosine over
// float32 vectors, and the pure rank→score transform of keyword_scores) and
// services/memory/service.py (hybrid weight validation, semantic_min_score
// gating, hybrid fusion and (-score, memory_id) hit ordering).
//
// Only the math is ported. SQLite FTS5 bm25 matching, embedding adapters, ACL,
// expiry filtering, profile registry and persistence stay with the caller:
// KeywordScores receives the caller's FTS ranks, CosineSearch receives the
// caller's float32 vectors (as []float64, converted like np.asarray(dtype=
// float32)), and SearchScores composes them exactly like MemoryService.search.
//
// Precision contract mirrored from CPython 3.12 + NumPy 2.5.1 (NEP 50):
// vectors are stored/converted as float32; np.linalg.norm and np.dot produce
// float32; float(np.dot(q,v) / (query_norm*norm)) divides in FLOAT32 (the
// float64 norm product is weakly promoted down), then widens to float64.
// Go reproduces the dtype pipeline: per-element products/squares rounded to
// float32 (matching numpy's elementwise precision, including underflow to 0
// for |components| < ~1e-22), accumulated in float64 (deterministic,
// host-independent), norm/dot rounded back to float32, float32 division.
//
// Known divergences (documented, not silently "fixed"):
//   - Accumulation order: CPython's np.dot uses OpenBLAS sdot (FMA + SIMD
//     multi-accumulator float32, DYNAMIC_ARCH host-specific kernels) and
//     np.linalg.norm uses numpy's SIMD pairwise float32 sum. Neither is
//     portably bit-reproducible. Go's float64 accumulation over float32-rounded
//     products agrees BIT-EXACTLY whenever every intermediate is exact in
//     float32 (integer/dyadic fixtures — pinned), and within float32
//     accumulation noise otherwise (realistic fixtures pinned with a measured
//     tolerance). Rankings of well-separated scores agree; near-ties can flip.
//   - NaN scores (float32 overflow to Inf/Inf) sort arbitrarily in BOTH
//     runtimes; not pinned.
//   - normalize_text's isinstance(text, str) branch has no Go analogue (typed
//     string); the ValueError messages are mirrored exactly. NFC tables are
//     generated from the same CPython unicodedata 15.0.0 (gen_norm_tables.py).
//   - Python str.strip()/re \s treat U+001C..U+001F as whitespace; Go's
//     unicode.IsSpace does not — pythonStrip adds them (same as schedulerlogic).
//   - limit slicing mirrors Python scored[:limit] including negative limits.
package memorylogic

import (
	"fmt"
	"math"
	"sort"
	"strings"
	"unicode"
	"unicode/utf8"
)

// Constructor defaults mirrored from MemoryService.__init__.
const (
	DefaultKeywordWeight    = 0.4
	DefaultSemanticWeight   = 0.6
	DefaultSemanticMinScore = 0.12
)

// Error mirrors services/memory/errors.py MemoryError (contract envelope).
// The pure port only raises StorageFailure (dimension mismatch); the other
// owner failures are bare ValueErrors mirrored as plain errors.
type Error struct {
	StatusCode int
	Code       string
	Message    string
	Retryable  bool
	Details    map[string]any
}

func (e *Error) Error() string { return e.Message }

func newError(status int, code, message string, retryable bool, details map[string]any) *Error {
	return &Error{StatusCode: status, Code: code, Message: message, Retryable: retryable, Details: details}
}

// pythonStrip mirrors str.strip(): Unicode whitespace PLUS U+001C..U+001F.
func pythonStrip(s string) string {
	return strings.TrimFunc(s, func(r rune) bool {
		return unicode.IsSpace(r) || (r >= 0x1c && r <= 0x1f)
	})
}

// NormalizeText mirrors models.normalize_text: non-empty after strip, at most
// 32768 CHARACTERS (code points, not bytes), then unicodedata.normalize("NFC").
// The length check applies to the ORIGINAL text, before normalization.
func NormalizeText(text string) (string, error) {
	if pythonStrip(text) == "" {
		return "", fmt.Errorf("text must be a non-empty string")
	}
	if utf8.RuneCountInString(text) > 32768 {
		return "", fmt.Errorf("text exceeds 32768 characters")
	}
	return nfc(text), nil
}

// nfc applies canonical decomposition, canonical ordering, canonical composition.
func nfc(input string) string {
	var buf []rune
	for _, r := range input {
		buf = appendDecomp(buf, r)
	}
	canonicalOrder(buf)
	return string(compose(buf))
}

func appendDecomp(buf []rune, r rune) []rune {
	if r >= 0xAC00 && r <= 0xD7A3 { // Hangul syllable: algorithmic L+V(+T)
		s := r - 0xAC00
		buf = append(buf, 0x1100+s/588, 0x1161+(s%588)/28)
		if t := s % 28; t != 0 {
			buf = append(buf, 0x11A7+t)
		}
		return buf
	}
	if d, ok := canonDecomp[r]; ok {
		return append(buf, d...)
	}
	return append(buf, r)
}

// canonicalOrder stable-sorts each run of non-zero combining classes ascending;
// ccc==0 runes act as barriers (UAX #15 canonical ordering).
func canonicalOrder(buf []rune) {
	for i := 0; i < len(buf); {
		if combiningClass[buf[i]] == 0 {
			i++
			continue
		}
		j := i
		for j < len(buf) && combiningClass[buf[j]] != 0 {
			j++
		}
		run := buf[i:j]
		sort.SliceStable(run, func(a, b int) bool { return combiningClass[run[a]] < combiningClass[run[b]] })
		i = j
	}
}

// compose applies canonical composition with the UAX #15 blocking rule: a
// character is blocked from the last starter when a character between them has
// ccc >= its own (after ordering, the immediately preceding one suffices).
func compose(buf []rune) []rune {
	out := make([]rune, 0, len(buf))
	starter := -1
	for _, r := range buf {
		if starter >= 0 {
			blocked := len(out) > starter+1 && combiningClass[out[len(out)-1]] >= combiningClass[r]
			if !blocked {
				if c, ok := composePair[[2]rune{out[starter], r}]; ok {
					out[starter] = c
					continue
				}
				if c := hangulCompose(out[starter], r); c != 0 {
					out[starter] = c
					continue
				}
			}
		}
		out = append(out, r)
		if combiningClass[r] == 0 {
			starter = len(out) - 1
		}
	}
	return out
}

func hangulCompose(a, b rune) rune {
	if a >= 0x1100 && a <= 0x1112 && b >= 0x1161 && b <= 0x1175 {
		return 0xAC00 + (a-0x1100)*588 + (b-0x1161)*28
	}
	if a >= 0xAC00 && a <= 0xD7A3 && (a-0xAC00)%28 == 0 && b >= 0x11A8 && b <= 0x11C2 {
		return a + (b - 0x11A7)
	}
	return 0
}

// ValidateWeights mirrors MemoryService.__init__: both weights positive and
// summing to 1 within 1e-9. NaN passes in Python (every comparison is false)
// and is mirrored, not "fixed".
func ValidateWeights(keywordWeight, semanticWeight float64) error {
	if keywordWeight <= 0 || semanticWeight <= 0 || math.Abs(keywordWeight+semanticWeight-1.0) > 1e-9 {
		return fmt.Errorf("hybrid weights must be positive and sum to 1")
	}
	return nil
}

// VectorRow is one stored embedding (memory_embeddings row). Vector holds the
// float32 BLOB values widened to float64; CosineSearch converts back exactly.
type VectorRow struct {
	MemoryID string
	Vector   []float64
}

// Scored is a (memory_id, cosine) pair from the vector index.
type Scored struct {
	MemoryID string
	Score    float64
}

func toFloat32(v []float64) []float32 {
	out := make([]float32, len(v))
	for i, x := range v {
		out[i] = float32(x) // round-to-nearest-even, like np.asarray(dtype=float32)
	}
	return out
}

func finite32(v []float32) bool {
	for _, x := range v {
		if math.IsNaN(float64(x)) || math.IsInf(float64(x), 0) {
			return false
		}
	}
	return true
}

// norm32 mirrors float(np.linalg.norm(x)): squares rounded to float32
// elementwise (underflow/overflow included), summed, sqrt, float32 result.
// The float64 sum is the deterministic stand-in for numpy's SIMD pairwise sum.
func norm32(v []float32) float32 {
	var sum float64
	for _, x := range v {
		sum += float64(float32(float64(x) * float64(x)))
	}
	return float32(math.Sqrt(sum))
}

// dot32 mirrors np.dot(q, v) float32 output: float32-rounded products (no FMA),
// float64 accumulation, float32 result. OpenBLAS accumulation order is
// host-specific and cannot be bit-matched portably (see package doc).
func dot32(q, v []float32) float32 {
	var sum float64
	for i := range q {
		sum += float64(float32(float64(q[i]) * float64(v[i])))
	}
	return float32(sum)
}

// CosineSearch mirrors SqliteBlobVectorIndex.search: finite float32 query,
// empty candidates or zero query norm → [], candidate filter, dimension
// mismatch → StorageFailure, zero-norm rows skipped, score = dot/(|q||v|) with
// the NEP 50 float32 division, stable sort by (-score, memory_id), [:limit].
// Rows are iterated in caller order (Python: SQL rowid order).
func CosineSearch(query []float64, rows []VectorRow, candidateIDs map[string]bool, limit int) ([]Scored, error) {
	q := toFloat32(query)
	if !finite32(q) {
		return nil, fmt.Errorf("a finite one-dimensional query embedding is required")
	}
	queryNorm := float64(norm32(q))
	if len(candidateIDs) == 0 || queryNorm == 0 {
		return []Scored{}, nil
	}
	scored := []Scored{}
	for _, row := range rows {
		if !candidateIDs[row.MemoryID] {
			continue
		}
		v := toFloat32(row.Vector)
		if len(v) != len(q) {
			return nil, newError(500, "STORAGE_FAILURE",
				"embedding dimensions do not match the immutable profile", true, nil)
		}
		norm := float64(norm32(v))
		if norm == 0 {
			continue
		}
		score := float64(dot32(q, v) / float32(queryNorm*norm))
		scored = append(scored, Scored{MemoryID: row.MemoryID, Score: score})
	}
	sort.SliceStable(scored, func(i, j int) bool {
		if scored[i].Score != scored[j].Score {
			return scored[i].Score > scored[j].Score
		}
		return scored[i].MemoryID < scored[j].MemoryID
	})
	return scored[:pySliceEnd(len(scored), limit)], nil
}

// pySliceEnd mirrors Python s[:limit] (negative limits count from the end).
func pySliceEnd(n, limit int) int {
	if limit < 0 {
		limit += n
	}
	if limit < 0 {
		return 0
	}
	if limit > n {
		return n
	}
	return limit
}

// KeywordScores mirrors the pure half of repository.keyword_scores: the FTS5
// bm25 MATCH itself stays with the caller (ranks are its output, negative,
// more negative = better). Queries shorter than 3 stripped characters or empty
// candidates → {}; ranks are filtered to candidates; best = min rank;
// score = 1/(1 + rank - best).
func KeywordScores(query string, ranks map[string]float64, candidateIDs map[string]bool) map[string]float64 {
	stripped := pythonStrip(query)
	if utf8.RuneCountInString(stripped) < 3 || len(candidateIDs) == 0 {
		return map[string]float64{}
	}
	filtered := map[string]float64{}
	for id, rank := range ranks {
		if candidateIDs[id] {
			filtered[id] = rank
		}
	}
	if len(filtered) == 0 {
		return map[string]float64{}
	}
	best := math.Inf(1)
	for _, rank := range filtered {
		if rank < best {
			best = rank
		}
	}
	out := map[string]float64{}
	for id, rank := range filtered {
		out[id] = 1.0 / (1.0 + rank - best)
	}
	return out
}

// GateSemantic mirrors service.search's semantic dict comprehension:
// score >= semantic_min_score keeps the match; duplicate ids keep the LAST
// occurrence (dict assignment order), NaN never passes.
func GateSemantic(matches []Scored, minScore float64) map[string]float64 {
	out := map[string]float64{}
	for _, m := range matches {
		if m.Score >= minScore {
			out[m.MemoryID] = m.Score
		}
	}
	return out
}

// HybridScores mirrors service.search's fusion over keyword.keys() | semantic.keys():
// keyword_weight*keyword.get(id,0) + semantic_weight*max(0, semantic.get(id,0)).
// max(0,x) is Python's (NaN → 0), not math.Max.
func HybridScores(keyword, semantic map[string]float64, keywordWeight, semanticWeight float64) map[string]float64 {
	union := map[string]bool{}
	for id := range keyword {
		union[id] = true
	}
	for id := range semantic {
		union[id] = true
	}
	out := map[string]float64{}
	for id := range union {
		sem := semantic[id]
		if !(sem > 0) { // Python max(0.0, sem): NaN and negatives clamp to 0
			sem = 0
		}
		out[id] = keywordWeight*keyword[id] + semanticWeight*sem
	}
	return out
}

// RankHits mirrors sorted(scores, key=lambda id: (-scores[id], id))[:limit].
// String ties break by code point order (Go UTF-8 byte order is identical).
func RankHits(scores map[string]float64, limit int) []string {
	ids := make([]string, 0, len(scores))
	for id := range scores {
		ids = append(ids, id)
	}
	sort.SliceStable(ids, func(i, j int) bool {
		if scores[ids[i]] != scores[ids[j]] {
			return scores[ids[i]] > scores[ids[j]]
		}
		return ids[i] < ids[j]
	})
	return ids[:pySliceEnd(len(ids), limit)]
}

// SearchScores mirrors the scoring half of MemoryService.search given the
// caller's FTS ranks (keywordRanks) and cosine matches (semanticMatches, e.g.
// CosineSearch output with limit=len(candidateIDs)). Mode/limit/profile checks
// are MemoryQuery/repository binding concerns validated upstream; like the
// Python else-branch, any mode other than keyword/semantic fuses as hybrid.
// Returns the ordered hit ids and their scores.
func SearchScores(mode, query string, keywordRanks map[string]float64, semanticMatches []Scored,
	candidateIDs map[string]bool, keywordWeight, semanticWeight, semanticMinScore float64, limit int) ([]string, map[string]float64) {
	keyword := map[string]float64{}
	semantic := map[string]float64{}
	if mode == "keyword" || mode == "hybrid" {
		keyword = KeywordScores(query, keywordRanks, candidateIDs)
	}
	if (mode == "semantic" || mode == "hybrid") && len(candidateIDs) > 0 {
		semantic = GateSemantic(semanticMatches, semanticMinScore)
	}
	var scores map[string]float64
	switch mode {
	case "keyword":
		scores = keyword
	case "semantic":
		scores = semantic
	default:
		scores = HybridScores(keyword, semantic, keywordWeight, semanticWeight)
	}
	return RankHits(scores, limit), scores
}
