package legacysessions

// Stats aggregation pins. probe "repository_stats" / "store_stats" /
// "service_stats" come from the REAL RunRepository.stats(), store.Store.stats()
// and RunService.stats() (with an injected memory-client seam reporting 7).

import (
	"reflect"
	"strings"
	"testing"
)

func TestRepositoryStatsCrossLanguage(t *testing.T) {
	var pin struct {
		JSON string   `json:"json"`
		Keys []string `json:"keys"`
	}
	decodePin(t, "repository_stats", &pin)

	counts := StoreCounts{Sessions: 3, Messages: 5, Memories: 0}
	got, err := EncodeRepositoryStats(counts)
	if err != nil {
		t.Fatal(err)
	}
	if got != pin.JSON {
		t.Errorf("repository stats =\n%s\nPython-verified\n%s", got, pin.JSON)
	}
	if keys := RepositoryStats(counts).Keys(); !reflect.DeepEqual(keys, pin.Keys) {
		t.Errorf("repository stats keys = %v; Python-verified %v", keys, pin.Keys)
	}
	if strings.Contains(got, "memories") {
		t.Errorf("repository stats leaked the store's memories count: %s", got)
	}
}

func TestStoreStatsIsNarrowedCrossLanguage(t *testing.T) {
	// The store's own three-key projection (the input the repository narrows).
	var storePin struct {
		JSON string `json:"json"`
	}
	decodePin(t, "store_stats", &storePin)
	if storePin.JSON != `{"sessions":3,"messages":5,"memories":0}` {
		t.Fatalf("pin sanity: store stats = %s", storePin.JSON)
	}
	// Even when the store reports a non-zero memories count the run owner never
	// forwards it: memories come from the memory owner's count_memories seam.
	got, err := EncodeRepositoryStats(StoreCounts{Sessions: 3, Messages: 5, Memories: 9})
	if err != nil {
		t.Fatal(err)
	}
	if got != `{"sessions":3,"messages":5}` {
		t.Errorf("repository stats with memories=9 = %s; Python-verified {\"sessions\":3,\"messages\":5}", got)
	}
}

func TestServiceStatsCrossLanguage(t *testing.T) {
	var pin struct {
		JSON string `json:"json"`
	}
	decodePin(t, "service_stats", &pin)

	got, err := EncodeStats(3, 5, 7)
	if err != nil {
		t.Fatal(err)
	}
	if got != pin.JSON {
		t.Errorf("stats envelope =\n%s\nPython-verified\n%s", got, pin.JSON)
	}
	if keys := Stats(3, 5, 7).Keys(); !reflect.DeepEqual(keys, []string{"sessions", "messages", "memories"}) {
		t.Errorf("stats key order = %v; Python-verified [sessions messages memories]", keys)
	}
}
