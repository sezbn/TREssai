from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

SOURCES = {
    "France": "https://iptv-org.github.io/iptv/countries/fr.m3u",
    "Turquie": "https://iptv-org.github.io/iptv/countries/tr.m3u",
}
VOD_FILE = Path("vod_sources.json")
OUTPUT_FILE = Path("playlist_fr_tr.m3u")

# "simple" -> uniquement "France", "Turquie", "VOD"
# "theme"  -> "France - Info", "France - Sport", "Turquie - Généraliste", etc.
GROUP_MODE = "simple"

CHECK_STREAMS = True
SKIP_DEAD = True
TIMEOUT_SECONDS = 3.0
MAX_WORKERS = 24
USER_AGENT = "Mozilla/5.0"

THEME_MAP = {
    "news": "Info",
    "sports": "Sport",
    "movies": "Cinéma",
    "series": "Séries",
    "entertainment": "Divertissement",
    "kids": "Jeunesse",
    "music": "Musique",
    "documentary": "Documentaire",
    "education": "Découverte",
    "general": "Généraliste",
}


def fetch_text(url: str) -> str:
    req = Request(url, headers={"User-Agent": USER_AGENT})
    with urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8", errors="replace")


def normalize_group(raw_group: str, country_label: str) -> str:
    if GROUP_MODE == "simple":
        return country_label

    first_cat = raw_group.split(";")[0].strip().lower()
    theme = THEME_MAP.get(first_cat, "Autres")
    return f"{country_label} - {theme}"


def apply_group_title(extinf: str, country_label: str) -> str:
    match = re.search(r'group-title="([^"]*)"', extinf)
    raw_group = match.group(1) if match else ""
    target_group = normalize_group(raw_group, country_label)

    if match:
        return re.sub(r'group-title="[^"]*"', f'group-title="{target_group}"', extinf, count=1)

    parts = extinf.split(",", 1)
    name = parts[1] if len(parts) > 1 else "Chaîne"
    return f'{parts[0]} group-title="{target_group}",{name}'


def parse_m3u(content: str, country_label: str) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("#EXTINF:"):
            extinf = apply_group_title(line, country_label)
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

    for label, url in SOURCES.items():
        content = fetch_text(url)
        for extinf, stream_url in parse_m3u(content, label):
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
