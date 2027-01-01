import base64
import json

import httpx
import pytest
from botocore.exceptions import ClientError

from app.core.config import Settings
from app.storage import sage_r2
from app.storage.r2 import R2Storage


def settings(**kw):
    return Settings(hive_r2_egress_enabled=True,
                    hive_r2_egress_read_token="r"*43,
                    hive_r2_egress_write_token="w"*43, **kw)


def mock(monkeypatch, handler):
    original = httpx.Client
    monkeypatch.setattr(sage_r2.httpx, "Client",
                        lambda **kw: original(transport=httpx.MockTransport(handler), **kw))


def test_selected_uses_only_fixed_sage_route(monkeypatch):
    calls = []
    def handle(request):
        calls.append(request)
        data = json.loads(request.content)
        assert data == {"lane":"uploads","bucket":"ops-chat-uploads","Key":"a"}
        assert request.headers["Authorization"] == "Bearer " + "r"*43
        return httpx.Response(200,json={"contract":"hive-r2-v1","operation":"head","result":{"ContentLength":3,"ETag":'"x"',"LastModified":"2027-01-01T00:00:00Z"}})
    mock(monkeypatch,handle)
    store = R2Storage(settings())
    value = store.head_object("a",read_only=True)
    assert value.size_bytes == 3 and value.etag == "x"
    assert str(calls[0].url) == sage_r2.ORIGIN+"head"
    with pytest.raises(RuntimeError):
        store.head_object("a",bucket="brand-assets")
    assert len(calls)==1


def test_invalid_or_absent_receipts_distinguished(monkeypatch):
    responses = iter([httpx.Response(404,json={"error":"route_not_found"}),
                      httpx.Response(404,json={"code":"not_found"}),
                      httpx.Response(302,headers={"Location":"https://evil.example"})])
    mock(monkeypatch, lambda r: next(responses))
    store = R2Storage(settings())
    with pytest.raises(RuntimeError):
        store.head_object("a")
    with pytest.raises(FileNotFoundError):
        store.head_object("a")
    with pytest.raises(RuntimeError):
        store.head_object("a")


def test_atomic_write_preserves_precondition(monkeypatch):
    def handle(request):
        p = json.loads(base64.urlsafe_b64decode(request.headers["X-Sage-R2-Parameters"]))
        assert p["IfNoneMatch"] == "*" and request.content == b"abc"
        return httpx.Response(412,json={"code":"precondition_failed"})
    mock(monkeypatch,handle)
    store = R2Storage(settings())
    with pytest.raises(ClientError) as exc:
        store.client().put_object(Bucket="ops-chat-uploads",Key="a",Body=b"abc",IfNoneMatch="*")
    assert exc.value.response["ResponseMetadata"]["HTTPStatusCode"]==412
    with pytest.raises(ClientError):
        store.client(read_only=True).put_object(Bucket="ops-chat-uploads",Key="a",Body=b"abc")


def test_stream_and_size_validation(monkeypatch):
    meta = base64.b64encode(json.dumps({"ContentLength":3,"LastModified":"2027-01-01T00:00:00Z"}).encode()).decode()
    class Stream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"abc"
    mock(monkeypatch,lambda r:httpx.Response(200,stream=Stream(),headers={"X-Sage-R2-Result":"hive-r2-v1","X-Sage-R2-Metadata":meta}))
    stream = R2Storage(settings()).open_object("a")
    assert stream.body.read(2)==b"ab"
    assert stream.body.read()==b"c"
    stream.body.close()


def test_upload_uses_existing_descriptor_not_a_second_path_open(monkeypatch, tmp_path):
    import hashlib
    file = tmp_path / "known-staged-data.txt"
    file.write_bytes(b"synthetic")
    calls = []

    def handle(request):
        calls.append(request)
        assert request.headers["Content-Length"] == "9"
        assert request.content == b"synthetic"
        return httpx.Response(200, json={"contract": "hive-r2-v1", "operation": "put",
                                        "result": {"ETag": '"a"'}})

    mock(monkeypatch, handle)
    store = R2Storage(settings())
    result = store.put_file(file, "a", "text/plain")
    assert result.size_bytes == 9
    assert result.sha256 == hashlib.sha256(b"synthetic").hexdigest()
    assert len(calls) == 1
    assert not hasattr(store.client(), "upload_file")


def test_legacy_upload_uses_same_rewound_descriptor(monkeypatch, tmp_path):
    import hashlib
    from pathlib import Path

    file = tmp_path / "fixture.txt"
    file.write_bytes(b"original")

    class Legacy:
        def upload_fileobj(self, handle, bucket, key, ExtraArgs):
            # Replacing the name cannot change which bytes are transferred.
            replacement = file.with_suffix(".new")
            replacement.write_bytes(b"attacker")
            replacement.replace(file)
            assert handle.tell() == 0
            assert handle.read() == b"original"
            assert bucket == "ops-chat-uploads"
            assert key == "a"

    store = R2Storage(Settings(cf_r2_account_id="synthetic",
                               cf_r2_access_key_id="synthetic",
                               cf_r2_secret_access_key="synthetic"))
    monkeypatch.setattr(store, "client", lambda **kwargs: Legacy())
    result = store.put_file(Path(file), "a", "text/plain")
    assert result.size_bytes == 8
    assert result.sha256 == hashlib.sha256(b"original").hexdigest()



def test_selected_r2_rejects_retained_s3_credentials():
    assert not sage_r2.configured(settings(cf_r2_access_key_id="legacy-fixture"), True)
    assert not sage_r2.configured(settings(r2_read_secret_access_key="legacy-fixture"), False)

