from pathlib import Path
import os
import json
import logging
import sys
from collections import namedtuple
from typing import Optional
from NVR import NVR


def init_logger(log_level):
    logger = logging.getLogger(__name__)
    logger.setLevel(log_level)
    ch = logging.StreamHandler()
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    ch.setFormatter(formatter)
    logger.addHandler(ch)
    return logger


def parse_positive_int(value: Optional[str], default: int = 1):
    try:
        val = int(value)
        return val if val > 0 else default
    except (ValueError, TypeError):
        return default

def load_config():
    def config_decoder(config_dict):
        return namedtuple("X", config_dict.keys())(*config_dict.values())

    config_path = os.environ.get("NVRVIDEODOWNLOADER_CFG")

    if config_path is None or not Path(config_path).exists():
        config_path = "NVRVideoDownloader.json"

    if Path(config_path).exists():
        with open(config_path, "r") as file:
            return json.loads(file.read(), object_hook=config_decoder)

    env_cfg = {
        "host_ip": os.environ.get("IP_ADDRESS"),
        "user": os.environ.get("USER"),
        "password": os.environ.get("PASSWORD"),
        "channel": os.environ.get("CHANNEL"),
        "download_dir": os.environ.get("DOWNLOAD_DIR"),
        "start": os.environ.get("START"),
        "end": os.environ.get("END"),
        "just_list_files": (os.environ.get("DUMP_LOCAL_FILES") or "").lower()
        in ["true", "1", "y", "yes"],
        "worker_threads": os.environ.get("WORKER_THREADS"),
        "log_level": "INFO",
    }
    return config_decoder(env_cfg)


def main():
    try:
        config = load_config()
    except (json.JSONDecodeError, OSError) as e:
        logging.basicConfig(level=logging.ERROR, format="%(asctime)s [%(levelname)s] %(message)s")
        logging.error(f"Configuration error: {e}")
        sys.exit(1)

    logger = init_logger(getattr(config, "log_level", "INFO"))
    channel = config.channel
    start = config.start
    end = config.end
    just_list_files = config.just_list_files
    worker_threads = parse_positive_int(getattr(config, "worker_threads", None), 1)

    nvr = NVR(config.host_ip, config.user, config.password, logger, worker_threads)

    try:
        nvr.login()

        channel_statuses = nvr.get_channel_statuses()
        if channel_statuses:
            channel_statuses_short = [
                {f"{c['Channel']}:{c['Title']}({c['ChnName']})"}
                for c in channel_statuses
                if c["Status"] != "NoConfig"
            ]
            logger.info(f"Configured channels in NVR: {channel_statuses_short}")

        videos = nvr.get_local_files(channel, start, end, "h264")
        if videos:
            size = sum(int(f["FileLength"], 0) for f in videos)
            logger.info(f"Video files found: {len(videos)}. Total size: {size/1024:.1f}M")
            Path(config.download_dir).parent.mkdir(parents=True, exist_ok=True)
            if just_list_files:
                nvr.list_files(videos)
            else:
                nvr.save_files(config.download_dir, videos)
        else:
            logger.info("No video files found")
    except ConnectionRefusedError as e:
        logger.error(f"Connection to NVR failed: {e}")
    except RuntimeError as e:
        logger.error(f"Batch download finished with errors: {e}")
    except KeyError:
        logger.error("Error while getting the file list")
    finally:
        nvr.logout()


if __name__ == "__main__":
    main()
