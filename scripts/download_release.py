#!/usr/bin/env python3
"""Download a release archive with Range resume support and SHA-256 verification."""

import argparse
import hashlib
import http.client
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import NoReturn


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _raise_with_preserved_stale(error: BaseException, preserved: Path, part: Path) -> NoReturn:
    if isinstance(error, urllib.error.HTTPError):
        error.close()
    if part.exists():
        raise OSError(f"{error}（旧残片已保留至：{preserved}，本次残片：{part}）") from error
    raise OSError(f"{error}（旧残片已保留至：{preserved}）") from error


def _fetch_to_part(url, part, start, timeout):
    headers = {"Accept-Encoding": "identity"}
    if start:
        headers["Range"] = f"bytes={start}-"
    request = urllib.request.Request(url, headers=headers)
    try:
        response = urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        if start and error.code == 416:
            error.close()
            return True
        raise
    status = getattr(response, "status", 200)
    mode = "ab" if start and status == 206 else "wb"
    if status not in (200, 206):
        raise OSError(f"服务器不支持下载（HTTP {status}）。")
    with response, part.open(mode) as stream:
        chunk_size = 1024 * 1024
        while chunk := response.read(chunk_size):
            stream.write(chunk)
            stream.flush()
    # A dropped connection just ends the loop; the unread Content-Length reveals it.
    if missing := getattr(response, "length", None):
        raise OSError(f"下载中断，还差 {missing} 字节。残片已保留，重新运行同一命令可续传：{part}")
    return False


def download_release(url, output, sha256=None, timeout=30):
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    part = output.with_name(output.name + ".part")
    if sha256:
        sha256 = sha256.lower()
        if not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise ValueError("SHA-256 校验值格式异常。")

    start = part.stat().st_size if part.exists() else 0
    got_416 = _fetch_to_part(url, part, start, timeout)
    actual = sha256_file(part) if sha256 else None
    if not got_416 and (sha256 is None or actual == sha256):
        os.replace(part, output)
        return output
    if got_416 and sha256 is not None and actual == sha256:
        os.replace(part, output)
        return output
    if start == 0:
        raise ValueError(f"SHA-256 校验失败：{actual} != {sha256}（已保留残片：{part}）")

    # Preserve an unusable partial file aside and retry once cleanly without Range.
    preserved = output.with_name(f"{output.name}.part.stale-{uuid.uuid4().hex}")
    os.rename(part, preserved)
    try:
        _fetch_to_part(url, part, 0, timeout)
    except (OSError, urllib.error.URLError, http.client.HTTPException) as error:
        _raise_with_preserved_stale(error, preserved, part)
    if sha256:
        try:
            actual = sha256_file(part)
        except OSError as error:
            _raise_with_preserved_stale(error, preserved, part)
        if actual != sha256:
            raise ValueError(
                f"SHA-256 校验失败：{actual} != {sha256}（旧残片已保留至：{preserved}，本次残片：{part}）"
            )
    try:
        os.replace(part, output)
    except OSError as error:
        _raise_with_preserved_stale(error, preserved, part)
    print(f"旧下载残片无法续用，已保留至：{preserved}，并已重新完整下载。", file=sys.stderr)
    return output


def remote_asset_name(url):
    name = urllib.parse.unquote(Path(urllib.parse.urlsplit(url).path).name)
    return name or None


def checksum_from_url(checksum_url, archive_name, *, fallback_names=()):
    request = urllib.request.Request(checksum_url, headers={"Accept-Encoding": "identity"})
    with urllib.request.urlopen(request, timeout=30) as response:
        lines = response.read().decode("ascii").splitlines()
    entries = {}
    for line in lines:
        match = re.fullmatch(r"([0-9a-fA-F]{64})  (.+)", line)
        if match:
            entries[match.group(2)] = match.group(1).lower()
    candidates = [archive_name] if archive_name else []
    for candidate in fallback_names:
        if candidate and candidate not in candidates:
            candidates.append(candidate)
    for candidate in candidates:
        if candidate in entries:
            return entries[candidate]
    target = candidates[0] if candidates else ""
    raise ValueError(f"校验和文件中没有找到：{target}（可用 --asset-name 指定清单中的文件名）")


def main(argv=None):
    parser = argparse.ArgumentParser(description="断点续传下载今日运势发布包")
    parser.add_argument("url")
    parser.add_argument("output")
    parser.add_argument("--sha256")
    parser.add_argument("--checksum-url")
    parser.add_argument("--asset-name", help="校验和清单中的远端文件名（默认从下载地址识别）")
    args = parser.parse_args(argv)
    output = Path(args.output)
    try:
        sha256 = args.sha256
        if args.checksum_url:
            if args.asset_name:
                sha256 = checksum_from_url(args.checksum_url, args.asset_name)
            else:
                remote_name = remote_asset_name(args.url)
                sha256 = checksum_from_url(
                    args.checksum_url,
                    remote_name or output.name,
                    fallback_names=(output.name,),
                )
        if not sha256:
            raise ValueError("请提供 --sha256 或 --checksum-url。")
        downloaded = download_release(args.url, output, sha256)
    except (OSError, UnicodeError, ValueError, urllib.error.URLError, http.client.HTTPException) as error:
        print(f"下载失败：{error}", file=sys.stderr)
        return 1
    print(f"下载成功：{downloaded}")
    print(f"校验和：{sha256_file(downloaded)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
