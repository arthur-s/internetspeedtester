#!/usr/bin/env python3
"""Консольный скрипт для замера скорости скачивания по HTTP(S)."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass
import http.client
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_REQUEST_COUNT = 10
DEFAULT_TIMEOUT_SECONDS = 30.0
CHUNK_SIZE_BYTES = 65_536  # 64 KiB
USER_AGENT = "internet-speed-tester/1.0"


class SpeedTestRequestError(RuntimeError):
    """Ошибка выполнения одного из последовательных HTTP-запросов."""

    def __init__(self, index: int, total: int, message: str) -> None:
        super().__init__(message)
        self.index = index
        self.total = total


@dataclass(frozen=True)
class RequestResult:
    """Метрики одного выполненного HTTP-запроса."""

    index: int
    status_code: int
    bytes_downloaded: int
    elapsed_seconds: float

    @property
    def speed_mbps(self) -> float:
        """Скорость скачивания для этого запроса в Мбит/с (SI: 1 Mbps = 10^6 бит/с)."""
        if self.elapsed_seconds <= 0:
            return 0.0
        return (self.bytes_downloaded * 8) / (self.elapsed_seconds * 1_000_000)


@dataclass(frozen=True)
class SpeedTestSummary:
    """Агрегированные итоги серии последовательных запросов."""

    url: str
    request_count: int
    total_bytes: int
    total_seconds: float
    average_seconds: float
    speed_mbps: float


def validate_url(url: str) -> str:
    """Проверяет, что передан корректный HTTP/HTTPS URL."""
    cleaned = url.strip()
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(
            f"Некорректный URL: {url!r}. Укажите адрес со схемой http:// или https://"
        )
    return cleaned


def format_bytes(num_bytes: int) -> str:
    """Форматирует объём данных в десятичной системе SI (1 MB = 1 000 000 байт)."""
    if num_bytes < 1_000:
        return f"{num_bytes} B"
    if num_bytes < 1_000_000:
        return f"{num_bytes / 1_000:.2f} KB"
    if num_bytes < 1_000_000_000:
        return f"{num_bytes / 1_000_000:.2f} MB"
    return f"{num_bytes / 1_000_000_000:.2f} GB"


def format_int_spaced(value: int) -> str:
    """Форматирует целое число с пробелами в качестве разделителя разрядов."""
    return f"{value:,}".replace(",", " ")


def measure_request(
    url: str,
    index: int,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    chunk_size: int = CHUNK_SIZE_BYTES,
) -> RequestResult:
    """Выполняет один GET-запрос, дожидается полного ответа и возвращает замер."""
    request = urllib.request.Request(
        url,
        method="GET",
        headers={
            "User-Agent": USER_AGENT,
            "Cache-Control": "no-cache",
            "Accept-Encoding": "identity",
        },
    )

    start_time = time.perf_counter()
    with urllib.request.urlopen(request, timeout=timeout) as response:
        bytes_downloaded = 0
        while chunk := response.read(chunk_size):
            bytes_downloaded += len(chunk)
        status_code = response.status
    elapsed_seconds = time.perf_counter() - start_time

    return RequestResult(
        index=index,
        status_code=status_code,
        bytes_downloaded=bytes_downloaded,
        elapsed_seconds=elapsed_seconds,
    )


def calculate_summary(url: str, results: list[RequestResult]) -> SpeedTestSummary:
    """Вычисляет итоговый объём данных, среднее время запроса и скорость в Mbps."""
    if not results:
        raise ValueError("Невозможно рассчитать сводку по пустому списку запросов.")

    total_bytes = sum(result.bytes_downloaded for result in results)
    total_seconds = sum(result.elapsed_seconds for result in results)
    average_seconds = total_seconds / len(results)
    speed_mbps = (
        (total_bytes * 8) / (total_seconds * 1_000_000) if total_seconds > 0 else 0.0
    )

    return SpeedTestSummary(
        url=url,
        request_count=len(results),
        total_bytes=total_bytes,
        total_seconds=total_seconds,
        average_seconds=average_seconds,
        speed_mbps=speed_mbps,
    )


def run_speed_test(
    url: str,
    request_count: int = DEFAULT_REQUEST_COUNT,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    chunk_size: int = CHUNK_SIZE_BYTES,
    on_progress: Callable[[RequestResult, int], None] | None = None,
) -> SpeedTestSummary:
    """Выполняет серию последовательных запросов и возвращает итоговую статистику."""
    validated_url = validate_url(url)
    if request_count < 1:
        raise ValueError("Количество запросов должно быть не меньше 1.")
    if timeout <= 0:
        raise ValueError("Таймаут должен быть положительным числом.")
    if chunk_size < 1:
        raise ValueError("Размер чанка должен быть не меньше 1 байта.")

    results: list[RequestResult] = []
    for index in range(1, request_count + 1):
        try:
            result = measure_request(
                url=validated_url,
                index=index,
                timeout=timeout,
                chunk_size=chunk_size,
            )
        except urllib.error.HTTPError as exc:
            raise SpeedTestRequestError(
                index,
                request_count,
                f"Запрос [{index}/{request_count}] завершился с HTTP-ошибкой {exc.code}: {exc.reason}",
            ) from exc
        except TimeoutError as exc:
            raise SpeedTestRequestError(
                index,
                request_count,
                f"Запрос [{index}/{request_count}] превысил таймаут ({timeout:.1f} с).",
            ) from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                message = (
                    f"Запрос [{index}/{request_count}] превысил таймаут ({timeout:.1f} с)."
                )
            else:
                message = (
                    f"Запрос [{index}/{request_count}] не удалось выполнить: {exc.reason}"
                )
            raise SpeedTestRequestError(index, request_count, message) from exc
        except http.client.HTTPException as exc:
            raise SpeedTestRequestError(
                index,
                request_count,
                f"Ошибка HTTP-протокола на запросе [{index}/{request_count}]: {exc}",
            ) from exc
        except OSError as exc:
            raise SpeedTestRequestError(
                index,
                request_count,
                f"Сетевая ошибка на запросе [{index}/{request_count}]: {exc}",
            ) from exc

        results.append(result)
        if on_progress is not None:
            on_progress(result, request_count)

    return calculate_summary(validated_url, results)


def format_progress(result: RequestResult, total_requests: int) -> str:
    """Форматирует строку прогресса для одного завершённого запроса."""
    width = len(str(total_requests))
    return (
        f"[{result.index:>{width}}/{total_requests}] "
        f"HTTP {result.status_code} | "
        f"{format_bytes(result.bytes_downloaded)} | "
        f"{result.elapsed_seconds:.3f} с | "
        f"{result.speed_mbps:.2f} Mbps"
    )


def format_summary(summary: SpeedTestSummary) -> str:
    """Форматирует итоговый отчёт замера скорости."""
    avg_ms = summary.average_seconds * 1_000
    lines = [
        "",
        "--- Результаты ---",
        f"Запросов выполнено: {summary.request_count}",
        f"Общий объём данных: {format_bytes(summary.total_bytes)} ({format_int_spaced(summary.total_bytes)} байт)",
        f"Общее время:        {summary.total_seconds:.3f} с",
        f"Среднее время:      {summary.average_seconds:.3f} с ({avg_ms:.1f} мс)",
        f"Скорость:           {summary.speed_mbps:.2f} Mbps (Мбит/с)",
    ]
    return "\n".join(lines)


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Ожидается целое число, получено: {value!r}") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("Значение должно быть >= 1.")
    return parsed


def _positive_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Ожидается число, получено: {value!r}") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("Значение должно быть > 0.")
    return parsed


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Разбирает аргументы командной строки."""
    parser = argparse.ArgumentParser(
        prog="speedtest.py",
        description=(
            "Замеряет скорость скачивания, выполняя серию последовательных "
            "HTTP(S) GET-запросов к указанному URL."
        ),
    )
    parser.add_argument(
        "url",
        help="HTTP(S) адрес ресурса для скачивания (например, тяжёлая картинка).",
    )
    parser.add_argument(
        "-n",
        "--requests",
        type=_positive_int,
        default=DEFAULT_REQUEST_COUNT,
        help=f"Количество последовательных запросов (по умолчанию: {DEFAULT_REQUEST_COUNT}).",
    )
    parser.add_argument(
        "-t",
        "--timeout",
        type=_positive_float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"Таймаут на один запрос в секундах (по умолчанию: {DEFAULT_TIMEOUT_SECONDS}).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI-скрипта."""
    args = parse_args(argv)

    try:
        validated_url = validate_url(args.url)
        print(f"Тестирование скорости скачивания: {validated_url}")
        print(
            f"Запросов: {args.requests} (последовательно), таймаут: {args.timeout:.1f} с\n"
        )

        summary = run_speed_test(
            url=validated_url,
            request_count=args.requests,
            timeout=args.timeout,
            on_progress=lambda result, total: print(format_progress(result, total)),
        )
        print(format_summary(summary))
        return 0
    except (ValueError, SpeedTestRequestError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nПрервано пользователем.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
