# PS5 Library Scanner

A small Windows app that scans a folder or drive (e.g. `D:\`) for PS5 games, looks each one up
by its title ID, and shows the details and cover art.

## Installing

Download `PS5LibraryScanner-Setup.exe` from the
[latest release](https://github.com/leedsy90/ps5-library-scanner/releases/latest) and run it.
No admin rights are needed. Once installed, the app keeps itself up to date (see below).

To run from source: `pip install -r requirements.txt`, then `python ps5_scanner.py`. It needs Python 3.10+.

## What it detects

| Item | How the title ID is found | Local info shown |
|---|---|---|
| `.pkg` / `.ffpkg` files | Content ID in the filename, or in the PKG header as a fallback | Size, version from `-A0104-V0104`-style names |
| `.exfat` / `.ffpfs` images | Title ID in the filename | Size |
| Extracted game folders (`sce_sys\param.json`) | `param.json` | Name, version, required firmware, `icon0.png` |
| Folders named with a title ID, e.g. `[PS5] Game (PPSA12345) v1.000` | Folder name, plus any `param.json` inside | Version |
| `.7z` archives, including split `.7z.001`, `.002`, … | Archive name, then the file names inside it | Contents, unpacked size; for game dumps also name, version, firmware and icon |

**`.7z` archives** are read without unpacking them: the app only looks at the list of files inside.
For archived game dumps, it pulls out just `sce_sys/param.json` and `icon0.png`, which takes a
few seconds per archive and is cached after the first scan. That step uses
[7-Zip](https://www.7-zip.org/) if it's installed; without it, archives are still listed, but
without version and firmware details. A `.7z` without a title ID of its own that sits inside a game's
folder (a backport or fix, say) is listed under that game. Password-protected archives are
identified from their file name.

Everything with the same title ID is grouped into one row, so a game, its update and its DLC
appear together. Expand a row to see the individual files. PKGs are labelled *Game* or *Add-on*
using the store's product list, with file size as a fallback.

## Where the details come from

1. **PlayStation Store catalog** (Sony's public API) gives the name, publisher, release date,
   genre, age rating, player count, description and official cover art. The *Store* dropdown
   picks the storefront and language; other regions are tried if a title isn't found.
2. **prosperopatches.com** and **serialstation.com** are fallbacks for titles not on the store.

Lookups and images are cached in `%LOCALAPPDATA%\PS5LibraryScanner\cache`. Rescans are instant,
and previously scanned titles still show up offline. Delete that folder to force a refresh.

## Tips

- **Depth** sets how many folder levels deep the scan goes. The default is 4.
- Click a column header to sort. Type in **Filter** to search by name, ID, publisher, genre or path.
- Double-click a row, or use **Open location**, to show the file in Explorer.
- **Export CSV** writes one line per file, including the looked-up details.

## Updates

On startup the app checks this repo's latest GitHub release. If a newer version is out, it offers
**Update now**, **Later** or **Skip this version**. *Update now* downloads the installer, checks it
against the release's SHA-256 checksum, installs it silently over the current copy and restarts the
app. Click the version number in the bottom-right corner to check by hand. Automatic checks can be
turned off in the update dialog.

## Building and releasing

- `build.bat` builds `dist\PS5 Library Scanner.exe` and `installer\PS5LibraryScanner-Setup.exe`.
  It needs [Inno Setup 6](https://jrsoftware.org/isinfo.php).
- To ship an update: bump `APP_VERSION` in `ps5_scanner.py`, then run
  `release.bat "What changed"`. It builds, commits, pushes and publishes a GitHub release with the
  installer attached, using the `gh` CLI. Installed copies offer the update the next time they start.
