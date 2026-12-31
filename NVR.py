from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timedelta
import itertools
import re
import threading
from time import monotonic
from dvrip import DVRIPCam, SomethingIsWrongWithCamera
from pathlib import Path
import logging


class ThreadLoggerAdapter(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        return f"  [Thread {self.extra['worker_id']}] {msg}", kwargs


class NVR:
    nvr = None
    logger = None

    def __init__(self, host_ip, user, password, logger, max_workers=5):
        self.host_ip = host_ip
        self.user = user
        self.password = password
        self.logger = logger
        self.max_workers = max(1, int(max_workers))
        self.nvr = self._create_nvr()

    def _create_nvr(self):
        nvr = DVRIPCam(
            self.host_ip,
            user=self.user,
            password=self.password,
        )
        if self.logger.level <= logging.DEBUG:
            nvr.debug()
        return nvr

    def _close_quietly(self, nvr):
        try:
            nvr.close()
        except Exception as exc:
            self.logger.debug(f"Error closing NVR connection: {exc}")

    def _login_nvr(self, nvr, log):
        log.info("Connecting to NVR...")
        try:
            connected = nvr.login()
        except SomethingIsWrongWithCamera as exc:
            self._close_quietly(nvr)
            raise ConnectionRefusedError("Failed to connect to NVR") from exc

        if not connected:
            self._close_quietly(nvr)
            raise ConnectionRefusedError("NVR login rejected")

        log.info("Successfuly connected to NVR.")

    def login(self):
        self._login_nvr(self.nvr, self.logger)

    def logout(self):
        self._close_quietly(self.nvr)

    def get_channel_statuses(self):
        channel_statuses = self.nvr.get_channel_statuses()
        if "Ret" in channel_statuses:
            return None

        channel_titles = self.nvr.get_channel_titles()
        if "Ret" in channel_titles:
            return None
        
        for i in range(min(len(channel_statuses), len(channel_titles))):
            channel_statuses[i]["Title"] = channel_titles[i]
            channel_statuses[i]["Channel"] = i

        return [c for c in channel_statuses if c["Status"] != ""]

    def get_local_files(self, channel, start, end, filetype):
        return self.nvr.list_local_files(start, end, filetype, channel)

    def generateTargetFileName(self, filename):
        """My NVR creates files in the following manner:
             /idea0/2023-11-19/002/05.38.58-05.39.34[M][@69f17][0].h264
        Your NVR may create files in different way - check and review
        the transformation"""
        fnParts = re.split(r"[/\[\]]+", filename)
        return f"{fnParts[3]}_{fnParts[2]}_{fnParts[4]}{fnParts[-1]}"

    def save_files(self, download_dir, files):
        self.logger.info(f"Files downloading: start (threads: {self.max_workers})")
        t_start = monotonic()

        thread_local = threading.local()
        pool_lock = threading.Lock()
        worker_counter = itertools.count(1)
        active_nvrs = []
        failed_files = []  # List to collect failed downloads

        size_kb_to_download = sum(int(f['FileLength'], 0) for f in files)

        def get_thread_logger():
            if not hasattr(thread_local, "logger"):
                with pool_lock:
                    worker_id = next(worker_counter)
                thread_local.logger = ThreadLoggerAdapter(
                    self.logger, {"worker_id": worker_id}
                )
            return thread_local.logger

        def get_thread_nvr():
            if not hasattr(thread_local, "nvr"):
                nvr = self._create_nvr()
                self._login_nvr(nvr, get_thread_logger())

                thread_local.nvr = nvr
                with pool_lock:
                    active_nvrs.append(nvr)
            return thread_local.nvr

        def retire_thread_nvr():
            nvr = getattr(thread_local, "nvr", None)
            if nvr is not None:
                delattr(thread_local, "nvr")
                with pool_lock:
                    if nvr in active_nvrs:
                        active_nvrs.remove(nvr)
                self._close_quietly(nvr)

        def download_single_file(file):
            nonlocal size_kb_to_download

            log = get_thread_logger()
            target_file_name = self.generateTargetFileName(file["FileName"])
            target_path = Path(download_dir) / target_file_name
            size_kb = int(file["FileLength"], 0)  # Expected size in KBytes

            try:
                if target_path.is_file():
                    # st_size is in bytes; convert to KBytes to match FileLength
                    actual_size_kb = target_path.stat().st_size // 1024
                    if actual_size_kb == size_kb:
                        log.info(f"{target_file_name} : file already exists, skipping download")
                        return
                    else:
                        log.warning(f"{target_file_name} : file already exists but size mismatch ({size_kb} KB instead of {actual_size_kb} KB), re-download it")
                        target_path.unlink()

                nvr = get_thread_nvr()

                log.info(f"{target_file_name} : downloading [{size_kb / 1024:.1f} MBytes]...")
                time_dl = monotonic()
                nvr.download_file(
                    file["BeginTime"],
                    file["EndTime"],
                    file["FileName"],
                    str(target_path),
                )
                time_dl = monotonic() - time_dl
                speed = size_kb / max(time_dl, 1e-6)
                with pool_lock:
                    rem = (size_kb_to_download - size_kb) / 1024
                    log.info(f"{target_file_name} : Done [{speed:.1f} KByte/s]  {rem:.1f} MBytes more to download")
            except Exception as exc:
                log.error(f"{target_file_name} : Error downloading file: {exc}")
                retire_thread_nvr()
                # Store failure details in a thread-safe manner
                with pool_lock:
                    failed_files.append((target_file_name, exc))
            finally:
                with pool_lock:
                    size_kb_to_download -= size_kb

        try:
            with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
                futures = [
                    executor.submit(download_single_file, file) for file in files
                ]
                for future in as_completed(futures):
                    future.result()
        finally:
            for nvr in active_nvrs:
                self._close_quietly(nvr)

        elapsed = monotonic() - t_start
        self.logger.info("Files downloading: done")
        self.logger.info(f"Download completed in {elapsed:.2f} s ({timedelta(seconds=round(elapsed))})")

        # Raise an error if any file failed to download
        if failed_files:
            failed_names = ", ".join(name for name, _ in failed_files)
            raise RuntimeError(
                f"Failed to download {len(failed_files)} of {len(files)} files: {failed_names}"
            )

    def list_files(self, files):
        self.logger.info("Files listing: start")

        for file in files:
            target_file_name = self.generateTargetFileName(file["FileName"])

            size = int(file["FileLength"], 0)
            self.logger.info(f"  {target_file_name} [{size/1024:.1f} MBytes]")

        self.logger.info("Files listing: end")
