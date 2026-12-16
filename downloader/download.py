"""
Media download orchestrator for Instagram Reels, Posts, Carousels, Stories, and Highlights.
Uses yt-dlp as the primary download engine for public video streams, with instagrapi
and direct HTTP streaming fallbacks for authenticated items, stories, and image carousels.
"""

import os
import re
import shutil
import subprocess
import time
import uuid
import requests
import instaloader
from pathlib import Path
from typing import Optional, List, Union
import yt_dlp
from config import DOWNLOAD_DIR, logger
from downloader.validator import detect_media_type, extract_media_code, extract_story_details

_instaloader_instance = instaloader.Instaloader()


def get_ffmpeg_executable() -> Optional[str]:
    """
    Locates the FFmpeg binary on the system.
    Checks the system PATH first, then falls back to bundled imageio-ffmpeg.
    """
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg

    try:
        import imageio_ffmpeg
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        if ffmpeg_exe and Path(ffmpeg_exe).exists():
            bin_dir = str(Path(ffmpeg_exe).parent)
            if bin_dir not in os.environ.get("PATH", ""):
                os.environ["PATH"] = bin_dir + os.pathsep + os.environ.get("PATH", "")
            return ffmpeg_exe
    except Exception as e:
        logger.debug(f"Could not load imageio-ffmpeg: {e}")

    return None


def progress_hook(d: dict) -> None:
    """Logs download progress percentage and transfer speed."""
    if d.get("status") == "downloading":
        downloaded = d.get("downloaded_bytes", 0)
        total = d.get("total_bytes") or d.get("total_bytes_estimate", 0)
        percent = (downloaded / total * 100) if total > 0 else 0
        speed = d.get("speed", 0)
        speed_mb = (speed / 1024 / 1024) if speed else 0
        logger.info(f"Downloading media: {percent:.1f}% | {speed_mb:.2f} MB/s")
    elif d.get("status") == "finished":
        logger.info("Download finished. Processing file...")


def download_url_to_file(
    url: str,
    output_dir: Path = DOWNLOAD_DIR,
    default_ext: str = ".mp4",
    prefix: str = "insta"
) -> Optional[Path]:
    """
    Streams a media file from a direct CDN URL and saves it to local disk.
    Automatically resolves file extensions from HTTP response headers.
    """
    if not url:
        return None

    output_dir.mkdir(parents=True, exist_ok=True)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "*/*"
    }

    try:
        with requests.get(url, headers=headers, stream=True, timeout=30) as r:
            r.raise_for_status()
            content_type = r.headers.get("content-type", "").lower()

            ext = default_ext
            if "video" in content_type:
                ext = ".mp4"
            elif "image" in content_type:
                ext = ".jpg"
            elif "." in url.split("?")[0].split("/")[-1]:
                guessed = "." + url.split("?")[0].split("/")[-1].split(".")[-1].lower()
                if guessed in [".mp4", ".jpg", ".jpeg", ".png", ".webp"]:
                    ext = guessed

            filename = f"{prefix}_{int(time.time())}_{uuid.uuid4().hex[:6]}{ext}"
            file_path = output_dir / filename

            with open(file_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=65536):
                    if chunk:
                        f.write(chunk)

            if file_path.exists() and file_path.stat().st_size > 0:
                logger.info(f"Direct stream download saved: {file_path.name} ({file_path.stat().st_size} bytes)")
                return file_path
    except Exception as e:
        logger.warning(f"Direct stream download failed for {url[:80]}: {e}")

    return None


def _download_via_instagrapi(url: str, cl, direct_url: Optional[str] = None) -> List[Path]:
    """
    Fallback downloader utilizing an authenticated instagrapi Client.
    Handles Stories, Highlights, image carousels, and private media.
    """
    if not cl and not direct_url:
        return []

    downloaded_files: List[Path] = []
    media_type = detect_media_type(url)

    # For Stories/Highlights, the DM payload's direct CDN URL is the most reliable source.
    # For Reels/Posts, XMA direct_url can be a muted preview, so only use it as a last resort.
    if direct_url and media_type in ("story", "highlight"):
        p = None
        if cl:
            try:
                p = cl.story_download_by_url(direct_url, folder=DOWNLOAD_DIR)
            except Exception as e:
                logger.debug(f"cl.story_download_by_url failed for direct_url: {e}")

        if not p or not Path(p).exists():
            p = download_url_to_file(direct_url, output_dir=DOWNLOAD_DIR, prefix="direct_story")

        if p and Path(p).exists():
            downloaded_files.append(Path(p))
            return downloaded_files

    if not cl:
        if direct_url:
            p = download_url_to_file(direct_url, output_dir=DOWNLOAD_DIR, prefix="direct_media")
            if p and Path(p).exists():
                downloaded_files.append(Path(p))
        return downloaded_files

    try:
        if media_type == "story":
            username, story_id = extract_story_details(url)

            # Query user stories if username is available
            if username and username != "_":
                try:
                    user_id = cl.user_id_from_username(username)
                    if user_id:
                        user_stories = cl.user_stories(user_id)
                        target_stories = []

                        if story_id:
                            for s in user_stories:
                                if str(s.pk) == str(story_id) or str(getattr(s, "id", "")).startswith(str(story_id)):
                                    target_stories.append(s)
                                    break

                        if not target_stories and not story_id and user_stories:
                            target_stories = user_stories

                        for s in target_stories:
                            is_video = getattr(s, "media_type", 1) == 2
                            target_url = str(s.video_url if is_video and s.video_url else s.thumbnail_url)

                            if target_url:
                                p = None
                                try:
                                    p = cl.story_download_by_url(target_url, folder=DOWNLOAD_DIR)
                                except Exception as ue:
                                    logger.debug(f"cl.story_download_by_url failed: {ue}")

                                if not p or not Path(p).exists():
                                    p = download_url_to_file(
                                        target_url,
                                        output_dir=DOWNLOAD_DIR,
                                        default_ext=".mp4" if is_video else ".jpg",
                                        prefix=f"story_{username}_{s.pk}"
                                    )

                                if p and Path(p).exists():
                                    downloaded_files.append(Path(p))

                        if downloaded_files:
                            return downloaded_files
                except Exception as ue:
                    logger.warning(f"Active stories fetch failed for @{username}: {ue}")

            # Fallback by story ID directly
            if story_id:
                try:
                    p = cl.story_download(str(story_id), folder=DOWNLOAD_DIR)
                    if p and Path(p).exists():
                        downloaded_files.append(Path(p))
                        return downloaded_files
                except Exception as se:
                    logger.debug(f"Fallback story_download({story_id}) failed: {se}")

                try:
                    media_info = cl.media_info(story_id)
                    if media_info:
                        is_video = getattr(media_info, "media_type", 1) == 2
                        target_url = str(media_info.video_url if is_video and media_info.video_url else media_info.thumbnail_url)
                        if target_url:
                            p = download_url_to_file(
                                target_url,
                                output_dir=DOWNLOAD_DIR,
                                default_ext=".mp4" if is_video else ".jpg",
                                prefix=f"story_{story_id}"
                            )
                            if p and Path(p).exists():
                                downloaded_files.append(Path(p))
                                return downloaded_files
                except Exception as me:
                    logger.debug(f"Fallback media_info({story_id}) failed: {me}")

        elif media_type == "highlight":
            h_pk = extract_media_code(url)
            if h_pk:
                h_pk = str(h_pk).replace("highlight:", "").strip()
                _, query_story_id = extract_story_details(url)

                highlight_info = cl.highlight_info(h_pk)
                if highlight_info and getattr(highlight_info, "items", None):
                    items = highlight_info.items

                    # If a specific story inside the highlight was linked, filter to it
                    if query_story_id:
                        matched = [it for it in items if str(getattr(it, "pk", "")) == str(query_story_id)]
                        if matched:
                            items = matched

                    for idx, item in enumerate(items):
                        try:
                            is_video = getattr(item, "media_type", 1) == 2
                            target_url = str(item.video_url if is_video and item.video_url else item.thumbnail_url)

                            if target_url:
                                p = None
                                try:
                                    p = cl.story_download_by_url(target_url, folder=DOWNLOAD_DIR)
                                except Exception as e_url:
                                    logger.debug(f"cl.story_download_by_url failed for highlight item {idx}: {e_url}")

                                if not p or not Path(p).exists():
                                    p = download_url_to_file(
                                        target_url,
                                        output_dir=DOWNLOAD_DIR,
                                        default_ext=".mp4" if is_video else ".jpg",
                                        prefix=f"highlight_{h_pk}_{idx}"
                                    )

                                if p and Path(p).exists():
                                    downloaded_files.append(Path(p))
                        except Exception as item_err:
                            logger.warning(f"Failed downloading highlight item {idx}: {item_err}")

                    if downloaded_files:
                        return downloaded_files

        else:
            # Standard post or album download
            try:
                media_pk = cl.media_pk_from_url(url)
                media = cl.media_info(media_pk)
                media_type_code = getattr(media, "media_type", 1)

                if media_type_code == 8:  # Carousel / Album
                    paths = cl.album_download(media_pk, folder=DOWNLOAD_DIR)
                    if paths:
                        downloaded_files = [Path(p) for p in paths if Path(p).exists()]
                        return downloaded_files
                elif media_type_code == 2:  # Video
                    p = cl.video_download(media_pk, folder=DOWNLOAD_DIR)
                    if p and Path(p).exists():
                        downloaded_files.append(Path(p))
                        return downloaded_files
                else:  # Photo
                    p = cl.photo_download(media_pk, folder=DOWNLOAD_DIR)
                    if p and Path(p).exists():
                        downloaded_files.append(Path(p))
                        return downloaded_files
            except Exception as pe:
                logger.warning(f"Direct post download failed via instagrapi: {pe}")

    except Exception as e:
        logger.warning(f"instagrapi download failed: {e}")

    if not downloaded_files and direct_url:
        p = download_url_to_file(direct_url, output_dir=DOWNLOAD_DIR, prefix="direct_fallback")
        if p and Path(p).exists():
            downloaded_files.append(Path(p))

    return downloaded_files


def _download_via_ddinstagram_saveig(url: str) -> List[Path]:
    """
    Fallback downloader using ddinstagram.com (og:video) and saveig.app API.
    Safely returns [] if either service is unreachable or returns no valid media.
    """
    media_urls: List[str] = []
    dl_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    saveig_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:105.0) Gecko/20100101 Firefox/105.0",
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.5",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": "https://saveig.app",
        "Referer": "https://saveig.app/en",
    }

    try:
        if "/reel/" in url:
            dd_url = url.replace("instagram.com", "ddinstagram.com")
            r = requests.get(dd_url, headers=dl_headers, timeout=8)
            if r.ok:
                from bs4 import BeautifulSoup
                soup = BeautifulSoup(r.text, "html.parser")
                meta_tag = soup.find("meta", attrs={"property": "og:video"})
                if meta_tag and meta_tag.get("content"):
                    content = meta_tag["content"]
                    media_urls.append(content if content.startswith("http") else f"https://ddinstagram.com{content}")
    except Exception as e:
        logger.debug(f"ddinstagram lookup failed for {url}: {e}")

    if not media_urls:
        try:
            resp = requests.post(
                "https://saveig.app/api/ajaxSearch",
                data={"q": url, "t": "media", "lang": "en"},
                headers=saveig_headers,
                timeout=10,
            )
            if resp.ok:
                res = resp.json()
                media_urls = re.findall(r'href="(https?://[^"]+)"', res.get("data", ""))
        except Exception as e:
            logger.debug(f"saveig.app lookup failed for {url}: {e}")

    if not media_urls:
        return []

    downloaded: List[Path] = []
    targets = media_urls[:-1] if ("/p/" in url and len(media_urls) > 1) else [media_urls[0]]
    for m_url in targets:
        p = download_url_to_file(m_url, output_dir=DOWNLOAD_DIR, prefix="ig_web")
        if p and p.exists():
            if p.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov"} and not _has_audio_stream(p):
                logger.warning(f"ddinstagram/saveig file {p.name} has no audio stream; skipping.")
                try:
                    p.unlink()
                except Exception:
                    pass
                continue
            downloaded.append(p)

    return downloaded


def _download_via_instaloader(url: str) -> Optional[Path]:
    """
    Priority downloader for Instagram Reels/Videos/TV posts using instaloader.
    Returns the downloaded file Path if successful, or None on any error so the
    caller can fall back to yt-dlp / instagrapi.
    """
    try:
        match = re.search(r"/(?:reels?|p|tv)/([\w-]+)", url)
        if not match:
            return None

        shortcode = match.group(1)
        post = instaloader.Post.from_shortcode(_instaloader_instance.context, shortcode)
        if not post.is_video or not post.video_url:
            return None

        filename = DOWNLOAD_DIR / f"{shortcode}_{int(time.time())}_{uuid.uuid4().hex[:6]}.mp4"
        with requests.get(post.video_url, stream=True, timeout=60) as r:
            r.raise_for_status()
            with open(filename, "wb") as f:
                for chunk in r.iter_content(1024 * 1024):
                    if chunk:
                        f.write(chunk)

        if filename.exists() and filename.stat().st_size > 0:
            if not _has_audio_stream(filename):
                logger.warning(
                    f"Instaloader downloaded {filename.name} ({filename.stat().st_size} bytes) "
                    "with NO audio stream; falling back to yt-dlp/instagrapi."
                )
                try:
                    filename.unlink()
                except Exception:
                    pass
                return None
            logger.info(f"Instaloader download succeeded: {filename.name} ({filename.stat().st_size} bytes)")
            return filename
    except Exception as e:
        logger.warning(f"Instaloader download failed for {url}, falling back to yt-dlp: {e}")

    return None


def _has_audio_stream(video_path: Path, ffmpeg_exe: Optional[str] = None) -> bool:
    """Checks via FFmpeg whether a video file contains at least one audio stream."""
    exe = ffmpeg_exe or get_ffmpeg_executable()
    if not exe or not video_path.exists():
        return True  # Cannot verify; assume audio is present
    try:
        res = subprocess.run(
            [exe, "-i", str(video_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )
        return "Audio:" in (res.stderr or "")
    except Exception:
        return True


def _ensure_telegram_compatible_audio(files: List[Path]) -> List[Path]:
    """
    Converts HE-AAC / non-LC audio tracks in MP4 videos to standard AAC-LC
    (-c:v copy -c:a aac -movflags +faststart) so Telegram players always play audio.
    """
    if not files:
        return files

    ffmpeg_exe = get_ffmpeg_executable()
    if not ffmpeg_exe:
        logger.warning("FFmpeg not available; skipping Telegram AAC-LC audio remux.")
        return files

    processed: List[Path] = []
    for f in files:
        if f.suffix.lower() not in {".mp4", ".mkv", ".mov", ".webm"} or not f.exists():
            processed.append(f)
            continue

        out_path = f.with_name(f"{f.stem}_tg.mp4")
        cmd = [
            ffmpeg_exe, "-y", "-i", str(f),
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart",
            str(out_path)
        ]
        try:
            subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=60)
            if out_path.exists() and out_path.stat().st_size > 0:
                try:
                    f.unlink()
                except Exception:
                    pass
                processed.append(out_path)
                continue
        except subprocess.CalledProcessError as e:
            err_tail = e.stderr.decode("utf-8", errors="ignore")[-300:] if e.stderr else str(e)
            logger.warning(f"Audio compatibility remux failed for {f.name}: {err_tail}")
            if out_path.exists():
                try:
                    out_path.unlink()
                except Exception:
                    pass
        except Exception as e:
            logger.warning(f"Audio compatibility remux skipped for {f.name}: {e}")
            if out_path.exists():
                try:
                    out_path.unlink()
                except Exception:
                    pass

        processed.append(f)

    return processed


def download_media(
    url: str,
    cl=None,
    direct_url: Optional[str] = None,
    max_retries: int = 3,
    retry_delay: int = 2
) -> List[Path]:
    """
    Downloads media from an Instagram URL.
    Returns a list of local Path objects representing downloaded files.
    """
    files = _download_media_raw(url, cl=cl, direct_url=direct_url, max_retries=max_retries, retry_delay=retry_delay)
    return _ensure_telegram_compatible_audio(files)


def _download_media_raw(
    url: str,
    cl=None,
    direct_url: Optional[str] = None,
    max_retries: int = 3,
    retry_delay: int = 2
) -> List[Path]:
    """Internal media download implementation before Telegram audio compatibility remuxing."""
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    media_type = detect_media_type(url) or "media"
    logger.info(f"Downloading [{media_type.upper()}]: {url}")

    if direct_url and media_type in ("story", "highlight"):
        direct_files = _download_via_instagrapi(url, cl=cl, direct_url=direct_url)
        if direct_files:
            return direct_files

    if media_type in ("story", "highlight") and cl:
        files = _download_via_instagrapi(url, cl)
        if files:
            return files

    # Priority: instaloader for reels/posts/tv videos, falling back to yt-dlp on any error
    if media_type not in ("story", "highlight"):
        instaloader_file = _download_via_instaloader(url)
        if instaloader_file:
            return [instaloader_file]

    ffmpeg_path = get_ffmpeg_executable()
    ytdlp_format = (
        "bestvideo[vcodec^=avc1]+bestaudio[acodec^=mp4a]/best[ext=mp4]/best/bestvideo+bestaudio"
        if ffmpeg_path
        else "best[ext=mp4]/best"
    )
    ydl_opts = {
        "format": ytdlp_format,
        "outtmpl": str(DOWNLOAD_DIR / "%(id)s_%(autonumber)s.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "progress_hooks": [progress_hook],
        "merge_output_format": "mp4",
        "socket_timeout": 30,
    }

    if ffmpeg_path:
        ydl_opts["ffmpeg_location"] = ffmpeg_path

    before_files = set(DOWNLOAD_DIR.iterdir())
    ytdlp_files: List[Path] = []

    for attempt in range(1, max_retries + 1):
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                media_id = info.get("id") if info else None
                if info:
                    logger.info(
                        f"yt-dlp selected format={info.get('format_id')} "
                        f"vcodec={info.get('vcodec')} acodec={info.get('acodec')}"
                    )

                after_files = set(DOWNLOAD_DIR.iterdir())
                new_files = sorted(list(after_files - before_files), key=lambda x: str(x))

                valid_media = [
                    f for f in new_files
                    if f.is_file() and f.suffix.lower() in [".mp4", ".mkv", ".webm", ".jpg", ".jpeg", ".png", ".webp"]
                ]

                if valid_media:
                    ytdlp_files = valid_media
                    break

                if media_id:
                    matched = [
                        f for f in DOWNLOAD_DIR.iterdir()
                        if f.is_file() and f.name.startswith(media_id) and f.suffix.lower() in [".mp4", ".mkv", ".webm", ".jpg", ".jpeg", ".png", ".webp"]
                    ]
                    if matched:
                        ytdlp_files = sorted(matched, key=lambda x: str(x))
                        break

        except Exception as e:
            logger.warning(f"yt-dlp attempt {attempt}/{max_retries} failed: {e}")
            if attempt < max_retries:
                time.sleep(retry_delay)

    if ytdlp_files:
        video_exts = {".mp4", ".mkv", ".webm", ".mov"}
        has_silent_video = any(
            f.suffix.lower() in video_exts and not _has_audio_stream(f, ffmpeg_path)
            for f in ytdlp_files
        )
        if has_silent_video and cl:
            logger.warning("yt-dlp downloaded a video with NO audio stream; trying instagrapi fallback...")
            ig_files = _download_via_instagrapi(url, cl, direct_url=direct_url)
            if ig_files:
                for old_f in ytdlp_files:
                    try:
                        old_f.unlink()
                    except Exception:
                        pass
                return ig_files
        return ytdlp_files

    # Fallback to instagrapi if yt-dlp fails (common for photos and carousels)
    if cl:
        files = _download_via_instagrapi(url, cl, direct_url=direct_url)
        if files:
            return files

    # Last-resort web fallback (ddinstagram / saveig.app)
    web_files = _download_via_ddinstagram_saveig(url)
    if web_files:
        return web_files

    return []


def download_reel(url: str, max_retries: int = 3, retry_delay: int = 2) -> Optional[Path]:
    """Convenience wrapper returning the first downloaded file path."""
    files = download_media(url, max_retries=max_retries, retry_delay=retry_delay)
    return files[0] if files else None
