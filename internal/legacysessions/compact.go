package legacysessions

import (
	"atlas/internal/runevents"
	"atlas/internal/runorchestration"
)

// This file ports the PURE half of the compaction aggregation:
// services/run/service.py RunService.compact (and the identical M1
// app.py maybe_compact), minus the model call and the store write.
//
// Python shape (comments from the owner's docstring: 按预算阈值触发，保留最近
// KEEP_RECENT 条原文):
//
//	msgs = store.history(sid, limit=500)
//	used = sum(estimate_tokens(m.get("content") or "") for m in msgs)
//	if used <= compact_at or len(msgs) <= keep_recent + 1:
//	    return {"compacted": False, "summary": None, "compact_at": compact_at}
//	_, ids = store.compactable(sid)
//	keep_ids = set(ids[-keep_recent:]) if keep_recent else set()
//	old = [m for m, mid in zip(msgs, ids) if mid not in keep_ids]
//	if not old:
//	    return {"compacted": False, "summary": None, "compact_at": compact_at}
//	previous = store.session_meta(sid).get("summary")
//	if previous:
//	    old = [{"role": "system", "content": PREFIX + previous}] + old
//	summary = await self._summarize(old, ctx)        # model seam, not ported
//	cutoff = max([mid for mid in ids if mid not in keep_ids], default=0)
//	store.set_summary(sid, summary, cutoff)          # store write, not ported
//	return {"compacted": True, "summary": summary, "compact_at": compact_at}

// CompactInput is the pure input of the aggregation: the exact values the
// Python owner reads from the store (each stays a caller-side SQL read).
type CompactInput struct {
	// History is store.history(sid, limit=500): the newest 500 messages after
	// the compacted_upto watermark, oldest→newest (OpenAI-style dicts).
	History []ChatMessage
	// CompactableIDs is store.compactable(sid)[1]: ALL message ids after the
	// watermark, oldest→newest, with no LIMIT.
	CompactableIDs []int64
	// CompactAt is config.compact_at (the derived token budget).
	CompactAt int
	// KeepRecent is config.keep_recent.
	KeepRecent int
	// PreviousSummary is store.session_meta(sid)["summary"]; nil and "" are
	// both falsy (no carry-forward message is prepended).
	PreviousSummary *string
}

// CompactPlan is the pure outcome of the aggregation.
type CompactPlan struct {
	// Compacted reports whether the summarizer would be called.
	Compacted bool
	// CompactAt echoes the configured budget (always present in the response).
	CompactAt int
	// Used is the summed estimate_tokens over History (gate input).
	Used int
	// HistoryCount is len(History) (gate input).
	HistoryCount int
	// KeepIDs is the set of ids whose原文 is preserved (sorted as in the store).
	KeepIDs []int64
	// ToSummarize is the exact message list handed to the summarizer
	// (the previous-summary system message first, when carried forward).
	ToSummarize []ChatMessage
	// Cutoff is the compacted_upto watermark to write with store.set_summary
	// (only meaningful when Compacted).
	Cutoff int64
	// IncludesPreviousSummary reports whether the carry-forward header was
	// prepended to ToSummarize.
	IncludesPreviousSummary bool
}

// HistoryTokens mirrors `sum(estimate_tokens(m.get("content") or "") for m in
// msgs)`: absent/None/empty content counts as "" (0 tokens). The estimator
// itself is reused from internal/runorchestration (execution.py estimate_tokens).
func HistoryTokens(history []ChatMessage) int {
	total := 0
	for _, message := range history {
		content, _ := message["content"].(string)
		total += runorchestration.EstimateTokens(content)
	}
	return total
}

// PlanCompaction mirrors RunService.compact's decision content:
//   - two gates, in the owner's order: token budget (`used <= compact_at`) and
//     size (`len(history) <= keep_recent + 1`);
//   - the kept-id window `ids[-keep_recent:]` (with Python's slice semantics for
//     keep_recent == 0 and negative values);
//   - the `old` list built by POSITIONAL zip(history, ids) — ids and history are
//     aligned only when the id list fits the 500-row history window (see the
//     documented >500 edge case);
//   - the previous-summary carry-forward message;
//   - the cutoff `max(ids not in keep_ids, default=0)`.
//
// It never calls the model and never writes; the caller performs _summarize and
// store.set_summary with the returned plan.
func PlanCompaction(in CompactInput) CompactPlan {
	plan := CompactPlan{CompactAt: in.CompactAt, HistoryCount: len(in.History)}
	plan.Used = HistoryTokens(in.History)
	if plan.Used <= in.CompactAt || len(in.History) <= in.KeepRecent+1 {
		return plan
	}
	keep := keepIDs(in.CompactableIDs, in.KeepRecent)
	plan.KeepIDs = keep
	keepSet := make(map[int64]struct{}, len(keep))
	for _, id := range keep {
		keepSet[id] = struct{}{}
	}

	paired := len(in.History)
	if len(in.CompactableIDs) < paired {
		paired = len(in.CompactableIDs)
	}
	var old []ChatMessage
	for index := 0; index < paired; index++ {
		if _, kept := keepSet[in.CompactableIDs[index]]; kept {
			continue
		}
		old = append(old, in.History[index])
	}
	if len(old) == 0 {
		// Defensive: unreachable while compactable_ids ⊇ history (both select
		// id>upto and ids is unbounded), but the owner guards it and so do we.
		return plan
	}

	var cutoff int64
	hasCutoff := false
	for _, id := range in.CompactableIDs {
		if _, kept := keepSet[id]; kept {
			continue
		}
		if !hasCutoff || id > cutoff {
			cutoff = id
			hasCutoff = true
		}
	}

	if in.PreviousSummary != nil && *in.PreviousSummary != "" {
		carried := make([]ChatMessage, 0, len(old)+1)
		carried = append(carried, ChatMessage{
			"role":    "system",
			"content": PreviousSummaryPrefix + *in.PreviousSummary,
		})
		carried = append(carried, old...)
		old = carried
		plan.IncludesPreviousSummary = true
	}

	plan.Compacted = true
	plan.ToSummarize = old
	plan.Cutoff = cutoff // Python's default=0 when nothing is left
	return plan
}

// CompactResponse mirrors the frozen POST /api/compact body
// {"compacted","summary","compact_at"} in the owner's dict order. When the plan
// is not compacted the summary is always null (the Python early returns never
// carry one), so the caller-supplied summary is ignored in that case.
func CompactResponse(plan CompactPlan, summary string) runevents.Obj {
	var summaryValue any
	if plan.Compacted {
		summaryValue = summary
	}
	return runevents.Obj{
		{Key: "compacted", Value: plan.Compacted},
		{Key: "summary", Value: summaryValue},
		{Key: "compact_at", Value: plan.CompactAt},
	}
}

// EncodeCompactResponse renders the frozen response body.
func EncodeCompactResponse(plan CompactPlan, summary string) (string, error) {
	return runevents.EncodeJSON(CompactResponse(plan, summary))
}

// keepIDs mirrors `set(ids[-keep_recent:]) if keep_recent else set()`:
//   - keep == 0 → empty (the Python condition is falsy, so no slicing happens);
//   - keep > 0 → the last keep ids (`ids[-keep:]`, clamped at the front);
//   - keep < 0 → `ids[-keep:]` evaluates to `ids[k:]` with k = -keep, i.e. every
//     id except the OLDEST k (Python slice arithmetic, mirrored verbatim).
func keepIDs(ids []int64, keep int) []int64 {
	if keep == 0 {
		return nil
	}
	var start int
	if keep > 0 {
		start = len(ids) - keep
		if start < 0 {
			start = 0
		}
	} else {
		start = -keep
		if start > len(ids) {
			start = len(ids)
		}
	}
	out := make([]int64, len(ids)-start)
	copy(out, ids[start:])
	if len(out) == 0 {
		return nil
	}
	return out
}
