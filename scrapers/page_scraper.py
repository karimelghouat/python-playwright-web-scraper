import re
import json
import html as html_module
import requests
from urllib.parse import urlparse, urljoin
from urllib.robotparser import RobotFileParser
from core.logger import logger

# ── Quality filter constants ───────────────────────────────────────────────────

ACCEPTED_FORMATS = ('.jpg', '.jpeg', '.png', '.webp')
REJECTED_FORMATS = ('.avif', '.svg', '.gif', '.ico', '.bmp', '.tiff', '.webp2')
THUMBNAIL_PATH_FRAGMENTS = [
    '/thumb/', '/thumbnail/', '/thumbs/', '/small/', '/mini/',
    '/icon/', '/avatar/', '/tiny/', '/crop/', '/scaled/'
]
MIN_SIZE_PARAM_VALUE = 500   # reject ?w=150, ?width=300, etc.

HEADERS = {
    'User-Agent': (
        'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
        'AppleWebKit/537.36 (KHTML, like Gecko) '
        'Chrome/124.0.0.0 Safari/537.36'
    ),
    'Accept-Language': 'de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
    # NOTE: Do NOT set Accept-Encoding manually. When 'br' (Brotli) is advertised,
    # the server compresses with Brotli but requests has no native Brotli decoder,
    # returning undecodable binary. Omitting this header lets requests use gzip/deflate only.
}

# Cached per-domain, since a batch run scrapes many URLs off the same handful
# of source sites — fetching robots.txt on every single page would be wasteful.
_robots_cache: dict = {}


def _is_allowed_by_robots(url: str) -> bool:
    """
    Checks the target domain's robots.txt before scraping. A missing/
    unreachable robots.txt (timeout, 404, connection error) is treated as
    "no restrictions" — that's the standard convention, and matches this
    scraper's general fail-open posture (a scrape failure just means that
    row's title/image stay unfilled, not a hard stop).
    """
    try:
        parsed = urlparse(url)
        domain = f"{parsed.scheme}://{parsed.netloc}"
    except Exception:
        return True

    if domain not in _robots_cache:
        parser = RobotFileParser()
        try:
            resp = requests.get(f"{domain}/robots.txt", headers=HEADERS, timeout=8)
            if resp.status_code == 200:
                parser.parse(resp.text.splitlines())
            else:
                parser.parse([])  # no robots.txt → allow all
        except requests.exceptions.RequestException:
            parser.parse([])  # unreachable → allow all
        _robots_cache[domain] = parser

    return _robots_cache[domain].can_fetch(HEADERS['User-Agent'], url)


# ── Internal helpers ───────────────────────────────────────────────────────────

def _is_quality_image(url: str) -> bool:
    """
    Returns True only if the image URL passes all format + size quality filters.
    Rejects: avif/svg/gif/ico, downscaled CDN variants (w<500), thumbnail paths,
    data URIs, and protocol-relative or relative URLs.
    """
    if not url or not url.startswith('http'):
        return False

    url_lower = url.lower()
    path = url_lower.split('?')[0]

    # Reject bad formats
    for fmt in REJECTED_FORMATS:
        if path.endswith(fmt):
            return False

    # Must end with an accepted format OR come from a known image CDN
    has_accepted_ext = any(path.endswith(fmt) for fmt in ACCEPTED_FORMATS)
    from_known_cdn = any(cdn in url_lower for cdn in [
        'cloudinary.com', 'imgix.net', 'images.unsplash',
        'wp-content/uploads', 'pinimg.com', '/media/', '/static/'
    ])
    if not has_accepted_ext and not from_known_cdn:
        return False

    # Reject thumbnail path fragments
    for fragment in THUMBNAIL_PATH_FRAGMENTS:
        if fragment in url_lower:
            return False

    # Reject resize query params with small values
    if '?' in url:
        query = url.split('?', 1)[1].lower()
        for param in ('w=', 'width='):
            if param in query:
                match = re.search(rf'{param}(\d+)', query)
                if match:
                    try:
                        if int(match.group(1)) < MIN_SIZE_PARAM_VALUE:
                            return False
                    except ValueError:
                        pass

    return True


def _absolute_url(url: str, base_url: str) -> str:
    """Converts any URL variant to a fully qualified absolute URL."""
    if not url:
        return ''
    url = url.strip()
    if url.startswith('data:'):
        return ''
    if url.startswith('//'):
        scheme = urlparse(base_url).scheme or 'https'
        return f'{scheme}:{url}'
    if url.startswith('/'):
        parsed = urlparse(base_url)
        return f'{parsed.scheme}://{parsed.netloc}{url}'
    if not url.startswith('http'):
        return urljoin(base_url, url)
    return url


def _decode(text: str) -> str:
    """Decodes HTML entities (e.g. &amp; → &, &#xFC; → ü)."""
    if not text:
        return ''
    return html_module.unescape(text.strip())


def _strip_tags(text: str) -> str:
    """Strips all HTML tags, leaving only inner text."""
    return re.sub(r'<[^>]+>', '', text).strip()


def _clean_title(title: str, url: str) -> str:
    """
    Strips website-name / brand suffixes from a title using separator analysis.
    Mirrors the GAS cleanTitle() logic exactly.
    e.g. 'Pancake Poppers – Gourmet Küche' → 'Pancake Poppers'
    """
    if not title:
        return ''

    brand_name = ''
    try:
        domain = urlparse(url).netloc.lower().replace('www.', '')
        brand_name = domain.split('.')[0]
    except Exception:
        pass

    separators = [' \u2013 ', ' - ', ' | ', ' \u2014 ', ' : ']
    cleaned = title.strip()
    changed = True

    while changed:
        changed = False
        for sep in separators:
            if sep in cleaned:
                parts = cleaned.split(sep)
                if len(parts) > 1:
                    last_part = parts[-1].strip().lower()
                    is_brand = (
                        (brand_name and brand_name in last_part) or
                        bool(re.search(r'\.(com|de|net|org|co|uk|it|fr|es|at|ch|me)$', last_part)) or
                        len(last_part) < 5
                    )
                    if is_brand:
                        parts.pop()
                        cleaned = sep.join(parts).strip()
                        changed = True
                        break

    return cleaned


def _extract_json_ld(html: str) -> dict:
    """
    Parses the first Recipe or Article JSON-LD block from the page.
    Handles @type as both a string and a list (e.g. ["Recipe", "Thing"]).
    Returns a dict or empty dict if nothing usable found.
    """
    target_types = {'Recipe', 'Article', 'BlogPosting', 'NewsArticle'}

    def _type_matches(item):
        """Returns True if the item's @type matches any target type."""
        if not isinstance(item, dict):
            return False
        t = item.get('@type', '')
        # @type can be a string or a list
        if isinstance(t, list):
            return any(str(v) in target_types for v in t)
        return str(t) in target_types

    blocks = re.findall(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html, re.IGNORECASE | re.DOTALL
    )
    for block in blocks:
        try:
            data = json.loads(block.strip())
        except Exception:
            continue

        try:
            # Handle @graph wrapper
            if isinstance(data, dict) and '@graph' in data:
                for item in data['@graph']:
                    if _type_matches(item):
                        return item

            if isinstance(data, list):
                for item in data:
                    if _type_matches(item):
                        return item

            if _type_matches(data):
                return data
        except Exception:
            continue

    return {}


def _get_meta(html: str, attr_name: str, attr_value: str) -> str:
    """
    Extracts the content= value of a <meta> tag matching attr_name=attr_value.
    Handles both attribute orderings (content before or after property/name).
    """
    escaped = re.escape(attr_value)
    # Order 1: property/name first, then content
    m = re.search(
        rf'<meta[^>]+{attr_name}=["\']' + escaped + r'["\'][^>]+content=["\']([^"\']+)["\'][^>]*>',
        html, re.IGNORECASE
    )
    if not m:
        # Order 2: content first, then property/name
        m = re.search(
            rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+{attr_name}=["\']' + escaped + r'["\'][^>]*>',
            html, re.IGNORECASE
        )
    return _decode(m.group(1)) if m else ''


def _extract_from_html(html: str, url: str) -> dict:
    """
    Extracts title and highest-quality image from raw or browser-rendered HTML.
    """
    result = {'title': '', 'image': ''}
    if not html:
        return result

    # Pre-parse JSON-LD once
    try:
        json_ld = _extract_json_ld(html)
    except Exception as e:
        logger.warning(f"JSON-LD parse error for {url}: {e} — continuing without it.")
        json_ld = {}

    # ══════════════════════════════════════════════════════════════════════
    # TITLE EXTRACTION
    # ══════════════════════════════════════════════════════════════════════
    title = ''

    # 1. JSON-LD headline / name
    if not title and json_ld:
        for field in ('headline', 'name'):
            raw = json_ld.get(field, '')
            if isinstance(raw, str) and len(raw.strip()) > 5:
                title = _decode(raw)
                break

    # 2. <h1> — main visible article heading
    if not title:
        h1 = re.search(r'<h1[^>]*>(.*?)</h1>', html, re.IGNORECASE | re.DOTALL)
        if h1:
            raw = _strip_tags(h1.group(1))
            if raw and len(raw) > 5:
                title = _decode(raw)

    # 3. og:title
    if not title:
        og = _get_meta(html, 'property', 'og:title') or _get_meta(html, 'name', 'og:title')
        if og:
            title = _clean_title(og, url)

    # 4. twitter:title
    if not title:
        tw = _get_meta(html, 'name', 'twitter:title') or _get_meta(html, 'property', 'twitter:title')
        if tw:
            title = _clean_title(tw, url)

    # 5. <title> tag — last resort, strip brand suffix
    if not title:
        t_match = re.search(r'<title[^>]*>([^<]+)</title>', html, re.IGNORECASE)
        if t_match:
            title = _clean_title(_decode(t_match.group(1)), url)

    result['title'] = title

    # ══════════════════════════════════════════════════════════════════════
    # IMAGE EXTRACTION
    # ══════════════════════════════════════════════════════════════════════
    image = ''
    candidates = []

    # 1. og:image
    og_img = _get_meta(html, 'property', 'og:image') or _get_meta(html, 'name', 'og:image')
    if og_img:
        candidates.append(_absolute_url(og_img, url))

    # 2. twitter:image / twitter:image:src
    for tw_key in ('twitter:image', 'twitter:image:src'):
        tw_img = _get_meta(html, 'name', tw_key) or _get_meta(html, 'property', tw_key)
        if tw_img:
            candidates.append(_absolute_url(tw_img, url))
            break

    # 3. JSON-LD image field
    if json_ld:
        ld_img = json_ld.get('image', '') or json_ld.get('thumbnailUrl', '')
        if isinstance(ld_img, (list, tuple)):
            ld_img = ld_img[0] if ld_img else ''
        if isinstance(ld_img, dict):
            ld_img = ld_img.get('url', '') or ld_img.get('contentUrl', '')
        if ld_img and isinstance(ld_img, str):
            candidates.append(_absolute_url(_decode(ld_img), url))

    # 4. link[rel="image_src"]
    img_src = re.search(
        r'<link[^>]+rel=["\']image_src["\'][^>]+href=["\']([^"\']+)["\']',
        html, re.IGNORECASE
    )
    if img_src:
        candidates.append(_absolute_url(_decode(img_src.group(1)), url))

    # Pick the first candidate that passes quality filters
    for c in candidates:
        if _is_quality_image(c):
            image = c
            break

    # 5. Fallback: scan all <img> tags, pick the largest quality image
    if not image:
        img_tags = re.findall(r'<img[^>]+>', html, re.IGNORECASE)
        best_area = 0
        for tag in img_tags:
            srcset_m = re.search(r'srcset=["\']([^"\']+)["\']', tag, re.IGNORECASE)
            src_m = re.search(r'(?<!\w)src=["\']([^"\']+)["\']', tag, re.IGNORECASE)

            srcs = []
            if srcset_m:
                for entry in srcset_m.group(1).split(','):
                    parts = entry.strip().split()
                    if parts:
                        srcs.append(_absolute_url(_decode(parts[0]), url))
            if src_m:
                srcs.append(_absolute_url(_decode(src_m.group(1)), url))

            for src in srcs:
                if not _is_quality_image(src):
                    continue
                w_m = re.search(r'width=["\']?(\d+)', tag, re.IGNORECASE)
                h_m = re.search(r'height=["\']?(\d+)', tag, re.IGNORECASE)
                w = int(w_m.group(1)) if w_m else 600
                h = int(h_m.group(1)) if h_m else 400
                area = w * h
                if area > best_area and w >= 400:
                    best_area = area
                    image = src

    result['image'] = image
    return result


import threading
_browser_lock = threading.Lock()

def _scrape_with_browser(url: str) -> str:
    """
    Renders a page using headless Chrome to pass WAF / JS / SiteGround / Cloudflare challenges.
    Serialized with _browser_lock to prevent simultaneous browser instances crashing on macOS.
    Returns page_source HTML or empty string on failure.
    """
    with _browser_lock:
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options
        from selenium.webdriver.chrome.service import Service
        import subprocess
        import time

        options = Options()
        options.add_argument('--headless=new')
        options.add_argument('--disable-gpu')
        options.add_argument('--no-sandbox')
        options.add_argument('--disable-dev-shm-usage')
        options.add_argument('user-agent=Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36')
        options.add_argument('--disable-blink-features=AutomationControlled')

        driver = None
        try:
            service = Service(log_output=subprocess.DEVNULL)
            driver = webdriver.Chrome(service=service, options=options)
            driver.set_page_load_timeout(25)
            driver.get(url)
            # Give WAF / JS redirects 2.5s to settle
            time.sleep(2.5)
            html = driver.page_source
            return html
        except Exception as e:
            logger.warning(f"Headless browser scraping error for {url}: {e}")
            return ""
        finally:
            if driver:
                try:
                    driver.quit()
                except Exception:
                    pass


# ── Public API ─────────────────────────────────────────────────────────────────

def scrape_page(url: str) -> dict:
    """
    Fetches a URL and extracts the best available title and image.
    Attempts fast HTTP request first; automatically falls back to headless browser
    if WAF / bot-challenge (SiteGround sgcaptcha, Cloudflare, 202/403) or empty data detected.
    """
    result = {'title': '', 'image': '', 'success': False}

    if not _is_allowed_by_robots(url):
        logger.warning(f"Skipping scrape — disallowed by robots.txt: {url}")
        return result

    html = ""
    use_browser_fallback = False

    # 1. Fast HTTP Request
    try:
        resp = requests.get(url, headers=HEADERS, timeout=12, allow_redirects=True)
        if resp.status_code == 200 and len(resp.text) > 600 and "sgcaptcha" not in resp.text.lower() and "cf-browser-verification" not in resp.text.lower():
            html = resp.text
            result['success'] = True
        else:
            logger.info(f"HTTP {resp.status_code} or bot challenge detected for {url}. Engaging headless browser renderer...")
            use_browser_fallback = True
    except Exception as e:
        logger.info(f"Fast HTTP request failed ({e}) for {url}. Engaging headless browser renderer...")
        use_browser_fallback = True

    # 2. Extract from Fast HTTP HTML
    if html and not use_browser_fallback:
        extracted = _extract_from_html(html, url)
        result['title'] = extracted['title']
        result['image'] = extracted['image']

        # If fast extraction failed to find title or image, try browser fallback
        if not result['title'] or not result['image']:
            logger.info(f"Missing title or image from fast scrape. Trying headless browser fallback for {url}...")
            use_browser_fallback = True

    # 3. Headless Browser Fallback (handles SiteGround Captcha, Cloudflare, JS-rendered SPAs)
    if use_browser_fallback:
        browser_html = _scrape_with_browser(url)
        if browser_html:
            extracted = _extract_from_html(browser_html, url)
            if extracted.get('title'):
                result['title'] = extracted['title']
            if extracted.get('image'):
                result['image'] = extracted['image']
            result['success'] = True

    logger.info(
        f"Scraped '{url[:70]}' → "
        f"title='{result['title'][:55]}' | "
        f"image='{result['image'][:70]}'"
    )
    return result
