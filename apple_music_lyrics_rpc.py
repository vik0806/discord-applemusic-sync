# ============================================================
#  apple_music_lyrics_rpc.py
#  Run with:  py -3.12 apple_music_lyrics_rpc.py
# ============================================================

import asyncio
import os
import time
import re
import threading
import requests
import sys
import ctypes
from io import BytesIO

from dotenv import load_dotenv
from PIL import Image, ImageDraw
import pystray

from winrt.windows.media.control import (
    GlobalSystemMediaTransportControlsSessionManager as MediaManager,
    GlobalSystemMediaTransportControlsSessionPlaybackStatus as PlaybackStatus,
)
from pypresence import AioPresence
from pypresence.types import ActivityType, StatusDisplayType
import syncedlyrics

# ── Load .env ─────────────────────────────────────────────
load_dotenv()

CLIENT_ID           = os.getenv("DISCORD_CLIENT_ID", "")
POLL_INTERVAL       = 2
RPC_UPDATE_INTERVAL = 2

_raw_filtered  = os.getenv("FILTERED_WORDS", "")
FILTERED_WORDS = [w.strip() for w in _raw_filtered.split(",") if w.strip()]
FILTER_PATTERNS = [
    re.compile(r"\b" + re.escape(word) + r"\b", re.IGNORECASE)
    for word in FILTERED_WORDS
]
LRC_LINE_PATTERN = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\](.*)")

HTTP = requests.Session()
HTTP.mount("https://", requests.adapters.HTTPAdapter(pool_connections=2, pool_maxsize=4))
HTTP.mount("http://",  requests.adapters.HTTPAdapter(pool_connections=2, pool_maxsize=4))

# Global state
current_song   = "Nothing playing"
current_lyric  = ""
current_track_key = None
stop_event     = threading.Event()
tray_icon      = None
console_visible = False
refresh_requested = threading.Event()
reconnect_requested = threading.Event()
manual_lyrics_overrides: dict[str, list] = {}
manual_lyrics_raw: dict[str, str] = {}
manual_lyrics_lock = threading.Lock()

# ──────────────────────────────────────────────
#  CONSOLE TOGGLE
# ──────────────────────────────────────────────
def get_console_hwnd():
    return ctypes.windll.kernel32.GetConsoleWindow()

def show_console():
    global console_visible
    ctypes.windll.user32.ShowWindow(get_console_hwnd(), 1)  # SW_SHOW
    ctypes.windll.user32.SetForegroundWindow(get_console_hwnd())
    console_visible = True

def hide_console():
    global console_visible
    ctypes.windll.user32.ShowWindow(get_console_hwnd(), 0)  # SW_HIDE
    console_visible = False

def toggle_console(icon, item):
    if console_visible:
        hide_console()
    else:
        show_console()


# ──────────────────────────────────────────────
#  TRAY ICON
# ──────────────────────────────────────────────
def create_default_icon() -> Image.Image:
    img  = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse([2, 2, 62, 62], fill=(88, 101, 242))
    draw.rectangle([38, 16, 42, 38], fill="white")
    draw.ellipse([28, 34, 44, 46], fill="white")
    draw.line([42, 16, 52, 22], fill="white", width=3)
    return img


def fetch_icon_from_url(url: str) -> Image.Image | None:
    try:
        r = HTTP.get(url, timeout=5)
        if r.status_code == 200:
            img  = Image.open(BytesIO(r.content)).convert("RGBA")
            img  = img.resize((64, 64), Image.LANCZOS)
            mask = Image.new("L", (64, 64), 0)
            ImageDraw.Draw(mask).ellipse([0, 0, 63, 63], fill=255)
            img.putalpha(mask)
            return img
    except Exception as e:
        print(f"[Tray] Icon fetch error: {e}")
    return None


def update_tray_icon(url: str | None):
    global tray_icon
    if tray_icon is None:
        return
    if url:
        img = fetch_icon_from_url(url)
        if img:
            tray_icon.icon = img
            return
    tray_icon.icon = create_default_icon()


def on_quit(icon, item):
    print("[Tray] Quit requested.")
    stop_event.set()
    icon.stop()


def build_tray_menu():
    return pystray.Menu(
        pystray.MenuItem(
            lambda text: f"♪  {current_song}",
            None,
            enabled=False,
        ),
        pystray.MenuItem(
            lambda text: f'"{current_lyric}"' if current_lyric else "No lyrics",
            None,
            enabled=False,
        ),
        pystray.MenuItem(
            lambda text: "Manual lyrics: On" if has_manual_lyrics_for_current_track() else "Manual lyrics: Off",
            None,
            enabled=False,
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Refresh", on_refresh),
        pystray.MenuItem("Use Manual Lyrics (Paste)", on_use_manual_lyrics),
        pystray.MenuItem("Clear Manual Lyrics", on_clear_manual_lyrics),
        pystray.MenuItem("Reconnect Discord", on_reconnect),
        pystray.MenuItem(
            lambda text: "Hide Console" if console_visible else "Show Console",
            toggle_console,
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", on_quit),
    )

def on_refresh(icon, item):
    global current_lyric
    print("[Tray] Manual refresh requested.")
    current_lyric = "Refreshing..."
    refresh_requested.set()
    refresh_tray_menu()

def on_reconnect(icon, item):
    print("[Tray] Discord reconnection requested.")
    reconnect_requested.set()


def has_manual_lyrics_for_current_track() -> bool:
    global current_track_key
    if not current_track_key:
        return False
    with manual_lyrics_lock:
        return current_track_key in manual_lyrics_overrides


def parse_manual_lyrics_text(text: str) -> list:
    parsed = parse_lrc(text)
    if parsed:
        return parsed

    # Fallback for plain text lyrics without timestamps.
    plain_lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not plain_lines:
        return []
    return [(idx * 4.0, line) for idx, line in enumerate(plain_lines)]


def prompt_manual_lyrics(track_label: str, initial_text: str = "") -> str | None:
    try:
        import tkinter as tk
    except Exception as e:
        print(f"[Manual] Could not open lyrics prompt: {e}")
        return None

    result = {"text": None}
    root = tk.Tk()
    root.title("Manual Lyrics")
    root.geometry("760x520")
    root.attributes("-topmost", True)

    header = tk.Label(
        root,
        text=(
            f"Paste lyrics for: {track_label}\n"
            "Use synced LRC if possible ([mm:ss.xx] line). Plain text is also accepted."
        ),
        justify="left",
        anchor="w",
    )
    header.pack(fill="x", padx=12, pady=(10, 6))

    text_box = tk.Text(root, wrap="word")
    text_box.pack(fill="both", expand=True, padx=12, pady=(0, 8))
    if initial_text:
        text_box.insert("1.0", initial_text)
    text_box.focus_set()

    buttons = tk.Frame(root)
    buttons.pack(fill="x", padx=12, pady=(0, 12))

    def _save_and_close():
        result["text"] = text_box.get("1.0", "end-1c")
        root.destroy()

    def _cancel():
        root.destroy()

    tk.Button(buttons, text="Save", command=_save_and_close).pack(side="right")
    tk.Button(buttons, text="Cancel", command=_cancel).pack(side="right", padx=(0, 8))

    root.protocol("WM_DELETE_WINDOW", _cancel)
    root.mainloop()
    return result["text"]


def on_use_manual_lyrics(icon, item):
    global current_track_key, current_song
    if not current_track_key:
        print("[Manual] No active song. Start playback first.")
        return

    with manual_lyrics_lock:
        existing_text = manual_lyrics_raw.get(current_track_key, "")

    pasted = prompt_manual_lyrics(current_song, initial_text=existing_text)
    if pasted is None:
        print("[Manual] Paste cancelled.")
        return

    parsed = parse_manual_lyrics_text(pasted)
    if not parsed:
        print("[Manual] No valid lyrics were provided.")
        return

    with manual_lyrics_lock:
        manual_lyrics_overrides[current_track_key] = parsed
        manual_lyrics_raw[current_track_key] = pasted
    print(f"[Manual] Loaded {len(parsed)} manual lyric lines for current song.")
    refresh_tray_menu()


def on_clear_manual_lyrics(icon, item):
    global current_track_key
    if not current_track_key:
        print("[Manual] No active song.")
        return

    removed = False
    with manual_lyrics_lock:
        if current_track_key in manual_lyrics_overrides:
            manual_lyrics_overrides.pop(current_track_key, None)
            manual_lyrics_raw.pop(current_track_key, None)
            removed = True

    if removed:
        print("[Manual] Cleared manual lyrics for current song.")
    else:
        print("[Manual] No manual lyrics set for current song.")
    refresh_tray_menu()

def run_tray():
    global tray_icon
    tray_icon = pystray.Icon(
        "AppleMusicRPC",
        create_default_icon(),
        "Apple Music RPC",
        menu=build_tray_menu(),
    )
    tray_icon.run()


# ──────────────────────────────────────────────
#  PROFANITY FILTER
# ──────────────────────────────────────────────
def filter_lyrics(text: str) -> str:
    for pattern in FILTER_PATTERNS:
        text = pattern.sub("fella", text)
    return text


# ──────────────────────────────────────────────
#  LRC PARSER
# ──────────────────────────────────────────────
def parse_lrc(lrc_text: str) -> list:
    lines   = []
    for line in lrc_text.splitlines():
        match = LRC_LINE_PATTERN.match(line.strip())
        if match:
            mins = int(match.group(1))
            secs = float(match.group(2))
            text = match.group(3).strip()
            ts   = mins * 60 + secs
            if text:
                lines.append((ts, text))
    lines.sort(key=lambda x: x[0])
    return lines


def get_current_lyric(lyrics: list, position_sec: float) -> str:
    # Binary search keeps behavior identical while reducing per-poll work.
    lo = 0
    hi = len(lyrics) - 1
    best = "♪"
    while lo <= hi:
        mid = (lo + hi) // 2
        ts, text = lyrics[mid]
        if position_sec >= ts:
            best = text
            lo = mid + 1
        else:
            hi = mid - 1
    return best


# ──────────────────────────────────────────────
#  ALBUM ART (iTunes API  →  MusicBrainz fallback)
# ──────────────────────────────────────────────
def get_album_art_url_itunes(title: str, artist: str) -> str | None:
    """Primary source: iTunes Search API."""
    try:
        r = HTTP.get(
            "https://itunes.apple.com/search",
            params={
                "term":   f"{title} {artist}",
                "media":  "music",
                "entity": "song",
                "limit":  1,
            },
            timeout=5,
        )
        if r.status_code == 200:
            results = r.json().get("results", [])
            if results:
                url = results[0].get("artworkUrl100", "")
                if url:
                    return url.replace("100x100bb", "600x600bb")
    except Exception as e:
        print(f"[Art/iTunes] Error: {e}")
    return None


def get_album_art_url_musicbrainz(title: str, artist: str) -> str | None:
    """Fallback source: MusicBrainz search → Cover Art Archive."""
    try:
        # Step 1: find the release MBID on MusicBrainz
        search_r = HTTP.get(
            "https://musicbrainz.org/ws/2/recording/",
            params={
                "query":  f'recording:"{title}" AND artist:"{artist}"',
                "fmt":    "json",
                "limit":  5,
            },
            headers={"User-Agent": "AppleMusicRPC/1.0 (discord-rpc-tool)"},
            timeout=6,
        )
        if search_r.status_code != 200:
            return None

        recordings = search_r.json().get("recordings", [])
        mbid = None
        for rec in recordings:
            releases = rec.get("releases", [])
            if releases:
                mbid = releases[0].get("id")
                break

        if not mbid:
            return None

        # Step 2: ask Cover Art Archive for the front image
        caa_r = HTTP.get(
            f"https://coverartarchive.org/release/{mbid}/front",
            timeout=6,
            allow_redirects=True,
        )
        if caa_r.status_code == 200 and "image" in caa_r.headers.get("Content-Type", ""):
            # Return the final resolved URL
            return caa_r.url

    except Exception as e:
        print(f"[Art/MusicBrainz] Error: {e}")
    return None


def get_album_art_url(title: str, artist: str) -> str | None:
    """Try iTunes first, then MusicBrainz/CAA as fallback."""
    url = get_album_art_url_itunes(title, artist)
    if url:
        print("[Art] Source: iTunes")
        return url

    print("[Art] iTunes miss — trying MusicBrainz/Cover Art Archive…")
    url = get_album_art_url_musicbrainz(title, artist)
    if url:
        print("[Art] Source: MusicBrainz/CAA")
    return url

# ──────────────────────────────────────────────
#  WINDOWS MEDIA INFO
# ──────────────────────────────────────────────
async def get_media_info():
    try:
        manager  = await MediaManager.request_async()
        session  = manager.get_current_session()
        if session is None:
            return None

        playback = session.get_playback_info()
        if playback is None:
            return None

        is_playing = (playback.playback_status == PlaybackStatus.PLAYING)

        props = await session.try_get_media_properties_async()
        if props is None:
            return None

        title  = props.title       or ""
        artist = props.artist      or ""
        album  = props.album_title or ""

        timeline     = session.get_timeline_properties()
        position_sec = 0.0
        if timeline:
            try:
                position_sec = timeline.position.total_seconds()
            except Exception:
                try:
                    position_sec = timeline.position.duration / 10_000_000
                except Exception:
                    position_sec = 0.0

        return {
            "title":        title,
            "artist":       artist,
            "album":        album,
            "position_sec": position_sec,
            "is_playing":   is_playing,
        }
    except Exception as e:
        print(f"[Media] Error: {e}")
        return None


# ──────────────────────────────────────────────
#  LYRICS CACHE
# ──────────────────────────────────────────────
class LyricCache:
    def __init__(self):
        self._key       = None
        self._lyrics    = []
        self._no_lyrics = set()

    def fetch(self, title: str, artist: str, cancel: threading.Event) -> list:
        key = f"{artist.lower()}|||{title.lower()}"
        if key in self._no_lyrics:
            return []
        if key == self._key:
            return self._lyrics

        print(f"[Lyrics] Searching: {artist} — {title}")

        # ── 1. lrclib /api/get (validated exact match) ─────────────────
        if not cancel.is_set():
            try:
                r = HTTP.get(
                    "https://lrclib.net/api/get",
                    params={"artist_name": artist, "track_name": title},
                    timeout=6,
                )
                if r.status_code == 200:
                    data = r.json()

                    returned_title  = data.get("trackName",  "").strip().lower()
                    returned_artist = data.get("artistName", "").strip().lower()
                    title_ok  = returned_title  == title.strip().lower()
                    artist_ok = returned_artist == artist.strip().lower()

                    if title_ok and artist_ok:
                        lrc = data.get("syncedLyrics") or ""
                        if lrc:
                            parsed = parse_lrc(lrc)
                            if parsed:
                                print(f"[Lyrics] Got {len(parsed)} lines via lrclib.net.")
                                self._key, self._lyrics = key, parsed
                                return parsed
                    else:
                        print(
                            f"[Lyrics] lrclib returned wrong track: "
                            f'"{returned_artist} — {returned_title}" '
                            f"(expected: {artist} — {title}). Skipping."
                        )
            except Exception as e:
                print(f"[Lyrics] lrclib error: {e}")

        # ── 2. lrclib /api/search (pick best exact match) ──────────────
        if not cancel.is_set():
            try:
                r = HTTP.get(
                    "https://lrclib.net/api/search",
                    params={"q": f"{artist} {title}"},
                    timeout=6,
                )
                if r.status_code == 200:
                    results = r.json()
                    for item in results:
                        returned_title  = item.get("trackName",  "").strip().lower()
                        returned_artist = item.get("artistName", "").strip().lower()
                        title_ok  = returned_title  == title.strip().lower()
                        artist_ok = returned_artist == artist.strip().lower()
                        if title_ok and artist_ok:
                            lrc = item.get("syncedLyrics") or ""
                            if lrc:
                                parsed = parse_lrc(lrc)
                                if parsed:
                                    print(f"[Lyrics] Got {len(parsed)} lines via lrclib.net/search.")
                                    self._key, self._lyrics = key, parsed
                                    return parsed
                    print("[Lyrics] lrclib search: no exact match found.")
            except Exception as e:
                print(f"[Lyrics] lrclib search error: {e}")

        # ── 3. syncedlyrics (tag-based, last-resort general search) ────
        if not cancel.is_set():
            try:
                lrc = syncedlyrics.search(
                    f"[ar:{artist}] [ti:{title}]",
                    synced_only=True,
                )
                if lrc:
                    parsed = parse_lrc(lrc)
                    if parsed:
                        print(f"[Lyrics] Got {len(parsed)} lines via syncedlyrics.")
                        self._key, self._lyrics = key, parsed
                        return parsed
            except Exception as e:
                print(f"[Lyrics] syncedlyrics error: {e}")

        # ── 4. NetEase Cloud Music ──────────────────────────────────────
        if not cancel.is_set():
            try:
                lrc = syncedlyrics.search(
                    f"{title} {artist}",
                    providers=["NetEase"],
                    synced_only=True,
                )
                if lrc:
                    parsed = parse_lrc(lrc)
                    if parsed:
                        print(f"[Lyrics] Got {len(parsed)} lines via NetEase.")
                        self._key, self._lyrics = key, parsed
                        return parsed
            except Exception as e:
                print(f"[Lyrics] NetEase error: {e}")

        if cancel.is_set():
            print("[Lyrics] Search cancelled (song changed).")
            return []

        print("[Lyrics] No synced lyrics found.")
        self._no_lyrics.add(key)
        return []
# ──────────────────────────────────────────────
#  ART CACHE
# ──────────────────────────────────────────────
class ArtCache:
    def __init__(self):
        self._key    = None
        self._url    = None
        self._no_art: set = set()

    def fetch(self, title: str, artist: str) -> str | None:
        key = f"{artist.lower()}|||{title.lower()}"
        if key == self._key:
            return self._url
        if key in self._no_art:
            return None
        print(f"[Art] Fetching album art for: {artist} — {title}")
        url = get_album_art_url(title, artist)
        if url:
            self._key = key
            self._url = url
            print("[Art] Got album art.")
        else:
            self._no_art.add(key)
            print("[Art] No album art found.")
        return url


# ──────────────────────────────────────────────
#  MAIN LOOP
# ──────────────────────────────────────────────

def refresh_tray_menu():
    global tray_icon
    if tray_icon is not None:
        try:
            tray_icon.update_menu()
        except Exception:
            pass

        
async def main():
    global current_song, current_lyric, current_track_key

    print("=" * 50)
    print("  Apple Music Lyrics → Discord RPC")
    print("  Running in background — check system tray")
    print("  Right click tray icon → Show Console")
    print("=" * 50)

    if not CLIENT_ID:
        print("[Error] DISCORD_CLIENT_ID is not set in .env. Exiting.")
        return

    rpc = AioPresence(CLIENT_ID)
    await rpc.connect()
    print("[Discord] Connected!")

    lyrics_cache = LyricCache()
    art_cache    = ArtCache()
    last_key     = None
    last_updated = 0
    last_line    = None
    last_art_url = None

    # Background fetch tasks — never block the main loop
    lyrics_task:   asyncio.Task | None = None
    art_task:      asyncio.Task | None = None
    lyrics_cancel  = threading.Event()
    current_lyrics: list     = []
    current_art:    str | None = None

    def _cancel_pending():
        nonlocal lyrics_task, art_task, lyrics_cancel, current_lyrics, current_art
        lyrics_cancel.set()
        if lyrics_task and not lyrics_task.done():
            lyrics_task.cancel()
        if art_task and not art_task.done():
            art_task.cancel()
        lyrics_task   = None
        art_task      = None
        current_lyrics = []
        current_art    = None

    try:
        while not stop_event.is_set():
            info = await get_media_info()
            if refresh_requested.is_set():
                print("[Refresh] Clearing caches and reloading current track.")
                _cancel_pending()
                lyrics_cancel = threading.Event()
                lyrics_cache._key = None
                lyrics_cache._lyrics = []
                lyrics_cache._no_lyrics.clear()
                art_cache._key = None
                art_cache._url = None
                art_cache._no_art.clear()
                last_key = None
                last_line = None
                last_art_url = None
                refresh_requested.clear()

            if reconnect_requested.is_set():
                print("[Discord] Reconnecting...")
                try:
                    await rpc.close()
                except Exception:
                    pass
                rpc = AioPresence(CLIENT_ID)
                try:
                    await rpc.connect()
                    print("[Discord] Reconnected!")
                except Exception as e:
                    print(f"[Discord] Reconnection failed: {e}")
                reconnect_requested.clear()
                            
            # ── nothing playing ───────────────────────────────────────
            if not info or not info["title"]:
                if last_key:
                    print("[Media] Nothing playing.")
                    _cancel_pending()
                    lyrics_cancel = threading.Event()
                    await rpc.clear()
                    last_key      = None
                    current_track_key = None
                    last_line     = None
                    last_art_url  = None
                    current_song  = "Nothing playing"
                    current_lyric = ""
                    update_tray_icon(None)
                    refresh_tray_menu()
                await asyncio.sleep(POLL_INTERVAL)
                continue

            title    = info["title"]
            artist   = info["artist"]
            album    = info["album"]
            position = info["position_sec"]
            playing  = info["is_playing"]
            key      = f"{artist}|||{title}"
            current_track_key = key

            # ── song changed ──────────────────────────────────────────
            if key != last_key:
                print(f"\n[Media] Now: {artist} — {title}  (pos={position:.1f}s)")
                # cancel any in-flight search for the previous song
                _cancel_pending()
                lyrics_cancel = threading.Event()
                last_key     = key
                last_updated = 0
                last_line    = None
                current_song = f"{title} — {artist}"
                refresh_tray_menu()
                # kick off background fetches — loop never blocks on these
                _c = lyrics_cancel
                lyrics_task = asyncio.create_task(
                    asyncio.to_thread(lyrics_cache.fetch, title, artist, _c)
                )
                art_task = asyncio.create_task(
                    asyncio.to_thread(art_cache.fetch, title, artist)
                )

            # ── harvest completed fetch results ───────────────────────
            if lyrics_task is not None and lyrics_task.done():
                try:
                    current_lyrics = lyrics_task.result() or []
                except Exception:
                    current_lyrics = []
                lyrics_task = None

            if art_task is not None and art_task.done():
                try:
                    current_art = art_task.result()
                except Exception:
                    current_art = None
                art_task = None

            lyrics  = current_lyrics
            art_url = current_art

            with manual_lyrics_lock:
                manual_override = manual_lyrics_overrides.get(key)
            if manual_override:
                lyrics = manual_override

            # ── update tray icon if art changed ───────────────────────
            if art_url != last_art_url:
                last_art_url = art_url
                threading.Thread(
                    target=update_tray_icon,
                    args=(art_url,),
                    daemon=True,
                ).start()

            # ── pick lyric line ───────────────────────────────────────
            if lyrics and playing:
                raw_line = get_current_lyric(lyrics, position)
                line     = filter_lyrics(raw_line)
            elif not playing:
                line = f"⏸ by {artist}"
            else:
                line = f"{artist}"

            current_lyric = line
            refresh_tray_menu()

            # ── push to Discord RPC ───────────────────────────────────
            now = time.time()
            if now - last_updated >= RPC_UPDATE_INTERVAL or last_line is None or line != last_line:
                try:
                    update_args = dict(
                        activity_type=ActivityType.LISTENING,
                        status_display_type=StatusDisplayType.STATE,
                        state=(line if len(line) >= 2 else line + " ")[:128],
                        details=f"{title} — {artist}"[:128],
                        large_text=album[:128] if album else artist[:128],
                    )
                    if art_url:
                        update_args["large_image"] = art_url

                    await rpc.update(**update_args)
                    last_updated = now
                    last_line    = line
                    print(f'[Discord] → "{line[:60]}"')
                except Exception as e:
                    print(f"[Discord] Update error: {e}")

            await asyncio.sleep(POLL_INTERVAL)

    except KeyboardInterrupt:
        print("\n[Stopped]")
    finally:
        _cancel_pending()
        try:
            await rpc.clear()
            await rpc.close()
        except Exception:
            pass
        print("[Discord] Closed.")


# ──────────────────────────────────────────────
# ──────────────────────────────────────────────
#  ENTRY POINT
# ──────────────────────────────────────────────
if __name__ == "__main__":
    # Run at below-normal priority so games aren't impacted
    BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
    ctypes.windll.kernel32.SetPriorityClass(
        ctypes.windll.kernel32.GetCurrentProcess(),
        BELOW_NORMAL_PRIORITY_CLASS,
    )

    # Hide console on startup
    hide_console()

    # Start tray icon in background thread
    tray_thread = threading.Thread(target=run_tray, daemon=True)
    tray_thread.start()

    # Run the async main loop
    asyncio.run(main())
