"""P05 profile isolation + launch policy negatives/positives. No real browser."""
from __future__ import annotations

import pytest

from services.browser.profile import (
    BrowserError,
    assert_not_personal,
    dedicated_profile_dir,
    launch_args,
    read_devtools_endpoint,
)


def test_dedicated_profile_created_under_base(tmp_path):
    profile = dedicated_profile_dir(tmp_path, "sess1")
    assert profile.exists()
    assert profile == (tmp_path / "sess1").resolve()


@pytest.mark.parametrize("session_id", ["../evil", "a/b", "", "x" * 200])
def test_invalid_session_id_rejected(tmp_path, session_id):
    with pytest.raises(BrowserError) as exc:
        dedicated_profile_dir(tmp_path, session_id)
    assert exc.value.code == "VALIDATION_FAILED"


def test_assert_not_personal_refuses_personal_root(tmp_path):
    personal = tmp_path / "personal"
    personal.mkdir()
    with pytest.raises(BrowserError) as exc:
        assert_not_personal(personal / "Default", [personal])
    assert exc.value.code == "FORBIDDEN"


def test_assert_not_personal_allows_dedicated(tmp_path):
    personal = tmp_path / "personal"
    personal.mkdir()
    dedicated = tmp_path / "app" / "s1"
    dedicated.mkdir(parents=True)
    assert_not_personal(dedicated, [personal])  # must not raise


def test_launch_args_isolated_and_ephemeral(tmp_path):
    args = launch_args(tmp_path / "p")
    assert "--remote-debugging-port=0" in args
    assert f"--user-data-dir={tmp_path / 'p'}" in args
    assert "--remote-debugging-address=127.0.0.1" in args
    # No fixed debugging port may ever be emitted.
    assert [a for a in args if a.startswith("--remote-debugging-port=")] == ["--remote-debugging-port=0"]


def test_read_devtools_endpoint(tmp_path):
    (tmp_path / "DevToolsActivePort").write_text("9222\n/devtools/browser/abc\n", encoding="utf-8")
    port, ws_path = read_devtools_endpoint(tmp_path)
    assert port == 9222
    assert ws_path == "/devtools/browser/abc"


def test_read_devtools_missing_is_retryable(tmp_path):
    with pytest.raises(BrowserError) as exc:
        read_devtools_endpoint(tmp_path)
    assert exc.value.code == "CDP_PORT_UNAVAILABLE"
    assert exc.value.retryable is True


@pytest.mark.parametrize("content", ["notaport\n", "99999\n", "0\n", ""])
def test_read_devtools_invalid_port_rejected(tmp_path, content):
    (tmp_path / "DevToolsActivePort").write_text(content, encoding="utf-8")
    with pytest.raises(BrowserError) as exc:
        read_devtools_endpoint(tmp_path)
    assert exc.value.code == "CDP_PORT_UNAVAILABLE"
