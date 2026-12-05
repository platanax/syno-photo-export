#!/usr/bin/env python3
"""Export des albums Synology Photos vers des dossiers locaux.

- Un dossier par album (ex. SynoPhoto/Vacances Corse/IMG_1234.jpg).
- Un même fichier présent dans plusieurs albums est dupliqué dans chaque album
  (c'est ce qui préserve la notion d'album pour l'import Nextcloud).
- --dry-run : liste les albums et compte les fichiers, sans rien télécharger.
- Reprise possible : les fichiers déjà présents (non vides) sont ignorés,
  sauf si --overwrite.

Structure de sortie : DEST/<Nom de l'album>/<fichiers originaux>
Prête à être copiée dans Nextcloud (les sous-dossiers correspondent aux albums).

Limitations connues :
- Les albums protégés par mot de passe (partagés) ne sont pas gérés.
- Par défaut, seuls les albums sont exportés ; ajoutez --with-unfiled pour
  récupérer aussi les photos hors albums (dossier « _Hors albums », sans
  doublons avec les albums) et --with-shared-space pour l'espace partagé
  (« _Espace partagé », arborescence des dossiers conservée). Utilisez
  --dedup pour qu'une photo ne soit téléchargée qu'une seule fois
  (priorité : albums > _Hors albums > _Espace partagé).

Exemples :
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
    400: "Compte inexistant ou mot de passe incorrect",
    401: "Compte désactivé",
    402: "Permission refusée (vérifiez les droits du compte)",
    403: "Code 2FA (OTP) requis",
    404: "Code 2FA (OTP) refusé",
    405: "Trop de tentatives, compte temporairement bloqué",
    406: "Mot de passe expiré",
    407: "Mot de passe expiré, changement requis",
    409: "Compte temporairement bloqué, réessayez plus tard",
}


class SynoError(RuntimeError):
    pass


class SynoClient:
    """Client minimal pour l'API Synology Photos (DSM 7, via entry.cgi)."""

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
            raise SynoError(f"Erreur HTTP {e.code} sur {url}") from e
        except urllib.error.URLError as e:
            raise SynoError(
                f"Connexion impossible à {self.base} ({e.reason}). "
                "Vérifiez l'hôte, le port, et essayez --http ou --insecure si besoin."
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
            raise SynoError(f"Réponse non-JSON de l'API {api}.{method}") from e
        if not payload.get("success"):
            err = payload.get("error", {})
            raise SynoError(
                f"Erreur API {api}.{method} "
                f"(code {err.get('code')}): {err.get('message', '')}".strip()
            )
        return payload.get("data") or {}

    # --- Authentification -------------------------------------------------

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
                    otp = input("Code 2FA (OTP) : ").strip()
                    continue
                raise
            self.sid = data.get("sid")
            self.token = data.get("synotoken")
            if not self.sid:
                raise SynoError("Login réussi mais aucun SID reçu.")
            return
        raise SynoError("Authentification échouée après 3 tentatives.")

    def logout(self):
        if not self.sid:
            return
        try:
            self._call("SYNO.API.Auth", "logout", 6, {"session": SESSION})
        except SynoError:
            pass
        finally:
            self.sid = None

    # --- Albums et fichiers -------------------------------------------------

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
        """Albums personnels + albums partagés (si l'API le permet)."""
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
        """Tous les éléments de l'espace personnel (timeline), albums inclus."""
        return list(self._paged("SYNO.Foto.Browse.Item", 1, {}))

    def list_shared_folders(self, parent_id=0):
        """Sous-dossiers de l'espace partagé (Team Space)."""
        return list(
            self._paged_versioned("SYNO.Foto.Browse.Folder", [1, 2, 3], {"folder_id": parent_id})
        )

    def list_folder_items(self, folder_id):
        """Éléments d'un dossier de l'espace partagé."""
        return list(
            self._paged("SYNO.Foto.Browse.Item", 1, {"folder_id": folder_id})
        )

    def _call_versioned(self, api, method, versions, extra):
        """Appelle une API en essayant plusieurs versions (102/103/104 = API/méthode/version inconnue)."""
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

    # --- Téléchargement ------------------------------------------------------

    def download_item(self, item_id, item_type):
        params = {"id": item_id, "size": "original"}
        try:
            return self._request(
                dict({"api": "SYNO.Foto.Download", "method": "download", "version": 1}, **params),
                binary=True,
                timeout=600,
            )
        except SynoError:
            # Certaines versions exigent v2 + download_type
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
    return name or "Sans nom"


def unique_path(folder, filename, used):
    """Chemin unique dans `folder`, en suffixant si nécessaire."""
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
    """Réserve le dossier `dest/rel`, en suffixant en cas de collision."""
    d = dest / rel
    if d in used:
        n = 2
        while (d.parent / f"{d.name} ({n})") in used:
            n += 1
        d = d.parent / f"{d.name} ({n})"
    used.add(d)
    return d


def walk_shared_space(client):
    """Parcourt récursivement l'espace partagé.

    Retourne une liste de (chemin_relatif, éléments) ; le chemin est vide pour
    les fichiers situés à la racine de l'espace partagé.
    """
    units = []

    def walk(folder_id, prefix):
        try:
            subfolders = client.list_shared_folders(folder_id)
        except SynoError as e:
            print(f"  Attention, dossier {prefix or 'racine'} illisible : {e}", file=sys.stderr)
            return
        for f in subfolders:
            name = sanitize(f.get("name") or f"folder-{f['id']}")
            path = f"{prefix}/{name}" if prefix else name
            try:
                items = client.list_folder_items(f["id"])
            except SynoError as e:
                print(f"  Attention, éléments de « {path} » illisibles : {e}", file=sys.stderr)
                items = []
            units.append((path, items))
            walk(f["id"], path)

    try:
        root_items = client.list_folder_items(0)
    except SynoError as e:
        # folder_id=0 (racine) n'est pas toujours accepté par Item.list :
        # pas bloquant tant que les sous-dossiers sont lisibles.
        print("  (aucun fichier listé à la racine de l'espace partagé)", file=sys.stderr)
        root_items = []
    if root_items:
        units.append(("", root_items))
    walk(0, "")
    return units


def main():
    ap = argparse.ArgumentParser(
        description="Exporte les albums Synology Photos vers des dossiers locaux."
    )
    ap.add_argument("--host", default=DEFAULT_HOST, help=f"NAS (défaut : {DEFAULT_HOST})")
    ap.add_argument("--port", type=int, default=None, help="Port (défaut : 443 en HTTPS, 5000 en HTTP)")
    ap.add_argument("--http", action="store_true", help="Utiliser HTTP au lieu de HTTPS")
    ap.add_argument("--insecure", action="store_true", help="Ignorer le certificat TLS (self-signed)")
    ap.add_argument("--dest", default=DEFAULT_DEST, help=f"Dossier de destination (défaut : {DEFAULT_DEST})")
    ap.add_argument("--album", action="append", default=None, metavar="MOTIF",
                    help="Exporter seulement les albums dont le nom contient ce motif (répétable)")
    ap.add_argument("--with-unfiled", action="store_true",
                    help="Exporter aussi les photos hors albums, dans le dossier « _Hors albums » "
                         "(sans doublons avec les albums)")
    ap.add_argument("--with-shared-space", action="store_true",
                    help="Exporter aussi l'espace partagé (dossiers d'équipe), arborescence comprise, "
                         "dans le dossier « _Espace partagé »")
    ap.add_argument("--dedup", action="store_true",
                    help="Ne télécharger chaque photo qu'une seule fois : priorité aux albums, "
                         "puis « _Hors albums », puis « _Espace partagé » ; les occurrences "
                         "suivantes sont ignorées")
    ap.add_argument("--dry-run", action="store_true", help="Simulation : rien n'est téléchargé ni créé")
    ap.add_argument("--overwrite", action="store_true", help="Retélécharger même si le fichier existe déjà")
    args = ap.parse_args()

    https = not args.http
    port = args.port or (5000 if args.http else 443)
    if https and port == 443 and args.insecure:
        pass  # certificat self-signed courant sur Synology

    print(f"NAS : {args.host}:{port} ({'HTTPS' if https else 'HTTP'})")
    account = input("Utilisateur : ").strip() or sys.exit("Utilisateur requis.")
    password = getpass.getpass("Mot de passe : ")

    client = SynoClient(args.host, port=port, https=https, insecure=args.insecure)
    try:
        client.login(account, password)
    except SynoError as e:
        msg = str(e)
        for code, label in AUTH_ERROR_CODES.items():
            if f"code {code}" in msg:
                msg = label
                break
        sys.exit(f"Connexion refusée : {msg}")

    dest = Path(args.dest).expanduser()
    filters = [f.lower() for f in args.album] if args.album else None

    try:
        print("Récupération des albums…")
        albums = client.list_albums()
        if not albums:
            sys.exit("Aucun album trouvé pour ce compte.")
        if filters:
            albums = [a for a in albums if any(f in (a.get("name") or "") for f in filters)]
            if not albums:
                sys.exit(f"Aucun album ne correspond aux motifs {filters}.")

        items_by_album = {}
        for album in albums:
            items_by_album[album["id"]] = client.list_items(album["id"])

        # Unités d'export : (chemin relatif, liste d'éléments)
        units = [
            (Path(sanitize(a.get("name") or f"album-{a['id']}")), items_by_album[a["id"]])
            for a in albums
        ]
        if args.with_unfiled:
            in_albums = {it["id"] for its in items_by_album.values() for it in its}
            timeline = client.list_all_items()
            unfiled = [it for it in timeline if it.get("id") not in in_albums]
            units.append((Path("_Hors albums"), unfiled))
        if args.with_shared_space:
            print("Exploration de l'espace partagé…")
            n_before = len(units)
            for path, items in walk_shared_space(client):
                rel = Path("_Espace partagé") / path if path else Path("_Espace partagé")
                units.append((rel, items))
            if len(units) == n_before:
                print("  Espace partagé : rien d'accessible (espace vide, ou droits du compte insuffisants)",
                      file=sys.stderr)

        total_files = sum(len(items) for _, items in units)
        mode = "SIMULATION (--dry-run)" if args.dry_run else "EXPORT"
        print(f"\n=== {mode} : {len(units)} dossier(s), {total_files} fichier(s) ===\n")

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
                print(f"[SIMU] {rel}  ({n} fichier(s))")
                used_files = set()
                for it in items:
                    target = unique_path(album_dir, sanitize(it.get("filename") or f"item-{it['id']}"), used_files)
                    if not args.overwrite and target.exists() and target.stat().st_size > 0:
                        already += 1
                if already:
                    print(f"       dont {already} déjà présent(s) localement (ignorés)")
                if dupes_here:
                    print(f"       dont {dupes_here} doublon(s) ignoré(s) (--dedup)")
                continue

            album_dir.mkdir(parents=True, exist_ok=True)
            if n == 0:
                print(f"Album « {rel} » : vide, dossier créé")
                continue
            print(f"Album « {rel} » : {n} fichier(s) -> {album_dir}")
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
                        # Respecter le vrai nom renvoyé par le NAS, sans écraser
                        real = sanitize(filename_hdr)
                        candidate = album_dir / real
                        if candidate not in used_files and not candidate.exists():
                            target = candidate
                            used_files.add(candidate)
                    target.write_bytes(raw)
                    done += 1
                except (SynoError, OSError) as e:
                    failed += 1
                    print(f"  ÉCHEC {filename} : {e}", file=sys.stderr)
                print(f"  {idx}/{n}", end="\r")
            print(f"  terminé ({n} fichier(s))          ")

        print(f"\n=== Terminé : {done} téléchargé(s), {skipped} déjà présent(s), "
              f"{dupes} doublon(s) éliminé(s), {failed} échec(s) ===")
        if failed:
            sys.exit(1)
    finally:
        client.logout()

    if not args.dry_run:
        print(f"\nPour Nextcloud : copiez le contenu de {dest} dans votre dossier Nextcloud ;")
        print("chaque sous-dossier = un album.")


if __name__ == "__main__":
    main()
