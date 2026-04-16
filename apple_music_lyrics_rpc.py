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

# Global state
current_song   = "Nothing playing"
current_lyric  = ""
stop_event     = threading.Event()
tray_icon      = None
console_visible = False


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
        r = requests.get(url, timeout=5)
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
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(
            lambda text: "Hide Console" if console_visible else "Show Console",
            toggle_console,
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", on_quit),
    )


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
    for word in FILTERED_WORDS:
        pattern = re.compile(r'\b' + re.escape(word) + r'\b', re.IGNORECASE)
        text = pattern.sub("ni###", text)
    return text


# ──────────────────────────────────────────────
#  LRC PARSER
# ──────────────────────────────────────────────
def parse_lrc(lrc_text: str) -> list:
    lines   = []
    pattern = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\](.*)")
    for line in lrc_text.splitlines():
        match = pattern.match(line.strip())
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
    current = "♪"
    for ts, text in lyrics:
        if position_sec >= ts:
            current = text
        else:
            break
    return current


# ──────────────────────────────────────────────
#  ALBUM ART (iTunes API  →  MusicBrainz fallback)
# ──────────────────────────────────────────────
def get_album_art_url_itunes(title: str, artist: str) -> str | None:
    """Primary source: iTunes Search API."""
    try:
        r = requests.get(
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
        search_r = requests.get(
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
        caa_r = requests.get(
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
# ──────────────────────────────────────────────
#  LYRICS CACHE
# ──────────────────────────────────────────────
class LyricCache:
    def __init__(self):
        self._key       = None
        self._lyrics    = []
        self._no_lyrics = set()

    def fetch(self, title: str, artist: str) -> list:
        key = f"{artist.lower()}|||{title.lower()}"
        if key in self._no_lyrics:
            return []
        if key == self._key:
            return self._lyrics

        print(f"[Lyrics] Searching: {artist} — {title}")

        # ── 1. lrclib /api/get (validated exact match) ─────────────────
        try:
            r = requests.get(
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
        try:
            r = requests.get(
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
        # Large catalog, great for hip-hop/pop/international tracks.
        # No validation possible since it returns raw LRC only,
        # but it's the last resort so a close match is acceptable.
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

        print("[Lyrics] No synced lyrics found.")
        self._no_lyrics.add(key)
        return []
# ──────────────────────────────────────────────
#  ART CACHE
# ──────────────────────────────────────────────
class ArtCache:
    def __init__(self):
        self._key = None
        self._url = None

    def fetch(self, title: str, artist: str) -> str | None:
        key = f"{artist.lower()}|||{title.lower()}"
        if key == self._key:
            return self._url
        print(f"[Art] Fetching album art for: {artist} — {title}")
        url       = get_album_art_url(title, artist)
        self._key = key
        self._url = url
        print(f"[Art] {'Got album art.' if url else 'No album art found.'}")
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
    global current_song, current_lyric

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

    try:
        while not stop_event.is_set():
            info = await get_media_info()

            # ── nothing playing ───────────────────────────────────────
            if not info or not info["title"]:
                if last_key:
                    print("[Media] Nothing playing.")
                    await rpc.clear()
                    last_key      = None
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

            # ── song changed ──────────────────────────────────────────
            if key != last_key:
                print(f"\n[Media] Now: {artist} — {title}  (pos={position:.1f}s)")
                last_key     = key
                last_updated = 0
                last_line    = None
                current_song = f"{title} — {artist}"
                refresh_tray_menu()

            lyrics  = lyrics_cache.fetch(title, artist)
            art_url = art_cache.fetch(title, artist)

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
                line = f"by {artist}"

            current_lyric = line
            refresh_tray_menu()

            # ── push to Discord RPC ───────────────────────────────────
            now = time.time()
            if now - last_updated >= RPC_UPDATE_INTERVAL or last_line is None:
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
    # Hide console on startup
    hide_console()

    # Start tray icon in background thread
    tray_thread = threading.Thread(target=run_tray, daemon=True)
    tray_thread.start()

    # Run the async main loop
    asyncio.run(main())
