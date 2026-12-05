"""Download a tagged extension from the public GitHub project, without Blender APIs."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import os
import re
import tempfile
import tomllib
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zipfile import BadZipFile, ZipFile

REPO = "DmXgDr/mmd-bridge-bake-blender-4.5-5.2"
LATEST = "https://api.github.com/repos/" + REPO + "/releases/latest"
RAW = "https://raw.githubusercontent.com/" + REPO
PACKAGE = "mmd_bridge_bake"
MAX_ARCHIVE = 128 * 1024 * 1024


class UpdateError(Exception):
    pass


def version_number(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d+\.\d+\.\d+", value):
        raise UpdateError("GitHub 返回的正式版本号无效")
    return tuple(map(int, value.split(".")))


def open_url(url):
    return urlopen(Request(url, headers={"User-Agent": "MMD-Bridge-Bake-Updater"}), timeout=20)


def small_file(url, limit, opener):
    with closing(opener(url)) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise UpdateError("GitHub 返回的数据超过预期大小")
    return data


def verify(path, version, digest):
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise UpdateError("安装包校验失败，请重新检查更新")
    with ZipFile(path) as archive:
        meta = tomllib.loads(archive.read("blender_manifest.toml").decode("utf-8"))
        if meta.get("id") != PACKAGE or meta.get("version") != version or meta.get("type") != "add-on":
            raise UpdateError("安装包的插件名称或版本与发行版不符")


def check_and_download(current, directory, cancelled, opener=open_url):
    try:
        release = json.loads(small_file(LATEST, 2 * 1024 * 1024, opener))
        if release.get("draft") or release.get("prerelease"):
            raise UpdateError("GitHub 尚未提供正式版")
        tag = release["tag_name"]
        if not tag.startswith("v"):
            raise UpdateError("GitHub 正式版标签无效")
        version = tag[1:]
        if version_number(version) <= version_number(current):
            return None
        name = f"{PACKAGE}-{version}.zip"
        base = f"{RAW}/{tag}/downloads/"
        checksum = small_file(base + name + ".sha256", 512, opener).decode("ascii").strip().split()
        if len(checksum) != 2 or checksum[1] != name or not re.fullmatch(r"[a-fA-F0-9]{64}", checksum[0]):
            raise UpdateError("发行版校验文件与安装包不符")
        digest = checksum[0].lower()
        path = directory / name
        if path.is_file():
            try:
                verify(path, version, digest)
                return version, path, digest
            except (UpdateError, BadZipFile, KeyError, ValueError):
                pass
        temporary = None
        try:
            with closing(opener(base + name)) as response, tempfile.NamedTemporaryFile(
                dir=directory, prefix=".mmd-bridge-", suffix=".part", delete=False
            ) as stream:
                temporary = Path(stream.name)
                total = 0
                while block := response.read(256 * 1024):
                    if cancelled.is_set():
                        raise UpdateError("已取消更新检查")
                    total += len(block)
                    if total > MAX_ARCHIVE:
                        raise UpdateError("下载大小超过限制")
                    stream.write(block)
            verify(temporary, version, digest)
            if cancelled.is_set():
                raise UpdateError("已取消更新检查")
            os.replace(temporary, path)
            return version, path, digest
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    except HTTPError as exc:
        if exc.code in (403, 429):
            raise UpdateError("GitHub 暂时限制了请求，请稍后重试") from exc
        raise UpdateError(f"GitHub 未能提供更新文件（HTTP {exc.code}）") from exc
    except (URLError, TimeoutError, ConnectionError) as exc:
        raise UpdateError("无法连接 GitHub，请检查网络后重试") from exc
