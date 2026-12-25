import ssl

import httplib2
import pytest
from google.auth.exceptions import RefreshError, TransportError

from kagglegdrive import _api, errors
from kagglegdrive._api import DriveClient


def test_open_folder_creates_missing_levels_once(client, server):
    first = client.open_folder("ml/it's \\ here")
    assert client.open_folder("ml/it's \\ here") == (first[0], False)
    assert first[1] and server.folders() == ["it's \\ here", "ml"]


def test_ambiguous_folder(client, server):
    server.folder("dup")
    server.folder("dup")
    with pytest.raises(errors.DriveError, match="2 folders at 'dup'"):
        client.open_folder("dup")


@pytest.mark.parametrize("size", [0, 10, 700_000])
def test_upload_and_download_round_trip(client, server, tmp_path, monkeypatch, size):
    monkeypatch.setattr(_api, "_RESUMABLE_ABOVE", 100_000)
    monkeypatch.setattr(_api, "_CHUNK", 256 * 1024)
    source, target = tmp_path / "in.bin", tmp_path / "out.bin"
    source.write_bytes(bytes(i % 251 for i in range(size)))
    uploaded = client.upload(source, 1_700_000_000_123, name="in.bin", parent_id="root-id")
    assert uploaded.size == size and uploaded.modified_ms == 1_700_000_000_123
    client.download(uploaded, target)
    assert target.read_bytes() == source.read_bytes()
    assert (server.count("PUT") > 1) == (size > 100_000)


@pytest.mark.parametrize(
    "status, reason, expected",
    [
        (401, "authError", errors.AuthError),
        (403, "storageQuotaExceeded", errors.StorageFullError),
        (403, "dailyLimitExceeded", errors.RateLimitError),
        (403, "insufficientPermissions", errors.AuthError),
        (403, "insufficientFilePermissions", errors.DriveError),
        (404, "notFound", errors.NotFoundError),
        (400, "badRequest", errors.DriveError),
    ],
)
def test_http_errors_are_translated(client, server, status, reason, expected):
    server.failures.append(("GET", "/changes/startPageToken", status, reason))
    with pytest.raises(expected) as caught:
        client.start_page_token()
    assert type(caught.value) is expected


def test_rate_limits_are_retried(client, server, monkeypatch):
    monkeypatch.setattr("googleapiclient.http.time.sleep", lambda _: None)
    server.failures += [
        ("GET", "/changes/startPageToken", 403, "userRateLimitExceeded"),
        ("GET", "/changes/startPageToken", 503, "backendError"),
    ]
    assert client.start_page_token() == "0"


@pytest.mark.parametrize(
    "raised, expected",
    [
        (httplib2.ServerNotFoundError("x"), errors.NetworkError),
        (TransportError("x"), errors.NetworkError),
        (ssl.SSLError("x"), errors.NetworkError),
        (RefreshError("invalid_grant"), errors.AuthError),
    ],
)
def test_transport_errors_are_translated(monkeypatch, raised, expected):
    monkeypatch.setattr("googleapiclient.http.time.sleep", lambda _: None)

    class Broken:
        def request(self, *args, **kwargs):
            raise raised

    with pytest.raises(expected):
        DriveClient(http_factory=Broken).start_page_token()


def test_abort_stops_a_transfer(client, server, tmp_path):
    server.file("a.txt", b"a", "root-id")
    [file] = client.list_tree("root-id").files.values()
    client.abort.set()
    with pytest.raises(errors.DriveError, match="cancelled"):
        client.download(file, tmp_path / "a")
