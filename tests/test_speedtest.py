"""Юнит- и локальные интеграционные тесты для speedtest.py."""

from __future__ import annotations

import contextlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import speedtest


class TestValidation(unittest.TestCase):
    def test_valid_urls(self) -> None:
        self.assertEqual(
            speedtest.validate_url("https://example.com/image.jpg"),
            "https://example.com/image.jpg",
        )
        self.assertEqual(
            speedtest.validate_url("  http://localhost:8000/file.bin?size=100  "),
            "http://localhost:8000/file.bin?size=100",
        )

    def test_invalid_urls(self) -> None:
        invalid_cases = [
            "",
            "   ",
            "example.com/image.jpg",
            "ftp://example.com/image.jpg",
            "https://",
            "://missing-scheme",
        ]
        for url in invalid_cases:
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    speedtest.validate_url(url)


class TestSummaryAndFormatting(unittest.TestCase):
    def test_calculate_summary_exact_math(self) -> None:
        results = [
            speedtest.RequestResult(
                index=i,
                status_code=200,
                bytes_downloaded=1_000_000,
                elapsed_seconds=0.2,
            )
            for i in range(1, 11)
        ]

        summary = speedtest.calculate_summary("https://example.com/img.png", results)

        self.assertEqual(summary.request_count, 10)
        self.assertEqual(summary.total_bytes, 10_000_000)
        self.assertAlmostEqual(summary.total_seconds, 2.0, places=6)
        self.assertAlmostEqual(summary.average_seconds, 0.2, places=6)
        # 10 000 000 bytes * 8 bits / 2.0 s / 1 000 000 = 40.0 Mbps
        self.assertAlmostEqual(summary.speed_mbps, 40.0, places=6)

    def test_calculate_summary_zero_bytes_and_zero_time(self) -> None:
        results = [
            speedtest.RequestResult(
                index=1,
                status_code=200,
                bytes_downloaded=0,
                elapsed_seconds=0.0,
            )
        ]
        summary = speedtest.calculate_summary("https://example.com/empty", results)
        self.assertEqual(summary.total_bytes, 0)
        self.assertEqual(summary.speed_mbps, 0.0)
        self.assertEqual(results[0].speed_mbps, 0.0)

    def test_calculate_summary_empty_results_raises(self) -> None:
        with self.assertRaises(ValueError):
            speedtest.calculate_summary("https://example.com/img.png", [])

    def test_format_bytes(self) -> None:
        self.assertEqual(speedtest.format_bytes(512), "512 B")
        self.assertEqual(speedtest.format_bytes(1_500), "1.50 KB")
        self.assertEqual(speedtest.format_bytes(2_500_000), "2.50 MB")
        self.assertEqual(speedtest.format_bytes(1_250_000_000), "1.25 GB")


class TestParseArgs(unittest.TestCase):
    def test_defaults(self) -> None:
        args = speedtest.parse_args(["https://example.com/test.jpg"])
        self.assertEqual(args.url, "https://example.com/test.jpg")
        self.assertEqual(args.requests, 10)
        self.assertEqual(args.timeout, 30.0)

    def test_custom_flags(self) -> None:
        args = speedtest.parse_args(
            ["https://example.com/test.jpg", "-n", "5", "-t", "12.5"]
        )
        self.assertEqual(args.requests, 5)
        self.assertEqual(args.timeout, 12.5)

    def test_invalid_flags_exit(self) -> None:
        for bad_argv in (
            ["https://example.com/test.jpg", "-n", "0"],
            ["https://example.com/test.jpg", "-t", "-1"],
            ["https://example.com/test.jpg", "-n", "abc"],
        ):
            with self.subTest(argv=bad_argv):
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    with self.assertRaises(SystemExit):
                        speedtest.parse_args(bad_argv)


class TestIntegrationWithLocalServer(unittest.TestCase):
    payload: bytes = b"x" * 100_000  # 100 KB

    @classmethod
    def setUpClass(cls) -> None:
        cls.lock = threading.Lock()
        cls.reset_metrics()

        payload = cls.payload
        lock = cls.lock

        class TestHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/payload":
                    with lock:
                        cls.in_flight += 1
                        cls.max_in_flight = max(cls.max_in_flight, cls.in_flight)
                        cls.request_count += 1
                        cls.received_headers.append(dict(self.headers.items()))
                    try:
                        # Небольшая задержка позволяет проверить строго последовательные вызовы
                        time.sleep(0.01)
                        self.send_response(200)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                    finally:
                        with lock:
                            cls.in_flight -= 1
                elif self.path == "/not-found":
                    self.send_response(404)
                    self.end_headers()
                elif self.path == "/slow":
                    time.sleep(0.35)
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")
                else:
                    self.send_response(500)
                    self.end_headers()

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    @classmethod
    def reset_metrics(cls) -> None:
        cls.in_flight = 0
        cls.max_in_flight = 0
        cls.request_count = 0
        cls.received_headers: list[dict[str, str]] = []

    def setUp(self) -> None:
        self.reset_metrics()

    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def test_ten_sequential_requests(self) -> None:
        progress_indices: list[int] = []
        summary = speedtest.run_speed_test(
            url=self._url("/payload"),
            request_count=10,
            timeout=5.0,
            on_progress=lambda result, _total: progress_indices.append(result.index),
        )

        self.assertEqual(self.request_count, 10)
        self.assertEqual(self.max_in_flight, 1)
        self.assertEqual(progress_indices, list(range(1, 11)))
        self.assertEqual(summary.request_count, 10)
        self.assertEqual(summary.total_bytes, 10 * len(self.payload))
        self.assertGreater(summary.average_seconds, 0.0)
        self.assertGreater(summary.speed_mbps, 0.0)

        first_headers = {k.lower(): v for k, v in self.received_headers[0].items()}
        self.assertEqual(first_headers.get("cache-control"), "no-cache")
        self.assertEqual(first_headers.get("accept-encoding"), "identity")
        self.assertEqual(first_headers.get("user-agent"), speedtest.USER_AGENT)

    def test_cli_main_success(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            exit_code = speedtest.main([self._url("/payload")])

        self.assertEqual(exit_code, 0)
        self.assertEqual(stderr.getvalue(), "")
        output = stdout.getvalue()
        self.assertIn("Запросов выполнено: 10", output)
        self.assertIn("1 000 000 байт", output)
        self.assertIn("Mbps (Мбит/с)", output)

    def test_cli_main_http_404_error(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            exit_code = speedtest.main([self._url("/not-found")])

        self.assertEqual(exit_code, 1)
        self.assertIn("HTTP-ошибкой 404", stderr.getvalue())

    def test_cli_main_timeout_error(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            exit_code = speedtest.main([self._url("/slow"), "-n", "1", "-t", "0.1"])

        self.assertEqual(exit_code, 1)
        self.assertIn("таймаут", stderr.getvalue())

    def test_cli_main_invalid_url(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            exit_code = speedtest.main(["not-a-valid-url"])

        self.assertEqual(exit_code, 1)
        self.assertIn("Некорректный URL", stderr.getvalue())

    def test_cli_main_incomplete_read_error(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch.object(
                speedtest,
                "measure_request",
                side_effect=http.client.IncompleteRead(b"partial", expected=100),
            ),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            exit_code = speedtest.main(["https://example.com/file.bin", "-n", "1"])

        self.assertEqual(exit_code, 1)
        self.assertIn("Ошибка HTTP-протокола", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
