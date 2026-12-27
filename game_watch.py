"""Spot a running game that is not writing a journal.

Two games started in the same second under one Windows account can end up
sharing a journal file name, leaving one of them unrecorded.
"""
import ctypes
import glob
import logging
import os
import re
import sys
import time
from ctypes import wintypes

logger = logging.getLogger("EDLogisticsWebView2.game_watch")

GAME_EXE = "elitedangerous64.exe"
GRACE_SEC = 120  # a starting game needs a while to open its journal
JOURNAL_DIR = os.path.join("Saved Games", "Frontier Developments", "Elite Dangerous")
_STAMP = re.compile(r"^Journal\.(.+?)\.\d+\.log$")


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
    ]


def running_games():
    """[{pid, started, profile}] for each game; profile is None if Windows will not say whose it is."""
    if sys.platform != "win32":
        return []
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.Process32FirstW.argtypes = k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    adv.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                        ctypes.POINTER(wintypes.DWORD)]
    adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]

    def profile_of(process):
        token = wintypes.HANDLE()
        if not adv.OpenProcessToken(process, 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
            return None
        try:
            buf = ctypes.create_string_buffer(256)
            size = wintypes.DWORD()
            if not adv.GetTokenInformation(token, 1, buf, len(buf), ctypes.byref(size)):  # TokenUser
                return None
            text = wintypes.LPWSTR()
            if not adv.ConvertSidToStringSidW(ctypes.c_void_p.from_buffer(buf), ctypes.byref(text)):
                return None
            sid = text.value
            k32.LocalFree(text)
        finally:
            k32.CloseHandle(token)
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                rf"SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList\{sid}") as key:
                return os.path.expandvars(winreg.QueryValueEx(key, "ProfileImagePath")[0])
        except OSError:
            return None

    games = []
    snapshot = k32.CreateToolhelp32Snapshot(0x2, 0)  # processes
    if snapshot == wintypes.HANDLE(-1).value:
        return games
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        more = k32.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            if entry.szExeFile.lower() == GAME_EXE:
                game = {"pid": entry.th32ProcessID, "started": None, "profile": None}
                process = k32.OpenProcess(0x1000, False, entry.th32ProcessID)  # query limited
                if process:
                    times = [wintypes.FILETIME() for _ in range(4)]
                    if k32.GetProcessTimes(process, *[ctypes.byref(t) for t in times]):
                        ticks = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
                        game["started"] = ticks / 1e7 - 11644473600
                    game["profile"] = profile_of(process)
                    k32.CloseHandle(process)
                games.append(game)
            more = k32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snapshot)
    return games


def open_journals(folder):
    """[(created, commander)] for journals in the folder that have not been shut down."""
    sessions = {}
    for path in sorted(glob.glob(os.path.join(folder, "Journal.*.log"))):
        match = _STAMP.match(os.path.basename(path))
        if match:
            sessions.setdefault(match.group(1), []).append(path)
    out = []
    for parts in sessions.values():
        try:
            info = os.stat(parts[0])
            created = getattr(info, "st_birthtime", info.st_ctime)
            if time.time() - os.path.getmtime(parts[-1]) > 2 * 86400:
                continue
            with open(parts[-1], "rb") as handle:
                handle.seek(max(0, os.path.getsize(parts[-1]) - 600))
                if b'"event":"Shutdown"' in handle.read():
                    continue
            name = ""
            with open(parts[0], "r", encoding="utf-8", errors="ignore") as handle:
                for _, line in zip(range(200), handle):
                    found = re.search(r'"event":"Commander".*?"Name":"([^"]*)"', line)
                    if found:
                        name = found.group(1)
                        break
            out.append((created, name))
        except OSError as exc:
            logger.debug("Could not read %s: %s", parts[0], exc)
    return out


def unrecorded(starts, journals, now):
    """How many of these game start times have no journal of their own."""
    free = sorted(created for created, _name in journals)
    missing = 0
    # Latest start first: it has the fewest journals it could own.
    for started in sorted(starts, reverse=True):
        index = next((i for i, created in enumerate(free) if created >= started - 5), None)
        if index is not None:
            free.pop(index)
        elif now - started >= GRACE_SEC:
            missing += 1
    return missing


def check(now=None):
    """One warning per Windows account with a game that is not writing a journal."""
    now = now or time.time()
    by_profile = {}
    for game in running_games():
        if game["profile"] and game["started"]:
            by_profile.setdefault(game["profile"], []).append(game["started"])
        else:
            logger.debug("Game pid %s cannot be checked (owner or start time unavailable)", game["pid"])
    warnings = []
    for profile, starts in by_profile.items():
        folder = os.path.join(profile, JOURNAL_DIR)
        if not os.path.isdir(folder):
            continue
        journals = open_journals(folder)
        missing = unrecorded(starts, journals, now)
        if missing:
            recorded = sorted({name for created, name in journals if name and created >= min(starts) - 5})
            warnings.append({
                "account": os.path.basename(profile), "games": len(starts),
                "missing": missing, "recorded": recorded,
            })
    return warnings
