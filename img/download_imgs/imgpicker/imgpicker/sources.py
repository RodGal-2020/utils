"""Image sources. Each one returns candidates with a common shape:

    {
      "id":       unique id ("commons:File:X.jpg", "openverse:<uuid>", ...),
      "source":   "commons" | "wikidata" | "openverse" | "pixabay",
      "title":    human-readable title,
      "thumb":    URL of a small preview (shown directly by the browser),
      "page_url": page with the full credits,
      "author", "license": credit fields,
      "width", "height": original size (if known),
      "text":     free text used by the metadata classifier
                  (title, categories, tags, description...),
      "prior":    source-specific ranking bonus,
      "full":     how to fetch the full image: {"commons": title} or {"url": url},
    }
"""

from __future__ import annotations

import html
import re
import urllib.parse

from .net import Http

COMMONS_API = "https://commons.wikimedia.org/w/api.php"
WIKIDATA_API = "https://www.wikidata.org/w/api.php"
OPENVERSE_API = "https://api.openverse.org/v1/images/"
PIXABAY_API = "https://pixabay.com/api/"

THUMB_WIDTH = 330
EXTMETA = "Artist|LicenseShortName|Categories|ImageDescription|ObjectName"


def strip_html(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", text or "")).strip()


def normalize_commons_title(title: str) -> str:
    title = title.strip()
    if title.startswith("http"):  # URL of the file page
        title = urllib.parse.unquote(title.rsplit("/", 1)[-1])
    if not title.lower().startswith("file:"):
        title = "File:" + title
    return title.replace("_", " ")


def dedup_key(title: str) -> str:
    """Rough key to spot the same image coming from different sources."""
    t = re.sub(r"^file:", "", title.lower())
    t = re.sub(r"\.(jpe?g|png|tiff?|gif|webp)$", "", t)
    return re.sub(r"[^a-z0-9]+", "", t)


# --------------------------------------------------------------------------
# Wikimedia Commons
# --------------------------------------------------------------------------

def _commons_candidate(page: dict, prior: float = 0.0, extra_text: str = "") -> dict | None:
    if "imageinfo" not in page:
        return None
    ii = page["imageinfo"][0]
    meta = {k: strip_html(v.get("value", "")) for k, v in ii.get("extmetadata", {}).items()}
    title = page["title"]
    return {
        "id": f"commons:{title}",
        "source": "commons",
        "title": title[5:] if title.startswith("File:") else title,
        "thumb": ii.get("thumburl") or ii.get("url"),
        "page_url": ii.get("descriptionurl", ""),
        "author": meta.get("Artist", ""),
        "license": meta.get("LicenseShortName", ""),
        "width": ii.get("width"), "height": ii.get("height"),
        "text": " | ".join(filter(None, [title, meta.get("ObjectName", ""),
                                         meta.get("Categories", "").replace("|", " | "),
                                         meta.get("ImageDescription", "")[:400], extra_text])),
        "prior": prior,
        "full": {"commons": title},
    }


def commons_search(http: Http, query: str, limit: int, page: int) -> list[dict]:
    """Search + image info in a single API call (generator=search)."""
    data = http.json(COMMONS_API, {
        "action": "query", "format": "json", "formatversion": "2",
        "generator": "search", "gsrsearch": f"{query} filetype:bitmap",
        "gsrnamespace": 6, "gsrlimit": limit, "gsroffset": page * limit,
        "prop": "imageinfo", "iiprop": "url|extmetadata|size",
        "iiurlwidth": THUMB_WIDTH, "iiextmetadatafilter": EXTMETA,
    })
    pages = sorted(data.get("query", {}).get("pages", []), key=lambda p: p.get("index", 0))
    out = []
    for rank, p in enumerate(pages):
        c = _commons_candidate(p, prior=0.3 - 0.02 * rank)  # small bonus for search rank
        if c:
            out.append(c)
    return out


def commons_files(http: Http, titles: list[str], width: int = THUMB_WIDTH,
                  prior: float = 0.0, extra_text: dict | None = None) -> list[dict]:
    """Image info for known file titles (batched by 50), in input order."""
    out: dict[str, dict] = {}
    titles = [normalize_commons_title(t) for t in titles]
    for i in range(0, len(titles), 50):
        chunk = titles[i:i + 50]
        data = http.json(COMMONS_API, {
            "action": "query", "format": "json", "formatversion": "2",
            "titles": "|".join(chunk), "prop": "imageinfo",
            "iiprop": "url|extmetadata|size", "iiurlwidth": width,
            "iiextmetadatafilter": EXTMETA,
        })
        query = data.get("query", {})
        renamed = {n["from"]: n["to"] for n in query.get("normalized", [])}
        back = {renamed.get(t, t): t for t in chunk}
        for p in query.get("pages", []):
            original = back.get(p["title"], p["title"])
            c = _commons_candidate(p, prior, (extra_text or {}).get(original, ""))
            if c:
                out[original] = c
    return [out[t] for t in titles if t in out]


def commons_full_url(http: Http, title: str, max_side: int) -> str:
    """URL of the image scaled so that its longer side is at most max_side."""
    data = http.json(COMMONS_API, {
        "action": "query", "format": "json", "formatversion": "2",
        "titles": title, "prop": "imageinfo", "iiprop": "url|size",
    }, cache=False)
    ii = data["query"]["pages"][0]["imageinfo"][0]
    w, h = ii.get("width") or 0, ii.get("height") or 0
    if max(w, h) <= max_side:
        return ii["url"]
    width = max_side if w >= h else max(1, round(max_side * w / h))
    data = http.json(COMMONS_API, {
        "action": "query", "format": "json", "formatversion": "2",
        "titles": title, "prop": "imageinfo", "iiprop": "url", "iiurlwidth": width,
    }, cache=False)
    ii = data["query"]["pages"][0]["imageinfo"][0]
    return ii.get("thumburl") or ii["url"]


# --------------------------------------------------------------------------
# Wikidata: canonical images of the entities that match the query
# --------------------------------------------------------------------------

# property -> (text added for the classifier, ranking prior)
WIKIDATA_PROPS = {
    "P18": ("", 2.0),                                  # image
    "P1442": ("grave tomb gravestone", 0.0),           # image of grave
    "P109": ("signature autograph", 0.0),              # signature
    "P2716": ("collage", 0.0),                         # collage image
    "P5775": ("interior building", 0.0),               # image of interior
    "P154": ("logo", 0.0),                             # logo image
    "P996": ("document scan page", 0.5),               # document file on Commons
}
HUMAN = "Q5"


def wikidata_images(http: Http, query: str, languages=("en", "es"), max_entities: int = 3) -> list[dict]:
    ids: list[str] = []
    for lang in languages:
        data = http.json(WIKIDATA_API, {
            "action": "wbsearchentities", "format": "json", "type": "item",
            "search": query, "language": lang, "uselang": lang, "limit": max_entities,
        })
        for hit in data.get("search", []):
            if hit["id"] not in ids:
                ids.append(hit["id"])
        if ids:
            break
    if not ids:
        return []
    data = http.json(WIKIDATA_API, {
        "action": "wbgetentities", "format": "json", "ids": "|".join(ids[:max_entities]),
        "props": "claims|labels|descriptions", "languages": "en",
    })
    files, extra, priors = [], {}, {}
    for rank, qid in enumerate(ids[:max_entities]):
        ent = data.get("entities", {}).get(qid, {})
        claims = ent.get("claims", {})
        is_human = any(c.get("mainsnak", {}).get("datavalue", {}).get("value", {}).get("id") == HUMAN
                       for c in claims.get("P31", []))
        label = ent.get("labels", {}).get("en", {}).get("value", qid)
        desc = ent.get("descriptions", {}).get("en", {}).get("value", "")
        for prop, (text, prior) in WIKIDATA_PROPS.items():
            for claim in claims.get(prop, []):
                value = claim.get("mainsnak", {}).get("datavalue", {}).get("value")
                if not isinstance(value, str):
                    continue
                title = normalize_commons_title(value)
                if title in extra:
                    continue
                hint = text or ("portrait photograph of a person" if is_human else "")
                files.append(title)
                extra[title] = f"wikidata {qid} {label} {desc} {prop} {hint}"
                priors[title] = prior - 0.3 * rank
    out = []
    for c in commons_files(http, files, extra_text=extra):
        title = "File:" + c["title"]
        c["prior"] = priors.get(title, 0.0)
        c["source"] = "wikidata"
        out.append(c)
    return out


# --------------------------------------------------------------------------
# Openverse
# --------------------------------------------------------------------------

def _openverse_license(item: dict) -> str:
    lic = (item.get("license") or "").lower()
    ver = item.get("license_version") or ""
    if lic in ("pdm", "publicdomain"):
        return "Public domain"
    if lic == "cc0":
        return "CC0"
    return f"CC {lic.upper()} {ver}".strip() if lic else ""


def openverse_search(http: Http, query: str, limit: int, page: int) -> list[dict]:
    data = http.json(OPENVERSE_API, {"q": query, "page_size": min(limit, 20), "page": page + 1})
    out = []
    for rank, it in enumerate(data.get("results", [])):
        tags = " ".join(t.get("name", "") for t in it.get("tags") or [])
        out.append({
            "id": f"openverse:{it['id']}",
            "source": "openverse",
            "title": it.get("title") or it["id"],
            "thumb": it.get("thumbnail") or it.get("url"),
            "page_url": it.get("foreign_landing_url") or "",
            "author": it.get("creator") or "",
            "license": _openverse_license(it),
            "width": it.get("width"), "height": it.get("height"),
            "text": f"{it.get('title', '')} | {tags} | {it.get('provider', '')}",
            "prior": 0.1 - 0.01 * rank,
            "full": {"url": it.get("url")},
        })
    return out


# --------------------------------------------------------------------------
# Pixabay (needs a free API key)
# --------------------------------------------------------------------------

def pixabay_search(http: Http, query: str, limit: int, page: int, key: str) -> list[dict]:
    data = http.json(PIXABAY_API, {"key": key, "q": query, "per_page": max(3, min(limit, 200)),
                                   "page": page + 1, "safesearch": "true"})
    out = []
    for rank, it in enumerate(data.get("hits", [])):
        out.append({
            "id": f"pixabay:{it['id']}",
            "source": "pixabay",
            "title": it.get("tags", "") or str(it["id"]),
            "thumb": it.get("webformatURL") or it.get("previewURL"),
            "page_url": it.get("pageURL", ""),
            "author": it.get("user", ""),
            "license": "Pixabay Content License",
            "width": it.get("imageWidth"), "height": it.get("imageHeight"),
            "text": it.get("tags", ""),
            "prior": 0.0 - 0.01 * rank,
            "full": {"url": it.get("largeImageURL") or it.get("webformatURL")},
        })
    return out
