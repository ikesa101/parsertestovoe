from __future__ import annotations

import argparse
import logging
import re
import sys
import time
from pathlib import Path
from typing import Iterable
from urllib.parse import unquote, urljoin

import pandas as pd
import requests
from bs4 import BeautifulSoup


BASE_URL = "https://xn--80az8a.xn--d1aqf.xn--p1ai"
DEFAULT_OUTPUT = Path("data/result.csv")

# Сначала пробуем получить ссылки со страниц каталога.
LISTING_URLS = [
    (
        f"{BASE_URL}/сервисы/каталог-новостроек/"
        "список-объектов/список?place=78&objStatus=0"
    ),
    (
        f"{BASE_URL}/сервисы/каталог-новостроек/"
        "список-объектов/список?place=77&objStatus=0"
    ),
]

# Если листинг закрыт WAF, используем несколько публичных карточек как seed.
FALLBACK_OBJECT_URLS = [
    f"{BASE_URL}/сервисы/каталог-новостроек/объект/39246",
    f"{BASE_URL}/сервисы/каталог-новостроек/объект/57121",
    f"{BASE_URL}/сервисы/каталог-новостроек/объект/57124",
    f"{BASE_URL}/сервисы/каталог-новостроек/объект/57125",
    f"{BASE_URL}/сервисы/каталог-новостроек/объект/68298",
]

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    "Connection": "keep-alive",
}

STATUS_VARIANTS = (
    "Сдан",
    "Строится",
    "Строящийся",
    "В проекте",
    "Приостановлен",
)

COLUMNS = [
    "house_id",
    "project_name",
    "developer_name",
    "address",
    "status",
    "property_class",
    "floors",
    "completion_quarter",
    "keys_date",
    "wall_material",
    "sold_percent",
    "parking_coverage",
    "source_url",
]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Простой парсер карточек новостроек с наш.дом.рф"
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT),
        help="Путь к итоговому CSV-файлу",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=5,
        help="Сколько карточек объектов обрабатывать за один запуск",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=1.2,
        help="Пауза между запросами в секундах",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=20,
        help="Таймаут одного HTTP-запроса в секундах",
    )
    parser.add_argument(
        "--fallback-only",
        action="store_true",
        help="Не ходить в листинги и использовать только seed-URL карточек",
    )
    return parser


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def normalize_space(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def is_blocked_page(text: str) -> bool:
    lowered = text.lower()
    return (
        "доступ заблокирован [403]" in lowered
        or "<!-- waf -->" in lowered
        or "servicepipe.ru/static/checkjs" in lowered
    )


def fetch_page(
    session: requests.Session,
    url: str,
    *,
    timeout: int,
    delay: float,
) -> str:
    time.sleep(delay)
    response = session.get(url, timeout=timeout)
    if response.status_code >= 400:
        raise requests.HTTPError(
            f"HTTP {response.status_code} while fetching {url}",
            response=response,
        )

    response.encoding = response.encoding or "utf-8"
    if is_blocked_page(response.text):
        raise requests.HTTPError(
            f"Anti-bot page returned for {url}",
            response=response,
        )
    return response.text


def unique(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def looks_like_object_url(url: str) -> bool:
    decoded = unquote(url).lower()
    return "/сервисы/каталог-новостроек/объект/" in decoded


def collect_object_urls(
    session: requests.Session,
    *,
    limit: int,
    timeout: int,
    delay: float,
) -> list[str]:
    object_urls: list[str] = []

    for listing_url in LISTING_URLS:
        logging.info("Fetching listing page: %s", listing_url)
        try:
            html = fetch_page(
                session,
                listing_url,
                timeout=timeout,
                delay=delay,
            )
        except requests.RequestException as exc:
            logging.warning("Could not read listing page %s: %s", listing_url, exc)
            continue

        soup = BeautifulSoup(html, "html.parser")
        for tag in soup.select("a[href]"):
            href = tag.get("href", "").strip()
            if not href:
                continue

            full_url = urljoin(BASE_URL, href).split("#", maxsplit=1)[0]
            full_url = full_url.split("?", maxsplit=1)[0]
            if looks_like_object_url(full_url):
                object_urls.append(full_url)

        object_urls = unique(object_urls)
        if len(object_urls) >= limit:
            break

    if object_urls:
        return object_urls[:limit]

    logging.warning(
        "No object links collected from listings. "
        "Falling back to a small set of known object cards."
    )
    return FALLBACK_OBJECT_URLS[:limit]


def lines_from_html(html: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    lines = [normalize_space(line) for line in soup.get_text("\n").splitlines()]
    return [line for line in lines if line]


def find_value_after(lines: list[str], label: str) -> str:
    for index, line in enumerate(lines):
        if line == label:
            for next_line in lines[index + 1 : index + 5]:
                if next_line and next_line != label:
                    return next_line

        if line.startswith(label):
            tail = normalize_space(line[len(label) :].lstrip(": "))
            if tail:
                return tail
    return ""


def first_regex(pattern: str, text: str) -> str:
    match = re.search(pattern, text, flags=re.IGNORECASE | re.DOTALL)
    if not match:
        return ""
    return normalize_space(match.group(1))


def detect_status(lines: list[str], title: str) -> str:
    for line in lines[:20]:
        if line in STATUS_VARIANTS:
            return line

    lowered_title = title.lower()
    if "строящийся" in lowered_title or "строится" in lowered_title:
        return "Строится"
    if "сдан" in lowered_title:
        return "Сдан"
    return ""


def parse_object_page(html: str, source_url: str) -> dict[str, str]:
    soup = BeautifulSoup(html, "html.parser")
    lines = lines_from_html(html)
    full_text = "\n".join(lines)

    title = normalize_space(soup.title.get_text(" ", strip=True)) if soup.title else ""
    h1 = soup.find("h1")
    project_name = normalize_space(h1.get_text(" ", strip=True)) if h1 else ""
    if not project_name and title:
        project_name = normalize_space(title.split("|", maxsplit=1)[0])

    house_id = first_regex(r"ID дома:\s*(\d+)", full_text)
    developer_name = first_regex(r"от застройщика\s+(.+?)\s+\|", title)
    if not developer_name:
        developer_name = first_regex(r"от застройщика\s+(.+?)\.", full_text)

    address = find_value_after(lines, "Адрес:")
    if not address:
        address = first_regex(r"по адресу\s+(.+?)\s+от застройщика", title)

    record = {
        "house_id": house_id,
        "project_name": project_name,
        "developer_name": developer_name,
        "address": address,
        "status": detect_status(lines, title),
        "property_class": find_value_after(lines, "Класс недвижимости"),
        "floors": find_value_after(lines, "Количество этажей"),
        "completion_quarter": (
            find_value_after(lines, "Сдача дома")
            or first_regex(r"Ввод в эксплуатацию\s+([^\n]+)", full_text)
        ),
        "keys_date": find_value_after(lines, "Выдача ключей"),
        "wall_material": find_value_after(lines, "Материал стен"),
        "sold_percent": find_value_after(lines, "Распроданность квартир"),
        "parking_coverage": find_value_after(lines, "Обеспеченность машиноместами"),
        "source_url": source_url,
    }

    return record


def save_records(records: list[dict[str, str]], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    frame = pd.DataFrame(records, columns=COLUMNS)
    frame.to_csv(output_path, index=False)


def main() -> int:
    configure_logging()
    args = build_parser().parse_args()
    output_path = Path(args.output)

    session = requests.Session()
    session.headers.update(DEFAULT_HEADERS)

    if args.fallback_only:
        object_urls = FALLBACK_OBJECT_URLS[: args.limit]
    else:
        object_urls = collect_object_urls(
            session,
            limit=args.limit,
            timeout=args.timeout,
            delay=args.delay,
        )

    logging.info("Object URLs to process: %s", len(object_urls))

    records: list[dict[str, str]] = []
    for object_url in object_urls:
        logging.info("Fetching object card: %s", object_url)
        try:
            html = fetch_page(
                session,
                object_url,
                timeout=args.timeout,
                delay=args.delay,
            )
            record = parse_object_page(html, object_url)
        except requests.RequestException as exc:
            logging.warning("Could not parse %s: %s", object_url, exc)
            continue
        except Exception as exc:  # noqa: BLE001
            logging.warning("Unexpected error while parsing %s: %s", object_url, exc)
            continue

        if record.get("project_name"):
            records.append(record)

    save_records(records, output_path)

    if not records:
        logging.error(
            "No rows were collected. The portal may be returning anti-bot pages "
            "for your IP or current request pattern."
        )
        return 1

    logging.info("Saved %s rows to %s", len(records), output_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
