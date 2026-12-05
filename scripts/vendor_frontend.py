"""Fetch pinned frontend assets. Run from the repository root; no npm build needed."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1] / "app/static/vendor"
CDN = "https://cdn.jsdelivr.net/npm/"
ASSETS = {
    "htmx4.min.js": "htmx.org@4.0.2/dist/htmx.min.js",
    "quill.js": "quill@2.0.3/dist/quill.js",
    "quill.snow.css": "quill@2.0.3/dist/quill.snow.css",
    "highlight.min.js": "@highlightjs/cdn-assets@11.11.1/highlight.min.js",
    "highlight.css": "@highlightjs/cdn-assets@11.11.1/styles/github.min.css",
    "katex.min.js": "katex@0.16.22/dist/katex.min.js",
    "katex.min.css": "katex@0.16.22/dist/katex.min.css",
    "HTMX-LICENSE": "htmx.org@4.0.2/LICENSE",
    "QUILL-LICENSE": "quill@2.0.3/LICENSE",
    "HIGHLIGHT-LICENSE": "@highlightjs/cdn-assets@11.11.1/LICENSE",
    "KATEX-LICENSE": "katex@0.16.22/LICENSE",
}
HTMX_SRI = "6NzMyCdh08UZ4b4M17SJJKQLdDijx4z2IqqKLKD0Q/PzCFQLpFuk3konY0WgqbTy"


def download(item: tuple[str, str]) -> tuple[str, dict]:
    name, package_path = item
    url = CDN + package_path
    with urlopen(url, timeout=60) as response:
        data = response.read(8_000_000)
    if name == "htmx4.min.js":
        actual = base64.b64encode(hashlib.sha384(data).digest()).decode()
        if actual != HTMX_SRI:
            raise RuntimeError(
                "HTMX download does not match the official 4.0.2 integrity hash"
            )
    path = ROOT / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return name, {
        "url": url,
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
    }


def main() -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    manifest = dict(download(item) for item in ASSETS.items())
    css = (ROOT / "katex.min.css").read_text()
    fonts = sorted(set(re.findall(r"fonts/[\w.-]+\.(?:woff2?|ttf)", css)))
    with ThreadPoolExecutor(max_workers=6) as pool:
        manifest.update(
            pool.map(download, ((font, "katex@0.16.22/dist/" + font) for font in fonts))
        )
    (ROOT / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    )
    print(
        f"Vendored {len(manifest)} pinned assets with SHA-256 manifest; HTMX SRI verified."
    )


if __name__ == "__main__":
    main()
