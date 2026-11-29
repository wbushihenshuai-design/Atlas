package legacysessions

import "atlas/internal/runevents"

// StoreCounts is the store.stats() projection the run repository reads
// (sessions/messages/memories counts from three COUNT(*) queries).
type StoreCounts struct {
	Sessions int64
	Messages int64
	Memories int64
}

// RepositoryStats mirrors RunRepository.stats():
//
//	counts = self.store.stats()
//	return {"sessions": counts["sessions"], "messages": counts["messages"]}
//
// The store's third `memories` count is DELIBERATELY dropped here: memories are
// owned by the memory service, and the run owner only reports the count that
// owner returns (never a run-side guess, contracts/README.md).
func RepositoryStats(counts StoreCounts) runevents.Obj {
	return runevents.Obj{
		{Key: "sessions", Value: counts.Sessions},
		{Key: "messages", Value: counts.Messages},
	}
}

// Stats mirrors RunService.stats()'s envelope:
//
//	counts = self.repository.stats()                       # {sessions,messages}
//	memories = await self.memory.count_memories(...)       # owner-reported
//	return {"sessions": ..., "messages": ..., "memories": ...}
//
// The memories value is a seam input: calling the memory owner stays with the
// caller (HTTP/ACL/timeout), this function only fixes the frozen key order.
func Stats(sessions, messages, memories int64) runevents.Obj {
	return runevents.Obj{
		{Key: "sessions", Value: sessions},
		{Key: "messages", Value: messages},
		{Key: "memories", Value: memories},
	}
}

// EncodeRepositoryStats renders the two-key repository projection.
func EncodeRepositoryStats(counts StoreCounts) (string, error) {
	return runevents.EncodeJSON(RepositoryStats(counts))
}

// EncodeStats renders the three-key stats envelope.
func EncodeStats(sessions, messages, memories int64) (string, error) {
	return runevents.EncodeJSON(Stats(sessions, messages, memories))
}
