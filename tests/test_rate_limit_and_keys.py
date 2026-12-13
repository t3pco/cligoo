"""Tests for 429 retry, extension-less upload keys and empty-folder skipping."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import pytest

from cligoo.api import DegooClient, DegooRateLimitError


def _resp(status: int, payload: dict | None = None, headers: dict | None = None) -> httpx.Response:
    req = httpx.Request("POST", "https://example.invalid/graphql")
    return httpx.Response(status, json=payload or {}, headers=headers or {}, request=req)


def test_gql_retries_on_429_then_succeeds():
    client = DegooClient(token="t")
    ok = _resp(200, {"data": {"x": 1}})
    client._http = MagicMock()
    client._http.post.side_effect = [_resp(429, headers={"Retry-After": "0"}), _resp(429), ok]
    with patch("cligoo.api.time.sleep") as sleep:
        assert client._gql("query { x }") == {"x": 1}
    assert client._http.post.call_count == 3
    assert sleep.call_count == 2


def test_gql_gives_up_after_repeated_429():
    client = DegooClient(token="t")
    client._http = MagicMock()
    client._http.post.return_value = _resp(429)
    with patch("cligoo.api.time.sleep"), pytest.raises(DegooRateLimitError):
        client._gql("query { x }")
    assert client._http.post.call_count == 8
    # After giving up, the client sends nothing more.
    with pytest.raises(DegooRateLimitError):
        client._gql("query { y }")
    assert client._http.post.call_count == 8


def test_min_interval_spaces_calls(monkeypatch):
    monkeypatch.setenv("CLIGOO_API_MIN_INTERVAL", "2")
    client = DegooClient(token="t")
    client._http = MagicMock()
    client._http.post.return_value = _resp(200, {"data": {"x": 1}})
    clock = [100.0]
    with (
        patch("cligoo.api.time.monotonic", side_effect=lambda: clock[0]),
        patch("cligoo.api.time.sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)) as sleep,
    ):
        client._gql("query { x }")
        client._gql("query { x }")
    assert sleep.call_args_list[0].args[0] == pytest.approx(2.0)


def test_min_interval_defaults_to_off(monkeypatch):
    monkeypatch.delenv("CLIGOO_API_MIN_INTERVAL", raising=False)
    with patch("cligoo.config.load_config", return_value={}):
        assert DegooClient(token="t")._min_interval == 0.0


@pytest.mark.parametrize(
    ("filename", "folder", "suffix"),
    [("config", "PFX/unknown/", ""), ("photo.JPG", "PFX/jpg/", ".jpg")],
)
def test_upload_key_for_files_with_and_without_extension(tmp_path, filename, folder, suffix):
    f = tmp_path / filename
    f.write_bytes(b"x")
    client = DegooClient(token="t")
    auth = {"BaseURL": "https://gcs.invalid", "KeyPrefix": "PFX/", "PolicyBase64": "p", "Signature": "s"}
    captured = {}

    def fake_post(url, data=None, files=None, timeout=None):
        captured["key"] = data["key"]
        return MagicMock(status_code=204, text="")

    with (
        patch.object(client, "_checksum", return_value="CHK", create=True),
        patch("cligoo.api.httpx.post", side_effect=fake_post),
        patch.object(
            client, "_gql", return_value={"getBucketWriteAuth4": [{"AuthData": auth}], "setUploadFile3": "OK"}
        ),
    ):
        try:
            client.upload(str(f), "123")
        except Exception:  # noqa: BLE001 - only the key sent to storage matters here
            pass
    assert "key" in captured, "upload() never reached the storage POST"
    key = captured["key"]
    assert key.startswith(folder)
    assert key.endswith(suffix) if suffix else "." not in key.rsplit("/", 1)[-1]


def test_recursive_download_lists_all_pages_and_skips_folder_placeholders(tmp_path):
    from cligoo.cli import _collect_download_tasks

    client = MagicMock()
    client.is_folder.side_effect = lambda item: item.get("Category") == 2
    top = [
        {"ID": "1", "Name": "data", "Category": 2},
        {"ID": "2", "Name": "data", "Category": 0, "Size": "0"},  # placeholder left next to the real folder
        {"ID": "3", "Name": "config", "Category": 0, "Size": "155"},  # extension-less file: keep
    ]
    client.list_dir.side_effect = lambda folder_id, limit=100: top if folder_id == "root" else []
    tasks = _collect_download_tasks(client, "root", "repo", tmp_path)
    assert [t[1] for t in tasks] == ["config"]
    assert all(call.kwargs.get("limit", 100) is None for call in client.list_dir.call_args_list)
