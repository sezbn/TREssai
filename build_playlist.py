from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

SOURCES = {
    "FR": "https://iptv-org.github.io/iptv/countries/fr.m3u",
    "TR": "https://iptv-org.github.io/iptv/countries/tr.m3u",
}

EXTRA_CATEGORY_SOURCES = {
    "Cinéma": "https://iptv-org.github.io/iptv/categories/movies.m3u",
    "Séries": "https://iptv-org.github.io/iptv/categories/series.m3u",
}

GIST_M3U_SOURCES = {
    "Gist": "https://gist.githubusercontent.com/zek/209bcd5888473014d4cc5d82390e7d56/raw",
}

VOD_FILE = Path("vod_sources.json")
OUTPUT_FILE = Path("playlist_fr_tr.m3u")

CHECK_STREAMS = True
SKIP_DEAD = True
TIMEOUT_SECONDS = 3.0
MAX_WORKERS = 24
USER_AGENT = "Mozilla/5.0"

THEME_MAP = {
    "entertainment": "Divertissement",
    "news": "Info",
    "sports": "Sport",
    "movies": "Cinéma",
    "series": "Séries",
    "kids": "Jeunesse",
    "music": "Musique",
    "documentary": "Documentaire",
    "education": "Découverte",
    "general": "Généraliste",
    "culture": "Culture",
    "lifestyle": "Art de vivre",
    "auto": "Auto",
    "cooking": "Cuisine",
    "business": "Économie",
}


def fetch_text(url: str) -> str:
    req = Request(url, headers={"User-Agent": USER_AGENT})
    with urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8", errors="replace")


def normalize_group(raw_group: str, country_code: str) -> str:
    first_cat = raw_group.split(";")[0].strip().lower()
    theme = THEME_MAP.get(first_cat, "Généraliste")
    return f"{theme} {country_code}"


def set_group_title(extinf: str, target_group: str) -> str:
    match = re.search(r'group-title="([^"]*)"', extinf)
    if match:
        return re.sub(
            r'group-title="[^"]*"',
            f'group-title="{target_group}"',
            extinf,
            count=1,
        )

    parts = extinf.split(",", 1)
    name = parts[1] if len(parts) > 1 else "Chaîne"
    return f'{parts[0]} group-title="{target_group}",{name}'


def parse_country_m3u(content: str, country_code: str) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("#EXTINF:"):
            match = re.search(r'group-title="([^"]*)"', line)
            raw_group = match.group(1) if match else ""
            target_group = normalize_group(raw_group, country_code)
            extinf = set_group_title(line, target_group)
            if i + 1 < len(lines) and not lines[i + 1].startswith("#"):
                url = lines[i + 1]
                entries.append((extinf, url))
                i += 2
                continue
        i += 1
    return entries


def parse_fixed_group_m3u(
    content: str, group_name: str, keep_existing_group: bool = False
) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("#EXTINF:"):
            has_group = bool(re.search(r'group-title="([^"]+)"', line))
            extinf = (
                line
                if (keep_existing_group and has_group)
                else set_group_title(line, group_name)
            )
            if i + 1 < len(lines) and not lines[i + 1].startswith("#"):
                url = lines[i + 1]
                entries.append((extinf, url))
                i += 2
                continue
        i += 1
    return entries


def load_vod_entries() -> list[tuple[str, str]]:
    if not VOD_FILE.exists():
        return []
    data = json.loads(VOD_FILE.read_text(encoding="utf-8"))
    vod_entries: list[tuple[str, str]] = []
    for item in data:
        name = item.get("name", "VOD")
        group = item.get("group", "VOD")
        logo = item.get("logo", "")
        url = item.get("url", "").strip()
        if url:
            logo_attr = f' tvg-logo="{logo}"' if logo else ""
            extinf = f'#EXTINF:-1{logo_attr} group-title="{group}",{name}'
            vod_entries.append((extinf, url))
    return vod_entries


def is_stream_reachable(url: str, timeout: float = TIMEOUT_SECONDS) -> bool:
    if not url.startswith(("http://", "https://")):
        return False

    headers = {
        "User-Agent": USER_AGENT,
        "Range": "bytes=0-1023",
    }

    for method in ("HEAD", "GET"):
        req = Request(url, headers=headers, method=method)
        try:
            with urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", None) or resp.getcode()
                if status is not None and 200 <= status < 400:
                    if method == "GET":
                        resp.read(128)
                    return True
                if method == "HEAD" and status in (403, 405, 501):
                    continue
                return False
        except HTTPError as err:
            if method == "HEAD" and err.code in (403, 405, 501):
                continue
            return False
        except (URLError, TimeoutError, ValueError, OSError):
            return False

    return False


def mark_offline(extinf: str) -> str:
    if "," in extinf:
        prefix, title = extinf.rsplit(",", 1)
        if not title.lstrip().startswith("[OFFLINE]"):
            return f"{prefix},[OFFLINE] {title.lstrip()}"
    return extinf


def filter_or_mark_entries(
    entries: list[tuple[str, str]],
) -> tuple[list[tuple[str, str]], int, int]:
    if not CHECK_STREAMS or not entries:
        return entries, len(entries), 0

    reachable_map: dict[int, bool] = {}

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = {
            executor.submit(is_stream_reachable, url): idx
            for idx, (_, url) in enumerate(entries)
        }
        for future in as_completed(futures):
            idx = futures[future]
            try:
                reachable_map[idx] = future.result()
            except Exception:
                reachable_map[idx] = False

    filtered: list[tuple[str, str]] = []
    ok_count = 0
    dead_count = 0

    for idx, (extinf, url) in enumerate(entries):
        is_ok = reachable_map.get(idx, False)
        if is_ok:
            ok_count += 1
            filtered.append((extinf, url))
        else:
            dead_count += 1
            if not SKIP_DEAD:
                filtered.append((mark_offline(extinf), url))

    return filtered, ok_count, dead_count


def main() -> None:
    seen_urls: set[str] = set()
    raw_entries: list[tuple[str, str]] = []

    for country_code, url in SOURCES.items():
        content = fetch_text(url)
        for extinf, stream_url in parse_country_m3u(content, country_code):
            if stream_url not in seen_urls:
                seen_urls.add(stream_url)
                raw_entries.append((extinf, stream_url))

    for group_name, url in EXTRA_CATEGORY_SOURCES.items():
        content = fetch_text(url)
        for extinf, stream_url in parse_fixed_group_m3u(content, group_name):
            if stream_url not in seen_urls:
                seen_urls.add(stream_url)
                raw_entries.append((extinf, stream_url))

    for default_group, url in GIST_M3U_SOURCES.items():
        try:
            content = fetch_text(url)
        except (HTTPError, URLError, TimeoutError, OSError) as err:
            print(f"Avertissement : impossible de charger le Gist ({err})")
            continue
        for extinf, stream_url in parse_fixed_group_m3u(
            content, default_group, keep_existing_group=True
        ):
            if stream_url not in seen_urls:
                seen_urls.add(stream_url)
                raw_entries.append((extinf, stream_url))

    for extinf, vod_url in load_vod_entries():
        if vod_url not in seen_urls:
            seen_urls.add(vod_url)
            raw_entries.append((extinf, vod_url))

    final_entries, ok_count, dead_count = filter_or_mark_entries(raw_entries)

    out_lines = ["#EXTM3U"]
    for extinf, stream_url in final_entries:
        out_lines.append(extinf)
        out_lines.append(stream_url)

    OUTPUT_FILE.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    print(
        f"Généré {OUTPUT_FILE} : {len(final_entries)} entrées retenues "
        f"({ok_count} joignables, {dead_count} injoignables)."
    )


if __name__ == "__main__":
    main()
