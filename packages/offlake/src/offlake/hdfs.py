"""HDFS over its HTTP interface (WebHDFS), so no Java is needed here.

Uploads are our own two requests: ask the NameNode where to write, then send
the file to the DataNode it names. fsspec does the rest. Its own upload makes
an empty file first and appends to it, which can fail halfway.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import BinaryIO

import fsspec
import requests

from .config import Config

USER = "offlake"

#: Seconds to connect, and to wait for the next byte.
_TIMEOUT = (5, 60)


class HdfsError(RuntimeError):
    """HDFS cannot be reached, or did not do what it was asked."""


class Hdfs:
    def __init__(self, config: Config) -> None:
        self._root = config.lake_root
        self._address = f"{config.namenode_host}:{config.namenode_http_port}"
        self._proxy = config.data_proxy_map()
        self._fs = fsspec.filesystem(
            "webhdfs", host=config.namenode_host, port=config.namenode_http_port, user=USER,
            data_proxy=self._proxy, skip_instance_cache=True)

    def check(self) -> None:
        """Fail early, before anything is read, when HDFS is not running."""
        try:
            self._fs.ls("/")
        except requests.ConnectionError as exc:
            raise HdfsError(f"cannot reach HDFS on {self._address}: "
                            "start it with `make lake-up`") from exc

    def upload(self, local: Path, path: str) -> None:
        """Write one local file to ``path``, folders included, and check its size."""
        self._guard(path)
        ask = requests.put(
            f"http://{self._address}/webhdfs/v1{path}",
            params={"op": "CREATE", "overwrite": "true", "user.name": USER},
            allow_redirects=False, timeout=_TIMEOUT)
        if ask.status_code != 307:
            raise HdfsError(f"HDFS refused to create {path}: {_reason(ask)}")
        target = ask.headers["Location"]
        for name, reachable in self._proxy.items():
            target = target.replace(name, reachable, 1)
        with local.open("rb") as body:
            sent = requests.put(target, data=body, timeout=_TIMEOUT)
        if sent.status_code != 201:
            raise HdfsError(f"HDFS did not store {path}: {_reason(sent)}")
        stored, expected = self._fs.info(path)["size"], os.path.getsize(local)
        if stored != expected:
            raise HdfsError(f"{path} has {stored} bytes in HDFS, but {expected} were sent")

    def folders(self, path: str) -> list[str]:
        """The names of the folders in ``path``; none when it does not exist."""
        return self._names(path, "directory")

    def files(self, path: str) -> list[str]:
        """The names of the files in ``path``; none when it does not exist."""
        return self._names(path, "file")

    def open(self, path: str) -> BinaryIO:
        return self._fs.open(path, "rb")

    def _names(self, path: str, kind: str) -> list[str]:
        try:
            entries = self._fs.ls(path, detail=True)
        except FileNotFoundError:
            return []
        return [e["name"].rsplit("/", 1)[1] for e in entries if e["type"] == kind]

    def is_empty(self, path: str) -> bool:
        return not self._fs.ls(path)

    def delete(self, path: str) -> None:
        """Delete a folder and everything in it. Only ever inside the lake root."""
        self._guard(path)
        self._fs.rm(path, recursive=True)

    def _guard(self, path: str) -> None:
        if not path.startswith(self._root + "/") or ".." in path.split("/"):
            raise HdfsError(f"{path} is outside the lake folder {self._root}")


def _reason(response: requests.Response) -> str:
    try:
        return response.json()["RemoteException"]["message"].splitlines()[0]
    except (ValueError, KeyError, IndexError):
        return f"HTTP {response.status_code}"
