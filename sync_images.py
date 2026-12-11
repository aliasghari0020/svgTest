#!/usr/bin/env python3
"""
Sync product images from a git folder to Shopify.

File naming:
    <SKU>-V.jpg   <SKU>-G-01.jpg   <SKU>-G-02.jpg ...
    Folders are optional: images/<SKU>-V.jpg and images/<Category>/<...>/<Brand>/<SKU>-V.jpg both work.

SKU in the filename:
    Characters that cannot be in a filename are written like this:
        "/" -> "-"        e.g. NTH-104W/A      -> NTH-104W-A-V.jpg
        spaces, quotes -> removed   e.g. MR16 3W-5K -> MR163W-5K-V.jpg
    All variants of the store are downloaded once (bulk operation) and their SKUs are converted the
    same way, so NTH-104W-A-V.jpg finds the variant whose SKU is NTH-104W/A.
    If two different SKUs become identical after this conversion, the image is reported as
    "ambiguous" and not uploaded; put the exact SKU in sku_overrides.csv (filename,sku) to resolve it.

Brand:
    If the folder that contains the image is named like a vendor of the store (ELCO_Lighting ->
    "ELCO Lighting"), the vendor must match too. Any other folder name is ignored.

Variant image or gallery image (default --kind auto; the -V / -G in the name is only a hint):
    Every image is added to the product gallery. The script decides from the store itself whether it
    also becomes the image of the variant (shown when the customer picks that colour/size):
      - product with one variant           -> as the filename says (no visible difference on the site)
      - product with several variants:
          picture used for only this variant -> variant image (even if the file is named -G-..)
          same picture on several variants   -> gallery only (a general picture: drawing, scene, ...)
          several pictures for one variant   -> the -V one, else the lowest -G number, is the variant
                                                image; the others go to the gallery
    --kind filename restores the old behaviour (-V = variant image, -G = gallery only).
    -G-NN puts the picture at position NN of the product gallery (G-01 = first picture). A picture
    that ends up as a variant image keeps the position from its -G name; a -V file is added at the end.
    Pictures uploaded by an older version of this script are moved to their position on the next run.

Replaced pictures (--remove-replaced):
    When a variant gets a new image, its previous image is taken off the product (unless another
    variant still uses it or this script uploaded it). It is only detached: the file stays in
    Shopify admin > Content > Files, so it can be put back. The report lists every removed picture.

Run log: everything printed is also saved as reports/run_log.html (colour per line, filter, search).

Links for checking (reports/site_links.csv and .html, and the GitHub run summary):
    one row per product that got pictures, with the shop link (opens the variant), the admin link,
    what was added and what was removed. Shop base URL: SHOPIFY_STOREFRONT_URL, default the
    myshopify domain (it redirects to the real domain).

Taking pictures off the site (state/remove_list.txt):
    One image path per line (images/<Brand>/<file>), e.g. the list downloaded from the scene review
    page. On every run with --apply, each listed picture this script put on the site is taken off its
    product (detached: it stays in Content > Files). If it had replaced a variant's old picture, the old
    picture is put back on the product and the variant. Listed images that are not uploaded yet are
    never uploaded. Done items are marked "taken_down" in the state file, so the list can stay.

Lost state file:
    Before uploading, the script looks at the product's pictures. A picture whose file name is the
    image's name (Shopify may add _<id> to it) was put there by an earlier run whose state was not
    saved: it is recorded, not uploaded again ("found_on_product").

Same picture for several SKUs:
    Colour/size variants often share one photo. A file with the same content for the same product is
    uploaded once; the other variants reuse that Shopify file (no duplicate images on the product).

Default is a DRY RUN: nothing is written to Shopify, only a report is produced.
Pass --apply to actually upload. --limit N uploads at most N new images per run, and
--max-minutes stops cleanly before the CI time limit so the state file can be committed.

Env:
    SHOPIFY_STORE          e.g. lumera-electric.myshopify.com
    Auth, either:
      SHOPIFY_CLIENT_ID + SHOPIFY_CLIENT_SECRET   app created in the Shopify Dev Dashboard
                                                  (token fetched with the client credentials grant,
                                                  valid ~24h, refreshed automatically)
      SHOPIFY_ADMIN_TOKEN                         shpat_ token of an old admin-created custom app
    App scopes: read_products, write_products, read_files, write_files
    SHOPIFY_API_VERSION    optional, default 2026-10
    SHOPIFY_STOREFRONT_URL optional, e.g. https://lumeraelectric.com (for the links report)
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import mimetypes
import os
import html
import re
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import requests

API_VERSION = os.environ.get("SHOPIFY_API_VERSION", "2026-10")
IMAGE_RE = re.compile(r"^(?P<sku>.+?)-(?P<kind>V|G-(?P<pos>\d+))\.(?P<ext>jpe?g|png|webp)$", re.I)


# --------------------------------------------------------------------------- helpers

def norm(s: str) -> str:
    """Normalise a vendor / folder name for comparison (also used for state-file keys)."""
    return re.sub(r"[\s_]+", "", (s or "")).upper()


def norm_sku(s: str) -> str:
    """Normalise a SKU the same way filenames are written: / -> -, spaces and quotes removed."""
    s = (s or "").strip().lstrip("'")
    s = s.replace("/", "-").replace("\\", "-")
    s = re.sub(r"[\s\"\u2033\u201c\u201d]+", "", s)
    return s.upper()


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class ImageFile:
    path: Path
    sku: str
    brand: str
    kind: str              # "V" or "G"; with --kind auto this is the decided kind, see decide_kinds()
    position: int          # gallery position, 0 for V
    sha: str
    folder: str = ""          # name of the folder that holds the image (may be a brand)
    # filled by matching
    real_sku: str | None = None
    vendor: str | None = None
    product_id: str | None = None
    product_title: str | None = None
    product_handle: str | None = None
    variant_id: str | None = None
    variant_title: str | None = None
    named_kind: str = ""      # kind as written in the filename
    kind_reason: str = ""
    removed: list = field(default_factory=list)   # [(media_id, url)] taken off the product
    status: str = "pending"
    note: str = ""
    file_id: str | None = None
    extra: dict = field(default_factory=dict)


# --------------------------------------------------------------------------- Shopify client

class Shopify:
    def __init__(self, store: str, token: str | None = None, client_id: str | None = None,
                 client_secret: str | None = None, url: str | None = None, token_url: str | None = None):
        self.url = url or f"https://{store}/admin/api/{API_VERSION}/graphql.json"
        self.token_url = token_url or f"https://{store}/admin/oauth/access_token"
        self.client_id, self.client_secret = client_id, client_secret
        self.s = requests.Session()
        self.s.headers.update({"Content-Type": "application/json"})
        self._set_token(token or self._fetch_token())

    def _set_token(self, token: str) -> None:
        self.s.headers["X-Shopify-Access-Token"] = token

    def _fetch_token(self) -> str:
        """Client credentials grant (Dev Dashboard apps). Tokens last ~24h."""
        if not (self.client_id and self.client_secret):
            raise RuntimeError("No SHOPIFY_ADMIN_TOKEN and no SHOPIFY_CLIENT_ID/SHOPIFY_CLIENT_SECRET")
        r = requests.post(self.token_url, data={
            "grant_type": "client_credentials",
            "client_id": self.client_id, "client_secret": self.client_secret,
        }, timeout=60)
        if r.status_code != 200:
            raise RuntimeError(f"token request failed: {r.status_code} {self._oauth_error(r.text)}")
        body = r.json()
        print(f"access token obtained (scopes: {body.get('scope')}, expires in {body.get('expires_in')}s)")
        return body["access_token"]

    @staticmethod
    def _oauth_error(text: str) -> str:
        """Shopify returns an HTML page on OAuth errors; pull out the readable message."""
        found = [re.sub(r"\s+", " ", m).strip() for m in re.findall(r"Oauth error [^<]+", text)]
        if found:
            return max(found, key=len)   # the <title> is short; the body has the full message
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()[:300]

    def gql(self, query: str, variables: dict | None = None, retries: int = 6) -> dict:
        refreshed = False
        for attempt in range(retries):
            r = self.s.post(self.url, json={"query": query, "variables": variables or {}}, timeout=60)
            if r.status_code == 401 and self.client_id and not refreshed:
                self._set_token(self._fetch_token())   # token expired -> get a new one
                refreshed = True
                continue
            if r.status_code == 401:
                raise RuntimeError("401 Unauthorized: the access token is not valid for this store "
                                   "(check SHOPIFY_STORE matches the shop the token was issued for)")
            if r.status_code in (429, 502, 503, 504):
                time.sleep(2 ** attempt)
                continue
            r.raise_for_status()
            body = r.json()
            errs = body.get("errors") or []
            if any((e.get("extensions") or {}).get("code") == "THROTTLED" for e in errs):
                time.sleep(2 ** attempt)
                continue
            if errs:
                raise RuntimeError(f"GraphQL errors: {json.dumps(errs, ensure_ascii=False)}")
            # be polite with the cost-based rate limit
            ts = ((body.get("extensions") or {}).get("cost") or {}).get("throttleStatus") or {}
            if ts and ts.get("currentlyAvailable", 1000) < 200:
                time.sleep(2)
            return body["data"]
        raise RuntimeError("Shopify API: too many retries")

    # ---- reads
    BULK_QUERY = """
    {
      productVariants {
        edges {
          node {
            id sku title
            product { id title handle vendor status }
            media { edges { node { id preview { image { url } } } } }
          }
        }
      }
    }"""

    def fetch_all_variants(self, timeout: int = 1800) -> list[dict]:
        """Download every variant of the store with one bulk operation (fast for 100k+ variants)."""
        q = """
        mutation($q: String!) {
          bulkOperationRunQuery(query: $q) { bulkOperation { id status } userErrors { field message } }
        }"""
        data = self.gql(q, {"q": self.BULK_QUERY})["bulkOperationRunQuery"]
        if data["userErrors"]:
            raise RuntimeError(f"bulkOperationRunQuery: {data['userErrors']}")
        op_id = data["bulkOperation"]["id"]
        poll = """query($id: ID!) { node(id: $id) { ... on BulkOperation {
                    status errorCode objectCount url partialDataUrl } } }"""
        start, delay = time.time(), 1
        while True:
            op = self.gql(poll, {"id": op_id})["node"]
            if op["status"] == "COMPLETED":
                break
            if op["status"] in ("FAILED", "CANCELED", "EXPIRED"):
                raise RuntimeError(f"bulk operation {op['status']}: {op.get('errorCode')}")
            if time.time() - start > timeout:
                raise RuntimeError("bulk operation timed out")
            time.sleep(delay)
            delay = min(delay * 2, 10)
        variants, media = {}, defaultdict(list)
        if op.get("url"):
            r = requests.get(op["url"], timeout=600)
            r.raise_for_status()
            for line in r.text.splitlines():
                if not line.strip():
                    continue
                obj = json.loads(line)
                if "__parentId" in obj:          # a media line belonging to a variant
                    url = (((obj.get("preview") or {}).get("image")) or {}).get("url") or ""
                    media[obj["__parentId"]].append({"id": obj["id"], "url": url})
                elif "sku" in obj:
                    variants[obj["id"]] = obj
        for vid, v in variants.items():
            v["media"] = media.get(vid, [])
            v["has_media"] = bool(v["media"])
        print(f"downloaded {len(variants)} variants from Shopify ({op.get('objectCount')} objects)")
        return list(variants.values())

    # ---- writes
    def staged_upload(self, path: Path) -> str:
        mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
        q = """
        mutation($input: [StagedUploadInput!]!) {
          stagedUploadsCreate(input: $input) {
            stagedTargets { url resourceUrl parameters { name value } }
            userErrors { field message }
          }
        }"""
        data = self.gql(q, {"input": [{
            "resource": "IMAGE", "filename": path.name, "mimeType": mime,
            "httpMethod": "POST", "fileSize": str(path.stat().st_size),
        }]})["stagedUploadsCreate"]
        if data["userErrors"]:
            raise RuntimeError(f"stagedUploadsCreate: {data['userErrors']}")
        t = data["stagedTargets"][0]
        form = {p["name"]: p["value"] for p in t["parameters"]}
        with path.open("rb") as f:
            r = requests.post(t["url"], data=form, files={"file": (path.name, f, mime)}, timeout=300)
        if r.status_code not in (200, 201, 204):
            raise RuntimeError(f"staged upload POST failed: {r.status_code} {r.text[:300]}")
        return t["resourceUrl"]

    def file_create(self, resource_url: str, alt: str, filename: str) -> str:
        q = """
        mutation($files: [FileCreateInput!]!) {
          fileCreate(files: $files) {
            files { id fileStatus }
            userErrors { field message code }
          }
        }"""
        data = self.gql(q, {"files": [{
            "originalSource": resource_url, "contentType": "IMAGE", "alt": alt, "filename": filename,
        }]})["fileCreate"]
        if data["userErrors"]:
            raise RuntimeError(f"fileCreate: {data['userErrors']}")
        return data["files"][0]["id"]

    def wait_ready(self, file_id: str, timeout: int = 180) -> None:
        q = """query($id: ID!) { node(id: $id) { ... on MediaImage { fileStatus fileErrors { message } } } }"""
        start = time.time()
        while time.time() - start < timeout:
            node = self.gql(q, {"id": file_id})["node"] or {}
            st = node.get("fileStatus")
            if st == "READY":
                return
            if st == "FAILED":
                raise RuntimeError(f"file processing failed: {node.get('fileErrors')}")
            time.sleep(2)
        raise RuntimeError("timed out waiting for file to become READY")

    def attach_to_product(self, file_id: str, product_id: str) -> None:
        q = """
        mutation($files: [FileUpdateInput!]!) {
          fileUpdate(files: $files) { files { id } userErrors { field message code } }
        }"""
        data = self.gql(q, {"files": [{"id": file_id, "referencesToAdd": [product_id]}]})["fileUpdate"]
        if data["userErrors"]:
            raise RuntimeError(f"fileUpdate: {data['userErrors']}")

    def product_media_names(self, product_id: str) -> dict[str, str]:
        """file name (as in the CDN URL, lower case) -> media id, for every picture on the product."""
        q = """query($id: ID!) { product(id: $id) { media(first: 250) { nodes {
                 id ... on MediaImage { image { url } } } } } }"""
        nodes = (((self.gql(q, {"id": product_id}).get("product") or {}).get("media") or {}).get("nodes")) or []
        out = {}
        for n in nodes:
            url = ((n.get("image") or {}).get("url") or "").split("?", 1)[0]
            if url:
                out[url.rsplit("/", 1)[-1].lower()] = n["id"]
        return out

    def move_media(self, product_id: str, media_id: str, position: int) -> int:
        """Move a picture to gallery position `position` (1 = first). Returns the position used."""
        q = """query($id: ID!) { product(id: $id) { mediaCount { count } } }"""
        count = ((self.gql(q, {"id": product_id}).get("product") or {}).get("mediaCount") or {}).get("count") or 1
        pos = max(1, min(position, count))
        q = """
        mutation($id: ID!, $moves: [MoveInput!]!) {
          productReorderMedia(id: $id, moves: $moves) { job { id } mediaUserErrors { field message } }
        }"""
        data = self.gql(q, {"id": product_id, "moves": [{"id": media_id, "newPosition": str(pos - 1)}]})
        errs = data["productReorderMedia"]["mediaUserErrors"]
        if errs:
            raise RuntimeError(f"productReorderMedia: {errs}")
        return pos

    def detach_from_product(self, file_id: str, product_id: str) -> None:
        """Take a picture off a product. The file itself stays in Content > Files."""
        q = """
        mutation($files: [FileUpdateInput!]!) {
          fileUpdate(files: $files) { files { id } userErrors { field message code } }
        }"""
        data = self.gql(q, {"files": [{"id": file_id, "referencesToRemove": [product_id]}]})["fileUpdate"]
        if data["userErrors"]:
            raise RuntimeError(f"fileUpdate (remove): {data['userErrors']}")

    def set_variant_media(self, product_id: str, variant_id: str, media_id: str) -> None:
        q = """
        mutation($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
          productVariantsBulkUpdate(productId: $productId, variants: $variants) {
            productVariants { id }
            userErrors { field message }
          }
        }"""
        data = self.gql(q, {"productId": product_id,
                            "variants": [{"id": variant_id, "mediaId": media_id}]})["productVariantsBulkUpdate"]
        if data["userErrors"]:
            raise RuntimeError(f"productVariantsBulkUpdate: {data['userErrors']}")


# --------------------------------------------------------------------------- pipeline

def scan(root: Path) -> list[ImageFile]:
    out = []
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        m = IMAGE_RE.match(p.name)
        if not m:
            continue
        kind = "V" if m["kind"].upper() == "V" else "G"
        out.append(ImageFile(
            path=p, sku=m["sku"], brand="", kind=kind, named_kind=kind,
            position=int(m["pos"]) if m["pos"] else 0, sha=sha256(p),
            folder=p.parent.name if p.parent != root else "",
        ))
    return out


class Catalog:
    """All store variants, indexed by normalised SKU."""

    def __init__(self, variants: list[dict], overrides: dict[str, str]):
        self.by_sku: dict[str, list[dict]] = {}
        self.vendors: dict[str, str] = {}
        self.by_product: dict[str, list[dict]] = defaultdict(list)
        for v in variants:
            self.by_product[v["product"]["id"]].append(v)
            if not v.get("sku"):
                continue
            self.by_sku.setdefault(norm_sku(v["sku"]), []).append(v)
            self.vendors[norm(v["product"]["vendor"])] = v["product"]["vendor"]
        self.overrides = overrides


def load_overrides(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    with path.open(encoding="utf-8-sig") as f:
        return {row["filename"].strip(): row["sku"].strip() for row in csv.DictReader(f) if row.get("filename")}


def match(cat: Catalog, img: ImageFile) -> None:
    wanted = cat.overrides.get(img.path.name)
    key = norm_sku(wanted) if wanted else norm_sku(img.sku)
    candidates = cat.by_sku.get(key, [])
    if wanted:
        candidates = [v for v in candidates if v["sku"].strip() == wanted] or candidates
    # a folder named like a store vendor is a brand folder; any other folder is ignored
    img.brand = cat.vendors.get(norm(img.folder), "")
    if not candidates:
        img.status, img.note = "no_match", f"SKU not found in Shopify (looked for {key})"
        return
    if img.brand:
        same_vendor = [v for v in candidates if norm(v["product"]["vendor"]) == norm(img.brand)]
        if not same_vendor:
            img.status = "vendor_mismatch"
            img.note = (f"folder says {img.brand}, but SKU belongs to: "
                        + ", ".join(sorted({v['product']['vendor'] for v in candidates})))
            return
        candidates = same_vendor
    # Duplicate SKUs usually come from old copies of a product: ignore ARCHIVED ones,
    # and if exactly one ACTIVE product is left, that is the one to use.
    live = [v for v in candidates if v["product"]["status"] != "ARCHIVED"] or candidates
    active = [v for v in live if v["product"]["status"] == "ACTIVE"]
    if len(live) > 1 and len(active) == 1:
        img.extra["skipped_duplicates"] = ", ".join(
            f'{v["product"]["handle"]} ({v["product"]["status"]})' for v in candidates if v is not active[0])
        live = active
    ambiguous = len(live) > 1 if img.kind == "V" else len({v["product"]["id"] for v in live}) > 1
    if ambiguous:
        img.status = "ambiguous"
        img.note = "same SKU on: " + "; ".join(
            f'{v["sku"]} / {v["product"]["vendor"]} / {v["product"]["handle"]} ({v["product"]["status"]})'
            for v in live)
        return
    v = live[0]
    img.real_sku, img.vendor = v["sku"], v["product"]["vendor"]
    img.product_id, img.product_title = v["product"]["id"], v["product"]["title"]
    img.product_handle = v["product"]["handle"]
    img.variant_id, img.variant_title = v["id"], v["title"]
    img.extra["variant_has_media"] = v.get("has_media", False)
    img.extra["product_status"] = v["product"]["status"]
    img.status = "matched"


def decide_kinds(cat: Catalog, images: list[ImageFile]) -> None:
    """--kind auto: decide from the store whether each picture becomes a variant image (see top of file)."""
    ok = [i for i in images if i.status == "matched"]
    variants_with = defaultdict(set)            # (product, picture) -> variants it is named for
    for i in ok:
        variants_with[(i.product_id, i.sha)].add(i.variant_id)
    per_variant = defaultdict(list)
    for i in ok:
        n = len(cat.by_product.get(i.product_id, [])) or 1
        if n == 1:
            i.kind_reason = "product has one variant: as named"
        elif len(variants_with[(i.product_id, i.sha)]) > 1:
            i.kind = "G"
            i.kind_reason = (f"same picture on {len(variants_with[(i.product_id, i.sha)])} variants "
                             "of this product: gallery only")
        else:
            per_variant[i.variant_id].append(i)
    for lst in per_variant.values():
        lst.sort(key=lambda i: (i.named_kind != "V", i.position, i.path.name))
        lst[0].kind = "V"
        lst[0].kind_reason = "picture only for this variant: variant image"
        for other in lst[1:]:
            other.kind = "G"
            other.kind_reason = f"{lst[0].path.name} is this variant's image: gallery only"


def num_id(gid: str | None) -> str:
    return (gid or "").rsplit("/", 1)[-1]


def write_links(images: list[ImageFile], store: str, out_dir: Path, applied: bool) -> int:
    """One row per product that got (or, in a dry run, would get) pictures, with links to check it."""
    base = (os.environ.get("SHOPIFY_STOREFRONT_URL") or f"https://{store}").rstrip("/")
    done = {"uploaded", "reused", "found_on_product"} if applied else {"would_upload", "would_reuse"}
    prods: dict[str, dict] = {}
    for i in images:
        if i.status not in done:
            continue
        p = prods.setdefault(i.product_id, {"handle": i.product_handle, "title": i.product_title,
                                            "vendor": i.vendor, "status": i.extra.get("product_status", ""),
                                            "variant": None, "variants": [], "gallery": [], "removed": []})
        if i.kind == "V":
            p["variants"].append(f"{i.variant_title} <- {i.path.name}")
            p["variant"] = p["variant"] or i.variant_id
        else:
            p["gallery"].append(i.path.name)
        p["removed"] += [u or mid for mid, u in i.removed]
    rows = []
    for pid, p in prods.items():
        shop = f"{base}/products/{p['handle']}" + (f"?variant={num_id(p['variant'])}" if p["variant"] else "")
        rows.append({"product": p["title"], "vendor": p["vendor"], "status": p["status"], "shop_url": shop,
                     "admin_url": f"https://{store}/admin/products/{num_id(pid)}",
                     "variant_images": " | ".join(p["variants"]), "gallery_images": " | ".join(p["gallery"]),
                     "removed_old_images": " | ".join(p["removed"])})
    rows.sort(key=lambda r: (r["vendor"] or "", r["product"] or ""))
    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "site_links.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]) if rows else ["product"])
        w.writeheader()
        w.writerows(rows)
    e = html.escape
    trs = "".join(
        f"<tr><td>{n}</td><td>{e(r['product'] or '')}<br><small>{e(r['vendor'] or '')}"
        f"{' · ' + e(r['status']) if r['status'] != 'ACTIVE' else ''}</small></td>"
        f"<td><a href='{e(r['shop_url'])}' target=_blank>shop</a> · "
        f"<a href='{e(r['admin_url'])}' target=_blank>admin</a></td>"
        f"<td>{e(r['variant_images']).replace(' | ', '<br>')}</td>"
        f"<td>{e(r['gallery_images']).replace(' | ', '<br>')}</td>"
        f"<td>{len(r['removed_old_images'].split(' | ')) if r['removed_old_images'] else ''}</td></tr>"
        for n, r in enumerate(rows, 1))
    title = "Pictures put on the site" if applied else "DRY RUN: pictures that would go on the site"
    (out_dir / "site_links.html").write_text(
        f"<!doctype html><meta charset=utf-8><title>{title}</title><style>body{{font:14px system-ui;margin:24px}}"
        "table{border-collapse:collapse;width:100%}td,th{border:1px solid #ddd;padding:6px;vertical-align:top;"
        "text-align:left}th{background:#f4f4f4;position:sticky;top:0}small{color:#777}"
        "tr:target,tr:hover{background:#fffbe6}</style>"
        f"<h2>{title}: {len(rows)} products</h2><table><tr><th>#</th><th>Product</th><th>Check</th>"
        f"<th>Variant image</th><th>Added to gallery</th><th>Old pictures removed</th></tr>{trs}</table>",
        encoding="utf-8")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        lines = [f"### {title}: {len(rows)} products", "",
                 "Full list with admin links: artifact **sync-report** > `site_links.html`", "",
                 "| # | Product | Variant image | Gallery | Removed |", "|---|---|---|---|---|"]
        for n, r in enumerate(rows[:400], 1):
            cell = lambda s: (s or "").replace("|", "/").replace(" / ", "<br>")
            lines.append(f"| {n} | [{cell(r['product'])}]({r['shop_url']}) | {cell(r['variant_images'])} | "
                         f"{cell(r['gallery_images'])} | {len(r['removed_old_images'].split(' | ')) if r['removed_old_images'] else ''} |")
        if len(rows) > 400:
            lines.append(f"\n... and {len(rows) - 400} more in site_links.html")
        with open(summary, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    return len(rows)


def alt_text(img: ImageFile) -> str:
    if img.kind == "V" and img.variant_title and img.variant_title != "Default Title":
        return f"{img.product_title} - {img.variant_title}"
    return img.product_title or img.sku


class _Tee:
    """Copy everything printed into a list, for the HTML log."""
    def __init__(self, stream):
        self.stream, self.buf = stream, []

    def write(self, s):
        self.stream.write(s)
        self.buf.append(s)
        return len(s)

    def flush(self):
        self.stream.flush()


LOG_KINDS = [  # (first character, class, label)
    ("+", "up", "uploaded"), ("=", "same", "reused / found"), (">", "move", "moved"),
    ("~", "would", "would upload (dry run)"), ("-", "skip", "skipped"), ("!", "warn", "not matched"),
    ("x", "err", "error"),
]


def write_log_html(text: str, path: Path, started: float, code: int | None) -> None:
    e = html.escape
    rows, counts, in_tb = [], defaultdict(int), False
    for line in text.splitlines():
        t = line.strip()
        in_tb = in_tb or t.startswith("Traceback")
        cls = next((c for ch, c, _ in LOG_KINDS if t.startswith(ch + " ")), "info")
        if in_tb:
            cls = "err"
        elif t.startswith("NOTE"):
            cls = "warn"
        counts[cls] += 1
        rows.append(f"<div class='l {cls}'>{e(line) or '&nbsp;'}</div>")
    status = "finished" if code == 0 else ("finished with errors" if code else "stopped by an exception")
    buttons = "".join(f"<button data-c='{c}'>{e(label)} <b>{counts[c]}</b></button>"
                      for _, c, label in LOG_KINDS if counts[c])
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(started))
    mins = (time.time() - started) / 60
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"""<!doctype html><meta charset=utf-8><title>Image sync log {when}</title>
<style>body{{font:13px ui-monospace,Menlo,monospace;margin:20px;background:#fafafa}}
h2{{font-family:system-ui}} .bar{{position:sticky;top:0;background:#fafafa;padding:8px 0;display:flex;gap:6px;flex-wrap:wrap}}
button{{border:1px solid #ccc;background:#fff;border-radius:6px;padding:4px 8px;cursor:pointer}}
button.on{{background:#222;color:#fff}} input{{padding:5px 8px;border:1px solid #ccc;border-radius:6px;min-width:260px}}
.l{{white-space:pre-wrap;padding:1px 6px;border-left:3px solid transparent}}
.up{{border-color:#2a9d4b;color:#1d6b34}} .same{{border-color:#888;color:#555}} .move{{border-color:#3a6ee8;color:#2a52b0}}
.would{{border-color:#c98a00;color:#7a5600}} .skip{{color:#888}} .warn{{border-color:#d9822b;background:#fff4e5}}
.err{{border-color:#d33;background:#ffecec;color:#a00}} .hide{{display:none}}</style>
<h2>Image sync log · {when} · {mins:.1f} min · {status}</h2>
<div class=bar><button data-c='' class=on>all</button>{buttons}<input id=q placeholder='search file / SKU / product'></div>
<div id=log>{''.join(rows)}</div>
<script>
let cls='';const q=document.getElementById('q'),L=[...document.querySelectorAll('.l')];
function f(){{const s=q.value.toLowerCase();L.forEach(d=>d.classList.toggle('hide',
 (cls&&!d.classList.contains(cls))||(s&&!d.textContent.toLowerCase().includes(s))))}}
document.querySelectorAll('button').forEach(b=>b.onclick=()=>{{cls=b.dataset.c;
 document.querySelectorAll('button').forEach(x=>x.classList.toggle('on',x===b));f()}});q.oninput=f;
</script>""", encoding="utf-8")


def main() -> int:
    """Run the sync and always save the printed output as reports/run_log.html."""
    import traceback
    started, code = time.time(), None
    tee = _Tee(sys.stdout)
    sys.stdout = tee
    try:
        code = _main()
        return code
    except SystemExit as ex:
        code = ex.code if isinstance(ex.code, int) else 1
        raise
    except BaseException:
        tee.buf.append(traceback.format_exc())     # Python prints it to the console itself
        raise
    finally:
        sys.stdout = tee.stream
        try:
            write_log_html("".join(tee.buf), Path("reports/run_log.html"), started, code)
            print("log: reports/run_log.html")
        except Exception as ex:  # the log must never break the sync
            print(f"could not write run_log.html: {ex}")


def _main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--images", default="images", help="root folder of images")
    ap.add_argument("--state", default="state/uploaded.json", help="idempotency state file (commit it)")
    ap.add_argument("--remove-list", default="state/remove_list.txt",
                    help="images to take off the site / never upload (one path per line)")
    ap.add_argument("--report", default="reports/sync_report.csv")
    ap.add_argument("--overrides", default="sku_overrides.csv",
                    help="optional CSV with columns filename,sku for filenames that cannot be matched automatically")
    ap.add_argument("--apply", action="store_true", help="really write to Shopify (default: dry run)")
    ap.add_argument("--limit", type=int, default=0,
                    help="upload at most N new images this run (already uploaded ones do not count)")
    ap.add_argument("--max-minutes", type=float, default=0,
                    help="stop starting new uploads after this many minutes (0 = no limit)")
    ap.add_argument("--kind", choices=["auto", "filename"], default="auto",
                    help="auto: decide variant image / gallery from the store (default); filename: trust -V / -G")
    ap.add_argument("--remove-replaced", action="store_true",
                    help="take a variant's previous picture off the product when it gets a new one "
                         "(detached only; the file stays in Content > Files)")
    ap.add_argument("--skip-variants-with-media", action="store_true",
                    help="do not overwrite a variant that already has an image")
    args = ap.parse_args()

    env = {k: v.strip() for k, v in os.environ.items() if k.startswith("SHOPIFY_")}
    store = env.get("SHOPIFY_STORE")
    token = env.get("SHOPIFY_ADMIN_TOKEN") or None
    cid, csec = env.get("SHOPIFY_CLIENT_ID") or None, env.get("SHOPIFY_CLIENT_SECRET") or None
    print(f"store={store} client_id={'set' if cid else 'MISSING'} ({len(cid or '')} chars) "
          f"client_secret={'set' if csec else 'MISSING'} ({len(csec or '')} chars, "
          f"starts with {(csec or '')[:6]!r}) admin_token={'set' if token else 'not set'}")
    if not store or not (token or (cid and csec)):
        print("Set SHOPIFY_STORE and either SHOPIFY_CLIENT_ID + SHOPIFY_CLIENT_SECRET "
              "or SHOPIFY_ADMIN_TOKEN", file=sys.stderr)
        return 2
    store = store.replace("https://", "").replace("http://", "").strip("/")
    if token:
        cid = csec = None   # a fixed admin token is used as-is; never fall back to client credentials
    print(f"store host starts with {store[:6]!r}")
    shop = Shopify(store, token=token, client_id=cid, client_secret=csec,
                   url=env.get("SHOPIFY_GRAPHQL_URL"), token_url=env.get("SHOPIFY_TOKEN_URL"))

    state_path = Path(args.state)
    state = json.loads(state_path.read_text()) if state_path.exists() else {}

    started = time.time()
    images = scan(Path(args.images))
    rl = Path(args.remove_list)
    blocked = {ln.strip().lstrip("./") for ln in rl.read_text(encoding="utf-8-sig").splitlines()
               if ln.strip() and not ln.startswith("#")} if rl.exists() else set()
    todo = [i for i in images if f"{i.sha}:{norm(i.sku)}" not in state and i.path.as_posix() not in blocked]
    print(f"{len(images)} images found, {len(images) - len(todo)} already uploaded, {len(todo)} new"
          f" | mode: {'APPLY' if args.apply else 'DRY RUN'}"
          + (f" | limit {args.limit} new" if args.limit else "")
          + (f" | max {args.max_minutes:g} min" if args.max_minutes else ""))
    cat = Catalog(shop.fetch_all_variants() if todo else [], load_overrides(Path(args.overrides)))
    if todo:
        for img in images:          # match everything, so pictures already uploaded count in the decision
            match(cat, img)
        if args.kind == "auto":
            decide_kinds(cat, images)
        changed = sum(1 for i in todo if i.status == "matched" and i.kind != i.named_kind)
        if changed:
            print(f"--kind auto: {changed} new images handled differently from their -V/-G name "
                  "(see kind_reason in the report)")

    # pictures each variant shows now; pictures this script put on the site (never removed)
    var_media = {v["id"]: {m["id"] for m in v.get("media", [])} for vs in cat.by_product.values() for v in vs}
    media_url = {m["id"]: m["url"] for vs in cat.by_product.values() for v in vs for m in v.get("media", [])}
    ours = {v.get("file_id") for v in state.values()}
    media_names: dict[str, dict[str, str]] = {}     # product id -> pictures on it, looked up when needed

    def replace_variant_media(img: ImageFile) -> None:
        """Point the variant at its new picture; with --remove-replaced take the old one off the product."""
        old = var_media.get(img.variant_id, set()) - {img.file_id}
        if args.apply:
            shop.set_variant_media(img.product_id, img.variant_id, img.file_id)
        var_media[img.variant_id] = {img.file_id}
        if not args.remove_replaced:
            return
        others = [v["id"] for v in cat.by_product.get(img.product_id, []) if v["id"] != img.variant_id]
        for mid in sorted(old):
            if mid in ours:
                continue
            if any(mid in var_media.get(o, ()) for o in others):
                continue            # another variant still shows it
            if args.apply:
                try:
                    shop.detach_from_product(mid, img.product_id)
                except Exception as e:
                    img.note = (img.note + "; " if img.note else "") + f"could not remove old picture {mid}: {e}"[:300]
                    continue
            img.removed.append((mid, media_url.get(mid, "")))

    # (sha, product_id) -> Shopify file id, from earlier runs and from this run
    shared: dict[tuple[str, str], str] = {}
    for k, v in state.items():
        if v.get("product_id") and v.get("file_id"):
            shared.setdefault((k.split(":", 1)[0], v["product_id"]), v["file_id"])
    # new pictures of a product in G order (-V first); a picture already on the product is reused
    images.sort(key=lambda i: (f"{i.sha}:{norm(i.sku)}" in state, i.product_id or "",
                               i.position or 999, i.path.as_posix()))
    new_done, stop_reason = 0, ""

    # 1) pictures the team wants off the site
    if blocked:
        by_path = {}
        for k, e in state.items():
            by_path.setdefault(e.get("path"), []).append(k)
        todo_off = [p for p in sorted(blocked) if any(not state[k].get("taken_down") for k in by_path.get(p, []))]
        print(f"remove list: {len(blocked)} images, {len(todo_off)} still on the site")
        for p in todo_off:
            e = next((state[k] for k in by_path[p] if not state[k].get("taken_down")), None)
            name = p.rsplit("/", 1)[-1]
            if e is None:       # same picture as one taken off just before (shared by two SKUs)
                print(f"  - {name}: taken off the site (same picture as the one above)")
                continue
            if not args.apply:
                print(f"  - {name}: would be taken off the site"
                      + ("; the variant gets its old picture back" if e.get("variant_id") and e.get("removed") else ""))
                continue
            try:
                shop.detach_from_product(e["file_id"], e["product_id"])
                back = ""
                if e.get("variant_id") and e.get("removed"):
                    old = e["removed"][0]
                    shop.attach_to_product(old, e["product_id"])
                    shop.set_variant_media(e["product_id"], e["variant_id"], old)
                    back = "; old picture put back on the variant"
                now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                for k, other in state.items():          # same picture on the same product under other SKUs
                    if other.get("file_id") == e["file_id"] and other.get("product_id") == e["product_id"]:
                        other["taken_down"] = now
                print(f"  - {name}: taken off the site{back}")
            except Exception as ex:
                print(f"  x {name}: could not take it off: {ex}"[:400])
            state_path.write_text(json.dumps(state, indent=2, ensure_ascii=False))

    for img in images:
        key = f"{img.sha}:{norm(img.sku)}"
        if img.path.as_posix() in blocked:
            img.status, img.note = "on_remove_list", "in state/remove_list.txt: not on the site"
            continue
        if key in state:
            img.status, img.file_id, img.note = "already_uploaded", state[key]["file_id"], "in state file"
            st = state[key]
            # uploaded by an older version that only appended to the gallery: move it to its -G position once
            if args.apply and img.position and not st.get("position") and st.get("product_id") and st.get("file_id"):
                try:
                    st["position"] = shop.move_media(st["product_id"], st["file_id"], img.position)
                    img.note = f"moved to gallery position {st['position']}"
                    print(f"  > {img.path.name}: moved to gallery position {st['position']}")
                    state_path.write_text(json.dumps(state, indent=2, ensure_ascii=False))
                except Exception as e:
                    img.note = f"could not move to position {img.position}: {e}"[:300]
            continue
        if stop_reason:
            img.status, img.note = "not_started", stop_reason
            continue
        if args.limit and new_done >= args.limit:
            stop_reason = f"limit of {args.limit} new images reached; run again for the rest"
            img.status, img.note = "not_started", stop_reason
            continue
        if args.max_minutes and (time.time() - started) / 60 >= args.max_minutes:
            stop_reason = f"time budget of {args.max_minutes:g} min reached; run again for the rest"
            img.status, img.note = "not_started", stop_reason
            print(f"  ... {stop_reason}")
            continue
        try:
            if img.status != "matched":
                print(f"  ! {img.path.name}: {img.status} ({img.note})")
                continue
            if img.kind == "V" and args.skip_variants_with_media and img.extra.get("variant_has_media"):
                img.status, img.note = "skipped", "variant already has an image"
                print(f"  - {img.path.name}: skipped (variant has image)")
                continue
            dup = img.extra.get("skipped_duplicates")
            if dup:
                img.note = f"ignored duplicate SKU on: {dup}"
            reuse = shared.get((img.sha, img.product_id))
            new_done += 1
            if not args.apply:
                img.status = "would_reuse" if reuse else "would_upload"
                if not reuse:
                    shared[(img.sha, img.product_id)] = f"(dry run {img.path.name})"
                img.file_id = shared[(img.sha, img.product_id)]
                if img.kind == "V":
                    replace_variant_media(img)
                img.file_id = None
                kind = img.kind + (f" (named {img.named_kind})" if img.kind != img.named_kind else "")
                print(f"  {'=' if reuse else '~'} {img.path.name} -> SKU {img.real_sku} -> {img.product_handle} / "
                      f"{img.variant_title} [{kind}]" + ("   (same picture already on this product: no new upload)" if reuse else "")
                      + (f"   (would remove {len(img.removed)} old picture(s))" if img.removed else "")
                      + (f"   (ignored: {dup})" if dup else ""))
                continue

            if not reuse:
                # already on the product from a run whose state file was not saved? then do not upload twice
                names = media_names.get(img.product_id)
                if names is None:
                    names = media_names[img.product_id] = shop.product_media_names(img.product_id)
                stem = img.path.stem.lower()
                hit = next((mid for n, mid in names.items()
                            if n.startswith(stem) and n[len(stem):len(stem) + 1] in (".", "_")), None)
                if hit:
                    img.file_id = hit
                    ours.add(hit)
                    shared[(img.sha, img.product_id)] = hit
                    if img.position:
                        try:
                            img.extra["position"] = shop.move_media(img.product_id, hit, img.position)
                        except Exception as e:
                            img.note = f"could not move to position {img.position}: {e}"[:300]
                    if img.kind == "V":
                        replace_variant_media(img)
                    img.status = "found_on_product"
                    img.note = (img.note + "; " if img.note else "") + "already on the product (earlier run), not uploaded again"
            if img.status == "found_on_product":
                pass
            elif reuse:
                # same picture already on this product: point the variant at it, upload nothing
                img.file_id = reuse
                if img.kind == "V":
                    replace_variant_media(img)
                img.status = "reused"
            else:
                resource = shop.staged_upload(img.path)
                img.file_id = shop.file_create(resource, alt_text(img), img.path.name)
                shop.wait_ready(img.file_id)
                shop.attach_to_product(img.file_id, img.product_id)
                ours.add(img.file_id)
                if img.position:
                    try:
                        img.extra["position"] = shop.move_media(img.product_id, img.file_id, img.position)
                    except Exception as e:
                        img.note = (img.note + "; " if img.note else "") + f"could not move to position {img.position}: {e}"[:300]
                shared[(img.sha, img.product_id)] = img.file_id
                if img.kind == "V":
                    replace_variant_media(img)
                img.status = "uploaded"
            state[key] = {"file_id": img.file_id, "product_id": img.product_id,
                          "variant_id": img.variant_id if img.kind == "V" else None,
                          "path": img.path.as_posix(), "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                          **({"position": img.extra["position"]} if img.extra.get("position") else {}),
                          **({"removed": [m for m, _ in img.removed]} if img.removed else {})}
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(state, indent=2, ensure_ascii=False))   # save after each image
            print(f"  {'+' if img.status == 'uploaded' else '='} {img.path.name} -> SKU {img.real_sku} -> "
                  f"{img.product_handle} [{img.kind}] ({img.file_id}"
                  f"{'' if img.status == 'uploaded' else ', ' + img.status.replace('_', ' ')})"
                  + (f" removed {len(img.removed)} old picture(s)" if img.removed else ""))
        except Exception as e:  # keep going; report the failure
            img.status, img.note = "error", str(e)[:500]
            print(f"  x {img.path.name}: {e}")

    rp = Path(args.report)
    rp.parent.mkdir(parents=True, exist_ok=True)
    with rp.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["path", "brand_folder", "filename_sku", "shopify_sku", "vendor", "named_kind", "kind",
                    "kind_reason", "position", "sha256", "status", "note", "product_handle", "product_id",
                    "variant_title", "variant_id", "file_id", "removed_old_pictures"])
        for i in images:
            w.writerow([i.path.as_posix(), i.brand, i.sku, i.real_sku, i.vendor, i.named_kind, i.kind,
                        i.kind_reason, i.position, i.sha, i.status, i.note, i.product_handle, i.product_id,
                        i.variant_title, i.variant_id, i.file_id, " | ".join(u or m for m, u in i.removed)])
    n_links = write_links(images, store, rp.parent, args.apply)

    counts: dict[str, int] = {}
    for i in images:
        counts[i.status] = counts.get(i.status, 0) + 1
    print("summary:", counts, "| report:", rp, f"| links: {rp.parent / 'site_links.html'} ({n_links} products)")
    if stop_reason:
        print(f"NOTE: {stop_reason}")
    return 1 if counts.get("error") else 0


if __name__ == "__main__":
    sys.exit(main())
