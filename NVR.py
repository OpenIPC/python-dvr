from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timedelta
import os
import queue
import re
import secrets
import threading
from time import monotonic
from dvrip import DVRIPCam, SomethingIsWrongWithCamera
from pathlib import Path, PurePosixPath, PureWindowsPath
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
        if self.logger.level <= logging.DEBUG:
            self.nvr.debug()
        self._logged_in = False

    def _create_nvr(self):
        return DVRIPCam(
            self.host_ip,
            user=self.user,
            password=self.password,
        )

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
        self._logged_in = True

    def logout(self):
        self._logged_in = False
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

    def _resolve_target_path(self, download_root, raw_filename):
        target_file_name = self.generateTargetFileName(raw_filename)
        if (
            not isinstance(target_file_name, str)
            or not target_file_name
            or "\x00" in target_file_name
            or "/" in target_file_name
            or "\\" in target_file_name
            or ":" in target_file_name
            or target_file_name in {".", ".."}
        ):
            raise ValueError(
                f"Target filename must be a single safe basename: {target_file_name!r}"
            )

        posix_path = PurePosixPath(target_file_name)
        win_path = PureWindowsPath(target_file_name)
        if (
            posix_path.is_absolute()
            or win_path.is_absolute()
            or win_path.drive
            or win_path.root
            or len(posix_path.parts) != 1
            or len(win_path.parts) != 1
        ):
            raise ValueError(
                f"Target filename must be a single safe basename: {target_file_name!r}"
            )

        target_path = download_root / target_file_name
        dest_key = target_path.resolve()
        dest_key.relative_to(download_root)
        if dest_key == download_root:
            raise ValueError(
                f"Resolved target path escapes download directory: {target_file_name!r}"
            )

        return target_path, dest_key

    def _create_temp_file(self, target_path):
        target_path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY

        while True:
            candidate = target_path.with_name(
                f".{target_path.name}.{secrets.token_hex(6)}.tmp"
            )
            try:
                fd = os.open(str(candidate), flags, 0o666)
            except FileExistsError:
                continue
            os.close(fd)
            return candidate

    def _unlink_quietly(self, path):
        if path is None:
            return
        try:
            if path.is_file():
                path.unlink()
        except OSError as exc:
            self.logger.debug(f"Failed to remove temporary file {path.name}: {exc}")

    def _cleanup_stale_temp_files(self, unique_files):
        by_parent = {}
        for file in unique_files:
            target_path = file["target_path"]
            by_parent.setdefault(target_path.parent, set()).add(target_path.name)

        for parent_dir, target_names in by_parent.items():
            if not parent_dir.is_dir():
                continue
            pattern = re.compile(
                r"^\.(" + "|".join(re.escape(name) for name in target_names) + r")\.[0-9a-f]{12}\.tmp$"
            )
            try:
                entries = list(parent_dir.iterdir())
            except OSError as exc:
                self.logger.debug(f"Failed to scan {parent_dir} for stale temp files: {exc}")
                continue

            for entry in entries:
                if pattern.match(entry.name):
                    self.logger.debug(f"Removing leftover staging file: {entry.name}")
                    self._unlink_quietly(entry)

    def _verify_files_to_download(self, download_dir, files):
        download_root = Path(download_dir).resolve()
        failed_files = []
        grouped_by_dest = {}

        for file in files:
            raw_name = file.get("FileName", "<unknown>")
            try:
                target_path, dest_key = self._resolve_target_path(download_root, raw_name)
            except Exception as err:
                self.logger.error(f"{raw_name} : Rejected unsafe target filename: {err}")
                failed_files.append((str(raw_name), err))
                continue

            file_entry = {**file, "target_path": target_path}
            grouped_by_dest.setdefault(dest_key, []).append(file_entry)

        unique_files = []
        for entries in grouped_by_dest.values():
            deduped = []
            seen_signatures = set()
            for file_entry in entries:
                sig = (
                    file_entry["FileName"],
                    file_entry.get("BeginTime"),
                    file_entry.get("EndTime"),
                    int(file_entry["FileLength"], 0),
                )
                if sig not in seen_signatures:
                    seen_signatures.add(sig)
                    deduped.append(file_entry)
                else:
                    self.logger.debug(
                        f"{file_entry['target_path'].name} : "
                        f"duplicate entry skipped ({file_entry['FileName']})"
                    )

            if len(deduped) > 1:
                target_name = deduped[0]["target_path"].name
                sources = ", ".join(f["FileName"] for f in deduped)
                err = ValueError(
                    f"Destination path collision for '{target_name}' from distinct sources: {sources}"
                )
                self.logger.error(f"{target_name} : {err}")
                failed_files.append((target_name, err))
                continue

            unique_files.append(deduped[0])

        return unique_files, failed_files

    def _filter_existing_files(self, unique_files):
        files_to_download = []
        size_mismatch_files_info = []

        for file in unique_files:
            target_path = file["target_path"]
            target_file_name = target_path.name
            size_kb = int(file["FileLength"], 0)  # Expected size in KBytes

            if target_path.is_file():
                # st_size is in bytes; convert to KBytes to match FileLength
                actual_size_bytes = target_path.stat().st_size
                actual_size_kb = actual_size_bytes // 1024
                if actual_size_bytes > 0:
                    self.logger.info(f"{target_file_name} : file already exists, skipping download")
                    if actual_size_kb != size_kb:
                        size_mismatch_files_info.append(
                            f"{target_file_name} (server: {size_kb} KB, local: {actual_size_kb} KB)"
                        )
                    continue
                else:
                    self.logger.warning(
                        f"{target_file_name} : existing file is empty (0 bytes), will re-download"
                    )

            files_to_download.append(file)

        unique_files[:] = files_to_download

        return size_mismatch_files_info

    def save_files(self, download_dir, files):
        if not files:
            self.logger.info("Files downloading: no files to download")
            return

        unique_files, failed_files = self._verify_files_to_download(download_dir, files)
        size_mismatch_files_info = []

        if unique_files:
            self._cleanup_stale_temp_files(unique_files)
            size_kb_to_download = sum(int(f["FileLength"], 0) for f in unique_files)
            self.logger.info(
                f"Unique files: {len(unique_files)}. Total size: {size_kb_to_download/1024:.1f}M"
            )
            size_mismatch_files_info = self._filter_existing_files(unique_files)

        if not unique_files:
            self.logger.info("Files downloading: nothing to download")
        else:
            worker_count = min(self.max_workers, len(unique_files))
            size_kb_to_download = sum(int(f["FileLength"], 0) for f in unique_files)
            self.logger.info(f"Files to download: {len(unique_files)}. Total size: {size_kb_to_download/1024:.1f}M")
            self.logger.info(f"Files downloading: start (threads: {worker_count})")
            t_start = monotonic()

            pool_lock = threading.Lock()
            supplemental_nvrs = []

            work_queue = queue.Queue()
            for file in unique_files:
                work_queue.put(file)

            def download_with_client(nvr, is_primary, file, log):
                nonlocal size_kb_to_download

                target_path = file["target_path"]
                target_file_name = target_path.name
                temp_path = None
                replaced = False
                size_kb = int(file["FileLength"], 0)  # Expected size in KBytes

                try:
                    if nvr is None:
                        nvr = self._create_nvr()
                        self._login_nvr(nvr, log)
                        if is_primary:
                            self.nvr = nvr
                            self._logged_in = True
                        else:
                            with pool_lock:
                                supplemental_nvrs.append(nvr)

                    temp_path = self._create_temp_file(target_path)

                    log.info(f"{target_file_name} : downloading [{size_kb / 1024:.1f} MBytes]...")
                    time_dl = monotonic()
                    nvr.download_file(
                        file["BeginTime"],
                        file["EndTime"],
                        file["FileName"],
                        str(temp_path),
                    )
                    if not temp_path.is_file() or temp_path.stat().st_size == 0:
                        raise RuntimeError("Downloaded file is empty or missing")

                    os.replace(str(temp_path), str(target_path))
                    replaced = True
                    time_dl = monotonic() - time_dl
                    speed = size_kb / max(time_dl, 1e-6)
                    with pool_lock:
                        rem = (size_kb_to_download - size_kb) / 1024
                        log.info(
                            f"{target_file_name} : Done [{speed:.1f} KByte/s]  "
                            f"{rem:.1f} MBytes more to download"
                        )
                    return nvr
                except Exception as exc:
                    log.error(f"{target_file_name} : Error downloading file: {exc}")
                    with pool_lock:
                        failed_files.append((target_file_name, exc))

                    # Retire broken session so the next task on this worker opens a fresh one
                    if nvr is not None:
                        if is_primary:
                            self._logged_in = False
                            self._close_quietly(nvr)
                        else:
                            with pool_lock:
                                if nvr in supplemental_nvrs:
                                    supplemental_nvrs.remove(nvr)
                            self._close_quietly(nvr)
                    return None
                finally:
                    if not replaced:
                        self._unlink_quietly(temp_path)
                    with pool_lock:
                        size_kb_to_download -= size_kb

            def worker_loop(worker_id):
                log = ThreadLoggerAdapter(self.logger, {"worker_id": worker_id})
                is_primary = worker_id == 1

                if is_primary:
                    nvr = self.nvr if self._logged_in else None
                else:
                    # Authenticate before claiming any files from the queue
                    nvr = self._create_nvr()
                    try:
                        self._login_nvr(nvr, log)
                    except ConnectionRefusedError as exc:
                        log.warning(f"Supplemental worker login refused, exiting worker: {exc}")
                        return
                    with pool_lock:
                        supplemental_nvrs.append(nvr)

                while True:
                    try:
                        file = work_queue.get_nowait()
                    except queue.Empty:
                        break
                    try:
                        nvr = download_with_client(nvr, is_primary, file, log)
                    finally:
                        work_queue.task_done()

            try:
                with ThreadPoolExecutor(max_workers=worker_count) as executor:
                    futures = [
                        executor.submit(worker_loop, worker_id)
                        for worker_id in range(1, worker_count + 1)
                    ]
                    for future in as_completed(futures):
                        future.result()
            finally:
                # Close only supplemental worker sessions; self.nvr remains owned by NVR.logout()
                for nvr in supplemental_nvrs:
                    self._close_quietly(nvr)

            elapsed = monotonic() - t_start
            self.logger.info("Files downloading: done")
            self.logger.info(
                f"Download completed in {elapsed:.2f} s ({timedelta(seconds=round(elapsed))})"
            )

        if len(size_mismatch_files_info) > 0:
            self.logger.warning("The following files already exist but size mismatch. Remove them manually if you want to re-download.")
            for file_info in size_mismatch_files_info:
                self.logger.warning(file_info)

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
