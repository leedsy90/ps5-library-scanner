"""PS5 Library Scanner.

Scans a folder or drive for PS5 games (PKG files, extracted game folders, exFAT
images and .7z archives), identifies each one by its title ID (PPSA#####) and
looks up the title details and cover art from the PlayStation Store catalog.
Checks GitHub Releases for new versions and updates itself.
"""

from __future__ import annotations

import bisect
import csv
import hashlib
import html
import io
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageTk

APP_NAME = "PS5 Library Scanner"
APP_VERSION = "1.1.0"
UPDATE_REPO = "leedsy90/ps5-library-scanner"
INSTALLER_SUFFIX = "-Setup.exe"
DATA_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "PS5LibraryScanner")
CACHE_DIR = os.path.join(DATA_DIR, "cache")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
USER_AGENT = f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) PS5LibraryScanner/{APP_VERSION}"

META_TTL_FOUND = 30 * 86400
META_TTL_MISSING = 86400

TITLE_ID_RE = re.compile(r"(?<![A-Z0-9])(PPSA|CUSA)[-_ ]?(\d{5})(?!\d)", re.I)
CONTENT_ID_RE = re.compile(r"[A-Z]{2}\d{4}-(?:PPSA|CUSA)\d{5}_\d{2}-[A-Z0-9_]{16}", re.I)
CONTENT_ID_BYTES_RE = re.compile(rb"[A-Z]{2}\d{4}-(?:PPSA|CUSA)\d{5}_\d{2}-[A-Z0-9_]{16}")
APP_VERSION_RE = re.compile(r"-A(\d{2})(\d{2})-V(\d{2})(\d{2})", re.I)
NAME_VERSION_RE = re.compile(r"(?<![A-Za-z])v(\d+\.\d+(?:\.\d+)?)", re.I)

PACKAGE_EXTS = {".pkg": "PKG", ".ffpkg": "FFPKG image", ".exfat": "exFAT image", ".ffpfs": "PFS image"}
ARCHIVE_RE = re.compile(r"\.7z(?:\.(\d{3}))?$", re.I)  # name.7z, or split volumes name.7z.001, .002, …
ARCHIVE_KIND = "7z archive"
SKIP_DIRS = {"system volume information", "windows", "program files", "program files (x86)",
             "programdata", "recovery", "msocache", "config.msi"}

STOREFRONTS = [
    ("United States (English)", "US", "en"),
    ("United Kingdom (English)", "GB", "en"),
    ("Hong Kong (English)", "HK", "en"),
    ("Japan (Japanese)", "JP", "ja"),
    ("Germany (German)", "DE", "de"),
    ("France (French)", "FR", "fr"),
    ("Spain (Spanish)", "ES", "es"),
    ("Italy (Italian)", "IT", "it"),
]
REGION_BY_PREFIX = {"UP": ("US", "en"), "EP": ("GB", "en"), "JP": ("JP", "ja"), "HP": ("HK", "en"), "KP": ("KR", "ko")}
COVER_TYPES = ("MASTER", "GAMEHUB_COVER_ART", "PORTRAIT_BANNER", "FOUR_BY_THREE_BANNER", "BACKGROUND_LAYER_ART")

# Theme
BG = "#0f1217"
PANEL = "#161a21"
FIELD = "#1f2530"
FG = "#e8eaed"
MUTED = "#8f99a6"
ACCENT = "#0070d1"
ACCENT_HOVER = "#1a85e6"
SELECT = "#21406b"


# --------------------------------------------------------------------------- helpers

def fmt_size(n: int | None) -> str:
    if n is None:
        return "…"
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit in ("B", "KB") else f"{size:.1f} {unit}"
        size /= 1024
    return ""


def fmt_firmware(value: str) -> str:
    m = re.match(r"0x([0-9a-f]{2})([0-9a-f]{2})", value or "", re.I)
    if not m:
        return ""
    try:
        return f"{int(m.group(1))}.{m.group(2)}"
    except ValueError:
        return ""


def clean_folder_name(name: str) -> str:
    s = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", name)
    s = TITLE_ID_RE.sub(" ", s)
    s = NAME_VERSION_RE.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip(" -_.")


def strip_html(text: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", text or "", flags=re.I)
    return html.unescape(re.sub(r"<[^>]+>", "", text)).strip()


def load_font(px: int, bold: bool = False):
    for name in (("segoeuib.ttf", "arialbd.ttf") if bold else ("segoeui.ttf", "arial.ttf")):
        try:
            return ImageFont.truetype(name, px)
        except OSError:
            pass
    return ImageFont.load_default()


def make_placeholder(size: int) -> Image.Image:
    img = Image.new("RGB", (size, size), FIELD)
    ImageDraw.Draw(img).text((size / 2, size / 2), "PS5", fill="#4a5361",
                             font=load_font(max(8, int(size * 0.26)), bold=True), anchor="mm")
    return img


def make_app_icon(size: int = 256) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, size - 1, size - 1), radius=size // 5, fill=ACCENT)
    d.text((size / 2, size * 0.47), "PS5", fill="white", font=load_font(int(size * 0.36), bold=True), anchor="mm")
    d.rounded_rectangle((size * 0.22, size * 0.70, size * 0.78, size * 0.76), radius=size // 40, fill="#cfe4ff")
    return img


def square_fit(img: Image.Image, size: int) -> Image.Image:
    img = ImageOps.contain(img.convert("RGBA"), (size, size), Image.LANCZOS)
    canvas = Image.new("RGBA", (size, size), FIELD)
    canvas.paste(img, ((size - img.width) // 2, (size - img.height) // 2), img)
    return canvas.convert("RGB")


def load_settings() -> dict:
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_settings(settings: dict) -> None:
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2)
    except OSError:
        pass


# --------------------------------------------------------------------------- local scanning

@dataclass
class LocalItem:
    path: str
    kind: str
    title_id: str
    size: int | None = None
    content_id: str = ""
    version: str = ""
    local_name: str = ""
    icon_path: str = ""
    firmware: str = ""
    note: str = ""


def read_param_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8-sig") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    lp = d.get("localizedParameters") or {}
    loc = lp.get("en-US") or lp.get(lp.get("defaultLanguage") or "") or {}
    return {
        "title_id": (d.get("titleId") or "").upper(),
        "content_id": (d.get("contentId") or "").strip().upper(),
        "version": d.get("contentVersion") or "",
        "name": (loc.get("titleName") or "").strip(),
        "firmware": fmt_firmware(d.get("requiredSystemSoftwareVersion") or ""),
    }


def find_param_json(path: str, max_depth: int = 3) -> str:
    """Breadth-first search for sce_sys/param.json below a folder."""
    level = [path]
    for _ in range(max_depth + 1):
        nxt = []
        for p in level:
            candidate = os.path.join(p, "sce_sys", "param.json")
            if os.path.isfile(candidate):
                return candidate
            try:
                with os.scandir(p) as it:
                    nxt.extend(e.path for e in it if e.is_dir(follow_symlinks=False) and e.name.lower() != "sce_sys")
            except OSError:
                pass
        level = nxt
    return ""


def read_pkg_content_id(path: str) -> str:
    try:
        with open(path, "rb") as f:
            head = f.read(1024 * 1024)
    except OSError:
        return ""
    if head[:4] == b"\x7fCNT":  # PS4 package: content ID at a fixed offset
        cid = head[0x40:0x64].decode("ascii", "ignore")
        if CONTENT_ID_RE.fullmatch(cid):
            return cid.upper()
    m = CONTENT_ID_BYTES_RE.search(head)
    return m.group(0).decode("ascii").upper() if m else ""


def folder_size(path: str, cancel: threading.Event) -> int:
    total, stack = 0, [path]
    while stack and not cancel.is_set():
        p = stack.pop()
        try:
            with os.scandir(p) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        else:
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


# --------------------------------------------------------------------------- .7z archives

class MultiPartFile(io.RawIOBase):
    """Presents split archive volumes (name.7z.001, .002, …) as one seekable file."""

    def __init__(self, paths: list[str]):
        super().__init__()
        self._files = [open(p, "rb") for p in paths]
        self._starts, total = [], 0
        for f in self._files:
            self._starts.append(total)
            total += os.fstat(f.fileno()).st_size
        self._size, self._pos = total, 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self._pos

    def seek(self, offset, whence=io.SEEK_SET):
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self._pos, io.SEEK_END: self._size}[whence]
        self._pos = max(0, base + offset)
        return self._pos

    def readinto(self, buf):
        view, done = memoryview(buf).cast("B"), 0
        while done < len(view) and self._pos < self._size:
            i = bisect.bisect_right(self._starts, self._pos) - 1
            end = self._starts[i + 1] if i + 1 < len(self._starts) else self._size
            f = self._files[i]
            f.seek(self._pos - self._starts[i])
            chunk = f.read(min(len(view) - done, end - self._pos))
            if not chunk:
                break
            view[done:done + len(chunk)] = chunk
            done += len(chunk)
            self._pos += len(chunk)
        return done

    def close(self):
        for f in self._files:
            f.close()
        super().close()


def list_archive(parts: list[str]) -> tuple[list[str], int | None, str]:
    """Return (file names, unpacked size, error) from a .7z header without extracting anything."""
    try:
        import py7zr
    except ImportError:
        return [], None, "couldn't be listed (py7zr missing)"
    try:
        f = MultiPartFile(parts) if len(parts) > 1 else open(parts[0], "rb")
        with f, py7zr.SevenZipFile(f, "r") as z:
            infos = z.list()
    except py7zr.exceptions.PasswordRequired:
        return [], None, "are password-protected"
    except Exception:
        return [], None, "couldn't be read (damaged or incomplete?)"
    files = [i for i in infos if not i.is_directory]
    return [i.filename.replace("\\", "/") for i in files], sum(i.uncompressed or 0 for i in files), ""


def archive_note(names: list[str], unpacked: int | None, error: str) -> str:
    if error:
        return f"Contents {error}"
    tops: list[str] = []
    for n in names:
        head, sep, _ = n.partition("/")
        label = head + ("/" if sep else "")
        if label not in tops:
            tops.append(label)
    shown = ", ".join(tops[:3]) + (f" +{len(tops) - 3} more" if len(tops) > 3 else "")
    return f"{shown}  ·  {len(names):,} file{'' if len(names) == 1 else 's'}, {fmt_size(unpacked)} unpacked"


def find_7zip() -> str:
    found = shutil.which("7z") or shutil.which("7za")
    if found:
        return found
    for base in (os.environ.get("ProgramW6432"), os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        if base and os.path.isfile(os.path.join(base, "7-Zip", "7z.exe")):
            return os.path.join(base, "7-Zip", "7z.exe")
    try:
        import winreg
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(hive, r"SOFTWARE\7-Zip") as k:
                    path = os.path.join(winreg.QueryValueEx(k, "Path")[0], "7z.exe")
                    if os.path.isfile(path):
                        return path
            except OSError:
                pass
    except ImportError:
        pass
    return ""


def extract_member(seven_zip: str, archive: str, member: str, timeout: float = 45) -> bytes | None:
    """Extract one file to memory with 7-Zip (solid archives may need a few seconds)."""
    try:
        r = subprocess.run([seven_zip, "e", "-so", "-bd", "-y", "-p", "-spd", "--", archive, member],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 and r.stdout else None


def pick_param_member(names: list[str]) -> str:
    """The main game's sce_sys/param.json inside an archive (not a backport/fix copy)."""
    params = [n for n in names if n.lower().endswith("sce_sys/param.json")]
    params.sort(key=lambda n: ("-app/" not in n.lower(),
                               any(w in n.lower() for w in ("backport", "fix", "patch")),
                               n.count("/"), len(n)))
    return params[0] if params else ""


class Scanner:
    def __init__(self, root: str, max_depth: int, emit, on_update, cancel: threading.Event):
        self.root = root
        self.max_depth = max_depth
        self.emit = emit
        self.on_update = on_update
        self.cancel = cancel
        self.packages = 0
        self.folders: list[LocalItem] = []
        self.archives: list[tuple[LocalItem, str]] = []  # (item, param.json path inside the archive)
        self.seven_zip = find_7zip()

    def run(self) -> None:
        self._walk(self.root, 0, game_tid="")
        # Slow extras run last so the list fills in quickly.
        for item, param_member in self.archives:
            if self.cancel.is_set():
                return
            if self._archive_extras(item, param_member):
                self.on_update(item)
        for item in self.folders:
            if self.cancel.is_set():
                return
            item.size = folder_size(item.path, self.cancel)
            self.on_update(item)

    def _walk(self, path: str, depth: int, game_tid: str) -> None:
        """game_tid is the title ID of an enclosing game folder ('' if none); archives inside inherit it."""
        if self.cancel.is_set():
            return
        try:
            with os.scandir(path) as it:
                entries = list(it)
        except OSError:
            return

        pending_folder = None
        if not game_tid:
            name = os.path.basename(path.rstrip("\\/"))
            direct_param = os.path.join(path, "sce_sys", "param.json")
            if os.path.isfile(direct_param):
                # An extracted game: nothing else of interest lives inside it.
                item = self._folder_item(path, direct_param, name)
                if item:
                    self._emit_folder(item)
                    return
            if TITLE_ID_RE.search(name):
                param = find_param_json(path)
                item = self._folder_item(path, param, name)
                if item:
                    if param:
                        self._emit_folder(item)
                    else:
                        pending_folder = item  # only kept if no packages are found inside
                    game_tid = item.title_id

        before = self.packages
        for e in entries:
            if self.cancel.is_set():
                return
            try:
                if not e.is_file(follow_symlinks=False):
                    continue
                ext = os.path.splitext(e.name)[1].lower()
                item = None
                if ext in PACKAGE_EXTS:
                    item = self._package_item(e, ext)
                else:
                    m = ARCHIVE_RE.search(e.name)
                    if m and m.group(1) in (None, "001"):  # later volumes belong to the .001 item
                        item = self._archive_item(e, m, entries, game_tid)
                if item:
                    self.packages += 1
                    self.emit(item)
            except OSError:
                pass

        if depth < self.max_depth:
            for e in entries:
                try:
                    if (e.is_dir(follow_symlinks=False) and not e.name.startswith("$")
                            and e.name.lower() not in SKIP_DIRS):
                        self._walk(e.path, depth + 1, game_tid)
                except OSError:
                    pass

        if pending_folder and self.packages == before:
            self._emit_folder(pending_folder)

    def _emit_folder(self, item: LocalItem) -> None:
        self.folders.append(item)
        self.emit(item)

    def _folder_item(self, path: str, param_path: str, name: str) -> LocalItem | None:
        info = read_param_json(param_path) if param_path else {}
        title_id = info.get("title_id") or ""
        if not TITLE_ID_RE.fullmatch(title_id):
            m = TITLE_ID_RE.search(name)
            if not m:
                return None
            title_id = (m.group(1) + m.group(2)).upper()
        icon = os.path.join(os.path.dirname(param_path), "icon0.png") if param_path else ""
        version = info.get("version") or ""
        if not version:
            m = NAME_VERSION_RE.search(name)
            version = m.group(1) if m else ""
        return LocalItem(
            path=path, kind="Game folder", title_id=title_id,
            content_id=info.get("content_id", ""), version=version,
            local_name=info.get("name") or clean_folder_name(name),
            icon_path=icon if os.path.isfile(icon) else "", firmware=info.get("firmware", ""),
        )

    def _package_item(self, entry: os.DirEntry, ext: str) -> LocalItem | None:
        name = entry.name
        cid_m = CONTENT_ID_RE.search(name)
        content_id = cid_m.group(0).upper() if cid_m else ""
        tid_m = TITLE_ID_RE.search(name)
        title_id = (tid_m.group(1) + tid_m.group(2)).upper() if tid_m else ""
        if not content_id and ext == ".pkg":
            content_id = read_pkg_content_id(entry.path)
        if not title_id and content_id:
            title_id = content_id[7:16]
        if not title_id:
            return None
        version = ""
        m = APP_VERSION_RE.search(name)
        if m:
            version = f"{m.group(3)}.{m.group(4)}"
        else:
            m = NAME_VERSION_RE.search(name)
            version = m.group(1) if m else ""
        try:
            size = entry.stat(follow_symlinks=False).st_size
        except OSError:
            size = None
        return LocalItem(path=entry.path, kind=PACKAGE_EXTS[ext], title_id=title_id, size=size,
                         content_id=content_id, version=version)

    def _archive_item(self, entry: os.DirEntry, m: re.Match, entries: list, game_tid: str) -> LocalItem | None:
        if m.group(1):  # split archive: gather name.7z.001, .002, … from the same folder
            base = entry.name[:m.start(1) - 1].lower() + "."
            parts = sorted(e.path for e in entries
                           if e.name.lower().startswith(base) and re.fullmatch(r"\d{3}", e.name[len(base):]))
        else:
            parts = [entry.path]
        try:
            size = sum(os.path.getsize(p) for p in parts)
        except OSError:
            size = None
        stem = entry.name[:m.start()]
        names, unpacked, error = list_archive(parts)

        cid = CONTENT_ID_RE.search(stem) or next((c for n in names if (c := CONTENT_ID_RE.search(n))), None)
        content_id = cid.group(0).upper() if cid else ""
        tid = TITLE_ID_RE.search(stem) or next((t for n in names if (t := TITLE_ID_RE.search(n))), None)
        title_id = (tid.group(1) + tid.group(2)).upper() if tid else (content_id[7:16] if content_id else "")
        inherited = not title_id and bool(game_tid)
        if inherited:
            title_id = game_tid  # e.g. a backport or fix shipped inside a game's folder
        if not title_id:
            return None

        vm = APP_VERSION_RE.search(stem)
        version = f"{vm.group(3)}.{vm.group(4)}" if vm else ""
        if not version:
            vm = NAME_VERSION_RE.search(stem)
            version = vm.group(1) if vm else ""
        note = archive_note(names, unpacked, error)
        item = LocalItem(path=entry.path, kind=ARCHIVE_KIND, title_id=title_id, size=size, content_id=content_id,
                         version=version, local_name="" if inherited else clean_folder_name(stem),
                         note=("Extra in game folder  ·  " + note) if inherited else note)
        param_member = pick_param_member(names)
        if param_member and not inherited:
            self.archives.append((item, param_member))
        return item

    def _archive_extras(self, item: LocalItem, param_member: str) -> bool:
        """Pull param.json + icon0.png out of an archive (cached), to fill in version, firmware and icon."""
        try:
            st = os.stat(item.path)
        except OSError:
            return False
        key = hashlib.sha1(f"{item.path}|{item.size}|{st.st_mtime_ns}|{param_member}".encode()).hexdigest()
        out = os.path.join(CACHE_DIR, "archives", key)
        param_path, icon_path = os.path.join(out, "param.json"), os.path.join(out, "icon0.png")
        if not os.path.isfile(param_path):
            if not self.seven_zip:
                return False
            data = extract_member(self.seven_zip, item.path, param_member)
            if not data:
                return False
            icon = extract_member(self.seven_zip, item.path, param_member[:-len("param.json")] + "icon0.png")
            try:
                os.makedirs(out, exist_ok=True)
                if icon:
                    with open(icon_path, "wb") as f:
                        f.write(icon)
                with open(param_path, "wb") as f:  # written last: its presence marks the cache entry complete
                    f.write(data)
            except OSError:
                return False
        info = read_param_json(param_path)
        if not info:
            return False
        item.version = info.get("version") or item.version
        item.firmware = info.get("firmware") or item.firmware
        item.content_id = item.content_id or info.get("content_id", "")
        item.local_name = info.get("name") or item.local_name
        if os.path.isfile(icon_path):
            item.icon_path = icon_path
        return True


# --------------------------------------------------------------------------- update check

def parse_version(text: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", text or "")[:4]) or (0,)


def fetch_latest_release() -> dict | None:
    """Latest GitHub release that carries an installer, or None if there isn't one."""
    req = urllib.request.Request(f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest",
                                 headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:  # no releases published yet
            return None
        raise
    asset = next((a for a in data.get("assets") or [] if a.get("name", "").endswith(INSTALLER_SUFFIX)), None)
    if not asset:
        return None
    return {"version": (data.get("tag_name") or "").lstrip("vV"), "notes": (data.get("body") or "").strip(),
            "url": asset["browser_download_url"], "size": asset.get("size") or 0,
            "digest": asset.get("digest") or "", "page": data.get("html_url") or ""}


def download_update(info: dict, progress) -> str:
    dest = os.path.join(tempfile.gettempdir(), f"PS5LibraryScanner-Setup-{info['version']}.exe")
    sha, done = hashlib.sha256(), 0
    req = urllib.request.Request(info["url"], headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as r, open(dest + ".part", "wb") as f:
        while chunk := r.read(256 * 1024):
            f.write(chunk)
            sha.update(chunk)
            done += len(chunk)
            progress(done, info["size"])
    if info["size"] and done != info["size"]:
        raise OSError("the download was incomplete")
    if info["digest"].startswith("sha256:") and sha.hexdigest() != info["digest"][7:].lower():
        raise OSError("the download failed its checksum")
    os.replace(dest + ".part", dest)
    return dest


def launch_installer(path: str) -> bool:
    """Run the installer silently over this install; it relaunches the app when done."""
    import ctypes
    local = os.path.normcase(os.environ.get("LOCALAPPDATA") or "~")
    all_users = not os.path.normcase(os.path.dirname(sys.executable)).startswith(local)
    args = "/SILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS /RELAUNCH=1 " + (
        "/ALLUSERS" if all_users else "/CURRENTUSER")
    verb = "runas" if all_users else "open"  # an all-users install needs admin rights
    return ctypes.windll.shell32.ShellExecuteW(None, verb, path, args, None, 1) > 32


# --------------------------------------------------------------------------- online lookup

class LookupUnavailable(Exception):
    """Network or server trouble: the result is unknown, not 'not found'."""


def http_get(url: str, timeout: float = 20) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.8"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def fetch_json(url: str):
    try:
        return json.loads(http_get(url))
    except urllib.error.HTTPError as e:
        if e.code in (400, 404):
            return None
        raise LookupUnavailable(str(e)) from e
    except (urllib.error.URLError, OSError) as e:
        raise LookupUnavailable(str(e)) from e
    except ValueError:
        return None


def parse_concept(c: dict, country: str, lang: str) -> dict:
    prod = c.get("defaultProduct") or {}
    images: dict[str, str] = {}
    for img in ((c.get("media") or {}).get("images") or []) + ((prod.get("media") or {}).get("images") or []):
        if img.get("url"):
            images.setdefault(img.get("type"), img["url"])
    descs = {d.get("type"): d.get("desc") for d in c.get("descriptions") or []}
    rd = c.get("releaseDate")
    rd = (rd.get("date") if isinstance(rd, dict) else rd) or prod.get("releaseDate") or ""
    rating = prod.get("contentRating") or c.get("contentRating") or {}
    notices = prod.get("compatibilityNotices") or c.get("compatibilityNotices") or []
    players = next((n.get("value") for n in notices if n.get("type") == "NO_OF_PLAYERS"), None)
    star = c.get("starRating") or {}
    products: dict[str, str] = {}
    for cp in c.get("categorizedProducts") or []:
        for pid in cp.get("ids") or []:
            key = pid.upper()[7:]  # drop the region/publisher prefix so EU/US/JP files all match
            if cp.get("topCategory") == "GAME":
                products[key] = "GAME"
            else:
                products.setdefault(key, cp.get("topCategory") or "")
    return {
        "name": c.get("name") or c.get("nameEn") or prod.get("name") or "",
        "publisher": c.get("publisherName") or prod.get("leadPublisherName") or "",
        "release": rd[:10],
        "genres": ", ".join(g.get("value") for g in c.get("localizedGenres") or [] if g.get("value")),
        "rating": rating.get("description") or "",
        "rating_details": ", ".join(d.get("description") for d in rating.get("descriptors") or [] if d.get("description")),
        "players": str(players) if players else "",
        "edition": ((prod.get("edition") or {}).get("name")) or "",
        "stars": (f"{star['averageRating']:.2f} ({star.get('totalRatingsCount', 0):,} ratings)"
                  if isinstance(star.get("averageRating"), (int, float)) else ""),
        "description": strip_html(descs.get("LONG") or descs.get("SHORT") or ""),
        "cover_url": next((images[t] for t in COVER_TYPES if images.get(t)), ""),
        "store_url": (f"https://store.playstation.com/{lang}-{country.lower()}/concept/{c['id']}" if c.get("id") else ""),
        "products": products,
        "source": f"PlayStation Store ({country})",
    }


def sony_lookup(title_id: str, storefronts: list[tuple[str, str]]) -> dict | None:
    for country, lang in storefronts:
        url = (f"https://m.np.playstation.com/api/catalog/v2/titles/{title_id}_00/concepts"
               f"?country={country}&language={lang}&age=99")
        data = fetch_json(url)
        if isinstance(data, list) and data and isinstance(data[0], dict) and data[0].get("name"):
            return parse_concept(data[0], country, lang)
    return None


def patches_site_lookup(title_id: str) -> dict | None:
    host = "prosperopatches.com" if title_id.startswith("PPSA") else "orbispatches.com"
    try:
        page = http_get(f"https://{host}/{title_id}").decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise LookupUnavailable(str(e)) from e
    except (urllib.error.URLError, OSError) as e:
        raise LookupUnavailable(str(e)) from e
    m = re.search(rf"<title>\s*{title_id}:\s*(.+?)\s*</title>", page, re.I | re.S)
    if not m:
        return None
    img = re.search(r'(?:twitter|og):image"\s+content="([^"]+)"', page)
    pub = re.search(r"Publisher</[^>]+>\s*<[^>]+>\s*([^<]+)<", page)
    return {"name": html.unescape(m.group(1)), "publisher": html.unescape(pub.group(1).strip()) if pub else "",
            "cover_url": img.group(1) if img else "", "store_url": f"https://{host}/{title_id}",
            "products": {}, "source": host}


def serialstation_lookup(title_id: str) -> dict | None:
    data = fetch_json(f"https://api.serialstation.com/v1/title-ids/{title_id}")
    if isinstance(data, dict) and data.get("name"):
        return {"name": data["name"], "products": {}, "source": "serialstation.com"}
    return None


def lookup_title(title_id: str, storefronts: list[tuple[str, str]]) -> dict | None:
    """Return title metadata (cached), None if unknown; raises LookupUnavailable if offline."""
    country, lang = storefronts[0]
    cache_path = os.path.join(CACHE_DIR, "meta", f"{title_id}_{country}_{lang}.json")
    try:
        with open(cache_path, encoding="utf-8") as f:
            cached = json.load(f)
        ttl = META_TTL_FOUND if cached.get("meta") else META_TTL_MISSING
        if time.time() - cached.get("time", 0) < ttl:
            return cached.get("meta")
    except (OSError, ValueError):
        pass

    meta, failures = None, 0
    for source in (lambda: sony_lookup(title_id, storefronts),
                   lambda: patches_site_lookup(title_id),
                   lambda: serialstation_lookup(title_id)):
        try:
            found = source()
        except LookupUnavailable:
            failures += 1
            continue
        if found:
            if meta is None:
                meta = found
            else:  # fill gaps (e.g. cover art) from a secondary source
                for k, v in found.items():
                    if v and not meta.get(k):
                        meta[k] = v
            if meta.get("cover_url"):
                break
    if meta is None and failures:
        raise LookupUnavailable("all sources failed")

    try:
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump({"time": time.time(), "meta": meta}, f)
    except OSError:
        pass
    return meta


def cached_image(url: str) -> str:
    if "image.api.playstation.com" in url and "?" not in url:
        url += "?w=440"
    ext = os.path.splitext(urllib.parse.urlparse(url).path)[1].lower() or ".img"
    path = os.path.join(CACHE_DIR, "img", hashlib.sha1(url.encode()).hexdigest() + ext)
    if os.path.isfile(path):
        return path
    data = http_get(url)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    with Image.open(tmp) as im:
        im.verify()
    os.replace(tmp, path)
    return path


# --------------------------------------------------------------------------- UI

@dataclass
class TitleEntry:
    title_id: str
    items: list[LocalItem] = field(default_factory=list)
    meta: dict | None = None
    status: str = "pending"  # pending / found / notfound / offline
    cover_path: str = ""
    thumb: ImageTk.PhotoImage | None = None

    @property
    def local_name(self) -> str:
        return next((i.local_name for i in self.items if i.local_name), "")

    @property
    def local_icon(self) -> str:
        return next((i.icon_path for i in self.items if i.icon_path), "")

    @property
    def name(self) -> str:
        return (self.meta or {}).get("name") or self.local_name or self.title_id

    @property
    def total_size(self) -> int:
        return sum(i.size or 0 for i in self.items)

    def version(self) -> str:
        for i in self.items:
            if i.version and item_type(i, self.meta) in ("Game folder", "Game PKG"):
                return i.version
        return next((i.version for i in self.items if i.version), "")

    def type_summary(self) -> str:
        counts = Counter(item_type(i, self.meta) for i in self.items)
        addons = counts.pop("Add-on PKG", 0)
        parts = [f"{t} ×{n}" if n > 1 else t for t, n in sorted(counts.items(), key=lambda kv: TYPE_ORDER.get(kv[0], 9))]
        text = ", ".join(parts)
        if addons:
            extra = f"{addons} add-on{'s' if addons > 1 else ''}"
            text = f"{text} + {extra}" if text else ("Add-on PKG" if addons == 1 else extra)
        return text


TYPE_ORDER = {"Game folder": 0, "Game PKG": 1, "exFAT image": 2, "FFPKG image": 3, "PFS image": 4,
              ARCHIVE_KIND: 5, "PKG": 6}


def item_type(item: LocalItem, meta: dict | None) -> str:
    if item.kind != "PKG":
        return item.kind
    category = (meta or {}).get("products", {}).get(item.content_id[7:]) if len(item.content_id) > 7 else None
    if category == "GAME" or APP_VERSION_RE.search(os.path.basename(item.path)):
        return "Game PKG"
    if category == "ADD_ON" or (item.size is not None and item.size < 100 * 1024 * 1024):
        return "Add-on PKG"
    if item.size is not None and item.size > 5 * 1024 ** 3:
        return "Game PKG"
    return "PKG"


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_NAME)
        self.configure(bg=BG)
        self.ui_scale = max(1.0, self.winfo_fpixels("1i") / 96)
        s = self.ui_scale
        self.geometry(f"{int(1440 * s)}x{int(880 * s)}")
        self.minsize(int(1000 * s), int(640 * s))
        self._icon = ImageTk.PhotoImage(make_app_icon(64))
        self.iconphoto(True, self._icon)

        self.settings = load_settings()
        self.queue: queue.Queue = queue.Queue()
        self.executor = ThreadPoolExecutor(max_workers=6)
        self.titles: dict[str, TitleEntry] = {}
        self.order: list[str] = []
        self.child_items: dict[str, LocalItem] = {}
        self.scan_id = 0
        self.cancel = threading.Event()
        self.scanning = False
        self.lookups_total = 0
        self.lookups_done = 0
        self.sort_col: str | None = None
        self.sort_rev = False
        self.selected: tuple[str, LocalItem | None] | None = None

        self.thumb_px = int(48 * s)
        self.cover_px = int(300 * s)
        self.placeholder_thumb = ImageTk.PhotoImage(make_placeholder(self.thumb_px))
        self.placeholder_cover = ImageTk.PhotoImage(make_placeholder(self.cover_px))
        self._cover_img = None
        self.update_info: dict | None = None
        self.update_busy = False

        self._init_style()
        self._build()
        self._show_details(None, None)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(80, self._poll)
        if self.settings.get("auto_update", True):
            self.after(1500, lambda: self.check_for_updates(manual=False))

    # ----- layout

    def _init_style(self):
        s = self.ui_scale
        st = ttk.Style(self)
        st.theme_use("clam")
        base = ("Segoe UI", 10)
        st.configure(".", background=BG, foreground=FG, fieldbackground=FIELD, font=base,
                     bordercolor=FIELD, lightcolor=FIELD, darkcolor=FIELD, troughcolor=BG,
                     insertcolor=FG, selectbackground=SELECT, selectforeground=FG)
        st.configure("TFrame", background=BG)
        st.configure("Panel.TFrame", background=PANEL)
        st.configure("TLabel", background=BG, foreground=FG)
        st.configure("Muted.TLabel", background=BG, foreground=MUTED)
        st.configure("Link.TLabel", background=BG, foreground="#6fb2ff")
        st.configure("Dlg.TFrame", background=PANEL)
        st.configure("Dlg.TLabel", background=PANEL, foreground=FG)
        st.configure("DlgTitle.TLabel", background=PANEL, foreground=FG, font=("Segoe UI Semibold", 13))
        st.configure("Dlg.TCheckbutton", background=PANEL, foreground=MUTED, indicatorbackground=FIELD,
                     indicatorforeground=FG)
        st.map("Dlg.TCheckbutton", background=[("active", PANEL)], indicatorbackground=[("selected", ACCENT)])
        st.configure("PTitle.TLabel", background=PANEL, foreground=FG, font=("Segoe UI Semibold", 16))
        st.configure("PSub.TLabel", background=PANEL, foreground=MUTED, font=("Segoe UI", 10))
        st.configure("PKey.TLabel", background=PANEL, foreground=MUTED, font=("Segoe UI", 9))
        st.configure("PVal.TLabel", background=PANEL, foreground=FG, font=("Segoe UI", 9))
        st.configure("TButton", background=FIELD, foreground=FG, borderwidth=0, padding=(12, 5), focusthickness=0)
        st.map("TButton", background=[("active", "#2a3240"), ("disabled", PANEL)], foreground=[("disabled", MUTED)])
        st.configure("Accent.TButton", background=ACCENT, foreground="white", font=("Segoe UI Semibold", 10))
        st.map("Accent.TButton", background=[("active", ACCENT_HOVER)])
        st.configure("TEntry", padding=5)
        st.configure("TSpinbox", padding=4, arrowcolor=FG, arrowsize=int(12 * s), background=FIELD)
        st.configure("TCombobox", padding=4, arrowcolor=FG, background=FIELD)
        st.map("TCombobox", fieldbackground=[("readonly", FIELD)], foreground=[("readonly", FG)],
               selectbackground=[("readonly", FIELD)], selectforeground=[("readonly", FG)])
        self.option_add("*TCombobox*Listbox.background", FIELD)
        self.option_add("*TCombobox*Listbox.foreground", FG)
        self.option_add("*TCombobox*Listbox.selectBackground", SELECT)
        st.configure("Treeview", background=BG, fieldbackground=BG, foreground=FG, borderwidth=0,
                     rowheight=int(56 * s))
        st.map("Treeview", background=[("selected", SELECT)], foreground=[("selected", FG)])
        st.configure("Treeview.Heading", background=PANEL, foreground=MUTED, relief="flat",
                     font=("Segoe UI Semibold", 9), padding=(6, 6))
        st.map("Treeview.Heading", background=[("active", FIELD)])
        st.configure("Vertical.TScrollbar", background=FIELD, arrowcolor=MUTED, borderwidth=0)
        st.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor=FIELD, borderwidth=0,
                     thickness=int(6 * s))
        st.configure("TPanedwindow", background=BG)

    def _build(self):
        s = self.ui_scale
        bar = ttk.Frame(self, padding=(12, 10))
        bar.pack(fill="x")
        ttk.Label(bar, text="Folder").pack(side="left")
        self.folder_var = tk.StringVar(value=self.settings.get("folder", "D:\\"))
        folder_entry = ttk.Entry(bar, textvariable=self.folder_var, width=44)
        folder_entry.pack(side="left", padx=(6, 4))
        folder_entry.bind("<Return>", lambda e: self.start_scan())
        ttk.Button(bar, text="Browse…", command=self.browse).pack(side="left")
        ttk.Label(bar, text="Depth").pack(side="left", padx=(14, 4))
        self.depth_var = tk.StringVar(value=str(self.settings.get("depth", 4)))
        ttk.Spinbox(bar, from_=0, to=12, width=3, textvariable=self.depth_var).pack(side="left")
        ttk.Label(bar, text="Store").pack(side="left", padx=(14, 4))
        names = [n for n, _, _ in STOREFRONTS]
        self.store_var = tk.StringVar(value=self.settings.get("store") if self.settings.get("store") in names else names[0])
        ttk.Combobox(bar, textvariable=self.store_var, values=names, state="readonly", width=22).pack(side="left")
        self.scan_btn = ttk.Button(bar, text="Scan", style="Accent.TButton", command=self.toggle_scan)
        self.scan_btn.pack(side="left", padx=(14, 0))
        ttk.Button(bar, text="Export CSV", command=self.export_csv).pack(side="right")
        self.filter_var = tk.StringVar()
        self.filter_var.trace_add("write", lambda *a: self.apply_view())
        ttk.Entry(bar, textvariable=self.filter_var, width=22).pack(side="right", padx=(4, 12))
        ttk.Label(bar, text="Filter").pack(side="right")

        status = ttk.Frame(self, padding=(12, 6))
        status.pack(side="bottom", fill="x")
        self.status_var = tk.StringVar(value="Choose a folder and press Scan.")
        ttk.Label(status, textvariable=self.status_var, style="Muted.TLabel").pack(side="left")
        self.update_lbl = ttk.Label(status, text=f"v{APP_VERSION}  ·  Check for updates", style="Link.TLabel",
                                    cursor="hand2")
        self.update_lbl.pack(side="right", padx=(16, 0))
        self.update_lbl.bind("<Button-1>", lambda e: self._on_update_link())
        self.progress = ttk.Progressbar(status, length=int(220 * s), mode="determinate")
        self.progress.pack(side="right")

        pane = ttk.PanedWindow(self, orient="horizontal")
        pane.pack(fill="both", expand=True)
        left = ttk.Frame(pane)
        right = ttk.Frame(pane, style="Panel.TFrame", padding=(int(18 * s), int(16 * s)))
        pane.add(left, weight=1)
        pane.add(right, weight=0)

        cols = [("title_id", "Title ID", 90, "w"), ("type", "Type", 215, "w"), ("version", "Version", 80, "w"),
                ("size", "Size", 75, "e"), ("publisher", "Publisher", 160, "w"), ("release", "Released", 85, "w")]
        self.headings = {"name": "Title", **{key: text for key, text, _, _ in cols}}
        self.tree = ttk.Treeview(left, columns=[c[0] for c in cols], show="tree headings", selectmode="browse")
        self.tree.heading("#0", text="Title", anchor="w", command=lambda: self.sort_by("name"))
        self.tree.column("#0", width=int(270 * s), minwidth=int(200 * s), stretch=True)
        for key, text, width, anchor in cols:
            self.tree.heading(key, text=text, anchor=anchor, command=lambda k=key: self.sort_by(k))
            self.tree.column(key, width=int(width * s), anchor=anchor, stretch=False)
        self.tree.tag_configure("child", foreground=MUTED)
        vsb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Double-1>", lambda e: self.open_location())

        # Details panel
        wrap = int(380 * s)
        self.cover_lbl = tk.Label(right, bg=PANEL, bd=0, image=self.placeholder_cover)
        self.cover_lbl.pack(anchor="w")
        self.name_lbl = ttk.Label(right, style="PTitle.TLabel", wraplength=wrap, justify="left")
        self.name_lbl.pack(anchor="w", pady=(int(12 * s), 0))
        self.sub_lbl = ttk.Label(right, style="PSub.TLabel", wraplength=wrap, justify="left")
        self.sub_lbl.pack(anchor="w", pady=(2, int(10 * s)))

        grid = ttk.Frame(right, style="Panel.TFrame")
        grid.pack(anchor="w", fill="x")
        self.fields: dict[str, tk.StringVar] = {}
        self.field_rows: dict[str, tuple[ttk.Label, ttk.Label]] = {}
        for i, key in enumerate(["Released", "Genre", "Rating", "Players", "Edition", "User score",
                                 "Local version", "Required FW", "Local files", "Location", "Contents", "Source"]):
            var = tk.StringVar()
            k = ttk.Label(grid, text=key, style="PKey.TLabel")
            v = ttk.Label(grid, textvariable=var, style="PVal.TLabel", wraplength=int(285 * s), justify="left")
            k.grid(row=i, column=0, sticky="nw", padx=(0, 12), pady=1)
            v.grid(row=i, column=1, sticky="nw", pady=1)
            self.fields[key] = var
            self.field_rows[key] = (k, v)

        # Buttons are packed before the description so they keep their space when the panel is short.
        btns = ttk.Frame(right, style="Panel.TFrame")
        btns.pack(fill="x", side="bottom")
        self.desc = tk.Text(right, height=3, width=1, wrap="word", bg=PANEL, fg=FG, bd=0, highlightthickness=0,
                            relief="flat", font=("Segoe UI", 9), padx=0, pady=0, cursor="arrow")
        self.desc.pack(fill="both", expand=True, pady=(int(10 * s), int(10 * s)))
        self.desc.configure(state="disabled")
        self.open_btn = ttk.Button(btns, text="Open location", command=self.open_location)
        self.open_btn.pack(side="left")
        self.store_btn = ttk.Button(btns, text="View in store", command=self.open_store)
        self.store_btn.pack(side="left", padx=6)
        self.copy_btn = ttk.Button(btns, text="Copy ID", command=self.copy_id)
        self.copy_btn.pack(side="left")

        # Keep text wrapped to the panel's actual width, and give the panel a sensible starting width.
        self.key_col_px = max(self.field_rows[k][0].winfo_reqwidth() for k in self.field_rows) + 12
        right.bind("<Configure>", self._on_panel_resize)
        self.after(100, lambda: pane.sashpos(0, max(int(500 * s), self.winfo_width() - int(430 * s))))

    def _on_panel_resize(self, event):
        inner = event.width - int(36 * self.ui_scale)
        self.name_lbl.configure(wraplength=inner)
        self.sub_lbl.configure(wraplength=inner)
        for _, value in self.field_rows.values():
            value.configure(wraplength=max(100, inner - self.key_col_px))

    # ----- scanning

    def browse(self):
        path = filedialog.askdirectory(initialdir=self.folder_var.get() or "D:\\", title="Choose a folder to scan")
        if path:
            self.folder_var.set(os.path.normpath(path))
            self.start_scan()

    def toggle_scan(self):
        if self.scanning:
            self.cancel.set()
            self.scanning = False
            self.scan_btn.configure(text="Scan")
            self._update_status("Scan stopped.")
        else:
            self.start_scan()

    def _storefronts(self, content_id: str) -> list[tuple[str, str]]:
        pref = next(((c, l) for n, c, l in STOREFRONTS if n == self.store_var.get()), ("US", "en"))
        out = [pref]
        for sf in (REGION_BY_PREFIX.get(content_id[:2].upper()) if content_id else None,
                   ("US", "en"), ("GB", "en"), ("JP", "ja")):
            if sf and sf not in out:
                out.append(sf)
        return out

    def start_scan(self):
        root = self.folder_var.get().strip().strip('"')
        if re.fullmatch(r"[A-Za-z]:", root):
            root += "\\"
        if not os.path.isdir(root):
            messagebox.showerror(APP_NAME, f"Folder not found:\n{root}")
            return
        try:
            depth = max(0, min(12, int(self.depth_var.get())))
        except ValueError:
            depth = 4
        self.settings.update(folder=root, depth=depth, store=self.store_var.get())
        save_settings(self.settings)

        self.cancel.set()
        self.cancel = threading.Event()
        self.scan_id += 1
        self.tree.delete(*self.tree.get_children())
        self.titles.clear()
        self.order.clear()
        self.child_items.clear()
        self.lookups_total = self.lookups_done = 0
        self.selected = None
        self._show_details(None, None)
        self.scanning = True
        self.scan_btn.configure(text="Stop")
        self._update_status()
        threading.Thread(target=self._scan_worker, args=(self.scan_id, root, depth, self.cancel), daemon=True).start()

    def _scan_worker(self, sid: int, root: str, depth: int, cancel: threading.Event):
        try:
            Scanner(root, depth,
                    emit=lambda item: self.queue.put(("item", sid, item)),
                    on_update=lambda item: self.queue.put(("refresh", sid, item.title_id)),
                    cancel=cancel).run()
        except Exception as e:  # keep the UI alive whatever the filesystem throws at us
            self.queue.put(("error", sid, str(e)))
        self.queue.put(("scan_done", sid))

    def _lookup_worker(self, sid: int, tid: str, storefronts: list[tuple[str, str]]):
        if sid != self.scan_id:
            return
        meta, cover = None, ""
        try:
            meta = lookup_title(tid, storefronts)
            status = "found" if meta else "notfound"
        except LookupUnavailable:
            status = "offline"
        except Exception:
            status = "notfound"
        if meta and meta.get("cover_url"):
            try:
                cover = cached_image(meta["cover_url"])
            except Exception:
                cover = ""
        self.queue.put(("meta", sid, tid, meta, status, cover))

    # ----- queue handling

    def _poll(self):
        try:
            for _ in range(300):
                self._handle(self.queue.get_nowait())
        except queue.Empty:
            pass
        self.after(80, self._poll)

    def _handle(self, msg):
        kind, sid, *rest = msg
        if kind.startswith("upd_"):
            self._handle_update(kind, *rest)
            return
        if sid != self.scan_id:
            return
        if kind == "item":
            self._add_item(rest[0])
        elif kind == "refresh":
            tid = rest[0]
            entry = self.titles[tid]
            if entry.thumb is None:
                self._set_thumb(entry)
            self._refresh_title(tid)
            if self.selected and self.selected[0] == tid:
                self._show_details(tid, self.selected[1])
            self._update_status()
        elif kind == "meta":
            tid, meta, status, cover = rest
            entry = self.titles[tid]
            entry.meta, entry.status, entry.cover_path = meta, status, cover
            self.lookups_done += 1
            self._set_thumb(entry)
            self._refresh_title(tid)
            self._apply_filter_one(tid)
            if self.selected and self.selected[0] == tid:
                self._show_details(tid, self.selected[1])
            self._update_status()
        elif kind == "scan_done":
            self.scanning = False
            self.scan_btn.configure(text="Scan")
            if self.sort_col:
                self.apply_view()
            self._update_status()
        elif kind == "error":
            messagebox.showerror(APP_NAME, f"Scan error:\n{rest[0]}")

    def _add_item(self, item: LocalItem):
        tid = item.title_id
        entry = self.titles.get(tid)
        if entry is None:
            entry = TitleEntry(tid)
            self.titles[tid] = entry
            self.order.append(tid)
            self.tree.insert("", "end", iid=tid, image=self.placeholder_thumb, open=False)
            self.lookups_total += 1
            self.executor.submit(self._lookup_worker, self.scan_id, tid, self._storefronts(item.content_id))
        entry.items.append(item)
        iid = f"{tid}|{len(entry.items) - 1}"
        self.child_items[iid] = item
        self.tree.insert(tid, "end", iid=iid, text="   " + os.path.basename(item.path.rstrip("\\/")), tags=("child",))
        if entry.thumb is None and item.icon_path:
            self._set_thumb(entry)
        self._refresh_title(tid)
        self._apply_filter_one(tid)
        self._update_status()

    def _set_thumb(self, entry: TitleEntry):
        for path in (entry.cover_path, entry.local_icon):
            if not path:
                continue
            try:
                with Image.open(path) as im:
                    entry.thumb = ImageTk.PhotoImage(square_fit(im, self.thumb_px))
                self.tree.item(entry.title_id, image=entry.thumb)
                return
            except Exception:
                continue

    def _refresh_title(self, tid: str):
        entry = self.titles[tid]
        meta = entry.meta or {}
        name = entry.name
        if entry.status == "pending":
            name += "   (looking up…)"
        elif entry.status == "offline" and not entry.meta:
            name += "   (offline)"
        self.tree.item(tid, text="  " + name, values=(
            tid, entry.type_summary(), entry.version(), fmt_size(entry.total_size) if entry.items else "",
            meta.get("publisher", ""), meta.get("release", "")))
        for i, item in enumerate(entry.items):
            self.tree.item(f"{tid}|{i}", values=("", item_type(item, entry.meta), item.version,
                                                 fmt_size(item.size), "", ""))

    def _update_status(self, prefix: str = ""):
        files = sum(len(e.items) for e in self.titles.values())
        total = sum(e.total_size for e in self.titles.values())
        parts = [prefix] if prefix else []
        parts.append(f"{len(self.titles)} titles · {files} files · {fmt_size(total)}")
        if self.scanning:
            parts.append("scanning…")
        if self.lookups_total:
            parts.append(f"lookups {self.lookups_done}/{self.lookups_total}")
            offline = sum(1 for e in self.titles.values() if e.status == "offline")
            if offline:
                parts.append(f"{offline} couldn't be looked up (offline?)")
        self.status_var.set("  ·  ".join(parts))
        self.progress.configure(maximum=max(1, self.lookups_total), value=self.lookups_done)

    # ----- sorting & filtering

    def _sort_key(self, entry: TitleEntry):
        meta = entry.meta or {}
        return {
            "name": lambda: entry.name.lower(),
            "title_id": lambda: entry.title_id,
            "type": lambda: entry.type_summary(),
            "version": lambda: entry.version(),
            "size": lambda: entry.total_size,
            "publisher": lambda: (meta.get("publisher") or "").lower(),
            "release": lambda: meta.get("release") or "",
        }[self.sort_col]()

    def sort_by(self, col: str):
        self.sort_rev = (not self.sort_rev) if self.sort_col == col else False
        self.sort_col = col
        for key, text in self.headings.items():
            arrow = (" ▼" if self.sort_rev else " ▲") if key == col else ""
            self.tree.heading("#0" if key == "name" else key, text=text + arrow)
        self.apply_view()

    def _matches(self, entry: TitleEntry) -> bool:
        q = self.filter_var.get().strip().lower()
        if not q:
            return True
        meta = entry.meta or {}
        hay = " ".join([entry.name, entry.title_id, meta.get("publisher", ""), meta.get("genres", "")]
                       + [i.path for i in entry.items] + [i.kind for i in entry.items]).lower()
        return all(word in hay for word in q.split())

    def _apply_filter_one(self, tid: str):
        attached = tid in self.tree.get_children("")
        if self._matches(self.titles[tid]):
            if not attached:
                self.apply_view()
        elif attached:
            self.tree.detach(tid)

    def apply_view(self):
        entries = [self.titles[t] for t in self.order]
        if self.sort_col:
            entries.sort(key=self._sort_key, reverse=self.sort_rev)
        index = 0
        for entry in entries:
            if self._matches(entry):
                self.tree.move(entry.title_id, "", index)
                index += 1
            else:
                self.tree.detach(entry.title_id)

    # ----- details panel

    def _on_select(self, _event=None):
        sel = self.tree.selection()
        if not sel:
            return
        iid = sel[0]
        if "|" in iid:
            tid, item = iid.split("|")[0], self.child_items.get(iid)
        else:
            tid, item = iid, None
        self.selected = (tid, item)
        self._show_details(tid, item)

    def _show_details(self, tid: str | None, item: LocalItem | None):
        entry = self.titles.get(tid) if tid else None
        for var in self.fields.values():
            var.set("")
        self.desc.configure(state="normal")
        self.desc.delete("1.0", "end")
        if entry is None:
            self.cover_lbl.configure(image=self.placeholder_cover)
            self.name_lbl.configure(text="No game selected")
            self.sub_lbl.configure(text="Scan a folder, then pick a game from the list.")
            self.desc.configure(state="disabled")
            for b in (self.open_btn, self.store_btn, self.copy_btn):
                b.state(["disabled"])
            self._sync_field_visibility()
            return

        meta = entry.meta or {}
        self._cover_img = None
        for path in (entry.cover_path, entry.local_icon):
            if path:
                try:
                    with Image.open(path) as im:
                        self._cover_img = ImageTk.PhotoImage(square_fit(im, self.cover_px))
                    break
                except Exception:
                    pass
        self.cover_lbl.configure(image=self._cover_img or self.placeholder_cover)
        self.name_lbl.configure(text=entry.name)
        self.sub_lbl.configure(text="  ·  ".join(p for p in (entry.title_id, meta.get("publisher")) if p))

        focus = item or next((i for i in entry.items if item_type(i, entry.meta) in ("Game folder", "Game PKG")),
                             entry.items[0] if entry.items else None)
        rating = meta.get("rating", "")
        if meta.get("rating_details"):
            rating += f" — {meta['rating_details']}"
        status_text = {"pending": "Looking up…", "notfound": "Not found online (local info only)",
                       "offline": "Lookup failed — check your internet connection"}.get(entry.status)
        self.fields["Released"].set(meta.get("release", ""))
        self.fields["Genre"].set(meta.get("genres", ""))
        self.fields["Rating"].set(rating)
        self.fields["Players"].set(meta.get("players", ""))
        self.fields["Edition"].set(meta.get("edition", ""))
        self.fields["User score"].set(meta.get("stars", ""))
        self.fields["Local version"].set(focus.version if focus else "")
        self.fields["Required FW"].set(next((i.firmware for i in entry.items if i.firmware), ""))
        self.fields["Local files"].set(f"{entry.type_summary()}  ({fmt_size(entry.total_size)})")
        self.fields["Location"].set(focus.path if focus else "")
        self.fields["Contents"].set(focus.note if focus else "")
        self.fields["Source"].set(status_text or meta.get("source", ""))
        self.desc.insert("1.0", meta.get("description", ""))
        self.desc.configure(state="disabled")
        self.open_btn.state(["!disabled"] if focus else ["disabled"])
        self.store_btn.state(["!disabled"] if meta.get("store_url") else ["disabled"])
        self.copy_btn.state(["!disabled"])
        self._sync_field_visibility()

    def _sync_field_visibility(self):
        for key, var in self.fields.items():
            for w in self.field_rows[key]:
                if var.get():
                    w.grid()
                else:
                    w.grid_remove()

    # ----- actions

    def _focus_item(self) -> LocalItem | None:
        if not self.selected:
            return None
        tid, item = self.selected
        entry = self.titles.get(tid)
        if item or not entry:
            return item
        return next((i for i in entry.items if item_type(i, entry.meta) in ("Game folder", "Game PKG")),
                    entry.items[0] if entry.items else None)

    def open_location(self):
        item = self._focus_item()
        if item and os.path.exists(item.path):
            subprocess.Popen(f'explorer /select,"{os.path.normpath(item.path)}"')

    def open_store(self):
        if self.selected:
            url = ((self.titles.get(self.selected[0]) or TitleEntry("")).meta or {}).get("store_url")
            if url:
                webbrowser.open(url)

    def copy_id(self):
        if self.selected:
            self.clipboard_clear()
            self.clipboard_append(self.selected[0])
            self._update_status(f"Copied {self.selected[0]}")

    def export_csv(self):
        if not self.titles:
            messagebox.showinfo(APP_NAME, "Nothing to export yet — run a scan first.")
            return
        path = filedialog.asksaveasfilename(title="Export library", defaultextension=".csv",
                                            initialfile="ps5_library.csv", filetypes=[("CSV file", "*.csv")])
        if not path:
            return
        header = ["Title", "Title ID", "Content ID", "Type", "Version", "Size (bytes)", "Size", "Publisher",
                  "Released", "Genre", "Rating", "Required FW", "Path", "Store URL", "Contents"]
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                w.writerow(header)
                for tid in self.order:
                    entry = self.titles[tid]
                    meta = entry.meta or {}
                    for item in entry.items:
                        w.writerow([entry.name, tid, item.content_id, item_type(item, entry.meta), item.version,
                                    item.size or "", fmt_size(item.size), meta.get("publisher", ""),
                                    meta.get("release", ""), meta.get("genres", ""), meta.get("rating", ""),
                                    item.firmware, item.path, meta.get("store_url", ""), item.note])
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Couldn't write the file:\n{e}")
            return
        self._update_status(f"Exported to {path}")

    # ----- updates

    def _on_update_link(self):
        if self.update_info:
            self._show_update_dialog(self.update_info)
        else:
            self.check_for_updates(manual=True)

    def _reset_update_label(self):
        if self.update_info:
            self.update_lbl.configure(text=f"Update available: v{self.update_info['version']}")
        else:
            self.update_lbl.configure(text=f"v{APP_VERSION}  ·  Check for updates")

    def check_for_updates(self, manual: bool):
        if self.update_busy:
            return
        self.update_busy = True
        self.update_lbl.configure(text="Checking for updates…")
        threading.Thread(target=self._update_check_worker, args=(manual,), daemon=True).start()

    def _update_check_worker(self, manual: bool):
        try:
            self.queue.put(("upd_checked", None, fetch_latest_release(), "", manual))
        except Exception as e:
            self.queue.put(("upd_checked", None, None, str(e), manual))

    def _download_worker(self, info: dict):
        last = [-1]

        def progress(done, total):
            pct = done * 100 // total if total else -1
            if pct != last[0]:
                last[0] = pct
                self.queue.put(("upd_progress", None, pct))
        try:
            self.queue.put(("upd_ready", None, download_update(info, progress)))
        except Exception as e:
            self.queue.put(("upd_failed", None, str(e)))

    def _handle_update(self, kind: str, *args):
        if kind == "upd_checked":
            info, error, manual = args
            self.update_busy = False
            if info and parse_version(info["version"]) > parse_version(APP_VERSION):
                self.update_info = info
                self._reset_update_label()
                if manual or info["version"] != self.settings.get("skip_version"):
                    self._show_update_dialog(info)
                return
            self._reset_update_label()
            if manual and error:
                messagebox.showwarning(APP_NAME, f"Couldn't check for updates:\n{error}")
            elif manual:
                messagebox.showinfo(APP_NAME, f"You're on the latest version (v{APP_VERSION}).")
        elif kind == "upd_progress":
            pct = args[0]
            self.update_lbl.configure(text=f"Downloading update… {pct}%" if pct >= 0 else "Downloading update…")
        elif kind == "upd_ready":
            path = args[0]
            self.update_lbl.configure(text="Installing update…")
            if launch_installer(path):
                self._on_close()
                return
            self.update_busy = False
            self._reset_update_label()
            messagebox.showwarning(APP_NAME, f"The update was downloaded but the installer didn't start.\n"
                                             f"You can run it yourself:\n{path}")
        elif kind == "upd_failed":
            self.update_busy = False
            self._reset_update_label()
            messagebox.showerror(APP_NAME, f"The update couldn't be downloaded:\n{args[0]}")

    def install_update(self, info: dict):
        if not getattr(sys, "frozen", False):  # running from source: nothing to replace, just show the release
            webbrowser.open(info["page"] or f"https://github.com/{UPDATE_REPO}/releases/latest")
            return
        if self.update_busy:
            return
        self.update_busy = True
        self.update_lbl.configure(text="Downloading update…")
        threading.Thread(target=self._download_worker, args=(info,), daemon=True).start()

    def _show_update_dialog(self, info: dict):
        existing = getattr(self, "_update_dlg", None)
        if existing is not None and existing.winfo_exists():
            existing.lift()
            return
        s = self.ui_scale
        dlg = tk.Toplevel(self)
        self._update_dlg = dlg
        dlg.title("Update available")
        dlg.configure(bg=PANEL)
        dlg.transient(self)
        dlg.resizable(False, False)
        body = ttk.Frame(dlg, style="Dlg.TFrame", padding=int(20 * s))
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=f"Version {info['version']} is available", style="DlgTitle.TLabel").pack(anchor="w")
        ttk.Label(body, style="Dlg.TLabel", wraplength=int(440 * s), justify="left",
                  text=f"You have version {APP_VERSION}. The update downloads and installs by itself, "
                       f"then the app restarts.").pack(anchor="w", pady=(4, 10))
        if info["notes"]:
            notes = tk.Text(body, height=8, width=62, wrap="word", bg=FIELD, fg=FG, bd=0, highlightthickness=0,
                            font=("Segoe UI", 9), padx=8, pady=6)
            notes.insert("1.0", info["notes"])
            notes.configure(state="disabled")
            notes.pack(fill="both", pady=(0, 10))
        auto = tk.BooleanVar(value=self.settings.get("auto_update", True))
        ttk.Checkbutton(body, text="Check for updates when the app starts", variable=auto,
                        style="Dlg.TCheckbutton").pack(anchor="w", pady=(0, 14))

        def close(action: str):
            self.settings["auto_update"] = auto.get()
            if action == "skip":
                self.settings["skip_version"] = info["version"]
            save_settings(self.settings)
            dlg.grab_release()
            dlg.destroy()
            if action == "install":
                self.install_update(info)

        btns = ttk.Frame(body, style="Dlg.TFrame")
        btns.pack(fill="x")
        install_text = "Update now" if getattr(sys, "frozen", False) else "Open download page"
        ttk.Button(btns, text=install_text, style="Accent.TButton", command=lambda: close("install")).pack(side="right")
        ttk.Button(btns, text="Later", command=lambda: close("later")).pack(side="right", padx=6)
        ttk.Button(btns, text="Skip this version", command=lambda: close("skip")).pack(side="left")
        dlg.protocol("WM_DELETE_WINDOW", lambda: close("later"))
        dlg.update_idletasks()
        x = self.winfo_rootx() + (self.winfo_width() - dlg.winfo_reqwidth()) // 2
        y = self.winfo_rooty() + (self.winfo_height() - dlg.winfo_reqheight()) // 3
        dlg.geometry(f"+{max(0, x)}+{max(0, y)}")
        dlg.grab_set()

    def _on_close(self):
        self.cancel.set()
        self.executor.shutdown(wait=False, cancel_futures=True)
        self.destroy()


def main():
    if "--version" in sys.argv:
        print(APP_VERSION)
        return
    if "--make-icon" in sys.argv:
        out = sys.argv[sys.argv.index("--make-icon") + 1]
        make_app_icon(256).save(out, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
        return
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    App().mainloop()


if __name__ == "__main__":
    main()
