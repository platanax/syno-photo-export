#!/usr/bin/env python3
"""Export Synology Photos albums to a local folder ON the NAS itself.

Variant of export_syno_photos.py meant to run directly on the NAS (via SSH):

    ssh <user>@<nas>
    python3 /volume2/Backup/export_syno_photos_nas.py --dry-run

- Connects to localhost (DSM port 443 by default) so photos are transferred
  locally, without going through the network.
- One folder per album (e.g. /volume2/Backup/Holidays/IMG_1234.jpg).
- A file present in several albums is duplicated into each album
  (this preserves the album notion; use --dedup to avoid duplicates).
- --dry-run: lists albums and counts files without downloading anything.
- Resumable: files already present are skipped unless --overwrite is given.
  Empty files and saved API error messages are downloaded again.

Output layout: /volume2/Backup/<Album name>/<original files>

Known limitations:
- Password-protected (shared) albums are not supported.
- By default only albums are exported; add --with-unfiled to also fetch
  photos outside albums (folder "_Unfiled", without duplicates with
  albums) and --with-shared-space for the shared space ("_Shared space",
  folder tree preserved). Use --dedup so that each photo is downloaded
  only once (priority: albums > _Unfiled > _Shared space).

Examples:
    python3 export_syno_photos_nas.py --dry-run
    python3 export_syno_photos_nas.py
    python3 export_syno_photos_nas.py --http --port 5000
"""

import argparse
import getpass
import http.client
import json
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# Local connection: the script runs on the NAS itself.
DEFAULT_HOST = "localhost"
DEFAULT_PORT = 443          # DSM HTTPS port of this NAS
DEFAULT_DEST = "/volume2/Backup"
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

    def __init__(self, host, port=DEFAULT_PORT, https=True, insecure=False):
        scheme = "https" if https else "http"
        self.base = f"{scheme}://{host}:{port}"
        self.https = https
        if insecure:
            self.ssl_ctx = ssl._create_unverified_context()
        else:
            self.ssl_ctx = ssl.create_default_context()
        self.sid = None
        self.token = None

    def _request(self, params, dest=None, timeout=120):
        headers = {"User-Agent": "syno-photos-export/1.0-nas"}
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
                if dest is None:
                    return resp.read(), dict(resp.headers)
                save_stream(resp, dest)
                return None, dict(resp.headers)
        except urllib.error.HTTPError as e:
            raise SynoError(f"HTTP error {e.code} on {url}") from e
        except urllib.error.URLError as e:
            raise SynoError(
                f"Cannot connect to {self.base} ({e.reason}). "
                "Check the host and port, and try --http if needed."
            ) from e
        except (OSError, http.client.HTTPException) as e:
            # timeout, connection reset, disk full...: fail this file only
            raise SynoError(f"Transfer error: {e}") from e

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
            if api.endswith("Browse.Item"):
                params["additional"] = '["thumbnail"]'  # needed by the download fallbacks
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

    def list_items(self, album):
        """Items of an album, tagged with its id (needed to download them)."""
        items = self._list_album_items(album)
        for it in items:
            it["_album_id"] = album["id"]
        return items

    def _list_album_items(self, album):
        """Shared albums are addressed by their passphrase."""
        if album.get("passphrase"):
            try:
                return list(self._paged("SYNO.Foto.Browse.Item", 1,
                                        {"passphrase": album["passphrase"]}))
            except SynoError:
                pass  # fall back to album_id (albums we own)
        return list(self._paged("SYNO.Foto.Browse.Item", 1, {"album_id": album["id"]}))

    def list_all_items(self):
        """All items of the personal space (timeline), albums included."""
        return list(self._paged("SYNO.Foto.Browse.Item", 1, {}))

    def shared_root_id(self):
        data = self._call_versioned("SYNO.FotoTeam.Browse.Folder", "get", [1, 2], {})
        return data["folder"]["id"]

    def list_shared_folders(self, parent_id):
        """Subfolders of a shared space (Team Space) folder."""
        return list(
            self._paged_versioned("SYNO.FotoTeam.Browse.Folder", [1, 2], {"id": parent_id})
        )

    def list_folder_items(self, folder_id):
        """Items of a shared-space folder."""
        items = list(
            self._paged("SYNO.FotoTeam.Browse.Item", 1, {"folder_id": folder_id})
        )
        for it in items:
            it["_team"] = True
        return items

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

    def download_item(self, item, dest, passphrase=None):
        """Write the original file to `dest` and return the headers, or raise SynoError."""
        team = item.get("_team") or item.get("owner_user_id") == 0
        # Never try the other space: ids are independent, it could return another photo.
        api = "SYNO.FotoTeam.Download" if team else "SYNO.Foto.Download"
        ids = json.dumps([item["id"]])
        thumb = (item.get("additional") or {}).get("thumbnail") or {}
        variants = [
            {"version": 1, "unit_id": ids},
            {"version": 2, "item_id": ids, "download_type": "source"},
        ]
        if thumb.get("cache_key"):
            variants.append({"version": 1, "unit_id": json.dumps([thumb.get("unit_id", item["id"])]),
                             "cache_key": thumb["cache_key"]})
        if item.get("_album_id"):
            # Same request as the Synology Photos web interface: the album gives
            # access to videos/photos added by other users.
            variants.insert(0, {"version": 2, "item_id": ids, "album_id": item["_album_id"],
                                "download_type": '"source"', "force_download": "true"})
        errors = []
        for variant in variants:
            for secret in ([passphrase, None] if passphrase else [None]):
                params = {"api": api, "method": "download", **variant}
                if secret:
                    params["passphrase"] = secret
                try:
                    _, headers = self._request(params, dest=dest, timeout=600)
                    check_download(dest)
                    return headers
                except SynoError as e:
                    if str(e) not in errors:
                        errors.append(str(e))
        raise SynoError(
            f"{'; '.join(errors)} [id={item['id']} type={item.get('type')} "
            f"owner={item.get('owner_user_id')} unit={thumb.get('unit_id')} "
            f"shared_album={'yes' if passphrase else 'no'}]"
        )


def api_error_code(raw):
    """Error code if `raw` is a Synology JSON error instead of a file, else None."""
    if len(raw) > 4096 or not raw.lstrip().startswith(b"{"):
        return None
    try:
        payload = json.loads(raw)
    except ValueError:
        return None
    if isinstance(payload, dict) and payload.get("success") is False:
        return (payload.get("error") or {}).get("code", "?")
    return None


def save_stream(resp, dest):
    """Write the response to disk in small chunks.

    Reading everything at once fails above 2 GB over HTTPS with Python 3.8
    (OverflowError) and would need as much RAM as the file size.
    """
    expected = resp.headers.get("Content-Length")
    received = 0
    with open(dest, "wb") as out:
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            out.write(chunk)
            received += len(chunk)
    if expected is not None and received != int(expected):
        raise SynoError(f"incomplete download ({received} of {expected} bytes)")


def check_download(path):
    size = path.stat().st_size
    if size == 0:
        raise SynoError("empty response")
    if size <= 4096:
        code = api_error_code(path.read_bytes())
        if code is not None:
            raise SynoError(f"API error code {code}")


def is_valid_file(path):
    """True if `path` holds a real file (not empty, not a saved API error)."""
    if not path.is_file():
        return False
    size = path.stat().st_size
    if size == 0:
        return False
    return size > 4096 or api_error_code(path.read_bytes()) is None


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
    while candidate in used:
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


def item_key(item):
    return (bool(item.get("_team") or item.get("owner_user_id") == 0), item["id"])


def walk_shared_space(client):
    """Walk the shared space; returns a list of (relative_path, items)."""
    try:
        root_id = client.shared_root_id()
    except SynoError as e:
        print(f"  Warning, shared space unreadable: {e}", file=sys.stderr)
        return []

    units = []
    seen = set()

    def walk(fid, prefix):
        seen.add(fid)
        label = prefix or "root"
        try:
            items = client.list_folder_items(fid)
        except SynoError as e:
            print(f"  Warning, items of '{label}' unreadable: {e}", file=sys.stderr)
            items = []
        if items or prefix:
            units.append((prefix, items))
        try:
            folders = client.list_shared_folders(fid)
        except SynoError as e:
            print(f"  Warning, subfolders of '{label}' unreadable: {e}", file=sys.stderr)
            return
        for f in folders:
            if f.get("id") in seen:
                continue
            # "name" is the full path ("/2024/Summer"): keep the last part only
            name = sanitize((f.get("name") or "").rstrip("/").split("/")[-1])
            walk(f["id"], f"{prefix}/{name}" if prefix else name)

    walk(root_id, "")
    return units


def main():
    ap = argparse.ArgumentParser(
        description="Export Synology Photos albums to a local NAS folder "
                    "(script runs ON the NAS)."
    )
    ap.add_argument("--host", default=DEFAULT_HOST,
                    help=f"API host (default: {DEFAULT_HOST}, keep it unless you know why)")
    ap.add_argument("--port", type=int, default=None,
                    help=f"Port (default: {DEFAULT_PORT} for HTTPS, 5000 for HTTP)")
    ap.add_argument("--http", action="store_true", help="Use HTTP instead of HTTPS")
    ap.add_argument("--verify-tls", action="store_true",
                    help="Verify the TLS certificate (disabled by default: on the NAS "
                         "itself the certificate is usually self-signed)")
    ap.add_argument("--dest", default=DEFAULT_DEST,
                    help=f"Destination folder (default: {DEFAULT_DEST})")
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
    port = args.port or (5000 if args.http else DEFAULT_PORT)

    print(f"NAS API: {args.host}:{port} ({'HTTPS' if https else 'HTTP'})")
    account = input("Username: ").strip() or sys.exit("Username is required.")
    password = getpass.getpass("Password: ")

    client = SynoClient(args.host, port=port, https=https, insecure=not args.verify_tls)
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
            albums = [a for a in albums if any(f in (a.get("name") or "").lower() for f in filters)]
            if not albums:
                sys.exit(f"No album matches the patterns {filters}.")

        items_by_album = {}
        for album in albums:
            items_by_album[album["id"]] = client.list_items(album)

        # Export units: (relative path, list of items)
        units = [
            (Path(sanitize(a.get("name") or f"album-{a['id']}")), items_by_album[a["id"]],
             a.get("passphrase"))
            for a in albums
        ]
        if args.with_unfiled:
            in_albums = {it["id"] for its in items_by_album.values() for it in its}
            timeline = client.list_all_items()
            unfiled = [it for it in timeline if it.get("id") not in in_albums]
            units.append((Path("_Unfiled"), unfiled, None))
        if args.with_shared_space:
            print("Walking the shared space…")
            n_before = len(units)
            for path, items in walk_shared_space(client):
                rel = Path("_Shared space") / path if path else Path("_Shared space")
                units.append((rel, items, None))
            if len(units) == n_before:
                print("  Shared space: nothing accessible (empty space, or insufficient account privileges)",
                      file=sys.stderr)

        total_files = sum(len(items) for _, items, _ in units)
        mode = "SIMULATION (--dry-run)" if args.dry_run else "EXPORT"
        print(f"\n=== {mode}: {len(units)} folder(s), {total_files} file(s) ===\n")

        used_album_dirs = set()
        done = skipped = failed = dupes = 0
        seen_ids = set() if args.dedup else None

        for rel, items, passphrase in units:
            n = len(items)
            album_dir = allocate_dir(dest, rel, used_album_dirs)

            if args.dry_run:
                already = dupes_here = 0
                if seen_ids is not None:
                    fresh = [it for it in items if item_key(it) not in seen_ids]
                    dupes_here = n - len(fresh)
                    seen_ids.update(item_key(it) for it in items)
                    items = fresh
                print(f"[SIMU] {rel}  ({n} file(s))")
                used_files = set()
                for it in items:
                    target = unique_path(album_dir, sanitize(it.get("filename") or f"item-{it['id']}"), used_files)
                    if not args.overwrite and is_valid_file(target):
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
                    if item_key(it) in seen_ids:
                        dupes += 1
                        continue
                filename = sanitize(it.get("filename") or f"item-{it['id']}")
                target = unique_path(album_dir, filename, used_files)
                zipped = target.with_name(target.name + ".zip")  # e.g. Live Photos
                if not args.overwrite and (is_valid_file(target) or is_valid_file(zipped)):
                    skipped += 1
                    if seen_ids is not None:
                        seen_ids.add(item_key(it))
                    continue
                part = target.with_name(target.name + ".part")
                try:
                    headers = client.download_item(it, part, passphrase)
                    sent = parse_content_disposition(headers, filename)
                    if sent.lower().endswith(".zip") and not filename.lower().endswith(".zip"):
                        if target.exists() and not is_valid_file(target):
                            target.unlink()  # broken file from an earlier run
                        target = zipped
                    part.replace(target)
                    done += 1
                    if seen_ids is not None:
                        seen_ids.add(item_key(it))
                except (SynoError, OSError) as e:
                    failed += 1
                    print(f"  FAILED {filename}: {e}", file=sys.stderr)
                    if part.exists():
                        part.unlink()
                print(f"  {idx}/{n}", end="\r")
            print(f"  done ({n} file(s))          ")

        print(f"\n=== Finished: {done} downloaded, {skipped} already present, "
              f"{dupes} duplicate(s) removed, {failed} failure(s) ===")
        if failed:
            sys.exit(1)
    finally:
        client.logout()

    if not args.dry_run:
        print(f"\nExport available on the NAS in {dest} "
              f"(one subfolder per album).")


if __name__ == "__main__":
    main()
