package runclients

// MemoryClient decisions (services/run/clients.py MemoryClient): the search
// passthrough path and the owner-reported memory count projection. Nothing here
// performs I/O.

// MemoryClient mirrors the pure configuration of clients.MemoryClient.
type MemoryClient struct {
	BaseURL string
}

// NewMemoryClient mirrors BaseClient.__init__'s `base_url.rstrip("/")`.
func NewMemoryClient(baseURL string) *MemoryClient {
	return &MemoryClient{BaseURL: NormalizeBaseURL(baseURL)}
}

// SearchURL mirrors `f"{self.base_url}/internal/v1/memories:search"`. The search
// body itself is a pure passthrough (memories:search request DTO), so there is
// no projection to port — only the URL is owner-built here.
func (c *MemoryClient) SearchURL() string {
	return JoinURL(c.BaseURL, MemoriesSearchPath)
}

// CountMemoriesURL mirrors count_memories' source selection: a truthy
// stats_path is used verbatim, otherwise the frozen
// GET /internal/v1/embedding-profiles projection.
func (c *MemoryClient) CountMemoriesURL(statsPath string) string {
	if statsPath != "" {
		return JoinURL(c.BaseURL, statsPath)
	}
	return JoinURL(c.BaseURL, EmbeddingProfilesPath)
}

// CountMemories mirrors count_memories' projection. The owner-reported count is
// never a run-side guess:
//
//   - dedicated stats path: {"memories": <int>} → that int, anything else →
//     503 "memory stats returned an unexpected shape";
//   - embedding profiles: the FIRST profile whose {"migration": {"total": …}}
//     holds an int wins; a profiles list without one yields 0; any other shape →
//     503 "memory embedding-profiles returned an unexpected shape".
//
// fromStatsPath mirrors the `if stats_path:` truthiness of the configured path.
// `isinstance(x, int)` is reproduced by isIntLike: a JSON boolean satisfies it
// in Python (bool is an int subclass) and yields 1/0 here, while a float — even
// an integral one — does not.
func (c *MemoryClient) CountMemories(data any, fromStatsPath bool) (int64, error) {
	if fromStatsPath {
		if _, ok := asObject(data); ok {
			if value, present := field(data, "memories"); present {
				if count, ok := isIntLike(value); ok {
					return count, nil
				}
			}
		}
		return 0, UpstreamUnavailable("memory stats returned an unexpected shape")
	}
	var profiles any
	if _, ok := asObject(data); ok {
		profiles, _ = field(data, "profiles")
	}
	list, ok := profiles.([]any)
	if !ok {
		return 0, UpstreamUnavailable("memory embedding-profiles returned an unexpected shape")
	}
	for _, profile := range list {
		if _, ok := asObject(profile); !ok {
			continue
		}
		migration, _ := field(profile, "migration")
		if _, ok := asObject(migration); !ok {
			continue
		}
		total, present := field(migration, "total")
		if !present {
			continue
		}
		if count, ok := isIntLike(total); ok {
			return count, nil
		}
	}
	return 0, nil
}
