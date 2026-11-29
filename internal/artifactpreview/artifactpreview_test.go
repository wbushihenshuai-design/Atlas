package artifactpreview

// Cross-language alignment: every "Python-verified" value below was produced by
// running the REAL Python owner on CPython 3.12.10 (win32) from the repo root,
// with no source modification and no network:
//
//	python internal/artifactpreview/testdata/probe_artifactpreview.py
//
//   - ArtifactRef.from_value/validate: services.documents.models executed directly
//     on mapping fixtures (the same dicts ArtifactService._artifact_ref builds).
//   - _assert_previewable, _b64encode/_b64decode, PreviewAuthorizer issue/authorize
//     and preview_descriptor: services.documents.preview executed directly, with
//     the clock injected and the nonce source stubbed (the module's own
//     `secrets.token_urlsafe`) so the signed tokens are deterministic.
//   - Negative token cases are crafted with the authorizer's OWN _b64encode +
//     _signature, so every branch is reached through real production code.
//
// The literal outputs (testdata/probe_artifactpreview.out.jsonl, two consecutive
// runs byte-identical) are hardcoded below; case names match the probe's "case"
// fields. Probe cases not pinned here, with reasons:
//   - "python"/"consts": environment banner and MIME constants (constants pinned
//     indirectly through the descriptor/ref fixtures).
//   - "c2_secret_str": Go has no str-vs-bytes secret distinction (a []byte secret
//     is the only accepted form); documented in the package docs.
//   - "f10_created_at_datetime": a Python datetime input has no Go analogue (the
//     caller supplies the already-formatted string); documented.
//   - "a34_missing_field_ref": Python's authorize converts the artifact value
//     itself; in Go that conversion is RefFromValue (pinned by the f* cases) and
//     Authorize takes a validated Ref.
//
// Tokens are pinned byte-for-byte: canonical claim JSON (sorted keys, compact
// separators, ensure_ascii), unpadded URL-safe base64 and HMAC-SHA256.

import (
	"encoding/json"
	"errors"
	"reflect"
	"strconv"
	"strings"
	"testing"

	"atlas/internal/artifactstorage"
)

const (
	probeSecret = "0123456789abcdef0123456789abcdef"
	probeNow    = int64(1700000000)
	probeArtID  = "art_00000000-0000-7000-8000-000000000000"
	probeWSID   = "ws_00000000-0000-7000-8000-000000000000"
	probeRunID  = "run_00000000-0000-7000-8000-000000000000"
	probeNonce  = "nonce_fixed_1"
	// pinnedTokenI1 is the exact grant token the real Python authorizer produced
	// for probe case i1_issue_docx (clock 1700000000, ttl 300, nonce nonce_fixed_1).
	pinnedTokenI1 = "eyJhcnRpZmFjdF9pZCI6ImFydF8wMDAwMDAwMC0wMDAwLTcwMDAtODAwMC0wMDAwMDAwMDAwMDAiLCJhdWRpZW5jZSI6ImF0bGFzLmRvY3VtZW50cy5wcmV2aWV3IiwiZXhwIjoxNzAwMDAwMzAwLCJpYXQiOjE3MDAwMDAwMDAsIm5vbmNlIjoibm9uY2VfZml4ZWRfMSIsInByaW5jaXBhbF9pZCI6InVzcl9kZW1vIiwicHVycG9zZSI6InByZXZpZXciLCJyZXZpc2lvbiI6Mywic2hhMjU2IjoiYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYSIsIndvcmtzcGFjZV9pZCI6IndzXzAwMDAwMDAwLTAwMDAtNzAwMC04MDAwLTAwMDAwMDAwMDAwMCJ9.jKlpi2unAIs_5MZb_lCwVs97Vhaz4Il331hIhYxAlE8"
)

func probeSHA() string { return strings.Repeat("a", 64) }

// artMap is the probe's ART mapping fixture (services/artifacts _artifact_ref
// shape), freshly allocated so cases can mutate it.
func artMap() map[string]any {
	return map[string]any{
		"artifact_id": probeArtID, "workspace_id": probeWSID,
		"uri": "artifact://" + probeArtID, "media_type": DocxMime,
		"size_bytes": int64(12), "sha256": probeSHA(), "revision": int64(3),
		"created_by_run_id": probeRunID, "created_at": "2026-01-01T00:00:00.000Z",
	}
}

func mustRef(t *testing.T) Ref {
	t.Helper()
	ref, err := RefFromMap(artMap())
	if err != nil {
		t.Fatalf("fixture ref invalid: %v", err)
	}
	return ref
}

func htmlRef(t *testing.T) Ref {
	t.Helper()
	ref := mustRef(t)
	ref.MediaType = "text/html"
	return ref
}

func newAuthorizer(t *testing.T, ttl int, now int64) *Authorizer {
	t.Helper()
	auth, err := New([]byte(probeSecret), ttl,
		WithClock(func() float64 { return float64(now) }),
		WithNonceSource(func() string { return probeNonce }))
	if err != nil {
		t.Fatalf("authorizer: %v", err)
	}
	return auth
}

func asError(t *testing.T, err error) *Error {
	t.Helper()
	var e *Error
	if !errors.As(err, &e) {
		t.Fatalf("expected *artifactrev.Error, got %T: %v", err, err)
	}
	return e
}

func wantCodeMessage(t *testing.T, name string, err error, code, message string) {
	t.Helper()
	if err == nil {
		t.Fatalf("%s: expected %s (%q), got nil", name, code, message)
	}
	e := asError(t, err)
	if e.Code != code || e.Message != message {
		t.Errorf("%s: got code/message (%q, %q); Python-verified (%q, %q)",
			name, e.Code, e.Message, code, message)
	}
}

func TestBase64EncodeCrossLanguage(t *testing.T) {
	cases := []struct {
		name string
		data []byte
		want string
	}{
		{"b1_b64_empty", []byte{}, ""},
		{"b2_b64_ascii", []byte("hello?"), "aGVsbG8_"},
		{"b3_b64_binary", []byte{0, 1, 2, 253, 254, 255}, "AAEC_f7_"},
		{"b4_b64_no_padding", []byte("ab"), "YWI"},
		{"b5_b64_two_padding", []byte("a"), "YQ"},
	}
	for _, tc := range cases {
		if got := encodeBase64URL(tc.data); got != tc.want {
			t.Errorf("%s: %q; Python-verified %q", tc.name, got, tc.want)
		}
	}
}

func TestBase64DecodeCrossLanguage(t *testing.T) {
	cases := []struct {
		name    string
		value   string
		wantHex string
		wantErr bool
	}{
		{"b6_decode_empty", "", "", false},
		{"b7_decode_bang", "!!!", "", false},
		{"b8_decode_one_char", "a", "", true},
		{"b9_decode_three_chars", "abc", "69b7", false},
		{"b10_decode_five_chars", "abcde", "", true},
		{"b11_decode_six_chars", "abcdef", "69b71d79", false},
		{"b12_decode_padded", "YQ==", "61", false},
		{"b13_decode_no_pad", "YWJjZA", "61626364", false},
		{"b14_decode_all_eq", "====", "", false},
		{"b15_decode_mid_eq", "a=b", "", true},
		{"b16_decode_double", "YQ==YQ==", "61", false},
		{"b17_decode_odd_pad", "AA=A", "", true},
		{"b18_decode_urlsafe", "-_", "fb", false},
		{"b19_decode_urlsafe_word", "YWJj-_", "616263fb", false},
		{"b20_decode_non_ascii", "\u00e9", "", true},
		{"b21_decode_space", "Y Q", "", true},
	}
	for _, tc := range cases {
		got, err := decodeBase64URL(tc.value)
		if tc.wantErr {
			if err == nil {
				t.Errorf("%s: expected a decode error, got %x", tc.name, got)
			}
			continue
		}
		if err != nil {
			t.Errorf("%s: unexpected error %v", tc.name, err)
			continue
		}
		if hexOf(got) != tc.wantHex {
			t.Errorf("%s: %s; Python-verified %q", tc.name, hexOf(got), tc.wantHex)
		}
	}
}

func hexOf(data []byte) string {
	const digits = "0123456789abcdef"
	var b strings.Builder
	for _, c := range data {
		b.WriteByte(digits[c>>4])
		b.WriteByte(digits[c&0x0f])
	}
	return b.String()
}

func TestAuthorizerConstructorCrossLanguage(t *testing.T) {
	if _, err := New([]byte(strings.Repeat("x", 31)), 300); err == nil ||
		err.Error() != "Preview signing secret must contain at least 32 random bytes" {
		t.Errorf("c1_secret_short: err = %v; Python-verified %q", err,
			"Preview signing secret must contain at least 32 random bytes")
	}
	for _, ttl := range []int{0, 3601} {
		if _, err := New([]byte(probeSecret), ttl); err == nil ||
			err.Error() != "Preview TTL must be between 1 and 3600 seconds" {
			t.Errorf("c3/c4 ttl=%d: err = %v; Python-verified %q", ttl, err,
				"Preview TTL must be between 1 and 3600 seconds")
		}
	}
	for _, ttl := range []int{1, 3600} {
		auth, err := New([]byte(probeSecret), ttl)
		if err != nil || auth.TTLSeconds() != int64(ttl) {
			t.Errorf("c5/c6 ttl=%d: auth/err = %v/%v", ttl, auth, err)
		}
		if auth != nil && auth.Audience() != DefaultAudience {
			t.Errorf("default audience = %q; Python-verified %q", auth.Audience(), DefaultAudience)
		}
	}
}

// fakeArtifact is a Go struct without the ref fields: Python's getattr() path.
type fakeArtifact struct{}

func TestRefFromValueCrossLanguage(t *testing.T) {
	type tc struct {
		name    string
		value   any
		want    Ref // zero value when wantErr != ""
		field   string
		wantVal any
		wantErr string // exact Python exception text
	}
	with := func(mutate func(map[string]any)) map[string]any {
		m := artMap()
		mutate(m)
		return m
	}
	baseRef := mustRef(t)
	cases := []tc{
		{"f1_valid_mapping", artMap(), baseRef, "", nil, ""},
		{"f2_coerce_numeric_strings", with(func(m map[string]any) {
			m["size_bytes"] = "5"
			m["revision"] = "2"
		}), Ref{}, "size", int64(5), ""},
		{"f3_bad_int", with(func(m map[string]any) { m["size_bytes"] = "abc" }), Ref{}, "", nil,
			"Invalid ArtifactRef: invalid literal for int() with base 10: 'abc'"},
		{"f4_float_int_truncates", with(func(m map[string]any) { m["size_bytes"] = 1.9 }),
			Ref{}, "size", int64(1), ""},
		{"f5_revision_zero", with(func(m map[string]any) { m["revision"] = int64(0) }), Ref{},
			"", nil, "Invalid ArtifactRef metadata"},
		{"f6_sha_uppercase", with(func(m map[string]any) {
			m["sha256"] = strings.Repeat("A", 64)
		}), Ref{}, "", nil, "Artifact sha256 must be lowercase hex"},
		{"f7_uri_mismatch", with(func(m map[string]any) {
			m["uri"] = "artifact://other"
		}), Ref{}, "", nil, "Artifact URI does not match artifact_id"},
		{"f8_created_at_none", with(func(m map[string]any) { m["created_at"] = nil }),
			Ref{}, "created_at", "None", ""},
		{"f11_media_uppercase", with(func(m map[string]any) {
			m["media_type"] = "Text/HTML"
		}), Ref{}, "", nil, "Invalid ArtifactRef metadata"},
		{"f12_bad_workspace", with(func(m map[string]any) { m["workspace_id"] = "bad" }),
			Ref{}, "", nil, "Workspace/run identity is invalid"},
		{"f14_size_none", with(func(m map[string]any) { m["size_bytes"] = nil }), Ref{}, "", nil,
			"Invalid ArtifactRef: int() argument must be a string, a bytes-like object or a real number, not 'NoneType'"},
		{"f15_sha_none", with(func(m map[string]any) { m["sha256"] = nil }), Ref{}, "", nil,
			"Artifact sha256 must be lowercase hex"},
		{"f16_empty_created_at", with(func(m map[string]any) { m["created_at"] = "" }), Ref{},
			"", nil, "Artifact created_at is required"},
		{"f17_artifact_id_int", with(func(m map[string]any) {
			m["artifact_id"] = float64(123)
		}), Ref{}, "", nil, "Invalid artifact_id"},
		{"f18_extra_keys_ignored", with(func(m map[string]any) { m["extra"] = int64(1) }),
			Ref{}, "size", int64(12), ""},
		{"f19_missing_key", with(func(m map[string]any) { delete(m, "created_at") }), Ref{},
			"", nil, "Invalid ArtifactRef: 'created_at'"},
		{"f20_primitive_value", float64(5), Ref{}, "", nil,
			"Invalid ArtifactRef: 'int' object has no attribute 'created_at'"},
		// Go-specific: a struct without ref fields (Python's arbitrary-object case).
		{"f21_object_without_field", fakeArtifact{}, Ref{}, "", nil,
			"Invalid ArtifactRef: 'artifactpreview.fakeArtifact' object has no attribute 'created_at'"},
	}
	for _, tc := range cases {
		got, err := RefFromValue(tc.value)
		if tc.wantErr != "" {
			if err == nil || err.Error() != tc.wantErr {
				t.Errorf("%s: err = %v; Python-verified %q", tc.name, err, tc.wantErr)
			} else if e := asError(t, err); e.Code != "ARTIFACT_REF_INVALID" {
				t.Errorf("%s: code = %q; Python-verified ARTIFACT_REF_INVALID", tc.name, e.Code)
			}
			continue
		}
		if err != nil {
			t.Errorf("%s: unexpected error %v", tc.name, err)
			continue
		}
		if tc.field == "" {
			if !reflect.DeepEqual(got, tc.want) {
				t.Errorf("%s: got %#v; Python-verified %#v", tc.name, got, tc.want)
			}
			continue
		}
		var actual any
		switch tc.field {
		case "size":
			actual = got.SizeBytes
		case "revision":
			actual = got.Revision
		case "created_at":
			actual = got.CreatedAt
		}
		if actual != tc.wantVal {
			t.Errorf("%s.%s = %#v; Python-verified %#v", tc.name, tc.field, actual, tc.wantVal)
		}
	}
}

// TestRefFromRowReusesStorageDTO proves the artifacts row projection is reused
// from internal/artifactstorage (ArtifactRefDTO), not re-derived here.
func TestRefFromRowReusesStorageDTO(t *testing.T) {
	row := artifactstorage.ArtifactRow{
		ArtifactID: probeArtID, WorkspaceID: probeWSID, SHA256: probeSHA(),
		SizeBytes: 12, MediaType: DocxMime, Revision: 3,
		CreatedByRunID: probeRunID, CreatedAt: "2026-01-01T00:00:00.000Z",
	}
	fromRow, err := RefFromRow(row)
	if err != nil {
		t.Fatalf("RefFromRow: %v", err)
	}
	fromDTO, err := RefFromMap(artifactstorage.ArtifactRefDTO(row))
	if err != nil {
		t.Fatalf("RefFromMap(DTO): %v", err)
	}
	if !reflect.DeepEqual(fromRow, fromDTO) {
		t.Errorf("RefFromRow = %#v; RefFromMap(ArtifactRefDTO) = %#v", fromRow, fromDTO)
	}
	if fromRow.URI != "artifact://"+probeArtID {
		t.Errorf("uri = %q; Python-verified %q", fromRow.URI, "artifact://"+probeArtID)
	}
}

func TestPreviewableCrossLanguage(t *testing.T) {
	ref := mustRef(t)
	if err := AssertPreviewable(ref); err != nil {
		t.Errorf("g1_docx_previewable: %v; Python-verified no error", err)
	}
	for _, media := range []string{"text/html", "image/svg+xml", "text/plain"} {
		bad := ref
		bad.MediaType = media
		wantCodeMessage(t, "g2/g3/g4", AssertPreviewable(bad), "PREVIEW_MEDIA_TYPE_UNSUPPORTED",
			"This media type is download-only; preview grants are limited to DOCX/PPTX/XLSX/PDF")
	}
	for _, media := range []string{DocxMime, PptxMime, XlsxMime, PdfMime} {
		if !IsPreviewable(media) {
			t.Errorf("media %q must be previewable", media)
		}
	}
}

func TestIssueCrossLanguage(t *testing.T) {
	type tc struct {
		name             string
		ref              Ref
		principal        string
		escapedPrincipal string
		purpose          string // "" = Python's default ("preview")
		ttl              int
		wantToken        string
		wantPurpose      string
		wantExpiresAt    int64
		wantCode         string
		wantMessage      string
	}
	ref := mustRef(t)
	html := htmlRef(t)
	cases := []tc{
		{"i1_issue_docx", ref, "usr_demo", `"usr_demo"`, "", 300, pinnedTokenI1,
			PurposePreview, 1700000300, "", ""},
		{"i2_issue_download_html", html, "usr_demo", `"usr_demo"`, PurposeDownload, 300,
			"eyJhcnRpZmFjdF9pZCI6ImFydF8wMDAwMDAwMC0wMDAwLTcwMDAtODAwMC0wMDAwMDAwMDAwMDAiLCJhdWRpZW5jZSI6ImF0bGFzLmRvY3VtZW50cy5wcmV2aWV3IiwiZXhwIjoxNzAwMDAwMzAwLCJpYXQiOjE3MDAwMDAwMDAsIm5vbmNlIjoibm9uY2VfZml4ZWRfMSIsInByaW5jaXBhbF9pZCI6InVzcl9kZW1vIiwicHVycG9zZSI6ImRvd25sb2FkIiwicmV2aXNpb24iOjMsInNoYTI1NiI6ImFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWEiLCJ3b3Jrc3BhY2VfaWQiOiJ3c18wMDAwMDAwMC0wMDAwLTcwMDAtODAwMC0wMDAwMDAwMDAwMDAifQ.wNWSCXFLke9hFbKJxT3RHykk8fUhterPJOwr_mRn07M",
			PurposeDownload, 1700000300, "", ""},
		{"i3_issue_preview_html", html, "usr_demo", "", PurposePreview, 300, "",
			"", 0, "PREVIEW_MEDIA_TYPE_UNSUPPORTED",
			"This media type is download-only; preview grants are limited to DOCX/PPTX/XLSX/PDF"},
		{"i4_issue_bad_purpose", ref, "usr_demo", "", "bogus", 300, "", "", 0,
			"PREVIEW_GRANT_INVALID", "Unknown grant purpose"},
		{"i5_issue_blank_purpose_html", html, "usr_demo", "", "bogus", 300, "", "", 0,
			"PREVIEW_GRANT_INVALID", "Unknown grant purpose"},
		{"i6_issue_empty_principal", ref, "", "", "", 300, "", "", 0,
			"PREVIEW_GRANT_INVALID", "A principal and a valid purpose are required"},
		{"i7_issue_unicode_principal", ref, "usr_\u00e9\u00df/\u4e2d", `"usr_\u00e9\u00df/\u4e2d"`, "", 300,
			"eyJhcnRpZmFjdF9pZCI6ImFydF8wMDAwMDAwMC0wMDAwLTcwMDAtODAwMC0wMDAwMDAwMDAwMDAiLCJhdWRpZW5jZSI6ImF0bGFzLmRvY3VtZW50cy5wcmV2aWV3IiwiZXhwIjoxNzAwMDAwMzAwLCJpYXQiOjE3MDAwMDAwMDAsIm5vbmNlIjoibm9uY2VfZml4ZWRfMSIsInByaW5jaXBhbF9pZCI6InVzcl9cdTAwZTlcdTAwZGYvXHU0ZTJkIiwicHVycG9zZSI6InByZXZpZXciLCJyZXZpc2lvbiI6Mywic2hhMjU2IjoiYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYSIsIndvcmtzcGFjZV9pZCI6IndzXzAwMDAwMDAwLTAwMDAtNzAwMC04MDAwLTAwMDAwMDAwMDAwMCJ9.x_8QF39DG-O2IgZRd9RHKgrYFAlmCAyvaKu3BCHsBLU",
			PurposePreview, 1700000300, "", ""},
		{"i8_issue_control_principal", ref, "usr_a\tb\nc\"d\\e\x7f",
			`"usr_a\tb\nc\"d\\e\u007f"`, "", 300, "", PurposePreview, 1700000300, "", ""},
		{"i9_issue_emoji_principal", ref, "usr_\U0001f600", `"usr_\ud83d\ude00"`, "", 300,
			"eyJhcnRpZmFjdF9pZCI6ImFydF8wMDAwMDAwMC0wMDAwLTcwMDAtODAwMC0wMDAwMDAwMDAwMDAiLCJhdWRpZW5jZSI6ImF0bGFzLmRvY3VtZW50cy5wcmV2aWV3IiwiZXhwIjoxNzAwMDAwMzAwLCJpYXQiOjE3MDAwMDAwMDAsIm5vbmNlIjoibm9uY2VfZml4ZWRfMSIsInByaW5jaXBhbF9pZCI6InVzcl9cdWQ4M2RcdWRlMDAiLCJwdXJwb3NlIjoicHJldmlldyIsInJldmlzaW9uIjozLCJzaGEyNTYiOiJhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhIiwid29ya3NwYWNlX2lkIjoid3NfMDAwMDAwMDAtMDAwMC03MDAwLTgwMDAtMDAwMDAwMDAwMDAwIn0.BAK07Utb_HzsZF6-LnOqp0MNZ6PpwCdZ43reKL5d9xQ",
			PurposePreview, 1700000300, "", ""},
		{"i10_issue_ttl_60", ref, "usr_demo", `"usr_demo"`, "", 60,
			"eyJhcnRpZmFjdF9pZCI6ImFydF8wMDAwMDAwMC0wMDAwLTcwMDAtODAwMC0wMDAwMDAwMDAwMDAiLCJhdWRpZW5jZSI6ImF0bGFzLmRvY3VtZW50cy5wcmV2aWV3IiwiZXhwIjoxNzAwMDAwMDYwLCJpYXQiOjE3MDAwMDAwMDAsIm5vbmNlIjoibm9uY2VfZml4ZWRfMSIsInByaW5jaXBhbF9pZCI6InVzcl9kZW1vIiwicHVycG9zZSI6InByZXZpZXciLCJyZXZpc2lvbiI6Mywic2hhMjU2IjoiYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYSIsIndvcmtzcGFjZV9pZCI6IndzXzAwMDAwMDAwLTAwMDAtNzAwMC04MDAwLTAwMDAwMDAwMDAwMCJ9.E_gNMK2bOO-W_BenUefxkeN9cps4r7gQsJaWgLYkjoY",
			PurposePreview, 1700000060, "", ""},
		{"i11_issue_mapping_extra_keys", ref, "usr_demo", `"usr_demo"`, "", 300,
			pinnedTokenI1, PurposePreview, 1700000300, "", ""},
		{"i12_issue_ref_object", ref, "usr_demo", `"usr_demo"`, "", 300,
			pinnedTokenI1, PurposePreview, 1700000300, "", ""},
	}
	for _, tc := range cases {
		auth := newAuthorizer(t, tc.ttl, probeNow)
		// "" purpose omits the variadic argument, exercising Python's default.
		var grant map[string]any
		var err error
		if tc.purpose == "" {
			grant, err = auth.Issue(tc.ref, tc.principal)
		} else {
			grant, err = auth.Issue(tc.ref, tc.principal, tc.purpose)
		}
		if tc.wantCode != "" {
			wantCodeMessage(t, tc.name, err, tc.wantCode, tc.wantMessage)
			continue
		}
		if err != nil {
			t.Errorf("%s: unexpected error %v", tc.name, err)
			continue
		}
		if grant["token_type"] != "Bearer" || grant["audience"] != DefaultAudience ||
			grant["purpose"] != tc.wantPurpose || grant["expires_at"] != tc.wantExpiresAt {
			t.Errorf("%s: grant = %#v", tc.name, grant)
		}
		if grant["expires_in"] != int64(tc.ttl) {
			t.Errorf("%s: expires_in = %v; Python-verified %d", tc.name, grant["expires_in"], tc.ttl)
		}
		token := grant["token"].(string)
		if tc.wantToken != "" && token != tc.wantToken {
			t.Errorf("%s: token =\n %s\nPython-verified\n %s", tc.name, token, tc.wantToken)
		}
		if tc.escapedPrincipal != "" {
			wantPayload := `{"artifact_id":"` + probeArtID + `","audience":"` + DefaultAudience +
				`","exp":` + strconv.FormatInt(tc.wantExpiresAt, 10) + `,"iat":` + strconv.FormatInt(probeNow, 10) +
				`,"nonce":"` + probeNonce + `","principal_id":` + tc.escapedPrincipal +
				`,"purpose":"` + tc.wantPurpose + `","revision":3,"sha256":"` + probeSHA() +
				`","workspace_id":"` + probeWSID + `"}`
			parts := strings.SplitN(token, ".", 2)
			payload, err := decodeBase64URL(parts[0])
			if err != nil {
				t.Fatalf("%s: decode payload: %v", tc.name, err)
			}
			if string(payload) != wantPayload {
				t.Errorf("%s: canonical claims payload:\n got %s\nwant %s", tc.name, payload, wantPayload)
			}
		}
	}
}

// craftRaw signs a raw claims JSON literal with the authorizer's own
// base64/signature helpers (mirroring the probe, which used the Python methods).
func craftRaw(auth *Authorizer, claimsJSON string) string {
	encoded := encodeBase64URL([]byte(claimsJSON))
	return encoded + "." + auth.signature(encoded)
}

func probeClaims() map[string]any {
	return map[string]any{
		"artifact_id": probeArtID, "revision": int64(3), "workspace_id": probeWSID,
		"principal_id": "usr_demo", "purpose": PurposePreview, "audience": DefaultAudience,
		"sha256": probeSHA(), "iat": probeNow, "exp": probeNow + 300, "nonce": probeNonce,
	}
}

func TestAuthorizeCrossLanguage(t *testing.T) {
	ref := mustRef(t)
	html := htmlRef(t)
	claimsJSON := func(mutate func(map[string]any)) string {
		claims := probeClaims()
		if mutate != nil {
			mutate(claims)
		}
		raw, err := json.Marshal(claims)
		if err != nil {
			panic(err)
		}
		return string(raw)
	}
	roundtrip := func(t *testing.T, ref Ref, principal, purpose string, ttl int, now int64) (map[string]any, error) {
		auth := newAuthorizer(t, ttl, probeNow)
		grant, err := auth.Issue(ref, principal, purpose)
		if err != nil {
			return nil, err
		}
		return auth.Authorize(grant["token"].(string), ref, principal, purpose)
	}
	type tc struct {
		name       string
		run        func(t *testing.T) (map[string]any, error)
		wantCode   string
		wantText   string
		wantPlain  bool
		checkClaim func(t *testing.T, claims map[string]any)
	}
	cases := []tc{
		{"a1_roundtrip", func(t *testing.T) (map[string]any, error) {
			return roundtrip(t, ref, "usr_demo", PurposePreview, 300, probeNow)
		}, "", "", false, func(t *testing.T, claims map[string]any) {
			if claims["exp"] != probeNow+300 || claims["iat"] != probeNow {
				t.Errorf("a1 iat/exp = %v/%v; Python-verified %d/%d",
					claims["iat"], claims["exp"], probeNow, probeNow+300)
			}
			if claims["revision"] != int64(3) || claims["nonce"] != probeNonce ||
				claims["purpose"] != PurposePreview || claims["audience"] != DefaultAudience {
				t.Errorf("a1 claims = %#v", claims)
			}
		}},
		{"a2_replay", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			grant, _ := auth.Issue(ref, "usr_demo", PurposePreview)
			if _, err := auth.Authorize(grant["token"].(string), ref, "usr_demo", PurposePreview); err != nil {
				return nil, err
			}
			return auth.Authorize(grant["token"].(string), ref, "usr_demo", PurposePreview)
		}, "PREVIEW_NONCE_REPLAYED", "Preview token was already used", false, nil},
		{"a3_expired_next_second", func(t *testing.T) (map[string]any, error) {
			return roundtrip(t, ref, "usr_demo", PurposePreview, 300, probeNow)
		}, "", "", false, nil},
		{"a3b_expired_after_ttl", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow+301)
			return auth.Authorize(craftRaw(auth, claimsJSON(nil)), ref, "usr_demo", PurposePreview)
		}, "PREVIEW_TOKEN_EXPIRED", "Preview token is expired or not yet valid", false, nil},
		{"a3c_exp_at_now", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow+300)
			return auth.Authorize(craftRaw(auth, claimsJSON(nil)), ref, "usr_demo", PurposePreview)
		}, "PREVIEW_TOKEN_EXPIRED", "Preview token is expired or not yet valid", false, nil},
		{"a4_iat_future", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			return auth.Authorize(craftRaw(auth, claimsJSON(func(m map[string]any) {
				m["iat"] = probeNow + 31
				m["exp"] = probeNow + 131
			})), ref, "usr_demo", PurposePreview)
		}, "PREVIEW_TOKEN_EXPIRED", "Preview token is expired or not yet valid", false, nil},
		{"a5_iat_future_30_ok", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			return auth.Authorize(craftRaw(auth, claimsJSON(func(m map[string]any) {
				m["iat"] = probeNow + 30
				m["exp"] = probeNow + 130
			})), ref, "usr_demo", PurposePreview)
		}, "", "", false, nil},
		{"a6_ttl_exceeded", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			return auth.Authorize(craftRaw(auth, claimsJSON(func(m map[string]any) {
				m["exp"] = probeNow + 301
			})), ref, "usr_demo", PurposePreview)
		}, "PREVIEW_TOKEN_INVALID", "Preview token exceeds configured TTL", false, nil},
		{"a7_wrong_artifact", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			other := ref
			other.ArtifactID = "art_11111111-1111-7111-8111-111111111111"
			other.URI = "artifact://" + other.ArtifactID
			// The token is bound to the ORIGINAL artifact id; a different live
			// artifact must not authorize.
			return auth.Authorize(craftRaw(auth, claimsJSON(nil)), other, "usr_demo", PurposePreview)
		}, "PREVIEW_BINDING_MISMATCH", "Preview token binding does not match", false, nil},
		{"a8_wrong_principal", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			return auth.Authorize(craftRaw(auth, claimsJSON(nil)), ref, "usr_other", PurposePreview)
		}, "PREVIEW_BINDING_MISMATCH", "Preview token binding does not match", false, nil},
		{"a9_purpose_mismatch", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			return auth.Authorize(craftRaw(auth, claimsJSON(func(m map[string]any) {
				m["purpose"] = PurposeDownload
			})), ref, "usr_demo", PurposePreview)
		}, "PREVIEW_BINDING_MISMATCH", "Preview token binding does not match", false, nil},
		{"a10_wrong_sha", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			other := ref
			other.SHA256 = strings.Repeat("b", 64)
			return auth.Authorize(craftRaw(auth, claimsJSON(nil)), other, "usr_demo", PurposePreview)
		}, "PREVIEW_BINDING_MISMATCH", "Preview token binding does not match", false, nil},
		{"a11_wrong_revision", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			other := ref
			other.Revision = 4
			return auth.Authorize(craftRaw(auth, claimsJSON(nil)), other, "usr_demo", PurposePreview)
		}, "PREVIEW_BINDING_MISMATCH", "Preview token binding does not match", false, nil},
		{"a12_unsupported_before_token", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			return auth.Authorize("garbage", html, "usr_demo", PurposePreview)
		}, "PREVIEW_MEDIA_TYPE_UNSUPPORTED",
			"This media type is download-only; preview grants are limited to DOCX/PPTX/XLSX/PDF",
			false, nil},
		{"a13_bad_purpose_before_token", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			return auth.Authorize("garbage", ref, "usr_demo", "bogus")
		}, "PREVIEW_GRANT_INVALID", "Unknown grant purpose", false, nil},
		{"a14_no_dot", func(t *testing.T) (map[string]any, error) {
			return newAuthorizer(t, 300, probeNow).Authorize("nodot", ref, "usr_demo", PurposePreview)
		}, "PREVIEW_TOKEN_INVALID", "Malformed preview token", false, nil},
		{"a15_three_parts", func(t *testing.T) (map[string]any, error) {
			return newAuthorizer(t, 300, probeNow).Authorize("a.b.c", ref, "usr_demo", PurposePreview)
		}, "PREVIEW_TOKEN_INVALID", "Malformed preview token", false, nil},
		{"a16_empty_token", func(t *testing.T) (map[string]any, error) {
			return newAuthorizer(t, 300, probeNow).Authorize("", ref, "usr_demo", PurposePreview)
		}, "PREVIEW_TOKEN_INVALID", "Malformed preview token", false, nil},
		{"a18_token_8193", func(t *testing.T) (map[string]any, error) {
			return newAuthorizer(t, 300, probeNow).Authorize(strings.Repeat("a", 8193), ref,
				"usr_demo", PurposePreview)
		}, "PREVIEW_TOKEN_INVALID", "Malformed preview token", false, nil},
		{"a19_token_8192", func(t *testing.T) (map[string]any, error) {
			return newAuthorizer(t, 300, probeNow).Authorize(strings.Repeat("a", 8192), ref,
				"usr_demo", PurposePreview)
		}, "PREVIEW_TOKEN_INVALID", "Malformed preview token", false, nil},
		{"a20_non_ascii_token", func(t *testing.T) (map[string]any, error) {
			return newAuthorizer(t, 300, probeNow).Authorize(strings.Repeat("\u00e9", 10), ref,
				"usr_demo", PurposePreview)
		}, "PREVIEW_TOKEN_INVALID", "Malformed preview token", false, nil},
		{"a21_bad_signature", func(t *testing.T) (map[string]any, error) {
			return newAuthorizer(t, 300, probeNow).Authorize("abc.def", ref, "usr_demo", PurposePreview)
		}, "PREVIEW_TOKEN_INVALID", "Preview token signature is invalid", false, nil},
		{"a22_undecodable_encoded", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			return auth.Authorize("!!!."+auth.signature("!!!"), ref, "usr_demo", PurposePreview)
		}, "PREVIEW_TOKEN_INVALID", "Malformed preview claims", false, nil},
		{"a23_not_utf8_claims", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			return auth.Authorize(craftRaw(auth, string([]byte{0xff, 0xfe})), ref, "usr_demo",
				PurposePreview)
		}, "PREVIEW_TOKEN_INVALID", "Malformed preview claims", false, nil},
		{"a24_not_json_claims", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			return auth.Authorize(craftRaw(auth, "notjson"), ref, "usr_demo", PurposePreview)
		}, "PREVIEW_TOKEN_INVALID", "Malformed preview claims", false, nil},
		{"a25_claims_list", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			return auth.Authorize(craftRaw(auth, `[{"a": 1}]`), ref, "usr_demo", PurposePreview)
		}, "PREVIEW_TOKEN_INVALID", "Unexpected preview claims", false, nil},
		{"a26_extra_claim_key", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			return auth.Authorize(craftRaw(auth, claimsJSON(func(m map[string]any) {
				m["extra"] = int64(1)
			})), ref, "usr_demo", PurposePreview)
		}, "PREVIEW_TOKEN_INVALID", "Unexpected preview claims", false, nil},
		{"a27_missing_claim_key", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			return auth.Authorize(craftRaw(auth, claimsJSON(func(m map[string]any) {
				delete(m, "nonce")
			})), ref, "usr_demo", PurposePreview)
		}, "PREVIEW_TOKEN_INVALID", "Unexpected preview claims", false, nil},
		{"a28_iat_str", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			return auth.Authorize(craftRaw(auth, claimsJSON(func(m map[string]any) {
				m["iat"] = "1"
			})), ref, "usr_demo", PurposePreview)
		}, "PREVIEW_TOKEN_INVALID", "Invalid preview token timestamps", false, nil},
		{"a29_exp_float", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			return auth.Authorize(craftRaw(auth, claimsJSON(func(m map[string]any) {
				m["exp"] = 1.5
			})), ref, "usr_demo", PurposePreview)
		}, "PREVIEW_TOKEN_INVALID", "Invalid preview token timestamps", false, nil},
		{"a30_nonce_empty", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			return auth.Authorize(craftRaw(auth, claimsJSON(func(m map[string]any) {
				m["nonce"] = ""
			})), ref, "usr_demo", PurposePreview)
		}, "PREVIEW_TOKEN_INVALID", "Preview nonce is missing", false, nil},
		{"a32_nonce_int", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			return auth.Authorize(craftRaw(auth, claimsJSON(func(m map[string]any) {
				m["nonce"] = int64(5)
			})), ref, "usr_demo", PurposePreview)
		}, "PREVIEW_TOKEN_INVALID", "Preview nonce is missing", false, nil},
		{"a33_bool_iat", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, 0)
			other := ref
			other.Revision = 1
			raw := `{"artifact_id":"` + probeArtID + `","audience":"` + DefaultAudience +
				`","exp":100,"iat":true,"nonce":"` + probeNonce + `","principal_id":"usr_demo"` +
				`,"purpose":"preview","revision":1,"sha256":"` + probeSHA() +
				`","workspace_id":"` + probeWSID + `"}`
			return auth.Authorize(craftRaw(auth, raw), other, "usr_demo", PurposePreview)
		}, "", "", false, func(t *testing.T, claims map[string]any) {
			if claims["iat"] != true {
				t.Errorf("a33 iat = %#v; Python-verified true (bool is an int subclass)", claims["iat"])
			}
			if claims["exp"] != int64(100) {
				t.Errorf("a33 exp = %#v; Python-verified 100", claims["exp"])
			}
		}},
		{"a35_signature_whitespace", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			return auth.Authorize(" "+craftRaw(auth, claimsJSON(nil))+" ", ref, "usr_demo",
				PurposePreview)
		}, "PREVIEW_TOKEN_INVALID", "Preview token signature is invalid", false, nil},
		{"a36_authorizer_mismatch_secret", func(t *testing.T) (map[string]any, error) {
			issuer, _ := New([]byte(strings.Repeat("z", 32)), 300,
				WithClock(func() float64 { return float64(probeNow) }),
				WithNonceSource(func() string { return probeNonce }))
			grant, _ := issuer.Issue(ref, "usr_demo", PurposePreview)
			return newAuthorizer(t, 300, probeNow).Authorize(grant["token"].(string), ref,
				"usr_demo", PurposePreview)
		}, "PREVIEW_TOKEN_INVALID", "Preview token signature is invalid", false, nil},
		{"a37_non_ascii_signature", func(t *testing.T) (map[string]any, error) {
			return newAuthorizer(t, 300, probeNow).Authorize("abc.\u00e9", ref, "usr_demo",
				PurposePreview)
		}, "", "TypeError: comparing strings with non-ASCII characters is not supported", true, nil},
		{"a38_non_ascii_encoded", func(t *testing.T) (map[string]any, error) {
			return newAuthorizer(t, 300, probeNow).Authorize("\u00e9.abc", ref, "usr_demo",
				PurposePreview)
		}, "", "UnicodeEncodeError: 'ascii' codec can't encode character '\\xe9' in position 0: ordinal not in range(128)",
			true, nil},
		{"a39_bool_revision_binding", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			other := ref
			other.Revision = 1
			return auth.Authorize(craftRaw(auth, claimsJSON(func(m map[string]any) {
				m["revision"] = true
			})), other, "usr_demo", PurposePreview)
		}, "", "", false, func(t *testing.T, claims map[string]any) {
			if claims["revision"] != true {
				t.Errorf("a39 revision = %#v; Python-verified true", claims["revision"])
			}
		}},
		{"a40_float_revision_binding", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			raw := `{"artifact_id":"` + probeArtID + `","audience":"` + DefaultAudience +
				`","exp":` + strconv.FormatInt(probeNow+300, 10) + `,"iat":` + strconv.FormatInt(probeNow, 10) +
				`,"nonce":"` + probeNonce + `","principal_id":"usr_demo","purpose":"preview"` +
				`,"revision":3.0,"sha256":"` + probeSHA() + `","workspace_id":"` + probeWSID + `"}`
			return auth.Authorize(craftRaw(auth, raw), ref, "usr_demo", PurposePreview)
		}, "", "", false, func(t *testing.T, claims map[string]any) {
			if claims["revision"] != float64(3) {
				t.Errorf("a40 revision = %#v; Python-verified 3.0", claims["revision"])
			}
		}},
		{"a41_float_exp_timestamps", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			raw := `{"artifact_id":"` + probeArtID + `","audience":"` + DefaultAudience +
				`","exp":1700000300.0,"iat":` + strconv.FormatInt(probeNow, 10) + `,"nonce":"` + probeNonce +
				`","principal_id":"usr_demo","purpose":"preview","revision":3,"sha256":"` +
				probeSHA() + `","workspace_id":"` + probeWSID + `"}`
			return auth.Authorize(craftRaw(auth, raw), ref, "usr_demo", PurposePreview)
		}, "PREVIEW_TOKEN_INVALID", "Invalid preview token timestamps", false, nil},
		{"a42_huge_int_exp", func(t *testing.T) (map[string]any, error) {
			auth := newAuthorizer(t, 300, probeNow)
			raw := `{"artifact_id":"` + probeArtID + `","audience":"` + DefaultAudience +
				`","exp":1000000000000000000000000000000,"iat":1,"nonce":"` + probeNonce +
				`","principal_id":"usr_demo","purpose":"preview","revision":3,"sha256":"` +
				probeSHA() + `","workspace_id":"` + probeWSID + `"}`
			return auth.Authorize(craftRaw(auth, raw), ref, "usr_demo", PurposePreview)
		}, "PREVIEW_TOKEN_INVALID", "Preview token exceeds configured TTL", false, nil},
	}
	for _, tc := range cases {
		claims, err := tc.run(t)
		if tc.wantPlain {
			if err == nil || err.Error() != tc.wantText {
				t.Errorf("%s: err = %v; Python-verified %q", tc.name, err, tc.wantText)
			}
			var e *Error
			if errors.As(err, &e) {
				t.Errorf("%s: must be an uncaught plain error, got *Error %v", tc.name, e)
			}
			continue
		}
		if tc.wantCode != "" {
			wantCodeMessage(t, tc.name, err, tc.wantCode, tc.wantText)
			continue
		}
		if err != nil {
			t.Errorf("%s: unexpected error %v", tc.name, err)
			continue
		}
		if len(claims) != 10 {
			t.Errorf("%s: claims keys = %d; Python-verified 10", tc.name, len(claims))
		}
		if tc.checkClaim != nil {
			tc.checkClaim(t, claims)
		}
	}
}

func TestNonceStoreCrossLanguage(t *testing.T) {
	type step struct {
		nonce    string
		expires  int64
		now      int64
		wantCode string // "" = allowed
	}
	cases := []struct {
		name  string
		steps []step
	}{
		{"n1_replay", []step{{"a", 10, 0, ""}, {"a", 10, 0, "PREVIEW_NONCE_REPLAYED"}}},
		{"n2_prune_at_expiry", []step{{"a", 10, 0, ""}, {"a", 10, 10, ""}}},
		{"n3_prune_before_expiry", []step{{"a", 10, 0, ""}, {"a", 10, 9, "PREVIEW_NONCE_REPLAYED"}}},
		{"n4_two_nonces", []step{{"a", 10, 0, ""}, {"b", 20, 1, ""},
			{"b", 20, 2, "PREVIEW_NONCE_REPLAYED"}}},
	}
	for _, tc := range cases {
		store := NewSingleUseNonces()
		for i, s := range tc.steps {
			err := store.Consume(s.nonce, s.expires, s.now)
			if s.wantCode == "" {
				if err != nil {
					t.Errorf("%s step %d: unexpected error %v", tc.name, i, err)
				}
				continue
			}
			wantCodeMessage(t, tc.name, err, s.wantCode, "Preview token was already used")
		}
	}
}

func TestDescriptorCrossLanguage(t *testing.T) {
	ref := mustRef(t)
	pptx := ref
	pptx.MediaType = PptxMime
	xlsx := ref
	xlsx.MediaType = XlsxMime
	pdf := ref
	pdf.MediaType = PdfMime
	html := htmlRef(t)

	type tc struct {
		name       string
		ref        Ref
		validation map[string]any
		want       map[string]any
		wantErr    string
	}
	base := func(kind any, pageCount, slideCount any, sheets []any,
		libre bool) map[string]any {
		return map[string]any{
			"artifact_id": probeArtID, "workspace_id": probeWSID, "media_type": ref.MediaType,
			"sha256": probeSHA(), "revision": int64(3), "size_bytes": int64(12),
			"kind": kind, "page_count": pageCount, "slide_count": slideCount,
			"sheets": sheets, "requires_libreoffice_for_visual_preview": libre,
			"authorization": AuthorizationNote,
		}
	}
	cases := []tc{
		{"v1_docx", ref, map[string]any{"kind": "docx", "page_count": int64(3), "sheets": nil},
			base("docx", int64(3), nil, []any{}, true), ""},
		{"v2_pptx", pptx, map[string]any{"kind": "pptx", "slide_count": int64(4)},
			func() map[string]any {
				m := base("pptx", nil, int64(4), []any{}, true)
				m["media_type"] = PptxMime
				return m
			}(), ""},
		{"v3_xlsx_sheets", xlsx, map[string]any{"kind": "xlsx", "sheets": []any{
			map[string]any{"name": "Sheet1", "max_row": int64(2), "max_column": int64(3),
				"formula_count": int64(0)}},
		}, func() map[string]any {
			m := base("xlsx", nil, nil, []any{map[string]any{"name": "Sheet1",
				"max_row": int64(2), "max_column": int64(3), "formula_count": int64(0)}}, true)
			m["media_type"] = XlsxMime
			return m
		}(), ""},
		{"v4_pdf", pdf, map[string]any{"kind": "pdf"}, func() map[string]any {
			m := base("pdf", nil, nil, []any{}, false)
			m["media_type"] = PdfMime
			return m
		}(), ""},
		{"v5_kind_none", ref, map[string]any{"kind": nil}, base(nil, nil, nil, []any{}, false), ""},
		{"v6_kind_unknown", ref, map[string]any{"kind": "txt"}, base("txt", nil, nil, []any{}, false), ""},
		{"v7_sheets_str", ref, map[string]any{"kind": "xlsx", "sheets": "abc"},
			base("xlsx", nil, nil, []any{"a", "b", "c"}, true), ""},
		{"v8_sheets_dict", ref, map[string]any{"kind": "xlsx", "sheets": map[string]any{"name": int64(1)}},
			base("xlsx", nil, nil, []any{"name"}, true), ""},
		{"v9_sheets_empty", ref, map[string]any{"kind": "docx", "sheets": []any{}},
			base("docx", nil, nil, []any{}, true), ""},
		{"v10_empty_validation", ref, map[string]any{}, base(nil, nil, nil, []any{}, false), ""},
		{"v11_html_descriptor", html, map[string]any{"kind": nil}, func() map[string]any {
			m := base(nil, nil, nil, []any{}, false)
			m["media_type"] = "text/html"
			return m
		}(), ""},
		{"v12_extra_validation_keys", ref, map[string]any{"kind": "docx", "extra": int64(1),
			"page_count": int64(0)}, base("docx", int64(0), nil, []any{}, true), ""},
		{"v13_sheets_list_copy", ref, map[string]any{"kind": "xlsx",
			"sheets": []any{map[string]any{"name": "S"}}},
			base("xlsx", nil, nil, []any{map[string]any{"name": "S"}}, true), ""},
		{"v14_kind_list", ref, map[string]any{"kind": []any{}}, nil,
			"TypeError: unhashable type: 'list'"},
		{"v15_kind_int", ref, map[string]any{"kind": int64(5)}, base(int64(5), nil, nil, []any{}, false), ""},
	}
	for _, tc := range cases {
		got, err := Descriptor(tc.ref, tc.validation)
		if tc.wantErr != "" {
			if err == nil || err.Error() != tc.wantErr {
				t.Errorf("%s: err = %v; Python-verified %q", tc.name, err, tc.wantErr)
			}
			continue
		}
		if err != nil {
			t.Errorf("%s: unexpected error %v", tc.name, err)
			continue
		}
		if !reflect.DeepEqual(got, tc.want) {
			t.Errorf("%s: got %#v; Python-verified %#v", tc.name, got, tc.want)
		}
	}
}

// TestDefaultAuthorizerRoundTrip exercises the production defaults the probe
// stubs out: the real clock (time.time) and the crypto/rand nonce source
// (secrets.token_urlsafe(18) → 24 URL-safe characters).
func TestDefaultAuthorizerRoundTrip(t *testing.T) {
	auth, err := New([]byte(probeSecret), 300)
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	ref := mustRef(t)
	grant, err := auth.Issue(ref, "usr_demo", PurposePreview)
	if err != nil {
		t.Fatalf("Issue: %v", err)
	}
	token := grant["token"].(string)
	parts := strings.SplitN(token, ".", 2)
	payload, err := decodeBase64URL(parts[0])
	if err != nil {
		t.Fatalf("payload decode: %v", err)
	}
	var claims map[string]any
	if err := json.Unmarshal(payload, &claims); err != nil {
		t.Fatalf("payload json: %v", err)
	}
	nonce, _ := claims["nonce"].(string)
	if len(nonce) != 24 {
		t.Errorf("default nonce = %q (%d chars); Python secrets.token_urlsafe(18) is 24 chars",
			nonce, len(nonce))
	}
	if strings.ContainsAny(nonce, "+/=") {
		t.Errorf("default nonce %q is not URL-safe unpadded base64", nonce)
	}
	claims, err = auth.Authorize(token, ref, "usr_demo", PurposePreview)
	if err != nil {
		t.Fatalf("Authorize: %v", err)
	}
	if claims["exp"] != claims["iat"].(int64)+300 {
		t.Errorf("exp-iat = %v; want the configured TTL 300", claims)
	}
}

// TestDescriptorSheetsCopyIsIndependent guards the defensive copy of `sheets`
// (the descriptor must not alias caller state it could later mirror).
func TestDescriptorSheetsCopyIsIndependent(t *testing.T) {
	ref := mustRef(t)
	sheets := []any{map[string]any{"name": "S"}}
	got, err := Descriptor(ref, map[string]any{"kind": "xlsx", "sheets": sheets})
	if err != nil {
		t.Fatalf("descriptor: %v", err)
	}
	sheets[0] = map[string]any{"name": "mutated"}
	entry := got["sheets"].([]any)[0].(map[string]any)
	if entry["name"] != "S" {
		t.Errorf("descriptor aliased caller's sheets slice: %#v", entry)
	}
}
