#!/usr/bin/env python3
"""Export Synology Photos albums to local folders.

- One folder per album (e.g. SynoPhoto/Holidays Corsica/IMG_1234.jpg).
- A file present in several albums is duplicated into each album
  (this is what preserves the album notion for a Nextcloud import).
- --dry-run: lists albums and counts files without downloading anything.
- Resumable: files already present (non-empty) are skipped,
  unless --overwrite is given.

Output layout: DEST/<Album name>/<original files>
Ready to be copied into Nextcloud (each subfolder maps to an album).

Known limitations:
- Password-protected (shared) albums are not supported.
- By default only albums are exported; add --with-unfiled to also fetch
  photos outside albums (folder "_Unfiled", without duplicates with
  albums) and --with-shared-space for the shared space ("_Shared space",
  folder tree preserved). Use --dedup so that each photo is downloaded
  only once (priority: albums > _Unfiled > _Shared space).

Examples:
    python3 export_syno_photos.py --dry-run
    python3 export_syno_photos.py
    python3 export_syno_photos.py --http --port 5000
"""

import argparse
import getpass
import json
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_HOST = "nas.example.com"
DEFAULT_DEST = "/Users/votre-nom/Downloads/SynoPhoto"
SESSION = "Foto"
PAGE_SIZE = 500

AUTH_ERROR_CODES = {
    400: "No such account or incorrect password",
    401: "Account disabled",
    402: "Permission denied (check the account's privileges)",
    403: "2FA (OTP) code required",
    404: "2FA (OTP) code rejected",
    405: "Too many attempts, account temporarily locked",
    406: "Password expired",
    407: "Password expired, change required",
    409: "Account temporarily locked, try again later",
}


class SynoError(RuntimeError):
    pass


class SynoClient:
    """Minimal client for the Synology Photos API (DSM 7, via entry.cgi)."""

    def __init__(self, host, port=443, https=True, insecure=False):
        scheme = "https" if https else "http"
        self.base = f"{scheme}://{host}:{port}"
        self.https = https
        if insecure:
            self.ssl_ctx = ssl._create_unverified_context()
        else:
            self.ssl_ctx = ssl.create_default_context()
        self.sid = None
        self.token = None

    def _request(self, params, binary=False, timeout=120):
        headers = {"User-Agent": "syno-photos-export/1.0"}
        if self.sid:
            headers["Cookie"] = f"id={self.sid}"
        if self.token:
            headers["X-Syno-Token"] = self.token
        url = self.base + "/webapi/entry.cgi"
        req = urllib.request.Request(
            url, data=urllib.parse.urlencode(params).encode("utf-8"), headers=headers
        )
        try:
            with urllib.request.urlopen(req, context=self.ssl_ctx, timeout=timeout) as resp:
                return resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as e:
            raise SynoError(f"HTTP error {e.code} on {url}") from e
        except urllib.error.URLError as e:
            raise SynoError(
                f"Cannot connect to {self.base} ({e.reason}). "
                "Check the host and port, and try --http or --insecure if needed."
            ) from e

    def _call(self, api, method, version, extra=None, timeout=120):
        params = {
            "api": api,
            "method": method,
            "version": version,
        }
        if extra:
            params.update(extra)
        raw, _ = self._request(params, timeout=timeout)
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as e:
            raise SynoError(f"Non-JSON response from API {api}.{method}") from e
        if not payload.get("success"):
            err = payload.get("error", {})
            raise SynoError(
                f"API error {api}.{method} "
                f"(code {err.get('code')}): {err.get('message', '')}".strip()
            )
        return payload.get("data") or {}

    # --- Authentication ---------------------------------------------------

    def login(self, account, password):
        extra = {
            "account": account,
            "passwd": password,
            "session": SESSION,
            "format": "cookie",
            "enable_syno_token": "yes",
        }
        otp = None
        for attempt in range(3):
            if otp:
                extra["otp_code"] = otp
            try:
                data = self._call("SYNO.API.Auth", "login", 6, extra)
            except SynoError as e:
                m = re.search(r"code (\d+)", str(e))
                code = int(m.group(1)) if m else None
                if code in (403, 404):
                    otp = input("2FA (OTP) code: ").strip()
                    continue
                raise
            self.sid = data.get("sid")
            self.token = data.get("synotoken")
            if not self.sid:
                raise SynoError("Login succeeded but no SID was returned.")
            return
        raise SynoError("Authentication failed after 3 attempts.")

    def logout(self):
        if not self.sid:
            return
        try:
            self._call("SYNO.API.Auth", "logout", 6, {"session": SESSION})
        except SynoError:
            pass
        finally:
            self.sid = None

    # --- Albums and items ---------------------------------------------------

    def _paged(self, api, version, extra):
        offset = 0
        total = None
        while True:
            params = dict(extra or {})
            params["offset"] = offset
            params["limit"] = PAGE_SIZE
            data = self._call(api, "list", version, params)
            items = data.get("list") or []
            total = data.get("total", total)
            yield from items
            offset += len(items)
            if not items or (total is not None and offset >= total):
                return

    def list_albums(self):
        """Personal albums + shared albums (when the API allows it)."""
        albums = list(self._paged("SYNO.Foto.Browse.Album", 1, {}))
        try:
            shared = list(self._paged("SYNO.Foto.Browse.SharedAlbum", 1, {}))
        except SynoError:
            shared = []
        seen = set()
        result = []
        for a in albums + shared:
            aid = a.get("id")
            if aid in seen:
                continue
            seen.add(aid)
            result.append(a)
        return result

    def list_items(self, album_id):
        return list(
            self._paged(
                "SYNO.Foto.Browse.Item", 1, {"album_id": album_id}
            )
        )

    def list_all_items(self):
        """All items of the personal space (timeline), albums included."""
        return list(self._paged("SYNO.Foto.Browse.Item", 1, {}))

    def list_shared_folders(self, parent_id=0):
        """Subfolders of the shared space (Team Space)."""
        return list(
            self._paged_versioned("SYNO.Foto.Browse.Folder", [1, 2, 3], {"folder_id": parent_id})
        )

    def list_folder_items(self, folder_id):
        """Items of a shared-space folder."""
        return list(
            self._paged("SYNO.Foto.Browse.Item", 1, {"folder_id": folder_id})
        )

    def _call_versioned(self, api, method, versions, extra):
        """Calls an API trying several versions (102/103/104 = unknown API/method/version)."""
        last = None
        for v in versions:
            try:
                return self._call(api, method, v, extra)
            except SynoError as e:
                msg = str(e)
                if any(f"code {c}" in msg for c in (102, 103, 104)):
                    last = e
                    continue
                raise
        raise last

    def _paged_versioned(self, api, versions, extra):
        offset = 0
        total = None
        while True:
            params = dict(extra or {})
            params["offset"] = offset
            params["limit"] = PAGE_SIZE
            data = self._call_versioned(api, "list", versions, params)
            items = data.get("list") or []
            total = data.get("total", total)
            yield from items
            offset += len(items)
            if not items or (total is not None and offset >= total):
                return

    # --- Download ------------------------------------------------------------

    def download_item(self, item_id, item_type):
        params = {"id": item_id, "size": "original"}
        try:
            return self._request(
                dict({"api": "SYNO.Foto.Download", "method": "download", "version": 1}, **params),
                binary=True,
                timeout=600,
            )
        except SynoError:
            # Some DSM versions require v2 + download_type
            return self._request(
                {
                    "api": "SYNO.Foto.Download",
                    "method": "download",
                    "version": 2,
                    "id": item_id,
                    "size": "original",
                    "download_type": item_type or "photo",
                },
                binary=True,
                timeout=600,
            )


def parse_content_disposition(headers, fallback):
    cd = headers.get("Content-Disposition", "") or ""
    m = re.search(r"filename\*=(?:UTF-8|utf-8)''([^;]+)", cd)
    if m:
        return urllib.parse.unquote(m.group(1)).strip()
    m = re.search(r'filename="([^"]+)"', cd)
    if m:
        return m.group(1).strip()
    return fallback


def sanitize(name):
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name or "").strip().rstrip(".")
    name = re.sub(r"\s+", " ", name)
    return name or "Unnamed"


def unique_path(folder, filename, used):
    """Unique path inside `folder`, suffixing if needed."""
    base = folder / filename
    candidate = base
    n = 2
    while candidate in used or candidate.exists():
        stem, suffix = base.stem, base.suffix
        candidate = folder / f"{stem} ({n}){suffix}"
        n += 1
    used.add(candidate)
    return candidate


def allocate_dir(dest, rel, used):
    """Reserve the folder `dest/rel`, suffixing on collision."""
    d = dest / rel
    if d in used:
        n = 2
        while (d.parent / f"{d.name} ({n})") in used:
            n += 1
        d = d.parent / f"{d.name} ({n})"
    used.add(d)
    return d


def walk_shared_space(client):
    """Walk the shared space (cycle-safe).

    Returns a list of (relative_path, items); the path is empty for files
    located at the root of the shared space.

    Some DSM versions ignore folder_id in Folder.list and always return the
    same list, which would make a naive recursive walk loop forever. A single
    probing call detects that case; the tree is then rebuilt from the flat
    listing via the "parent" field.
    """
    units = []

    try:
        root_items = client.list_folder_items(0)
    except SynoError:
        # folder_id=0 (root) is not always accepted by Item.list:
        # not blocking as long as subfolders are readable.
        print("  (no files listed at the root of the shared space)", file=sys.stderr)
        root_items = []
    if root_items:
        units.append(("", root_items))

    folder_by_id = {}   # folder_id -> folder dict (as returned by the API)

    def remember(folders):
        for f in folders:
            folder_by_id.setdefault(f.get("id"), f)

    try:
        root_folders = client.list_shared_folders(0)
    except SynoError as e:
        print(f"  Warning, shared space root unreadable: {e}", file=sys.stderr)
        root_folders = []
    remember(root_folders)

    # Probe: list children of one root folder. If the API returns that folder
    # among its own children, it ignores folder_id.
    flat_mode = False
    probe_ids = [f.get("id") for f in root_folders if f.get("id") is not None]
    if probe_ids:
        try:
            probe = client.list_shared_folders(probe_ids[0])
        except SynoError:
            probe = []
        remember(probe)
        if any(f.get("id") == probe_ids[0] for f in probe):
            flat_mode = True

    paths = {}          # folder_id -> relative path
    if flat_mode:
        print("  Note: Folder.list ignores folder_id on this DSM; "
              "tree rebuilt from the flat listing.", file=sys.stderr)

        def path_of(fid):
            parts = []
            f = folder_by_id.get(fid)
            seen = set()
            while f is not None and f.get("id", 0) != 0 and f.get("id") not in seen:
                seen.add(f.get("id"))
                parts.append(sanitize(f.get("name") or f"folder-{f['id']}"))
                pid = f.get("parent")
                f = folder_by_id.get(pid) if isinstance(pid, int) else None
            return "/".join(reversed(parts)) if parts else None

        for fid in folder_by_id:
            if fid is None:
                continue
            p = path_of(fid)
            if p:
                paths[fid] = p
    else:
        expanded = set()

        def compute(fid, prefix):
            expanded.add(fid)
            try:
                children = client.list_shared_folders(fid)
            except SynoError as e:
                print(f"  Warning, folder '{prefix or 'root'}' unreadable: {e}", file=sys.stderr)
                return
            remember(children)
            for f in children:
                cid = f.get("id")
                if cid is None or cid == fid or cid in expanded:
                    continue
                name = sanitize(f.get("name") or f"folder-{cid}")
                path = f"{prefix}/{name}" if prefix else name
                paths[cid] = path
                compute(cid, path)

        compute(0, "")

    for fid, path in sorted(paths.items(), key=lambda kv: kv[1]):
        try:
            items = client.list_folder_items(fid)
        except SynoError as e:
            print(f"  Warning, items of '{path}' unreadable: {e}", file=sys.stderr)
            items = []
        units.append((path, items))

    return units


def main():
    ap = argparse.ArgumentParser(
        description="Export Synology Photos albums to local folders."
    )
    ap.add_argument("--host", default=DEFAULT_HOST, help=f"NAS (default: {DEFAULT_HOST})")
    ap.add_argument("--port", type=int, default=None, help="Port (default: 443 for HTTPS, 5000 for HTTP)")
    ap.add_argument("--http", action="store_true", help="Use HTTP instead of HTTPS")
    ap.add_argument("--insecure", action="store_true", help="Ignore the TLS certificate (self-signed)")
    ap.add_argument("--dest", default=DEFAULT_DEST, help=f"Destination folder (default: {DEFAULT_DEST})")
    ap.add_argument("--album", action="append", default=None, metavar="PATTERN",
                    help="Export only albums whose name contains this pattern (repeatable)")
    ap.add_argument("--with-unfiled", action="store_true",
                    help="Also export photos outside albums, into the \"_Unfiled\" folder "
                         "(no duplicates with albums)")
    ap.add_argument("--with-shared-space", action="store_true",
                    help="Also export the shared space (team folders), tree structure included, "
                         "into the \"_Shared space\" folder")
    ap.add_argument("--dedup", action="store_true",
                    help="Download each photo only once: albums first, then \"_Unfiled\", "
                         "then \"_Shared space\"; later occurrences are skipped")
    ap.add_argument("--dry-run", action="store_true", help="Simulation: nothing is downloaded or created")
    ap.add_argument("--overwrite", action="store_true", help="Download again even if the file already exists")
    args = ap.parse_args()

    https = not args.http
    port = args.port or (5000 if args.http else 443)
    if https and port == 443 and args.insecure:
        pass  # self-signed certificate is common on Synology

    print(f"NAS: {args.host}:{port} ({'HTTPS' if https else 'HTTP'})")
    account = input("Username: ").strip() or sys.exit("Username is required.")
    password = getpass.getpass("Password: ")

    client = SynoClient(args.host, port=port, https=https, insecure=args.insecure)
    try:
        client.login(account, password)
    except SynoError as e:
        msg = str(e)
        for code, label in AUTH_ERROR_CODES.items():
            if f"code {code}" in msg:
                msg = label
                break
        sys.exit(f"Login refused: {msg}")

    dest = Path(args.dest).expanduser()
    filters = [f.lower() for f in args.album] if args.album else None

    try:
        print("Fetching albums…")
        albums = client.list_albums()
        if not albums:
            sys.exit("No album found for this account.")
        if filters:
            albums = [a for a in albums if any(f in (a.get("name") or "") for f in filters)]
            if not albums:
                sys.exit(f"No album matches the patterns {filters}.")

        items_by_album = {}
        for album in albums:
            items_by_album[album["id"]] = client.list_items(album["id"])

        # Export units: (relative path, list of items)
        units = [
            (Path(sanitize(a.get("name") or f"album-{a['id']}")), items_by_album[a["id"]])
            for a in albums
        ]
        if args.with_unfiled:
            in_albums = {it["id"] for its in items_by_album.values() for it in its}
            timeline = client.list_all_items()
            unfiled = [it for it in timeline if it.get("id") not in in_albums]
            units.append((Path("_Unfiled"), unfiled))
        if args.with_shared_space:
            print("Walking the shared space…")
            n_before = len(units)
            for path, items in walk_shared_space(client):
                rel = Path("_Shared space") / path if path else Path("_Shared space")
                units.append((rel, items))
            if len(units) == n_before:
                print("  Shared space: nothing accessible (empty space, or insufficient account privileges)",
                      file=sys.stderr)

        total_files = sum(len(items) for _, items in units)
        mode = "SIMULATION (--dry-run)" if args.dry_run else "EXPORT"
        print(f"\n=== {mode}: {len(units)} folder(s), {total_files} file(s) ===\n")

        used_album_dirs = set()
        done = skipped = failed = dupes = 0
        seen_ids = set() if args.dedup else None

        for rel, items in units:
            n = len(items)
            album_dir = allocate_dir(dest, rel, used_album_dirs)

            if args.dry_run:
                already = dupes_here = 0
                if seen_ids is not None:
                    fresh = [it for it in items if it["id"] not in seen_ids]
                    dupes_here = n - len(fresh)
                    seen_ids.update(it["id"] for it in items)
                    items = fresh
                print(f"[SIMU] {rel}  ({n} file(s))")
                used_files = set()
                for it in items:
                    target = unique_path(album_dir, sanitize(it.get("filename") or f"item-{it['id']}"), used_files)
                    if not args.overwrite and target.exists() and target.stat().st_size > 0:
                        already += 1
                if already:
                    print(f"       including {already} already present locally (skipped)")
                if dupes_here:
                    print(f"       including {dupes_here} duplicate(s) skipped (--dedup)")
                continue

            album_dir.mkdir(parents=True, exist_ok=True)
            if n == 0:
                print(f"Album '{rel}': empty, folder created")
                continue
            print(f"Album '{rel}': {n} file(s) -> {album_dir}")
            used_files = set()
            for idx, it in enumerate(items, 1):
                if seen_ids is not None:
                    if it["id"] in seen_ids:
                        dupes += 1
                        continue
                    seen_ids.add(it["id"])
                filename = sanitize(it.get("filename") or f"item-{it['id']}")
                target = unique_path(album_dir, filename, used_files)
                if not args.overwrite and target.exists() and target.stat().st_size > 0:
                    skipped += 1
                    continue
                try:
                    raw, headers = client.download_item(it["id"], it.get("type"))
                    filename_hdr = parse_content_disposition(headers, filename)
                    if filename_hdr and filename_hdr != filename:
                        # Honor the real name returned by the NAS, without overwriting
                        real = sanitize(filename_hdr)
                        candidate = album_dir / real
                        if candidate not in used_files and not candidate.exists():
                            target = candidate
                            used_files.add(candidate)
                    target.write_bytes(raw)
                    done += 1
                except (SynoError, OSError) as e:
                    failed += 1
                    print(f"  FAILED {filename}: {e}", file=sys.stderr)
                print(f"  {idx}/{n}", end="\r")
            print(f"  done ({n} file(s))          ")

        print(f"\n=== Finished: {done} downloaded, {skipped} already present, "
              f"{dupes} duplicate(s) removed, {failed} failure(s) ===")
        if failed:
            sys.exit(1)
    finally:
        client.logout()

    if not args.dry_run:
        print(f"\nFor Nextcloud: copy the contents of {dest} into your Nextcloud folder;")
        print("each subfolder = one album.")


if __name__ == "__main__":
    main()
