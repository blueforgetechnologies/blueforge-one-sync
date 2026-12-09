"""Names that never sync, in either direction.

Half-written and lock files that programs make while they save (Office's
"~$Report.docx", LibreOffice's ".~lock.", browser downloads still on their
way, GNOME's ".goutputstream-") and the system's own clutter. Sending them
would put broken copies in the cloud and, worse, a temp file that vanishes a
second later would turn into a delete on the other side.

The rule is applied on both sides: a cloud file with such a name is left
alone (never downloaded, never deleted).
"""

from __future__ import annotations

FILE_PREFIXES = (
    ".goutputstream-",   # GLib/GNOME atomic save temp
    "~$",                # Microsoft Office owner file
    ".~lock.",           # LibreOffice lock file
    ".#",                # Emacs lock link
    ".bfsync",           # this app's own working files
    ".fuse_hidden",
    ".nfs",
    "._",                # macOS resource forks on USB drives and shares
)
FILE_SUFFIXES = (
    ".part", ".crdownload", ".partial", ".download", ".tmp", ".temp",
    ".swp", ".swo", ".swx", ".kate-swp", "~",
)
FILE_NAMES = {
    ".DS_Store", "Thumbs.db", "thumbs.db", "desktop.ini", "Desktop.ini",
    ".directory", ".keep", "Icon\r", ".localized",
}
DIR_NAMES = {
    ".trash", ".versions", ".Trash", ".git", ".cache",
    "$RECYCLE.BIN", "System Volume Information", ".Spotlight-V100",
    ".fseventsd", ".TemporaryItems", ".DocumentRevisions-V100",
}
DIR_PREFIXES = (".Trash-", ".bfsync")


def ignored_name(name: str) -> bool:
    if not name or name in (".", ".."):
        return True
    if name in FILE_NAMES:
        return True
    if name.startswith(FILE_PREFIXES):
        return True
    return name.lower().endswith(FILE_SUFFIXES)


def ignored_dir(name: str) -> bool:
    return name in DIR_NAMES or name.startswith(DIR_PREFIXES)


def ignored(rel: str) -> bool:
    """True when this sync-relative file path (a/b/c.pdf) is never synced."""
    parts = rel.split("/")
    if any(ignored_dir(p) or p in ("", ".", "..") for p in parts[:-1]):
        return True
    return ignored_name(parts[-1])


def ignored_folder(rel: str) -> bool:
    """True when this sync-relative folder path is never synced."""
    return any(ignored_dir(p) or p in ("", ".", "..") for p in rel.split("/"))
