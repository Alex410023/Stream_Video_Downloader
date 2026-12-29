import tempfile
import threading
from pathlib import Path

from src.downloader import DownloadCancelled, DownloadControl, download_item, merge_local_files


class DownloaderLogic:
    def __init__(self, on_log, on_progress, on_done):
        self.on_log = on_log
        self.on_progress = on_progress
        self.on_done = on_done
        self.control = DownloadControl()
        self.saved_downloads = {}

    def start_queue(self):
        self.control = DownloadControl()

    def pause(self):
        self.control.set_paused(True)

    def resume(self):
        self.control.set_paused(False)

    def cancel(self):
        self.control.cancel()

    def has_saved_download(self, row):
        return row in self.saved_downloads

    def can_resume_download(self, row, item, download_dir):
        saved = self.saved_downloads.get(row)
        return bool(saved and saved[0] == self.download_key(item, download_dir))

    def discard_download(self, row):
        saved = self.saved_downloads.pop(row, None)
        if saved:
            saved[1].cleanup()

    @staticmethod
    def download_key(item, download_dir):
        return item['video_url'], item.get('selected_height'), download_dir

    def start_download(self, item, download_dir, row, resume=False):
        self._start(self._download, (item, download_dir, row, resume), "Ошибка загрузки", row)

    def _download(self, item, download_dir, row, resume, on_log, on_progress, control):
        if resume:
            if not self.can_resume_download(row, item, download_dir):
                raise ValueError("Для возобновления верните прежнюю ссылку, качество и папку сохранения")
            key, workspace = self.saved_downloads.pop(row)
        else:
            self.discard_download(row)
            if not item['video_url']:
                return download_item(item, download_dir, on_log, on_progress, control)
            key = self.download_key(item, download_dir)
            workspace = tempfile.TemporaryDirectory(prefix='.stream-', dir=download_dir)

        try:
            result = download_item(item, download_dir, on_log, on_progress, control, workspace.name)
        except Exception:
            directory = Path(workspace.name)
            has_partial = any(path.stat().st_size > 0 for path in directory.glob('video*.part'))
            if has_partial or (directory / '.video-ready').is_file():
                self.saved_downloads[row] = (key, workspace)
            else:
                workspace.cleanup()
            raise
        workspace.cleanup()
        return result

    def start_merge(self, video_path, sub_path, download_dir):
        self._start(merge_local_files, (video_path, sub_path, download_dir), "Ошибка объединения")

    def _start(self, operation, inputs, error_label, row=None):
        title = (row.filename.text().strip() or row.title.text()) if row is not None else ""
        threading.Thread(target=self._run, args=(operation, inputs, error_label, self.control, row, title),
                         daemon=True).start()

    def _run(self, operation, inputs, error_label, control, row, title):
        def log(message, level):
            self.on_log(f"{title} · {message}" if title else message, level)

        def progress(percent, text):
            self.on_progress(row, percent, text)

        status = 'error'
        try:
            if operation(*inputs, log, progress, control):
                status = 'success'
        except DownloadCancelled:
            status = 'cancelled'
        except Exception as error:
            if control.cancelled:
                status = 'cancelled'
            else:
                detail = (getattr(error, 'stderr', None) or str(error)).strip()
                log(f"{error_label}: {detail}", "error")
        finally:
            self.on_done(row, status)
