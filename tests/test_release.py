import contextlib
import hashlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from scripts.build_release import build_release
from scripts.download_release import download_release, main as download_main
from scripts.verify_release import verify_release

ROOT = Path(__file__).resolve().parents[1]


class ReleaseTests(unittest.TestCase):
    def _init_source_repo(self, source: Path, version: str = "1.6.1") -> None:
        (source / "daily_fortune").mkdir(parents=True)
        (source / "daily_fortune/__init__.py").write_text(
            f'__version__ = "{version}"\n', encoding="utf-8"
        )
        (source / "main.py").write_text("tagged source\n", encoding="utf-8")
        (source / "LICENSE").write_text("MIT License\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(source)], check=True)
        subprocess.run(
            ["git", "-C", str(source), "config", "user.email", "test@example.com"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(source), "config", "user.name", "Test"],
            check=True,
        )
        subprocess.run(["git", "-C", str(source), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(source), "commit", "-qm", "tagged source"], check=True
        )

    def test_build_release_has_checksum_and_version_guard(self):
        with tempfile.TemporaryDirectory(prefix="fortune-release-") as directory:
            root = Path(directory)
            source = root / "source"
            self._init_source_repo(source, "1.6.1")
            subprocess.run(["git", "-C", str(source), "tag", "v1.6.1"], check=True)
            (source / "main.py").write_text("dirty worktree\n", encoding="utf-8")

            tag = "v1.6.1"
            dist = root / "dist"
            archive, checksum_file = build_release(tag, dist, source)
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            self.assertEqual(archive.name, "daily-fortune-v1.6.1.zip")
            self.assertEqual(checksum_file.read_text(encoding="ascii"),
                             f"{digest}  {archive.name}\n")
            self.assertEqual(verify_release(archive, checksum_file), digest)
            with zipfile.ZipFile(archive) as package:
                names = package.namelist()
                self.assertIn("daily-fortune-v1.6.1/main.py", names)
                self.assertEqual(
                    package.read("daily-fortune-v1.6.1/main.py"), b"tagged source\n"
                )
                self.assertIn("daily-fortune-v1.6.1/daily_fortune/__init__.py", names)
                self.assertIn("daily-fortune-v1.6.1/LICENSE", names)
            with self.assertRaisesRegex(ValueError, "版本标签"):
                build_release("not-a-version", dist, source)
            with self.assertRaisesRegex(ValueError, "未找到 Git 标签"):
                build_release("v0.0.0", dist, source)

    def test_build_release_requires_tag_ref_not_branch_and_resolves_external_relative_dist(self):
        with tempfile.TemporaryDirectory(prefix="fortune-release-branch-") as directory:
            root = Path(directory)
            source = root / "source"
            self._init_source_repo(source, "1.6.1")
            (source / "scripts").mkdir(parents=True)
            shutil.copy2(ROOT / "scripts/build_release.py", source / "scripts/build_release.py")
            shutil.copy2(ROOT / "scripts/verify_release.py", source / "scripts/verify_release.py")
            (source / "daily_fortune/__init__.py").write_text('__version__ = "1.6.2"\n', encoding="utf-8")
            subprocess.run(["git", "-C", str(source), "checkout", "-qb", "v1.6.2"], check=True)
            subprocess.run(["git", "-C", str(source), "add", "."], check=True)
            subprocess.run(["git", "-C", str(source), "commit", "-qm", "branch only v1.6.2"], check=True)

            dist = root / "dist"
            with self.assertRaisesRegex(ValueError, "未找到 Git 标签"):
                build_release("v1.6.2", dist, source)
            self.assertFalse((dist / "daily-fortune-v1.6.2.zip").exists())

            subprocess.run(
                ["git", "-C", str(source), "tag", "-a", "v1.6.2", "-m", "annotated release"],
                check=True,
            )
            archive, checksum_file = build_release("v1.6.2", dist, source)
            verify_release(archive, checksum_file)

            caller_dir = root / "external-caller"
            caller_dir.mkdir()

            proc = subprocess.run(
                [sys.executable, str(source / "scripts/build_release.py"), "v1.6.2", "--dist", "relative-dist"],
                cwd=caller_dir,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            ext_archive = caller_dir / "relative-dist/daily-fortune-v1.6.2.zip"
            ext_checksum = caller_dir / "relative-dist/SHA256SUMS.txt"
            self.assertTrue(ext_archive.is_file())
            self.assertTrue(ext_checksum.is_file())
            self.assertEqual(verify_release(ext_archive, ext_checksum), hashlib.sha256(ext_archive.read_bytes()).hexdigest())
            self.assertFalse((source / "relative-dist").exists())

    def test_download_release_resumes_and_verifies(self):
        payload = b"daily-fortune-resume-test-" * 128
        sha256 = hashlib.sha256(payload).hexdigest()
        checksum_body = f"{sha256}  release.zip\n".encode("ascii")

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/SHA256SUMS.txt":
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(checksum_body)))
                    self.end_headers()
                    self.wfile.write(checksum_body)
                    return
                range_header = self.headers.get("Range")
                if self.path == "/retry-503.zip":
                    if range_header:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{len(payload)}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                    else:
                        self.send_response(503)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                    return
                if self.path == "/chunked-cut.zip":
                    if range_header:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{len(payload)}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                    else:
                        self.connection.sendall(
                            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n20\r\n123456789"
                        )
                        self.close_connection = True
                    return
                start = 0
                if range_header:
                    start = int(range_header.removeprefix("bytes=").split("-", 1)[0])
                    if start >= len(payload):
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{len(payload)}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self.send_response(206)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range",
                                     f"bytes {start}-{len(payload) - 1}/{len(payload)}")
                else:
                    self.send_response(200)
                body = payload[start:]
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with tempfile.TemporaryDirectory(prefix="fortune-download-") as directory:
                base_dir = Path(directory)
                output = base_dir / "release.zip"
                part = output.with_name(output.name + ".part")
                part.write_bytes(payload[:32])
                url = f"http://127.0.0.1:{server.server_port}/release.zip"
                checksum_url = f"http://127.0.0.1:{server.server_port}/SHA256SUMS.txt"

                downloaded = download_release(url, output, sha256)
                self.assertEqual(downloaded.read_bytes(), payload)
                self.assertFalse(part.exists())

                # Exact-length 416 with matching checksum completes directly without extra stale copy.
                exact_out = base_dir / "exact.zip"
                exact_part = exact_out.with_name(exact_out.name + ".part")
                exact_part.write_bytes(payload)
                self.assertEqual(download_release(url, exact_out, sha256).read_bytes(), payload)
                self.assertFalse(exact_part.exists())
                self.assertEqual(list(base_dir.glob("exact.zip.part.stale-*")), [])

                # Over-long stale .part triggering HTTP 416 self-heals while preserving old .part and output.
                overlong_out = base_dir / "overlong.zip"
                overlong_out.write_bytes(b"known-good-overlong")
                overlong_part = overlong_out.with_name(overlong_out.name + ".part")
                stale_overlong_bytes = payload + b"-extra-stale-tail"
                overlong_part.write_bytes(stale_overlong_bytes)
                stderr_buf = io.StringIO()
                with contextlib.redirect_stderr(stderr_buf):
                    res = download_release(url, overlong_out, sha256)
                self.assertEqual(res.read_bytes(), payload)
                self.assertFalse(overlong_part.exists())
                stale_overlong = list(base_dir.glob("overlong.zip.part.stale-*"))
                self.assertEqual(len(stale_overlong), 1)
                self.assertEqual(stale_overlong[0].read_bytes(), stale_overlong_bytes)
                self.assertIn(stale_overlong[0].name, stderr_buf.getvalue())

                # Corrupt shorter .part with real sha256 self-heals on retry and preserves corrupt .part.
                corrupt_heal_out = base_dir / "corrupt-heal.zip"
                corrupt_heal_part = corrupt_heal_out.with_name(corrupt_heal_out.name + ".part")
                corrupt_heal_part.write_bytes(b"corrupt-prefix")
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(download_release(url, corrupt_heal_out, sha256).read_bytes(), payload)
                stale_corrupt_heal = list(base_dir.glob("corrupt-heal.zip.part.stale-*"))
                self.assertEqual(len(stale_corrupt_heal), 1)
                self.assertTrue(stale_corrupt_heal[0].read_bytes().startswith(b"corrupt-prefix"))

                # Wrong expected digest preserves both existing output and stale .part without overwriting output.
                output.write_bytes(b"known-good-release")
                part.write_bytes(b"corrupt-resume-data")
                with self.assertRaisesRegex(ValueError, "校验失败"):
                    download_release(url, output, "0" * 64)
                self.assertEqual(output.read_bytes(), b"known-good-release")
                stale_wrong = list(base_dir.glob("release.zip.part.stale-*"))
                self.assertEqual(len(stale_wrong), 1)
                self.assertTrue(stale_wrong[0].read_bytes().startswith(b"corrupt-resume-data"))
                self.assertEqual(part.read_bytes(), payload)

                # Custom local filename works with --checksum-url (both via remote URL basename and --asset-name).
                renamed_out = base_dir / "custom-local-name.zip"
                with contextlib.redirect_stdout(io.StringIO()):
                    rc1 = download_main([url, str(renamed_out), "--checksum-url", checksum_url])
                self.assertEqual(rc1, 0)
                self.assertEqual(renamed_out.read_bytes(), payload)

                explicit_out = base_dir / "explicit-asset.zip"
                opaque_url = f"http://127.0.0.1:{server.server_port}/download?id=1"
                with contextlib.redirect_stdout(io.StringIO()):
                    rc2 = download_main(
                        [opaque_url, str(explicit_out), "--checksum-url", checksum_url, "--asset-name", "release.zip"]
                    )
                self.assertEqual(rc2, 0)
                self.assertEqual(explicit_out.read_bytes(), payload)

                # Retry hitting HTTP 503 after preserving stale 416 .part still reports both 503 and stale path.
                retry_503_out = base_dir / "retry-503.zip"
                retry_503_out.write_bytes(b"keep-existing-503-target")
                retry_503_part = retry_503_out.with_name(retry_503_out.name + ".part")
                stale_503_bytes = payload + b"-stale-503-tail"
                retry_503_part.write_bytes(stale_503_bytes)
                retry_503_url = f"http://127.0.0.1:{server.server_port}/retry-503.zip"
                err_503 = io.StringIO()
                with contextlib.redirect_stderr(err_503):
                    rc_503 = download_main([retry_503_url, str(retry_503_out), "--sha256", sha256])
                self.assertEqual(rc_503, 1)
                self.assertEqual(retry_503_out.read_bytes(), b"keep-existing-503-target")
                self.assertFalse(retry_503_part.exists())
                stale_503 = list(base_dir.glob("retry-503.zip.part.stale-*"))
                self.assertEqual(len(stale_503), 1)
                self.assertEqual(stale_503[0].read_bytes(), stale_503_bytes)
                self.assertIn("503", err_503.getvalue())
                self.assertIn(str(stale_503[0]), err_503.getvalue())

                # Real HTTP/1.1 chunked disconnect during retry must report IncompleteRead and stale path cleanly.
                chunked_out = base_dir / "chunked-cut.zip"
                chunked_out.write_bytes(b"keep-existing-chunked-target")
                chunked_part = chunked_out.with_name(chunked_out.name + ".part")
                stale_chunked_bytes = payload + b"-stale-chunked-tail"
                chunked_part.write_bytes(stale_chunked_bytes)
                chunked_url = f"http://127.0.0.1:{server.server_port}/chunked-cut.zip"
                err_chunked = io.StringIO()
                with contextlib.redirect_stderr(err_chunked):
                    rc_chunked = download_main([chunked_url, str(chunked_out), "--sha256", sha256])
                self.assertEqual(rc_chunked, 1)
                self.assertEqual(chunked_out.read_bytes(), b"keep-existing-chunked-target")
                stale_chunked = list(base_dir.glob("chunked-cut.zip.part.stale-*"))
                self.assertEqual(len(stale_chunked), 1)
                self.assertEqual(stale_chunked[0].read_bytes(), stale_chunked_bytes)
                self.assertNotIn("Traceback", err_chunked.getvalue())
                self.assertIn("IncompleteRead", err_chunked.getvalue())
                self.assertIn(str(stale_chunked[0]), err_chunked.getvalue())

                # Complete 200 retry readback failure (write-only .part via restrictive umask) must preserve and report stale path.
                if sys.platform != "win32" and os.geteuid() != 0:
                    eacces_out = base_dir / "readback-eacces.zip"
                    eacces_out.write_bytes(b"keep-existing-eacces-target")
                    eacces_part = eacces_out.with_name(eacces_out.name + ".part")
                    stale_eacces_bytes = payload + b"-stale-eacces-tail"
                    eacces_part.write_bytes(stale_eacces_bytes)
                    eacces_proc = subprocess.run(
                        [
                            sys.executable,
                            "-B",
                            "-c",
                            "import os, sys; from scripts.download_release import main; os.umask(0o444); raise SystemExit(main())",
                            url,
                            str(eacces_out),
                            "--sha256",
                            sha256,
                        ],
                        cwd=ROOT,
                        text=True,
                        capture_output=True,
                        timeout=30,
                    )
                    try:
                        self.assertEqual(eacces_proc.returncode, 1, eacces_proc.stdout + eacces_proc.stderr)
                        self.assertEqual(eacces_out.read_bytes(), b"keep-existing-eacces-target")
                        stale_eacces = list(base_dir.glob("readback-eacces.zip.part.stale-*"))
                        self.assertEqual(len(stale_eacces), 1)
                        self.assertEqual(stale_eacces[0].read_bytes(), stale_eacces_bytes)
                        self.assertNotIn("Traceback", eacces_proc.stderr)
                        self.assertIn(str(stale_eacces[0]), eacces_proc.stderr)
                        self.assertIn(str(eacces_part), eacces_proc.stderr)
                        self.assertTrue(eacces_part.exists())
                    finally:
                        if eacces_part.exists():
                            eacces_part.chmod(0o600)
                    self.assertEqual(eacces_part.read_bytes(), payload)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


    def test_dropped_connection_is_reported_as_incomplete_and_resumes(self):
        body = b"release archive " * 4096
        half = len(body) // 2
        starts = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                start = int(self.headers.get("Range", "bytes=0-")[len("bytes="):-1])
                starts.append(start)
                self.send_response(206 if start else 200)
                self.send_header("Content-Length", str(len(body) - start))
                self.end_headers()
                self.wfile.write(body[start:] if start else body[:half])

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with tempfile.TemporaryDirectory(prefix="fortune-download-") as directory:
            output = Path(directory) / "release.zip"
            command = [
                f"http://127.0.0.1:{server.server_port}/release.zip", str(output),
                "--sha256", hashlib.sha256(body).hexdigest(),
            ]
            errors = io.StringIO()
            with contextlib.redirect_stderr(errors):
                self.assertEqual(download_main(command), 1)
            self.assertIn(f"下载中断，还差 {len(body) - half} 字节", errors.getvalue())
            self.assertNotIn("校验失败", errors.getvalue())
            self.assertFalse(output.exists())
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(download_main(command), 0)
            self.assertEqual(output.read_bytes(), body)
        self.assertEqual(starts, [0, half])

if __name__ == "__main__":
    unittest.main()
