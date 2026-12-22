"""Uploads against a small HTTP server that redirects the way WebHDFS does."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from offlake.config import Config
from offlake.hdfs import Hdfs, HdfsError


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _reply(self, status, body=None, **headers):
        data = json.dumps(body).encode() if body is not None else b""
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_PUT(self):
        state, url = self.server.state, urlsplit(self.path)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if "datanode" in parse_qs(url.query):
            state["files"][url.path] = body[:state["keep"]]
            return self._reply(201)
        assert body == b"", "the NameNode must not be sent the file"
        if state["refuse"]:
            return self._reply(403, {"RemoteException": {
                "exception": "SafeModeException", "message": "Name node is in safe mode.\nmore"}})
        # The in-cluster name, which resolves nowhere outside Docker.
        self._reply(307, Location=f"http://datanode:9864{url.path}?datanode=1")

    def do_GET(self):
        path, state = urlsplit(self.path).path, self.server.state
        if path not in state["files"]:
            return self._reply(404, {"RemoteException": {
                "exception": "FileNotFoundException", "message": "no such file"}})
        self._reply(200, {"FileStatus": {"length": len(state["files"][path]), "type": "FILE"}})


@pytest.fixture
def server():
    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    http.state = {"files": {}, "refuse": False, "keep": None}
    threading.Thread(target=http.serve_forever, args=(0.01,), daemon=True).start()
    yield http
    http.shutdown()
    http.server_close()


@pytest.fixture
def hdfs(server):
    port = server.server_address[1]
    return Hdfs(Config.from_env({"HDFS_HTTP_PORT": str(port),
                                 "HDFS_DATA_PROXY": f"datanode:9864=127.0.0.1:{port}"}))


@pytest.fixture
def local(tmp_path):
    path = tmp_path / "f.parquet"
    path.write_bytes(b"PAR1" * 100_000)
    return path


PATH = "/lake/raw/tracking/frame/part_capture_id=7/run_1/f.parquet"


def test_upload_goes_through_the_redirect_and_arrives_whole(server, hdfs, local):
    hdfs.upload(local, PATH)
    assert server.state["files"] == {"/webhdfs/v1" + PATH: local.read_bytes()}


def test_a_refusal_gives_the_reason(server, hdfs, local):
    server.state["refuse"] = True
    with pytest.raises(HdfsError, match="Name node is in safe mode.$"):
        hdfs.upload(local, PATH)


def test_a_short_file_is_noticed(server, hdfs, local):
    server.state["keep"] = 1000
    with pytest.raises(HdfsError, match="1000 bytes in HDFS, but 400000 were sent"):
        hdfs.upload(local, PATH)


@pytest.mark.parametrize("path", [
    "/", "/lake", "/lake/raw/tracking", "/lake/raw/tracking_other/x",
    "/lake/raw/tracking/../other", "/user/hive"])
def test_nothing_outside_the_lake_folder_is_touched(server, hdfs, local, path):
    with pytest.raises(HdfsError, match="outside the lake folder"):
        hdfs.delete(path)
    with pytest.raises(HdfsError, match="outside the lake folder"):
        hdfs.upload(local, path)


def test_a_missing_folder_has_no_folders(hdfs):
    assert hdfs.folders("/lake/raw/tracking/frame") == []


def test_when_hdfs_is_down_the_message_says_how_to_start_it():
    with pytest.raises(HdfsError, match="make lake-up"):
        Hdfs(Config.from_env({"HDFS_HTTP_PORT": "9"})).check()
