from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

# Sources principales iptv-org (par pays et par langue)
SOURCES = {
    "FR": "https://iptv-org.github.io/iptv/countries/fr.m3u",
    "TR": "https://iptv-org.github.io/iptv/countries/tr.m3u",
    "FRA_LANG": "https://iptv-org.github.io/iptv/languages/fra.m3u",
    "TUR_LANG": "https://iptv-org.github.io/iptv/languages/tur.m3u",
}

# Sources M3U externes supplémentaires (Gist, Free-Codecs, etc.)
EXTRA_M3U_SOURCES = {
    "Divertissement FR": (
        "https://gist.githubusercontent.com/zek/209bcd5888473014d4cc5d82390e7d56/raw"
    ),
    "IPTV Finder": "https://www.free-codecs.com/app/iptv-finder/playlist/",
    "Turquie Extra": (
        "https://raw.githubusercontent.com/nylmz/iptv_tum_kanallar/main/iptv_tum_kanallar.m3u"
    ),
}

# Sources JSON externes (ex: dépôt Oktay2617/gunestv)
EXTRA_JSON_SOURCES = {
    "GunesTV Turkey 1": (
        "https://raw.githubusercontent.com/Oktay2617/gunestv/main/channels_turkey.json"
    ),
    "GunesTV Turkey 2": (
        "https://raw.githubusercontent.com/Oktay2617/gunestv/main/channels_turkey2.json"
    ),
    "GunesTV Live": (
        "https://raw.githubusercontent.com/Oktay2617/gunestv/main/live.json"
    ),
}

VOD_FILE = Path("vod_sources.json")
OUTPUT_FILE = Path("playlist_fr_tr.m3u")
FAILED_REPORT_FILE = Path("rapport_echecs.txt")

CHECK_STREAMS = True
SKIP_DEAD = True
TIMEOUT_SECONDS = 5.0
MAX_WORKERS = 24
USER_AGENT = "Mozilla/5.0"

# Motifs incompatibles ou instables sur Smart IPTV (TV)
SIPTV_INCOMPATIBLE_PATTERNS = (
    "[geo-blocked]",
    "[not 24/7]",
    "[ads.",
    "[cachebuster]",
)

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
    """Télécharge le contenu texte d'une URL avec un User-Agent standard."""
    req = Request(url, headers={"User-Agent": USER_AGENT})
    with urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8", errors="replace")


def normalize_group(raw_group: str, country_code: str) -> str:
    """Normalise le nom de groupe au format 'Thème FR' ou 'Thème TR'."""
    first_cat = raw_group.split(";")[0].strip().lower()
    theme = THEME_MAP.get(first_cat, "Généraliste")
    return f"{theme} {country_code}"


def clean_extinf_for_siptv(extinf: str, target_group: str) -> str:
    """Met à jour group-title et nettoie les mentions techniques entre crochets."""
    if re.search(r'group-title="([^"]*)"', extinf):
        extinf = re.sub(
            r'group-title="[^"]*"',
            f'group-title="{target_group}"',
            extinf,
            count=1,
        )
    else:
        parts = extinf.split(",", 1)
        name = parts[1] if len(parts) > 1 else "Chaîne"
        extinf = f'{parts[0]} group-title="{target_group}",{name}'

    if "," in extinf:
        prefix, title = extinf.rsplit(",", 1)
        clean_title = re.sub(r"\s*\[[^\]]*\]", "", title).strip()
        extinf = f"{prefix},{clean_title}"

    return extinf


def is_siptv_compatible(extinf: str, url: str) -> bool:
    """Vérifie que l'entrée est compatible avec Smart IPTV."""
    haystack = f"{extinf} {url}".lower()
    if any(pattern in haystack for pattern in SIPTV_INCOMPATIBLE_PATTERNS):
        return False
    return url.startswith(("http://", "https://"))


def detect_fr_or_tr(
    extinf: str, url: str, fallback_country: str | None = None
) -> str | None:
    """Détecte si une chaîne est française (FR) ou turque (TR)."""
    if not is_siptv_compatible(extinf, url):
        return None

    tvg_match = re.search(r'tvg-id="([^"]*)"', extinf, flags=re.IGNORECASE)
    tvg_id = tvg_match.group(1).lower() if tvg_match else ""

    group_match = re.search(r'group-title="([^"]*)"', extinf, flags=re.IGNORECASE)
    group_val = group_match.group(1).lower() if group_match else ""

    title = extinf.split(",", 1)[1].lower() if "," in extinf else extinf.lower()

    if (
        re.search(r"\.fr(@|$)", tvg_id)
        or group_val.endswith(" fr")
        or group_val in {"fr", "france"}
        or "(france)" in title
        or re.search(r"\bfr\b", title)
    ):
        return "FR"

    if (
        re.search(r"\.tr(@|$)", tvg_id)
        or group_val.endswith(" tr")
        or group_val in {"tr", "turquie", "turkey"}
        or "(turquie)" in title
        or "(turkey)" in title
        or re.search(r"\btr\b", title)
    ):
        return "TR"

    if fallback_country in {"FR", "TR"}:
        return fallback_country

    return None


def parse_country_m3u(content: str, country_code: str) -> list[tuple[str, str]]:
    """Parse une playlist M3U de pays/langue avec normalisation du groupe."""
    entries: list[tuple[str, str]] = []
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("#EXTINF:"):
            if i + 1 < len(lines) and not lines[i + 1].startswith("#"):
                url = lines[i + 1]
                detected = detect_fr_or_tr(
                    line, url, fallback_country=country_code
                )
                if detected:
                    match = re.search(r'group-title="([^"]*)"', line)
                    raw_group = match.group(1) if match else ""
                    target_group = normalize_group(raw_group, detected)
                    extinf = clean_extinf_for_siptv(line, target_group)
                    entries.append((extinf, url))
                i += 2
                continue
        i += 1
    return entries


def parse_filtered_m3u(
    content: str, default_group: str
) -> list[tuple[str, str]]:
    """Parse une source M3U externe en ne gardant que les chaînes FR et TR."""
    entries: list[tuple[str, str]] = []
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("#EXTINF:"):
            if i + 1 < len(lines) and not lines[i + 1].startswith("#"):
                url = lines[i + 1]
                detected = detect_fr_or_tr(line, url, fallback_country=None)
                if detected:
                    match = re.search(r'group-title="([^"]+)"', line)
                    if match:
                        raw_group = match.group(1)
                        target_group = (
                            raw_group
                            if raw_group.endswith((" FR", " TR"))
                            else normalize_group(raw_group, detected)
                        )
                    else:
                        target_group = f"{default_group} {detected}"
                    extinf = clean_extinf_for_siptv(line, target_group)
                    entries.append((extinf, url))
                i += 2
                continue
        i += 1
    return entries


def parse_json_channels(
    content: str, fallback_country: str = "TR", default_group: str = "Généraliste"
) -> list[tuple[str, str]]:
    """Parse une source JSON (liste ou dict imbriqué) en entrées #EXTINF compatibles."""
    try:
        data = json.loads(content)
    except json.JSONDecodeError as err:
        print(f"Avertissement : JSON invalide ({err})")
        return []

    # Parcourt récursivement les listes et dictionnaires pour trouver les objets chaîne
    items: list[dict] = []

    def collect(node: object) -> None:
        if isinstance(node, list):
            for elem in node:
                collect(elem)
        elif isinstance(node, dict):
            if any(k in node for k in ("url", "stream_url", "link", "src")):
                items.append(node)
            else:
                for val in node.values():
                    collect(val)

    collect(data)

    entries: list[tuple[str, str]] = []
    for item in items:
        url = str(
            item.get("url")
            or item.get("stream_url")
            or item.get("link")
            or item.get("src")
            or ""
        ).strip()
        if not url.startswith(("http://", "https://")):
            continue

        name = str(
            item.get("name")
            or item.get("title")
            or item.get("channel_name")
            or "Chaîne"
        ).strip()
        logo = str(
            item.get("logo")
            or item.get("tvg_logo")
            or item.get("icon")
            or item.get("image")
            or ""
        ).strip()
        raw_group = str(
            item.get("group")
            or item.get("category")
            or item.get("group-title")
            or default_group
        ).strip()

        logo_attr = f' tvg-logo="{logo}"' if logo else ""
        extinf = f'#EXTINF:-1{logo_attr} group-title="{raw_group}",{name}'

        detected = detect_fr_or_tr(extinf, url, fallback_country=fallback_country)
        if detected:
            target_group = (
                raw_group
                if raw_group.endswith((" FR", " TR"))
                else normalize_group(raw_group, detected)
            )
            extinf = clean_extinf_for_siptv(extinf, target_group)
            entries.append((extinf, url))

    return entries


def load_vod_entries() -> list[tuple[str, str]]:
    """Charge les entrées VOD locales depuis vod_sources.json si présent."""
    if not VOD_FILE.exists():
        return []
    try:
        data = json.loads(VOD_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as err:
        print(f"Avertissement : impossible de lire {VOD_FILE} ({err})")
        return []

    vod_entries: list[tuple[str, str]] = []
    for item in data:
        name = item.get("name", "VOD")
        group = item.get("group", "VOD FR")
        logo = item.get("logo", "")
        url = item.get("url", "").strip()
        if url:
            logo_attr = f' tvg-logo="{logo}"' if logo else ""
            extinf = f'#EXTINF:-1{logo_attr} group-title="{group}",{name}'
            if detect_fr_or_tr(extinf, url, fallback_country=None):
                vod_entries.append((extinf, url))
    return vod_entries


def is_stream_reachable(url: str, timeout: float = TIMEOUT_SECONDS) -> bool:
    """Teste rapidement si un flux vidéo répond avec un code HTTP 2xx/3xx."""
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


def filter_entries(
    entries: list[tuple[str, str]],
) -> tuple[list[tuple[str, str]], list[tuple[str, str]], int, int]:
    """Vérifie en parallèle les flux et retourne les chaînes valides et échouées."""
    if not CHECK_STREAMS or not entries:
        return entries, [], len(entries), 0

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
    failed_entries: list[tuple[str, str]] = []
    ok_count = 0
    dead_count = 0

    for idx, (extinf, url) in enumerate(entries):
        if reachable_map.get(idx, False):
            ok_count += 1
            filtered.append((extinf, url))
        else:
            dead_count += 1
            failed_entries.append((extinf, url))
            if not SKIP_DEAD:
                filtered.append((extinf, url))

    return filtered, failed_entries, ok_count, dead_count


def write_failed_report(
    failed_entries: list[tuple[str, str]], ok_count: int
) -> None:
    """Enregistre le nombre de chaînes joignables et la liste des échecs."""
    fr_failed = sum(1 for extinf, _ in failed_entries if ' FR"' in extinf)
    tr_failed = sum(1 for extinf, _ in failed_entries if ' TR"' in extinf)

    lines = [
        "=== RAPPORT DES CHAÎNES ===",
        f"Chaînes fonctionnelles : {ok_count}",
        (
            f"Chaînes en échec : {len(failed_entries)} "
            f"({fr_failed} FR, {tr_failed} TR)"
        ),
        "",
        "=== LISTE DES CHAÎNES EN ÉCHEC ===",
    ]
    if not failed_entries:
        lines.append("Aucune chaîne en échec.")
    for extinf, url in failed_entries:
        name = extinf.rsplit(",", 1)[1].strip() if "," in extinf else "Chaîne inconnue"
        group_match = re.search(r'group-title="([^"]*)"', extinf)
        group = group_match.group(1) if group_match else "Sans groupe"
        lines.append(f"[{group}] {name} -> {url}")

    FAILED_REPORT_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    seen_urls: set[str] = set()
    raw_entries: list[tuple[str, str]] = []

    # 1. Sources principales iptv-org (FR / TR)
    for source_key, url in SOURCES.items():
        try:
            content = fetch_text(url)
        except (HTTPError, URLError, TimeoutError, OSError) as err:
            print(f"Avertissement : impossible de charger {source_key} ({err})")
            continue
        country = "FR" if source_key in {"FR", "FRA_LANG"} else "TR"
        for extinf, stream_url in parse_country_m3u(content, country):
            if stream_url not in seen_urls:
                seen_urls.add(stream_url)
                raw_entries.append((extinf, stream_url))

    # 2. Sources externes (Gist + free-codecs IPTV Finder + Turquie Extra)
    for source_name, url in EXTRA_M3U_SOURCES.items():
        try:
            content = fetch_text(url)
        except (HTTPError, URLError, TimeoutError, OSError) as err:
            print(
                f"Avertissement : impossible de charger {source_name} ({err})"
            )
            continue

        # Utilise le fallback TR pour les sources dédiées aux chaînes turques
        if source_name in {"Turquie Extra", "GunesTV"}:
            parsed = parse_country_m3u(content, "TR")
        else:
            parsed = parse_filtered_m3u(content, source_name)

        added_count = 0
        for extinf, stream_url in parsed:
            if stream_url not in seen_urls:
                seen_urls.add(stream_url)
                raw_entries.append((extinf, stream_url))
                added_count += 1

        print(
            f"Source {source_name} : {len(parsed)} chaînes FR/TR trouvées, "
            f"{added_count} nouvelles ajoutées avant test de connexion."
        )

    # 2b. Sources JSON externes (Oktay2617/gunestv)
    for source_name, url in EXTRA_JSON_SOURCES.items():
        try:
            content = fetch_text(url)
        except (HTTPError, URLError, TimeoutError, OSError) as err:
            print(
                f"Avertissement : impossible de charger {source_name} ({err})"
            )
            continue

        parsed = parse_json_channels(content, fallback_country="TR")
        added_count = 0
        for extinf, stream_url in parsed:
            if stream_url not in seen_urls:
                seen_urls.add(stream_url)
                raw_entries.append((extinf, stream_url))
                added_count += 1

        print(
            f"Source JSON {source_name} : {len(parsed)} chaînes trouvées, "
            f"{added_count} nouvelles ajoutées avant test de connexion."
        )

    # 3. Entrées VOD locales
    for extinf, vod_url in load_vod_entries():
        if vod_url not in seen_urls:
            seen_urls.add(vod_url)
            raw_entries.append((extinf, vod_url))

    print(f"Total brut collecté (avant test de connexion) : {len(raw_entries)} chaînes.")

    final_entries, failed_entries, ok_count, dead_count = filter_entries(raw_entries)

    fr_count = sum(1 for extinf, _ in final_entries if ' FR"' in extinf)
    tr_count = sum(1 for extinf, _ in final_entries if ' TR"' in extinf)

    fr_failed = sum(1 for extinf, _ in failed_entries if ' FR"' in extinf)
    tr_failed = sum(1 for extinf, _ in failed_entries if ' TR"' in extinf)

    write_failed_report(failed_entries, ok_count)

    if not final_entries:
        print(
            "Aucune chaîne joignable détectée : "
            f"{OUTPUT_FILE} est conservé sans modification."
        )
        print(
            f"Rapport des échecs ({FAILED_REPORT_FILE}) : {dead_count} chaînes échouées "
            f"({fr_failed} FR, {tr_failed} TR)."
        )
        return

    out_lines = ["#EXTM3U"]
    for extinf, stream_url in final_entries:
        out_lines.append(extinf)
        out_lines.append(stream_url)

    OUTPUT_FILE.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    print(
        f"Généré {OUTPUT_FILE} : {len(final_entries)} chaînes au total "
        f"({fr_count} FR, {tr_count} TR | {ok_count} joignables)."
    )
    print(
        f"Rapport des échecs ({FAILED_REPORT_FILE}) : {dead_count} chaînes échouées "
        f"({fr_failed} FR, {tr_failed} TR)."
    )


if __name__ == "__main__":
    main()
