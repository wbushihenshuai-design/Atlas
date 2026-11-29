"""Cross-language probe for internal/artifactpreview (Go port of the pure
preview-descriptor / grant logic in services/documents/preview.py, exercised by
services/artifacts/router.py's preview + download grant routes).

Run from the repo root:  python internal/artifactpreview/testdata/probe_artifactpreview.py

Executes the REAL owner code, in-process, stdlib only, no network, no source
modification:

  - services/documents/models.py ArtifactRef.from_value / validate (the grant
    binding input built by ArtifactService._artifact_ref).
  - services/documents/preview.py _assert_previewable, _b64encode/_b64decode,
    _SingleUseNonces.consume, PreviewAuthorizer.__init__/issue/authorize and
    preview_descriptor().
  - Tokens for the negative cases are crafted with the authorizer's OWN
    _b64encode + _signature methods (real production code), so every branch
    below is reached through the real implementation.
  - Determinism: the clock is a fixed integer and `preview.secrets` is replaced
    with a stub exposing token_urlsafe()->"nonce_fixed_1" (module attribute
    substitution inside this probe only; the stdlib module is untouched).

Each case prints one JSON line {"case", "out"}; the literal outputs are
hardcoded as alignment pins in internal/artifactpreview/artifactpreview_test.go.
"""
from __future__ import annotations

import base64
import datetime
import json
import platform
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import services.documents.preview as preview  # noqa: E402
from services.documents.errors import DocumentError, PreviewAuthorizationError  # noqa: E402
from services.documents.models import ArtifactRef  # noqa: E402
from services.documents.preview import PreviewAuthorizer, _SingleUseNonces, preview_descriptor  # noqa: E402
from services.documents.security import DOCX_MIME, PDF_MIME, PPTX_MIME, XLSX_MIME  # noqa: E402

SECRET = b"0123456789abcdef0123456789abcdef"
AUDIENCE = "atlas.documents.preview"
FIXED_NOW = 1_700_000_000
ART_ID = "art_00000000-0000-7000-8000-000000000000"
WS_ID = "ws_00000000-0000-7000-8000-000000000000"
RUN_ID = "run_00000000-0000-7000-8000-000000000000"
SHA = "a" * 64

ART = {
    "artifact_id": ART_ID,
    "workspace_id": WS_ID,
    "uri": f"artifact://{ART_ID}",
    "media_type": DOCX_MIME,
    "size_bytes": 12,
    "sha256": SHA,
    "revision": 3,
    "created_by_run_id": RUN_ID,
    "created_at": "2026-01-01T00:00:00.000Z",
}

HTML_ART = dict(ART, media_type="text/html")


class FakeSecrets:
    def token_urlsafe(self, n):
        return "nonce_fixed_1"


preview.secrets = FakeSecrets()


def emit(case, out):
    print(json.dumps({"case": case, "out": out}, ensure_ascii=False))


def describe(exc):
    return {"raised": f"{type(exc).__name__}: {exc}",
            "code": getattr(exc, "code", None)}


def run(fn):
    try:
        return {"ok": fn()}
    except Exception as exc:  # every branch is a real owner exception
        return describe(exc)


def authorizer(ttl=300, now=FIXED_NOW, secret=SECRET):
    return PreviewAuthorizer(secret, ttl_seconds=ttl, clock=lambda: now)


def b64(data: bytes) -> str:
    return preview._b64encode(data)


def b64decode_hex(value: str) -> str:
    return preview._b64decode(value).hex()


def claims_json(claims) -> str:
    return json.dumps(claims, sort_keys=True, separators=(",", ":"))


def canonical(claims) -> bytes:
    return claims_json(claims).encode("utf-8")


def claims_for(artifact=ART, principal="usr_demo", purpose="preview", now=FIXED_NOW, ttl=300):
    return {
        "artifact_id": artifact["artifact_id"],
        "revision": artifact["revision"],
        "workspace_id": artifact["workspace_id"],
        "principal_id": principal,
        "purpose": purpose,
        "audience": AUDIENCE,
        "sha256": artifact["sha256"],
        "iat": now,
        "exp": now + ttl,
        "nonce": "nonce_fixed_1",
    }


def craft(auth, claims=None, encoded=None):
    if encoded is None:
        encoded = b64(canonical(claims))
    return f"{encoded}.{auth._signature(encoded)}"


def grant_and_payload(auth, artifact=ART, principal="usr_demo", purpose="preview"):
    grant = auth.issue(artifact, principal_id=principal, purpose=purpose)
    encoded = grant["token"].split(".")[0]
    return grant, preview._b64decode(encoded).decode("utf-8")


def main():
    emit("python", {"version": platform.python_version(), "platform": sys.platform})
    emit("consts", {"docx": DOCX_MIME, "pptx": PPTX_MIME, "xlsx": XLSX_MIME, "pdf": PDF_MIME,
                    "audience": AUDIENCE})

    # ---- _b64encode ----
    emit("b1_b64_empty", b64(b""))
    emit("b2_b64_ascii", b64(b"hello?"))
    emit("b3_b64_binary", b64(bytes([0, 1, 2, 253, 254, 255])))
    emit("b4_b64_no_padding", b64(b"ab"))
    emit("b5_b64_two_padding", b64(b"a"))

    # ---- _b64decode (Python ignores non-alphabet chars and appends padding) ----
    for case, value in [
        ("b6_decode_empty", ""),
        ("b7_decode_bang", "!!!"),
        ("b8_decode_one_char", "a"),
        ("b9_decode_three_chars", "abc"),
        ("b10_decode_five_chars", "abcde"),
        ("b11_decode_six_chars", "abcdef"),
        ("b12_decode_padded", "YQ=="),
        ("b13_decode_no_pad", "YWJjZA"),
        ("b14_decode_all_eq", "===="),
        ("b15_decode_mid_eq", "a=b"),
        ("b16_decode_double", "YQ==YQ=="),
        ("b17_decode_odd_pad", "AA=A"),
        ("b18_decode_urlsafe", "-_"),
        ("b19_decode_urlsafe_word", "YWJj-_"),
        ("b20_decode_non_ascii", "\u00e9"),
        ("b21_decode_space", "Y Q"),
    ]:
        emit(case, run(lambda v=value: b64decode_hex(v)))

    # ---- PreviewAuthorizer.__init__ guards (plain ValueError) ----
    emit("c1_secret_short", run(lambda: authorizer(secret=b"x" * 31).ttl_seconds))
    emit("c2_secret_str", run(lambda: authorizer(secret="x" * 32).ttl_seconds))
    emit("c3_ttl_zero", run(lambda: authorizer(ttl=0).ttl_seconds))
    emit("c4_ttl_3601", run(lambda: authorizer(ttl=3601).ttl_seconds))
    emit("c5_ttl_1", run(lambda: authorizer(ttl=1).ttl_seconds))
    emit("c6_ttl_3600", run(lambda: authorizer(ttl=3600).ttl_seconds))

    # ---- ArtifactRef.from_value (grant binding input) ----
    emit("f1_valid_mapping", run(lambda: ArtifactRef.from_value(ART).to_dict()))

    def coerce_numeric_strings():
        ref = ArtifactRef.from_value(dict(ART, size_bytes="5", revision="2"))
        return {"size_bytes": ref.size_bytes, "revision": ref.revision}

    emit("f2_coerce_numeric_strings", run(coerce_numeric_strings))
    emit("f3_bad_int", run(lambda: ArtifactRef.from_value(dict(ART, size_bytes="abc")).to_dict()))
    emit("f4_float_int_truncates", run(lambda: ArtifactRef.from_value(dict(ART, size_bytes=1.9)).size_bytes))
    emit("f5_revision_zero", run(lambda: ArtifactRef.from_value(dict(ART, revision=0)).to_dict()))
    emit("f6_sha_uppercase", run(lambda: ArtifactRef.from_value(dict(ART, sha256="A" * 64)).to_dict()))
    emit("f7_uri_mismatch", run(lambda: ArtifactRef.from_value(dict(ART, uri="artifact://other")).to_dict()))
    emit("f8_created_at_none", run(lambda: ArtifactRef.from_value(dict(ART, created_at=None)).created_at))
    emit("f10_created_at_datetime", run(lambda: ArtifactRef.from_value(dict(
        ART, created_at=datetime.datetime(2026, 5, 6, 7, 8, 9, tzinfo=datetime.timezone.utc))).created_at))
    emit("f11_media_uppercase", run(lambda: ArtifactRef.from_value(
        dict(ART, media_type="Text/HTML")).to_dict()))
    emit("f12_bad_workspace", run(lambda: ArtifactRef.from_value(dict(ART, workspace_id="bad")).to_dict()))
    emit("f14_size_none", run(lambda: ArtifactRef.from_value(dict(ART, size_bytes=None)).to_dict()))
    emit("f15_sha_none", run(lambda: ArtifactRef.from_value(dict(ART, sha256=None)).to_dict()))
    emit("f16_empty_created_at", run(lambda: ArtifactRef.from_value(dict(ART, created_at="")).to_dict()))
    emit("f17_artifact_id_int", run(lambda: ArtifactRef.from_value(dict(ART, artifact_id=123)).to_dict()))
    emit("f18_extra_keys_ignored", run(lambda: ArtifactRef.from_value(dict(ART, extra=1)).size_bytes))

    missing = dict(ART)
    del missing["created_at"]
    emit("f19_missing_key", run(lambda: ArtifactRef.from_value(missing).to_dict()))
    emit("f20_primitive_value", run(lambda: ArtifactRef.from_value(5).to_dict()))

    class Fake:
        pass

    emit("f21_object_without_field", run(lambda: ArtifactRef.from_value(Fake()).to_dict()))

    # ---- _assert_previewable ----
    emit("g1_docx_previewable", run(lambda: preview._assert_previewable(ArtifactRef.from_value(ART))))
    emit("g2_html_unsupported", run(lambda: preview._assert_previewable(
        ArtifactRef.from_value(HTML_ART))))
    emit("g3_svg_unsupported", run(lambda: preview._assert_previewable(
        ArtifactRef.from_value(dict(ART, media_type="image/svg+xml")))))
    emit("g4_plain_unsupported", run(lambda: preview._assert_previewable(
        ArtifactRef.from_value(dict(ART, media_type="text/plain")))))

    # ---- issue() ----
    emit("i1_issue_docx", run(lambda: grant_and_payload(authorizer())))
    emit("i2_issue_download_html", run(lambda: grant_and_payload(
        authorizer(), artifact=HTML_ART, purpose="download")))
    emit("i3_issue_preview_html", run(lambda: grant_and_payload(
        authorizer(), artifact=HTML_ART, purpose="preview")))
    emit("i4_issue_bad_purpose", run(lambda: grant_and_payload(
        authorizer(), purpose="bogus")))
    emit("i5_issue_blank_purpose_html", run(lambda: grant_and_payload(
        authorizer(), artifact=HTML_ART, purpose="bogus")))
    emit("i6_issue_empty_principal", run(lambda: grant_and_payload(
        authorizer(), principal="")))
    emit("i7_issue_unicode_principal", run(lambda: grant_and_payload(
        authorizer(), principal="usr_\u00e9\u00df/\u4e2d")))
    emit("i8_issue_control_principal", run(lambda: grant_and_payload(
        authorizer(), principal="usr_a\tb\nc\"d\\e\x7f")))
    emit("i9_issue_emoji_principal", run(lambda: grant_and_payload(
        authorizer(), principal="usr_\U0001f600")))
    emit("i10_issue_ttl_60", run(lambda: grant_and_payload(authorizer(ttl=60))))
    emit("i11_issue_mapping_extra_keys", run(lambda: grant_and_payload(
        authorizer(), artifact=dict(ART, extra=1))))
    emit("i12_issue_ref_object", run(lambda: grant_and_payload(
        authorizer(), artifact=ArtifactRef.from_value(ART))))

    # ---- authorize(): happy path + binding + timestamps + nonce ----
    def roundtrip(artifact=ART, principal="usr_demo", purpose="preview", ttl=300, now=FIXED_NOW):
        auth = authorizer(ttl=ttl, now=now)
        grant = auth.issue(artifact, principal_id=principal, purpose=purpose)
        return auth.authorize(grant["token"], artifact, principal_id=principal, purpose=purpose)

    def replay():
        auth = authorizer()
        grant = auth.issue(ART, principal_id="usr_demo")
        auth.authorize(grant["token"], ART, principal_id="usr_demo")
        return auth.authorize(grant["token"], ART, principal_id="usr_demo")

    def authorize_crafted(claims, artifact=ART, principal="usr_demo", purpose="preview",
                          ttl=300, now=FIXED_NOW):
        auth = authorizer(ttl=ttl, now=now)
        return auth.authorize(craft(auth, claims), artifact, principal_id=principal,
                              purpose=purpose)

    def authorize_raw(token, artifact=ART, principal="usr_demo", purpose="preview",
                      ttl=300, now=FIXED_NOW):
        auth = authorizer(ttl=ttl, now=now)
        return auth.authorize(token, artifact, principal_id=principal, purpose=purpose)

    emit("a1_roundtrip", run(roundtrip))
    emit("a2_replay", run(replay))
    emit("a3_expired_next_second", run(lambda: roundtrip(now=FIXED_NOW)))  # issued at now
    emit("a3b_expired_after_ttl", run(lambda: authorize_crafted(
        claims_for(now=FIXED_NOW, ttl=300), now=FIXED_NOW + 301)))
    emit("a3c_exp_at_now", run(lambda: authorize_crafted(
        claims_for(now=FIXED_NOW, ttl=300), now=FIXED_NOW + 300)))
    emit("a4_iat_future", run(lambda: authorize_crafted(
        claims_for(now=FIXED_NOW + 31, ttl=100), now=FIXED_NOW)))
    emit("a5_iat_future_30_ok", run(lambda: authorize_crafted(
        claims_for(now=FIXED_NOW + 30, ttl=100), now=FIXED_NOW)))
    emit("a6_ttl_exceeded", run(lambda: authorize_crafted(
        claims_for(now=FIXED_NOW, ttl=301))))
    emit("a7_wrong_artifact", run(lambda: authorize_crafted(
        claims_for(), artifact=dict(ART, artifact_id="art_11111111-1111-7111-8111-111111111111",
                                    uri="artifact://art_11111111-1111-7111-8111-111111111111"))))
    emit("a8_wrong_principal", run(lambda: authorize_crafted(claims_for(), principal="usr_other")))
    emit("a9_purpose_mismatch", run(lambda: authorize_crafted(
        claims_for(purpose="download"), purpose="preview")))
    emit("a10_wrong_sha", run(lambda: authorize_crafted(
        claims_for(), artifact=dict(ART, sha256="b" * 64))))
    emit("a11_wrong_revision", run(lambda: authorize_crafted(
        claims_for(), artifact=dict(ART, revision=4))))
    emit("a12_unsupported_before_token", run(lambda: authorize_raw(
        "garbage", artifact=HTML_ART)))
    emit("a13_bad_purpose_before_token", run(lambda: authorize_raw(
        "garbage", purpose="bogus")))
    emit("a14_no_dot", run(lambda: authorize_raw("nodot")))
    emit("a15_three_parts", run(lambda: authorize_raw("a.b.c")))
    emit("a16_empty_token", run(lambda: authorize_raw("")))
    emit("a17_non_str_token", run(lambda: authorize_raw(5)))
    emit("a18_token_8193", run(lambda: authorize_raw("a" * 8193)))
    emit("a19_token_8192", run(lambda: authorize_raw("a" * 8192)))
    emit("a20_non_ascii_token", run(lambda: authorize_raw("\u00e9" * 10)))
    emit("a21_bad_signature", run(lambda: authorize_raw("abc.def")))
    emit("a22_undecodable_encoded", run(lambda: authorize_raw(
        f"!!!.{authorizer()._signature('!!!')}")))
    emit("a23_not_utf8_claims", run(lambda: authorize_raw(
        craft(authorizer(), encoded=b64(b"\xff\xfe")))))
    emit("a24_not_json_claims", run(lambda: authorize_raw(
        craft(authorizer(), encoded=b64(b"notjson")))))
    emit("a25_claims_list", run(lambda: authorize_raw(
        craft(authorizer(), encoded=b64(b'[{"a": 1}]')))))
    emit("a26_extra_claim_key", run(lambda: authorize_crafted(
        dict(claims_for(), extra=1))))
    no_nonce = {k: v for k, v in claims_for().items() if k != "nonce"}
    emit("a27_missing_claim_key", run(lambda: authorize_crafted(no_nonce)))
    emit("a28_iat_str", run(lambda: authorize_crafted(dict(claims_for(), iat="1"))))
    emit("a29_exp_float", run(lambda: authorize_crafted(dict(claims_for(), exp=1.5))))
    emit("a30_nonce_empty", run(lambda: authorize_crafted(dict(claims_for(), nonce=""))))
    emit("a31_nonce_none", run(lambda: authorize_crafted(dict(claims_for(), nonce=None))))
    emit("a32_nonce_int", run(lambda: authorize_crafted(dict(claims_for(), nonce=5))))
    emit("a33_bool_iat", run(lambda: authorize_crafted(
        {"artifact_id": ART_ID, "revision": 1, "workspace_id": WS_ID,
         "principal_id": "usr_demo", "purpose": "preview", "audience": AUDIENCE,
         "sha256": SHA, "iat": True, "exp": 100, "nonce": "nonce_fixed_1"},
        artifact=dict(ART, revision=1), now=0, ttl=300)))
    emit("a34_missing_field_ref", run(lambda: authorize_raw(
        craft(authorizer(), claims_for()), artifact=dict(ART, artifact_id="123"))))
    emit("a35_signature_whitespace", run(lambda: authorize_raw(
        f" {craft(authorizer(), claims_for())} ")))
    emit("a36_authorizer_mismatch_secret", run(lambda: (
        authorizer().authorize(
            authorizer(secret=b"z" * 32).issue(ART, principal_id="usr_demo")["token"],
            ART, principal_id="usr_demo"))))
    emit("a37_non_ascii_signature", run(lambda: authorize_raw("abc.\u00e9")))
    emit("a38_non_ascii_encoded", run(lambda: authorize_raw("\u00e9.abc")))
    emit("a39_bool_revision_binding", run(lambda: authorize_crafted(
        dict(claims_for(), revision=True), artifact=dict(ART, revision=1), now=FIXED_NOW,
        ttl=300)))
    emit("a40_float_revision_binding", run(lambda: authorize_crafted(
        dict(claims_for(), revision=3.0), now=FIXED_NOW, ttl=300)))
    emit("a41_float_exp_timestamps", run(lambda: authorize_crafted(
        dict(claims_for(), exp=1700000300.0))))
    emit("a42_huge_int_exp", run(lambda: authorize_crafted(
        dict(claims_for(), exp=10**30, iat=1))))

    # ---- _SingleUseNonces (pruning + replay) ----
    def nonce_case(steps):
        store = _SingleUseNonces()
        out = []
        for nonce, exp, now in steps:
            try:
                store.consume(nonce, exp, now)
                out.append({"nonce": nonce, "ok": True})
            except DocumentError as exc:
                out.append({"nonce": nonce, "ok": False, "code": exc.code,
                            "message": str(exc)})
        return out

    emit("n1_replay", nonce_case([("a", 10, 0), ("a", 10, 0)]))
    emit("n2_prune_at_expiry", nonce_case([("a", 10, 0), ("a", 10, 10)]))
    emit("n3_prune_before_expiry", nonce_case([("a", 10, 0), ("a", 10, 9)]))
    emit("n4_two_nonces", nonce_case([("a", 10, 0), ("b", 20, 1), ("b", 20, 2)]))

    # ---- preview_descriptor ----
    ref = ArtifactRef.from_value(ART)
    html_ref = ArtifactRef.from_value(HTML_ART)
    emit("v1_docx", run(lambda: preview_descriptor(ref, {"kind": "docx", "page_count": 3,
                                                         "sheets": None})))
    emit("v2_pptx", run(lambda: preview_descriptor(
        ArtifactRef.from_value(dict(ART, media_type=PPTX_MIME)),
        {"kind": "pptx", "slide_count": 4})))
    emit("v3_xlsx_sheets", run(lambda: preview_descriptor(
        ArtifactRef.from_value(dict(ART, media_type=XLSX_MIME)),
        {"kind": "xlsx", "sheets": [{"name": "Sheet1", "max_row": 2, "max_column": 3,
                                     "formula_count": 0}]})))
    emit("v4_pdf", run(lambda: preview_descriptor(
        ArtifactRef.from_value(dict(ART, media_type=PDF_MIME)), {"kind": "pdf"})))
    emit("v5_kind_none", run(lambda: preview_descriptor(ref, {"kind": None})))
    emit("v6_kind_unknown", run(lambda: preview_descriptor(ref, {"kind": "txt"})))
    emit("v7_sheets_str", run(lambda: preview_descriptor(ref, {"kind": "xlsx", "sheets": "abc"})))
    emit("v8_sheets_dict", run(lambda: preview_descriptor(ref, {"kind": "xlsx",
                                                                "sheets": {"name": 1}})))
    emit("v9_sheets_empty", run(lambda: preview_descriptor(ref, {"kind": "docx", "sheets": []})))
    emit("v10_empty_validation", run(lambda: preview_descriptor(ref, {})))
    emit("v11_html_descriptor", run(lambda: preview_descriptor(html_ref, {"kind": None})))
    emit("v12_extra_validation_keys", run(lambda: preview_descriptor(
        ref, {"kind": "docx", "extra": 1, "page_count": 0})))
    emit("v13_sheets_list_copy", run(lambda: preview_descriptor(
        ref, {"kind": "xlsx", "sheets": ({"name": "S"},)})))
    emit("v14_kind_list", run(lambda: preview_descriptor(ref, {"kind": []})))
    emit("v15_kind_int", run(lambda: preview_descriptor(ref, {"kind": 5})))


if __name__ == "__main__":
    main()