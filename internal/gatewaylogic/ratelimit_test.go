package gatewaylogic

// Rate-limit pins: see fingerprint_test.go's header for the cross-language
// protocol (probe_gatewaylogic.py, CPython 3.12.10, injected clocks). Case names
// (rl_*, er_*) match the probe's "case" fields.

import (
	"math"
	"reflect"
	"testing"
)

func TestTokenBucketConsumeCrossLanguage(t *testing.T) {
	cases := []struct {
		name         string
		capacity     float64
		refill       float64
		start        float64
		times        []float64 // injected clock at each consume (first == start)
		wantResults  []float64
		wantCapacity float64
		wantRefill   float64
		wantTokens   float64
		wantLast     float64
	}{
		{"rl_capacity2_exhaust", 2, 0.001, 1000,
			[]float64{1000, 1000, 1000}, []float64{0, 0, 1000},
			2, 0.001, 0, 1000},
		{"rl_refill_exact_boundary", 1, 1.0, 1000,
			[]float64{1000, 1001}, []float64{0, 0},
			1, 1.0, 0, 1001},
		{"rl_partial_refill", 1, 0.4, 1000,
			[]float64{1000, 1000.5}, []float64{0, 2.0},
			1, 0.4, 0.2, 1000.5},
		{"rl_clamp_low", 0.5, 0.0, 1000,
			[]float64{1000}, []float64{0},
			1, 1e-6, 0, 1000},
		{"rl_clamp_negative", -3, -7, 1000,
			[]float64{1000}, []float64{0},
			1, 1e-6, 0, 1000},
		{"rl_nan_clamp", math.NaN(), math.NaN(), 1000,
			[]float64{1000}, []float64{0},
			1, 1e-6, 0, 1000},
		{"rl_inf_capacity", math.Inf(1), 2.0, 1000,
			[]float64{1000, 1000}, []float64{0, 0},
			math.Inf(1), 2.0, math.Inf(1), 1000},
		{"rl_clock_rewind", 1, 1.0, 1000,
			[]float64{1000, 999.5}, []float64{0, 1.5},
			1, 1.0, -0.5, 999.5},
		{"rl_idle_capped_at_capacity", 3, 2.0, 1000,
			[]float64{1000, 1100}, []float64{0, 0},
			3, 2.0, 2, 1100},
		{"rl_fast_refill", 1, 10000, 1000,
			[]float64{1000, 1000.0001}, []float64{0, 2.510205376893282e-14},
			1, 10000, 0.9999999997489795, 1000.0001},
		{"rl_fractional_capacity", 1.5, 1.0, 1000,
			[]float64{1000, 1000, 1000}, []float64{0, 0.5, 0.5},
			1.5, 1.0, 0.5, 1000},
		{"rl_same_instant", 2, 0.001, 1000,
			[]float64{1000, 1000.25, 1000.25}, []float64{0, 0, 999.7499999999999},
			2, 0.001, 0.0002500000000000835, 1000.25},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			now := tc.start
			bucket := NewTokenBucket(tc.capacity, tc.refill, func() float64 { return now })
			if len(tc.times) != len(tc.wantResults) {
				t.Fatalf("bad case: %d times vs %d results", len(tc.times), len(tc.wantResults))
			}
			for i, at := range tc.times {
				now = at
				got := bucket.Consume()
				if !sameFloat(got, tc.wantResults[i]) {
					t.Errorf("consume #%d at %v = %v, want %v", i+1, at, got, tc.wantResults[i])
				}
			}
			if !sameFloat(bucket.Capacity, tc.wantCapacity) {
				t.Errorf("capacity = %v, want %v", bucket.Capacity, tc.wantCapacity)
			}
			if !sameFloat(bucket.RefillPerSec, tc.wantRefill) {
				t.Errorf("refill = %v, want %v", bucket.RefillPerSec, tc.wantRefill)
			}
			if !sameFloat(bucket.Tokens(), tc.wantTokens) {
				t.Errorf("tokens = %v, want %v", bucket.Tokens(), tc.wantTokens)
			}
			if !sameFloat(bucket.Last(), tc.wantLast) {
				t.Errorf("last = %v, want %v", bucket.Last(), tc.wantLast)
			}
		})
	}
}

func TestTokenBucketRetryBoundaryCrossLanguage(t *testing.T) {
	// Python-verified rl_retry_boundary: waiting exactly the returned retry-after
	// yields one token (the boundary is tokens >= 1.0, inclusive).
	now := 1000.0
	bucket := NewTokenBucket(1, 0.5, func() float64 { return now })
	if got := bucket.Consume(); !sameFloat(got, 0) {
		t.Fatalf("first consume = %v, want 0", got)
	}
	retry := bucket.Consume()
	if !sameFloat(retry, 2.0) {
		t.Fatalf("retry-after = %v, want 2", retry)
	}
	now = 1000.0 + retry
	if got := bucket.Consume(); !sameFloat(got, 0) {
		t.Errorf("consume after waiting retry-after = %v, want 0", got)
	}
	if !sameFloat(bucket.Tokens(), 0) || !sameFloat(bucket.Last(), 1002.0) {
		t.Errorf("state = tokens %v last %v, want 0 / 1002", bucket.Tokens(), bucket.Last())
	}
}

func TestRateLimiterCrossLanguage(t *testing.T) {
	// Python-verified rl_limiter_*: one bucket per principal, created lazily.
	now := 500.0
	limiter := NewRateLimiter(2, 0.001, func() float64 { return now })
	if limiter.Capacity != 2 || limiter.RefillPerSec != 0.001 || limiter.BucketCount() != 0 {
		t.Fatalf("init = capacity %v refill %v buckets %d, want 2 / 0.001 / 0",
			limiter.Capacity, limiter.RefillPerSec, limiter.BucketCount())
	}
	steps := []struct {
		principal string
		want      float64
		buckets   int
	}{
		{"usr_1", 0, 1},
		{"usr_1", 0, 1},
		{"usr_1", 1000.0, 1},
		{"usr_2", 0, 2},
	}
	for i, step := range steps {
		got := limiter.Check(step.principal)
		if !sameFloat(got, step.want) {
			t.Errorf("check #%d (%s) = %v, want %v", i+1, step.principal, got, step.want)
		}
		if limiter.BucketCount() != step.buckets {
			t.Errorf("check #%d buckets = %d, want %d", i+1, limiter.BucketCount(), step.buckets)
		}
	}
	now = 502.0
	if got := limiter.Check("usr_1"); !sameFloat(got, 998.0) {
		t.Errorf("refilled check = %v, want 998", got)
	}
}

func TestRateLimiterRawAttributesCrossLanguage(t *testing.T) {
	// Python-verified rl_limiter_raw_attrs/rl_limiter_clamped_bucket: the limiter
	// keeps the raw configured values; the bucket clamps them.
	now := 700.0
	limiter := NewRateLimiter(0.5, 0.0, func() float64 { return now })
	if limiter.Capacity != 0.5 || limiter.RefillPerSec != 0.0 {
		t.Fatalf("raw attrs = %v / %v, want 0.5 / 0", limiter.Capacity, limiter.RefillPerSec)
	}
	if got := limiter.Check("svc_x"); !sameFloat(got, 0) {
		t.Errorf("check = %v, want 0", got)
	}
	bucket := limiter.Bucket("svc_x")
	if bucket == nil {
		t.Fatal("bucket for svc_x not created")
	}
	if !sameFloat(bucket.Capacity, 1.0) || !sameFloat(bucket.RefillPerSec, 1e-6) ||
		!sameFloat(bucket.Tokens(), 0) || !sameFloat(bucket.Last(), 700.0) {
		t.Errorf("bucket state = cap %v refill %v tokens %v last %v, want 1 / 1e-6 / 0 / 700",
			bucket.Capacity, bucket.RefillPerSec, bucket.Tokens(), bucket.Last())
	}
}

func TestPythonMaxMinSemantics(t *testing.T) {
	// CPython's two-argument max/min keep the non-NaN operand when the comparison
	// is false; math.Max/min would propagate NaN instead. The rl_nan_clamp pin
	// depends on this.
	if got := pyMax(1.0, math.NaN()); !sameFloat(got, 1.0) {
		t.Errorf("pyMax(1, NaN) = %v, want 1", got)
	}
	if got := pyMin(5.0, math.NaN()); !sameFloat(got, 5.0) {
		t.Errorf("pyMin(5, NaN) = %v, want 5", got)
	}
	if got := pyMax(1.0, 2.0); !sameFloat(got, 2.0) {
		t.Errorf("pyMax(1, 2) = %v, want 2", got)
	}
	if got := pyMin(-4.0, -2.0); !sameFloat(got, -4.0) {
		t.Errorf("pyMin(-4, -2) = %v, want -4", got)
	}
}

func TestRateLimitedErrorCrossLanguage(t *testing.T) {
	// Python-verified er_rate_limited_*/er_conflict_reused/er_retry_after_sweep.
	cases := []struct {
		name       string
		seconds    float64
		wantHeader string
	}{
		{"er_rate_limited_1000", 1000.0, "1000"},
		{"er_rate_limited_half", 0.5, "1"},
		{"er_rate_limited_zero", 0.0, "1"},
		{"er_rate_limited_negative", -5.0, "1"},
		{"er_rate_limited_1_999", 1.999, "2"},
		{"er_rate_limited_2_001", 2.001, "3"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			gatewayError, err := RateLimited(tc.seconds)
			if err != nil {
				t.Fatalf("RateLimited: %v", err)
			}
			if gatewayError.StatusCode != 429 || gatewayError.Code != CodeRateLimited ||
				!gatewayError.Retryable ||
				gatewayError.Message != "request rate limited; retry with backoff" {
				t.Errorf("error = %#v", gatewayError)
			}
			want := map[string]string{"Retry-After": tc.wantHeader}
			if !reflect.DeepEqual(gatewayError.Headers, want) {
				t.Errorf("headers = %#v, want %#v", gatewayError.Headers, want)
			}
		})
	}

	sweep := []struct {
		seconds float64
		want    string
	}{
		{0.0, "1"}, {0.5, "1"}, {1.0, "1"}, {1.5, "2"}, {1.999, "2"},
		{2.0, "2"}, {2.001, "3"}, {1000.0, "1000"}, {-0.4, "1"}, {-5.0, "1"},
		{0.001, "1"}, {3599.5, "3600"}, {86399.0001, "86399"},
	}
	for _, tc := range sweep {
		got, err := RetryAfterHeader(tc.seconds)
		if err != nil {
			t.Fatalf("RetryAfterHeader(%v): %v", tc.seconds, err)
		}
		if got != tc.want {
			t.Errorf("RetryAfterHeader(%v) = %q, want %q", tc.seconds, got, tc.want)
		}
	}

	conflictError := ConflictReused()
	if conflictError.StatusCode != 409 || conflictError.Code != CodeIdempotencyKeyReused ||
		conflictError.Retryable ||
		conflictError.Message != "Idempotency-Key reused with a different request" {
		t.Errorf("conflict error = %#v", conflictError)
	}
	if len(conflictError.Headers) != 0 {
		t.Errorf("conflict headers = %#v, want none", conflictError.Headers)
	}

	// Python raises ValueError/OverflowError for int(nan)/int(inf); the port
	// reports an error instead of clamping silently (documented divergence).
	if _, err := RetryAfterHeader(math.NaN()); err == nil {
		t.Error("NaN must be rejected")
	}
	if _, err := RetryAfterHeader(math.Inf(1)); err == nil {
		t.Error("+Inf must be rejected")
	}
	if _, err := RateLimited(math.Inf(-1)); err == nil {
		t.Error("-Inf must propagate an error")
	}
}
