import argparse
import asyncio
import os
import re
import urllib.request
from datetime import date
from pathlib import Path
from urllib.parse import urlparse
from playwright.async_api import async_playwright

DEFAULT_URLS = [
    "https://www.qfxcinemas.com/",
    "https://bigmovies.com.np/",
]
DEFAULT_MOVIE = "doomsday"
DEFAULT_INTERVAL_SECONDS = 300  # 5 minutes
DEFAULT_CUTOFF_DATE = "2026-12-18"
DEFAULT_NTFY_TOPIC = "bigmovies-doomsday-nepal"


def load_dotenv_if_present(env_path: Path) -> None:
    """Load simple KEY=VALUE pairs from .env without overriding existing env vars."""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")
    return slug or "item"


def get_state_file(base_dir: Path, movie: str, url: str) -> Path:
    host = urlparse(url).netloc or url
    return base_dir / f"{slugify(movie)}_{slugify(host)}_notified.flag"


def parse_urls(raw_urls: str | None) -> list[str]:
    if not raw_urls:
        return DEFAULT_URLS
    urls = [u.strip() for u in raw_urls.split(",") if u.strip()]
    return urls or DEFAULT_URLS


def parse_interval(raw_interval: str | None) -> int:
    if not raw_interval:
        return DEFAULT_INTERVAL_SECONDS
    seconds = int(raw_interval)
    if seconds < 1:
        raise ValueError("Interval must be at least 1 second.")
    return seconds


def parse_cutoff_date(raw_cutoff: str | None) -> date:
    value = (raw_cutoff or DEFAULT_CUTOFF_DATE).strip()
    return date.fromisoformat(value)


# async def fetch_page_text(browser, url: str) -> str:
#     page = await browser.new_page()
#     try:
#         await page.goto(url, wait_until="domcontentloaded", timeout=25000)
#         await page.wait_for_timeout(2500)  # Let JS-rendered movie cards finish loading
#         visible_text = await page.inner_text("body")
#         return re.sub(r"\s+", " ", visible_text).strip()
#     finally:
#         await page.close()

# async def fetch_page_text(browser, url: str) -> str:
#     page = await browser.new_page()
#     try:
#         await page.goto(url, wait_until="domcontentloaded", timeout=25000)
#         await page.wait_for_timeout(2500)  # Let JS-rendered movie cards finish loading
#         visible_text = await page.inner_text("body")
#         cleaned = re.sub(r"\s+", " ", visible_text).strip()
#         print(f"[{url}] Text sample ({len(cleaned)} chars): {cleaned[:300]}")
#         return cleaned
#     finally:
#         await page.close()

async def fetch_page_text(browser, url: str) -> str:
    page = await browser.new_page()
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        try:
            await page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass

        # Wait until "Loading movies..." / "Loading..." clears or timeout expires
        try:
            await page.wait_for_function(
                """() => {
                    const text = (document.body && document.body.innerText) || '';
                    return !text.includes('Loading movies...') && !text.includes('Loading...');
                }""",
                timeout=15000,
            )
        except Exception:
            pass

        await page.wait_for_timeout(2000)
        visible_text = await page.inner_text("body")
        cleaned = re.sub(r"\s+", " ", visible_text).strip()
        print(f"[{url}] Text sample ({len(cleaned)} chars): {cleaned[:350]}")
        return cleaned
    finally:
        await page.close()


def send_push_alert(
    ntfy_topic: str,
    movie: str,
    url: str,
    matched_context: str,
) -> None:
    ntfy_url = f"https://ntfy.sh/{ntfy_topic}"
    body = (
        f"'{movie.upper()}' appeared on {url}\n\n"
        #f"Context: {matched_context}\n\n"
        f"Book here: {url}"
    )
    req = urllib.request.Request(
        ntfy_url,
        data=body.encode("utf-8"),
        headers={
            "Title": f"Cinema Alert: {movie.upper()}",
            "Priority": "high",
            "Tags": "movie_camera",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        resp.read()


async def check_single_url(
    browser,
    base_dir: Path,
    ntfy_topic: str,
    movie: str,
    url: str,
) -> None:
    state_file = get_state_file(base_dir, movie, url)
    if state_file.exists():
        print(f"[{url}] Already notified for '{movie}' ({state_file.name}).")
        return

    try:
        page_text = await fetch_page_text(browser, url)
    except Exception as exc:
        print(f"[{url}] Error fetching page: {exc}")
        return

    lower_text = page_text.lower()
    target = movie.lower()

    if target in lower_text:
        idx = lower_text.find(target)
        start = max(0, idx - 120)
        end = min(len(page_text), idx + 180)
        snippet = page_text[start:end]

        send_push_alert(ntfy_topic, movie, url, snippet)
        state_file.write_text("sent\n", encoding="utf-8")
        print(f"[{url}] Match found for '{movie}'! Push notification sent.")
    else:
        print(f"[{url}] '{movie}' not found yet.")


async def run_cycle(
    base_dir: Path,
    ntfy_topic: str,
    movie: str,
    urls: list[str],
) -> None:
    print(f"Checking {len(urls)} URL(s) for '{movie}'...")
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            tasks = [
                check_single_url(browser, base_dir, ntfy_topic, movie, url)
                for url in urls
            ]
            await asyncio.gather(*tasks)
        finally:
            await browser.close()


async def watch_loop(
    base_dir: Path,
    ntfy_topic: str,
    movie: str,
    urls: list[str],
    interval_seconds: int,
    cutoff_date: date,
    once: bool,
) -> None:
    while True:
        if date.today() > cutoff_date:
            print(f"Cutoff date ({cutoff_date}) reached. Stopping watcher.")
            break

        await run_cycle(base_dir, ntfy_topic, movie, urls)
        if once:
            break

        print(f"Sleeping for {interval_seconds} seconds...")
        await asyncio.sleep(interval_seconds)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Monitor multiple cinema websites for a movie and send ntfy alerts."
    )
    parser.add_argument("--movie", help="Movie title or keyword to watch for")
    parser.add_argument(
        "--urls",
        help="Comma-separated list of URLs to monitor",
    )
    parser.add_argument(
        "--interval",
        type=int,
        help="Polling interval in seconds",
    )
    parser.add_argument(
        "--cutoff",
        help="Stop date in YYYY-MM-DD format",
    )
    parser.add_argument(
        "--topic",
        help="ntfy.sh topic name",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single check and exit instead of looping",
    )
    return parser


def main() -> None:
    base_dir = Path(__file__).resolve().parent if "__file__" in globals() else Path.cwd()
    load_dotenv_if_present(base_dir / ".env")

    args = build_parser().parse_args()

    movie = (args.movie or os.getenv("MOVIE_NAME") or DEFAULT_MOVIE).strip()
    if not movie:
        raise ValueError("Movie name cannot be empty.")

    urls = parse_urls(args.urls or os.getenv("URLS"))
    interval_seconds = (
        args.interval
        if args.interval is not None
        else parse_interval(os.getenv("INTERVAL_SECONDS"))
    )
    if interval_seconds < 1:
        raise ValueError("Interval must be at least 1 second.")

    cutoff_date = parse_cutoff_date(args.cutoff or os.getenv("CUTOFF_DATE"))

    ntfy_topic = (args.topic or os.getenv("NTFY_TOPIC") or DEFAULT_NTFY_TOPIC).strip()
    if not ntfy_topic:
        raise ValueError("ntfy topic cannot be empty.")

    asyncio.run(
        watch_loop(
            base_dir=base_dir,
            ntfy_topic=ntfy_topic,
            movie=movie,
            urls=urls,
            interval_seconds=interval_seconds,
            cutoff_date=cutoff_date,
            once=args.once,
        )
    )


if __name__ == "__main__":
    main()
