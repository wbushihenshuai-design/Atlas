package gatewaylogic

// In-process token-bucket rate limiting: services/gateway/ratelimit.py
// TokenBucket.consume and RateLimiter.check. The middleware call site
// (service.py: retry_after > 0 -> rate_limited(retry_after)) stays Python; the
// bucket math and the "which seconds until a token exists" answer are here.

// TokenBucket mirrors ratelimit.py TokenBucket: capacity/refill clamped to
// max(1.0, capacity) and max(1e-6, refill), starting full, refilled lazily on
// each consume. The clock (time.monotonic() in Python) is injected as float
// seconds; nil means the monotonic wall clock.
type TokenBucket struct {
	Capacity     float64
	RefillPerSec float64
	tokens       float64
	last         float64
	now          func() float64
}

// NewTokenBucket builds a full bucket. Capacity/refill are clamped exactly like
// the Python constructor (Python max semantics: NaN keeps 1.0 / 1e-6).
func NewTokenBucket(capacity, refillPerSec float64, now func() float64) *TokenBucket {
	if now == nil {
		now = monotonicWallClock
	}
	clampedCapacity := pyMax(1.0, capacity)
	clampedRefill := pyMax(1e-6, refillPerSec)
	return &TokenBucket{
		Capacity:     clampedCapacity,
		RefillPerSec: clampedRefill,
		tokens:       clampedCapacity,
		last:         now(),
		now:          now,
	}
}

// Consume mirrors TokenBucket.consume: refill for the elapsed interval (capped
// at capacity), then take one token. It returns 0 when allowed and otherwise
// the seconds until a token exists, computed before the take.
func (b *TokenBucket) Consume() float64 {
	now := b.now()
	refilled := b.tokens + (now-b.last)*b.RefillPerSec
	b.tokens = pyMin(b.Capacity, refilled) // cap, but a rewind can go negative
	b.last = now
	if b.tokens >= 1.0 {
		b.tokens -= 1.0
		return 0.0
	}
	return (1.0 - b.tokens) / b.RefillPerSec
}

// Tokens reports the current token count (Python's private _tokens, exposed for
// observability/tests).
func (b *TokenBucket) Tokens() float64 { return b.tokens }

// Last reports the last observed clock value in seconds.
func (b *TokenBucket) Last() float64 { return b.last }

// RateLimiter mirrors ratelimit.py RateLimiter: one lazily created bucket per
// authenticated principal. Capacity/RefillPerSec are the RAW configured values
// (Python keeps them unclamped on the limiter; clamping happens in TokenBucket).
type RateLimiter struct {
	Capacity     float64
	RefillPerSec float64
	now          func() float64
	buckets      map[string]*TokenBucket
}

// NewRateLimiter builds a limiter; nil clock means the monotonic wall clock.
func NewRateLimiter(capacity, refillPerSec float64, now func() float64) *RateLimiter {
	if now == nil {
		now = monotonicWallClock
	}
	return &RateLimiter{
		Capacity:     capacity,
		RefillPerSec: refillPerSec,
		now:          now,
		buckets:      map[string]*TokenBucket{},
	}
}

// Check mirrors RateLimiter.check(principal_id): consume one token from that
// principal's bucket (created on first use) and return the retry-after seconds.
func (r *RateLimiter) Check(principalID string) float64 {
	bucket, ok := r.buckets[principalID]
	if !ok {
		bucket = NewTokenBucket(r.Capacity, r.RefillPerSec, r.now)
		r.buckets[principalID] = bucket
	}
	return bucket.Consume()
}

// BucketCount reports how many principals have a live bucket (Python _buckets).
func (r *RateLimiter) BucketCount() int { return len(r.buckets) }

// Bucket returns the principal's bucket, or nil when none was created yet.
func (r *RateLimiter) Bucket(principalID string) *TokenBucket {
	return r.buckets[principalID]
}
