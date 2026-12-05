# export_syno_photos — Export Synology Photos albums to local folders (and Nextcloud)

A **dependency-free** Python script (standard library only) that exports the albums of a
Synology NAS (DSM 7, Synology Photos) to local folders, **keeping the album structure**:
one folder per album, containing the original files.

The resulting structure is ready to be copied into **Nextcloud** (each subfolder maps to
an album), the **Apple Photos** app, or anywhere else.

## Why this script?

In Synology Photos, albums are **virtual**: they only exist in the NAS database. The
actual files live in the `/photo` shared folder (or `homes/<user>/Photos`), and a single
file can belong to several albums.

As a result, simply copying the photo folder over SMB/Finder **loses the entire album
structure**. This script uses the official API (`SYNO.Foto.*`) to rebuild that structure
as folders.

## Installation

Nothing to install: Python 3.8+ is enough (tested with the Python bundled with macOS).

```bash
git clone <this repository>
cd export_syno_photos
```

## Usage

```bash
python3 export_syno_photos.py --dry-run          # simulation (recommended first)
python3 export_syno_photos.py                    # full export
```

The script asks for:

1. the **username**,
2. the **password** (hidden input),
3. the **2FA (OTP) code** if two-factor authentication is enabled on the account.

By default, it connects over **HTTPS on port 443** and exports to
`/Users/votre-nom/Downloads/SynoPhoto` (see the options to change this).

### Options

| Option | Purpose |
|---|---|
| `--host HOST` | NAS address (default: `nas.example.com`) |
| `--port N` | Port (default: 443 for HTTPS, 5000 for HTTP) |
| `--http` | Use HTTP instead of HTTPS |
| `--insecure` | Ignore the TLS certificate (self-signed certificate) |
| `--dest PATH` | Destination folder (default: `/Users/votre-nom/Downloads/SynoPhoto`) |
| `--album PATTERN` | Export only albums whose name contains the pattern (repeatable) |
| `--dry-run` | Simulation: lists albums, counts files, downloads nothing |
| `--with-unfiled` | Also export photos **outside albums** (folder `_Hors albums` / "unfiled") |
| `--with-shared-space` | Also export the **shared space** (team folders) with its tree structure |
| `--dedup` | Download each photo **only once** (see below) |
| `--overwrite` | Download again even if the file already exists locally |

### Examples

```bash
# Full simulation, writing nothing
python3 export_syno_photos.py --with-unfiled --with-shared-space --dedup --dry-run

# Export a single album
python3 export_syno_photos.py --album "Holidays"

# NAS over local HTTP (no TLS)
python3 export_syno_photos.py --http --port 5000
```

## Output structure

```
SynoPhoto/
├── Holidays Corsica 2023/      <- one album = one folder
│   ├── IMG_1234.jpg
│   └── IMG_1235.jpg
├── Family/                     <- a file present in several albums
│   └── IMG_1234.jpg            <- is duplicated into each album (without --dedup)
├── _Hors albums/               <- photos without any album (--with-unfiled)
└── _Espace partagé/            <- team folders, tree structure preserved
    └── Common folder/          <- (--with-shared-space)
```

The internal folders `_Hors albums` ("Unfiled") and `_Espace partagé` ("Shared space")
keep their French names so their purpose is unambiguous; you can rename them freely
before importing elsewhere.

## Deduplication (`--dedup`)

Without `--dedup`, a photo present in several places is copied everywhere (maximum
fidelity). With `--dedup`, each photo is downloaded only once, following this priority:

**albums** → **`_Hors albums`** → **`_Espace partagé`**

This is the recommended option before importing into Nextcloud to avoid duplicates.

## Importing into Nextcloud

1. Copy the contents of the destination folder into your Nextcloud
   (sync client, or drag and drop in the web interface).
2. Each subfolder appears as a photo folder in Nextcloud Photos.

## Handy features

- **Resume**: if interrupted and restarted, the script skips files already present
  (unless `--overwrite`).
- **2FA**: the OTP code is requested automatically when the account requires it.
- **Robustness**: invalid file names sanitized, collisions suffixed (`photo (2).jpg`),
  unreadable folders reported without aborting the export, API versions tried
  automatically.

## Known limitations

- **Password-protected** shared albums are not supported.
- Photos in **several albums**: duplicated without `--dedup`, exported only once
  (into the first album) with `--dedup`.
- With `--dedup`, the `_Espace partagé` tree can have "holes" (files already exported
  through an album).
- The "first album wins" order of `--dedup` depends on the order returned by the NAS.

## Security

- The password is asked at runtime (never stored or passed as an argument).
- The connection is HTTPS by default; on a trusted network with a self-signed
  certificate, use `--insecure`.
- The script only **reads** from the NAS (login, listing, downloads): no file is
  modified or deleted on the NAS.
