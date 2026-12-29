import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from contextlib import nullcontext
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlsplit

import yt_dlp
from yt_dlp.networking.exceptions import HTTPError as YoutubeDLHTTPError
from yt_dlp.utils import DownloadError, format_bytes

from src.config import HLS_HTTP_HEADERS, VIDEO_HTTP_HEADERS


class DownloadCancelled(Exception):
    pass


class DownloadControl:
    def __init__(self):
        self._condition = threading.Condition()
        self.paused = False
        self.cancelled = False

    def set_paused(self, paused):
        with self._condition:
            self.paused = paused
            self._condition.notify_all()

    def cancel(self):
        with self._condition:
            self.cancelled = True
            self._condition.notify_all()

    def wait(self, seconds):
        with self._condition:
            self._condition.wait_for(lambda: self.cancelled, timeout=seconds)
        self.checkpoint()

    def checkpoint(self, on_pause=None, on_resume=None):
        with self._condition:
            if self.paused and not self.cancelled:
                if on_pause:
                    on_pause()
                self._condition.wait_for(lambda: not self.paused or self.cancelled)
                if on_resume and not self.cancelled:
                    on_resume()
            if self.cancelled:
                raise DownloadCancelled()


class _ControlledYoutubeDL(yt_dlp.YoutubeDL):
    def __init__(self, options, control):
        self.control = control
        self.missing_resource = None
        super().__init__(options)

    def urlopen(self, request):
        playlist_attempts = 5
        for attempt in range(1, playlist_attempts + 1):
            self.control.checkpoint()
            self.missing_resource = None
            try:
                return super().urlopen(request)
            except YoutubeDLHTTPError as error:
                if error.status != 404:
                    raise
                url = error.response.url
                if attempt == playlist_attempts or not _is_playlist_url(url):
                    self.missing_resource = Path(urlsplit(url).path).name
                    raise
                error.close()
                self.control.wait(attempt)


def _is_playlist_url(url):
    return urlsplit(url).path.lower().endswith('.m3u8')


def get_ffmpeg_path():
    app_dir = (sys._MEIPASS if getattr(sys, 'frozen', False)
               else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    bundled = shutil.which(os.path.join(app_dir, 'ffmpeg'))
    if bundled and shutil.which(os.path.join(app_dir, 'ffprobe')):
        return bundled

    search_path = os.pathsep.join((os.environ.get('PATH', os.defpath), '/opt/homebrew/bin', '/usr/local/bin'))
    return shutil.which('ffmpeg', path=search_path) or bundled


def _available_base(directory, name, suffixes=(".mp4", ".mkv", ".vtt", ".srt")):
    base = Path(directory, name)
    candidate = base
    number = 1
    while any(os.path.lexists(f"{candidate}{suffix}") for suffix in suffixes):
        candidate = base.with_name(f"{base.name} ({number})")
        number += 1
    return candidate


_output_lock = threading.Lock()


def _save_download(download_dir, name, source, subtitles=None):
    # Keep name selection and file moves together when downloads finish concurrently.
    with _output_lock:
        base = _available_base(download_dir, name)
        output = Path(f"{base}{source.suffix}")
        source.replace(output)
        if subtitles is not None:
            subtitles.replace(f"{base}{subtitles.suffix}")
        return output


def _report_progress(on_progress, current, total, speed, estimated=False, percent=-1):
    volume = format_bytes(current)
    if total:
        volume += f" из {'≈' if estimated else ''}{format_bytes(total)}"
        percent = min(100, int(current * 100 / total))
    if speed is not None:
        volume += f" · {format_bytes(speed)}/с"
    on_progress(percent, volume)


def _download_subtitles(url, destination, control, on_progress):
    request = urllib.request.Request(url, headers=VIDEO_HTTP_HEADERS)
    control.checkpoint()
    with urllib.request.urlopen(request, timeout=15) as response, destination.open('wb') as output:
        total = getattr(response, 'length', None)
        started = last_update = time.monotonic()
        while True:
            control.checkpoint()
            chunk = response.read1(64 * 1024)
            if not chunk:
                break
            output.write(chunk)
            now = time.monotonic()
            if on_progress and now - last_update >= 0.15:
                last_update = now
                current = output.tell()
                _report_progress(on_progress, current, total, current / (now - started))


def _download_video(url, path, height, ffmpeg_path, control, on_progress, on_log):
    last_update = 0.0

    def progress_hook(status):
        nonlocal last_update
        control.checkpoint()
        now = time.monotonic()
        if status['status'] != 'downloading' or now - last_update < 0.15:
            return
        current = status.get('downloaded_bytes') or 0
        total = status.get('total_bytes')
        estimate = status.get('total_bytes_estimate')
        last_update = now
        speed = status.get('speed')
        if speed is None and status.get('elapsed'):
            speed = current / status['elapsed']
        index, count = status.get('fragment_index'), status.get('fragment_count')
        percent = min(100, int(index * 100 / count)) if index is not None and count else -1
        _report_progress(on_progress, current, total or estimate, speed, estimated=not total, percent=percent)

    limit = height if height and height != 'best' else 1080
    hls = _is_playlist_url(url)
    options = {
        'format': f'bestvideo[height<={limit}]+bestaudio/best[height<={limit}]/best',
        'outtmpl': str(path),
        'merge_output_format': 'mp4',
        'retries': 10,
        'fragment_retries': 5,
        'retry_sleep_functions': {'fragment': lambda n: n + 1},
        'skip_unavailable_fragments': False,
        'socket_timeout': 15,
        'nocheckcertificate': True,
        'quiet': True,
        'noprogress': True,
        'no_warnings': True,
        'progress_hooks': [progress_hook],
        'postprocessor_hooks': [lambda _: control.checkpoint()],
        'http_headers': (HLS_HTTP_HEADERS if hls else VIDEO_HTTP_HEADERS).copy(),
    }
    if ffmpeg_path:
        options['ffmpeg_location'] = ffmpeg_path

    retry_delays = (15, 45, None) if hls else (None,)
    for delay in retry_delays:
        control.checkpoint()
        with _ControlledYoutubeDL(options, control) as ydl:
            try:
                if ydl.download([url]) or not path.is_file():
                    raise RuntimeError("Не удалось сохранить видео")
                return
            except DownloadError as error:
                resource = ydl.missing_resource
                if not resource:
                    raise
                if delay is None:
                    raise RuntimeError(f"HTTP 404 при скачивании {resource}") from error
        on_log(f"HTTP 404 · {resource}. Повтор через {delay} с.", "warning")
        # yt-dlp resumes from its .part and .ytdl files in the same directory.
        control.wait(delay)


def download_name(item):
    url_path = urlsplit(item['video_url'] or item['sub_url']).path
    return item['output_name'] or Path(url_path).stem or ('Видео' if item['video_url'] else 'Субтитры')


def download_item(item, download_dir, on_log, on_progress, control, workspace=None):
    video_url = item['video_url']
    sub_url = item['sub_url']
    name = download_name(item)
    control.checkpoint()
    ffmpeg_path = get_ffmpeg_path()
    directory_context = (tempfile.TemporaryDirectory(prefix='.stream-', dir=download_dir)
                         if workspace is None else nullcontext(workspace))
    with directory_context as temp_dir:
        directory = Path(temp_dir)
        video_path = directory / 'video.mp4'
        video_ready = directory / '.video-ready'
        sub_extension = '.srt' if '.srt' in sub_url.lower() else '.vtt'
        sub_path = directory / f'subtitles{sub_extension}'
        subtitle_failed = False
        if sub_url:
            on_log("Скачивание субтитров", "info")
            on_progress(0, "Скачивание субтитров")
            try:
                _download_subtitles(sub_url, sub_path, control, None if video_url else on_progress)
            except (OSError, HTTPException, ValueError) as error:
                control.checkpoint()
                if not video_url:
                    raise
                subtitle_failed = True
                on_log(f"Субтитры недоступны: {error}", "warning")

        if video_url and not (video_ready.is_file() and video_path.is_file()):
            on_log("Скачивание видео", "info")
            on_progress(0, "Подготовка видео")
            _download_video(video_url, video_path, item.get('selected_height'), ffmpeg_path, control,
                            on_progress, on_log)
            video_ready.touch()

        control.checkpoint()
        if video_url and sub_url and not subtitle_failed:
            merged = directory / 'merged.mkv'
            on_log("Объединение видео и субтитров", "info")
            on_progress(100, "Объединение видео и субтитров")
            try:
                _merge_subtitles(ffmpeg_path, video_path, sub_path, merged, item.get('subtitle_offset', 0), control)
            except (OSError, subprocess.CalledProcessError) as error:
                control.checkpoint()
                detail = (getattr(error, 'stderr', None) or str(error)).strip()
                on_log(f"Ошибка склейки: {detail}. Видео и субтитры сохранены отдельно.", "error")
                _save_download(download_dir, name, video_path, sub_path)
                return False
            output = _save_download(download_dir, name, merged)
        else:
            output = _save_download(download_dir, name, video_path if video_url else sub_path)

        on_progress(100, "")
        on_log(f"Сохранено: {output.name}", "success")
        return not subtitle_failed


def merge_local_files(video_path, sub_path, download_dir, on_log, on_progress, control):
    video_path, sub_path = Path(video_path), Path(sub_path)
    if not video_path.is_file():
        raise FileNotFoundError("Видеофайл недоступен")
    if not sub_path.is_file():
        raise FileNotFoundError("Файл субтитров недоступен")
    if sub_path.suffix.lower() not in (".srt", ".vtt"):
        raise ValueError("Выберите субтитры в формате SRT или VTT")

    output_base = _available_base(download_dir, video_path.stem, (".mkv",))
    output = Path(f"{output_base}.mkv")
    on_log("Объединение видео и субтитров", "info")
    _merge_subtitles(get_ffmpeg_path(), video_path, sub_path, output, control=control)
    on_progress(100, "")
    on_log(f"Сохранено в {output}", "success")
    return True


def _merge_subtitles(ffmpeg_path, video_path, sub_path, final_mkv, offset=0, control=None):
    if not ffmpeg_path:
        raise FileNotFoundError("FFmpeg не найден")
    if control is None:
        control = DownloadControl()

    with tempfile.TemporaryDirectory(prefix='.stream-', dir=Path(final_mkv).parent) as temp_dir:
        temp_dir = Path(temp_dir)
        temp_output = temp_dir / 'output.mkv'
        ffmpeg = [ffmpeg_path, '-nostdin', '-hide_banner', '-loglevel', 'error']
        if offset < 0:
            # Trim the subtitle stream separately so FFmpeg keeps the video and audio timestamps.
            shifted = temp_dir / 'shifted.srt'
            _run_ffmpeg([
                *ffmpeg, '-itsoffset', str(offset), '-i', str(sub_path), '-ss', '0',
                '-map', '0:s:0', '-c:s', 'subrip', str(shifted),
            ], control)
            sub_path = shifted
            offset = 0
        _run_ffmpeg([
            *ffmpeg,
            '-abort_on', 'empty_output_stream',
            '-i', str(video_path), '-itsoffset', str(offset), '-i', str(sub_path),
            '-map', '0:v', '-map', '0:a?', '-map', '1:s:0',
            '-c', 'copy', '-c:s', 'subrip', '-avoid_negative_ts', 'disabled', str(temp_output),
        ], control)
        control.checkpoint()
        final_mkv.touch(exist_ok=False)
        try:
            temp_output.replace(final_mkv)
        except OSError:
            final_mkv.unlink()
            raise


def _run_ffmpeg(command, control):
    control.checkpoint()
    with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                          text=True, errors='replace') as process:
        try:
            while True:
                control.checkpoint(lambda: process.send_signal(signal.SIGSTOP),
                                   lambda: process.send_signal(signal.SIGCONT))
                try:
                    _, stderr = process.communicate(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    continue
        except DownloadCancelled:
            process.kill()
            process.communicate()
            raise
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, command, stderr=stderr)
