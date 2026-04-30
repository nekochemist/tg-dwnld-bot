#!/usr/bin/env python3
"""
Telegram bot that downloads videos using yt-dlp and sends them back to the user.

Features:
- Handles /start and /help commands
- Validates URLs in text messages
- Downloads videos asynchronously using yt-dlp API
- Handles Telegram file size limits (50MB)
- Cleans up temporary files after sending
- Comprehensive error handling and logging
- Protection against parallel requests from the same user
"""

import asyncio
import logging
import os
import re
from pathlib import Path
from typing import Optional

import yt_dlp
from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command
from aiogram.types import FSInputFile, InputFile

# Configuration from environment variables
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
TEMP_DIR = Path(os.getenv("TEMP_DIR", "./downloads"))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

# Constants
MAX_VIDEO_SIZE = 50 * 1024 * 1024  # 50 MB in bytes
URL_PATTERN = re.compile(
    r"https?://"
    r"(?:[a-zA-Z]|[0-9]|[$-_@.&+]|[!*\\(\\),]|"
    r"(?:%[0-9a-fA-F][0-9a-fA-F]))+"
)

# Setup logging
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


class UserState:
    """Tracks user download state to prevent parallel requests."""

    def __init__(self) -> None:
        self._locks: dict[int, asyncio.Lock] = {}

    def get_lock(self, user_id: int) -> asyncio.Lock:
        """Get or create a lock for a specific user."""
        if user_id not in self._locks:
            self._locks[user_id] = asyncio.Lock()
        return self._locks[user_id]

    def remove_lock(self, user_id: int) -> None:
        """Remove lock for a user when no longer needed."""
        self._locks.pop(user_id, None)


user_state = UserState()


def validate_url(text: str) -> Optional[str]:
    """
    Validate if text contains a valid HTTP/HTTPS URL.

    Args:
        text: Text to validate

    Returns:
        The URL if found and valid, None otherwise
    """
    match = URL_PATTERN.search(text)
    if match:
        url = match.group(0)
        if url.startswith(("http://", "https://")):
            return url
    return None


async def download_video(url: str, temp_dir: Path) -> tuple[Optional[Path], Optional[dict]]:
    """
    Download a video using yt-dlp asynchronously.

    Args:
        url: Video URL to download
        temp_dir: Directory to store downloaded files

    Returns:
        Tuple of (file_path, video_info) or (None, None) on failure
    """
    loop = asyncio.get_event_loop()

    def _download() -> tuple[Optional[Path], Optional[dict]]:
        ydl_opts = {
            "outtmpl": str(temp_dir / "%(title)s.%(ext)s"),
            "restrictfilenames": True,
            "quiet": True,
            "no_warnings": True,
            "format": "best[height<=720]",  # Limit quality to reduce file size
            "noplaylist": True,
        }

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                if info:
                    filename = ydl.prepare_filename(info)
                    file_path = Path(filename)
                    if file_path.exists():
                        return file_path, info
                return None, None
        except yt_dlp.utils.DownloadError as e:
            logger.error(f"Download error: {e}")
            return None, None
        except Exception as e:
            logger.error(f"Unexpected error during download: {e}")
            return None, None

    return await loop.run_in_executor(None, _download)


async def send_video_file(
    bot: Bot,
    chat_id: int,
    file_path: Path,
    video_info: Optional[dict] = None,
) -> None:
    """
    Send video file to chat, choosing appropriate method based on file size.

    Args:
        bot: Bot instance
        chat_id: Chat ID to send to
        file_path: Path to the video file
        video_info: Optional video metadata
    """
    file_size = file_path.stat().st_size
    caption = video_info.get("title", "Video") if video_info else "Video"

    try:
        if file_size <= MAX_VIDEO_SIZE:
            input_file = FSInputFile(file_path)
            await bot.send_video(
                chat_id=chat_id,
                video=input_file,
                caption=caption,
            )
            logger.info(f"Sent video via send_video: {file_path.name} ({file_size} bytes)")
        else:
            # File too large for send_video, try send_document
            input_file = FSInputFile(file_path)
            await bot.send_document(
                chat_id=chat_id,
                document=input_file,
                caption=f"{caption} (File size: {file_size // (1024 * 1024)} MB, exceeds 50 MB video limit)",
            )
            logger.info(f"Sent video via send_document: {file_path.name} ({file_size} bytes)")
    except Exception as e:
        logger.error(f"Error sending file: {e}")
        raise
    finally:
        # Cleanup temporary file
        try:
            file_path.unlink()
            logger.debug(f"Cleaned up temporary file: {file_path}")
        except Exception as e:
            logger.warning(f"Failed to cleanup file {file_path}: {e}")


async def handle_start(message: types.Message) -> None:
    """Handle /start command."""
    help_text = (
        "Welcome! I am a video downloader bot.\n\n"
        "Usage:\n"
        "1. Send me a link to a video (YouTube, Vimeo, etc.)\n"
        "2. I will download it and send it back to you\n\n"
        "Notes:\n"
        "- Files up to 50 MB are sent as video\n"
        "- Larger files are sent as documents\n"
        "- Please wait for one download to complete before sending another link"
    )
    await message.answer(help_text)


async def handle_help(message: types.Message) -> None:
    """Handle /help command."""
    help_text = (
        "Help - Video Downloader Bot\n\n"
        "Instructions:\n"
        "1. Send a message containing a video URL (http:// or https://)\n"
        "2. Wait for the download to complete\n"
        "3. Receive the video file\n\n"
        "Supported sites: YouTube, Vimeo, Twitter, and many more (yt-dlp supported)\n\n"
        "Limitations:\n"
        "- Maximum file size depends on Telegram limits\n"
        "- Only one download per user at a time"
    )
    await message.answer(help_text)


async def handle_message(message: types.Message, bot: Bot) -> None:
    """
    Handle incoming text messages containing URLs.

    Args:
        message: Incoming message
        bot: Bot instance
    """
    if not message.text:
        return

    url = validate_url(message.text)
    if not url:
        return

    user_id = message.from_user.id
    lock = user_state.get_lock(user_id)

    async with lock:
        processing_message = await message.answer("Downloading video, please wait...")

        try:
            # Ensure temp directory exists
            TEMP_DIR.mkdir(parents=True, exist_ok=True)

            logger.info(f"User {user_id} requested download: {url}")

            # Download video
            file_path, video_info = await download_video(url, TEMP_DIR)

            if file_path is None or not file_path.exists():
                await processing_message.edit_text(
                    "Failed to download video. Please check the URL and try again."
                )
                return

            await processing_message.edit_text("Uploading video...")

            # Send video
            await send_video_file(bot, message.chat.id, file_path, video_info)

            await processing_message.delete()
            logger.info(f"Successfully processed video for user {user_id}")

        except asyncio.TimeoutError:
            logger.error(f"Timeout downloading video for user {user_id}")
            await processing_message.edit_text(
                "Download timed out. Please try again later."
            )
        except Exception as e:
            logger.error(f"Error processing message for user {user_id}: {e}")
            await processing_message.edit_text(
                f"An error occurred: {type(e).__name__}. Please try again."
            )
        finally:
            # Cleanup lock if no longer needed
            if not lock.locked():
                user_state.remove_lock(user_id)


async def main() -> None:
    """Main entry point for the bot."""
    if not BOT_TOKEN:
        logger.error("BOT_TOKEN environment variable is not set")
        raise ValueError("BOT_TOKEN environment variable is required")

    # Create bot and dispatcher
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()

    # Register handlers
    dp.message.register(handle_start, Command("start"))
    dp.message.register(handle_help, Command("help"))
    dp.message.register(handle_message)

    logger.info("Bot started successfully")

    try:
        # Start polling
        await dp.start_polling(bot)
    finally:
        # Cleanup
        await bot.session.close()
        logger.info("Bot stopped")


if __name__ == "__main__":
    asyncio.run(main())
