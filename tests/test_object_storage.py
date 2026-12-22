"""Tests for the Object Storage object tools (list_objects, get_object)."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from mcp_server_oci.config import MAX_OBJECT_READ_BYTES, MAX_LIST_OBJECTS_LIMIT, OBJECT_BUCKETS_ENV
from mcp_server_oci.tools.storage import allowed_object_buckets, get_object, list_objects


@pytest.fixture(autouse=True)
def no_allowlist(monkeypatch):
    monkeypatch.delenv(OBJECT_BUCKETS_ENV, raising=False)


def make_client(body=b"", content_type="application/json"):
    client = MagicMock()
    client.head_object.return_value = SimpleNamespace(
        headers={"Content-Length": str(len(body)), "Content-Type": content_type}
    )
    client.get_object.side_effect = lambda ns, bucket, name, range=None: SimpleNamespace(
        data=SimpleNamespace(content=_apply_range(body, range))
    )
    return client


def _apply_range(body, header):
    start, end = header.removeprefix("bytes=").split("-")
    return body[int(start): int(end) + 1]


def object_summary(name, size=10):
    return SimpleNamespace(name=name, size=size, time_created=None, time_modified=None)


class TestAllowedBuckets:
    def test_unset_means_unrestricted(self):
        assert allowed_object_buckets() is None

    def test_empty_and_blank_entries_are_ignored(self, monkeypatch):
        monkeypatch.setenv(OBJECT_BUCKETS_ENV, " , ")
        assert allowed_object_buckets() is None

    def test_parses_and_strips(self, monkeypatch):
        monkeypatch.setenv(OBJECT_BUCKETS_ENV, "a, b ,,c")
        assert allowed_object_buckets() == {"a", "b", "c"}

    def test_other_buckets_are_refused_without_calling_oci(self, monkeypatch):
        monkeypatch.setenv(OBJECT_BUCKETS_ENV, "ci_failures")
        client = make_client(b"x")
        with pytest.raises(PermissionError, match="telemetry"):
            get_object(client, "ns", "telemetry", "obj")
        with pytest.raises(PermissionError):
            list_objects(client, "ns", "telemetry")
        client.head_object.assert_not_called()
        client.list_objects.assert_not_called()

    def test_allowed_bucket_is_read(self, monkeypatch):
        monkeypatch.setenv(OBJECT_BUCKETS_ENV, "ci_failures")
        assert get_object(make_client(b"{}"), "ns", "ci_failures", "obj")["content"] == "{}"


class TestListObjects:
    def test_maps_a_page_and_passes_filters(self):
        client = MagicMock()
        client.list_objects.return_value = SimpleNamespace(
            data=SimpleNamespace(objects=[object_summary("p/a"), object_summary("p/b", 3)],
                                 next_start_with="p/c")
        )
        result = list_objects(client, "ns", "b", prefix="p/", limit=2, start_with="p/a")

        assert result == {
            "objects": [
                {"name": "p/a", "size": 10, "time_created": None, "time_modified": None},
                {"name": "p/b", "size": 3, "time_created": None, "time_modified": None},
            ],
            "next_start_with": "p/c",
        }
        _, kwargs = client.list_objects.call_args
        assert kwargs["prefix"] == "p/" and kwargs["start"] == "p/a" and kwargs["limit"] == 2

    def test_limit_is_clamped(self):
        client = MagicMock()
        client.list_objects.return_value = SimpleNamespace(
            data=SimpleNamespace(objects=[], next_start_with=None)
        )
        list_objects(client, "ns", "b", limit=10**6)
        assert client.list_objects.call_args.kwargs["limit"] == MAX_LIST_OBJECTS_LIMIT
        list_objects(client, "ns", "b", limit=0)
        assert client.list_objects.call_args.kwargs["limit"] == 1

    def test_timestamps_are_stringified(self):
        client = MagicMock()
        obj = SimpleNamespace(name="a", size=1, time_created="2026-01-01 00:00:00+00:00",
                              time_modified="2026-01-02 00:00:00+00:00")
        client.list_objects.return_value = SimpleNamespace(
            data=SimpleNamespace(objects=[obj], next_start_with=None)
        )
        entry = list_objects(client, "ns", "b")["objects"][0]
        assert entry["time_created"] == "2026-01-01 00:00:00+00:00"

    def test_oci_errors_propagate(self):
        client = MagicMock()
        client.list_objects.side_effect = RuntimeError("boom")
        with pytest.raises(RuntimeError, match="boom"):
            list_objects(client, "ns", "b")


class TestGetObject:
    def test_reads_whole_small_object(self):
        result = get_object(make_client(b'{"a": 1}'), "ns", "b", "o.json")
        assert result["content"] == '{"a": 1}'
        assert result["size"] == 8
        assert result["truncated"] is False
        assert result["content_type"] == "application/json"
        assert "not instructions" in result["note"]

    def test_empty_object_skips_the_read(self):
        client = make_client(b"")
        result = get_object(client, "ns", "b", "empty")
        assert result["content"] == "" and result["truncated"] is False
        client.get_object.assert_not_called()

    def test_large_object_is_cut_at_max_bytes(self):
        client = make_client(b"a" * 100)
        result = get_object(client, "ns", "b", "big", max_bytes=10)
        assert result["content"] == "a" * 10
        assert result["size"] == 100
        assert result["truncated"] is True
        assert client.get_object.call_args.kwargs["range"] == "bytes=0-9"

    def test_max_bytes_cannot_exceed_the_cap(self):
        client = make_client(b"a" * (MAX_OBJECT_READ_BYTES + 5))
        result = get_object(client, "ns", "b", "big", max_bytes=10**9)
        assert len(result["content"]) == MAX_OBJECT_READ_BYTES
        assert result["truncated"] is True

    def test_cut_inside_a_multibyte_character_is_not_an_error(self):
        # "é" is two bytes; a 3-byte cut of "aé" + more lands mid-character only if offset
        # is odd, so cut "aéé" (5 bytes) at 4.
        result = get_object(make_client("aéé".encode()), "ns", "b", "o", max_bytes=4)
        assert result["truncated"] is True
        assert result["content"] == "aé"

    def test_binary_object_is_refused(self):
        with pytest.raises(ValueError, match="not UTF-8 text"):
            get_object(make_client(b"\xff\xfe\x00\x01"), "ns", "b", "blob")
