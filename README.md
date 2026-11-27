# Python & Playwright Multi-Mode Web Data Extraction Engine

A production-grade **Python & Playwright** web scraping and data extraction toolkit designed to mine, clean, and export structured datasets from dynamic JavaScript SPAs, recursive XML sitemaps, REST APIs, and infinite-scroll web feeds.

## ✨ Key Engineering Features

1. **Dual-Mode HTML & Headless Browser Extraction (`scrapers/page_scraper.py`)**
   - **Fast HTTP First:** Attempts low-latency `requests` extraction with realistic browser headers and Brotli-safe content negotiation.
   - **Automatic Headless Browser Fallback:** Detects WAF challenges (Cloudflare, SiteGround `sgcaptcha`, HTTP 202/403, or empty JS roots) and seamlessly engages a thread-locked headless Chrome instance.
   - **Per-Domain `robots.txt` Caching:** Uses Python's `RobotFileParser` with an in-memory per-domain cache to avoid redundant network round-trips across large batch runs.
   - **5-Stage Metadata & JSON-LD `@graph` Parser:** Extracts structured titles and high-resolution images across `application/ld+json` (`Recipe`, `Article`, `BlogPosting`), `<h1>`, `og:title`, `twitter:title`, and `srcset` attributes while rejecting low-resolution thumbnails (`w < 500`), SVGs, and icons.

2. **Recursive XML Sitemap & Bulk REST API Enricher (`scrapers/multi_mode_scraper.py`)**
   - Parses single or comma-separated XML sitemaps (`sitemap_index.xml`, `post-sitemap.xml`, `post-sitemap2.xml`).
   - Automatically detects WordPress targets and batch-fetches post titles and featured media via `/wp-json/wp/v2/posts?_embed=wp:featuredmedia&per_page=100` (extracting 1,500+ records in under 20 seconds).
   - Includes a persistent Playwright infinite-scroll extractor for social boards and visual feeds with incremental CSV checkpointing and automatic deduplication.

## 📁 Repository Structure

```text
├── core/
│   └── logger.py                 # Colorized console + rotating 10MB file logger
├── scrapers/
│   ├── page_scraper.py           # Dual-mode HTTP + Headless Chrome extractor & JSON-LD parser
│   └── multi_mode_scraper.py     # XML Sitemap, Bulk WP REST API & Playwright infinite-scroll engine
└── requirements.txt
```

## 🚀 Quick Start

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
```

### Example 1: Extract Structured Metadata & High-Res Media from Any URL
```python
from scrapers.page_scraper import scrape_page

data = scrape_page("https://example.com/article-slug")
print(data)
# {'title': 'Clean Article Headline', 'image': 'https://cdn.example.com/hero.jpg', 'success': True}
```

### Example 2: Bulk Extract from XML Sitemaps into Clean CSV
```bash
python3 scrapers/multi_mode_scraper.py --niche=tech --accounts="example=https://example.com/post-sitemap.xml"
```

---
*Engineered by [Karim El Ghouat](https://github.com/karimelghouat) — Available for custom scraping & data engineering projects on [Fiverr](https://www.fiverr.com/karim_el_ghouat).*
