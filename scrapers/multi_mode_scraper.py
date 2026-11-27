import requests
import json
import csv
import time
import os
import re
import html
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from urllib.parse import urlparse, urlunparse

# ================= CONFIGURATION =================
# Session cookies are loaded from environment variables rather than
# hardcoded, since they are live Pinterest authentication tokens.
# Note: Pinterest env vars are only required when scraping Pinterest
# accounts; scraping website XML sitemaps works without Pinterest cookies.
#
# Required env vars for Pinterest scraping:
#   PINTEREST_CSRFTOKEN
#   PINTEREST_B_COOKIE            (the "_b" cookie)
#   PINTEREST_SESS_COOKIE         (the "_pinterest_sess" cookie)
#   PINTEREST_SECURE_S_A          (the "__Secure-s_a" cookie)
#   PINTEREST_ROUTING_ID          (the "_routing_id" cookie)
# Optional:
#   PINTEREST_APP_VERSION         (the "x-app-version" header, has a default)

REQUIRED_ENV_VARS = [
    "PINTEREST_CSRFTOKEN",
    "PINTEREST_B_COOKIE",
    "PINTEREST_SESS_COOKIE",
    "PINTEREST_SECURE_S_A",
    "PINTEREST_ROUTING_ID",
]

BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def _load_dotenv():
    candidates = [
        os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"),
        os.path.join(os.getcwd(), ".env"),
    ]
    for path in candidates:
        if not os.path.isfile(path):
            continue
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                os.environ.setdefault(key, value)


def _require_pinterest_env():
    missing = [name for name in REQUIRED_ENV_VARS if not os.environ.get(name)]
    if missing:
        raise SystemExit(
            "Missing required Pinterest environment variable(s): "
            + ", ".join(missing)
            + ". See scripts/.env.example for the full list."
        )


def _build_pinterest_session_conf():
    _require_pinterest_env()
    return {
        "cookies": {
            "csrftoken": os.environ["PINTEREST_CSRFTOKEN"],
            "_b": os.environ["PINTEREST_B_COOKIE"],
            "ar_debug": "1",
            "_auth": "1",
            "_pinterest_sess": os.environ["PINTEREST_SESS_COOKIE"],
            "__Secure-s_a": os.environ["PINTEREST_SECURE_S_A"],
            "_routing_id": os.environ["PINTEREST_ROUTING_ID"],
            "sessionFunnelEventLogged": "1",
        },
        "headers": {
            "x-app-version": os.environ.get("PINTEREST_APP_VERSION", "859bf3b")
        },
    }


_load_dotenv()
# =================================================


class PinterestScraper:
    def __init__(self, username, board_slugs=None):
        self.username = username
        self.board_slugs = board_slugs or []
        self.session = requests.Session()
        self.output_dir = "scraped_competitors"
        os.makedirs(self.output_dir, exist_ok=True)
        session_conf = _build_pinterest_session_conf()
        self.session.cookies.update(session_conf["cookies"])

        self.headers = {
            "authority": "www.pinterest.com",
            "accept": "application/json, text/javascript, */*; q=0.01",
            "accept-language": "en-US,en;q=0.9",
            "x-requested-with": "XMLHttpRequest",
            "x-app-version": session_conf["headers"]["x-app-version"],
            "x-csrftoken": session_conf["cookies"]["csrftoken"],
            "x-pinterest-appstate": "active",
            "user-agent": BROWSER_USER_AGENT,
            "sec-ch-ua": '"Not_A Brand";v="8", "Chromium";v="124", "Google Chrome";v="124"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"macOS"',
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-origin",
        }

    def _clean_url(self, url):
        if not url:
            return ""
        u = urlparse(url)
        query = "&".join(
            [p for p in u.query.split("&") if not p.startswith(("utm_", "amp", "ref"))]
        )
        return urlunparse(u._replace(query=query))

    def _format_date(self, date_str):
        try:
            dt = datetime.strptime(date_str, "%a, %d %b %Y %H:%M:%S %z")
            return dt.strftime("%Y-%m-%d %H:%M")
        except Exception:
            return date_str

    def _best_image_url(self, images):
        if not isinstance(images, dict):
            return ""
        for key in ("orig", "736x", "564x", "474x", "236x"):
            entry = images.get(key)
            if isinstance(entry, dict) and entry.get("url"):
                return entry["url"]
        return ""

    def _get_resource(self, resource_name, options, source_url, retries=3):
        endpoint = f"https://www.pinterest.com/resource/{resource_name}/get/"
        payload = {"options": options, "context": {}}
        params = {
            "source_url": source_url,
            "data": json.dumps(payload),
            "_": int(time.time() * 1000),
        }
        self.headers["referer"] = f"https://www.pinterest.com{source_url}"
        self.headers["x-pinterest-source-url"] = source_url

        u_p = source_url.strip("/").split("/")
        if "_created" in source_url:
            self.headers["x-pinterest-pws-handler"] = f"www/{u_p[0]}/_created.js"
        elif "pins" in source_url and len(u_p) == 2 and u_p[1] == "pins":
            self.headers["x-pinterest-pws-handler"] = f"www/{u_p[0]}/pins.js"
        elif len(u_p) >= 2:
            self.headers["x-pinterest-pws-handler"] = "www/[username]/[slug].js"
        else:
            self.headers["x-pinterest-pws-handler"] = f"www/{u_p[0]}/"

        for i in range(retries):
            try:
                r = self.session.get(
                    endpoint, params=params, headers=self.headers, timeout=30
                )
                if r.status_code == 200:
                    return r.json()
                if r.status_code == 429:
                    time.sleep(20 * (i + 1))
            except Exception:
                time.sleep(2)
        return None

    def _pin_to_row(self, p):
        p_id = p.get("id")
        agg = p.get("aggregated_pin_data", {}) or {}
        stats = agg.get("aggregated_stats", {}) or {}
        return {
            "Title": p.get("title")
            or p.get("grid_title")
            or p.get("pinner_description")
            or p.get("description")
            or "",
            "Description": (
                p.get("description") or p.get("pinner_description") or ""
            ).strip(),
            "Link": self._clean_url(p.get("link")),
            "Saves": stats.get("saves", p.get("repin_count", 0)),
            "Pin": f"https://www.pinterest.com/pin/{p_id}/",
            "Image": self._best_image_url(p.get("images")),
            "Date": self._format_date(p.get("created_at", "")),
        }

    def scrape_boards(self):
        comp_dir = os.path.join(self.output_dir, self.username)
        os.makedirs(comp_dir, exist_ok=True)
        csv_path = os.path.join(comp_dir, f"{self.username}_pins.csv")

        fieldnames = [
            "Title",
            "Description",
            "Link",
            "Saves",
            "Pin",
            "Image",
            "Date",
        ]
        total_saved = 0
        seen_ids = set()

        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()

            for b_idx, slug in enumerate(self.board_slugs, 1):
                board_url = f"/{self.username}/{slug}/"
                print(
                    f"📌 [{b_idx}/{len(self.board_slugs)}] Handshake for board '{board_url}'..."
                )
                b_res = self._get_resource(
                    "BoardResource",
                    {
                        "username": self.username,
                        "slug": slug,
                        "field_set_key": "detailed",
                    },
                    board_url,
                )
                b_data = (b_res or {}).get("resource_response", {}).get("data") or {}
                board_id = b_data.get("id")
                if not board_id:
                    print(f"  ⚠ Could not resolve board_id for '{board_url}' - skipping.")
                    continue

                board_name = b_data.get("name") or slug
                board_expected = int(b_data.get("pin_count", 0))
                print(
                    f"📊 Board '{board_name}' ({board_url}): {board_expected} expected pins."
                )

                bookmarks, page = None, 1
                board_saved = 0

                while True:
                    options = {
                        "board_id": board_id,
                        "board_url": board_url,
                        "page_size": 250,
                        "field_set_key": "react_grid_pin",
                    }
                    if bookmarks:
                        options["bookmarks"] = bookmarks

                    batch_data = self._get_resource(
                        "BoardFeedResource", options, board_url
                    )
                    if not batch_data or "resource_response" not in batch_data:
                        break

                    res = batch_data["resource_response"]
                    pins = res.get("data", [])
                    if isinstance(pins, dict) and "pins" in pins:
                        pins = pins["pins"]
                    if not pins:
                        break

                    new_batch_pins = []
                    for p in pins:
                        if not isinstance(p, dict):
                            continue
                        if p.get("type") and p.get("type") != "pin":
                            continue
                        p_id = p.get("id")
                        if not p_id or p_id in seen_ids:
                            continue
                        if not p.get("images") and not p.get("title") and not p.get("description"):
                            continue

                        seen_ids.add(p_id)
                        row = self._pin_to_row(p)
                        writer.writerow(row)
                        new_batch_pins.append(row)

                    board_saved += len(new_batch_pins)
                    total_saved += len(new_batch_pins)
                    print(
                        f"  🚀 [Board {b_idx} · Batch {page}] Saved {len(new_batch_pins)} pins (Board: {board_saved}/{board_expected} · Account Total: {total_saved})"
                    )
                    f.flush()

                    new_b = res.get("bookmarks") or res.get("bookmark")
                    if isinstance(new_b, str):
                        new_b = [new_b]
                    if (
                        not new_b
                        or new_b in (["end"], ["-end-"], [""])
                        or new_b == bookmarks
                    ):
                        break
                    bookmarks, page = new_b, page + 1
                    time.sleep(1.2)

                if b_idx < len(self.board_slugs):
                    time.sleep(1.5)

        print(
            f"🎉 DONE: {total_saved} unique pins saved across {len(self.board_slugs)} board(s) for @{self.username} -> {csv_path}"
        )
        return total_saved

    def scrape(self):
        if self.board_slugs:
            return self.scrape_boards()

        print(f"🔍 Handshake for Pinterest user '{self.username}'...")
        data = self._get_resource(
            "UserResource",
            {"username": self.username, "field_set_key": "profile"},
            f"/{self.username}/",
        )
        if not data:
            return 0
        total_expected = int(
            data["resource_response"]["data"].get("pin_count", 0)
        )
        print(f"📊 Total Target: {total_expected} pins.")

        comp_dir = os.path.join(self.output_dir, self.username)
        os.makedirs(comp_dir, exist_ok=True)
        csv_path = os.path.join(comp_dir, f"{self.username}_pins.csv")

        fieldnames = [
            "Title",
            "Description",
            "Link",
            "Saves",
            "Pin",
            "Image",
            "Date",
        ]
        total_saved = 0
        seen_ids = set()
        bookmarks, page = None, 1
        source_url = f"/{self.username}/_created/"

        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()

            while True:
                options = {
                    "username": self.username,
                    "field_set_key": "profile_created_grid_item",
                    "page_size": 250,
                    "pageSize": 250,
                }
                if bookmarks:
                    options["bookmarks"] = bookmarks

                batch_data = self._get_resource(
                    "UserActivityPinsResource", options, source_url
                )

                if page == 1 and (
                    not batch_data
                    or not batch_data.get("resource_response", {}).get("data")
                ):
                    source_url = f"/{self.username}/pins/"
                    batch_data = self._get_resource(
                        "UserActivityPinsResource", options, source_url
                    )

                if not batch_data or "resource_response" not in batch_data:
                    break

                res = batch_data["resource_response"]
                pins = res.get("data", [])
                if isinstance(pins, dict) and "pins" in pins:
                    pins = pins["pins"]
                if not pins:
                    break

                new_batch_pins = []
                for p in pins:
                    p_id = p.get("id")
                    if p_id and p_id not in seen_ids:
                        seen_ids.add(p_id)
                        agg = p.get("aggregated_pin_data", {}) or {}
                        stats = agg.get("aggregated_stats", {}) or {}

                        row = {
                            "Title": p.get("title")
                            or p.get("grid_title")
                            or p.get("pinner_description")
                            or p.get("description")
                            or "",
                            "Description": (
                                p.get("description")
                                or p.get("pinner_description")
                                or ""
                            ).strip(),
                            "Link": self._clean_url(p.get("link")),
                            "Saves": stats.get(
                                "saves", p.get("repin_count", 0)
                            ),
                            "Pin": f"https://www.pinterest.com/pin/{p_id}/",
                            "Image": self._best_image_url(p.get("images")),
                            "Date": self._format_date(p.get("created_at", "")),
                        }
                        writer.writerow(row)
                        new_batch_pins.append(row)

                total_saved += len(new_batch_pins)
                print(
                    f"🚀 [Batch {page}] Saved {len(new_batch_pins)} pins (Progress: {total_saved}/{total_expected})"
                )
                f.flush()

                new_b = res.get("bookmarks") or res.get("bookmark")
                if isinstance(new_b, str):
                    new_b = [new_b]
                if (
                    not new_b
                    or new_b in (["end"], ["-end-"], [""])
                    or new_b == bookmarks
                ):
                    break
                bookmarks, page = new_b, page + 1
                time.sleep(1.2)

        print(f"🎉 DONE: {total_saved} pins saved for {self.username} -> {csv_path}")
        return total_saved


class SitemapScraper:
    """
    Scrapes one or more XML sitemaps (e.g. https://example.com/post-sitemap.xml,
    https://example.com/post-sitemap2.xml, or a sitemap_index.xml / bare domain)
    and outputs a WyteSec-compatible competitor CSV under:
      scraped_competitors/<domain_slug>/<domain_slug>_pins.csv

    Enriches sitemap entries with exact article titles and descriptions via:
      1. Fast bulk WordPress REST API (/wp-json/wp/v2/posts?per_page=100) when
         available on the target site (100 posts per HTTP request).
      2. Concurrent HTML meta-tag fallback (<title>, og:title, og:description,
         og:image) + URL-slug humanization so every post gets a clean title,
         description preview, destination link, pin image (<image:loc>), and date.
    """

    def __init__(self, competitor_slug, sitemap_urls):
        self.competitor_slug = competitor_slug
        self.sitemap_urls = sitemap_urls
        self.output_dir = "scraped_competitors"
        os.makedirs(self.output_dir, exist_ok=True)
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": BROWSER_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            }
        )

    @staticmethod
    def _normalize_url(url):
        if not url:
            return ""
        parsed = urlparse(url.strip())
        clean_path = parsed.path.rstrip("/")
        return f"{parsed.scheme}://{parsed.netloc.lower()}{clean_path}"

    @staticmethod
    def _strip_html(raw_html):
        if not raw_html:
            return ""
        no_tags = re.sub(r"<[^>]+>", " ", raw_html)
        unescaped = html.unescape(no_tags)
        return re.sub(r"\s+", " ", unescaped).strip()

    def _clean_site_suffix(self, title):
        if not title:
            return ""
        clean = html.unescape(title).strip()
        # Strip trailing " | SiteName" or " - SiteName" branding suffixes
        clean = re.sub(
            rf"\s*[\|–—\-»]\s*{re.escape(self.competitor_slug)}[^\w]*$",
            "",
            clean,
            flags=re.IGNORECASE,
        ).strip()
        # Normalize decorative bullets like "Funny Joke ‣ At The Dinner Table"
        clean = re.sub(r"\s*[‣•›»]\s*", ": ", clean)
        return re.sub(r"\s+", " ", clean).strip()

    @staticmethod
    def _humanize_slug(url):
        path = urlparse(url).path.strip("/")
        slug = path.split("/")[-1] if path else ""
        slug = re.sub(r"\.(html?|php|aspx?)$", "", slug, flags=re.IGNORECASE)
        words = [w for w in re.split(r"[-_]+", slug) if w]
        if not words:
            return url
        return " ".join(w.capitalize() for w in words)

    @staticmethod
    def _format_iso_date(date_str):
        if not date_str:
            return ""
        raw = date_str.strip()
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return dt.strftime("%Y-%m-%d %H:%M")
        except Exception:
            return raw[:16].replace("T", " ")

    def _discover_default_sitemaps(self, base_url):
        parsed = urlparse(base_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        candidates = [
            f"{origin}/post-sitemap.xml",
            f"{origin}/sitemap_index.xml",
            f"{origin}/wp-sitemap.xml",
            f"{origin}/sitemap.xml",
        ]
        for candidate in candidates:
            try:
                r = self.session.get(candidate, timeout=20)
                if r.status_code == 200 and (
                    "<urlset" in r.text or "<sitemapindex" in r.text
                ):
                    return [candidate]
            except Exception:
                continue
        return [base_url]

    def _parse_sitemap_xml(self, xml_url, visited=None):
        if visited is None:
            visited = set()
        if xml_url in visited:
            return []
        visited.add(xml_url)

        parsed = urlparse(xml_url)
        if parsed.path in ("", "/") and not xml_url.lower().endswith(".xml"):
            discovered = self._discover_default_sitemaps(xml_url)
            entries = []
            for d_url in discovered:
                entries.extend(self._parse_sitemap_xml(d_url, visited))
            return entries

        print(f"🌐 Fetching sitemap: {xml_url} ...")
        try:
            r = self.session.get(xml_url, timeout=30)
            if r.status_code != 200:
                print(f"  ⚠ HTTP {r.status_code} when fetching {xml_url}")
                return []
            xml_bytes = r.content
        except Exception as e:
            print(f"  ⚠ Could not fetch {xml_url}: {e}")
            return []

        try:
            root = ET.fromstring(xml_bytes)
        except ET.ParseError:
            # Fallback regex parser if XML has malformed entities
            locs = re.findall(r"<loc>\s*(https?://[^<\s]+)\s*</loc>", r.text)
            return [
                {"loc": loc, "lastmod": "", "image": "", "image_title": ""}
                for loc in locs
            ]

        tag_name = root.tag.split("}")[-1].lower()

        # If this is a sitemap index (<sitemapindex>), expand child post sitemaps
        if tag_name == "sitemapindex":
            child_locs = []
            for sm in root.findall(".//{*}sitemap"):
                loc_el = sm.find("{*}loc")
                if loc_el is not None and loc_el.text:
                    child_locs.append(loc_el.text.strip())

            post_sitemaps = [
                u
                for u in child_locs
                if "post-sitemap" in u.lower() or "posts-sitemap" in u.lower()
            ]
            targets = post_sitemaps if post_sitemaps else child_locs
            print(
                f"  📂 Sitemap index found with {len(targets)} post sitemap(s)."
            )
            all_entries = []
            for child_url in targets:
                all_entries.extend(self._parse_sitemap_xml(child_url, visited))
            return all_entries

        # Standard <urlset>
        origin_norm = self._normalize_url(
            f"{parsed.scheme}://{parsed.netloc}/"
        )
        entries = []
        for url_el in root.findall(".//{*}url"):
            loc_el = url_el.find("{*}loc")
            if loc_el is None or not loc_el.text:
                continue
            loc = loc_el.text.strip()
            if self._normalize_url(loc) == origin_norm:
                # Skip the bare homepage entry
                continue

            lastmod_el = url_el.find("{*}lastmod")
            lastmod = (
                self._format_iso_date(lastmod_el.text)
                if lastmod_el is not None and lastmod_el.text
                else ""
            )

            # Collect all <image:loc> tags; prefer Pinterest vertical "-p." images if present
            image_urls = []
            image_title = ""
            for img_el in url_el.findall(".//{*}image"):
                img_loc_el = img_el.find("{*}loc")
                if img_loc_el is not None and img_loc_el.text:
                    image_urls.append(img_loc_el.text.strip())
                img_title_el = img_el.find("{*}title")
                if (
                    not image_title
                    and img_title_el is not None
                    and img_title_el.text
                ):
                    image_title = img_title_el.text.strip()

            best_image = ""
            if image_urls:
                pin_imgs = [
                    u
                    for u in image_urls
                    if re.search(r"-p\.(jpe?g|png|webp)$", u, re.IGNORECASE)
                ]
                best_image = pin_imgs[0] if pin_imgs else image_urls[0]

            entries.append(
                {
                    "loc": loc,
                    "lastmod": lastmod,
                    "image": best_image,
                    "image_title": image_title,
                }
            )

        print(f"  ✓ Extracted {len(entries)} article URL(s) from {xml_url}")
        return entries

    def _fetch_wp_rest_posts_map(self, sample_url, expected_count):
        """
        Attempts to bulk-fetch post titles, descriptions, dates, and images via
        WordPress REST API (/wp-json/wp/v2/posts?per_page=100), which returns
        100 posts per request (10-15x faster than fetching individual HTML pages).
        """
        parsed = urlparse(sample_url)
        api_url = f"{parsed.scheme}://{parsed.netloc}/wp-json/wp/v2/posts"
        wp_map = {}
        page = 1
        max_pages = max(20, (expected_count // 100) + 5)

        while page <= max_pages:
            try:
                r = self.session.get(
                    api_url,
                    params={
                        "per_page": 100,
                        "page": page,
                        "_fields": "link,date,title,excerpt,yoast_head_json",
                    },
                    timeout=20,
                )
                if r.status_code != 200:
                    break
                posts = r.json()
                if not isinstance(posts, list) or not posts:
                    break

                for post in posts:
                    link = post.get("link") or ""
                    norm = self._normalize_url(link)
                    if not norm:
                        continue

                    raw_title = (
                        (post.get("title") or {}).get("rendered")
                        or (post.get("yoast_head_json") or {}).get("og_title")
                        or ""
                    )
                    title = self._clean_site_suffix(self._strip_html(raw_title))

                    yoast = post.get("yoast_head_json") or {}
                    raw_desc = (
                        yoast.get("og_description")
                        or yoast.get("description")
                        or (post.get("excerpt") or {}).get("rendered")
                        or ""
                    )
                    description = self._strip_html(raw_desc)
                    # Remove trailing "[…]" or "&hellip;" markers
                    description = re.sub(r"\s*\[\s*[…\.]+\s*\]\s*$", "…", description)

                    og_images = yoast.get("og_image") or []
                    og_image = (
                        og_images[0].get("url", "")
                        if isinstance(og_images, list)
                        and og_images
                        and isinstance(og_images[0], dict)
                        else ""
                    )

                    date_str = self._format_iso_date(post.get("date") or "")
                    wp_map[norm] = {
                        "title": title,
                        "description": description,
                        "date": date_str,
                        "image": og_image,
                    }

                if page == 1:
                    print(
                        f"⚡ WordPress REST API detected on {parsed.netloc} - bulk-fetching article titles & descriptions (100/batch)..."
                    )
                print(
                    f"  📥 [WP-API Batch {page}] Loaded metadata for {len(wp_map)} posts..."
                )

                total_pages = int(r.headers.get("X-WP-TotalPages", page))
                if page >= total_pages:
                    break
                page += 1
            except Exception:
                break

        return wp_map

    def _scrape_single_page_meta(self, url):
        """
        Fallback HTML metadata extractor for any sitemap URL not covered by
        the WordPress REST API.
        """
        try:
            r = self.session.get(url, timeout=12)
            if r.status_code != 200:
                return None
            text = r.text

            og_title_m = re.search(
                r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
                text,
                re.IGNORECASE,
            ) or re.search(
                r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:title["\']',
                text,
                re.IGNORECASE,
            )
            title_m = re.search(
                r"<title[^>]*>(.*?)</title>", text, re.IGNORECASE | re.DOTALL
            )
            raw_title = (
                og_title_m.group(1)
                if og_title_m
                else (title_m.group(1) if title_m else "")
            )

            og_desc_m = (
                re.search(
                    r'<meta[^>]+(?:property=["\']og:description["\']|name=["\']description["\'])[^>]+content=["\']([^"\']+)["\']',
                    text,
                    re.IGNORECASE,
                )
                or re.search(
                    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property=["\']og:description["\']|name=["\']description["\'])',
                    text,
                    re.IGNORECASE,
                )
            )
            raw_desc = og_desc_m.group(1) if og_desc_m else ""

            og_img_m = re.search(
                r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
                text,
                re.IGNORECASE,
            ) or re.search(
                r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
                text,
                re.IGNORECASE,
            )
            raw_img = og_img_m.group(1) if og_img_m else ""

            return {
                "title": self._clean_site_suffix(self._strip_html(raw_title)),
                "description": self._strip_html(raw_desc),
                "image": html.unescape(raw_img).strip(),
            }
        except Exception:
            return None

    def scrape(self):
        all_entries = []
        seen_norms = set()

        for sm_url in self.sitemap_urls:
            entries = self._parse_sitemap_xml(sm_url)
            for entry in entries:
                norm = self._normalize_url(entry["loc"])
                if norm and norm not in seen_norms:
                    seen_norms.add(norm)
                    all_entries.append(entry)

        if not all_entries:
            print(f"❌ No article URLs found in sitemap(s) for '{self.competitor_slug}'.")
            return 0

        total_expected = len(all_entries)
        print(
            f"📊 Total Unique Articles across sitemap(s) for '{self.competitor_slug}': {total_expected}"
        )

        # 1. Try fast WordPress REST API bulk metadata lookup first
        wp_map = self._fetch_wp_rest_posts_map(
            all_entries[0]["loc"], total_expected
        )

        # 2. Identify any remaining entries that weren't in WP REST API
        missing_entries = [
            e
            for e in all_entries
            if self._normalize_url(e["loc"]) not in wp_map
        ]

        html_meta_map = {}
        if missing_entries:
            print(
                f"🔎 Fetching HTML metadata concurrently for {len(missing_entries)} remaining URL(s)..."
            )
            with ThreadPoolExecutor(max_workers=12) as executor:
                future_to_norm = {
                    executor.submit(self._scrape_single_page_meta, e["loc"]): self._normalize_url(
                        e["loc"]
                    )
                    for e in missing_entries
                }
                completed = 0
                for future in as_completed(future_to_norm):
                    norm = future_to_norm[future]
                    meta = future.result()
                    if meta:
                        html_meta_map[norm] = meta
                    completed += 1
                    if completed % 100 == 0 or completed == len(missing_entries):
                        print(
                            f"  🌐 [HTML Meta] Enriched {completed}/{len(missing_entries)} URL(s)"
                        )

        comp_dir = os.path.join(self.output_dir, self.competitor_slug)
        os.makedirs(comp_dir, exist_ok=True)
        csv_path = os.path.join(comp_dir, f"{self.competitor_slug}_pins.csv")

        fieldnames = [
            "Title",
            "Description",
            "Link",
            "Saves",
            "Pin",
            "Image",
            "Date",
        ]

        total_saved = 0
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()

            for entry in all_entries:
                loc = entry["loc"]
                norm = self._normalize_url(loc)
                meta = wp_map.get(norm) or html_meta_map.get(norm) or {}

                title = (
                    meta.get("title")
                    or self._clean_site_suffix(entry.get("image_title") or "")
                    or self._humanize_slug(loc)
                )
                description = meta.get("description") or ""
                # Prefer the sitemap's <image:loc> (which on sites like example.com
                # is the vertical Pinterest pin graphic "*-p.jpg"), falling back
                # to the page's og:image.
                image = entry.get("image") or meta.get("image") or ""
                date_str = entry.get("lastmod") or meta.get("date") or ""

                row = {
                    "Title": title,
                    "Description": description,
                    "Link": loc,
                    "Saves": 0,
                    "Pin": loc,
                    "Image": image,
                    "Date": date_str,
                }
                writer.writerow(row)
                total_saved += 1

            f.flush()

        print(
            f"🎉 DONE: {total_saved} sitemap article(s) saved for '{self.competitor_slug}' -> {csv_path}"
        )
        return total_saved


def _extract_domain_slug(url):
    parsed = urlparse(url if "://" in url else f"https://{url}")
    host = parsed.netloc.lower().replace("www.", "")
    base = host.split(".")[0] if host else "website"
    return re.sub(r"[^a-zA-Z0-9_-]", "-", base) or "website"


def _classify_target(raw_token):
    """
    Classifies a user-supplied token into one of:
      ("pinterest_user", username)
      ("pinterest_board", username, board_slug)
      ("sitemap", domain_slug, full_url)
    Accepts:
      - Pinterest usernames ("sandrabirak", "@laffgaff")
      - Pinterest profile URLs ("https://www.pinterest.com/sandrabirak/_created/")
      - Pinterest board URLs ("https://www.pinterest.com/laffgaff/joke-of-the-day/",
        or shorthand "laffgaff/joke-of-the-day")
      - Website sitemap XML URLs ("https://example.com/post-sitemap.xml")
      - Bare website URLs ("https://example.com")
    """
    token = raw_token.strip().strip(",")
    if not token:
        return None

    profile_tabs = {"_created", "_saved", "pins", "boards", "_profile", "_tools"}

    # Full Pinterest URL (profile or specific board)
    if "pinterest." in token.lower():
        parsed = urlparse(token if "://" in token else f"https://{token}")
        parts = [p for p in parsed.path.strip("/").split("/") if p]
        if parts and parts[0].lower() not in ("pin", "search", "ideas"):
            username = parts[0].lstrip("@")
            if len(parts) >= 2 and parts[1].lower() not in profile_tabs:
                return ("pinterest_board", username, parts[1])
            return ("pinterest_user", username)

    # Shorthand "username/board-slug" (no protocol, no domain dot in first segment)
    if (
        "://" not in token
        and not token.lower().endswith(".xml")
        and "/" in token
        and "." not in token.split("/")[0]
    ):
        parts = [p for p in token.strip("/").split("/") if p]
        if len(parts) >= 2:
            username = parts[0].lstrip("@")
            if parts[1].lower() not in profile_tabs:
                return ("pinterest_board", username, parts[1])
            return ("pinterest_user", username)

    # Website URL or Sitemap XML URL
    if (
        "://" in token
        or token.lower().endswith(".xml")
        or ("/" in token and "." in token.split("/")[0])
        or ("." in token and not token.startswith("@"))
    ):
        full_url = token if "://" in token else f"https://{token}"
        slug = _extract_domain_slug(full_url)
        return ("sitemap", slug, full_url)

    # Default: Pinterest username
    return ("pinterest_user", token.lstrip("@"))


if __name__ == "__main__":
    print(
        "--- WyteSec Competitor Scraper (Pinterest Accounts, Boards & Website Sitemaps) ---"
    )
    user_input = input(
        "Enter Pinterest Username/Profile URL, Board URL(s), Sitemap XML URL(s), Comma-Separated List, or .txt file path: "
    ).strip()

    if os.path.isfile(user_input):
        with open(user_input, "r", encoding="utf-8") as f:
            raw_tokens = [l.strip() for l in f if l.strip()]
    elif "," in user_input:
        raw_tokens = [u.strip() for u in user_input.split(",") if u.strip()]
    else:
        raw_tokens = [u.strip() for u in user_input.split() if u.strip()]

    pinterest_users = []
    pinterest_boards_by_user = {}
    sitemaps_by_slug = {}

    for token in raw_tokens:
        classified = _classify_target(token)
        if not classified:
            continue
        if classified[0] == "pinterest_user":
            username = classified[1]
            if username and username not in pinterest_users:
                pinterest_users.append(username)
        elif classified[0] == "pinterest_board":
            _, username, board_slug = classified
            pinterest_boards_by_user.setdefault(username, [])
            if board_slug not in pinterest_boards_by_user[username]:
                pinterest_boards_by_user[username].append(board_slug)
        elif classified[0] == "sitemap":
            _, slug, full_url = classified
            sitemaps_by_slug.setdefault(slug, [])
            if full_url not in sitemaps_by_slug[slug]:
                sitemaps_by_slug[slug].append(full_url)

    # If the user supplied specific boards for an account, remove that account
    # from the full-profile list so only the selected boards are scraped.
    pinterest_users = [
        u for u in pinterest_users if u not in pinterest_boards_by_user
    ]

    total_targets = (
        len(pinterest_users)
        + len(pinterest_boards_by_user)
        + len(sitemaps_by_slug)
    )
    if total_targets == 0:
        print("❌ No valid Pinterest usernames, boards, or sitemap URLs found.")
    else:
        start_all = time.time()
        grand_total = 0
        current_idx = 0

        for user in pinterest_users:
            current_idx += 1
            print(
                f"\n[{current_idx}/{total_targets}] Processing Pinterest Account (Full Profile): @{user}"
            )
            try:
                grand_total += PinterestScraper(user).scrape()
            except Exception as e:
                print(f"  ❌ Error: {e}")
            if current_idx < total_targets:
                time.sleep(3)

        for user, board_slugs in pinterest_boards_by_user.items():
            current_idx += 1
            print(
                f"\n[{current_idx}/{total_targets}] Processing {len(board_slugs)} Selected Board(s) for @{user}:"
            )
            for b_slug in board_slugs:
                print(f"  • https://www.pinterest.com/{user}/{b_slug}/")
            try:
                grand_total += PinterestScraper(
                    user, board_slugs=board_slugs
                ).scrape()
            except Exception as e:
                print(f"  ❌ Error: {e}")
            if current_idx < total_targets:
                time.sleep(3)

        for slug, sm_urls in sitemaps_by_slug.items():
            current_idx += 1
            print(
                f"\n[{current_idx}/{total_targets}] Processing Website Sitemap(s) for '{slug}' ({len(sm_urls)} file(s)):"
            )
            for u in sm_urls:
                print(f"  • {u}")
            try:
                grand_total += SitemapScraper(slug, sm_urls).scrape()
            except Exception as e:
                print(f"  ❌ Error: {e}")

        duration = round((time.time() - start_all) / 60, 2)
        print("\n" + "=" * 45)
        print("✅ BATCH COMPLETE")
        print(f"Total Items Collected: {grand_total}")
        print(f"Total Targets Processed: {total_targets}")
        print(f"Total Time: {duration} minutes")
        print("=" * 45)
